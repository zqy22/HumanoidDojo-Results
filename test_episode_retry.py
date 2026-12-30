import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
import json
import hashlib
import eval_detached
import frozen_evaluate
import collector

class RetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        repo=Path('/home/eai/HumanoidDojo-Benchmark')
        if not repo.is_dir():
            raise unittest.SkipTest('pinned benchmark unavailable')
        cls.mods=[]
        for mode in (True,False):
            entry=frozen_evaluate.build_overlay(repo,Path(cls.tmp.name)/str(mode),random_mode=mode)
            spec=importlib.util.spec_from_file_location('serialtest',entry)
            m=importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            cls.mods.append(m)

    def test_runtime_vs_scored_failure(self):
        for m in self.mods:
            err=dict(status='ERROR',workers_stopped=True,error='renderer disconnected')
            fail=dict(status='FAILURE')
            success=dict(status='SUCCESS')
            for sequence,expected,n in [([fail],fail,1),([err,success],success,2),([err,err,success],err,2)]:
                fn=Mock(side_effect=sequence)
                self.assertEqual(m.run_with_retry(fn,'H08',0,0),expected)
                self.assertEqual(fn.call_count,n)
            with patch.dict('os.environ',DOJO_SHARED_REGISTRATION='slot0'):
                fn=Mock(return_value=err)
                self.assertEqual(m.run_with_retry(fn,'H08',0,0),err)
                self.assertEqual(fn.call_count,1)
            fn=Mock(side_effect=KeyboardInterrupt())
            with self.assertRaises(KeyboardInterrupt):
                m.run_with_retry(fn,'H08',0,0)
            self.assertEqual(fn.call_count,1)

    def test_progress_excludes_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for i,status in enumerate(['ERROR','FAILURE','ERROR']):
                r=root/'evaluation-x'/'runs'/str(i)
                r.mkdir(parents=True)
                (r/'result.json').write_text(json.dumps(dict(status=status,frozen_slot=0)))
            snap=eval_detached.active_progress(root,'x',dict(task_results=[dict(task='H08',status='running')],episodes=2))[0]
            self.assertEqual((snap['completed_runs'],snap['failed_attempts']),(1,2))

    def test_verified_files_tampering(self):
        with tempfile.TemporaryDirectory() as temp:
            workspace=Path(temp)
            d=workspace/'runs'/'one'
            (d/'renderer').mkdir(parents=True)
            name='runs/one/result.json'
            receipt={'results':[name]}
            for target,field in [(d/'result.json','result_sha256'),(d/'renderer/kit.log','kit_sha256')]:
                target.write_bytes(b'hello')
                receipt[field]={name:hashlib.sha256(b'hello').hexdigest()}
            self.assertTrue(collector.verified_files(workspace,d,receipt,True))
            (d/'renderer/kit.log').write_bytes(b'not verified')
            self.assertFalse(collector.verified_files(workspace,d,receipt,True))
