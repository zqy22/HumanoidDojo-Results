"""CPU-only launch metadata, durable pull and checkpoint registry regressions."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import collector
import dashboard
import eval_detached
import eval_jobs
from pull_sources import HostManager, load_sources
from test_eval_detached import Store, Pulls


class ModelVersionTests(unittest.TestCase):
    def test_launch_defaults_trim_validation_and_persistence(self):
        for label, expected in [(None, ''), ('  pi05 step 12000  ', 'pi05 step 12000')]:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                with patch.object(eval_detached.CentralJobs, 'monitor'), patch.object(eval_detached.CentralJobs, 'create') as create:
                    manager = eval_jobs.EvaluationManager(Store(Path(tmp)), Pulls({'root': tmp, 'evaluation': {'models': {'fixture': {}}}}))
                    request = dict(host='fixture', model='fixture', task='a', note='independent note')
                    for invalid in (None, 1, 'x' * 121, 'a\nb', 'a\rb', 'a\tb', 'a\u2028b'):
                        with self.assertRaisesRegex(ValueError, 'model_version'):
                            manager.start(dict(request, model_version=invalid))
                    if label is not None:
                        request['model_version'] = label
                    job = manager.start(request)
                    self.assertEqual(job['model_version'], expected)
                    self.assertEqual(job['note'], 'independent note')
                    self.assertEqual(create.call_args.args[2]['model_version'], expected)

    def test_source_metadata_survives_regular_collection_and_reimport(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / 'source' / 'evaluation-test' / 'runs' / 'trial'
            runs.mkdir(parents=True)
            raw = json.dumps({'public_task': 'H01', 'model': 'pi05', 'checkpoint_sha256': 'unchanged', 'status': 'completed'}).encode()
            (runs / 'result.json').write_bytes(raw)
            metadata = runs / 'dashboard-metadata.json'
            metadata.write_text(json.dumps({'model_version': 'step 12000', 'result_sha256': hashlib.sha256(raw).hexdigest()}))
            first = collector.collect(root / 'source', 'fixture')
            second = collector.collect(root / 'source', 'fixture')
            self.assertEqual(first['runs'][0]['model_version'], 'step 12000')
            self.assertEqual(second['runs'][0]['model_version'], 'step 12000')
            config = root / 'sources.json'
            config.write_text('{}')
            with patch.object(dashboard, 'load_catalog', return_value={'tasks': []}), patch.object(eval_detached.CentralJobs, 'monitor'):
                store = dashboard.Store(root / 'db.sqlite', pull_sources=config)
                store.import_bytes(json.dumps(first).encode())
                legacy = copy.deepcopy(second)
                legacy['runs'][0].pop('model_version')
                legacy['runs'][0]['updated_at'] = '2099-01-01T00:00:00Z'
                store.import_bytes(json.dumps(legacy).encode())
                row = store.data()['runs'][0]
                self.assertEqual(row['model_version'], 'step 12000')
                self.assertEqual(row['model'], 'pi05')
                self.assertEqual(row['checkpoint'], 'unchanged')
            # A label cannot migrate onto changed result content.
            (runs / 'result.json').write_bytes(raw + b' ')
            self.assertEqual(collector.collect(root / 'source', 'fixture')['runs'][0]['model_version'], '')

    def test_register_checkpoint_copy_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = {'root': tmp, 'benchmark': tmp, 'evaluation': {'config': '/host/config.json', 'models': {'pi05': {'checkpoint': '/weights/base', 'preset': 'pi05', 'policy_python': '/env/bin/python'}}}}
            pulls = Pulls(source)
            pulls.store = type('StoreLock', (), {'lock': threading.RLock()})()
            config = root / 'sources.json'
            config.write_text(json.dumps(pulls.sources))
            manager = HostManager(pulls, config)
            request = dict(host='fixture', id='my-pi05', checkpoint='/weights/my checkpoint', base_model='pi05')
            result = manager.add_model(request)
            self.assertEqual(result['policy_python'], '/env/bin/python')
            self.assertEqual(result['checkpoint'], request['checkpoint'])
            saved = load_sources(config)
            self.assertEqual(saved['fixture']['evaluation']['models']['my-pi05']['preset'], 'pi05')
            self.assertEqual(saved['fixture']['evaluation']['models']['pi05'], source['evaluation']['models']['pi05'])
            original = config.read_bytes()
            for changes in ({}, {'id': 'bad', 'checkpoint': '../relative'}, {'id': 'bad', 'base_model': 'missing'}, {'id': 'bad', 'command': 'ignored'}, {'id': 'bad', 'checkpoint': '/a/../b'}):
                with self.assertRaises(ValueError):
                    manager.add_model(dict(request, **changes))
                self.assertEqual(config.read_bytes(), original)
            manager.add_model(dict(host='fixture', id='explicit', checkpoint='/weights/new', model_config='/config/pi05.json'))
            self.assertIn('explicit', load_sources(config)['fixture']['evaluation']['models'])


if __name__ == '__main__':
    unittest.main()
