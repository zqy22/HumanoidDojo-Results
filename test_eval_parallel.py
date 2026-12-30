"""CPU-only dashboard parallel scheduling and VRAM contract regressions."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import eval_jobs
import eval_detached
from test_eval_detached import Store, Pulls

class ParallelTests(unittest.TestCase):
    def test_vram_profile(self):
        card = dict(name='NVIDIA GeForce RTX 5090', memory_free_mib=30498)
        self.assertEqual(eval_jobs.recommended_parallelism(card), 4)
        card['memory_free_mib'] = 30497
        self.assertEqual(eval_jobs.recommended_parallelism(card), 3)
        card['memory_free_mib'] = 20974
        self.assertEqual(eval_jobs.recommended_parallelism(card), 1)
        card['memory_free_mib'] = 16012
        self.assertEqual(eval_jobs.recommended_parallelism(card), 0)
        card['name'] = 'RTX 4090'
        self.assertIsNone(eval_jobs.recommended_parallelism(card))

    def test_validation_and_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            source = {'root': directory, 'evaluation': {'models': {'fixture': {}}}}
            with patch.object(eval_detached.CentralJobs, 'monitor'), patch.object(eval_detached.CentralJobs, 'create'):
                manager = eval_jobs.EvaluationManager(Store(Path(directory)), Pulls(source))
                base = dict(host='fixture', model='fixture', task='a')
                for value in (True, 0, 5, 2.0, '2'):
                    with self.assertRaisesRegex(ValueError, 'parallelism'):
                        manager.start(dict(base, parallelism=value))
                with self.assertRaisesRegex(ValueError, 'selected physical GPUs'):
                    manager.start(dict(base, parallelism=2))
                with patch.object(eval_jobs, 'gpu_inventory', return_value=[{'id': 0}]), patch.object(eval_jobs, 'parallel_capability', return_value={'supported': True}):
                    job = manager.start(dict(base, parallelism=4, episodes=1, gpus=[0]))
                    self.assertEqual(job['parallelism'], 4)
                    self.assertEqual(job['episodes'], 1)

    def test_progress_contains_all_active_slots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            identifier = 'a' * 32
            runs = root / ('evaluation-' + identifier + '-1') / 'runs'
            for slot in (0, 1):
                run = runs / ('H01-slot-%02d' % slot)
                run.mkdir(parents=True)
                (run / 'progress.json').write_text('{"frame": 3}')
            state = dict(status='running', episodes=2, parallelism=2, workers=[{'gpu': 0}], task_results=[dict(task='H01', gpu=0, status='running')])
            snapshot = eval_detached.active_progress(root, identifier, state)[0]
            self.assertEqual([row['run'] for row in snapshot['active_runs']], ['H01-slot-00', 'H01-slot-01'])
            self.assertEqual([row['values']['frozen_slot'] for row in snapshot['active_runs']], [0, 1])
            self.assertTrue(all('current_episode' not in row['values'] for row in snapshot['active_runs']))
            self.assertEqual(snapshot['values']['current_episode'], 1)

    def test_gpu_endpoint_model_and_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            source = {'root': directory, 'evaluation': {'models': {'fixture': {}}}}
            with patch.object(eval_detached.CentralJobs, 'monitor'):
                manager = eval_jobs.EvaluationManager(Store(Path(directory)), Pulls(source))
                with patch.object(eval_jobs, 'gpu_inventory', return_value=[dict(id=0, name='RTX 5090', memory_free_mib=31000)]), patch.object(eval_jobs, 'parallel_capability', return_value={'supported': True}):
                    response = manager.gpus('fixture', 'fixture')
                    self.assertTrue(response['parallel_supported'])
                    self.assertEqual(response['gpus'][0]['recommended_parallelism'], 4)
                    self.assertFalse(manager.gpus('fixture')['parallel_supported'])

if __name__ == '__main__':
    unittest.main()
