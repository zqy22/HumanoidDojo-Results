"""Run isolated serial/parallel Pi05 trials and record GPU process evidence."""
import argparse
import csv
import io
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import threading
import time


def query(args):
    result = subprocess.run(['nvidia-smi', *args], text=True, capture_output=True, timeout=15)
    if result.returncode:
        raise RuntimeError('nvidia-smi failed: '+result.stderr.strip())
    return list(csv.reader(io.StringIO(result.stdout)))


def snapshot(gpu):
    devices = query(['--query-gpu=index,uuid,memory.used,memory.total,utilization.gpu', '--format=csv,noheader,nounits'])
    selected = [r for r in devices if r[0].strip() == str(gpu)]
    if len(selected) != 1:
        raise ValueError('GPU index was not uniquely resolved')
    row = selected[0]
    uuid = row[1].strip()
    apps = query(['--query-compute-apps=gpu_uuid,pid,process_name,used_memory', '--format=csv,noheader,nounits'])
    return dict(time_unix=time.time(), monotonic=time.monotonic(), gpu=gpu, uuid=uuid,
                memory_used_mib=int(row[2]), memory_total_mib=int(row[3]), utilization_percent=int(row[4]),
                compute_apps=[dict(pid=int(r[1]), process_name=r[2].strip(), used_memory_mib=r[3].strip())
                              for r in apps if len(r)>=4 and r[0].strip()==uuid])


def write(path, value):
    Path(path).write_text(json.dumps(value, indent=2)+'\n')


def descendants(pid):
    """Snapshot Linux descendants with start times so fallback cannot hit reused PIDs."""
    rows = {}
    for path in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields = path.read_text().rsplit(')', 1)[1].split()
            rows[int(path.parent.name)] = (int(fields[1]), fields[19])
        except (OSError, ValueError, IndexError):
            continue
    found = {pid}
    while True:
        added = {child for child, (parent, _) in rows.items() if parent in found} - found
        if not added:
            break
        found.update(added)
    return {child: rows[child][1] for child in found if child in rows}


def run_trial(command, stdout, stderr, cleanup_timeout=600):
    """Isolate terminal signals, then give run.py time to stop its detached workers."""
    requested = []
    def interrupt(number, _frame):
        if not requested:
            requested.append(number)
    previous = {number: signal.signal(number, interrupt)
                for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    process = None
    try:
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr, start_new_session=True)
        while process.poll() is None and not requested:
            time.sleep(.1)
        if requested:
            owned = descendants(process.pid)
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=cleanup_timeout)
            except subprocess.TimeoutExpired:
                # run.py normally cleans every detached worker. If it hangs, kill only
                # descendants observed before cleanup whose process identity still matches.
                for pid, started in reversed(list(owned.items())):
                    try:
                        current = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
                        if current[19] == started:
                            os.kill(pid, signal.SIGKILL)
                    except (OSError, ValueError, IndexError):
                        pass
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=10)
        else:
            process.wait()
        return subprocess.CompletedProcess(command, process.returncode if not requested else 128+requested[0])
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('benchmark', 'config', 'model-config', 'checkpoint', 'output'):
        parser.add_argument('--'+name, required=True)
    parser.add_argument('--slots', type=int, nargs='+', default=[0,2])
    parser.add_argument('--gpu', type=int, default=0)
    parser.add_argument('--max-seconds', type=float, default=180)
    parser.add_argument('--wall-timeout', type=float, default=3600)
    parser.add_argument('--startup-timeout', type=float, default=1200)
    parser.add_argument('--policy-python')
    parser.add_argument('--cuda-compat-lib')
    parser.add_argument('--resource', action='append', default=[])
    parser.add_argument('--mode', choices=['both','serial','parallel'], default='both')
    parser.add_argument('--sample-seconds', type=float, default=2)
    parser.add_argument('--run-arg', action='append', default=[], help='Additional single argv item passed to run.py')
    args = parser.parse_args()
    if len(args.slots) < 2 or len(set(args.slots)) != len(args.slots) or any(s < 0 or s >= 20 for s in args.slots):
        parser.error('--slots requires at least two distinct official slots in 0..19')
    if args.sample_seconds < .1:
        parser.error('--sample-seconds must be >= .1')
    output = Path(args.output).resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        parser.error('--output must be an explicitly empty directory or a new path')
    initial = snapshot(args.gpu)
    if initial['compute_apps']:
        parser.error('Selected GPU has existing compute processes; refusing experiment')
    output.mkdir(parents=True, exist_ok=True)
    write(output/'initial-gpu.json', initial)
    modes = ['serial','parallel'] if args.mode=='both' else [args.mode]
    comparisons = []
    for mode in modes:
        before = snapshot(args.gpu)
        if before['compute_apps']:
            raise RuntimeError('GPU acquired compute processes before '+mode+'; refusing next trial')
        folder = output/mode
        folder.mkdir()
        command = [sys.executable, str(Path(__file__).with_name('run.py')),
                   '--benchmark',args.benchmark,'--config',args.config,
                   '--model-config',args.model_config,'--checkpoint',args.checkpoint,
                   '--output',str(folder/'trial'),'--gpu',str(args.gpu),'--slots',*[str(s) for s in args.slots],
                   '--mode',mode,'--max-seconds',str(args.max_seconds),
                   '--wall-timeout',str(args.wall_timeout),'--startup-timeout',str(args.startup_timeout),
                   *args.run_arg]
        for option in ('policy_python', 'cuda_compat_lib'):
            if getattr(args, option):
                command.extend(['--'+option.replace('_','-'), getattr(args,option)])
        for resource in args.resource:
            command.extend(['--resource',resource])
        write(folder/'command.json', command)
        stop = threading.Event()
        samples, sampler_errors = [], []
        def sample():
            with (folder/'gpu-samples.jsonl').open('w') as stream:
                while not stop.is_set():
                    try:
                        row = snapshot(args.gpu)
                        samples.append(row)
                        stream.write(json.dumps(row)+'\n')
                        stream.flush()
                    except Exception as error:
                        sampler_errors.append(repr(error))
                    stop.wait(args.sample_seconds)
        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        started = time.monotonic()
        try:
            with (folder/'stdout.log').open('w') as stdout, (folder/'stderr.log').open('w') as stderr:
                result = run_trial(command, stdout, stderr)
        finally:
            elapsed = time.monotonic()-started
            stop.set()
            sampler.join(20)
        row = dict(mode=mode, returncode=result.returncode, total_wall_seconds=elapsed,
                   peak_gpu_memory_mib=max((s['memory_used_mib'] for s in samples),default=None),
                   observed_compute_pids=sorted({a['pid'] for s in samples for a in s['compute_apps']}),
                   gpu_samples=len(samples), sampler_errors=sampler_errors,
                   output=str(folder/'trial'))
        # Preserve the orchestrator's result rather than inferring episode success from GPU activity.
        for name in ('report.json','comparison.json','summary.json','result.json'):
            candidate = folder/'trial'/name
            if candidate.is_file():
                row['orchestrator_result'] = json.loads(candidate.read_text())
                row['workload_wall_seconds'] = row['orchestrator_result'].get('workload_wall_seconds')
                slot_walls = [r.get('wall_seconds') for r in row['orchestrator_result'].get('runs', [])]
                row['aggregate_slot_wall_seconds'] = (sum(slot_walls) if slot_walls and
                    all(isinstance(v,(int,float)) for v in slot_walls) else None)
                break
        write(folder/'measurement.json', row)
        comparisons.append(row)
        write(output/'comparison.json', dict(slots=args.slots, task='H01', trials=comparisons))
        if result.returncode:
            raise SystemExit('Trial failed; see '+str(folder/'stderr.log'))
    report = dict(slots=args.slots, task='H01', trials=comparisons)
    if len(comparisons)==2:
        report['parallel_wall_speedup'] = comparisons[0]['total_wall_seconds']/comparisons[1]['total_wall_seconds']
        if all(r.get('workload_wall_seconds') for r in comparisons):
            report['parallel_workload_speedup'] = comparisons[0]['workload_wall_seconds']/comparisons[1]['workload_wall_seconds']
    write(output/'comparison.json', report)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
