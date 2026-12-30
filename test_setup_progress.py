import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch, Mock
import shutil

import setup_host
import setup_progress as progress
from test_setup_host import request


class ProgressTests(unittest.TestCase):
    def test_counter_and_eta(self):
        rows=[]
        with patch.object(progress.time,'monotonic',side_effect=[0,0,1,2]):
            observer=progress.Transfer(400,lambda **row:rows.append(row))
            observer.read(b'  0   0%    0.00kB/s')
            observer.read(b'  100   25%  1.00kB/s')
            observer.read(b'  400 100%')
        self.assertEqual(rows[2]['speed_bps'],100)
        self.assertEqual(rows[2]['eta_seconds'],3)
        self.assertLess(rows[-1]['percent'],100)

    @unittest.skipUnless(shutil.which('rsync'),'requires rsync')
    def test_real_rsync_and_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'src'
            src.mkdir()
            (src/'payload').write_bytes(b'a' * (2*1024**2))
            command=['rsync','-a','--bwlimit=1024','--',str(src)+'/',tmp+'/dst/']
            rows=[]
            self.assertEqual(progress.sync_progress(command,lambda **v:rows.append(v)),0)
            self.assertTrue(any(r.get('speed_bps') and r.get('eta_seconds') for r in rows))
            self.assertEqual(rows[-1]['bytes'],2*1024**2)
            self.assertEqual(progress.transfer_size(command),0)

    def test_partial_failure_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            history=Path(tmp)/'setup.json'
            manager=setup_host.SetupManager(Mock(),history)
            manager.jobs['a'*32]=dict(id='a'*32,logs=[],host='test',status='running',steps=progress.plan())
            progress.update_stage(manager.jobs['a'*32],0,'running',time.monotonic())
            def partial(info,secret,report):
                report('登录','登录')
                report.metrics(percent=53,bytes=530,total_bytes=1000,speed_bps=50,eta_seconds=9)
                raise setup_host.Failure('断开')
            with patch.object(setup_host,'deploy',partial):
                manager.run('a'*32,{},['fake-password'])
            restored=setup_host.SetupManager(Mock(),history).latest()
            self.assertEqual(restored['status'],'error')
            self.assertEqual([row['percent'] for row in restored['steps'][:3]],[100,53,0])
            self.assertIsNone(restored['steps'][1]['eta_seconds'])
            self.assertNotIn('fake-password',history.read_text())

    def test_old_completed_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            history=Path(tmp)/'setup.json'
            history.write_text(json.dumps(dict(id='b'*32,status='success',logs=[])))
            latest=setup_host.SetupManager(Mock(),history).latest()
            self.assertTrue(all(r['percent']==100 and r['speed_bps'] is None for r in latest['steps']))
