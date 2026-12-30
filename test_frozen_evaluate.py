"""CPU-only contract checks for the pinned frozen evaluator adapter."""
import importlib.util
import json
from pathlib import Path
import py_compile
import tempfile
import unittest
from unittest.mock import patch
import frozen_evaluate


class FrozenAdapterTests(unittest.TestCase):
    def test_pinned_overlay_preserves_worker_restore_and_selects_prefix(self):
        benchmark = Path('/home/eai/HumanoidDojo-Benchmark')
        if not benchmark.exists():
            self.skipTest('Pinned benchmark checkout unavailable')
        with tempfile.TemporaryDirectory() as folder:
            entry = frozen_evaluate.build_overlay(benchmark, folder)
            for file in entry.parent.glob('*.py'):
                py_compile.compile(str(file), doraise=True)
            spec = importlib.util.spec_from_file_location('_test_frozen_entry', entry)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertEqual(module.select_cases(['H01', 'H03'], 2), [('H01', 0), ('H01', 1), ('H03', 0), ('H03', 1)])
            self.assertEqual(module.select_cases(['H08'], 1, [6, 2]), [('H08', 6), ('H08', 2)])
            for slots in ([], [6, 6], [-1], [20], [True], ['6']):
                with self.assertRaises(ValueError):
                    module.select_cases(['H08'], 1, slots)
            for count in (0, 21, True):
                with self.assertRaises(ValueError):
                    module.select_cases(['H01'], count)
            worker = (entry.parent/'simulation_worker.py').read_text()
            self.assertNotIn('from random_start import generate', worker)
            self.assertIn('restore(env, adapter, case)', worker)
            self.assertIn("case = asset['cases'][request['trial']]", worker)
            self.assertIn("trial=request['trial']", worker)
            # This only reads JSON and imports the CPU CLI; no workers are run.
            reference = Path('/home/eai/HumanoidDojo-runtime/xr1-runtime/runtime/xr1-741')
            if reference.exists():
                self.assertEqual(module.reference_capture(reference)['master_seed'], 20261201)
            fixture = Path(folder)/'reference'
            (fixture/'deployment').mkdir(parents=True)
            config = fixture/'deployment/config.json'
            for seed in (None, True, '20261201', 20261201.0, 17):
                config.write_text(json.dumps({'master_seed': seed}))
                with self.assertRaises(ValueError):
                    module.reference_capture(fixture)
            config.write_text(json.dumps({'master_seed': 20261201, 'other': 'retained'}))
            self.assertEqual(module.reference_capture(fixture), {'master_seed': 20261201, 'other': 'retained'})
            source = entry.read_text()
            self.assertNotIn('secrets.randbits(63)', source)
            self.assertEqual(source.count("policy_seed_mode='reference_master_seed'"), 3)
            receipt = json.loads((entry.parent/'frozen-overlay.json').read_text())
            self.assertEqual(receipt['policy_seed_mode'], 'reference_master_seed')
            self.assertEqual(receipt['reference_master_seed'], 20261201)
            self.assertIn('official_frozen_slots', entry.read_text())
            self.assertIn('frozen_slot=trial', entry.read_text())
            self.assertIn("initial_state_sha256=case['sha256']", entry.read_text())

    def test_source_patch_fails_closed(self):
        for source in ('missing', 'xx xx'):
            with self.assertRaises(ValueError):
                frozen_evaluate.replace_once(source, 'xx', 'yy')

    def test_random_delegates_unchanged_official_flags(self):
        with patch('frozen_evaluate.run_and_wait', return_value=0) as call:
            self.assertEqual(frozen_evaluate.main(['--benchmark', '/repo', '--initial-state-mode', 'random', 'run', '--episodes', '4']), 0)
            self.assertEqual(call.call_args.args[0][-3:], ['run', '--episodes', '4'])


if __name__ == '__main__':
    unittest.main()
