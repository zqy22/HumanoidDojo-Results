"""CPU-only per-run result verification and partial import regressions."""
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import collector
import eval_jobs
import pull_sources
from test_eval_detached import Store

DEVICE = dict(id=0, uuid='GPU-12345678-abcd-efab-1234-123456789abc', bus='0000:01:00.0', cuda_ordinal=0)
CHECKPOINT = 'a' * 64


def native(slot=0, **changes):
    row = dict(public_task='H08', trial=slot, frozen_slot=slot,
               status='SUCCESS', error=None, workers_stopped=True, preflight_only=False,
               stage_score=dict(status='SUCCESS', success=True),
               initial_state_selection='official_frozen_slots', policy_seed_mode='reference_master_seed',
               checkpoint_sha256=CHECKPOINT, initial_state_sha256='b' * 64,
               initial_state_manifest_sha256='c' * 64)
    row.update(changes)
    return row


def kit_log(prefix='12345678abcd'):
    return '| 0 | RTX fixture | Yes | a | b | c | d |\n| a | b | c | d | e | f | ' + prefix + '... |\n'


def artifact(workspace, name, row, kit=True):
    directory = workspace / 'runs' / name
    directory.mkdir(parents=True)
    (directory / 'result.json').write_text(json.dumps(row))
    if kit:
        (directory / 'renderer').mkdir()
        (directory / 'renderer' / 'kit.log').write_text(kit_log())
    return directory


def normalized(slot=0, key=None, **changes):
    row = dict(host='fixture', suite='Main', task='H08', run_key=key or 'slot-' + str(slot),
               status='SUCCESS', success=True, checkpoint=CHECKPOINT,
               initialization='official_frozen_slots', evidence=dict(kind='rollout', frozen_slot=slot,
               initial_state_sha256='b' * 64, initial_state_manifest_sha256='c' * 64))
    row.update(changes)
    return row


class ReceiptTests(unittest.TestCase):
    def test_bad_siblings_do_not_veto_completed_runs_in_serial_or_parallel(self):
        for parallelism in (1, 3):
            with self.subTest(parallelism=parallelism), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                good = artifact(workspace, 'complete', native())
                artifact(workspace, 'interrupted', native(1, status='ERROR', error='KeyboardInterrupt'), kit=False)
                artifact(workspace, 'missing-log', native(2), kit=False)
                wrong = artifact(workspace, 'wrong-gpu', native(3))
                (wrong / 'renderer' / 'kit.log').write_text(kit_log('ffffffff'))
                malformed = artifact(workspace, 'malformed', native(4))
                (malformed / 'result.json').write_text('{')
                artifact(workspace, 'no-score', native(5, stage_score={}))
                artifact(workspace, 'still-running', native(6, workers_stopped=False))
                artifact(workspace, 'missing-state', native(7, initial_state_sha256=''))
                request = dict(task='H08', episodes=8, initialization='official', parallelism=parallelism)
                receipt, rejected = eval_jobs.verify_result_artifacts(workspace, request, DEVICE)
                path = 'runs/complete/result.json'
                self.assertEqual(receipt['results'], [path])
                self.assertEqual(len(rejected), 7)
                self.assertEqual(receipt['result_sha256'][path], hashlib.sha256((good / 'result.json').read_bytes()).hexdigest())
                self.assertEqual(receipt['kit_sha256'][path], hashlib.sha256((good / 'renderer' / 'kit.log').read_bytes()).hexdigest())
                self.assertEqual(json.loads((good / 'gpu-selection.json').read_text()), DEVICE)
                self.assertFalse((wrong / 'gpu-selection.json').exists())

    def test_retry_and_duplicate_slot_publish_only_latest_completed_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = artifact(root, 'old-completed', native())
            failed = artifact(root, 'failed-retry', native(status='ERROR', error='child failed'), kit=False)
            retry = artifact(root, 'retry-completed', native())
            for when, path in enumerate((old, failed, retry), 1):
                os.utime(path / 'result.json', (when, when))
            receipt, rejected = eval_jobs.verify_result_artifacts(root, dict(task='H08', episodes=1, initialization='official'), DEVICE)
            self.assertEqual(receipt['results'], ['runs/retry-completed/result.json'])
            self.assertEqual(len(rejected), 1)
            self.assertFalse((old / 'gpu-selection.json').exists())

    def test_without_gpu_selection_uses_same_completion_and_episode_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact(root, 'complete', native(), kit=False)
            artifact(root, 'preflight', native(1, preflight_only=True), kit=False)
            artifact(root, 'error', native(2, status='ERROR'), kit=False)
            artifact(root, 'out-of-cohort', native(20), kit=False)
            receipt, rejected = eval_jobs.verify_result_artifacts(root, dict(task='H08', episodes=3, initialization='random'), None)
            self.assertEqual(receipt['results'], ['runs/complete/result.json'])
            self.assertEqual(receipt['kit_sha256'], {})
            self.assertEqual(len(rejected), 3)

    def test_symlink_artifacts_are_not_attested(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = artifact(root, 'complete', native())
            linked = root / 'runs' / 'linked'
            linked.symlink_to(good, target_is_directory=True)
            receipt, rejected = eval_jobs.verify_result_artifacts(root, dict(task='H08', episodes=1, initialization='official'), DEVICE)
            self.assertEqual(receipt['results'], ['runs/complete/result.json'])
            self.assertEqual(len(rejected), 1)

    def test_normalized_validation_is_independent_and_ignores_old_errors(self):
        request = dict(host='fixture', task='H08', episodes=2, initialization='official', gpu_device=DEVICE)
        good = normalized()
        good['evidence']['physical_gpu'] = dict(selected=DEVICE, verified=True)
        second = normalized(1)
        second['evidence']['physical_gpu'] = dict(selected=DEVICE, verified=True)
        bad = [normalized(status='ERROR'), normalized(1), normalized(1, checkpoint='label'), normalized(1, task='H01'), None]
        rows, rejected = eval_jobs.select_importable_runs(bad + [good, copy.deepcopy(good), second], request, {0, 1})
        self.assertEqual(rows, [good, second])
        self.assertEqual(len(rejected), 6)

    def test_manager_keeps_partial_results_and_recovers_completed_slot(self):
        class Runner(eval_jobs.EvaluationManager):
            source_runner = True
        for episodes, expected in ((2, 'completed'), (3, 'partial')):
            with self.subTest(episodes=episodes), tempfile.TemporaryDirectory() as tmp:
                store = Store(Path(tmp))
                manager = Runner(store, None)
                manager.jobs['job'] = dict(task_results=[dict(task='H08')])
                request = dict(host='fixture', task='H08', episodes=episodes, max_seconds=180, note='', initialization='official')
                rows = [normalized(status='ERROR'), normalized(), normalized(1), normalized(1, key='duplicate'), normalized(2, checkpoint='missing')]
                with patch.object(eval_jobs, 'execute', return_value=dict(bundle=dict(runs=rows), workspace='fixture')) as execute:
                    manager.run('job', {}, request)
                self.assertEqual(manager.jobs['job']['status'], expected)
                self.assertEqual(manager.jobs['job']['runs'], 2)
                self.assertEqual(execute.call_args.args[3], 600 + episodes * 1440 * 2)
                with store.connect() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM runs').fetchone()[0], 2)

    def test_real_helper_partial_gpu_receipt_survives_repeat_pulls_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'collector.py').write_text(Path(collector.__file__).read_text())
            cli = """import json,sys
from pathlib import Path
args=sys.argv[1:]
if 'run' in args:
    config=json.loads(Path(args[args.index('--config')+1]).read_text())
    root=Path(config['workspace'])
    good=root/'runs'/'complete'
    good.mkdir(parents=True)
    (good/'renderer').mkdir()
    (good/'result.json').write_text(%r)
    (good/'renderer'/'kit.log').write_text(%r)
    failed=root/'runs'/'interrupted'
    failed.mkdir()
    (failed/'result.json').write_text(%r)
    raise SystemExit(1)
""" % (json.dumps(native()), kit_log(), json.dumps(native(1, status='ERROR', error='KeyboardInterrupt')))
            (root / 'evaluate.py').write_text(cli)
            (root / 'frozen_evaluate.py').write_text(cli)
            inventory = root / 'nvidia-smi'
            inventory.write_text('#!/bin/sh\nprintf "%s\\n" "0, ' + DEVICE['uuid'] + ', ' + DEVICE['bus'] + '"\n')
            inventory.chmod(0o700)
            config = root / 'config.json'
            config.write_text(json.dumps(dict(backend='conda')))
            source = dict(root=str(root), benchmark=str(root), evaluation=dict(config=str(config), models=dict(fixture=dict(checkpoint='fixture', preset='fixture'))))
            request = dict(host='fixture', model='fixture', task='H08', episodes=2, max_seconds=180, initialization='official', gpu_device=DEVICE)
            with patch.object(eval_jobs, '__file__', str(root / 'eval_jobs.py')), patch.dict(os.environ, PATH=str(root) + os.pathsep + os.environ['PATH']):
                result = eval_jobs.execute(source, request, 'gpu-receipt-fixture', 20, 5)
            self.assertIsNotNone(result['error'])
            self.assertEqual(len(result['bundle']['runs']), 1)
            first = pull_sources.collect_source('fixture', source)
            second = pull_sources.collect_source('fixture', source)
            self.assertEqual(first, second)
            pulled = json.loads(first)['runs']
            self.assertEqual(len(pulled), 1)
            self.assertEqual(pulled[0]['run_key'], result['bundle']['runs'][0]['run_key'])
            self.assertEqual(pulled[0]['evidence']['physical_gpu'], dict(selected=DEVICE, verified=True))
            workspace = root / 'evaluation-gpu-receipt-fixture'
            receipt = json.loads((workspace / 'gpu-verified.json').read_text())
            self.assertEqual(receipt['results'], ['runs/complete/result.json'])
            # A raw failed sibling cannot be introduced through a later pull.
            rejected = workspace / 'runs' / 'interrupted' / 'result.json'
            rejected.write_text(json.dumps(native(1)))
            self.assertEqual(len(json.loads(pull_sources.collect_source('fixture', source))['runs']), 1)
            good = workspace / 'runs' / 'complete' / 'result.json'
            raw = good.read_bytes()
            good.write_text(json.dumps(native(status='ERROR')))
            self.assertEqual(json.loads(pull_sources.collect_source('fixture', source))['runs'], [])
            good.write_bytes(raw)
            (good.parent / 'renderer' / 'kit.log').write_text(kit_log('ffffffff'))
            self.assertEqual(json.loads(pull_sources.collect_source('fixture', source))['runs'], [])

    def test_helper_writes_empty_receipt_and_random_overlay_command(self):
        # Exercise the real isolated helper transport against a tiny fake CLI.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'collector.py').write_text(Path(collector.__file__).read_text())
            cli = '''import json,sys
from pathlib import Path
args=sys.argv[1:]
if 'run' in args:
    config=json.loads(Path(args[args.index('--config')+1]).read_text())
    root=Path(config['workspace'])
    (root/'invocation.json').write_text(json.dumps(args))
    run=root/'runs'/'invalid'
    run.mkdir(parents=True)
    (run/'result.json').write_text(json.dumps(dict(public_task='H08',status='ERROR',error='fixture')))
'''
            (root / 'evaluate.py').write_text(cli)
            (root / 'frozen_evaluate.py').write_text(cli)
            config = root / 'config.json'
            config.write_text('{}')
            source = dict(root=str(root), benchmark=str(root), evaluation=dict(config=str(config), models=dict(fixture=dict(checkpoint='fixture', preset='fixture'))))
            request = dict(host='fixture', model='fixture', task='H08', episodes=1, max_seconds=180, initialization='random')
            with patch.object(eval_jobs, '__file__', str(root / 'eval_jobs.py')):
                result = eval_jobs.execute(source, request, 'receipt-fixture', 20, 5)
            self.assertEqual(result['bundle']['runs'], [])
            workspace = root / 'evaluation-receipt-fixture'
            self.assertTrue(json.loads((workspace / 'dashboard-job.json').read_text())['receipt_required'])
            self.assertEqual(json.loads((workspace / 'evaluation-verified.json').read_text())['results'], [])
            args = json.loads((workspace / 'invocation.json').read_text())
            self.assertEqual(args[args.index('--initial-state-mode') + 1], 'random')
            self.assertEqual(args[args.index('--job-overlay') + 1], str(workspace / '.random-evaluator'))


if __name__ == '__main__':
    unittest.main()
