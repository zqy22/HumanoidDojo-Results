#!/usr/bin/env python3
"""Bounded, offline HumanoidDojo evidence collector (Python 3.10+).

Export metadata only; never copy trajectories, images, weights or execute source
code. A normalized humanoiddojo-results-v1 bundle is also a supported input,
including for Real trials whose task-specific scorer is not in the public repo.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
from pathlib import Path
import tempfile
from datetime import datetime, timezone

SCHEMA = 'humanoiddojo-results-v1'
MAX_JSON = 4 * 1024 * 1024
MAX_VIDEOS = 20
MAX_VIDEO_BYTES = 256 * 1024 * 1024
VIDEO_PATH = re.compile(r'[A-Za-z0-9_./-]+')
SKIP_DIRS = {'.git', '__pycache__', 'envs', '.venv', 'node_modules', 'cache',
             'simulation-scratch', 'trajectory', 'isaac', 'renderer', 'weights', 'checkpoints'}
CANDIDATES = {'result.json', 'rollout.json', 'request.json', 'plan.json', 'results.json', 'manifest.json'}
SUITES = {'main': 'Main', 'dex': 'Dex', 'tac': 'Tac', 'real': 'Real'}
NUMBERS = ('max_sim_seconds', 'sim_seconds', 'wall_seconds', 'policy_calls',
           'client_p50_ms', 'client_p95_ms', 'gpu_peak_mib', 'ps')
OPTIONAL = ('model_version', 'scene', 'variant', 'renderer_host', 'inference_host', 'topology', 'checkpoint',
            'commit', 'protocol', 'observer_revision', 'initialization', 'seed', 'verdict', 'started_at')


def utc(timestamp=None):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace('+00:00', 'Z') if timestamp is not None else datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def boolean(value):
    return value if type(value) is bool else None


def obj(value):
    return value if isinstance(value, dict) else {}


def first(*values):
    return next((v for v in values if v is not None and v != ''), None)


class Reader:
    def __init__(self, root):
        self.root = root.resolve()
        self.files = {}
        self.warnings = []

    def rel(self, path):
        return path.relative_to(self.root).as_posix()

    def read(self, path):
        try:
            if path.is_symlink() or not path.is_file():
                return {}
            resolved = path.resolve()
            if not resolved.is_relative_to(self.root):
                return {}
            size = path.stat().st_size
            if size > MAX_JSON:
                self.warnings.append(f'{self.rel(path)}: skipped metadata larger than {MAX_JSON} bytes')
                return {}
            raw = path.read_bytes()
            value = json.loads(raw)
            self.files[self.rel(path)] = {'path': self.rel(path), 'bytes': len(raw),
                                         'sha256': hashlib.sha256(raw).hexdigest(),
                                         'modified_at': utc(path.stat().st_mtime)}
            return value
        except (OSError, ValueError, UnicodeError, RecursionError) as exc:
            self.warnings.append(f'{self.rel(path)}: unreadable or incomplete metadata ({type(exc).__name__})')
            return {}


def canonical(row, host, fallback):
    """Validate externally supplied records without converting unknown into false."""
    if not isinstance(row, dict):
        raise ValueError('Every canonical run must be an object')
    required = ('run_key', 'suite', 'task', 'model', 'status', 'source_path')
    if any(not isinstance(row.get(k), str) or not row[k] for k in required):
        raise ValueError('Canonical run requires nonempty string fields: ' + ', '.join(required))
    if row['suite'] not in SUITES.values():
        raise ValueError('Canonical suite must be Main, Dex, Tac or Real')
    key = Path(row['run_key'])
    if key.is_absolute() or '..' in key.parts:
        raise ValueError('Canonical run_key must be relative to the logical work root')
    result = {k: row[k] for k in required}
    result['host'] = host
    for k in OPTIONAL:
        if row.get(k) is not None:
            if not isinstance(row[k], str):
                raise ValueError(f'Canonical {k} must be a string')
            result[k] = row[k]
    for k in NUMBERS:
        if k in row and row[k] is not None and number(row[k]) is None:
            raise ValueError(f'Canonical {k} must be finite number or null')
        result[k] = number(row.get(k))
    if row.get('success') is not None and type(row['success']) is not bool:
        raise ValueError('Canonical success must be a boolean or null')
    result['success'] = row.get('success')
    result['evidence'] = obj(row.get('evidence'))
    result['phases'] = phases(row.get('phases', []))
    result['updated_at'] = str(row.get('updated_at') or fallback)
    result['videos'] = validate_videos(row.get('videos', []))
    return result


def phases(rows):
    if not isinstance(rows, list):
        return []
    out = []
    for i, row in enumerate(rows[:256]):
        if isinstance(row, dict):
            out.append({'id': str(row.get('id', i + 1)), 'name': str(row.get('name', '')),
                        'complete': boolean(row.get('complete')), 'score': number(row.get('score'))})
        elif type(row) is bool:
            out.append({'id': str(i + 1), 'name': '', 'complete': row, 'score': None})
    return out


def validate_videos(values):
    if not isinstance(values, list) or len(values) > MAX_VIDEOS:
        raise ValueError('videos must be an array of at most 20 metadata objects')
    out = []
    for video in values:
        if not isinstance(video, dict):
            raise ValueError('Video metadata must be an object')
        path = video.get('path')
        if not isinstance(path, str) or not path or not VIDEO_PATH.fullmatch(path) or Path(path).is_absolute() or '..' in Path(path).parts or Path(path).suffix.lower() not in ('.mp4', '.webm'):
            raise ValueError('Video path must be a relative MP4 or WebM path using only ASCII letters, digits, _, ., / and -')
        size = video.get('size_bytes')
        if type(size) is not int or not 1 <= size <= MAX_VIDEO_BYTES:
            raise ValueError('Video size_bytes must be an integer from 1 through 268435456 (256 MiB)')
        if not isinstance(video.get('kind'), str) or not isinstance(video.get('label'), str):
            raise ValueError('Video kind and label must be strings')
        item = {k: video[k] for k in ('path', 'kind', 'label', 'size_bytes')}
        if video.get('modified_at') is not None:
            if not isinstance(video['modified_at'], str):
                raise ValueError('Video modified_at must be an ISO timestamp string')
            item['modified_at'] = video['modified_at']
        out.append(item)
    return out


def find_videos(directory, root, warnings=None):
    """Inventory nearby playable files, without reading or transferring media."""
    out = []
    skipped = 0
    visited = 0
    for current, dirs, files in os.walk(directory, followlinks=False):
        visited += 1
        if visited > 256:
            break
        relative = Path(current).relative_to(directory)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith('.') and not (Path(current)/d).is_symlink()) if len(relative.parts) < 3 else []
        for name in sorted(files):
            path = Path(current) / name
            if path.suffix.lower() not in ('.mp4', '.webm') or path.is_symlink() or not path.is_file():
                continue
            if not path.resolve().is_relative_to(root):
                continue
            size = path.stat().st_size
            relative_path = path.relative_to(root).as_posix()
            if not 1 <= size <= MAX_VIDEO_BYTES or not VIDEO_PATH.fullmatch(relative_path) or len(out) >= MAX_VIDEOS:
                skipped += 1
                continue
            replay = 'replay' in path.as_posix().lower()
            out.append({'path': relative_path, 'kind': 'replay' if replay else 'recording',
                        'label': 'MuJoCo trajectory replay' if replay else 'Recorded video', 'size_bytes': size, 'modified_at': utc(path.stat().st_mtime)})
    if skipped and warnings is not None:
        warnings.append(f'{directory.relative_to(root).as_posix()}: skipped {skipped} optional videos (requires safe ASCII relative paths, 1–256 MiB per file, at most 20 per run)')
    return out


def discover(root):
    if root.is_file():
        return [root]
    paths = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith('.')
                         and not (Path(directory) / d).is_symlink())
        paths.extend(Path(directory) / name for name in sorted(set(files) & CANDIDATES))
        if len(paths) > 100000:
            raise ValueError('Too many metadata files; choose a narrower --root')
    return paths


def verified_files(workspace, directory, receipt, device):
    key = directory.relative_to(workspace).as_posix() + '/result.json'
    if not isinstance(receipt.get('results'), list) or key not in receipt['results']:
        return False
    checks = [('result_sha256', directory/'result.json')]
    if device:
        checks.append(('kit_sha256', directory/'renderer/kit.log'))
    try:
        for field, path in checks:
            expected = obj(receipt.get(field)).get(key)
            if not expected or path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
                return False
            if not path.is_file() or path.stat().st_size > (MAX_JSON if field=='result_sha256' else 256<<20):
                return False
            digest = hashlib.sha256()
            with path.open('rb') as f:
                for block in iter(lambda: f.read(1<<20), b''):
                    digest.update(block)
            if digest.hexdigest() != expected:
                return False
        return True
    except OSError:
        return False


def gpu_provenance(reader, directory):
    """Gate selected-device artifacts until the whole job has a verified receipt.

    A normal pull may observe raw outputs while the evaluation helper is still
    checking Kit logs. Never let that path bypass physical-device validation.
    """
    for workspace in (directory, *directory.parents):
        marker = workspace / 'gpu-selection.json'
        # Each run has its own marker too; the workspace is identified by its
        # runs directory, so a partially written run marker cannot hide it.
        if not (workspace / 'runs').is_dir():
            continue
        gate_reader = reader if workspace.is_relative_to(reader.root) else Reader(workspace)
        if not (marker.exists() or marker.is_symlink()):
            if not (workspace/'dashboard-job.json').is_file():
                continue
            job = obj(gate_reader.read(workspace/'dashboard-job.json'))
            if not job.get('receipt_required'):
                continue
            receipt = obj(gate_reader.read(workspace/'evaluation-verified.json'))
            if obj(job.get('request')).get('gpu_device') or not verified_files(workspace, directory, receipt, False):
                return False
            return None
        selected = obj(gate_reader.read(marker)).get('device')
        receipt = gate_reader.read(workspace / 'gpu-verified.json')
        relative = directory.relative_to(workspace).as_posix()
        run_selected = gate_reader.read(directory / 'gpu-selection.json')
        valid = (isinstance(selected, dict) and
                 isinstance(selected.get('uuid'), str) and
                 re.fullmatch(r'GPU-[a-fA-F0-9-]+', selected['uuid']) and
                 type(selected.get('id')) is int and
                 isinstance(receipt, dict) and receipt.get('device') == selected and
                 isinstance(receipt.get('results'), list) and
                 relative + '/result.json' in receipt['results'] and
                 (directory / 'result.json').is_file() and
                 not (directory / 'result.json').is_symlink() and run_selected == selected)
        if valid and ('result_sha256' in receipt or 'kit_sha256' in receipt or
                      obj(gate_reader.read(workspace/'dashboard-job.json')).get('receipt_required')):
            valid = verified_files(workspace, directory, receipt, True)
        if not valid:
            reader.warnings.append(f'{reader.rel(directory)}: selected physical GPU has no matching completed verification receipt; skipped')
            return False
        return {'selected': selected, 'verified': True}
    return None


def collect(root: Path, host: str, benchmark: Path | None = None,
            renderer_host: str | None = None, inference_host: str | None = None) -> dict:
    root = Path(root).expanduser().resolve()
    if not root.exists():
        raise ValueError(f'Root does not exist: {root}')
    if not isinstance(host, str) or not host.strip():
        raise ValueError('Host label must be nonempty')
    reader = Reader(root.parent if root.is_file() else root)
    candidates = discover(root)
    loaded = {p: reader.read(p) for p in candidates}
    runs, directories = [], set()
    for path, value in loaded.items():
        if obj(value).get('schema') == SCHEMA:
            # A canonical file placed inside an unfinished selected-device job
            # cannot smuggle those raw artifacts through a different format.
            if gpu_provenance(reader, path.parent) is False:
                continue
            if not isinstance(value.get('runs'), list):
                raise ValueError('Canonical bundle runs must be an array')
            for row in value['runs']:
                normalized = canonical(row, host, value.get('exported_at') or utc(path.stat().st_mtime))
                candidate = reader.root / normalized['source_path']
                if candidate.resolve().is_relative_to(reader.root) and gpu_provenance(reader, candidate) is not False:
                    runs.append(normalized)
        elif isinstance(value, dict) and path.name in ('result.json', 'rollout.json', 'request.json', 'plan.json'):
            if any(k in value for k in ('public_task', 'internal_task', 'case')) or (value.get('task') and (value.get('suite') or 'profile' in value)):
                directories.add(path.parent)
    catalog = {}
    if benchmark:
        # Catalog is optional local metadata; never imports the benchmark runtime.
        try:
            p = Path(benchmark) / 'benchmark/public/tasks.json'
            if p.stat().st_size <= MAX_JSON:
                catalog = {r['task_id']: r for r in json.loads(p.read_text())['tasks']}
        except (OSError, ValueError, KeyError, TypeError):
            pass
    for directory in sorted(directories):
        before = set(reader.files)
        def read(name):
            return obj(reader.read(directory / name))
        gpu_evidence = gpu_provenance(reader, directory)
        if gpu_evidence is False:
            continue
        result = read('result.json') or read('rollout.json')
        request, provenance, plan = read('request.json'), read('provenance.json'), read('plan.json')
        case = obj(first(result.get('case'), plan.get('case')))
        policy = obj(result.get('policy'))
        task = first(result.get('public_task'), provenance.get('public_task'), request.get('public_task'),
                     plan.get('task'), case.get('task_id'), request.get('internal_task'), result.get('task_id'))
        if not task:
            continue
        suite = SUITES.get(str(first(result.get('suite'), plan.get('suite'), 'tac' if 'gripper' in str(result.get('schema')) else 'main')).lower())
        if not suite:
            reader.warnings.append(f'{reader.rel(directory)}: unknown suite; skipped')
            continue
        stage = read('simulation/stage-score.json') or read('stage-score.json')
        snapshot = obj(first(stage.get('runtime_snapshot'), stage.get('snapshot'), obj(stage.get('stage')).get('result')))
        if not snapshot and ('phases' in stage or 'process_score' in stage or 'official_score' in stage):
            snapshot = stage
        audit = read('audit.json')
        outcome = read('simulation/outcome.json') or obj(first(result.get('benchmark_outcome'), result.get('outcome')))
        collection = read('collection.json') or read('simulation/collection.json')
        manifest = read('simulation/trajectory/manifest.json') or read('trajectory/manifest.json')
        # A partial request is a distinct execution, never an inferred failed trial.
        preflight = bool(first(result.get('preflight_only'), provenance.get('preflight_only'), False))
        status = first(result.get('status'), 'error' if result.get('error') else None,
                       'completed' if result else 'incomplete')
        score = obj(result.get('stage_score'))
        valid_score = snapshot and snapshot.get('valid') is not False and snapshot.get('execution_valid') is not False
        judged = str(first(score.get('status'), stage.get('status'), snapshot.get('status'), '')).upper()
        unjudged = preflight or str(status).upper() in ('ERROR', 'FAILED_TO_START', 'CANCELLED', 'INCOMPLETE') or judged in ('REVIEW', 'ERROR', 'UNAVAILABLE', 'UNMEASURABLE', 'RECORD_REVIEW')
        success = None
        ps = None
        if not preflight:
            if valid_score and not unjudged:
                ps = number(first(snapshot.get('official_score'), snapshot.get('process_score')))
            if ps is None and not unjudged and judged in ('SUCCESS', 'FAILURE', 'FAILED'):
                ps = number(first(score.get('official_score'), score.get('process_score')))
            if suite == 'Main' and not unjudged:
                success = boolean(first(score.get('success'), snapshot.get('success')))
                if success is None and str(outcome.get('status')).upper() in ('SUCCESS', 'FAILURE'):
                    success = outcome['status'].upper() == 'SUCCESS'
            # Dex/Tac stage-runtime success is explicitly diagnostic. It does not
            # certify terminal-only SR or formal suite acceptance.
        names = catalog.get(str(task), {})
        monitor_name = directory.name.removeprefix(str(task).lower() + '-') + '-monitor'
        monitor = directory.parent / monitor_name
        completion = obj(reader.read(monitor / 'policy-complete.json'))
        exit_info = obj(reader.read(monitor / 'exit.json'))
        launch = obj(reader.read(monitor / 'launch-time.json'))
        gpu = obj(first(audit.get('local-gpu_sampled_peak_MiB'), audit.get('gpu_peak_MiB')))
        remote_gpu = obj(audit.get('remote-gpu_sampled_peak_MiB'))
        peaks = [number(v) for v in list(gpu.values()) + list(remote_gpu.values()) if number(v) is not None]
        latency = obj(audit.get('client_latency_ms'))
        topology_path = directory / 'topology.txt'
        local_policy = False
        dashboard_native = False
        try:
            if not topology_path.is_symlink() and topology_path.is_file() and topology_path.stat().st_size <= 16384:
                raw_topology = topology_path.read_bytes()
                topology_text = raw_topology.decode('utf-8')
                dashboard_native = topology_text.startswith('Official Main dashboard native job;')
                local_policy = 'direct' in topology_text.lower() and ('no SSH' in topology_text or 'no SSH forwarding' in topology_text)
                reader.files[reader.rel(topology_path)] = {'path': reader.rel(topology_path), 'bytes': len(raw_topology), 'sha256': hashlib.sha256(raw_topology).hexdigest(), 'modified_at': utc(topology_path.stat().st_mtime)}
        except (OSError, UnicodeError):
            pass
        metadata = obj(reader.read(directory / 'dashboard-metadata.json'))
        model_version = metadata.get('model_version', '')
        if (not isinstance(model_version, str) or len(model_version) > 120
                or any(ord(c) < 32 or c in '\x7f\u0085\u2028\u2029' for c in model_version)
                or metadata.get('result_sha256') != reader.files.get(reader.rel(directory / 'result.json'), {}).get('sha256')):
            model_version = ''
        summary = obj(reader.read(directory.parent / 'summary.json'))
        summary_row = next((r for r in summary.get('rows', []) if isinstance(r, dict) and r.get('run') == directory.name.removeprefix(str(task).lower() + '-')), {})
        summary_bound = bool(summary_row and summary.get('checkpoint_sha256') == result.get('checkpoint_sha256'))
        key = reader.rel(directory) or '.'
        rec = {'run_key': key, 'host': host, 'suite': suite, 'task': str(task),
               'model': str(first(result.get('model'), provenance.get('model'), policy.get('model'),
                                  plan.get('profile'), obj(provenance.get('model_configuration')).get('name'), 'unknown')),
               'status': str(status), 'source_path': reader.rel(directory),
               'success': success, 'ps': ps,
               'verdict': str(first(score.get('status'), stage.get('status'), outcome.get('status'), 'unjudged')),
               'phases': phases(first(snapshot.get('phases'), score.get('phases'), audit.get('phases'), []))}
        mapping = {
            'model_version': model_version.strip(),
            'scene': {'H': 'Apartment', 'O': 'Office', 'R': 'Retail', 'I': 'Industry'}.get(str(task)[:1]) if suite == 'Main' else first(result.get('scene'), case.get('scene'), names.get('scene')),
            'variant': first(result.get('variant'), plan.get('variant'), 'gripper' if 'gripper' in str(result.get('schema')) else None),
            'renderer_host': host if dashboard_native else first(renderer_host, result.get('renderer_host'), host),
            'inference_host': host if dashboard_native else first(renderer_host, host) if local_policy else first(inference_host, result.get('inference_host')),
            'topology': 'local-policy-direct-socket' if local_policy else first(result.get('topology'), 'remote-policy' if remote_gpu else None),
            'checkpoint': first(result.get('checkpoint_sha256'), provenance.get('checkpoint_sha256'), case.get('checkpoint_sha256')),
            'commit': first(result.get('source_commit'), provenance.get('source_commit'), result.get('benchmark_revision'), provenance.get('benchmark_revision'), provenance.get('commit'), summary.get('source_commit') if summary_bound else None),
            'protocol': first(stage.get('protocol'), result.get('scoring_protocol'), result.get('protocol'), provenance.get('scoring_protocol')),
            'observer_revision': first(stage.get('observer_revision'), result.get('observer_revision')),
            'initialization': first(result.get('initial_state_selection'), request.get('initial_state_selection'), provenance.get('initial_state_selection')),
            'seed': first(result.get('random_seed'), request.get('random_seed'), case.get('seed'), outcome.get('seed')),
            'started_at': first(result.get('started_at'), utc(launch['policy_launch_epoch']) if number(launch.get('policy_launch_epoch')) is not None else None),
            'max_sim_seconds': first(result.get('max_sim_seconds'), result.get('max_seconds'), provenance.get('max_seconds'), outcome.get('deadline_s')),
            'sim_seconds': first(outcome.get('simulated_s'), audit.get('actual_sim_seconds'), snapshot.get('elapsed_s')),
            'wall_seconds': first(result.get('wall_seconds'), audit.get('wall_seconds')),
            'policy_calls': first(audit.get('policy_calls'), completion.get('calls'), result.get('inferences'), collection.get('policy_calls')),
            'client_p50_ms': latency.get('p50_after_first'), 'client_p95_ms': latency.get('p95_after_first'),
            'gpu_peak_mib': max(peaks) if peaks else None}
        if mapping['max_sim_seconds'] is None and number(request.get('max_control_steps')) is not None and suite == 'Main':
            mapping['max_sim_seconds'] = request['max_control_steps'] / 50
        for k, v in mapping.items():
            if k in NUMBERS:
                rec[k] = number(v)
            elif v is not None:
                rec[k] = str(v)
        replay_report = read('replay-video/replay-render.json')
        source_files = [reader.files[p] for p in reader.files if p not in before or p.startswith(key.rstrip('/') + '/') or p in (reader.rel(directory / 'result.json'), reader.rel(directory / 'rollout.json'), reader.rel(directory.parent / 'summary.json') if summary_bound else '')]
        # Only compact factual provenance; no embedded observations or absolute
        # remote paths, shell commands, package lists, sockets or credentials.
        evidence = {'kind': 'preflight' if preflight else 'rollout',
                    'score_scope': 'local Main stage/outcome' if suite == 'Main' else 'diagnostic stage scoring; formal SR unverified',
                    'source_schema': result.get('schema'),
                    'stage_success': boolean(snapshot.get('success')) if suite in ('Dex', 'Tac') else None, 'files': sorted(source_files, key=lambda f: f['path']),
                    'formal_baseline': first(result.get('formal_baseline'), outcome.get('formal_baseline'), False),
                    'formal_denominator': first(result.get('formal_denominator'), outcome.get('formal_denominator')),
                    'trajectory_complete': first(audit.get('trajectory_complete'), manifest.get('complete')),
                    'independent_replay_matches_online': audit.get('independent_replay_matches_online'),
                    'scorer_task': first(snapshot.get('task_id'), outcome.get('task')),
                    'ruleset': outcome.get('ruleset'), 'rules_sha256': outcome.get('rules_sha256'),
                    'runtime_seed': str(outcome['seed']) if outcome.get('seed') is not None else None,
                    'gpu_peaks_mib': {'local': gpu, 'remote': remote_gpu},
                    'gpu_peak_scope': 'maximum sampled per-card peak across local and remote roles; not aggregate VRAM',
                    'policy_exit_code': exit_info.get('returncode'),
                    'replay_video': {k: replay_report[k] for k in ('status', 'renderer', 'gl', 'source_sha256', 'physics_steps_during_replay', 'policy_calls_during_replay', 'fps', 'width', 'height', 'frame_count', 'start_time', 'end_time', 'final_state_included') if k in replay_report},
                    'collection': {k: collection[k] for k in ('status', 'schema', 'complete', 'formal_baseline', 'phase', 'stop_reason', 'scoring_deferred', 'outcome_status', 'local_run') if k in collection}}
        if gpu_evidence:
            evidence['physical_gpu'] = gpu_evidence
        if suite == 'Main' and rec.get('initialization') == 'official_frozen_slots':
            slot = first(result.get('frozen_slot'), provenance.get('frozen_slot'))
            if type(slot) is int and 0 <= slot < 20:
                evidence['frozen_slot'] = slot
            seed_mode = first(result.get('policy_seed_mode'), provenance.get('policy_seed_mode'))
            if seed_mode == 'reference_master_seed':
                evidence['policy_seed_mode'] = seed_mode
            for name in ('initial_state_sha256', 'initial_state_manifest_sha256'):
                digest = first(result.get(name), provenance.get(name))
                if isinstance(digest, str) and len(digest) == 64 and all(c in '0123456789abcdef' for c in digest):
                    evidence[name] = digest
        # Prevent visibly mismatched scorer evidence from becoming a trial score.
        expected = first(result.get('internal_task'), request.get('internal_task'), task)
        if suite == 'Main' and evidence['scorer_task'] and str(evidence['scorer_task']) != str(expected):
            rec.update(success=None, ps=None, verdict='evidence-mismatch')
            evidence['score_warning'] = 'Scorer task does not match scheduled task'
        if suite == 'Real':
            rec.update(success=None, ps=None, verdict='unjudged')
            evidence['score_scope'] = 'Real software/collection evidence; task outcome requires canonical validated import'
        rec['videos'] = find_videos(directory, reader.root, reader.warnings)
        rec['evidence'] = evidence
        rec['updated_at'] = max([f['modified_at'] for f in source_files] + [v['modified_at'] for v in rec['videos']] + [utc(directory.stat().st_mtime)])
        runs.append(rec)
    # Exact duplicates are allowed only when their factual content is identical.
    unique = {}
    for row in runs:
        identity = (row['host'], row['run_key'])
        if identity in unique and unique[identity] != row:
            raise ValueError(f'Duplicate conflicting logical run: {identity}')
        unique[identity] = row
    return {'schema': SCHEMA, 'exported_at': utc(), 'runs': list(unique.values()),
            'warnings': reader.warnings, 'collection': {'metadata_only': True, 'max_json_bytes': MAX_JSON}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    export = sub.add_parser('export', help='Write compact metadata for SSH/sync or dashboard upload')
    export.add_argument('--root', type=Path, required=True)
    export.add_argument('--host', required=True, help='Stable user-chosen source host label')
    export.add_argument('--renderer-host')
    export.add_argument('--inference-host')
    export.add_argument('--benchmark', type=Path, help='Optional local benchmark root for public task names/scenes')
    export.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        bundle = collect(args.root, args.host, args.benchmark, args.renderer_host, args.inference_host)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(bundle, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n'
        # A writer interrupted during an episode still produces valid metadata;
        # invalid partial source JSON is reported and never truncates prior export.
        fd, temporary = tempfile.mkstemp(prefix='.' + args.output.name + '-', dir=args.output.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, args.output)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        print(f'Exported {len(bundle["runs"])} runs to {args.output} ({len(payload.encode())} bytes; {len(bundle["warnings"])} warnings)')
        return 0
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(2, f'collector: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
