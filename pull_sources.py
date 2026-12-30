"""Opt-in, bounded, read-only collection from administrator configured sources."""
import copy
import datetime
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tempfile
import uuid

MAX_OUTPUT = 16 * 1024 * 1024
COLLECT_SECONDS = 120
MAX_JOB_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
MAX_JOB_VIDEOS = 200


def managed_options(alias):
    if re.fullmatch(r'dojo-auto-[0-9a-f]{24}', alias):
        cfg = Path.home() / '.ssh' / 'dojo-managed' / alias / 'config'
        if not cfg.is_file():
            raise OSError('Missing managed SSH configuration on this workstation')
        return ['-F', str(cfg)]
    return []


def load_sources(path):
    if path is None:
        return {}
    path = Path(path)
    if not path.exists():
        return {}
    with path.open('rb') as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('Pull source config exceeds 1 MiB')
    sources = json.loads(raw)
    if not isinstance(sources, dict) or len(sources) > 100:
        raise ValueError('Pull config must map at most 100 stable host IDs to source objects')
    return validate_sources(sources)


def validate_sources(sources):
    sources = copy.deepcopy(sources)
    if not isinstance(sources, dict) or len(sources) > 100:
        raise ValueError('Pull config must map at most 100 stable host IDs to source objects')
    allowed = {'root', 'ssh', 'benchmark', 'renderer_host', 'inference_host', 'evaluation'}
    for host, source in sources.items():
        if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', host):
            raise ValueError('Pull host IDs must contain only ASCII letters, digits, dot, underscore or hyphen')
        if not isinstance(source, dict) or set(source) - allowed:
            raise ValueError('Invalid pull source fields')
        alias = source.get('ssh')
        if alias is not None and (not isinstance(alias, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', alias)):
            raise ValueError('ssh must be a trusted SSH config alias')
        for field in ('root', 'benchmark'):
            value = source.get(field)
            if value is None and field == 'benchmark':
                continue
            if not isinstance(value, str) or not value.startswith('/') or len(value) > 2048 or '\x00' in value or '\n' in value or '..' in PurePosixPath(value).parts:
                raise ValueError('Pull root/benchmark must be absolute paths without parent traversal')
            if alias is None:
                resolved = Path(value).resolve(strict=True)
                if not resolved.is_dir():
                    raise ValueError('Local pull root/benchmark must be an existing directory')
                source[field] = str(resolved)
        for field in ('renderer_host', 'inference_host'):
            value = source.get(field)
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 128 or any(ord(c) < 32 for c in value)):
                raise ValueError('Pull renderer/inference host must be a nonempty label, max 128 characters')
        if 'evaluation' in source:
            validate_evaluation(source)
    return sources


def absolute_path(value):
    return isinstance(value, str) and value.startswith('/') and len(value) <= 2048 and not any(ord(c) < 32 for c in value) and '..' not in PurePosixPath(value).parts


def validate_evaluation(source):
    evaluation = source['evaluation']
    if not isinstance(evaluation, dict) or set(evaluation) - {'config', 'models', 'vulkan_icd'}:
        raise ValueError('Invalid evaluation configuration')
    if not absolute_path(source.get('benchmark')) or not absolute_path(evaluation.get('config')):
        raise ValueError('Evaluation requires absolute benchmark repository and config paths')
    if evaluation.get('vulkan_icd') is not None and (not absolute_path(evaluation['vulkan_icd']) or not evaluation['vulkan_icd'].endswith('.json')):
        raise ValueError('vulkan_icd must be an absolute JSON path')
    models = evaluation.get('models')
    if not isinstance(models, dict) or not 1 <= len(models) <= 100:
        raise ValueError('Evaluation requires 1–100 configured models')
    for identifier, model in models.items():
        if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', identifier):
            raise ValueError('Invalid model ID')
        if not isinstance(model, dict) or set(model) - {'checkpoint', 'model_config', 'preset', 'policy_python'} or not absolute_path(model.get('checkpoint')):
            raise ValueError('Model requires an absolute checkpoint path')
        for field in ('model_config', 'policy_python'):
            if model.get(field) is not None and not absolute_path(model[field]):
                raise ValueError(field + ' must be an absolute path')
        if model.get('preset') is not None and (not isinstance(model['preset'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', model['preset'])):
            raise ValueError('Invalid built-in model preset')
        if not model.get('model_config') and not model.get('preset'):
            raise ValueError('Model requires model_config or preset')


class HostManager:
    def __init__(self, pulls, config_path=None):
        self.pulls = pulls
        self.path = Path(config_path) if config_path else Path(__file__).resolve().parent / 'pull-sources.json'

    def _save(self, sources):
        # Caller holds the store and source registry locks.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix='.pull-sources-', dir=self.path.parent)
        try:
            with os.fdopen(descriptor, 'w') as stream:
                json.dump(sources, stream, ensure_ascii=False, indent=2)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def add_model(self, request):
        allowed = {'host', 'id', 'checkpoint', 'base_model', 'model_config', 'preset', 'policy_python'}
        if not isinstance(request, dict) or set(request) - allowed or not {'host', 'id', 'checkpoint'} <= set(request):
            raise ValueError('Model requires host, id, checkpoint and base_model or explicit configuration')
        host, identifier = request['host'], request['id']
        if not isinstance(host, str) or not isinstance(identifier, str):
            raise ValueError('Host and model IDs must be strings')
        with self.pulls.store.lock, self.pulls.lock:
            existing = load_sources(self.path)
            # Persisted registrations take precedence over an older process snapshot.
            merged = copy.deepcopy(self.pulls.sources)
            merged.update(existing)
            source = merged.get(host)
            if not source or 'evaluation' not in source:
                raise ValueError('Unknown evaluation host')
            models = source['evaluation']['models']
            if identifier in models or identifier in self.pulls.sources.get(host, {}).get('evaluation', {}).get('models', {}):
                raise ValueError('Model ID already exists; existing models are never overwritten')
            base = request.get('base_model')
            if base is not None:
                if not isinstance(base, str) or base not in models:
                    raise ValueError('Unknown base model')
                if set(request) & {'model_config', 'preset', 'policy_python'}:
                    raise ValueError('Choose base_model or explicit model configuration')
                model = copy.deepcopy(models[base])
            else:
                model = {key: request[key] for key in ('model_config', 'preset', 'policy_python') if key in request}
            model['checkpoint'] = request['checkpoint']
            models[identifier] = model
            merged = validate_sources(merged)
            self._save(merged)
            self.pulls.sources.clear()
            self.pulls.sources.update(merged)
        return dict(host=host, id=identifier, **model)

    def add(self, request):
        if not isinstance(request, dict) or 'id' not in request:
            raise ValueError('Host requires id and source configuration')
        host = request['id']
        if not isinstance(host, str):
            raise ValueError('Host id must be a string')
        source = {key: value for key, value in request.items() if key != 'id'}
        validated = validate_sources({host: source})
        with self.pulls.store.lock, self.pulls.lock:
            existing = load_sources(self.path)
            if host in self.pulls.sources or host in existing:
                raise ValueError('Host ID already exists; existing hosts are never overwritten')
            existing.update(self.pulls.sources)
            existing.update(validated)
            existing = validate_sources(existing)
            self._save(existing)
            self.pulls.sources.update(validated)
            self.pulls.store.videos.sources[host] = {'root': validated[host]['root'], 'ssh': validated[host].get('ssh')}
        return {'id': host, 'label': host, 'remote': bool(source.get('ssh'))}


def collect_source(host, source):
    # The only code executed at the source is our bundled collector, sent over
    # stdin. Isolated Python ignores remote cwd/PYTHONPATH and writes no pyc.
    collector = (Path(__file__).resolve().parent / 'collector.py').read_text()
    collector = collector.rsplit("if __name__ == '__main__':", 1)[0]
    program = collector + '''\nimport sys\np=json.loads(sys.argv[1])\nb=collect(Path(p['root']),p['host'],Path(p['benchmark']) if p.get('benchmark') else None,p.get('renderer_host'),p.get('inference_host'))\n# A stable export version makes repeated identical pulls idempotent.\nb['exported_at']=max([r.get('updated_at') or '1970-01-01T00:00:00Z' for r in b['runs']]+['1970-01-01T00:00:00Z'])\nsys.stdout.write(json.dumps(b,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False))\n'''
    parameters = json.dumps(dict(source, host=host), ensure_ascii=True)
    command = ['python3', '-I', '-B', '-', parameters]
    if source.get('ssh'):
        ssh = shutil.which('ssh')
        if not ssh:
            raise OSError('OpenSSH ssh is not installed')
        command = [ssh, *managed_options(source['ssh']), '-T', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', '-oConnectTimeout=10', '-oClearAllForwardings=yes', '--', source['ssh'], shlex.join(command)]
    else:
        command[0] = sys.executable
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    output = bytearray()
    stderr_size = 0
    data = program.encode()
    sent = 0
    deadline = time.monotonic() + COLLECT_SECONDS
    try:
        # Drain both output streams and feed stdin without communicate()'s
        # unbounded output buffers or a blocked writer on an unavailable SSH.
        with selectors.DefaultSelector() as selector:
            for stream in (process.stdin, process.stdout, process.stderr):
                os.set_blocking(stream.fileno(), False)
            selector.register(process.stdin, selectors.EVENT_WRITE, 'in')
            selector.register(process.stdout, selectors.EVENT_READ, 'out')
            selector.register(process.stderr, selectors.EVENT_READ, 'err')
            while selector.get_map():
                if time.monotonic() >= deadline:
                    raise TimeoutError('Metadata collection timed out after 120 seconds')
                for key, _ in selector.select(min(.5, max(0, deadline - time.monotonic()))):
                    stream = key.fileobj
                    if key.data == 'in':
                        try:
                            sent += os.write(stream.fileno(), data[sent:sent + 65536])
                        except BrokenPipeError:
                            sent = len(data)
                        if sent >= len(data):
                            selector.unregister(stream)
                            stream.close()
                    else:
                        chunk = os.read(stream.fileno(), 65536)
                        if not chunk:
                            selector.unregister(stream)
                            continue
                        if key.data == 'out':
                            output.extend(chunk)
                            if len(output) > MAX_OUTPUT:
                                raise ValueError('Collected metadata exceeds 16 MiB; configure a narrower result root')
                        else:
                            stderr_size += len(chunk)
                            if stderr_size > 1024 * 1024:
                                raise ValueError('Collector diagnostic output exceeded limit')
        if process.wait(timeout=max(.01, deadline - time.monotonic())):
            raise OSError('Metadata collection failed; verify configured root, Python 3.10+, passwordless SSH and known hosts')
        return bytes(output)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if not stream.closed:
                stream.close()


def clock():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')


class PullBusyError(RuntimeError):
    pass


class PullManager:
    def __init__(self, store, sources, decode, validate):
        self.store, self.sources = store, sources
        self.decode, self.validate = decode, validate
        self.lock = threading.RLock()
        self.jobs = {}
        self.active = None
        # Pull roots are authoritative for these stable source IDs. Explicit
        # video config remains available for hosts without a pull source.
        store.videos.sources.update({host: {'root': s['root'], 'ssh': s.get('ssh')} for host, s in sources.items()})

    def descriptions(self):
        return [{'id': host, 'label': host, 'remote': bool(source.get('ssh'))} for host, source in sorted(self.sources.items())]

    def get(self, identifier):
        with self.lock:
            if identifier not in self.jobs:
                raise LookupError('Pull job not found')
            return copy.deepcopy(self.jobs[identifier])

    def start(self, request):
        if not isinstance(request, dict) or set(request) != {'source', 'include_videos'} or type(request.get('include_videos')) is not bool:
            raise ValueError('Expected source (configured host ID or null) and include_videos (boolean)')
        source = request['source']
        if source is not None and (not isinstance(source, str) or source not in self.sources):
            raise ValueError('Unknown configured pull source')
        selected = [source] if source else sorted(self.sources)
        if not selected:
            raise ValueError('No pull sources configured')
        with self.store.lock, self.lock:
            if self.active:
                current = self.jobs[self.active]
                if current['source'] == source and current['include_videos'] == request['include_videos']:
                    return self.get(self.active)
                raise PullBusyError('A different pull is already running; wait for it to finish before changing source or video mode')
            identifier = uuid.uuid4().hex
            self.jobs[identifier] = {'id': identifier, 'status': 'queued', 'source': source, 'include_videos': request['include_videos'], 'created_at': clock(), 'sources': []}
            self.active = identifier
            while len(self.jobs) > 50:
                del self.jobs[next(iter(self.jobs))]
            threading.Thread(target=self.run, args=(identifier, selected), daemon=True).start()
            return self.get(identifier)

    def run(self, identifier, selected):
        with self.lock:
            job = self.jobs[identifier]
            job.update(status='running', started_at=clock())
        successes = 0
        failures = 0
        videos_count = 0
        videos_bytes = 0
        try:
            for host in selected:
                result = {'id': host, 'status': 'running', 'pulled': 0, 'inserted': 0, 'updated': 0, 'unchanged': 0, 'stale': 0, 'suppressed': 0, 'videos': {'pulled': 0, 'cached': 0, 'errors': 0}}
                with self.lock:
                    job['sources'].append(result)
                try:
                    raw = collect_source(host, self.sources[host])
                    rows, _, _ = self.validate(self.decode(raw))
                    if any(row['host'] != host for row, _ in rows):
                        raise ValueError('Collector returned a different source identity')
                    imported = self.store.import_bytes(raw, 'pull:' + host)
                    with self.lock:
                        result['pulled'] = len(rows)
                        if imported['status'] == 'duplicate':
                            with self.store.connect() as db:
                                stored = {(r['suite'], r['run_key']): r['payload'] for r in db.execute('SELECT suite,run_key,payload FROM runs WHERE host=? AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=runs.host AND t.suite=runs.suite AND t.run_key=runs.run_key)', (host,))}
                                suppressed = {(r['suite'], r['run_key']) for r in db.execute('SELECT suite,run_key FROM tombstones WHERE host=?', (host,))}
                            for row, _ in rows:
                                payload = json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False)
                                field = 'suppressed' if (row['suite'], row['run_key']) in suppressed else 'unchanged' if stored.get((row['suite'], row['run_key'])) == payload else 'stale'
                                result[field] += 1
                        else:
                            for field in ('inserted', 'updated', 'unchanged', 'stale', 'suppressed'):
                                result[field] = imported.get(field, 0)
                    successes += 1
                    if job['include_videos']:
                        # Stale imports must not download superseded media. Only
                        # descriptors also present on the current stored record
                        # are eligible; never sweep unrelated historical runs.
                        with self.store.connect() as db:
                            current = {(r['suite'], r['run_key']): json.loads(r['payload']).get('videos', []) for r in db.execute('SELECT suite,run_key,payload FROM runs WHERE host=? AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=runs.host AND t.suite=runs.suite AND t.run_key=runs.run_key)', (host,))}
                        seen = set()
                        for row, _ in rows:
                            for video in row.get('videos', []):
                                if video not in current.get((row['suite'], row['run_key']), []):
                                    continue
                                identity = self.store.videos.target(host, video)
                                if identity in seen:
                                    continue
                                seen.add(identity)
                                try:
                                    if self.store.videos.status(host, video)['available']:
                                        with self.lock:
                                            result['videos']['cached'] += 1
                                        continue
                                    if videos_count >= MAX_JOB_VIDEOS or videos_bytes + video['size_bytes'] > MAX_JOB_VIDEO_BYTES:
                                        raise ValueError('Video job limit reached (200 files / 2 GiB); pull narrower sources or individual videos')
                                    videos_count += 1
                                    videos_bytes += video['size_bytes']
                                    self.store.videos.pull(host, video)
                                    with self.lock:
                                        result['videos']['pulled'] += 1
                                except Exception:
                                    with self.lock:
                                        result['videos']['errors'] += 1
                                        result['video_error'] = 'Some videos could not be copied; verify file metadata, source permissions and the 200-file / 2 GiB job limit'
                    with self.lock:
                        result['status'] = 'partial' if result['videos']['errors'] else 'completed'
                        if result['videos']['errors']:
                            failures += 1
                except Exception as exc:
                    failures += 1
                    # Never return subprocess output, credentials, source JSON or
                    # exception text containing local/remote absolute paths.
                    with self.lock:
                        result.update(status='error', error='Metadata pull failed (' + type(exc).__name__ + '); verify configured root, Python 3.10+, SSH access and metadata limits')
            with self.lock:
                job['status'] = 'partial' if failures and successes else 'error' if failures else 'completed'
        finally:
            with self.lock:
                if job['status'] == 'running':
                    job['status'] = 'error'
                job['finished_at'] = clock()
                self.active = None
