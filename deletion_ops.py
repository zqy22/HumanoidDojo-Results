"""Confirmed record tombstones and constrained, recoverable source trash moves."""
import copy
import hashlib
import inspect
import json
import os
import re
import sqlite3
from pathlib import Path, PurePosixPath
import secrets
import shlex
import shutil
from pull_sources import managed_options
import stat
import subprocess
import sys
import threading
import time

MAX_BATCH = 100
TOKEN_SECONDS = 120


def source_operation(parameters):
    """Self-contained helper shared verbatim by local and passwordless SSH paths."""
    import hashlib
    import json
    import os
    import secrets
    import stat
    p = parameters
    parts = p['path'].split('/')
    if any(x in ('', '.', '..', '.dojo-trash') for x in parts) or p['path'].startswith('/'):
        raise ValueError('Unsafe source directory')
    opened = []
    def directory(parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        opened.append(fd)
        return fd
    try:
        root = directory(None, p['root'])
        parent = root
        for part in parts[:-1]:
            parent = directory(parent, part)
        target = directory(parent, parts[-1])
        info = os.fstat(target)
        identity = [info.st_dev, info.st_ino, info.st_mtime_ns]
        if p.get('identity') is not None and identity != p['identity']:
            raise ValueError('Source directory changed since preview')
        observed = []
        for evidence in p['evidence']:
            relative = evidence['path'].split('/')
            if len(relative) != len(parts) + 1 or relative[:-1] != parts or relative[-1] not in ('result.json', 'rollout.json'):
                raise ValueError('Evidence is not bound to exact source directory')
            fd = os.open(relative[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=target)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_size > 4 * 1024 * 1024:
                    raise ValueError('Unsupported result evidence')
                raw = stream.read(4 * 1024 * 1024 + 1)
                after = os.fstat(stream.fileno())
            digest = hashlib.sha256(raw).hexdigest()
            if len(raw) != before.st_size or (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                raise ValueError('Result evidence changed during verification')
            if evidence.get('sha256') and evidence['sha256'] != digest:
                raise ValueError('Result evidence hash changed')
            if evidence.get('bytes') is not None and evidence['bytes'] != len(raw):
                raise ValueError('Result evidence size changed')
            content = json.loads(raw)
            if not isinstance(content, dict) or str(content.get('status', '')).lower() in ('running', 'queued', 'starting', 'pending', 'in_progress'):
                raise ValueError('Source may be running')
            observed.append(dict(evidence, sha256=digest, bytes=len(raw)))
        if not observed:
            raise ValueError('No exact result or rollout evidence')
        if p.get('move'):
            try:
                os.mkdir('.dojo-trash', 0o700, dir_fd=root)
            except FileExistsError:
                pass
            trash = directory(root, '.dojo-trash')
            current = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if [current.st_dev, current.st_ino, current.st_mtime_ns] != identity:
                raise ValueError('Source directory changed before trash move')
            name = p['trash_name']
            if len(name) != 32 or any(c not in '0123456789abcdef' for c in name):
                raise ValueError('Invalid operation identifier')
            try:
                os.stat(name, dir_fd=trash, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError('Trash destination already exists')
            os.rename(parts[-1], name, src_dir_fd=parent, dst_dir_fd=trash)
            os.fsync(parent)
            os.fsync(trash)
            return {'trash_path': '.dojo-trash/' + name}
        return {'identity': identity, 'evidence': observed}
    finally:
        for fd in reversed(opened):
            os.close(fd)


def operate(source, path, evidence, snapshot=None, move=False):
    parameters = dict(root=source['root'], path=path, evidence=evidence, move=move)
    if snapshot:
        parameters.update(snapshot)
    if not source.get('ssh'):
        return source_operation(parameters)
    ssh = shutil.which('ssh')
    if not ssh:
        raise OSError('OpenSSH is unavailable')
    program = inspect.getsource(source_operation) + '\nimport json,sys\nprint(json.dumps(source_operation(json.loads(sys.argv[1]))))\n'
    remote = shlex.join(['python3', '-I', '-B', '-', json.dumps(parameters)])
    command = [ssh, *managed_options(source['ssh']), '-T', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=10', '-oClearAllForwardings=yes', '--', source['ssh'], remote]
    # Helper stdout is one bounded metadata object. Capture files avoid unbounded
    # pipe buffering from an SSH server; inspect only a small bounded prefix.
    import tempfile
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        result = subprocess.run(command, input=program.encode(), stdout=output, stderr=errors, timeout=30)
        if result.returncode:
            raise ValueError('Remote source verification/move failed')
        output.seek(0)
        raw = output.read(65537)
        if len(raw) > 65536:
            raise ValueError('Remote helper output exceeded limit')
        return json.loads(raw)


class DeletionManager:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.tokens = {}

    def _busy(self, host):
        manager = getattr(self.store, 'evaluations', None)
        if manager:
            for job in manager.list():
                if job.get('host') == host and job.get('status') in ('queued', 'running', 'starting'):
                    return True
        return bool(self.store.pulls.active)

    def _prepare_source(self, record, all_records):
        run = json.loads(record['payload'])
        source = self.store.pulls.sources.get(run['host'])
        if source is None:
            raise ValueError('No active source configured for this host')
        if self._busy(run['host']):
            raise ValueError('Wait for active pull/evaluation to finish')
        if str(run['status']).lower() in ('running', 'queued', 'pending', 'starting', 'in_progress'):
            raise ValueError('Running evaluations cannot be deleted')
        path = run['source_path']
        parts = PurePosixPath(path).parts
        if not parts or path.startswith('/') or any(x in ('', '.', '..', '.dojo-trash') for x in path.split('/')):
            raise ValueError('Source path must be an exact safe relative directory')
        for other in all_records:
            if other['id'] == record['id']:
                continue
            row = json.loads(other['payload'])
            other_path = row['source_path'].rstrip('/')
            if row['host'] == run['host'] and (other_path == path or other_path.startswith(path + '/') or path.startswith(other_path + '/')):
                raise ValueError('Source directory overlaps another registered experiment')
        evidence = [copy.deepcopy(item) for item in run.get('evidence', {}).get('files', []) if isinstance(item, dict) and item.get('path') in (path + '/result.json', path + '/rollout.json')]
        if not evidence:
            raise ValueError('No recorded result/rollout evidence bound to this directory')
        source = copy.deepcopy(source)
        if any(not isinstance(e.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', e['sha256']) or type(e.get('bytes')) is not int or not 1 <= e['bytes'] <= 4 * 1024 * 1024 for e in evidence):
            raise ValueError('Exact recorded SHA256 and byte size are required for source deletion')
        snapshot = operate(source, path, evidence)
        snapshot['trash_name'] = secrets.token_hex(16)
        return {'source': source, 'path': path, 'snapshot': snapshot}

    def preview(self, request):
        if not isinstance(request, dict) or set(request) != {'ids', 'scope'} or request['scope'] not in ('registry', 'source'):
            raise ValueError('Expected ids and scope (registry or source)')
        ids = request['ids']
        if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_BATCH or any(type(i) is not int or i < 1 for i in ids) or len(set(ids)) != len(ids):
            raise ValueError('ids must contain 1 through 100 distinct positive integers')
        records, blockers, bound = [], [], []
        with self.store.lock, self.store.connect() as db:
            all_records = list(db.execute('SELECT * FROM runs WHERE NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=runs.host AND t.suite=runs.suite AND t.run_key=runs.run_key)'))
            by_id = {r['id']: r for r in all_records}
            for identifier in ids:
                row = by_id.get(identifier)
                item = {'id': identifier, 'eligible': False}
                try:
                    if row is None:
                        raise ValueError('Record not found or already deleted')
                    run = json.loads(row['payload'])
                    item.update({k: run[k] for k in ('host', 'suite', 'run_key', 'source_path')})
                    binding = {'id': identifier, 'payload': row['payload'], 'scope': request['scope']}
                    if request['scope'] == 'source':
                        binding['operation'] = self._prepare_source(row, all_records)
                    item['eligible'] = True
                    bound.append(binding)
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    item['blocker'] = str(exc) if isinstance(exc, ValueError) else 'Source unavailable; verify configuration and access'
                    blockers.append({'id': identifier, 'error': item['blocker']})
                records.append(item)
        token = secrets.token_urlsafe(32)
        with self.lock:
            current = time.monotonic()
            self.tokens = {k: v for k, v in self.tokens.items() if v['expires'] > current}
            if len(self.tokens) >= 100:
                raise ValueError('Too many outstanding deletion previews')
            self.tokens[token] = {'expires': current + TOKEN_SECONDS, 'scope': request['scope'], 'bound': bound, 'blockers': blockers}
        return {'token': token, 'scope': request['scope'], 'expires_in': TOKEN_SECONDS, 'records': records, 'blockers': blockers}

    def confirm(self, request):
        if not isinstance(request, dict) or set(request) != {'token'} or not isinstance(request['token'], str):
            raise ValueError('Expected deletion preview token')
        with self.lock:
            preview = self.tokens.pop(request['token'], None)
        if preview is None or preview['expires'] <= time.monotonic():
            raise ValueError('Deletion preview expired or already used; preview again')
        results = [dict(item, status='error') for item in preview['blockers']]
        for binding in preview['bound']:
            identifier = binding['id']
            operation = None
            extra = {}
            try:
                with self.store.lock, self.store.connect() as db:
                    row = db.execute('SELECT * FROM runs WHERE id=?', (identifier,)).fetchone()
                    if row is None or row['payload'] != binding['payload'] or db.execute('SELECT 1 FROM tombstones WHERE host=? AND suite=? AND run_key=?', (row['host'], row['suite'], row['run_key'])).fetchone():
                        raise ValueError('Record changed since preview; preview again')
                    extra = {}
                    if binding['scope'] == 'source':
                        operation = binding['operation']
                        if self.store.pulls.sources.get(row['host']) != operation['source']:
                            raise ValueError('Source configuration changed; preview again')
                        if self._busy(row['host']):
                            raise ValueError('Wait for active pull/evaluation to finish')
                        extra = {'trash_path': '.dojo-trash/' + operation['snapshot']['trash_name']}
                        db.execute('INSERT INTO deletion_operations(id,host,suite,run_key,source_path,trash_path,status,updated_at) VALUES(?,?,?,?,?,?,?,?)', (operation['snapshot']['trash_name'], row['host'], row['suite'], row['run_key'], operation['path'], extra['trash_path'], 'planned', self.store.now()))
                        db.commit()
                        extra = operate(operation['source'], operation['path'], operation['snapshot']['evidence'], operation['snapshot'], move=True)
                    db.execute('INSERT INTO tombstones(host,suite,run_key,deleted_at,scope,trash_path) VALUES(?,?,?,?,?,?)', (row['host'], row['suite'], row['run_key'], self.store.now(), binding['scope'], extra.get('trash_path')))
                    if operation:
                        db.execute('UPDATE deletion_operations SET status=?,updated_at=? WHERE id=?', ('completed', self.store.now(), operation['snapshot']['trash_name']))
                results.append({'id': identifier, 'status': 'deleted', **extra})
            except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
                error = str(exc) if isinstance(exc, ValueError) else 'Source unavailable or commit failed; record retained'
                if extra.get('trash_path'):
                    error += '; check the recorded trash path before retrying; the move may have completed'
                results.append({'id': identifier, 'status': 'error', 'error': error, **extra})
        return {'scope': preview['scope'], 'results': results}
