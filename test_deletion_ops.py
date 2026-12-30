"""Deletion tests use disposable databases and source directories only."""
import copy
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import dashboard
import deletion_ops


class DeletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'episodes'
        self.source.mkdir()
        self.config = self.root / 'sources.json'
        self.config.write_text(json.dumps({'fixture': {'root': str(self.source)}}))
        with patch.object(dashboard, 'load_catalog', return_value={'tasks': []}):
            self.store = dashboard.Store(self.root / 'store.sqlite', pull_sources=self.config)

    def add_run(self, path='trial', status='completed', evidence=True):
        directory = self.source / path
        directory.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({'status': status, 'task_id': 'fixture-task'}).encode()
        (directory / 'result.json').write_bytes(raw)
        row = {'run_key': path, 'host': 'fixture', 'suite': 'Main', 'task': 'fixture-task', 'model': 'test', 'status': status, 'source_path': path, 'evidence': {'files': [{'path': path + '/result.json', 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}] if evidence else []}}
        self.import_row(row)
        return row, self.store.data()['runs'][0]['id']

    def import_row(self, row, stamp='2026-01-01T00:00:00Z'):
        return self.store.import_bytes(json.dumps({'schema': 'humanoiddojo-results-v1', 'exported_at': stamp, 'runs': [row]}).encode())

    def preview(self, identifier, scope='source'):
        return self.store.deletions.preview({'ids': [identifier], 'scope': scope})

    def confirm(self, preview):
        return self.store.deletions.confirm({'token': preview['token']})

    def test_registry_tombstone_survives_reimport_restart_and_blocks_note_video(self):
        row, identifier = self.add_run()
        self.store.note(identifier, 'retained hidden note')
        preview = self.preview(identifier, 'registry')
        self.assertEqual(self.confirm(preview)['results'][0]['status'], 'deleted')
        self.assertTrue((self.source / 'trial/result.json').is_file())
        self.assertEqual(self.store.data()['runs'], [])
        self.assertIsNone(self.store.note(identifier, 'no'))
        with self.assertRaises(LookupError):
            self.store.video(identifier, 0)
        self.assertEqual(self.import_row(row, '2026-02-01T00:00:00Z')['suppressed'], 1)
        with patch.object(dashboard, 'load_catalog', return_value={'tasks': []}):
            restarted = dashboard.Store(self.root / 'store.sqlite', pull_sources=self.config)
        self.assertEqual(restarted.data()['runs'], [])
        with restarted.connect() as db:
            self.assertEqual(db.execute('SELECT note FROM runs').fetchone()['note'], 'retained hidden note')
        with self.assertRaises(ValueError):
            self.confirm(preview)

    def test_source_move_retains_content_and_hides_registry(self):
        _, identifier = self.add_run()
        preview = self.preview(identifier)
        self.assertEqual(preview['blockers'], [])
        result = self.confirm(preview)['results'][0]
        self.assertEqual(result['status'], 'deleted')
        self.assertFalse((self.source / 'trial').exists())
        self.assertTrue((self.source / result['trash_path'] / 'result.json').is_file())
        self.assertEqual(self.store.data()['runs'], [])

    def test_changed_evidence_keeps_record_and_directory(self):
        _, identifier = self.add_run()
        preview = self.preview(identifier)
        (self.source / 'trial/result.json').write_text('{"status":"running"}')
        self.assertEqual(self.confirm(preview)['results'][0]['status'], 'error')
        self.assertEqual(len(self.store.data()['runs']), 1)
        self.assertTrue((self.source / 'trial').is_dir())

    def test_symlink_escape_and_running_and_missing_evidence_blocked(self):
        for path, status, evidence in [('active', 'running', True), ('unbound', 'completed', False)]:
            _, identifier = self.add_run(path, status, evidence)
            self.assertFalse(self.preview(identifier)['records'][0]['eligible'])
        row, identifier = self.add_run('escape')
        outside = self.root / 'outside'
        (self.source / 'escape').rename(outside)
        (self.source / 'escape').symlink_to(outside, target_is_directory=True)
        self.assertFalse(self.preview(identifier)['records'][0]['eligible'])
        self.assertTrue((outside / 'result.json').is_file())

    def test_expiry_and_payload_change(self):
        row, identifier = self.add_run()
        preview = self.preview(identifier)
        self.store.deletions.tokens[preview['token']]['expires'] = time.monotonic() - 1
        with self.assertRaises(ValueError):
            self.confirm(preview)
        preview = self.preview(identifier)
        row['model'] = 'changed'
        self.import_row(row, '2026-02-01T00:00:00Z')
        self.assertEqual(self.confirm(preview)['results'][0]['status'], 'error')
        self.assertTrue((self.source / 'trial').exists())

    def test_remote_helper_via_isolated_ssh_process_mock(self):
        _, identifier = self.add_run()
        # Execute the exact sent Python helper locally against this test fixture;
        # no SSH connection and no real host source is used.
        import shlex
        import subprocess
        real_run = subprocess.run
        def fake_ssh(command, **kwargs):
            self.assertIn('-oBatchMode=yes', command)
            remote = shlex.split(command[-1])
            return real_run(remote, **kwargs)
        self.store.pulls.sources['fixture']['ssh'] = 'fixture-only'
        with patch.object(deletion_ops.shutil, 'which', return_value='/fixture/ssh'), patch.object(deletion_ops.subprocess, 'run', side_effect=fake_ssh):
            preview = self.preview(identifier)
            self.assertEqual(preview['blockers'], [])
            self.assertEqual(self.confirm(preview)['results'][0]['status'], 'deleted')
        self.assertEqual(self.store.data()['runs'], [])


if __name__ == '__main__':
    unittest.main()
