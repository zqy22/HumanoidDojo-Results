"""CPU-only official-slot coverage, exact scheduling and import contracts."""
import copy
import hashlib
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import collector
import dashboard
import eval_detached
import eval_jobs
from test_eval_detached import Store, Pulls

CHECKPOINT = 'a' * 64
STATE = ['%064x' % (slot + 1) for slot in range(20)]
MANIFEST = ['%064x' % (slot + 101) for slot in range(20)]


def candidate(slot, **fields):
    return dict(dict(task='H08', slot=slot, checkpoint=CHECKPOINT,
                     initial_state_sha256=STATE[slot], initial_state_manifest_sha256=MANIFEST[slot]), **fields)


class FillMissingTests(unittest.TestCase):
    def test_h08_exact_remainder_and_checkpoint_state_manifest_identity(self):
        candidates = [candidate(slot) for slot in range(7)]
        candidates += [candidate(7, checkpoint='b' * 64), candidate(8, initial_state_sha256='c' * 64), candidate(9, task='H01'), candidate(10, initial_state_manifest_sha256='d' * 64)]
        plan = eval_jobs.plan_frozen_slots(candidates, 'H08', CHECKPOINT, STATE, MANIFEST)
        self.assertEqual(plan['covered_slots'], list(range(7)))
        self.assertEqual(plan['scheduled_slots'], list(range(7, 20)))
        self.assertFalse(plan['no_op'])
        complete = eval_jobs.plan_frozen_slots([candidate(slot) for slot in range(20)], 'H08', CHECKPOINT, STATE, MANIFEST)
        self.assertTrue(complete['no_op'])
        self.assertEqual(complete['scheduled_slots'], [])
        for checkpoint in ('', 'Pi05', None, 'a' * 63):
            with self.assertRaises(ValueError):
                eval_jobs.plan_frozen_slots(candidates, 'H08', checkpoint, STATE, MANIFEST)

    def test_opt_in_boolean_official_only_and_twenty_target(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(eval_detached.CentralJobs, 'monitor'), patch.object(eval_detached.CentralJobs, 'create') as create:
            manager = eval_jobs.EvaluationManager(Store(Path(tmp)), Pulls({'root': tmp, 'evaluation': {'models': {'fixture': {}}}}))
            request = dict(host='fixture', model='fixture', task='a')
            for value in (0, 1, None, 'true'):
                with self.assertRaisesRegex(ValueError, 'boolean'):
                    manager.start(dict(request, fill_missing_slots=value))
            with self.assertRaisesRegex(ValueError, 'official'):
                manager.start(dict(request, fill_missing_slots=True, initialization='random'))
            with self.assertRaisesRegex(ValueError, '180-second'):
                manager.start(dict(request, fill_missing_slots=True, max_seconds=120))
            with patch.object(manager, 'coverage_candidates', return_value=[]):
                job = manager.start(dict(request, fill_missing_slots=True, episodes=3))
            self.assertEqual(job['episodes'], 20)
            self.assertTrue(job['fill_missing_slots'])
            self.assertNotIn('_coverage_candidates', job)
            self.assertEqual(create.call_args.args[2]['_coverage_candidates'], [])

    def test_visible_judged_pinned_official_candidates_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(dashboard, 'load_catalog', return_value={'tasks': []}), patch.object(eval_detached.CentralJobs, 'monitor'):
            root = Path(tmp)
            config = root / 'sources.json'
            config.write_text('{}')
            store = dashboard.Store(root / 'db.sqlite', pull_sources=config)
            good = dict(host='fixture', suite='Main', task='H08', model='label is not identity', status='completed', source_path='trial', run_key='trial',
                        success=False, protocol='phase-completion-v1-20261203', observer_revision='main-grid-v2', max_sim_seconds=180, seed='20261201', commit=eval_jobs.FROZEN_PIN, checkpoint=CHECKPOINT,
                        initialization='official_frozen_slots', evidence=dict(kind='rollout', frozen_slot=0, policy_seed_mode='reference_master_seed', initial_state_sha256=STATE[0], initial_state_manifest_sha256=MANIFEST[0]))
            variants = [{}, {'success': None}, {'success': True, 'status': 'ERROR'}, {'initialization': 'fresh_spatial_randomization'}, {'host': 'other'}, {'task': 'H01'}, {'checkpoint': 'label'}, {'seed': '1'}, {'commit': 'wrong'}, {'observer_revision': 'wrong'}, {'protocol': 'wrong'}, {'verdict': 'REVIEW'}, {'max_sim_seconds': 120}, {'evidence': dict(good['evidence'], kind='preflight')}, {'evidence': dict(good['evidence'], policy_seed_mode='random')}, {'evidence': dict(good['evidence'], frozen_slot=True)}, {'evidence': dict(good['evidence'], initial_state_manifest_sha256='')}]
            rows = [dict(good, run_key=str(index), **change) for index, change in enumerate(variants)]
            # A valid successful duplicate is excluded by a registry tombstone.
            rows.append(dict(good, run_key='deleted', success=True))
            store.import_bytes(json.dumps(dict(schema=collector.SCHEMA, exported_at='2026-12-23T00:00:00Z', runs=rows)).encode())
            with store.connect() as db:
                db.execute("INSERT INTO tombstones VALUES ('fixture','Main','deleted','2026-12-23','registry',NULL)")
            candidates = store.evaluations.coverage_candidates('fixture', ['H08'])
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0], candidate(0))

    def test_sparse_slots_and_checkpoint_change_fail_closed_before_import(self):
        class Runner(eval_jobs.EvaluationManager):
            source_runner = True
        for fingerprint, success, expected in [(CHECKPOINT, False, 'completed'), ('b' * 64, True, 'error'), (CHECKPOINT, None, 'partial')]:
            with self.subTest(fingerprint=fingerprint), tempfile.TemporaryDirectory() as tmp:
                store = Store(Path(tmp))
                manager = Runner(store, None)
                plan = dict(covered_slots=[slot for slot in range(20) if slot != 19], scheduled_slots=[19], checkpoint_sha256=CHECKPOINT, no_op=False)
                row = dict(host='fixture', suite='Main', task='H08', run_key='sparse', status='completed', success=success, checkpoint=fingerprint,
                           initialization='official_frozen_slots', evidence=dict(kind='rollout', frozen_slot=19, initial_state_sha256=STATE[19], initial_state_manifest_sha256=MANIFEST[19]))
                request = dict(host='fixture', task='H08', episodes=20, max_seconds=180, note='', initialization='official', fill_missing_slots=True, _coverage_candidates=[candidate(0), candidate(1, task='H01')])
                manager.jobs['job'] = dict(task_results=[dict(task='H08')])
                with patch.object(eval_jobs, 'execute', return_value=dict(bundle=dict(runs=[row]), slot_plan=plan, workspace='fixture')) as execute:
                    manager.run('job', {}, request)
                self.assertEqual(manager.jobs['job']['status'], expected)
                self.assertEqual(execute.call_args.args[1]['_coverage_candidates'], [candidate(0)])
                self.assertEqual(len(store.imports), int(expected != 'error'))
                self.assertEqual(manager.jobs['job']['task_results'][0]['scheduled_slots'], [19])

    def test_progress_uses_missing_denominator_and_stopped_rows_stay_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / 'evaluation-job-1'
            workspace.mkdir()
            plan = dict(covered_slots=list(range(7)), scheduled_slots=list(range(7, 20)))
            (workspace / 'dashboard-slot-plan.json').write_text(json.dumps(plan))
            state = dict(status='running', episodes=20, fill_missing_slots=True, workers=[{}], task_results=[dict(task='H08', status='running')])
            progress = eval_detached.active_progress(root, 'job', state)
            self.assertEqual(progress[0]['total_runs'], 13)
            self.assertEqual(progress[0]['scheduled_slots'], list(range(7, 20)))
            state['task_results'][0]['status'] = 'stopped'
            self.assertEqual(eval_detached.active_progress(root, 'job', state), [])
            state['workers'] = []
            self.assertEqual(eval_detached.active_progress(root, 'job', state), [])


if __name__ == '__main__':
    unittest.main()
