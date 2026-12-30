"""Trusted detached evaluation transport and durable central job recovery.

Only administrator-registered sources and server-generated job IDs enter paths or
argv. A tmux server dedicated to this application owns whole-batch runners.
"""
import copy
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from pull_sources import MAX_OUTPUT, clock

SOCKET = 'dojo-evaluations'
TERMINAL = {'completed', 'partial', 'error', 'stopped'}
FILES = ('eval_jobs.py', 'eval_detached.py', 'collector.py', 'pull_sources.py', 'frozen_evaluate.py', 'experiments/shared_policy/run.py', 'experiments/shared_policy/shared_policy_worker.py')

# This read-only snapshot travels with each poll, including for already staged runners.
PROGRESS_READER = r'''
def active_progress(root, identifier, state):
    import itertools, json, math, pathlib, re
    root = pathlib.Path(root)
    snapshots = []
    rows = state.get('task_results', [])
    indexed = bool(state.get('workers'))
    for index, row in enumerate(rows[:128]):
        if row.get('status') in ('completed', 'partial', 'error', 'stopped', 'skipped'):
            continue
        if row.get('status') != 'running' and not (not indexed and state.get('status') in ('running', 'stopping')):
            continue
        workspace = root / ('evaluation-' + identifier + ('-' + str(index + 1) if indexed else ''))
        snapshot = dict(workspace=workspace.name, task=row.get('task'), gpu=row.get('gpu'),
                        status=row.get('status'), run='', values={}, completed_runs=0,
                        total_runs=len(row['scheduled_slots']) if isinstance(row.get('scheduled_slots'), list) else state.get('episodes', 0), parallelism=state.get('parallelism', 1))
        if state.get('fill_missing_slots'):
            plan_file = workspace / 'dashboard-slot-plan.json'
            try:
                if not plan_file.is_symlink() and plan_file.is_file() and plan_file.stat().st_size <= 65536:
                    plan = json.loads(plan_file.read_text())
                    covered, scheduled = plan.get('covered_slots'), plan.get('scheduled_slots')
                    if (isinstance(covered, list) and isinstance(scheduled, list)
                            and all(type(slot) is int and 0 <= slot < 20 for slot in covered + scheduled)
                            and len(covered + scheduled) == 20 and set(covered + scheduled) == set(range(20))):
                        snapshot.update(covered_slots=covered, scheduled_slots=scheduled, no_op=not scheduled, total_runs=len(scheduled))
            except (OSError, ValueError, TypeError):
                pass
        candidates = []
        completed = set()
        failed_attempts = 0
        if workspace.is_dir() and not workspace.is_symlink():
            runs = workspace / 'runs'
            if not runs.is_symlink():
                for run in itertools.islice(runs.glob('*'), 512):
                    if not run.is_dir() or run.is_symlink():
                        continue
                    result = run / 'result.json'
                    if result.is_file():
                        try:
                            if result.is_symlink() or result.stat().st_size > 4 << 20:
                                continue
                            summary = json.loads(result.read_text())
                            if summary.get('status') == 'ERROR' or summary.get('error'):
                                failed_attempts += 1
                            else:
                                slot_id = summary.get('frozen_slot')
                                completed.add(slot_id if type(slot_id) is int else run.name)
                        except (ValueError, AttributeError, OSError):
                            pass
                        continue
                    file = run / 'progress.json'
                    try:
                        if file.is_symlink() or file.stat().st_size > 65536:
                            continue
                        with file.open('rb') as stream:
                            raw = stream.read(65537)
                        if len(raw) > 65536:
                            continue
                        value = json.loads(raw)
                        if not isinstance(value, dict):
                            continue
                        clean = {}
                        for k, v in list(value.items())[:32]:
                            if not isinstance(v, (str, int, float, bool, type(None))) or len(str(v)) > 500 or (isinstance(v, float) and not math.isfinite(v)):
                                continue
                            key = re.sub(r'[^A-Za-z0-9_.-]', '_', str(k))[:80]
                            clean[key] = ''.join(c for c in v if ord(c) >= 32) if isinstance(v, str) else v
                        slot = re.search(r'-slot-(\d{2})$', run.name)
                        if slot and 0 <= int(slot[1]) < 20:
                            clean['frozen_slot'] = int(slot[1])
                        candidates.append((file.stat().st_mtime_ns, run.name, clean))
                    except (ValueError, OSError):
                        continue
        snapshot['completed_runs'] = len(completed)
        snapshot['failed_attempts'] = failed_attempts
        candidates.sort(key=lambda value: (value[1][-2:] if re.search(r'-slot-\d{2}$', value[1]) else '99', value[1]))
        snapshot['active_runs'] = [dict(run=name, values=values) for _, name, values in candidates]
        if candidates:
            _, snapshot['run'], latest = max(candidates, key=lambda value: (value[0], value[1]))
            snapshot['values'] = dict(latest)
            if snapshot['completed_runs'] < snapshot['total_runs']:
                snapshot['values']['current_episode'] = snapshot['completed_runs'] + 1
        snapshots.append(snapshot)
    return snapshots
'''
exec(PROGRESS_READER)

# Included in every read, so previously staged runners also gain live checks.
LIVENESS_READER = r'''
def runtime_liveness(folder, identifier):
    import datetime, os, pathlib, shutil, subprocess, time
    tmux_alive = None
    reasons = []
    tmux = shutil.which('tmux')
    if tmux:
        try:
            probe = subprocess.run([tmux, '-L', 'dojo-evaluations', 'has-session', '-t', '=dojo-' + identifier], capture_output=True, text=True, timeout=5)
            if probe.returncode == 0:
                tmux_alive = True
            elif probe.returncode == 1 and any(text in probe.stderr.lower() for text in ('no server running', 'no sessions', "can't find session", 'no such file')):
                tmux_alive = False
            else:
                reasons.append('tmux probe failed: ' + probe.stderr[-300:])
        except (OSError, subprocess.TimeoutExpired) as exc:
            reasons.append('tmux probe unavailable: ' + str(exc)[:300])
    else:
        reasons.append('tmux executable unavailable')
    processes = []
    process_alive = None
    try:
        proc = pathlib.Path('/proc')
        if not proc.is_dir():
            raise OSError('/proc is unavailable')
        uncertain = False
        script = str(folder / 'eval_detached.py').encode()
        folder_arg = str(folder).encode()
        for entry in proc.iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                if entry.stat().st_uid != os.getuid():
                    continue
                args = (entry / 'cmdline').read_bytes().split(b'\0')
                if script not in args or folder_arg not in args:
                    continue
                stat = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
                if stat[0] not in ('Z', 'X'):
                    processes.append(int(entry.name))
            except FileNotFoundError:
                continue
            except (OSError, ValueError, IndexError):
                uncertain = True
        process_alive = True if processes else (None if uncertain else False)
        if uncertain and not processes:
            reasons.append('process visibility incomplete')
    except OSError as exc:
        reasons.append('process probe unavailable: ' + str(exc)[:300])
    starting = tmux_alive is True and process_alive is False and time.time() - folder.stat().st_mtime < 10
    state = 'alive' if process_alive is True else ('exited' if process_alive is False and (tmux_alive is False or (tmux_alive is True and not starting)) else 'unknown')
    return dict(state=state, checked_at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'), tmux_alive=tmux_alive, process_alive=process_alive, process_count=len(processes), process_pids=sorted(processes), reason='; '.join(reasons) or ('Runner process found' if process_alive else 'Waiting for runner startup' if starting else 'Runner process is absent'))
'''

BOOTSTRAP = PROGRESS_READER + LIVENESS_READER + r'''
import json, os, pathlib, shutil, subprocess, sys
p = json.load(sys.stdin)
root = pathlib.Path(p['root']).resolve(strict=True)
base = root / '.dojo-evaluations'
base.mkdir(mode=0o700, exist_ok=True)
if base.is_symlink():
    raise RuntimeError('Evaluation job directory cannot be a symlink')
folder = base / p['id']
action = p['action']
if action == 'launch':
    tmux = shutil.which('tmux')
    if not tmux:
        raise RuntimeError('tmux is not installed on the execution host')
    folder.mkdir(mode=0o700, exist_ok=False)
    for name, body in p['files'].items():
        relative = pathlib.PurePosixPath(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise RuntimeError('Invalid trusted runner path')
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(body)
    (folder / 'payload.json').write_text(json.dumps(p['payload']))
    import shlex
    command = shlex.join([sys.executable, '-I', '-B', str(folder / 'eval_detached.py'), str(folder)])
    command += ' > ' + shlex.quote(str(folder / 'runner.log')) + ' 2>&1'
    result = subprocess.run([tmux, '-f', '/dev/null', '-L', 'dojo-evaluations', 'new-session', '-d', '-s', 'dojo-' + p['id'], command], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise RuntimeError('tmux launch failed: ' + result.stderr[-2000:])
    print('{}')
elif action == 'stop':
    if not folder.is_dir() or folder.is_symlink():
        raise RuntimeError('Source evaluation folder is unavailable')
    (folder / 'stop').touch(mode=0o600)
    print('{}')
elif action == 'read':
    if not folder.is_dir() or folder.is_symlink():
        raise RuntimeError('Source evaluation folder is unavailable')
    result = {'state': None, 'outcomes': {}}
    state = folder / 'state.json'
    if state.exists():
        if state.stat().st_size > 1024 * 1024:
            raise RuntimeError('Source state exceeds 1 MiB')
        result['state'] = json.loads(state.read_text())
        result['state']['progress'] = active_progress(root, p['id'], result['state'])
    pending = [file for file in sorted(folder.glob('outcome-*.json')) if file.name not in p.get('receipts', [])]
    result['pending_outcomes'] = len(pending) > 1
    for file in pending[:1]:
        if file.name not in p.get('receipts', []):
            if file.stat().st_size > 16 * 1024 * 1024:
                raise RuntimeError('Source outcome exceeds 16 MiB')
            result['outcomes'][file.name] = json.loads(file.read_text())
    log = folder / 'runner.log'
    if log.exists():
        with log.open('rb') as stream:
            stream.seek(max(0, log.stat().st_size - 12000))
            result['runner_log'] = stream.read().decode('utf-8', 'replace')
    result['liveness'] = runtime_liveness(folder, p['id'])
    result['alive'] = result['liveness']['state'] == 'alive'
    print(json.dumps(result, ensure_ascii=True, allow_nan=False))
'''


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=True, allow_nan=False))
    temporary.replace(path)


def transport(source, identifier, action, **values):
    from eval_jobs import source_command
    if not re.fullmatch('[a-f0-9]{32}', identifier):
        raise ValueError('Invalid evaluation ID')
    payload = dict(root=source['root'], id=identifier, action=action, **values)
    command = source_command(source, ['python3' if source.get('ssh') else sys.executable, '-I', '-B', '-c', BOOTSTRAP])
    result = subprocess.run(command, input=json.dumps(payload), capture_output=True, text=True, timeout=25)
    if source.get('ssh') and result.returncode == 255:
        raise ConnectionError('Execution host is unreachable: ' + result.stderr[-3000:])
    if result.returncode:
        raise RuntimeError('Execution host ' + action + ' failed: ' + result.stderr[-3000:])
    if len(result.stdout) > MAX_OUTPUT:
        raise ValueError('Execution host metadata exceeds 16 MiB')
    return json.loads(result.stdout)


class CentralJobs:
    def __init__(self, manager):
        self.manager = manager
        self.poll_lock = threading.Lock()
        self.sources, self.receipts, self.launching = {}, {}, set()
        with manager.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS evaluation_jobs (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS evaluation_notes (job_id TEXT, host TEXT, suite TEXT, run_key TEXT, PRIMARY KEY(job_id,host,suite,run_key))')
            for row in db.execute('SELECT id,payload FROM evaluation_jobs ORDER BY rowid'):
                saved = json.loads(row['payload'])
                identifier = row['id']
                manager.jobs[identifier] = saved['job']
                self.sources[identifier] = saved['source']
                self.receipts[identifier] = saved.get('receipts', [])
                saved['job']['result_revision'] = len(self.receipts[identifier])
                if saved['job']['status'] not in TERMINAL:
                    manager.active.add(saved['job']['host'])
        threading.Thread(target=self.monitor, daemon=True).start()

    def save(self, identifier):
        manager = self.manager
        with manager.lock, manager.store.connect() as db:
            payload = dict(job=manager.jobs[identifier], source=self.sources[identifier], receipts=self.receipts[identifier])
            db.execute('INSERT OR REPLACE INTO evaluation_jobs(id,payload) VALUES (?,?)', (identifier, json.dumps(payload, allow_nan=False)))

    def create(self, identifier, source, request, devices):
        self.sources[identifier], self.receipts[identifier] = source, []
        self.launching.add(identifier)
        self.save(identifier)
        # Return the authenticated, durably indexed job immediately; SSH/tmux
        # startup runs independently with bounded transport and visible errors.
        threading.Thread(target=self.launch, args=(identifier, source, request, devices), daemon=True).start()

    def launch(self, identifier, source, request, devices):
        try:
            folder = Path(__file__).resolve().parent
            files = {name: (folder / name).read_text() for name in FILES}
            execution_source = copy.deepcopy(source)
            execution_source.pop('ssh', None)
            remote_request = {key: value for key, value in request.items() if key != 'note'}
            with self.manager.lock:
                job = {key: copy.deepcopy(value) for key, value in self.manager.jobs[identifier].items() if key != 'note'}
            self.configured_source(identifier)
            transport(source, identifier, 'launch', files=files, payload=dict(source=execution_source, request=remote_request, devices=devices, job=job))
            if self.manager.jobs[identifier].get('stop_requested_at'):
                transport(source, identifier, 'stop')
            with self.manager.lock:
                self.manager.jobs[identifier]['logs'].append('Detached batch launched on execution host in tmux session dojo-' + identifier)
        except (subprocess.TimeoutExpired, ConnectionError) as exc:
            with self.manager.lock:
                self.manager.jobs[identifier].update(status='unknown', connection_error=str(exc)[:3000], error='Launch transport unavailable; checking source status before any retry', liveness=dict(state='unknown', checked_at=clock(), tmux_alive=None, process_alive=None, process_count=None, reason=str(exc)[:1000], execution_host='ssh' if source.get('ssh') else 'local'))
        except Exception as exc:
            with self.manager.lock:
                job = self.manager.jobs[identifier]
                job.update(status='error', error=str(exc)[:4000], finished_at=clock(), source_synced=True)
                self.manager.active.discard(job['host'])
        self.launching.discard(identifier)
        self.save(identifier)

    def configured_source(self, identifier):
        source = self.sources[identifier]
        with self.manager.pulls.lock:
            current = self.manager.pulls.sources.get(self.manager.jobs[identifier]['host'])
            if not current or not current.get('evaluation') or any(current.get(key) != source.get(key) for key in ('root', 'ssh')):
                raise RuntimeError('Execution host registration is absent or changed; job retained without contacting the old host')
        return copy.deepcopy(source)

    def stop(self, identifier):
        manager = self.manager
        with manager.lock:
            if identifier not in manager.jobs:
                raise LookupError('Evaluation job not found')
            job = manager.jobs[identifier]
            if job['status'] in TERMINAL:
                return copy.deepcopy(job)
            source = self.configured_source(identifier)
        # Persist intent before transport so a dashboard restart retries delivery.
        with manager.lock:
            job['stop_requested_at'] = clock()
            self.save(identifier)
        if identifier not in self.launching:
            transport(source, identifier, 'stop')
        with manager.lock:
            job.update(status='stopping', stop_requested_at=clock())
            job['logs'].append('Stop requested: queued tasks will be skipped; active official CLI receives its cleanup signal')
            self.save(identifier)
            return copy.deepcopy(job)

    def import_outcome(self, identifier, name, bundle):
        manager = self.manager
        job = manager.jobs[identifier]
        if any(row.get('host') != job['host'] or row.get('suite') != 'Main' or row.get('task') not in job['tasks'] for row in bundle.get('runs', [])):
            raise ValueError('Unexpected detached result identity')
        imported = manager.store.import_bytes(json.dumps(bundle, ensure_ascii=False, allow_nan=False).encode(), 'evaluation:' + identifier + ':' + name)
        if job.get('note'):
            with manager.store.lock, manager.store.connect() as db:
                for row in bundle.get('runs', []):
                    changed = db.execute('INSERT OR IGNORE INTO evaluation_notes VALUES (?,?,?,?)', (identifier, row['host'], row['suite'], row['run_key'])).rowcount
                    if changed:
                        db.execute("UPDATE runs SET note=CASE WHEN note='' THEN ? ELSE substr(note || char(10) || ?,1,20000) END,note_updated_at=? WHERE host=? AND suite=? AND run_key=?", (job['note'], job['note'], clock(), row['host'], row['suite'], row['run_key']))
        job['imported'] = imported
        self.receipts[identifier].append(name)
        job['result_revision'] = len(self.receipts[identifier])
        self.save(identifier)

    def refresh(self, identifier):
        manager = self.manager
        with manager.lock:
            job = manager.jobs[identifier]
            # Keep completed imports discoverable after restart. An initially
            # queued job may still be uploading, so wait for launch acknowledgement.
            legacy_exit = (job.get('error') or '').startswith('Detached runner exited before final state') and 'liveness' not in job
            if identifier in self.launching or (job['status'] in TERMINAL and job.get('source_synced') and not legacy_exit):
                return
            receipts = list(self.receipts[identifier])
        try:
            source = self.configured_source(identifier)
            if job.get('stop_requested_at') and job['status'] not in TERMINAL:
                transport(source, identifier, 'stop')
            response = transport(source, identifier, 'read', receipts=receipts)
            with manager.store.lock, manager.lock:
                state = response.get('state')
                liveness = response.get('liveness', dict(state='alive' if response.get('alive') else 'exited', tmux_alive=response.get('alive'), process_alive=None, checked_at=clock()))
                job['liveness'] = dict(liveness, execution_host='ssh' if source.get('ssh') else 'local')
                job.pop('connection_error', None)
                job['last_seen_at'] = clock()
                if state:
                    if 'error' not in state:
                        job.pop('error', None)
                    for key in ('status', 'started_at', 'finished_at', 'task_results', 'workers', 'logs', 'runs', 'error', 'workspace', 'progress'):
                        if key in state:
                            job[key] = state[key]
                    if job.get('stop_requested_at') and job['status'] not in TERMINAL:
                        job['status'] = 'stopping'
                    job.pop('connection_error', None)
                    job['last_seen_at'] = clock()
                    job['last_status'] = state['status']
                for name, bundle in response.get('outcomes', {}).items():
                    if not re.fullmatch(r'outcome-[a-f0-9]+(?:-[0-9]+)?\.json', name):
                        raise ValueError('Invalid outcome filename')
                    self.import_outcome(identifier, name, bundle)
                if liveness['state'] == 'exited' and (not state or state.get('status') not in TERMINAL):
                    job.update(status='error', failure_kind='unexpected_exit', error='Detached runner exited before final state; inspect retained source logs', finished_at=clock())
                    for row in job.get('task_results', []):
                        if row.get('status') not in TERMINAL and row.get('status') != 'skipped':
                            row.update(status='skipped' if row.get('status') == 'queued' else 'error', failure_kind='unexpected_exit', error='Detached runner exited before task completion', finished_at=job['finished_at'])
                    for worker in job.get('workers', []):
                        if worker.get('status') not in TERMINAL and worker.get('status') != 'idle':
                            worker.update(status='error')
                            worker.pop('task', None)
                    job['progress'] = []
                    job['logs'] = job.get('logs', []) + response.get('runner_log', '').splitlines()[-100:]
                elif liveness['state'] == 'unknown' and job['status'] not in TERMINAL:
                    job.update(last_status=job['status'] if job['status'] != 'unknown' else job.get('last_status'), status='unknown', connection_error=liveness.get('reason', 'Unable to verify runner liveness'))
                if job['status'] in TERMINAL:
                    job['source_synced'] = not response.get('pending_outcomes', False)
                    manager.active.discard(job['host'])
                self.save(identifier)
        except Exception as exc:
            with manager.lock:
                # Launch failures are already concrete; never erase them with a
                # missing-folder read. Reachability failures remain indexed.
                if job['status'] not in TERMINAL:
                    job.update(last_status=job['status'] if job['status'] != 'unknown' else job.get('last_status'), status='unknown')
                job['connection_error'] = str(exc)[:3000]
                previous = job.get('liveness')
                job['liveness'] = dict(state='unknown', checked_at=clock(), tmux_alive=None, process_alive=None, process_count=None, reason=str(exc)[:1000], execution_host='ssh' if self.sources[identifier].get('ssh') else 'local')
                if previous and previous.get('state') != 'unknown':
                    job['liveness']['last_confirmed'] = previous
                self.save(identifier)

    def monitor(self):
        while True:
            time.sleep(3)
            with self.manager.lock:
                identifiers = list(self.manager.jobs)
            for identifier in identifiers:
                try:
                    with self.poll_lock:
                        self.refresh(identifier)
                except Exception:
                    # One unavailable job must not terminate monitoring others.
                    continue


def source_main(folder):
    # -I deliberately avoids ambient imports; only the explicitly staged trusted
    # package directory is added. No central notes or database are staged.
    sys.path.insert(0, str(folder))
    from eval_jobs import EvaluationManager
    payload = json.loads((folder / 'payload.json').read_text())
    source, request, job = payload['source'], payload['request'], payload['job']
    identifier = job['id']
    request['note'] = ''
    request['_stop_file'] = str(folder / 'stop')

    class OutputStore:
        lock = threading.RLock()
        def import_bytes(self, raw, origin):
            key = origin.split(':', 1)[1]
            bundle = json.loads(raw)
            atomic_json(folder / ('outcome-' + key + '.json'), bundle)
            return {'runs': len(bundle.get('runs', []))}

    class Runner(EvaluationManager):
        source_runner = True

    runner = Runner(OutputStore(), None)
    runner.stop_file = folder / 'stop'
    runner.jobs[identifier] = job
    runner.active.add(request['host'])
    finished = threading.Event()

    def publish():
        with runner.lock:
            state = copy.deepcopy(job)
            if payload['devices'] is None and state.get('task_results'):
                state['task_results'][0].update(status=state['status'], runs=state.get('runs', 0))
            if runner.stop_file.exists() and state['status'] not in TERMINAL:
                state['status'] = 'stopping'
            # Per-task snapshots exclude historical completed runs.
            state['progress'] = active_progress(source['root'], identifier, state)
            for snapshot in state['progress']:
                if 'scheduled_slots' in snapshot:
                    for task_row in state.get('task_results', []):
                        if task_row.get('task') == snapshot.get('task'):
                            for key in ('scheduled_slots', 'covered_slots', 'no_op'):
                                task_row[key] = snapshot[key]
            live_logs = []
            for item in state['progress']:
                workspace = Path(source['root']) / item['workspace']
                log = workspace / 'evaluation.log'
                if log.exists() and not log.is_symlink():
                    with log.open('rb') as stream:
                        stream.seek(max(0, log.stat().st_size - 12000))
                        live_logs.extend(('[' + workspace.name + '] ' + line) for line in stream.read().decode('utf-8', 'replace').splitlines()[-80:])
            state['logs'] = [str(line)[:1500] for line in (state.get('logs', []) + live_logs)[-250:]]
            atomic_json(folder / 'state.json', state)

    def ticker():
        while not finished.wait(1):
            try:
                publish()
            except Exception:
                pass

    publish()
    threading.Thread(target=ticker, daemon=True).start()
    try:
        if payload['devices'] is not None:
            runner.run_queue(identifier, source, request, payload['devices'])
        else:
            if not runner.stop_file.exists():
                runner.run(identifier, source, request)
                job['task_results'][0].update(status=job['status'], runs=job.get('runs', 0))
            else:
                job['task_results'][0]['status'] = 'skipped'
        if runner.stop_file.exists():
            job['status'] = 'stopped'
    except BaseException as exc:
        job.update(status='error', error=str(exc)[:4000], finished_at=clock())
    finally:
        finished.set()
        publish()


if __name__ == '__main__':
    source_main(Path(sys.argv[1]).resolve(strict=True))
