"""CPU-only tests of bounded scheduling and pinned native overlay isolation."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('shared_run', HERE/'run.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class SchedulerTest(unittest.TestCase):
    def test_twenty_slots_bounded_release_and_one_service(self):
        with tempfile.TemporaryDirectory() as directory:
            registrations = []
            for slot in range(20):
                case = Path(directory)/str(slot)
                case.mkdir()
                registrations.append(case/'registration.json')
            class Service:
                returncode = None
                def poll(self):
                    return None
            class Process:
                returncode = None
                def __init__(self, index):
                    self.index = index
                    self.ticks = 0
                def poll(self):
                    if (registrations[self.index].parent/'start').exists():
                        self.ticks += 1
                        if self.ticks > 3:
                            self.returncode = 0
                    return self.returncode
            processes = [Process(i) for i in range(20)]
            started, finished = {}, {}
            def tick(_):
                active = sum((p.parent/'start').exists() and processes[i].returncode is None
                             for i, p in enumerate(registrations))
                self.assertLessEqual(active, 3)
            with patch.object(runner.time, 'sleep', tick):
                runner.schedule_runs(processes, registrations, list(range(20)), 3,
                                     Service(), 10, started, finished)
            self.assertEqual(set(started), set(range(20)))
            self.assertEqual(set(finished), set(range(20)))

    def exercise_errors(self, errors, workers=2, inspect_result=None):
        """Run fake native CLIs, with release gates and new per-attempt endpoints."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        attempts, all_processes = {}, []
        class Service:
            returncode = None
            def poll(self):
                return None
        class Process:
            def __init__(self, registration, code):
                self.registration, self.code = registration, code
                self.returncode, self.ticks = None, 0
            def poll(self):
                if (self.registration.parent/'start').exists():
                    self.ticks += 1
                    if self.ticks > 1:
                        self.returncode = self.code
                return self.returncode
        def launch(index, attempt):
            attempts[index] = attempt
            case = base/f'slot-{index}-attempt-{attempt}'
            case.mkdir()
            registration = case/'registration.json'
            runner.write(registration, dict(run=str(case)))
            code = errors.get((index, attempt), 0)
            runner.write(case/'result.json', dict(status='ERROR' if code else 'FAILURE',
                workers_stopped=True, error='runtime error' if code else None))
            proc = Process(registration, code)
            all_processes.append(proc)
            return proc, registration
        pairs = [launch(i, 1) for i in range(6)]
        processes, registrations = map(list, zip(*pairs))
        def tick(_):
            active = sum((p.registration.parent/'start').exists() and p.returncode is None
                         for p in all_processes)
            self.assertLessEqual(active, workers)
        with patch.object(runner.time, 'sleep', tick):
            outcomes = runner.schedule_runs(processes, registrations, list(range(6)), workers,
                Service(), 10, {}, {}, restart=launch, inspect_result=inspect_result)
        return attempts, outcomes

    def test_error_retries_same_slot_once_and_preserves_other_slots(self):
        attempts, outcomes = self.exercise_errors({(1, 1): 1, (3, 1): 1, (3, 2): 1})
        self.assertEqual(attempts, {0: 1, 1: 2, 2: 1, 3: 2, 4: 1, 5: 1})
        self.assertEqual(outcomes[1]['status'], 'complete')
        self.assertEqual(outcomes[3]['status'], 'skipped')
        self.assertEqual(len(outcomes[3]['attempts']), 2)
        self.assertTrue(all(outcomes[i]['status'] == 'complete' for i in (0, 2, 4, 5)))

    def test_scored_failure_does_not_retry(self):
        attempts, outcomes = self.exercise_errors({}, inspect_result=runner.episode_error)
        self.assertEqual(set(attempts.values()), {1})
        self.assertTrue(all(row['status'] == 'complete' for row in outcomes.values()))

    def test_error_result_with_zero_exit_retries(self):
        calls = []
        def inspect(proc, registration):
            calls.append(registration)
            if registration.parent.name == 'slot-1-attempt-1':
                return 'ERROR result despite exit zero'
            return None
        attempts, outcomes = self.exercise_errors({}, inspect_result=inspect)
        self.assertEqual(attempts[1], 2)
        self.assertEqual(outcomes[1]['status'], 'complete')
        self.assertEqual(len(calls), 7)

    def test_stop_signal_does_not_retry(self):
        for signum in (runner.signal.SIGTERM, runner.signal.SIGINT):
            with self.subTest(signum=signum), self.assertRaises(KeyboardInterrupt):
                self.exercise_errors({(0, 1): -signum})

    def test_retry_launch_error_skips_slot_and_continues(self):
        # Test the callback failure path separately from an episode failure.
        with tempfile.TemporaryDirectory() as directory:
            registrations = []
            for slot in range(3):
                case = Path(directory)/str(slot)
                case.mkdir()
                registrations.append(case/'registration.json')
            class Finished:
                returncode = 1
                def poll(self):
                    return self.returncode
            class Service:
                def poll(self):
                    return None
            def restart(index, attempt):
                raise RuntimeError('Retry registration failed')
            with patch.object(runner.time, 'sleep'):
                outcomes = runner.schedule_runs([Finished() for _ in range(3)], registrations,
                    list(range(3)), 2, Service(), 10, {}, {}, restart=restart)
            self.assertEqual([r['status'] for r in outcomes.values()], ['skipped']*3)
            self.assertTrue(all(len(r['attempts']) == 2 for r in outcomes.values()))

    def test_runtime_timeout_retries_and_retains_completed_slots(self):
        with tempfile.TemporaryDirectory() as directory:
            registrations = []
            for slot in range(3):
                case = Path(directory)/str(slot)
                case.mkdir()
                registrations.append(case/'registration.json')
            class Process:
                def __init__(self, code):
                    self.returncode = code
                def poll(self):
                    return self.returncode
            class Service:
                def poll(self):
                    return None
            clock = [0]
            retried = []
            def tick(_):
                clock[0] += 1
            def restart(index, attempt):
                retried.append((index, attempt))
                case = Path(directory)/'retry'
                case.mkdir()
                return Process(0), case/'registration.json'
            def stop(process):
                process.returncode = -runner.signal.SIGTERM
            with patch.object(runner.time, 'sleep', tick), \
                 patch.object(runner.time, 'monotonic', lambda: clock[0]), \
                 patch.object(runner, 'stop', stop):
                outcomes = runner.schedule_runs([Process(None), Process(0), Process(0)],
                    registrations, [0, 1, 2], 2, Service(), 2, {}, {}, restart=restart)
            self.assertEqual(retried, [(0, 2)])
            self.assertTrue(all(row['status'] == 'complete' for row in outcomes.values()))
            self.assertIn('bounded runtime', outcomes[0]['attempts'][0]['error'])
            self.assertEqual(len(outcomes[1]['attempts']), 1)

    def test_completed_attempts_remain_available_after_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            registrations = []
            for slot in range(2):
                case = Path(directory)/str(slot)
                case.mkdir()
                registrations.append(case/'registration.json')
            class Process:
                def __init__(self, code):
                    self.returncode = code
                def poll(self):
                    return self.returncode
            class Service:
                def poll(self):
                    return None
            outcomes = {}
            with patch.object(runner.time, 'sleep'), self.assertRaises(KeyboardInterrupt):
                runner.schedule_runs([Process(0), Process(-runner.signal.SIGTERM)],
                    registrations, [0, 1], 1, Service(), 10, {}, {}, outcomes=outcomes)
            self.assertEqual(outcomes[0]['status'], 'complete')
            self.assertEqual(len(outcomes[0]['attempts']), 1)

    def test_pinned_overlay_has_private_receipts_and_cache(self):
        benchmark = Path('/home/eai/HumanoidDojo-Benchmark')
        if not benchmark.exists():
            self.skipTest('Pinned benchmark checkout unavailable')
        with tempfile.TemporaryDirectory() as directory:
            entry = runner.adapt(benchmark, Path(directory))
            source = entry.read_text()
            compile(source, str(entry), 'exec')
            self.assertNotIn("write(workspace/'latest-run.json'", source)
            self.assertNotIn("write(Path(local['workspace'])/'latest-summary.json'", source)
            self.assertIn("XDG_CACHE_HOME=str(run/'cache')", source)
            self.assertIn("workspace/'runs'", source)


if __name__ == '__main__':
    unittest.main()
