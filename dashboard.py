#!/usr/bin/env python3
"""Local HumanoidDojo result store and dashboard (Python 3.10+, no dependencies).

python3 dashboard.py --import-bundle exported.json
python3 dashboard.py --inbox ./inbox
Only bind to loopback; copy exported JSON bundles to the inbox using atomic rename.
"""
import argparse
import datetime as dt
import hashlib
import json
import math
import mimetypes
import os
import shutil
from pull_sources import managed_options
import shlex
import selectors
import stat
import tempfile
import time
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from pull_sources import PullBusyError, PullManager, load_sources
from deletion_ops import DeletionManager

ROOT = Path(__file__).resolve().parent
MAX_BYTES = 16 * 1024 * 1024
MAX_RUNS = 20000
MAX_VIDEO_BYTES = 256 * 1024 * 1024
REQUIRED = ('run_key', 'host', 'suite', 'task', 'model', 'status', 'source_path')
STRINGS = ('scene', 'variant', 'renderer_host', 'inference_host', 'topology', 'checkpoint', 'commit', 'protocol', 'observer_revision', 'initialization', 'seed', 'verdict', 'started_at', 'updated_at')
NUMBERS = ('max_sim_seconds', 'sim_seconds', 'wall_seconds', 'policy_calls', 'client_p50_ms', 'client_p95_ms', 'gpu_peak_mib', 'ps')
SUITES = ('Main', 'Dex', 'Tac', 'Real')


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z')


def timestamp(value, label):
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError(label + ' must be an ISO timestamp with timezone')
    try:
        result = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None:
            raise ValueError()
        return result.astimezone(dt.timezone.utc).isoformat(timespec='microseconds')
    except ValueError:
        raise ValueError(label + ' must be an ISO timestamp with timezone') from None


def json_safe(value, depth=0):
    if depth > 16:
        raise ValueError('JSON nesting exceeds 16 levels')
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if len(value) > 65536:
            raise ValueError('JSON string too long')
    elif isinstance(value, (int, float)):
        if abs(value) > 1e18 or not math.isfinite(value):
            raise ValueError('JSON numbers must be finite and bounded')
    elif isinstance(value, list):
        if len(value) > MAX_RUNS:
            raise ValueError('JSON list too long')
        for item in value:
            json_safe(item, depth + 1)
    elif isinstance(value, dict):
        if len(value) > 1000:
            raise ValueError('JSON object too large')
        for key, item in value.items():
            if not isinstance(key, str) or len(key) > 256:
                raise ValueError('Invalid JSON object key')
            json_safe(item, depth + 1)
    else:
        raise ValueError('Invalid JSON value')


def decode(raw):
    if len(raw) > MAX_BYTES:
        raise ValueError('Bundle exceeds 16 MiB')
    try:
        return json.loads(raw, parse_constant=lambda x: (_ for _ in ()).throw(ValueError('Nonfinite JSON number')))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('Invalid JSON') from exc


def validate(bundle):
    if not isinstance(bundle, dict) or bundle.get('schema') != 'humanoiddojo-results-v1':
        raise ValueError('Expected schema humanoiddojo-results-v1')
    json_safe(bundle)
    rows = bundle.get('runs')
    if not isinstance(rows, list) or len(rows) > MAX_RUNS:
        raise ValueError('runs must be a list of at most 20000 records')
    exported = timestamp(bundle['exported_at'], 'exported_at') if bundle.get('exported_at') else None
    normalized = []
    identities = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f'runs[{index}] must be an object')
        clean = {}
        for key in REQUIRED:
            value = row.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 4096:
                raise ValueError(f'runs[{index}].{key} must be a nonempty string, max 4096 characters')
            clean[key] = value
        clean['suite'] = clean['suite'].capitalize()
        if clean['suite'] not in SUITES:
            raise ValueError(f'runs[{index}].suite must be one of {SUITES}')
        for key in STRINGS:
            value = row.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 8192):
                raise ValueError(f'runs[{index}].{key} must be a string or null')
            clean[key] = value
        version_label = row.get('model_version', '')
        if not isinstance(version_label, str) or len(version_label.strip()) > 120 or any(ord(c) < 32 or c in '\x7f\u0085\u2028\u2029' for c in version_label):
            raise ValueError('model_version must be single-line text of at most 120 characters')
        if version_label.strip():
            clean['model_version'] = version_label.strip()
        for key in NUMBERS:
            value = row.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or value > 1e15 or not math.isfinite(value)):
                raise ValueError(f'runs[{index}].{key} must be a finite nonnegative number or null')
            clean[key] = value
        success = row.get('success')
        if success is not None and not isinstance(success, bool):
            raise ValueError(f'runs[{index}].success must be boolean or null')
        clean['success'] = success
        clean['videos'] = validate_videos(row.get('videos', []))
        for key, kind, default in [('phases', list, []), ('evidence', dict, {})]:
            value = row.get(key, default)
            if not isinstance(value, kind):
                raise ValueError(f'runs[{index}].{key} has invalid type')
            clean[key] = value
        version = timestamp(row['updated_at'], 'updated_at') if row.get('updated_at') else exported
        identity = tuple(clean[k] for k in ('host', 'suite', 'run_key'))
        if identity in identities:
            raise ValueError('Duplicate run identity within bundle')
        identities.add(identity)
        normalized.append((clean, version))
    hosts = bundle.get('hosts', [])
    if not isinstance(hosts, list) or len(hosts) > 1000 or any(not isinstance(h, dict) or not isinstance(h.get('host'), str) or not h['host'] or len(h['host']) > 4096 for h in hosts):
        raise ValueError('hosts must be a list of objects with a nonempty host string')
    for host in hosts:
        roles = host.get('roles', [])
        if not isinstance(roles, list) or any(not isinstance(role, str) or len(role) > 128 for role in roles):
            raise ValueError('host roles must be a list of strings')
    return normalized, hosts, exported


def load_catalog():
    script = ROOT.parent / 'HumanoidDojo-Benchmark' / 'tools' / 'tasks.py'
    try:
        result = subprocess.run([sys.executable, str(script)], capture_output=True, timeout=15, check=True)
        catalog = json.loads(result.stdout)
        catalog['suites'] = list(SUITES)
        for task in catalog.get('tasks', []):
            task['suite'] = task['suite'].capitalize()
        return catalog
    except (OSError, subprocess.SubprocessError, ValueError):
        try:
            catalog = decode(read_bundle(ROOT / 'task-catalog.json'))
            catalog['suites'] = list(SUITES)
            for task in catalog['tasks']:
                task['suite'] = task['suite'].capitalize()
            return catalog
        except (OSError, ValueError, KeyError, TypeError):
            return {'suites': list(SUITES), 'tasks': [], 'note': 'Official task catalog unavailable; suite identifiers: Main, Dex, Tac, Real.'}


class Store:
    def __init__(self, path, video_sources=None, pull_sources=None):
        self.path = str(path)
        self.now = now
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.catalog = load_catalog()
        self.videos = VideoCache(Path(path).parent / 'videos', video_sources)
        self.pulls = PullManager(self, load_sources(pull_sources), decode, validate)
        with self.connect() as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs (
                  id INTEGER PRIMARY KEY, host TEXT NOT NULL, suite TEXT NOT NULL,
                  run_key TEXT NOT NULL, payload TEXT NOT NULL, version TEXT,
                  note TEXT NOT NULL DEFAULT '', note_updated_at TEXT,
                  imported_at TEXT NOT NULL, UNIQUE(host,suite,run_key));
                CREATE TABLE IF NOT EXISTS tombstones (
                  host TEXT NOT NULL, suite TEXT NOT NULL, run_key TEXT NOT NULL,
                  deleted_at TEXT NOT NULL, scope TEXT NOT NULL, trash_path TEXT,
                  PRIMARY KEY(host,suite,run_key));
                CREATE TABLE IF NOT EXISTS deletion_operations (
                  id TEXT PRIMARY KEY, host TEXT NOT NULL, suite TEXT NOT NULL,
                  run_key TEXT NOT NULL, source_path TEXT NOT NULL, trash_path TEXT NOT NULL,
                  status TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS imports (
                  id INTEGER PRIMARY KEY, digest TEXT NOT NULL UNIQUE, source TEXT NOT NULL,
                  imported_at TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS hosts (
                  host TEXT PRIMARY KEY, payload TEXT NOT NULL, version TEXT);
            ''')

        self.deletions = DeletionManager(self)
        from evaluation_ops import HostManager, EvaluationManager
        self.host_manager = HostManager(self.pulls, pull_sources or ROOT / 'pull-sources.json')
        self.evaluations = EvaluationManager(self, self.pulls)
        from setup_host import SetupManager
        self.setups = SetupManager(self.host_manager, Path(path).parent / 'last-setup.json')

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def import_bytes(self, raw, source='api'):
        digest = hashlib.sha256(raw).hexdigest()
        with self.lock, self.connect() as db:
            prior = db.execute('SELECT status, detail FROM imports WHERE digest=?', (digest,)).fetchone()
            if prior:
                if prior['status'] == 'error':
                    raise ValueError(prior['detail'])
                return {'status': 'duplicate', 'previous_status': prior['status'], 'detail': prior['detail']}
            try:
                records, hosts, exported = validate(decode(raw))
            except ValueError as exc:
                db.execute('INSERT INTO imports(digest,source,imported_at,status,detail) VALUES(?,?,?,?,?)', (digest, source, now(), 'error', str(exc)))
                # No run or host changes have been made for an invalid batch.
                db.commit()
                raise
            counts = {'inserted': 0, 'updated': 0, 'unchanged': 0, 'stale': 0, 'suppressed': 0}
            for row, version in records:
                identity = tuple(row[k] for k in ('host', 'suite', 'run_key'))
                if db.execute('SELECT 1 FROM tombstones WHERE host=? AND suite=? AND run_key=?', identity).fetchone():
                    counts['suppressed'] += 1
                    continue
                old = db.execute('SELECT id,payload,version FROM runs WHERE host=? AND suite=? AND run_key=?', identity).fetchone()
                if old and not row.get('model_version'):
                    previous_label = json.loads(old['payload']).get('model_version')
                    if previous_label:
                        row['model_version'] = previous_label
                payload = json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if old is None:
                    db.execute('INSERT INTO runs(host,suite,run_key,payload,version,imported_at) VALUES(?,?,?,?,?,?)', (*identity, payload, version, now()))
                    counts['inserted'] += 1
                elif payload == old['payload']:
                    if version and (not old['version'] or version > old['version']):
                        db.execute('UPDATE runs SET version=? WHERE id=?', (version, old['id']))
                    counts['unchanged'] += 1
                elif version and (not old['version'] or version > old['version']):
                    db.execute('UPDATE runs SET payload=?,version=?,imported_at=? WHERE id=?', (payload, version, now(), old['id']))
                    counts['updated'] += 1
                else:
                    counts['stale'] += 1
            for host in hosts:
                old = db.execute('SELECT version FROM hosts WHERE host=?', (host['host'],)).fetchone()
                if old is None or (exported and (not old['version'] or exported > old['version'])):
                    db.execute('INSERT INTO hosts(host,payload,version) VALUES(?,?,?) ON CONFLICT(host) DO UPDATE SET payload=excluded.payload,version=excluded.version', (host['host'], json.dumps(host, ensure_ascii=False), exported))
            detail = json.dumps(counts)
            db.execute('INSERT INTO imports(digest,source,imported_at,status,detail) VALUES(?,?,?,?,?)', (digest, source, now(), 'ok', detail))
        return {'status': 'ok', **counts}

    def data(self):
        with self.connect() as db:
            runs = []
            for row in db.execute('SELECT * FROM runs WHERE NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=runs.host AND t.suite=runs.suite AND t.run_key=runs.run_key) ORDER BY id DESC'):
                payload = json.loads(row['payload'])
                payload.setdefault('model_version', '')
                payload['videos'] = [dict(video, **self.videos.status(payload['host'], video)) for video in payload.get('videos', [])]
                payload.update(id=row['id'], note=row['note'], note_updated_at=row['note_updated_at'], imported_at=row['imported_at'])
                runs.append(payload)
            hosts = {r['host']: json.loads(r['payload']) for r in db.execute('SELECT * FROM hosts')}
            for host in hosts.values():
                host['run_count'] = 0
                host.pop('last_imported_at', None)
            for run in runs:
                host = hosts.setdefault(run['host'], {'host': run['host']})
                host['run_count'] = host.get('run_count', 0) + 1
                host['roles'] = sorted(set(host.get('roles', [])) | {'source'})
                for role, field in [('renderer', 'renderer_host'), ('inference', 'inference_host')]:
                    name = run.get(field)
                    if name:
                        node = hosts.setdefault(name, {'host': name, 'run_count': 0})
                        node['roles'] = sorted(set(node.get('roles', [])) | {role})
                host['last_imported_at'] = max(host.get('last_imported_at', ''), run['imported_at'])
            sync = [dict(r) for r in db.execute('SELECT id,source,imported_at,status,detail FROM imports ORDER BY id DESC LIMIT 100')]
        return {'runs': runs, 'hosts': sorted(hosts.values(), key=lambda h: h['host']), 'sync': sync, 'catalog': self.catalog, 'pull_sources': self.pulls.descriptions(), 'eval_hosts': self.evaluations.descriptions(), 'updated_at': now()}

    def video(self, run_id, index):
        with self.connect() as db:
            row = db.execute('SELECT payload FROM runs WHERE id=? AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=runs.host AND t.suite=runs.suite AND t.run_key=runs.run_key)', (run_id,)).fetchone()
        if row is None:
            raise LookupError('Run not found')
        run = json.loads(row['payload'])
        videos = run.get('videos', [])
        if index >= len(videos):
            raise LookupError('Video not found')
        return run['host'], videos[index]

    def note(self, run_id, note):
        if not isinstance(note, str) or len(note) > 20000:
            raise ValueError('note must be a string of at most 20000 characters')
        updated = now()
        with self.lock, self.connect() as db:
            result = db.execute('UPDATE runs SET note=?,note_updated_at=? WHERE id=? AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=runs.host AND t.suite=runs.suite AND t.run_key=runs.run_key)', (note, updated, run_id))
            if not result.rowcount:
                return None
        return {'id': run_id, 'note': note, 'note_updated_at': updated}



def validate_videos(videos):
    if not isinstance(videos, list) or len(videos) > 20:
        raise ValueError('videos must contain at most 20 video descriptors')
    clean = []
    for video in videos:
        if not isinstance(video, dict):
            raise ValueError('Video descriptor must be an object')
        path = video.get('path')
        if not isinstance(path, str) or len(path) > 2048 or not re.fullmatch(r'[A-Za-z0-9_./-]+', path):
            raise ValueError('Video path must be a safe relative mp4/webm path')
        parts = path.split('/')
        if path.startswith('/') or any(part in ('', '.', '..') for part in parts) or PurePosixPath(path).suffix.lower() not in ('.mp4', '.webm'):
            raise ValueError('Video path must be a safe relative mp4/webm path')
        size = video.get('size_bytes')
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_VIDEO_BYTES:
            raise ValueError('Video size_bytes must be an integer from 1 through 256 MiB')
        item = {'path': path, 'size_bytes': size}
        if video.get('modified_at') is not None:
            item['modified_at'] = timestamp(video['modified_at'], 'video modified_at')
        for field in ('kind', 'label'):
            value = video.get(field, '')
            if not isinstance(value, str) or len(value) > 512:
                raise ValueError('Video kind/label must be strings of at most 512 characters')
            item[field] = value
        clean.append(item)
    return clean


class VideoCache:
    """Only explicit user-configured roots can supply videos; no network during reads."""
    def __init__(self, cache, config=None):
        self.cache = cache
        self.sources = {}
        self.lock = threading.RLock()
        if config is not None:
            raw = decode(read_bundle(config))
            if not isinstance(raw, dict) or len(raw) > 1000:
                raise ValueError('Video source config must map hosts to root/optional ssh objects')
            for host, source in raw.items():
                if not isinstance(host, str) or not host or not isinstance(source, dict) or set(source) - {'root', 'ssh'}:
                    raise ValueError('Invalid video source config')
                root = source.get('root')
                alias = source.get('ssh')
                if not isinstance(root, str) or not root or len(root) > 2048 or '\x00' in root:
                    raise ValueError('Video source root must be a nonempty path')
                if alias is not None:
                    if not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', alias):
                        raise ValueError('ssh must be a trusted SSH config alias')
                    if not re.fullmatch(r'/[A-Za-z0-9_./-]*', root) or '..' in PurePosixPath(root).parts:
                        raise ValueError('Remote video root must be a conservative absolute POSIX path')
                else:
                    root_path = Path(root)
                    if not root_path.is_absolute():
                        root_path = Path(config).resolve().parent / root_path
                    root = str(root_path.resolve(strict=True))
                    if not Path(root).is_dir():
                        raise ValueError('Local video root must be an existing directory')
                self.sources[host] = {'root': root, 'ssh': alias}

    def target(self, host, video):
        source = self.sources.get(host)
        identity = json.dumps([host, source, video['path'], video['size_bytes'], video.get('modified_at')], sort_keys=True).encode()
        name = hashlib.sha256(identity).hexdigest() + PurePosixPath(video['path']).suffix.lower()
        return self.cache / name

    @staticmethod
    def complete(path, video):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != video['size_bytes']:
                return False
            with path.open('rb') as stream:
                header = stream.read(16)
            return (header[4:8] == b'ftyp') if path.suffix == '.mp4' else header[:4] == b'\x1aE\xdf\xa3'
        except OSError:
            return False

    def status(self, host, video):
        return {'available': self.complete(self.target(host, video), video), 'can_pull': host in self.sources}

    @staticmethod
    def open_local(source, video):
        # Walk using directory descriptors; no relative component may be a symlink.
        directory = os.open(source['root'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            parts = video['path'].split('/')
            for part in parts[:-1]:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
            return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)

    @staticmethod
    def remote_copy(source, video, outgoing):
        executable = shutil.which('ssh')
        if not executable:
            raise OSError('OpenSSH ssh is not installed')
        # Fixed read-only helper: open each component without following symlinks,
        # verify exact bounded size, then stream at most that size. No remote writes.
        helper = """import os,stat,sys
root,path,declared=sys.argv[1:]
size=int(declared)
if not 1<=size<=268435456: raise ValueError('size')
parts=path.split('/')
if path.startswith('/') or any(p in ('','.','..') for p in parts): raise ValueError('path')
d=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
try:
 for part in parts[:-1]:
  n=os.open(part,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=d)
  os.close(d)
  d=n
 f=os.open(parts[-1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=d)
finally: os.close(d)
with os.fdopen(f,'rb') as src:
 info=os.fstat(src.fileno())
 if not stat.S_ISREG(info.st_mode) or info.st_size!=size: raise ValueError('file size/type')
 remaining=size
 while remaining:
  data=src.read(min(1048576,remaining))
  if not data: raise ValueError('incomplete')
  sys.stdout.buffer.write(data)
  remaining-=len(data)
 if src.read(1): raise ValueError('changed size')
 sys.stdout.buffer.flush()
"""
        # SSH necessarily executes a remote command string; shlex.join quotes every
        # argument, including the constant helper. No local shell is used.
        remote = shlex.join(['python3', '-c', helper, source['root'], video['path'], str(video['size_bytes'])])
        command = [executable, *managed_options(source['ssh']), '-T', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=10', '-oClearAllForwardings=yes', '--', source['ssh'], remote]
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
            try:
                total = 0
                deadline = time.monotonic() + 90
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while True:
                        if time.monotonic() >= deadline:
                            raise TimeoutError('Video transfer timed out after 90 seconds')
                        if not selector.select(min(.5, max(0, deadline - time.monotonic()))):
                            continue
                        chunk = os.read(process.stdout.fileno(), min(1024 * 1024, video['size_bytes'] - total + 1))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > video['size_bytes']:
                            raise ValueError('Video transfer exceeded declared size')
                        outgoing.write(chunk)
                if process.wait(timeout=max(.01, deadline - time.monotonic())) or total != video['size_bytes']:
                    raise OSError('Video transfer failed; verify SSH alias, known hosts, root and metadata')
                outgoing.flush()
                os.fsync(outgoing.fileno())
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdout.close()

    def pull(self, host, video):
        source = self.sources.get(host)
        if source is None:
            raise PermissionError('No video source configured for this host')
        with self.lock:
            target = self.target(host, video)
            if self.complete(target, video):
                return self.status(host, video)
            self.cache.mkdir(parents=True, exist_ok=True)
            target.unlink(missing_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix='.pull-', suffix=target.suffix, dir=self.cache)
            os.close(descriptor)
            temporary = Path(temporary)
            try:
                if source['ssh'] is None:
                    fd = self.open_local(source, video)
                    with os.fdopen(fd, 'rb') as incoming, temporary.open('wb') as outgoing:
                        info = os.fstat(incoming.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_size != video['size_bytes']:
                            raise ValueError('Video source changed before copy')
                        remaining = video['size_bytes']
                        while remaining:
                            chunk = incoming.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise ValueError('Video source is incomplete')
                            outgoing.write(chunk)
                            remaining -= len(chunk)
                        if incoming.read(1):
                            raise ValueError('Video source grew during copy')
                        outgoing.flush()
                        os.fsync(outgoing.fileno())
                else:
                    with temporary.open('wb') as outgoing:
                        self.remote_copy(source, video, outgoing)
                if not self.complete(temporary, video):
                    raise ValueError('Downloaded video is incomplete or has an unsupported file header')
                os.replace(temporary, target)
                return self.status(host, video)
            except subprocess.TimeoutExpired:
                raise TimeoutError('Video transfer timed out after 90 seconds') from None
            finally:
                temporary.unlink(missing_ok=True)


def read_bundle(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('Bundle exceeds 16 MiB')
    return raw


def scan_inbox(store, inbox, seen=None):
    """Explicit background scan, never invoked by API reads; immutable .json files."""
    for path in sorted(inbox.glob('*.json')):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            stat = path.stat()
            marker = (stat.st_mtime_ns, stat.st_size)
            if seen is not None and seen.get(str(path)) == marker:
                continue
            if seen is not None:
                seen[str(path)] = marker
            store.import_bytes(read_bundle(path), str(path))
        except (OSError, ValueError) as exc:
            print(f'Inbox {path.name}: {exc}', file=sys.stderr)


def serve(store, host, port, inbox=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'HumanoidDojoLocal/1'

        def send_json(self, status, body, headers=None):
            raw = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.headers_common('application/json; charset=utf-8', len(raw))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw)

        def headers_common(self, content_type, length):
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(length))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")

        def local_request(self):
            authority = self.headers.get('Host', '')
            try:
                parsed = urlsplit('http://' + authority)
                valid = parsed.hostname in ('localhost', '127.0.0.1', '::1') and parsed.port == self.server.server_port and parsed.netloc == authority
            except ValueError:
                valid = False
            if not valid:
                self.send_json(403, {'error': 'Local Host header required'})
                return False
            origin = self.headers.get('Origin')
            if origin and origin != 'http://' + authority:
                self.send_json(403, {'error': 'Cross-origin requests are forbidden'})
                return False
            if self.headers.get('Sec-Fetch-Site') in ('cross-site',):
                self.send_json(403, {'error': 'Cross-site requests are forbidden'})
                return False
            return True

        def body(self):
            if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                raise ValueError('Content-Type application/json required')
            if self.headers.get('Transfer-Encoding'):
                raise ValueError('Transfer-Encoding is unsupported')
            try:
                length = int(self.headers.get('Content-Length', '-1'))
            except ValueError:
                raise ValueError('Content-Length required') from None
            if length < 0 or length > MAX_BYTES:
                raise ValueError('Content-Length must be between 0 and 16 MiB')
            self.connection.settimeout(15)
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError('Incomplete request body')
            return raw

        def do_GET(self):
            if not self.local_request():
                return
            path = urlsplit(self.path).path
            setup_match = re.fullmatch(r'/api/setup/([a-f0-9]{32})', path)
            if setup_match:
                try:
                    self.send_json(200, store.setups.get(setup_match[1]))
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                return
            if path == '/api/setup/latest':
                self.send_json(200, store.setups.latest())
                return
            if path == '/api/evaluation-launches':
                self.send_json(405, {'error': 'Use POST /api/evaluation-launches to start a batch'}, {'Allow': 'POST'})
                return
            if path == '/api/data':
                self.send_json(200, store.data())
                return
            if path == '/api/evaluations/gpus':
                try:
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if not {'host'} <= set(query) or set(query) - {'host', 'model'} or len(query['host']) != 1 or ('model' in query and len(query['model']) != 1):
                        raise ValueError('Expected one configured host')
                    self.send_json(200, store.evaluations.gpus(query['host'][0], query.get('model', [None])[0]))
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except (OSError, subprocess.SubprocessError) as exc:
                    self.send_json(502, {'error': 'GPU inventory failed: ' + str(exc)[:1000]})
                return
            evaluation_match = re.fullmatch(r'/api/evaluations/([a-f0-9]{32})', path)
            if path == '/api/evaluations' or evaluation_match:
                try:
                    self.send_json(200, store.evaluations.get(evaluation_match[1]) if evaluation_match else store.evaluations.list())
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                return
            pull_match = re.fullmatch(r'/api/pull/([a-f0-9]{32})', path)
            if pull_match:
                try:
                    self.send_json(200, store.pulls.get(pull_match[1]))
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                return
            video_match = re.fullmatch(r'/api/runs/([1-9][0-9]{0,17})/videos/([0-9]{1,2})', path)
            if video_match:
                self.send_video(int(video_match[1]), int(video_match[2]))
                return
            known = {'/': 'index.html', '/index.html': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css', '/styles.css': 'styles.css'}
            if path not in known:
                self.send_json(404, {'error': 'Not found'})
                return
            file = ROOT / 'web' / known[path]
            if file.is_symlink() or not file.is_file():
                self.send_json(404, {'error': 'Dashboard asset unavailable'})
                return
            raw = file.read_bytes()
            self.send_response(200)
            self.headers_common(mimetypes.guess_type(str(file))[0] or 'application/octet-stream', len(raw))
            self.end_headers()
            self.wfile.write(raw)

        def send_video(self, run_id, index):
            try:
                host, video = store.video(run_id, index)
                file = store.videos.target(host, video)
                if not store.videos.complete(file, video):
                    self.send_json(404, {'error': 'Video is not cached; pull it explicitly first'})
                    return
                size = video['size_bytes']
                start, end, status = 0, size - 1, 200
                requested = self.headers.get('Range')
                if requested:
                    match = re.fullmatch(r'bytes=([0-9]{0,20})-([0-9]{0,20})', requested)
                    if not match or not any(match.groups()):
                        self.send_response(416)
                        self.send_header('Content-Range', f'bytes */{size}')
                        self.headers_common('application/json', 0)
                        self.end_headers()
                        return
                    first, last = match.groups()
                    if first:
                        start = int(first)
                        end = min(int(last), size - 1) if last else size - 1
                    else:
                        suffix = int(last)
                        start = max(0, size - suffix)
                    if start >= size or start > end:
                        self.send_response(416)
                        self.send_header('Content-Range', f'bytes */{size}')
                        self.headers_common('application/json', 0)
                        self.end_headers()
                        return
                    status = 206
                with file.open('rb') as stream:
                    self.send_response(status)
                    self.headers_common('video/mp4' if file.suffix == '.mp4' else 'video/webm', end - start + 1)
                    self.send_header('Accept-Ranges', 'bytes')
                    if status == 206:
                        self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
                    self.end_headers()
                    stream.seek(start)
                    remaining = end - start + 1
                    while remaining:
                        chunk = stream.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except LookupError as exc:
                self.send_json(404, {'error': str(exc)})
            except (BrokenPipeError, ConnectionResetError):
                pass
            except OSError:
                self.send_json(500, {'error': 'Could not read cached video'})

        def do_POST(self):
            if not self.local_request():
                return
            if self.path in ('/api/setup/fingerprint', '/api/setup/start'):
                from setup_host import fingerprint, Failure
                try:
                    if int(self.headers.get('Content-Length', '-1')) > 8192:
                        raise ValueError('配置请求过大')
                    payload = decode(self.body())
                    if self.path.endswith('/fingerprint'):
                        self.send_json(200, fingerprint(payload))
                    else:
                        self.send_json(202, store.setups.start(payload))
                except (ValueError, Failure) as exc:
                    self.send_json(400, {'error': str(exc)})
                except Exception:
                    self.send_json(500, {'error': '配置请求失败，请检查服务依赖及 SSH 连接'})
                return
            if self.path == '/api/evaluations':
                self.send_json(405, {'error': 'Use POST /api/evaluation-launches to start a batch; this endpoint lists jobs'}, {'Allow': 'GET'})
                return
            probe = re.fullmatch(r'/api/evaluations/([a-f0-9]{32})/check', self.path)
            if probe:
                try:
                    if decode(self.body()) != {}:
                        raise ValueError('Expected an empty JSON object')
                    manager = store.evaluations
                    manager.get(probe[1])
                    monitor = manager.detached
                    if not monitor.poll_lock.acquire(timeout=2):
                        self.send_json(409, {'error': '后台正在核验，请稍后重试'})
                        return
                    try:
                        monitor.refresh(probe[1])
                    finally:
                        monitor.poll_lock.release()
                    self.send_json(200, manager.get(probe[1]))
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                return
            stop_match = re.fullmatch(r'/api/evaluations/([a-f0-9]{32})/stop', self.path)
            if stop_match:
                try:
                    self.send_json(200, store.evaluations.stop(stop_match[1], decode(self.body())))
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                    self.send_json(502, {'error': str(exc)[:3000]})
                return
            actions = {'/api/deletions/preview': (200, store.deletions.preview), '/api/deletions/confirm': (200, store.deletions.confirm), '/api/hosts': (201, store.host_manager.add), '/api/host-models': (201, store.host_manager.add_model), '/api/evaluation-launches': (202, store.evaluations.start)}
            if self.path in actions:
                status_code, action = actions[self.path]
                try:
                    result = action(decode(self.body()))
                    headers = {'Location': '/api/evaluations/' + result['id']} if self.path == '/api/evaluation-launches' else None
                    self.send_json(status_code, result, headers)
                except PullBusyError as exc:
                    self.send_json(409, {'error': str(exc)})
                except (ValueError, TimeoutError) as exc:
                    self.send_json(400, {'error': str(exc)})
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                except subprocess.SubprocessError:
                    self.send_json(502, {'error': 'GPU inventory command failed; verify execution host connectivity'})
                except (OSError, sqlite3.Error):
                    self.send_json(500, {'error': 'Operation failed; verify configuration and local storage'})
                return
            if self.path == '/api/pull':
                try:
                    self.send_json(202, store.pulls.start(decode(self.body())))
                except PullBusyError as exc:
                    self.send_json(409, {'error': str(exc)})
                except (ValueError, TimeoutError) as exc:
                    self.send_json(400, {'error': str(exc)})
                return
            video_match = re.fullmatch(r'/api/runs/([1-9][0-9]{0,17})/videos/([0-9]{1,2})/pull', self.path)
            if video_match:
                try:
                    if decode(self.body()) != {}:
                        raise ValueError('Expected empty JSON object')
                    host, video = store.video(int(video_match[1]), int(video_match[2]))
                    self.send_json(200, store.videos.pull(host, video))
                except LookupError as exc:
                    self.send_json(404, {'error': str(exc)})
                except PermissionError as exc:
                    self.send_json(403, {'error': str(exc)})
                except ValueError as exc:
                    self.send_json(400, {'error': str(exc)})
                except TimeoutError as exc:
                    self.send_json(504, {'error': str(exc)})
                except OSError:
                    self.send_json(502, {'error': 'Video transfer failed; verify configured source and declared file size'})
                return
            if self.path != '/api/import':
                self.send_json(404, {'error': 'Not found'})
                return
            try:
                self.send_json(200, store.import_bytes(self.body()))
            except (ValueError, TimeoutError) as exc:
                self.send_json(400, {'error': str(exc)})
            except sqlite3.Error:
                self.send_json(500, {'error': 'Database import failed; batch rolled back'})

        def do_PUT(self):
            if not self.local_request():
                return
            match = re.fullmatch(r'/api/runs/([1-9][0-9]{0,17})/note', self.path)
            if not match:
                self.send_json(404, {'error': 'Not found'})
                return
            try:
                body = decode(self.body())
                if not isinstance(body, dict) or set(body) != {'note'}:
                    raise ValueError('Expected an object containing only note')
                result = store.note(int(match[1]), body['note'])
                self.send_json(200 if result else 404, result or {'error': 'Run not found'})
            except (ValueError, TimeoutError) as exc:
                self.send_json(400, {'error': str(exc)})
            except sqlite3.Error:
                self.send_json(500, {'error': 'Could not save note'})

    server_cls = ThreadingHTTPServer
    if host == '::1':
        import socket
        class IPv6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6
        server_cls = IPv6Server
    server = server_cls((host, port), Handler)
    stop = threading.Event()
    if inbox:
        inbox.mkdir(parents=True, exist_ok=True)
        seen = {}
        scan_inbox(store, inbox, seen)
        def watch():
            while not stop.wait(3):
                scan_inbox(store, inbox, seen)
        threading.Thread(target=watch, daemon=True).start()
    shown_host = '[' + host + ']' if ':' in host else host
    print(f'Dashboard: http://{shown_host}:{server.server_port}  DB: {store.path}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=ROOT / 'data' / 'results.sqlite3')
    parser.add_argument('--host', choices=('127.0.0.1', 'localhost', '::1'), default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--inbox', type=Path)
    parser.add_argument('--video-sources', type=Path, help='Trusted JSON mapping stable host -> {root: absolute path, ssh: optional SSH alias}; enables explicit video pulls')
    parser.add_argument('--pull-sources', type=Path, help='Trusted source config; defaults to adjacent pull-sources.json when present')
    parser.add_argument('--import-bundle', type=Path, action='append', default=[])
    parser.add_argument('--serve', action='store_true', help='Serve after CLI imports')
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error('--port must be 0..65535')
    try:
        pull_config = args.pull_sources
        if pull_config is None and (ROOT / 'pull-sources.json').is_file():
            pull_config = ROOT / 'pull-sources.json'
        store = Store(args.db, args.video_sources, pull_config)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    for path in args.import_bundle:
        try:
            print(json.dumps(store.import_bytes(read_bundle(path), str(path)), ensure_ascii=False))
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f'Import failed: {exc}', file=sys.stderr)
            return 1
    if not args.import_bundle or args.serve:
        serve(store, args.host, args.port, args.inbox)
    return 0


if __name__ == '__main__':
    sys.exit(main())
