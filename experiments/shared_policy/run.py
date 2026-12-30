#!/usr/bin/env python3
"""Experimental shared Pi05 serial/parallel native evaluation (never dashboard code).

Example: python run.py --benchmark /repo --config /eval.json --checkpoint /weights
 --output /new/experiment --mode parallel --slots 0 2 --policy-python /env/bin/python
Both modes use exactly one model load, official frozen slots and native scoring.
"""
import argparse
import csv
import io
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    Path(path).write_text(json.dumps(value, indent=2)+'\n')


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def adapt(benchmark, destination):
    frozen = load_module(HERE.parents[1]/'frozen_evaluate.py', 'frozen_overlay')
    entry = frozen.build_overlay(benchmark, destination)
    patch = frozen.replace_once
    code = entry.read_text()
    code = patch(code, 'return [(task, trial) for task in tasks for trial in range(episodes)]',
                 "return [(task, int(os.environ['DOJO_SHARED_SLOT'])) for task in tasks]")
    code = patch(code, "    write(run/'model.json', dict(model, runtime_paths=runtime_paths) if native else model)",
        "    write(run/'model.json', dict(model, runtime_paths=runtime_paths) if native else model)\n"
        "    if not native or model['factory'] != 'pi05:create_policy':\n"
        "        raise ValueError('Shared experiment requires native Pi05')")
    code = patch(code, "    write(run/'request.json', request)",
        "    write(run/'request.json', request)\n"
        "    registration = Path(os.environ['DOJO_SHARED_REGISTRATION'])\n"
        "    write(registration, dict(run=str(run), spec=str(run/'model.json'),\n"
        "          socket=request['policy_socket'], exchange=str(run/'exchange'),\n"
        "          policy_python=execution.policy_python(local, model)))")
    code = patch(code, "    try:\n        pre =", 
        "    try:\n"
        "        gate = Path(os.environ['DOJO_SHARED_GATE'])\n"
        "        gate_deadline = time.monotonic()+float(os.environ['DOJO_SHARED_GATE_TIMEOUT'])\n"
        "        while not gate.exists():\n"
        "            if time.monotonic() > gate_deadline:\n"
        "                raise TimeoutError('Shared experiment gate timed out')\n"
        "            time.sleep(.2)\n"
        "        pre =")
    code = patch(code, "            renderer_cmd = [local['isaac_python']", 
        "            policy_cmd = [sys.executable, '-I', '-B', os.environ['DOJO_SHARED_RUNNER'],\n"
        "                          '--wait-client', str(run/'exchange/policy-complete.json')]\n"
        "            renderer_cmd = [local['isaac_python']")
    code = patch(code, "    evidence['frozen_adapter'] = read(HERE/'frozen-overlay.json')",
        "    evidence['shared_policy_experiment'] = dict(mode=os.environ['DOJO_SHARED_MODE'],\n"
        "        one_model_load=True, independent_native_workers=True, renderer_gpu=int(os.environ['DOJO_SHARED_RENDERER_GPU']))\n"
        "    evidence['frozen_adapter'] = read(HERE/'frozen-overlay.json')")
    code = patch(code, "            sim_cmd = (execution.command(local['sim_python']", 
        "            if os.environ.get('DOJO_SHARED_FIXED_RGB'):\n"
        "                renderer_cmd = [local['sim_python'], '-I', '-B',\n"
        "                    str(Path(os.environ['DOJO_SHARED_RUNNER']).with_name('fixed_frame_renderer.py')),\n"
        "                    '--request', str(run/'request.json'), '--fixed-rgb', os.environ['DOJO_SHARED_FIXED_RGB']]\n"
        "            sim_cmd = (execution.command(local['sim_python']")
    code = patch(code, "    write(run/'provenance.json', evidence)",
        "    if os.environ.get('DOJO_SHARED_FIXED_RGB'):\n"
        "        evidence.update(diagnostic_only=True, leaderboard_eligible=False,\n"
        "            observation_mode='no RTX renderer/static RGB', fixed_rgb=os.environ['DOJO_SHARED_FIXED_RGB'],\n"
        "            fixed_rgb_sha256=sha(Path(os.environ['DOJO_SHARED_FIXED_RGB'])))\n"
        "    write(run/'provenance.json', evidence)")
    code = patch(code, "        write(run/'result.json', result)",
        "        if os.environ.get('DOJO_SHARED_FIXED_RGB'):\n"
        "            result.update(diagnostic_only=True, leaderboard_eligible=False,\n"
        "                observation_mode='no RTX renderer/static RGB',\n"
        "                scope='Diagnostic native physics and shared policy throughput with static RGB')\n"
        "        write(run/'result.json', result)")
    # Native run artifacts remain in the prepared workspace; CLI convenience
    # receipts must be private to each launcher to avoid last-writer races.
    code = patch(code, "write(workspace/'latest-run.json', result)",
                 "write(Path(os.environ['DOJO_SHARED_REGISTRATION']).parent/'latest-run.json', result)")
    code = patch(code, "write(Path(local['workspace'])/'latest-summary.json', summary)",
                 "write(Path(os.environ['DOJO_SHARED_REGISTRATION']).parent/'latest-summary.json', summary)")
    code = patch(code, "XDG_CACHE_HOME=str(workspace/'cache')",
                 "XDG_CACHE_HOME=str(run/'cache')")
    entry.write_text(code)
    write(entry.parent/'shared-overlay.json', dict(schema='dojo-shared-pi05-v1',
          files={p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in entry.parent.glob('*.py')}))
    return entry


def stop(process, grace=130, already_signalled=False):
    if process.poll() is None:
        if not already_signalled:
            try:
                process.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                return
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=10)


def wait_for(predicate, children, timeout, label):
    deadline = time.monotonic()+timeout
    while not predicate():
        exited = [p for p in children if p.poll() is not None]
        if any(p.returncode in (-signal.SIGINT, -signal.SIGTERM) for p in exited):
            raise KeyboardInterrupt('Native episode termination requested')
        failed = [p.pid for p in exited]
        if failed:
            raise RuntimeError(label+': child exited: '+str(failed))
        if time.monotonic() >= deadline:
            raise TimeoutError(label)
        time.sleep(.25)


def episode_error(process, registration):
    """A scored FAILURE is a valid episode; runtime errors alone are retryable."""
    if process.returncode in (-signal.SIGINT, -signal.SIGTERM):
        raise KeyboardInterrupt('Native episode termination requested')
    try:
        row = read(registration)
        result_path = Path(row['run'])/'result.json'
        result = read(result_path) if result_path.is_file() else None
        if result is not None and not isinstance(result, dict):
            raise ValueError('Native result must be a JSON object')
    except (OSError, ValueError, KeyError, TypeError) as error:
        return 'Invalid native registration/result: '+str(error)
    if result and str(result.get('error', '')).startswith('KeyboardInterrupt'):
        raise KeyboardInterrupt(result['error'])
    if process.returncode:
        return f'Native episode exited with code {process.returncode}'
    if result is None:
        return 'Missing official result: '+str(result_path)
    if result.get('status') == 'ERROR' or not result.get('workers_stopped'):
        return result.get('error') or 'Native result failed or workers remain'
    return None


def schedule_runs(runs, registrations, slots, workers, service, timeout, started, finished,
                  restart=None, inspect_result=None, outcomes=None):
    """Bound concurrency, retry each runtime error once, and retain every attempt."""
    pending = list(range(len(runs)))
    active = set()
    if outcomes is None:
        outcomes = {}
    for slot in slots:
        outcomes.setdefault(slot, dict(status='pending', attempts=[]))
    while pending or active:
        if service.poll() is not None:
            raise RuntimeError('Shared policy service exited before scheduling finished')
        for index in list(active):
            proc, slot = runs[index], slots[index]
            exited = proc.poll() is not None
            timed_out = not exited and time.monotonic()-started[slot] > timeout
            if not exited and not timed_out:
                continue
            if timed_out:
                stop(proc)
            error = (f'Native episode exceeded bounded runtime: slot {slot}' if timed_out else
                     inspect_result(proc, registrations[index]) if inspect_result else
                     f'Native episode exited with code {proc.returncode}' if proc.returncode else None)
            if proc.returncode in (-signal.SIGINT, -signal.SIGTERM) and not timed_out:
                raise KeyboardInterrupt('Native episode termination requested')
            finished[slot] = time.monotonic()
            outcome = outcomes[slot]
            outcome['attempts'].append(dict(attempt=len(outcome['attempts'])+1,
                registration=str(registrations[index]), status='error' if error else 'complete',
                error=error, wall_seconds=finished[slot]-started[slot]))
            active.remove(index)
            if error and len(outcome['attempts']) == 1 and restart is not None:
                try:
                    runs[index], registrations[index] = restart(index, 2)
                except Exception as failure:
                    outcome['attempts'].append(dict(attempt=2, status='error',
                        error=type(failure).__name__+': '+str(failure)))
                    outcome['status'] = 'skipped'
                else:
                    pending.insert(0, index)
                    outcome['status'] = 'retrying'
            else:
                outcome['status'] = 'skipped' if error else 'complete'
        while pending and len(active) < workers:
            index = pending.pop(0)
            slot = slots[index]
            started[slot] = time.monotonic()
            (registrations[index].parent/'start').touch()
            active.add(index)
            outcomes[slot]['status'] = 'running'
        if active:
            time.sleep(.25)
    return outcomes


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['--wait-client']:
        path = Path(argv[1])
        deadline = time.monotonic()+float(os.environ.get('DOJO_SHARED_CLIENT_TIMEOUT', '86400'))
        while not path.exists():
            if time.monotonic() > deadline:
                return 2
            time.sleep(.2)
        return 0 if read(path)['status'] == 'complete' else 1
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--benchmark', type=Path, required=True)
    p.add_argument('--config', type=Path, required=True)
    p.add_argument('--checkpoint', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--mode', choices=['serial', 'parallel'], required=True)
    p.add_argument('--gpu', type=int, default=0, help='Physical nvidia-smi GPU index; renderer Kit ordinal must be verified in kit.log')
    p.add_argument('--slots', type=int, nargs='+', default=[0, 2])
    p.add_argument('--prepared', action='store_true', help='Reuse config workspace and assets prepared once by the caller')
    p.add_argument('--task', default='H01')
    p.add_argument('--workers', type=int, help='Maximum active native episodes, 2 through 4')
    p.add_argument('--max-seconds', type=float, default=180)
    p.add_argument('--wall-timeout', type=float, default=3600)
    p.add_argument('--startup-timeout', type=float, default=1200)
    p.add_argument('--fixed-rgb', type=Path, help='Diagnostic only: static 640x480 PNG instead of RTX; ineligible for leaderboard')
    p.add_argument('--model-config', type=Path)
    p.add_argument('--policy-python', type=Path)
    p.add_argument('--cuda-compat-lib', type=Path)
    p.add_argument('--resource', action='append', default=[])
    args = p.parse_args(argv)
    if not args.slots or len(set(args.slots)) != len(args.slots) or any(s < 0 or s >= 20 for s in args.slots):
        p.error('--slots requires distinct official slots in 0..19')
    if any(not math.isfinite(v) or v <= 0 for v in (args.max_seconds, args.wall_timeout, args.startup_timeout)):
        p.error('timeouts and max-seconds must be finite and positive')
    if len(args.task) != 3 or args.task[0] not in 'HORI' or not args.task[1:].isdigit():
        p.error('--task must be a public H/O/R/I task identifier')
    if args.workers is not None and not 2 <= args.workers <= 4:
        p.error('--workers must be 2 through 4')
    workers = 1 if args.mode == 'serial' else min(args.workers or min(len(args.slots), 4), len(args.slots))
    total_timeout = 2*len(args.slots)*(args.wall_timeout+args.startup_timeout+130)+args.startup_timeout
    output = args.output.expanduser().absolute()
    output.mkdir(parents=True, exist_ok=False)
    local = read(args.config)
    if local.get('backend') != 'conda':
        raise ValueError('Shared experiment requires Conda backend')
    result = subprocess.run(['nvidia-smi', '--query-gpu=index,uuid,pci.bus_id',
                             '--format=csv,noheader,nounits'], capture_output=True, text=True, check=True, timeout=15)
    devices = [[v.strip() for v in row] for row in csv.reader(io.StringIO(result.stdout))]
    selected = [row for row in devices if int(row[0]) == args.gpu]
    if len(selected) != 1:
        raise ValueError('Selected physical GPU was not uniquely resolved')
    selected = selected[0]
    if not args.prepared:
        local['gpu'] = args.gpu
    elif not Path(local['workspace']).joinpath('assets-manifest.json').is_file():
        raise ValueError('Prepared workspace has no assets-manifest.json')
    if args.fixed_rgb:
        args.fixed_rgb = args.fixed_rgb.expanduser().resolve(strict=True)
    entry = adapt(args.benchmark, output/'overlay')
    runtime = entry.parent
    execution = load_module(runtime/'execution.py', 'shared_execution')
    children, runs, logs, registrations = [], [], [], []
    service = None
    slot_started, slot_finished = {}, {}
    outcomes, attempt_registrations = {}, {}
    rows = []
    started = time.monotonic()
    report = dict(schema='dojo-shared-pi05-experiment-v1', mode=args.mode, slots=args.slots,
                  task=args.task, max_seconds=args.max_seconds, gpu=args.gpu, gpu_uuid=selected[1], gpu_pci_bus_id=selected[2], formal_baseline=False,
                  policy_loads_expected=1, native_worker_count=workers, scheduled_slot_count=len(args.slots), prepared=args.prepared, renderer_gpu=local.get('gpu', 0), output=str(output))
    report.update(config=str(args.config.resolve()), config_sha256=hashlib.sha256(args.config.read_bytes()).hexdigest(),
        checkpoint=str(args.checkpoint.resolve()), benchmark=str(args.benchmark.resolve()),
        runner_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        broker_sha256=hashlib.sha256((HERE/'shared_policy_worker.py').read_bytes()).hexdigest())
    report.update(diagnostic_only=bool(args.fixed_rgb), leaderboard_eligible=False,
        observation_mode='no RTX renderer/static RGB' if args.fixed_rgb else 'native RTX renderer',
        fixed_rgb=str(args.fixed_rgb) if args.fixed_rgb else None)
    write(output/'experiment.json', report)
    previous = {}
    def terminate(_number, _frame):
        raise KeyboardInterrupt('Experiment termination requested')
    try:
        for number in (signal.SIGTERM, signal.SIGINT):
            previous[number] = signal.signal(number, terminate)
        def launch(slot, attempt=1):
            base = output/f'slot-{slot:02d}'
            case = base if attempt == 1 else base/f'attempt-{attempt}'
            case.mkdir()
            registration = case/'registration.json'
            attempt_registrations.setdefault(slot, []).append(registration)
            config = dict(local) if args.prepared else dict(local, workspace=str(case/'workspace'))
            config_path = case/'config.json'
            write(config_path, config)
            if not args.prepared:
                prepare = [sys.executable, '-I', '-B', str(args.benchmark.resolve()/'evaluate.py'), 'prepare', '--config', str(config_path), '--task', args.task]
                with (case/'prepare.log').open('w') as log:
                    preparation = subprocess.Popen(prepare, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                    children.append(preparation)
                    if preparation.wait(timeout=args.startup_timeout):
                        raise RuntimeError('Preparation failed: '+str(case/'prepare.log'))
            env = dict(os.environ, DOJO_SHARED_SLOT=str(slot), DOJO_SHARED_MODE=args.mode,
                       DOJO_SHARED_REGISTRATION=str(registration), DOJO_SHARED_GATE=str(case/'start'),
                       DOJO_SHARED_GATE_TIMEOUT=str(total_timeout),
                       DOJO_SHARED_RUNNER=str(Path(__file__).resolve()),
                       DOJO_SHARED_CLIENT_TIMEOUT=str(args.wall_timeout+args.startup_timeout),
                       DOJO_SHARED_RENDERER_GPU=str(local.get('gpu', 0)), CUDA_DEVICE_ORDER='PCI_BUS_ID')
            env.pop('CUDA_VISIBLE_DEVICES', None)
            if args.fixed_rgb:
                env['DOJO_SHARED_FIXED_RGB'] = str(args.fixed_rgb)
            else:
                env.pop('DOJO_SHARED_FIXED_RGB', None)
            command = [sys.executable, '-I', '-B', str(entry), 'run', '--config', str(config_path),
                       '--task', args.task, '--checkpoint', str(args.checkpoint.resolve()),
                       '--max-seconds', str(args.max_seconds), '--wall-timeout', str(args.wall_timeout)]
            command += ['--model-config', str(args.model_config.resolve())] if args.model_config else ['--model', 'pi05']
            for key in ('policy_python', 'cuda_compat_lib'):
                value = getattr(args, key)
                if value:
                    command += ['--'+key.replace('_', '-'), str(value.absolute())]
            for binding in args.resource:
                command += ['--resource', binding]
            log = (case/'cli.log').open('w')
            logs.append(log)
            run = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            children.append(run)
            return run, registration
        scheduled_slots = []
        for slot in args.slots:
            outcome = outcomes.setdefault(slot, dict(status='pending', attempts=[]))
            for attempt in (1, 2):
                run = None
                attempt_started = time.monotonic()
                try:
                    run, registration = launch(slot, attempt)
                    wait_for(registration.exists, [run], args.startup_timeout,
                             f'Run registration timed out: slot {slot}')
                except Exception as failure:
                    if run is not None:
                        stop(run)
                    outcome['attempts'].append(dict(attempt=attempt, status='error',
                        error=type(failure).__name__+': '+str(failure),
                        wall_seconds=time.monotonic()-attempt_started))
                    outcome['status'] = 'skipped'
                else:
                    runs.append(run)
                    registrations.append(registration)
                    scheduled_slots.append(slot)
                    break
        if not runs:
            report.update(status='complete_with_skips', skipped_slots=list(args.slots), model_loads=0)
            return 0
        rows = [read(r) for r in registrations]
        specs = [read(row['spec']) for row in rows]
        # Runtime scratch/exchange are episode-specific; all policy semantics must agree.
        comparable = [{k: v for k, v in spec.items() if k != 'runtime_paths'} for spec in specs]
        if any(spec != comparable[0] for spec in comparable[1:]):
            raise ValueError('Episode model specs differ')
        clients = [dict(id=f'slot-{slot:02d}', socket=row['socket'], exchange=row['exchange'],
                        accept_timeout=total_timeout,
                        timeout=args.wall_timeout) for slot, row in zip(scheduled_slots, rows)]
        write(output/'clients.json', clients)
        broker_registrations = output/'broker-registrations'
        broker_registrations.mkdir()
        policy_python = rows[0]['policy_python']
        env = execution.environment(specs[0], specs[0]['runtime_paths'], selected[1], policy_python)
        log = (output/'service.log').open('w')
        logs.append(log)
        service = subprocess.Popen([policy_python, '-I', '-B', str(HERE/'shared_policy_worker.py'),
              '--spec', rows[0]['spec'], '--clients', str(output/'clients.json'),
              '--runtime', str(runtime), '--output', str(output/'service'),
              '--registrations', str(broker_registrations), '--stop-file', str(output/'service-stop')],
              env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        wait_for(lambda: (output/'service/service-ready.json').exists(), [service],
                 args.startup_timeout, 'Shared policy startup timed out')
        def restart(index, attempt):
            slot = scheduled_slots[index]
            run, registration = launch(slot, attempt)
            try:
                wait_for(registration.exists, [run, service], args.startup_timeout,
                         f'Retry registration timed out: slot {slot}')
                row = read(registration)
                spec = read(row['spec'])
                if {k: v for k, v in spec.items() if k != 'runtime_paths'} != comparable[0]:
                    stop(run)
                    raise ValueError('Retry model spec differs')
                client = dict(id=f'slot-{slot:02d}-attempt-{attempt}', socket=row['socket'],
                              exchange=row['exchange'], accept_timeout=total_timeout,
                              timeout=args.wall_timeout)
                # Atomic publication: broker never sees a partially written request.
                request = broker_registrations/(client['id']+'.json')
                temporary = request.with_suffix('.tmp')
                write(temporary, client)
                temporary.replace(request)
                def ready():
                    error_path = request.with_suffix('.error')
                    if error_path.exists():
                        raise RuntimeError('Retry broker registration failed: '+str(read(error_path)))
                    return (Path(row['exchange'])/'policy-ready.json').exists()
                wait_for(ready, [run, service], args.startup_timeout,
                         f'Retry policy registration timed out: slot {slot}')
                rows[index] = row
            except BaseException:
                stop(run)
                raise
            return run, registration

        workload_started = time.monotonic()
        schedule_runs(runs, registrations, scheduled_slots, workers, service,
                      args.wall_timeout+args.startup_timeout, slot_started, slot_finished,
                      restart=restart, inspect_result=episode_error, outcomes=outcomes)
        report['workload_wall_seconds'] = time.monotonic()-workload_started
        (output/'service-stop').touch()
        service.wait(timeout=45)
        if service.returncode:
            raise RuntimeError('Shared service exited with failure')
        skipped = [slot for slot, outcome in outcomes.items() if outcome['status'] == 'skipped']
        report.update(service=read(output/'service/service-complete.json'),
                      model_loads=read(output/'service/service-loaded.json')['model_loads'],
                      status='complete_with_skips' if skipped else 'complete', skipped_slots=skipped)
    except BaseException as error:
        report.update(status='error', error=type(error).__name__+': '+str(error))
    finally:
        # A second terminal interrupt must not abort cleanup of detached workers.
        for number in previous:
            signal.signal(number, signal.SIG_IGN)
        # Native CLI receives TERM first and cleans its own renderer/simulator groups.
        for child in children:
            if child.poll() is None:
                try:
                    child.send_signal(signal.SIGTERM)
                except ProcessLookupError:
                    pass
        cleanup_deadline = time.monotonic()+120
        for child in reversed(children):
            try:
                child.wait(timeout=max(0, cleanup_deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        # Kill all stragglers before waiting again, keeping the final reap budget
        # shared across twenty launchers rather than multiplying it by slot count.
        for child in children:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        reap_deadline = time.monotonic()+10
        for child in children:
            try:
                child.wait(timeout=max(0, reap_deadline-time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
        if service is not None:
            stop(service, 0)
        for log in logs:
            log.close()
        report['elapsed_seconds'] = time.monotonic()-started
        report['launcher_processes_stopped'] = all(p.poll() is not None for p in children) and (service is None or service.poll() is not None)
        report['runs'] = []
        def receipt(path):
            if not path.exists():
                return None
            try:
                return read(path)
            except (OSError, ValueError) as error:
                return dict(status='ERROR', error='Unreadable artifact: '+str(error), path=str(path))
        for slot, slot_registrations in attempt_registrations.items():
            attempts = []
            for attempt, registration in enumerate(slot_registrations, 1):
                detail = dict(attempt=attempt, registration=str(registration),
                              run=None, result=None, progress=None, outcome=None, wall_seconds=None)
                if registration.exists():
                    row = receipt(registration)
                    if isinstance(row, dict) and row.get('run'):
                        run = Path(row['run'])
                        detail.update(run=str(run), result=receipt(run/'result.json'),
                            progress=receipt(run/'progress.json'),
                            outcome=receipt(run/'simulation/outcome.json'))
                    else:
                        detail['registration_error'] = row
                metadata = outcomes.get(slot, {}).get('attempts', [])
                if attempt <= len(metadata):
                    detail.update(metadata[attempt-1])
                attempts.append(detail)
            latest = dict(attempts[-1])
            latest.update(slot=slot, attempts=attempts,
                          status=outcomes.get(slot, {}).get('status', 'interrupted'))
            report['runs'].append(latest)
        write(output/'report.json', report)
        for number, handler in previous.items():
            signal.signal(number, handler)
    print(json.dumps(report, indent=2))
    return 0 if report['status'] in ('complete', 'complete_with_skips') else 1


if __name__ == '__main__':
    raise SystemExit(main())
