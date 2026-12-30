"""Isolated real-tmux regression fixtures; never launches benchmark workloads."""
import copy
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import eval_detached
import eval_jobs


class Store:
    def __init__(self, root):
        self.path = str(root / 'central.sqlite')
        self.lock = threading.RLock()
        self.catalog = {'tasks': [{'suite': 'Main', 'task_id': task} for task in ('a', 'b', 'c', 'd')]}
        self.imports = []
        with self.connect() as db:
            db.execute('CREATE TABLE runs(host TEXT,suite TEXT,run_key TEXT,note TEXT DEFAULT "",note_updated_at TEXT, UNIQUE(host,suite,run_key))')
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db
    def import_bytes(self, raw, origin):
        rows = json.loads(raw)['runs']
        self.imports.append(origin)
        with self.lock, self.connect() as db:
            for row in rows:
                db.execute('INSERT OR IGNORE INTO runs(host,suite,run_key) VALUES(?,?,?)', (row['host'], row['suite'], row['run_key']))
        return {'runs': len(rows)}


class Pulls:
    lock = threading.RLock()
    def __init__(self, source):
        self.sources = {'fixture': source}


# Appended only to files staged in temporary fixture roots. Reuses the real
# source runner, FIFO, persistence, transport, tmux, note and stop machinery.
FIXTURE_EXECUTE = '''
def execute(source, request, identifier, timeout, episode_timeout):
    import time
    root = Path(source['root'])
    events = root / ('events-' + identifier + '.json')
    events.write_text(json.dumps({'start': time.monotonic(), 'task': request['task'], 'gpu': request.get('gpu_device', {}).get('id')}))
    finish = time.monotonic() + (8 if request['task'] == 'd' else .35 if request['task'] == 'a' else .7)
    stopped = False
    while time.monotonic() < finish:
        if Path(request['_stop_file']).exists():
            stopped = True
            break
        time.sleep(.025)
    value = json.loads(events.read_text()); value['finish'] = time.monotonic(); events.write_text(json.dumps(value))
    if request['task'] == 'b' and (root / 'fail-b').exists():
        return {'bundle': {'runs': []}, 'error': 'fixture real failure', 'stopped': False, 'logs': 'fixture failure', 'workspace': identifier}
    row = dict(host=request['host'], suite='Main', task=request['task'], run_key=identifier, status='SUCCESS', evidence={'kind': 'rollout', 'physical_gpu': {'verified': True, 'selected': request.get('gpu_device')}})
    return {'bundle': {'runs': [] if stopped else [row]}, 'error': 'Stopped by user' if stopped else None, 'stopped': stopped, 'logs': 'fixture only', 'workspace': identifier}
'''


@unittest.skipUnless(shutil.which('tmux'), 'tmux not installed')
class DetachedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='dojo-tmux-fixture-')
        self.root = Path(self.temp.name)
        self.source = {'root': str(self.root), 'benchmark': str(self.root), 'evaluation': {'models': {'fixture-model': {}}}}
        self.store = Store(self.root)
        self.pulls = Pulls(self.source)
        # Disable background polling so restart behavior and reconciliation are
        # deterministic; each refresh below uses the actual isolated transport.
        self.monitor_patch = patch.object(eval_detached.CentralJobs, 'monitor', return_value=None)
        self.monitor_patch.start()
        self.manager = eval_jobs.EvaluationManager(self.store, self.pulls)
        original = eval_detached.transport
        def transport(source, identifier, action, **values):
            if action == 'launch':
                values['files']['eval_jobs.py'] += FIXTURE_EXECUTE
            return original(source, identifier, action, **values)
        self.transport_patch = patch.object(eval_detached, 'transport', side_effect=transport)
        self.transport_patch.start()
        self.cards = [dict(id=i, uuid='GPU-' + str(i), bus='0000:0%d:00.0' % i, cuda_ordinal=i, name='fixture', memory_mib=1) for i in (0, 1)]

    def tearDown(self):
        # Stop only sessions created by this fixture, never the dedicated server
        # itself (which could contain another test/application job).
        for identifier in list(self.manager.jobs):
            subprocess.run(['tmux', '-L', eval_detached.SOCKET, 'kill-session', '-t', 'dojo-' + identifier], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.transport_patch.stop()
        self.monitor_patch.stop()
        self.temp.cleanup()

    def start(self, tasks, gpus=(0, 1), note='central secret'):
        with patch.object(eval_jobs, 'gpu_inventory', return_value=self.cards):
            return self.manager.start(dict(host='fixture', model='fixture-model', tasks=tasks, gpus=list(gpus), initialization='random', max_seconds=.02, episodes=1, note=note))

    def wait_for(self, identifier, predicate, manager=None, timeout=10):
        manager = manager or self.manager
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            manager.detached.refresh(identifier)
            job = manager.get(identifier)
            if predicate(job):
                return job
            time.sleep(.06)
        self.fail('Timed out: ' + repr(manager.get(identifier)))

    def test_fifo_recovery_import_notes_and_source_isolation(self):
        job = self.start(['a', 'b', 'c'])
        identifier = job['id']
        self.wait_for(identifier, lambda j: bool(list(self.root.glob('events-*.json'))))
        restored = eval_jobs.EvaluationManager(self.store, self.pulls)
        self.assertIn('fixture', restored.active)
        final = self.wait_for(identifier, lambda j: j['status'] == 'completed' and j.get('source_synced'), manager=restored)
        self.assertEqual(final['runs'], 3)
        self.assertEqual(final['result_revision'], 3)
        self.assertEqual(len(self.store.imports), 3)
        self.assertEqual(final['tmux_session'], 'dojo-' + identifier)
        events = sorted([json.loads(p.read_text()) for p in self.root.glob('events-*.json')], key=lambda e: e['start'])
        by_task = {row['task']: row for row in events}
        self.assertLess(by_task['b']['start'], by_task['a']['finish'])
        self.assertGreaterEqual(by_task['c']['start'], by_task['a']['finish'])
        self.assertEqual(by_task['c']['gpu'], by_task['a']['gpu'])
        staged = self.root / '.dojo-evaluations' / identifier
        for name in ('payload.json', 'state.json'):
            self.assertNotIn('central secret', (staged / name).read_text())
        with self.store.connect() as db:
            self.assertEqual([row['note'] for row in db.execute('SELECT note FROM runs')], ['central secret'] * 3)
        # Recovery a second time must neither reimport nor append the note.
        again = eval_jobs.EvaluationManager(self.store, self.pulls)
        again.detached.refresh(identifier)
        self.assertEqual(len(self.store.imports), 3)

    def test_stop_survives_restart_and_skips_queued(self):
        job = self.start(['a', 'd', 'c'], gpus=(0,))
        identifier = job['id']
        self.wait_for(identifier, lambda j: (self.root / ('events-' + identifier + '-2.json')).exists())
        accepted = self.manager.stop(identifier, {})
        self.assertEqual(accepted['status'], 'stopping')
        restored = eval_jobs.EvaluationManager(self.store, self.pulls)
        final = self.wait_for(identifier, lambda j: j['status'] == 'stopped' and j.get('source_synced'), manager=restored)
        self.assertEqual(final['task_results'][0]['status'], 'completed')
        self.assertEqual(final['task_results'][1]['status'], 'stopped')
        self.assertEqual(final['task_results'][2]['status'], 'skipped')
        self.assertFalse((self.root / ('events-' + identifier + '-3.json')).exists())
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM runs').fetchone()[0], 1)
        self.assertEqual(restored.stop(identifier, {})['status'], 'stopped')

    def test_stop_preserves_prior_true_task_failure(self):
        (self.root / 'fail-b').touch()
        job = self.start(['b', 'd', 'c'], gpus=(0,))
        identifier = job['id']
        self.wait_for(identifier, lambda j: (self.root / ('events-' + identifier + '-2.json')).exists())
        self.manager.stop(identifier, {})
        final = self.wait_for(identifier, lambda j: j['status'] == 'stopped' and j.get('source_synced'))
        self.assertEqual([row['status'] for row in final['task_results']], ['error', 'stopped', 'skipped'])
        self.assertEqual(final['task_results'][0]['error'], 'fixture real failure')

    def test_changed_source_never_reconnects(self):
        job = self.start(['d'], gpus=(0,))
        self.wait_for(job['id'], lambda j: bool(list(self.root.glob('events-*.json'))))
        self.pulls.sources['fixture']['root'] = '/not-the-same-registration'
        with patch.object(eval_detached, 'transport') as transport:
            self.manager.detached.refresh(job['id'])
            transport.assert_not_called()
        state = self.manager.get(job['id'])
        self.assertEqual(state['status'], 'unknown')
        self.assertIn('registration', state['connection_error'])

    def test_unexpected_runner_exit_marks_active_tasks_and_workers(self):
        job = self.start(['d', 'a'], gpus=(0,))
        identifier = job['id']
        running = self.wait_for(identifier, lambda j: j.get('liveness', {}).get('state') == 'alive' and j['task_results'][0]['status'] == 'running')
        self.assertTrue(running['liveness']['process_alive'])
        subprocess.run(['tmux', '-L', eval_detached.SOCKET, 'kill-session', '-t', 'dojo-' + identifier], check=True)
        final = self.wait_for(identifier, lambda j: j['status'] == 'error')
        self.assertEqual(final['failure_kind'], 'unexpected_exit')
        self.assertEqual(final['liveness']['state'], 'exited')
        self.assertFalse(final['liveness']['tmux_alive'])
        self.assertFalse(final['liveness']['process_alive'])
        self.assertEqual([row['status'] for row in final['task_results']], ['error', 'skipped'])
        self.assertEqual(final['progress'], [])
        self.assertEqual(final['workers'][0]['status'], 'error')
        self.assertNotIn('fixture', self.manager.active)

    def test_transport_failure_does_not_claim_runner_exited(self):
        job = self.start(['d'], gpus=(0,))
        identifier = job['id']
        self.wait_for(identifier, lambda j: j.get('liveness', {}).get('state') == 'alive')
        with patch.object(eval_detached, 'transport', side_effect=subprocess.TimeoutExpired('ssh', 25)):
            self.manager.detached.refresh(identifier)
        unknown = self.manager.get(identifier)
        self.assertEqual(unknown['status'], 'unknown')
        self.assertEqual(unknown['liveness']['state'], 'unknown')
        self.assertIsNone(unknown['liveness']['process_alive'])
        self.assertEqual(unknown['liveness']['last_confirmed']['state'], 'alive')
        self.assertIn('fixture', self.manager.active)
        self.assertNotIn('failure_kind', unknown)

    def test_legacy_synced_exit_receives_process_evidence(self):
        job = self.start(['d'], gpus=(0,))
        identifier = job['id']
        self.wait_for(identifier, lambda j: j.get('liveness', {}).get('state') == 'alive')
        subprocess.run(['tmux', '-L', eval_detached.SOCKET, 'kill-session', '-t', 'dojo-' + identifier], check=True)
        with self.manager.lock:
            old = self.manager.jobs[identifier]
            old.update(status='error', source_synced=True, error='Detached runner exited before final state; inspect retained source logs')
            old.pop('liveness', None)
        final = self.wait_for(identifier, lambda j: j.get('liveness', {}).get('state') == 'exited')
        self.assertEqual(final['failure_kind'], 'unexpected_exit')


    def test_stop_queued_during_bootstrap_and_isolates_other_session(self):
        entered, release = threading.Event(), threading.Event()
        original_transport = eval_detached.transport
        sentinel = 'fixture-sentinel-' + __import__('uuid').uuid4().hex
        subprocess.run(['tmux', '-f', '/dev/null', '-L', eval_detached.SOCKET, 'new-session', '-d', '-s', sentinel, 'sleep 30'], check=True)
        try:
            def delayed(source, identifier, action, **values):
                if action == 'launch':
                    entered.set()
                    release.wait(5)
                return original_transport(source, identifier, action, **values)
            with patch.object(eval_detached, 'transport', side_effect=delayed):
                job = self.start(['d', 'a'], gpus=(0,))
                self.assertTrue(entered.wait(3))
                self.assertEqual(self.manager.stop(job['id'], {})['status'], 'stopping')
                release.set()
                final = self.wait_for(job['id'], lambda j: j['status'] == 'stopped' and j.get('source_synced'))
                self.assertEqual(final['task_results'][1]['status'], 'skipped')
                self.assertEqual(subprocess.run(['tmux', '-L', eval_detached.SOCKET, 'has-session', '-t', sentinel]).returncode, 0)
        finally:
            release.set()
            subprocess.run(['tmux', '-L', eval_detached.SOCKET, 'kill-session', '-t', sentinel], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class TransportAndRouteTests(unittest.TestCase):
    def test_read_refreshes_staged_history_with_active_task_progress(self):
        with tempfile.TemporaryDirectory(prefix='dojo-progress-fixture-') as directory:
            root = Path(directory)
            identifier = 'a' * 32
            folder = root / '.dojo-evaluations' / identifier
            folder.mkdir(parents=True)
            state = dict(status='running', episodes=40, workers=[{'gpu': 0}],
                         task_results=[dict(task='H01', status='completed'),
                                       dict(task='H02', status='running', gpu=0),
                                       dict(task='H03', status='running', gpu=1)],
                         progress=[dict(run='stale', values={'frame': -1})])
            (folder / 'state.json').write_text(json.dumps(state))
            for slot in range(40):
                run = root / ('evaluation-' + identifier + '-2') / 'runs' / ('run-%02d' % slot)
                run.mkdir(parents=True)
                (run / 'progress.json').write_text(json.dumps({'frame': slot}))
                (run / 'result.json').write_text('{}')
            run = root / ('evaluation-' + identifier + '-2') / 'runs' / 'current'
            run.mkdir()
            (run / 'progress.json').write_text(json.dumps({'frame': 123, 'nested': {'ignored': True}}))
            response = eval_detached.transport({'root': directory}, identifier, 'read')
            progress = response['state']['progress']
            self.assertEqual([item['task'] for item in progress], ['H02', 'H03'])
            self.assertEqual(progress[0]['run'], 'current')
            self.assertEqual(progress[0]['values'], {'frame': 123})
            self.assertEqual(progress[0]['completed_runs'], 40)
            self.assertEqual(progress[0]['total_runs'], 40)
            self.assertEqual(progress[1]['values'], {})
            self.assertEqual(progress[1]['completed_runs'], 0)
            # A read does not rewrite a running staged runner's state file.
            self.assertEqual(json.loads((folder / 'state.json').read_text()), state)

    def test_legacy_workspace_progress_and_unsafe_files(self):
        with tempfile.TemporaryDirectory(prefix='dojo-progress-legacy-') as directory:
            root = Path(directory)
            identifier = 'b' * 32
            runs = root / ('evaluation-' + identifier) / 'runs'
            run = runs / 'current-slot-00'
            run.mkdir(parents=True)
            (run / 'progress.json').write_text('{"frame": 6}')
            unsafe = runs / 'unsafe'
            unsafe.mkdir()
            (unsafe / 'progress.json').symlink_to(run / 'progress.json')
            huge = runs / 'huge'
            huge.mkdir()
            (huge / 'progress.json').write_text(' ' * 65537)
            state = dict(status='running', episodes=20, task_results=[dict(task='H01', status='queued')])
            progress = eval_detached.active_progress(root, identifier, state)
            self.assertEqual(len(progress), 1)
            self.assertEqual(progress[0]['run'], 'current-slot-00')
            self.assertEqual(progress[0]['values'], {'frame': 6, 'current_episode': 1, 'frozen_slot': 0})

    def test_initialization_defaults_and_validation(self):
        with tempfile.TemporaryDirectory(prefix='dojo-init-mode-') as directory:
            source = {'root': directory, 'evaluation': {'models': {'fixture-model': {}}}}
            with patch.object(eval_detached.CentralJobs, 'monitor'), patch.object(eval_detached.CentralJobs, 'create'):
                manager = eval_jobs.EvaluationManager(Store(Path(directory)), Pulls(source))
                base = dict(host='fixture', model='fixture-model', task='a')
                with self.assertRaisesRegex(ValueError, '180-second'):
                    manager.start(dict(base, max_seconds=15))
                with self.assertRaisesRegex(ValueError, 'official or random'):
                    manager.start(dict(base, initialization='unrecognized'))
                official = manager.start(base)
                self.assertEqual((official['initialization'], official['episodes'], official['max_seconds']), ('official', 20, 180))
                manager.active.clear()
                free = manager.start(dict(base, initialization='random', max_seconds=15))
                self.assertEqual((free['initialization'], free['episodes'], free['max_seconds']), ('random', 1, 15))

    def test_native_stop_delivers_cleanup_signal(self):
        with tempfile.TemporaryDirectory(prefix='dojo-native-signal-fixture-') as directory:
            root = Path(directory)
            config = root / 'config.json'
            config.write_text('{}')
            (root / 'evaluate.py').write_text('''import signal, sys, time
from pathlib import Path
root = Path(__file__).parent
if sys.argv[1] == 'run':
    def cleanup(sig, frame):
        (root / 'native-cleaned').write_text('SIGTERM cleanup')
        raise SystemExit(143)
    signal.signal(signal.SIGTERM, cleanup)
    (root / 'native-ready').touch()
    while True:
        time.sleep(.05)
''')
            stop = root / 'stop'
            source = dict(root=str(root), benchmark=str(root), evaluation=dict(config=str(config), models={'fixture': {'checkpoint': 'fixture', 'preset': 'fixture'}}))
            request = dict(host='fixture', model='fixture', task='a', episodes=1, max_seconds=.02, _stop_file=str(stop))
            results = []
            errors = []
            def run():
                try:
                    results.append(eval_jobs.execute(source, request, 'f' * 32, 30, 10))
                except Exception as exc:
                    errors.append(exc)
            worker = threading.Thread(target=run)
            worker.start()
            deadline = time.monotonic() + 5
            while not (root / 'native-ready').exists() and time.monotonic() < deadline:
                time.sleep(.03)
            self.assertTrue((root / 'native-ready').exists())
            stop.touch()
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual((root / 'native-cleaned').read_text(), 'SIGTERM cleanup')
            self.assertIn('stopped by user', results[0]['error'])
            self.assertTrue(results[0]['stopped'])
            self.assertEqual(results[0]['bundle']['runs'], [])

    def test_launch_and_monitoring_routes_are_separate(self):
        import dashboard
        from unittest.mock import Mock
        captured = {}
        class Server:
            def __init__(self, address, handler):
                captured['handler'] = handler
                self.server_port = 1
            def serve_forever(self):
                raise KeyboardInterrupt
            def server_close(self):
                pass
        store = Mock(path='fixture.sqlite')
        store.evaluations.start.return_value = {'id': 'e' * 32, 'status': 'queued'}
        with patch.object(dashboard, 'ThreadingHTTPServer', Server):
            dashboard.serve(store, '127.0.0.1', 1)
        Handler = captured['handler']
        handler = object.__new__(Handler)
        handler.local_request = lambda: True
        handler.send_json = Mock()
        handler.body = lambda: b'{}'
        handler.path = '/api/evaluation-launches'
        handler.do_POST()
        handler.send_json.assert_called_with(202, {'id': 'e' * 32, 'status': 'queued'}, {'Location': '/api/evaluations/' + 'e' * 32})
        handler.path = '/api/evaluations'
        handler.do_POST()
        self.assertEqual(handler.send_json.call_args[0][0], 405)
        self.assertEqual(store.evaluations.start.call_count, 1)
        handler.path = '/api/evaluation-launches'
        handler.do_GET()
        self.assertEqual(handler.send_json.call_args[0][0], 405)
        handler.path = '/api/evaluations'
        handler.do_GET()
        self.assertEqual(handler.send_json.call_args[0][0], 200)
        store.evaluations.list.assert_called_once()


if __name__ == '__main__':
    unittest.main()
