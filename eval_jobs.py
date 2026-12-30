"""Bounded Main evaluation jobs using only administrator-authored sources and argv."""
import copy
import csv
import inspect
import re
import json
import math
import os
from pathlib import Path
import selectors
import shlex
import shutil
from pull_sources import managed_options
import subprocess
import sys
import threading
import time
import uuid

from pull_sources import MAX_OUTPUT, PullBusyError, clock

GPU_QUERY = ['nvidia-smi', '--query-gpu=index,name,uuid,pci.bus_id,memory.total,memory.used,memory.free', '--format=csv,noheader,nounits']


def source_command(source, command):
    if not source.get('ssh'):
        return command
    ssh = shutil.which('ssh')
    if not ssh:
        raise OSError('OpenSSH is not installed')
    return [ssh, *managed_options(source['ssh']), '-T', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=10', '-oClearAllForwardings=yes', '--', source['ssh'], shlex.join(command)]


def gpu_inventory(source):
    # All argv is fixed or administrator-authored; the HTTP host is a registry key.
    probe = subprocess.run(source_command(source, GPU_QUERY), capture_output=True, text=True, timeout=18, check=True)
    if len(probe.stdout) > 65536:
        raise ValueError('GPU inventory exceeded 64 KiB')
    cards = []
    for row in csv.reader(probe.stdout.splitlines(), skipinitialspace=True):
        if len(row) not in (5, 7):
            raise ValueError('Invalid nvidia-smi inventory')
        index, name, identity, bus, memory = (value.strip() for value in row[:5])
        if not re.fullmatch(r'GPU-[a-fA-F0-9-]+', identity) or not re.fullmatch(r'[a-fA-F0-9]+:[a-fA-F0-9]+:[a-fA-F0-9]+\.[a-fA-F0-9]+', bus):
            raise ValueError('Invalid physical GPU identity')
        cards.append(dict(id=int(index), name=name, uuid=identity, bus=bus.lower(), memory_mib=int(memory), memory_used_mib=int(row[5]) if len(row)==7 else None, memory_free_mib=int(row[6]) if len(row)==7 else None))
    if not cards or len({c['id'] for c in cards}) != len(cards) or len({c['uuid'] for c in cards}) != len(cards):
        raise ValueError('No distinct physical GPUs were reported')
    for ordinal, card in enumerate(sorted(cards, key=lambda c: c['bus'])):
        card['cuda_ordinal'] = ordinal
    return sorted(cards, key=lambda c: c['id'])


CAPABILITY = r"""
import json, pathlib, subprocess, sys
source, model = json.loads(sys.argv[1])
try:
    local = json.loads(pathlib.Path(source['evaluation']['config']).read_text())
    if local.get('backend') != 'conda':
        raise ValueError('Parallel episodes require the Conda backend')
    benchmark = pathlib.Path(source['benchmark'])
    revision = subprocess.check_output(['git', '-C', str(benchmark), 'rev-parse', 'HEAD'], text=True, stderr=subprocess.DEVNULL).strip()
    if revision != '4ff6e0e9dda2a20cf4fe0cf493621d03de362947':
        raise ValueError('Parallel episodes require the pinned frozen evaluator')
    changed = subprocess.check_output(['git', '-C', str(benchmark), 'diff', revision, '--', 'portable/evaluation'], text=True, stderr=subprocess.DEVNULL)
    if changed:
        raise ValueError('Parallel episodes require unmodified pinned evaluator sources')
    spec = json.loads(pathlib.Path(model['model_config']).read_text()) if model.get('model_config') else json.loads((benchmark / 'portable/evaluation/models.json').read_text())[model.get('preset')]
    if spec.get('adapter_dir'):
        raise ValueError('Parallel episodes cannot use custom policy adapters')
    if spec.get('factory') != 'pi05:create_policy':
        raise ValueError('Parallel episodes require the Pi05 policy adapter')
    if any(key in spec.get('environment', {}) for key in ('CUDA_VISIBLE_DEVICES', 'CUDA_DEVICE_ORDER')):
        raise ValueError('Parallel episodes cannot use model CUDA overrides')
    print(json.dumps({'supported': True}))
except Exception as exc:
    print(json.dumps({'supported': False, 'reason': str(exc) if isinstance(exc, ValueError) else 'Unable to verify pinned Conda Pi05 configuration'}))
"""


def parallel_capability(source, model):
    command = ['python3' if source.get('ssh') else sys.executable, '-I', '-B', '-c', CAPABILITY, json.dumps([source, model], ensure_ascii=True)]
    result = subprocess.run(source_command(source, command), capture_output=True, text=True, timeout=18, check=True)
    if len(result.stdout) > 4096:
        raise ValueError('Invalid parallel capability response')
    capability = json.loads(result.stdout)
    if not isinstance(capability, dict) or type(capability.get('supported')) is not bool or ('reason' in capability and not isinstance(capability['reason'], str)):
        raise ValueError('Invalid parallel capability response')
    return capability


def recommended_parallelism(card):
    free = card.get('memory_free_mib')
    if 'RTX 5090' not in card.get('name', '').upper() or type(free) is not int:
        return None
    for workers, peak in ((4, 29950), (3, 25098), (2, 20427), (1, 15465)):
        if free >= peak - 1500 + 2048:
            return workers
    return 0


FROZEN_PIN = '4ff6e0e9dda2a20cf4fe0cf493621d03de362947'


def plan_frozen_slots(candidates, task, checkpoint, official, manifests=None):
    """Only matching checkpoint bytes and official state bytes cover a slot."""
    if not isinstance(checkpoint, str) or not re.fullmatch(r'[0-9a-f]{64}', checkpoint):
        raise ValueError('Pinned dry-run did not report a valid checkpoint fingerprint')
    if len(official) != 20 or any(not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest) for digest in official):
        raise ValueError('Expected all 20 official initial-state fingerprints')
    covered = set()
    for row in candidates:
        slot = row.get('slot')
        if (row.get('task') == task and row.get('checkpoint') == checkpoint
                and type(slot) is int and 0 <= slot < 20
                and row.get('initial_state_sha256') == official[slot]
                and (manifests is None or row.get('initial_state_manifest_sha256') == manifests[slot])):
            covered.add(slot)
    return dict(covered_slots=sorted(covered), scheduled_slots=[slot for slot in range(20) if slot not in covered],
                checkpoint_sha256=checkpoint, no_op=len(covered) == 20)


# Refuse scored import if the renderer did not prove the selected physical UUID.
# Same format/parser as upstream gpu_slots.kit_gpu_table; no upstream edits/imports.
def verify_kit(path, expected, startup=False):
    card = None
    rows = {}
    with path.open(encoding='utf-8', errors='replace') as stream:
        for line in stream:
            if not line.startswith('|'):
                continue
            fields = [part.strip() for part in line.strip().strip('|').split('|')]
            if len(fields) != 7:
                continue
            if fields[0].isdigit():
                card = int(fields[0]), fields[2].lower().startswith('yes')
            elif card is not None and re.fullmatch(r'[a-fA-F0-9]{8,32}\.*', fields[6]):
                index, active = card
                rows[index] = {'prefix': fields[6].rstrip('.').lower(), 'active': active}
                card = None
    if startup and not rows:
        return False
    active = [row['prefix'] for row in rows.values() if row['active']]
    if startup and not active:
        return False
    identity = expected['uuid'][4:].replace('-', '').lower()
    if len(active) != 1 or not identity.startswith(active[0]):
        raise RuntimeError('Kit active GPU UUID does not match selected physical GPU ' + str(expected['id']) + ': ' + str(active))
    return True



def verify_result_artifacts(workspace, request, device, slot_plan=None):
    """Verify each finished native run independently; rejected attempts stay raw."""
    import hashlib
    verified, rejected, slots = [], [], set()
    expected = set(slot_plan['scheduled_slots']) if slot_plan else set(range(request['episodes']))
    paths = list((workspace / 'runs').glob('*/result.json'))
    # A completed retry supersedes an older attempt for the same official slot.
    def modified(path):
        try:
            return path.lstat().st_mtime_ns
        except OSError:
            return -1
    paths.sort(key=lambda path: (modified(path), path.as_posix()), reverse=True)
    result_hashes, kit_hashes = {}, {}
    for result_file in paths:
        try:
            if any(path.is_symlink() for path in (result_file, result_file.parent, workspace / 'runs')):
                raise ValueError('Symlinked result artifact')
            if not result_file.resolve().is_relative_to(workspace.resolve()) or result_file.stat().st_size > 4 * 1024 * 1024:
                raise ValueError('Result artifact outside workspace or oversized')
            raw = result_file.read_bytes()
            row = json.loads(raw)
            if (not isinstance(row, dict) or row.get('public_task') != request['task']
                    or row.get('status') not in ('SUCCESS', 'FAILURE', 'REVIEW')
                    or row.get('error') or row.get('workers_stopped') is not True
                    or row.get('preflight_only') is not False):
                raise ValueError('Result is not a complete native rollout')
            score = row.get('stage_score')
            if not isinstance(score, dict) or score.get('status') not in ('SUCCESS', 'FAILURE', 'REVIEW') or score.get('error'):
                raise ValueError('Result has no complete scoring evidence')
            slot = row.get('trial')
            if type(slot) is not int or slot not in expected:
                raise ValueError('Missing or inconsistent native episode identity')
            if request.get('initialization') == 'official':
                slot = row.get('frozen_slot')
                if (row.get('initial_state_selection') != 'official_frozen_slots'
                        or type(slot) is not int or slot not in expected
                        or row.get('policy_seed_mode') != 'reference_master_seed'
                        or not all(isinstance(row.get(key), str) and re.fullmatch(r'[0-9a-f]{64}', row[key])
                                   for key in ('checkpoint_sha256', 'initial_state_sha256', 'initial_state_manifest_sha256'))
                        or (slot_plan and row['checkpoint_sha256'] != slot_plan['checkpoint_sha256'])):
                    raise ValueError('Missing or inconsistent official frozen-slot evidence')
            kit = result_file.parent / 'renderer' / 'kit.log'
            if device:
                if kit.is_symlink() or kit.parent.is_symlink() or not kit.resolve().is_relative_to(workspace.resolve()):
                    raise ValueError('Symlinked or external renderer log')
                verify_kit(kit, device)
                digest = hashlib.sha256()
                with kit.open('rb') as stream:
                    for block in iter(lambda: stream.read(1 << 20), b''):
                        digest.update(block)
            if slot is not None and slot in slots:
                continue
            relative = result_file.relative_to(workspace).as_posix()
            if device:
                (result_file.parent / 'gpu-selection.json').write_text(json.dumps(device, indent=2))
                kit_hashes[relative] = digest.hexdigest()
            verified.append(relative)
            result_hashes[relative] = hashlib.sha256(raw).hexdigest()
            if slot is not None:
                slots.add(slot)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RuntimeError) as exc:
            rejected.append(result_file.relative_to(workspace).as_posix() + ': ' + str(exc))
    return dict(device=device, results=sorted(verified), result_sha256=result_hashes, kit_sha256=kit_hashes), rejected


def select_importable_runs(rows, request, expected_slots, plan=None):
    """One malformed attempt cannot veto or duplicate a valid sibling rollout."""
    selected, keys, slots, rejected = [], set(), set(), []
    for row in rows:
        reason = None
        if not isinstance(row, dict):
            rejected.append('Non-object rollout')
            continue
        evidence = row.get('evidence')
        if not isinstance(evidence, dict):
            evidence = {}
        if (row.get('host') != request['host'] or row.get('suite') != 'Main'
                or row.get('task') != request['task']):
            reason = 'Unexpected result host/task identity'
        elif (str(row.get('status', '')).upper() not in ('SUCCESS', 'FAILURE', 'REVIEW', 'COMPLETED')
                or evidence.get('kind') != 'rollout'):
            reason = 'Result is not a completed rollout'
        key = row.get('run_key')
        if not isinstance(key, str) or not key or key in keys:
            reason = 'Missing or duplicate run identity'
        slot = None
        if request.get('initialization') == 'official':
            slot = evidence.get('frozen_slot')
            if (row.get('initialization') != 'official_frozen_slots'
                    or type(slot) is not int or slot not in expected_slots or slot in slots
                    or not all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
                               for value in (row.get('checkpoint'), evidence.get('initial_state_sha256'), evidence.get('initial_state_manifest_sha256')))
                    or (plan and row.get('checkpoint') != plan['checkpoint_sha256'])):
                reason = 'Missing, duplicate or inconsistent official frozen-slot evidence'
        device = request.get('gpu_device')
        if device:
            gpu = evidence.get('physical_gpu', {})
            if not isinstance(gpu, dict) or gpu.get('verified') is not True or gpu.get('selected') != device:
                reason = 'Missing selected physical GPU verification'
        if reason:
            rejected.append(str(key or '?') + ': ' + reason)
            continue
        selected.append(row)
        keys.add(key)
        if slot is not None:
            slots.add(slot)
    return selected, rejected


# This program is authored here, never accepted from an HTTP request. JSON argv
# carries data only; SSH's shell receives a shlex-quoted fixed Python command.
HELPER = r'''
import signal
import subprocess
import traceback
import fcntl
import re
import csv
import shlex
import shutil
p = json.loads(sys.argv[1])
source, request = p['source'], p['request']
root = Path(source['root']).resolve(strict=True)
lock_fd = os.open(root / '.dojo-eval.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
try:
    fcntl.flock(lock_fd, (fcntl.LOCK_SH if request.get('gpu_device') else fcntl.LOCK_EX) | fcntl.LOCK_NB)
except BlockingIOError:
    raise RuntimeError('Source host already has an active evaluation; wait for it to finish before retrying')
device = request.get('gpu_device')
lock_fds = [lock_fd]
if device:
    # Verify the identity again on the execution host, guarding inventory changes.
    raw = subprocess.check_output(['nvidia-smi', '--query-gpu=index,uuid,pci.bus_id', '--format=csv,noheader,nounits'], text=True, timeout=8)
    rows = [[v.strip() for v in row] for row in csv.reader(raw.splitlines())]
    ordered = sorted(rows, key=lambda row: row[2].lower())
    if not any(int(row[0]) == device['id'] and row[1] == device['uuid'] and row[2].lower() == device['bus'] and ordered.index(row) == device['cuda_ordinal'] for row in rows):
        raise RuntimeError('Selected physical GPU identity changed; refresh inventory')
    gpu_lock = os.open(root / ('.dojo-eval-' + device['uuid'] + '.lock'), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(gpu_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError('Selected physical GPU already has an active evaluation')
    lock_fds.append(gpu_lock)
workspace = root / ('evaluation-' + p['id'])
workspace.mkdir(exist_ok=False)
local = json.loads(Path(source['evaluation']['config']).read_text())
local['workspace'] = str(workspace)
if device:
    if local.get('backend', 'docker') != 'conda':
        raise RuntimeError('Explicit physical GPU selection currently requires the conda backend')
    # The native CLI uses one number for PCI-ordered policy CUDA and Vulkan.
    # Kit's active UUID is checked below before any episode can be imported.
    local['gpu'] = device['cuda_ordinal']
    (workspace / 'gpu-selection.json').write_text(json.dumps({'device': device}, indent=2))
config = workspace / 'evaluation-config.json'
config.write_text(json.dumps(local, indent=2))
(workspace / 'dashboard-job.json').write_text(json.dumps(dict(p, receipt_required=True), indent=2))
benchmark = Path(source['benchmark']).resolve(strict=True)
launcher = benchmark / 'evaluate.py'
model = source['evaluation']['models'][request['model']]
if device and model.get('model_config'):
    policy_environment = json.loads(Path(model['model_config']).read_text()).get('environment', {})
    if any(key in policy_environment for key in ('CUDA_VISIBLE_DEVICES', 'CUDA_DEVICE_ORDER')):
        raise RuntimeError('Explicit GPU selection cannot use model environment CUDA overrides')
env = os.environ.copy()
if device:
    env.pop('CUDA_VISIBLE_DEVICES', None)
    env['CUDA_DEVICE_ORDER'] = 'PCI_BUS_ID'
if source['evaluation'].get('vulkan_icd'):
    env['VK_ICD_FILENAMES'] = source['evaluation']['vulkan_icd']
    env['VK_DRIVER_FILES'] = source['evaluation']['vulkan_icd']
base = [sys.executable, '-I', '-B', str(launcher)]
prepare = base + ['prepare', '--config', str(config), '--tasks', request['task']]
if request.get('initialization') == 'official':
    base = [sys.executable, '-I', '-B', p['frozen_launcher'], '--benchmark', str(benchmark),
            '--job-overlay', str(workspace / '.frozen-evaluator')]
elif request.get('initialization') == 'random':
    base = [sys.executable, '-I', '-B', p['frozen_launcher'], '--benchmark', str(benchmark),
            '--initial-state-mode', 'random', '--job-overlay', str(workspace / '.random-evaluator')]
run = base + ['run', '--config', str(config), '--checkpoint', model['checkpoint'], '--task', request['task'], '--episodes', str(request['episodes']), '--max-seconds', str(request['max_seconds']), '--wall-timeout', str(p['episode_timeout'])]
run += ['--model-config', model['model_config']] if model.get('model_config') else ['--model', model['preset']]
if model.get('policy_python'):
    run += ['--policy-python', model['policy_python']]
serial_run = list(run)
probe = None
slot_plan = None
if request.get('fill_missing_slots'):
    # A temporary pinned overlay checks the configured checkpoint without starting workers.
    probe = [value for value in serial_run]
    overlay_index = probe.index('--job-overlay')
    del probe[overlay_index:overlay_index + 2]
    probe.append('--dry-run')
if request.get('parallelism', 1) > 1:
    capability = parallel_capability(source, model)
    if not capability['supported']:
        raise RuntimeError(capability.get('reason', 'Parallel episodes unavailable'))
    if request.get('initialization') != 'official' or not device:
        raise RuntimeError('Parallel episodes require frozen slots and physical GPU selection')
    run = [sys.executable, '-I', '-B', str(Path(p['frozen_launcher']).parent / 'experiments/shared_policy/run.py'),
           '--prepared', '--output', str(workspace / '.shared-policy'), '--config', str(config),
           '--checkpoint', model['checkpoint'], '--task', request['task'], '--slots']
    run += [str(slot) for slot in range(request['episodes'])]
    run += ['--mode', 'parallel', '--workers', str(request['parallelism']), '--gpu', str(device['id']),
            '--benchmark', str(benchmark), '--max-seconds', str(request['max_seconds']), '--wall-timeout', str(p['episode_timeout'])]
    if model.get('model_config'):
        run += ['--model-config', model['model_config']]
    if model.get('policy_python'):
        run += ['--policy-python', model['policy_python']]


error = None
stopped = False
codes = []
deadline = time.monotonic() + p['timeout']
log = workspace / 'evaluation.log'
try:
    with log.open('wb') as stream:
        for command in ([prepare, probe, run] if probe else [prepare, run]):
            if request.get('_stop_file') and Path(request['_stop_file']).exists():
                raise InterruptedError('Evaluation stopped by user')
            output_stream = (workspace / 'checkpoint-dry-run.json').open('wb') if command is probe else stream
            process = subprocess.Popen(command, cwd=benchmark, env=env, stdout=output_stream, stderr=stream if command is probe else subprocess.STDOUT, start_new_session=True, pass_fds=tuple(lock_fds))
            try:
                verified_startup = set()
                while True:
                    if device and command is run:
                        for kit in (workspace / 'runs').glob('*/renderer/kit.log'):
                            if kit not in verified_startup and verify_kit(kit, device, startup=True):
                                verified_startup.add(kit)
                    if request.get('_stop_file') and Path(request['_stop_file']).exists():
                        raise InterruptedError('Evaluation stopped by user')
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('Official Main CLI exceeded its bounded timeout')
                    try:
                        code = process.wait(timeout=min(1, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    # Native CLI stops up to three child groups with 30s grace each.
                    process.wait(timeout=165 if request.get('parallelism', 1) > 1 else 120)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise
            if output_stream is not stream:
                output_stream.close()
            codes.append(code)
            if code:
                error = 'Official Main CLI exited with code ' + str(code)
                break
            if command is probe:
                probe_path = workspace / 'checkpoint-dry-run.json'
                if probe_path.stat().st_size > 65536:
                    raise ValueError('Checkpoint dry-run output exceeded 64 KiB')
                checked = json.loads(probe_path.read_text())
                if (checked.get('initial_state_selection') != 'official_frozen_slots'
                        or checked.get('max_seconds') != 180 or checked.get('tasks') != [request['task']]
                        or checked.get('preflight_only') is not False):
                    raise ValueError('Pinned checkpoint dry-run returned an unexpected evaluation cohort')
                capture = json.loads((Path(local['reference_runtime']) / 'runtime/xr1-741/deployment/config.json').read_text())
                if type(capture.get('master_seed')) is not int or capture['master_seed'] != 20261201:
                    raise ValueError('Official policy requires reference master_seed 20261201')
                scene = Path(local['scene_bundle'])
                numbering = json.loads((scene / 'task-numbering.json').read_text())['public_to_runtime']
                internal = numbering[request['task']]
                cases = json.loads((scene / 'assets-manifest.json').read_text())['tasks'][internal]['cases']
                prepared = json.loads((workspace / 'assets-manifest.json').read_text())['tasks'][internal]['cases']
                official = []
                manifests = []
                for slot in range(20):
                    case = prepared[slot]
                    if case['sha256'] != cases[slot]['sha256']:
                        raise ValueError('Prepared slot differs from official scene bundle')
                    state_path = Path(case['path'])
                    if state_path.is_symlink() or not state_path.is_file():
                        raise ValueError('Official initial state is missing or a symlink')
                    digest = hashlib.sha256()
                    with state_path.open('rb') as initial_stream:
                        for block in iter(lambda: initial_stream.read(8 << 20), b''):
                            digest.update(block)
                    if digest.hexdigest() != case['sha256']:
                        raise ValueError('Official initial-state content changed')
                    manifest_path = Path(case['manifest'])
                    if manifest_path.is_symlink() or not manifest_path.is_file() or manifest_path.stat().st_size > 4 * 1024 * 1024:
                        raise ValueError('Official initial-state manifest missing or invalid')
                    manifests.append(hashlib.sha256(manifest_path.read_bytes()).hexdigest())
                    official.append(case['sha256'])
                slot_plan = plan_frozen_slots(request.get('_coverage_candidates', []), request['task'], checked.get('checkpoint_sha256'), official, manifests)
                plan_path = workspace / 'dashboard-slot-plan.json.tmp'
                plan_path.write_text(json.dumps(slot_plan))
                plan_path.replace(workspace / 'dashboard-slot-plan.json')
                stream.write(('Fill official slots: covered ' + str(slot_plan['covered_slots']) + '; scheduled ' + str(slot_plan['scheduled_slots']) + '\n').encode())
                stream.flush()
                if slot_plan['no_op']:
                    stream.write(b'All 20 official slots are already covered; no evaluation launched.\n')
                    break
                slots = slot_plan['scheduled_slots']
                if request.get('parallelism', 1) > 1 and len(slots) > 1:
                    begin = run.index('--slots') + 1
                    end = run.index('--mode')
                    run[begin:end] = [str(slot) for slot in slots]
                else:
                    run[:] = serial_run + ['--frozen-slots'] + [str(slot) for slot in slots]
                episode_index = run.index('--episodes') + 1 if '--episodes' in run else None
                if episode_index is not None:
                    run[episode_index] = str(len(slots))
except Exception as exc:
    stopped = isinstance(exc, InterruptedError)
    error = type(exc).__name__ + ': ' + str(exc)

receipt_data, rejected_results = verify_result_artifacts(workspace, request, device, slot_plan)
verified_paths = set(receipt_data['results'])
if rejected_results:
    with log.open('ab') as stream:
        for reason in rejected_results:
            stream.write(('Skipped unverified result: ' + reason + '\n').encode())
# Collect this job only. Rebase references to the configured source root so
# subsequent ordinary pulls and video retrieval retain exactly the same IDs.
for result_file in (workspace / 'runs').glob('*/result.json'):
    if result_file.relative_to(workspace).as_posix() in verified_paths:
        if request.get('model_version'):
            metadata = {'model_version': request['model_version'], 'result_sha256': __import__('hashlib').sha256(result_file.read_bytes()).hexdigest()}
            metadata_path = result_file.parent / 'dashboard-metadata.json.tmp'
            metadata_path.write_text(json.dumps(metadata, ensure_ascii=True))
            metadata_path.replace(result_file.parent / 'dashboard-metadata.json')
        topology = result_file.parent / 'topology.txt'
        if not topology.exists():
            topology.write_text('Official Main dashboard native job; direct policy transport, no SSH forwarding. Renderer and policy run on the configured execution host. Management SSH is separate.\n')
for name in (['evaluation-verified.json', 'gpu-verified.json'] if device else ['evaluation-verified.json']):
    receipt = workspace / (name + '.tmp')
    receipt.write_text(json.dumps(receipt_data, indent=2))
    receipt.replace(workspace / name)
bundle = collect(workspace, request['host'], benchmark, source.get('renderer_host'), source.get('inference_host'))
# Also enforce the allowlist here when running against an older collector.
bundle['runs'] = [row for row in bundle['runs'] if row.get('source_path', '') + '/result.json' in verified_paths]
prefix = workspace.name + '/'
for row in bundle['runs']:
    for key in ('run_key', 'source_path'):
        row[key] = prefix + row[key]
    for evidence_file in row.get('evidence', {}).get('files', []):
        evidence_file['path'] = prefix + evidence_file['path']
    for video in row.get('videos', []):
        video['path'] = prefix + video['path']
with log.open('rb') as stream:
    stream.seek(max(0, log.stat().st_size - 24000))
    tail = stream.read().decode('utf-8', 'replace')
(workspace / 'dashboard-outcome.json').write_text(json.dumps({'codes': codes, 'error': error}, indent=2))
print(json.dumps({'bundle': bundle, 'error': error, 'stopped': stopped, 'logs': tail, 'workspace': workspace.name, 'slot_plan': slot_plan}, ensure_ascii=True, allow_nan=False))
'''


def execute(source, request, identifier, timeout, episode_timeout):
    directory = Path(__file__).resolve().parent
    collector = (directory / 'collector.py').read_text().rsplit("if __name__ == '__main__':", 1)[0]
    program = (collector + '\nimport sys\nimport time\nCAPABILITY = ' + repr(CAPABILITY) + '\n' + inspect.getsource(source_command) + '\n' + inspect.getsource(parallel_capability) + '\n' + inspect.getsource(plan_frozen_slots) + '\n' + inspect.getsource(verify_kit) + '\n' + inspect.getsource(verify_result_artifacts) + '\n' + HELPER).encode()
    remote_request = {key: value for key, value in request.items() if key != 'note'}
    parameters = json.dumps({'source': source, 'request': remote_request, 'id': identifier, 'timeout': timeout, 'episode_timeout': episode_timeout,
                             'frozen_launcher': str(directory / 'frozen_evaluate.py')}, ensure_ascii=True)
    if len(parameters.encode()) > 120000:
        raise ValueError('Evaluation source or slot-coverage metadata exceeds safe per-task transport limit')
    command = ['python3', '-I', '-B', '-', parameters]
    if source.get('ssh'):
        ssh = shutil.which('ssh')
        if not ssh:
            raise OSError('OpenSSH is not installed')
        command = [ssh, *managed_options(source['ssh']), '-T', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=10', '-oClearAllForwardings=yes', '--', source['ssh'], shlex.join(command)]
    else:
        command[0] = sys.executable
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    output, diagnostics = bytearray(), bytearray()
    sent = 0
    deadline = time.monotonic() + timeout + 180
    try:
        with selectors.DefaultSelector() as selector:
            for stream, mode, label in ((process.stdin, selectors.EVENT_WRITE, 'in'), (process.stdout, selectors.EVENT_READ, 'out'), (process.stderr, selectors.EVENT_READ, 'err')):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, mode, label)
            while selector.get_map():
                if time.monotonic() >= deadline:
                    raise TimeoutError('Evaluation transport exceeded its bounded timeout')
                for key, _ in selector.select(.5):
                    stream = key.fileobj
                    if key.data == 'in':
                        try:
                            sent += os.write(stream.fileno(), program[sent:sent + 65536])
                        except BrokenPipeError:
                            sent = len(program)
                        if sent >= len(program):
                            selector.unregister(stream)
                            stream.close()
                    else:
                        chunk = os.read(stream.fileno(), 65536)
                        if not chunk:
                            selector.unregister(stream)
                        elif key.data == 'out':
                            output.extend(chunk)
                            if len(output) > MAX_OUTPUT:
                                raise ValueError('Job metadata exceeded 16 MiB')
                        else:
                            diagnostics.extend(chunk)
                            if len(diagnostics) > 65536:
                                raise ValueError('Job diagnostics exceeded 64 KiB')
        code = process.wait(timeout=5)
        if code:
            raise RuntimeError('Evaluation helper failed: ' + diagnostics.decode('utf-8', 'replace')[-3000:])
        return json.loads(output)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if not stream.closed:
                stream.close()


class EvaluationManager:
    def __init__(self, store, pulls):
        self.store, self.pulls = store, pulls
        self.lock = threading.RLock()
        self.jobs, self.active = {}, set()
        if not getattr(self, 'source_runner', False):
            from eval_detached import CentralJobs
            self.detached = CentralJobs(self)

    def descriptions(self):
        with self.pulls.lock:
            return [{'id': host, 'models': [{'id': model, 'label': model} for model in sorted(source['evaluation']['models'])]} for host, source in sorted(self.pulls.sources.items()) if source.get('evaluation')]

    def gpus(self, host, model=None):
        if not isinstance(host, str):
            raise ValueError('host must name a configured evaluation host')
        with self.pulls.lock:
            source = copy.deepcopy(self.pulls.sources.get(host))
        if not source or not source.get('evaluation'):
            raise ValueError('Unknown evaluation host')
        cards = gpu_inventory(source)
        capability = {'supported': False, 'reason': 'Select a model to verify parallel episode support'}
        if model is not None:
            if not isinstance(model, str) or model not in source['evaluation']['models']:
                raise ValueError('Unknown configured model')
            capability = parallel_capability(source, source['evaluation']['models'][model])
        for card in cards:
            card['recommended_parallelism'] = recommended_parallelism(card) if capability['supported'] else None
        result = {'host': host, 'gpus': cards, 'parallel_supported': bool(capability['supported'])}
        if model is not None:
            result['model'] = model
        if not capability['supported']:
            result['parallel_reason'] = capability.get('reason', 'Parallel episodes are unavailable')
        return result

    def get(self, identifier):
        with self.lock:
            if identifier not in self.jobs:
                raise LookupError('Evaluation job not found')
            return copy.deepcopy(self.jobs[identifier])

    def list(self):
        with self.lock:
            return [copy.deepcopy(job) for job in reversed(list(self.jobs.values()))]

    def start(self, request):
        allowed = {'host', 'model', 'task', 'tasks', 'gpus', 'episodes', 'max_seconds', 'note', 'model_version', 'initialization', 'parallelism', 'fill_missing_slots'}
        if not isinstance(request, dict) or set(request) - allowed or not {'host', 'model'} <= set(request) or ('task' in request) == ('tasks' in request):
            raise ValueError('Expected host, model, Main task, episodes, max_seconds and optional note')
        initialization = request.get('initialization', 'official')
        if initialization not in ('official', 'random'):
            raise ValueError('initialization must be official or random')
        request = dict({'episodes': 20 if initialization == 'official' else 1, 'max_seconds': 180,
                        'note': '', 'model_version': '', 'fill_missing_slots': False, 'initialization': initialization, 'parallelism': 1}, **request)
        if type(request['fill_missing_slots']) is not bool:
            raise ValueError('fill_missing_slots must be boolean')
        if request['fill_missing_slots']:
            if initialization != 'official':
                raise ValueError('Filling missing slots requires official frozen initialization')
            request['episodes'] = 20
        if type(request['parallelism']) is not int or not 1 <= request['parallelism'] <= 4:
            raise ValueError('parallelism must be an integer from 1 to 4')
        if type(request['episodes']) is not int or not 1 <= request['episodes'] <= 20:
            raise ValueError('episodes must be an integer from 1 to 20')
        seconds = request['max_seconds']
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or not .02 <= seconds <= 180 or abs(round(seconds * 50) / 50 - seconds) > 1e-8:
            raise ValueError('max_seconds must be 0.02–180 and align to a 50 Hz control tick')
        if initialization == 'official' and seconds != 180:
            raise ValueError('Official frozen slots use a 180-second simulation horizon')
        if not isinstance(request['note'], str) or len(request['note']) > 20000:
            raise ValueError('note must be a string of at most 20000 characters')
        version = request['model_version']
        if not isinstance(version, str) or len(version.strip()) > 120 or any(ord(c) < 32 or c in '\x7f\u0085\u2028\u2029' for c in version):
            raise ValueError('model_version must be single-line text of at most 120 characters')
        request['model_version'] = version.strip()
        if any(not isinstance(request[key], str) for key in ('host', 'model')):
            raise ValueError('Host, model and task must be strings')
        with self.pulls.lock:
            source = copy.deepcopy(self.pulls.sources.get(request['host']))
        if not source or request['model'] not in source.get('evaluation', {}).get('models', {}):
            raise ValueError('Unknown evaluation host or configured model')
        tasks = {row.get('task_id') for row in self.store.catalog.get('tasks', []) if str(row.get('suite', '')).lower() == 'main'}
        selected = request.get('tasks', [request.get('task')])
        if not isinstance(selected, list) or not selected or len(selected) > len(tasks) or any(not isinstance(task, str) or task not in tasks for task in selected) or len(set(selected)) != len(selected):
            raise ValueError('Select distinct official Main task IDs in execution order')
        if 'tasks' in request and 'gpus' not in request:
            raise ValueError('A task queue requires selected physical GPUs')
        devices = None
        if 'gpus' in request:
            indices = request['gpus']
            if not isinstance(indices, list) or not indices or len(indices) > 64 or any(type(index) is not int or index < 0 for index in indices) or len(set(indices)) != len(indices):
                raise ValueError('Select distinct nonnegative physical GPU indices')
            inventory = {card['id']: card for card in gpu_inventory(source)}
            if any(index not in inventory for index in indices):
                raise ValueError('Selected physical GPU does not exist on this host')
            devices = [inventory[index] for index in indices]
        if request['parallelism'] > 1:
            if initialization != 'official' or not devices:
                raise ValueError('Parallel episodes require official frozen slots and selected physical GPUs')
            capability = parallel_capability(source, source['evaluation']['models'][request['model']])
            if not capability['supported']:
                raise ValueError(capability.get('reason', 'Parallel episodes are unavailable'))
        if request['fill_missing_slots']:
            request['_coverage_candidates'] = self.coverage_candidates(request['host'], selected)
        with self.store.lock, self.lock:
            if request['host'] in self.active:
                raise PullBusyError('This host already has an active evaluation')
            identifier = uuid.uuid4().hex
            mode = 'official frozen slots' if initialization == 'official' else 'fresh randomized starts'
            public_request = {key: value for key, value in request.items() if not key.startswith('_')}
            self.jobs[identifier] = dict(public_request, id=identifier, status='queued', created_at=clock(), logs=['Queued Main evaluation with ' + mode])
            if devices is not None:
                self.jobs[identifier].update(tasks=selected, task_results=[dict(task=task, gpu=None, status='queued', runs=0) for task in selected], workers=[dict(gpu=card['id'], status='queued') for card in devices])
            self.active.add(request['host'])
            self.jobs[identifier].update(tasks=selected, tmux_session='dojo-' + identifier, execution='tmux')
            self.jobs[identifier].setdefault('task_results', [dict(task=task, gpu=None, status='queued', runs=0) for task in selected])
            self.jobs[identifier].setdefault('workers', [])
            if request['fill_missing_slots']:
                self.jobs[identifier]['logs'].append('Filling only missing official slots; checking checkpoint and official state bytes on execution host')
            self.detached.create(identifier, source, request, devices)
            return self.get(identifier)

    def coverage_candidates(self, host, tasks):
        selected = set(tasks)
        candidates = {}
        with self.store.lock, self.store.connect() as db:
            rows = db.execute("SELECT r.payload FROM runs r WHERE r.host=? AND r.suite='Main' AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=r.host AND t.suite=r.suite AND t.run_key=r.run_key) ORDER BY r.id DESC LIMIT 20001", (host,)).fetchall()
        if len(rows) > 20000:
            raise ValueError('Too many source runs to verify slot coverage; narrow the registry first')
        for record in rows:
            row = json.loads(record['payload'])
            evidence = row.get('evidence', {})
            slot = evidence.get('frozen_slot')
            if (row.get('host') != host or row.get('suite') != 'Main' or row.get('task') not in selected
                    or type(row.get('success')) is not bool or str(row.get('status', '')).upper() in ('ERROR', 'RUNNING', 'STOPPED', 'QUEUED')
                    or str(row.get('verdict', '')).upper() in ('REVIEW', 'ERROR', 'UNAVAILABLE', 'UNMEASURABLE', 'RECORD_REVIEW')
                    or row.get('protocol') != 'phase-completion-v1-20261203' or row.get('observer_revision') != 'main-grid-v2'
                    or evidence.get('kind') != 'rollout' or row.get('commit') != FROZEN_PIN
                    or row.get('initialization') != 'official_frozen_slots' or row.get('max_sim_seconds') != 180
                    or evidence.get('policy_seed_mode') != 'reference_master_seed' or row.get('seed') != '20261201'
                    or type(slot) is not int or not 0 <= slot < 20):
                continue
            checkpoint, initial = row.get('checkpoint'), evidence.get('initial_state_sha256')
            manifest = evidence.get('initial_state_manifest_sha256')
            if not all(isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) for value in (checkpoint, initial, manifest)):
                continue
            key = (row['task'], slot, checkpoint, initial, manifest)
            candidates[key] = dict(task=row['task'], slot=slot, checkpoint=checkpoint, initial_state_sha256=initial, initial_state_manifest_sha256=manifest)
        return list(candidates.values())

    def stop(self, identifier, request):
        if request != {}:
            raise ValueError('Expected empty JSON object')
        return self.detached.stop(identifier)

    def run(self, identifier, source, request, task_result=None):
        with self.lock:
            job = self.jobs[identifier] if task_result is None else task_result
            job.setdefault('logs', [])
            job.update(status='running', started_at=clock())
            job['logs'].append('Preparing isolated job workspace; original runtime and physics settings retained')
        try:
            episode_timeout = min(1800, max(300, int(request['max_seconds'] * 8)))
            timeout = 600 + request['episodes'] * episode_timeout * 2
            if request.get('fill_missing_slots'):
                request = dict(request, _coverage_candidates=[row for row in request.get('_coverage_candidates', []) if row.get('task') == request['task']])
            result = execute(source, request, identifier, timeout, episode_timeout)
            bundle = result['bundle']
            plan = result.get('slot_plan')
            expected_slots = set(plan['scheduled_slots']) if request.get('fill_missing_slots') and plan else set(range(request['episodes']))
            if plan:
                with self.lock:
                    for target in ([job, self.jobs[identifier]['task_results'][0]] if task_result is None else [job]):
                        target.update(plan)
                    job['logs'].append('Covered official slots: ' + str(plan['covered_slots']) + '; scheduled slots: ' + str(plan['scheduled_slots']))
                    if plan['no_op']:
                        job['logs'].append('All 20 official slots already covered; no evaluation launched')
            bundle['runs'], rejected = select_importable_runs(bundle.get('runs', []), request, expected_slots, plan)
            if rejected:
                with self.lock:
                    job['logs'].extend(('Skipped unverified result: ' + reason) for reason in rejected[:150])
            imported = (self.store.import_bytes(json.dumps(bundle, ensure_ascii=False, allow_nan=False).encode(), 'evaluation:' + identifier)
                        if bundle['runs'] else dict(runs=0, inserted=0, updated=0, unchanged=0))
            note = request['note']
            if note:
                with self.store.lock, self.store.connect() as db:
                    for row in bundle['runs']:
                        db.execute("UPDATE runs SET note=CASE WHEN note='' THEN ? ELSE substr(note || char(10) || ?,1,20000) END,note_updated_at=? WHERE host=? AND suite=? AND run_key=?", (note, note, clock(), row['host'], row['suite'], row['run_key']))
            error = result.get('error')
            genuine = [row for row in bundle['runs'] if row.get('evidence', {}).get('kind') == 'rollout']
            if not error and (len(genuine) < len(expected_slots) or any(str(row.get('status', '')).upper() == 'ERROR' for row in genuine)):
                error = 'Official evaluation did not produce all requested non-preflight rollout results'
            if request.get('fill_missing_slots') and not error and any(type(row.get('success')) is not bool for row in genuine):
                error = 'Scheduled official slots remain unjudged or REVIEW; rerun fill after inspecting these results'
            with self.lock:
                job.update(status='stopped' if result.get('stopped') else (('partial' if bundle['runs'] else 'error') if error else 'completed'), imported=imported, runs=len(bundle['runs']), workspace=result.get('workspace'))
                job['logs'].extend(result.get('logs', '').splitlines()[-150:])
                if error:
                    job['error'] = error
        except Exception as exc:
            with self.lock:
                job.update(status='error', error=str(exc)[:4000])
                job['logs'].append('Original job workspace and official CLI outputs are retained on the source host')
        finally:
            with self.lock:
                job['finished_at'] = clock()
                if task_result is None:
                    self.active.discard(request['host'])

    def run_queue(self, identifier, source, request, devices):
        with self.lock:
            job = self.jobs[identifier]
            job.update(status='running', started_at=clock())
        count = min(len(devices), len(job['task_results']))
        next_index = count
        with self.lock:
            for slot, card in enumerate(devices):
                if slot < count:
                    row = job['task_results'][slot]
                    row.update(gpu=card['id'], status='queued')
                    job['workers'][slot].update(status='queued', task=row['task'])
                else:
                    job['workers'][slot].update(status='idle')

        def worker(slot):
            nonlocal next_index
            card = devices[slot]
            index = slot if slot < count else None
            while index is not None:
                if getattr(self, 'stop_file', None) and self.stop_file.exists():
                    break
                with self.lock:
                    row = job['task_results'][index]
                    row.update(gpu=card['id'], status='running')
                    job['workers'][slot].update(status='running', task=row['task'])
                single = {key: value for key, value in request.items() if key not in ('tasks', 'gpus')}
                single.update(task=row['task'], gpu_device=card)
                self.run(identifier + '-' + str(index + 1), source, single, row)
                with self.lock:
                    job['logs'].extend(('[' + row['task'] + ' / GPU ' + str(card['id']) + '] ' + line) for line in row.pop('logs', []))
                    job['logs'] = job['logs'][-500:]
                    if next_index < len(job['task_results']):
                        index = next_index
                        next_index += 1
                    else:
                        index = None
            with self.lock:
                job['workers'][slot].update(status='completed' if slot < count else 'idle')
                job['workers'][slot].pop('task', None)

        try:
            threads = [threading.Thread(target=worker, args=(slot,), daemon=True) for slot in range(len(devices))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            with self.lock:
                rows = job['task_results']
                failures = [row for row in rows if row['status'] != 'completed']
                if getattr(self, 'stop_file', None) and self.stop_file.exists():
                    for row in rows:
                        if row['status'] == 'queued':
                            row['status'] = 'skipped'
                    for worker_state in job['workers']:
                        worker_state['status'] = 'stopped'
                        worker_state.pop('task', None)
                    job.update(status='stopped', runs=sum(row.get('runs', 0) for row in rows))
                    return
                job.update(status='completed' if not failures else ('partial' if any(row['status'] in ('completed', 'partial') for row in rows) else 'error'), runs=sum(row.get('runs', 0) for row in rows))
                if failures:
                    job['error'] = str(len(failures)) + ' task(s) failed; inspect task_results'
        except Exception as exc:
            with self.lock:
                job.update(status='error', error=str(exc)[:4000])
        finally:
            with self.lock:
                job['finished_at'] = clock()
                self.active.discard(request['host'])
