#!/usr/bin/env python3
"""Workspace-only frozen-slot adapter for pinned HumanoidDojo Main Conda CLI.

Usage: python -I -B frozen_evaluate.py --benchmark /repo run [official CLI flags]
Random mode can call the upstream CLI directly, or pass --initial-state-mode random.
The adapter keeps native restore, scoring, timing, and process cleanup unchanged.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import os
import signal
import subprocess
import sys
import tempfile

PIN = '4ff6e0e9dda2a20cf4fe0cf493621d03de362947'
MODE = 'official_frozen_slots'


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError('Unsupported upstream evaluator source: ' + before[:80])
    return text.replace(before, after, 1)


def extend_dense_recorder(code):
    """Add native mutable-state replay for H08 using the official archive ABI."""
    code = replace_once(code, "        self.initial_digest = self.model_digest()", """        self.initial_digest = self.model_digest()
        self.physical = None
        if getattr(type(self), 'retain_mutable_state', False):
            from trajectory_archive import TrajectoryRecorder
            self.physical = TrajectoryRecorder(env, self.path/'physical',\n                **{key: kwargs[key] for key in ('identity', 'case', 'task_spec')})
            self.physical.manifest.update(
                precision='lossless native bytes on every retained 50 Hz frame',
                records_every_physics_step=False, sample_rate_hz=50)
            self.manifest.update(schema='local-50hz-native-physical-v2',
                physical_archive='physical', replay_requires_physical_archive=True)
        self.last_capture = ('scored', 0, 0)""")
    code = replace_once(code, "        if kind == 'inference_state' or kind == 'physics' and global_step % 10:", "        if kind != 'inference_state':\n            self.last_capture = (phase, global_step, scored_step)\n        if kind == 'inference_state' or kind == 'physics' and global_step % 10:")
    # Mutable model and auxiliary arrays can change without advancing data.time.
    # Preserve boundary/terminal anchors even when their timestamps coincide.
    code = replace_once(code, "        if self.times and abs(at-self.times[-1]) < 1e-9:", "        if self.times and abs(at-self.times[-1]) < 1e-9 and (self.physical is None or kind == 'physics'):")
    code = replace_once(code, "        self.states.append(state)", """        if self.physical is not None:
            self.physical.capture(kind='boundary' if kind == 'terminal' else kind,
                                  phase=phase, global_step=global_step, scored_step=scored_step)
        self.last_capture = (phase, global_step, scored_step)
        self.states.append(state)""")
    code = replace_once(code, "    def control(self, index, command, **kwargs):\n        pass", "    def control(self, index, command, **kwargs):\n        if self.physical is not None:\n            self.physical.control(index, command, **kwargs)")
    code = replace_once(code, "        self.inferences.append({key:", "        if self.physical is not None:\n            self.physical.inference(index, **kwargs)\n        self.inferences.append({key:")
    code = replace_once(code, "        self.capture('terminal', 'scored', 0, 0)", """        phase, global_step, scored_step = self.last_capture
        self.capture('terminal', phase, global_step, scored_step)
        if self.physical is not None:
            self.physical.close(finish_reason=finish_reason, error=error)""")
    code = replace_once(code, "        unchanged = self.model_digest() == self.initial_digest", """        unchanged = self.model_digest() == self.initial_digest
        replay_complete = self.physical.manifest['complete'] if self.physical is not None else unchanged""")
    code = replace_once(code, "complete=error is None and unchanged", "complete=error is None and replay_complete")
    code = replace_once(code, "              model_static_fields_unchanged=unchanged, policy_calls=len(self.inferences),", "              model_static_fields_unchanged=unchanged, mutable_state_recorded=self.physical is not None,\n              physical_archive='physical' if self.physical is not None else None, policy_calls=len(self.inferences),")
    code = replace_once(code, "        if not unchanged:", "        if not replay_complete and error is None:")
    code = replace_once(code, "    sys.modules['transport'] =", "    DenseRecorder.retain_mutable_state = request['public_task'] == 'H08'\n    sys.modules['transport'] =")
    return code


def serial_retries(code):
    # Shared launchers have an outer scheduler and their own registration gates.
    # Only retry here for standalone native rollouts.
    code = replace_once(code, 'def main():', """def run_with_retry(case_fn, task, trial, episode_index):
    attempts = 1 if os.environ.get('DOJO_SHARED_REGISTRATION') else 2
    for attempt in range(1, attempts+1):
        result = case_fn()
        if result['status'] != 'ERROR':
            return result
        if not result.get('workers_stopped'):
            raise RuntimeError('Cannot retry before prior workers have stopped')
        if str(result.get('error', '')).startswith('KeyboardInterrupt'):
            raise KeyboardInterrupt()
        print(json.dumps(dict(stage='retry_episode' if attempt < attempts else 'episode_error',
              task=task, slot=trial, episode_index=episode_index, attempt=attempt,
              run=result.get('run'), error=result.get('error'))), flush=True)
    return result


def main():""")
    return replace_once(code, """        for task, trial in cases:
            result = run_case(args, local, model, checkpoint_rows, checkpoint_hash, sim_image, policy_image, task, trial)
            results.append(result)
            if result['status'] == 'ERROR':
                break""", """        for episode_index, (task, trial) in enumerate(cases):
            result = run_with_retry(
                lambda: run_case(args, local, model, checkpoint_rows, checkpoint_hash, sim_image, policy_image, task, trial),
                task, trial, episode_index)
            results.append(result)""")


def build_overlay(benchmark, destination, random_mode=False):
    """Copy evaluator and narrowly adapt selection; never write into upstream."""
    benchmark = Path(benchmark).resolve(strict=True)
    revision = subprocess.check_output(['git', '-C', str(benchmark), 'rev-parse', 'HEAD'], text=True).strip()
    if revision != PIN:
        raise ValueError('Frozen adapter requires pinned benchmark revision ' + PIN)
    # Every tracked evaluator file must match the pinned tree, including staged edits.
    changed = subprocess.check_output(['git', '-C', str(benchmark), 'diff', PIN, '--', 'portable/evaluation'], text=True)
    if changed:
        raise ValueError('Frozen adapter requires unmodified pinned evaluator sources')
    target = Path(destination)/'portable/evaluation'
    files = subprocess.check_output(['git', '-C', str(benchmark), 'ls-tree', '-r', '--name-only', PIN, '--', 'portable/evaluation'], text=True).splitlines()
    # Stage pinned Git blobs only; untracked files and working-tree symlinks never execute.
    for relative in files:
        output = Path(destination)/relative
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(subprocess.check_output(['git', '-C', str(benchmark), 'show', PIN+':'+relative]))
    # Resolve root-relative resources against original pinned repository; worker paths
    # remain in the overlay so child interpreters execute the same adapted source.
    for path in target.glob('*.py'):
        code = path.read_text()
        code = code.replace('HERE.parents[1]', 'Path('+repr(str(benchmark))+')')
        code = code.replace('Path(__file__).resolve().parents[2]', 'Path('+repr(str(benchmark))+')')
        path.write_text(code)
    path = target/'evaluate.py'
    code = path.read_text()
    code = serial_retries(code)
    if random_mode:
        path.write_text(code)
        return path
    # Read the actual configured reference once; fail closed before worker launch.
    code = replace_once(code, 'def run_case(', """def reference_capture(reference):
    capture = read(Path(reference)/'deployment/config.json')
    master_seed = capture.get('master_seed')
    if type(master_seed) is not int or master_seed != 20261201:
        raise ValueError('Official policy requires reference master_seed 20261201')
    return capture


def run_case(""")
    code = replace_once(code, '    random_seed = secrets.randbits(63)',
                        "    capture = reference_capture(reference)\n    random_seed = capture['master_seed']")
    code = replace_once(code, "    capture = read(reference/'deployment/config.json')", "    # Preserve the verified reference policy master seed.")
    code = replace_once(code, "                   master_seed=random_seed)", "                   master_seed=random_seed)\n    assert capture['master_seed'] == 20261201")
    code = replace_once(code, "random_seed=random_seed, initial_state_selection=", "random_seed=random_seed, policy_seed_mode='reference_master_seed', initial_state_selection=")
    code = replace_once(code, "initial_state_selection='fresh_spatial_randomization', random_seed=random_seed,", "initial_state_selection='fresh_spatial_randomization', random_seed=random_seed,\n                    policy_seed_mode='reference_master_seed',")
    code = replace_once(code, "\n                      random_seed=random_seed,\n", "\n                      random_seed=random_seed, policy_seed_mode='reference_master_seed',\n")
    code = replace_once(code, "return [(task, 0) for task in tasks for _ in range(episodes)]", "if episodes > 20:\n        raise ValueError('Frozen evaluation supports 1 to 20 slots per task')\n    return [(task, trial) for task in tasks for trial in range(episodes)]")
    code = replace_once(code, "f'{stamp}-{public}-random'", "f'{stamp}-{public}-slot-{trial:02d}'")
    code = replace_once(code, "assets['tasks'][internal]['cases'] = []", """case = assets['tasks'][internal]['cases'][trial]
    official = read(Path(local['scene_bundle'])/'assets-manifest.json')['tasks'][internal]['cases'][trial]
    if case['sha256'] != official['sha256']:
        raise ValueError('Prepared initial slot differs from official scene bundle')
    verify(case['path'], dict(bytes=Path(case['path']).stat().st_size, sha256=case['sha256']))
    # Native restore verifies this digest again before loading the actual NPZ.
    initial = run/'initial-state'
    initial.mkdir()
    write(initial/'randomization.json', dict(selection='official_frozen_slots',
          slot=trial, state_sha256=case['sha256'], source_path=case['path'],
          source_manifest=case['manifest'], source_manifest_sha256=sha(case['manifest']),
          benchmark_revision='"""+PIN+"""'))""")
    code = replace_once(code, "def select_cases(tasks, episodes=1):", "def select_cases(tasks, episodes=1, frozen_slots=None):")
    code = replace_once(code, "    if episodes > 20:", """    if frozen_slots is not None:
        if not frozen_slots or any(type(slot) is not int or not 0 <= slot < 20 for slot in frozen_slots) or len(set(frozen_slots)) != len(frozen_slots):
            raise ValueError('frozen-slots must be unique integers from 0 to 19')
        return [(task, slot) for task in tasks for slot in frozen_slots]
    if episodes > 20:""")
    code = replace_once(code, "    p.add_argument('--episodes',", "    p.add_argument('--frozen-slots', type=int, nargs='+', help='Explicit unique official slots 0 through 19')\n    p.add_argument('--episodes',")
    code = replace_once(code, "        cases = select_cases(tasks, args.episodes if args.command == 'run' else 1)", """        if args.frozen_slots is not None and args.command != 'run':
            raise ValueError('frozen-slots is supported for run only')
        cases = select_cases(tasks, args.episodes if args.command == 'run' else 1, args.frozen_slots)
        if args.frozen_slots is not None:
            args.episodes = len(args.frozen_slots)""")
    code = replace_once(code, "episodes_per_task=args.episodes,", "episodes_per_task=args.episodes, frozen_slots=args.frozen_slots,")
    code = code.replace("'fresh_spatial_randomization'", repr(MODE))
    code = replace_once(code, "backend=local.get('backend', 'docker'), runtime_paths=runtime_paths,", "backend=local.get('backend', 'docker'), runtime_paths=runtime_paths,\n                    frozen_slot=trial, initial_state_sha256=case['sha256'],\n                    initial_state_source=case['path'], initial_state_manifest=case['manifest'],\n                    initial_state_manifest_sha256=sha(case['manifest']), benchmark_revision='"+PIN+"',")
    code = replace_once(code, "initial_state_sha256=initial.get('state_sha256'),", "initial_state_sha256=initial.get('state_sha256'), frozen_slot=trial,\n                      initial_state_source=case['path'], initial_state_manifest_sha256=sha(case['manifest']), benchmark_revision='"+PIN+"',")
    code = replace_once(code, "write(run/'request.json', request)", "request.update(frozen_slot=trial, initial_state_sha256=case['sha256'], initial_state_manifest_sha256=sha(case['manifest']), benchmark_revision='"+PIN+"')\n    write(run/'request.json', request)")
    code = replace_once(code, "if args.backend is not None:", "if local['backend'] != 'conda' or args.backend not in (None, 'conda'):\n            raise ValueError('Frozen adapter supports the Conda backend only')\n        if args.backend is not None:")
    code = replace_once(code, "write(run/'provenance.json', evidence)", "evidence['frozen_adapter'] = read(HERE/'frozen-overlay.json')\n    write(run/'provenance.json', evidence)")
    path.write_text(code)
    worker = target/'simulation_worker.py' 
    code = worker.read_text()
    code = replace_once(code, "        from random_start import generate\n        generate(request, config)", "        if request.get('initial_state_selection') != 'official_frozen_slots':\n            raise ValueError('Frozen worker received an unsupported selection mode')")
    code = code.replace('Fresh validated spatial reset, SONIC settling', 'Verified official frozen NPZ restore, SONIC settling')
    code = replace_once(code, "write(Path(request['run_dir'])/'preflight.json', report)", "report.update({key: request[key] for key in ('initial_state_selection', 'frozen_slot', 'initial_state_sha256', 'initial_state_manifest_sha256', 'benchmark_revision')})\n        write(Path(request['run_dir'])/'preflight.json', report)")
    code = extend_dense_recorder(code)
    worker.write_text(code)
    receipt = dict(schema='dojo-workspace-frozen-overlay-v1', benchmark=str(benchmark), benchmark_revision=revision,
                   initial_state_selection=MODE, policy_seed_mode='reference_master_seed', reference_master_seed=20261201, files={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(target.glob('*.py'))})
    (target/'frozen-overlay.json').write_text(json.dumps(receipt, indent=2))
    return target/'evaluate.py'


def run_and_wait(command):
    """Forward termination once, then wait for upstream cleanup before removing files."""
    child = None
    pending = []
    forwarded = set()
    def forward(number, _frame):
        if number in forwarded:
            return
        forwarded.add(number)
        if child is None:
            pending.append(number)
        elif child.poll() is None:
            try:
                child.send_signal(number)
            except ProcessLookupError:
                pass
    previous = {number: signal.signal(number, forward) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        # Its own group avoids duplicate SIGTERM during upstream cleanup when the
        # dashboard terminates the wrapper's process group.
        child = subprocess.Popen(command, start_new_session=True)
        for number in pending:
            child.send_signal(number)
        return child.wait()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument('--benchmark', required=True, type=Path)
    parser.add_argument('--initial-state-mode', choices=('frozen', 'random'), default='frozen')
    parser.add_argument('--job-overlay', type=Path, help='New absolute job-owned overlay directory; exec directly and retain provenance')
    args, rest = parser.parse_known_args(argv)
    if args.initial_state_mode == 'random' and args.job_overlay is None:
        return run_and_wait([sys.executable, '-I', '-B', str(args.benchmark/'evaluate.py'), *rest])
    if args.job_overlay is not None:
        overlay = args.job_overlay
        if not overlay.is_absolute():
            raise ValueError('--job-overlay must be an absolute path')
        # Exclusive creation prevents reuse, collision, or a preexisting symlink.
        overlay.mkdir(mode=0o700, parents=False, exist_ok=False)
        entry = build_overlay(args.benchmark, overlay, random_mode=args.initial_state_mode=='random')
        # Retain the job's process identity/group so dashboard TERM/KILL targets
        # upstream directly; the overlay remains available as permanent evidence.
        os.execv(sys.executable, [sys.executable, '-I', '-B', str(entry), *rest])
    # Keep overlay until all child workers have exited through official cleanup.
    with tempfile.TemporaryDirectory(prefix='dojo-frozen-overlay-') as folder:
        entry = build_overlay(args.benchmark, folder)
        return run_and_wait([sys.executable, '-I', '-B', str(entry), *rest])


if __name__ == '__main__':
    raise SystemExit(main())
