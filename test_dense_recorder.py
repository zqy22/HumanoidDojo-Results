"""CPU-only native replay regression; run with the pinned eval-sim Python."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import frozen_evaluate


class DenseReplayTests(unittest.TestCase):
    def test_dynamic_equality_and_auxiliary_state_round_trip(self):
        try:
            import mujoco as mj
            import numpy as np
        except ImportError:
            self.skipTest('Run with pinned eval-sim Python for native replay validation')
        runtime = Path('/home/eai/HumanoidDojo-runtime/xr1-runtime/runtime/xr1-741/active/releases/outcome_compact_v2_20261202')
        sys.path.insert(0, str(runtime))
        import trajectory_archive as archive
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            entry = frozen_evaluate.build_overlay('/home/eai/HumanoidDojo-Benchmark', folder/'overlay')
            spec = importlib.util.spec_from_file_location('_dense_worker_test', entry.parent/'simulation_worker.py')
            worker = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(worker)
            worker.DenseRecorder.retain_mutable_state = True
            model = mj.MjModel.from_xml_string('''<mujoco><worldbody><body name="a"><freejoint/><geom size=".1" mass="1"/></body><body name="b" pos="1 0 0"><freejoint/><geom size=".1" mass="1"/></body></worldbody><equality><weld body1="a" body2="b" active="false"/></equality></mujoco>''')
            data = mj.MjData(model)
            env = types.SimpleNamespace(model=model, data=data,
                whiteboard=types.SimpleNamespace(erased=np.zeros(2)),
                magnet=types.SimpleNamespace(previous=np.zeros(2), previous_drag=np.zeros(2)))
            # Build native helper in a temporary directory, leaving runtime untouched.
            NativeSnapshot = archive.NativeSnapshot
            with patch.object(archive, 'NativeSnapshot', side_effect=lambda: NativeSnapshot(folder/'native')):
                recorder = worker.DenseRecorder(env, folder/'trajectory', identity={}, case={}, task_spec={}, codec={})
            recorder.control(0, np.zeros(3), token=np.zeros(2), hands=np.zeros(2), global_step=0, scored_step=0)
            recorder.inference(0, rgb=np.zeros((2, 2, 3), dtype=np.uint8), state=np.zeros(3),
                               actions=np.zeros((1, 3)), seed=1, prompt='test', global_step=0,
                               scored_step=0, latency_s=0.)
            recorder.capture('initial', 'preparation', 0, 0)
            initial = model.eq_data.copy()
            model.eq_data[0, 0] += .123
            data.eq_active[0] = 1
            data.time = .02
            env.whiteboard.erased[1] = 7
            recorder.capture('physics', 'scored', 10, 10)
            final = model.eq_data.copy()
            recorder.close('returned', None)
            root = folder/'trajectory'
            manifest = json.loads((root/'manifest.json').read_text())
            self.assertTrue(manifest['complete'])
            self.assertTrue(manifest['replay_requires_physical_archive'])
            self.assertFalse(json.loads((root/'recording.json').read_text())['model_static_fields_unchanged'])
            reader = archive.TrajectoryReader(root/'physical')
            self.assertEqual(len(list(reader.arrays('control'))), 1)
            self.assertEqual(len(list(reader.arrays('inference'))), 1)
            self.assertEqual(reader.manifest['sample_rate_hz'], 50)
            self.assertFalse(reader.manifest['records_every_physics_step'])
            frames = list(reader.frames())
            self.assertEqual(len(frames), 3)
            state = archive.PhysicalState(env, NativeSnapshot(folder/'native'), reader.manifest['state_schema'])
            state.restore(frames[0]['state'])
            np.testing.assert_array_equal(model.eq_data, initial)
            self.assertEqual(data.eq_active[0], 0)
            self.assertEqual(env.whiteboard.erased[1], 0)
            state.restore(frames[1]['state'])
            np.testing.assert_array_equal(model.eq_data, final)
            self.assertEqual(data.eq_active[0], 1)
            self.assertEqual(env.whiteboard.erased[1], 7)
            # Official reader must reject altered native bytes rather than accept them.
            chunk = root/'physical'/reader.manifest['chunks'][0]['path']
            content = bytearray(chunk.read_bytes()); content[-1] ^= 1; chunk.write_bytes(content)
            with self.assertRaisesRegex(ValueError, 'checksum'):
                list(reader.frames())


if __name__ == '__main__':
    unittest.main()
