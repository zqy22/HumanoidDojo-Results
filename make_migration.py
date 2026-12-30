#!/usr/bin/env python3
"""Build a portable results snapshot; only explicit application files and local videos."""
import argparse
from contextlib import closing
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parent


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def package(args):
    output = args.output.resolve()
    if output.exists():
        raise ValueError(f'Output already exists: {output}; choose another --output')
    catalog = json.loads((ROOT / 'task-catalog.json').read_text())
    if len(catalog.get('tasks', [])) != 56:
        raise ValueError('Expected the pinned 56-task task-catalog.json')
    stamp = dt.datetime.now(dt.timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(prefix='dojo-migration-') as temp:
        stage = Path(temp) / 'HumanoidDojo-Results'
        stage.mkdir()
        # Explicit app allowlist: never sweep home, SSH, evaluation roots or host configs.
        names = ['setup_progress.py', 'setup_host.py', 'setup_remote.py', 'dashboard.py', 'collector.py', 'pull_sources.py', 'deletion_ops.py', 'eval_jobs.py', 'eval_detached.py', 'frozen_evaluate.py', 'evaluation_ops.py', 'make_migration.py',
                 'README.md', 'MIGRATION.zh-CN.md', 'task-catalog.json', 'pull-sources.example.json',
                 'experiments/shared_policy/run.py', 'experiments/shared_policy/shared_policy_worker.py']
        for name in names:
            source = ROOT / name
            if not source.is_file():
                raise ValueError(f'Missing required application file: {name}')
            destination = stage / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        for required in ('index.html', 'app.js', 'styles.css'):
            if not (ROOT / 'web' / required).is_file():
                raise ValueError(f'Missing required web file: {required}')
        shutil.copytree(ROOT / 'web', stage / 'web', ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '*.map'))
        (stage / 'data' / 'inbox').mkdir(parents=True)
        snapshot = stage / 'data' / 'results.sqlite3'
        # The online backup API includes committed WAL data without changing the source DB.
        with closing(sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
                target.execute('PRAGMA journal_mode=DELETE')
                if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Database backup failed integrity_check')
                tables = {r[0] for r in target.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                history_count = omitted = 0
                if 'evaluation_jobs' in tables:
                    rows = target.execute('SELECT id,payload FROM evaluation_jobs').fetchall()
                    history_count = len(rows)
                    if args.portable_history:
                        # Only edit the staging database. Never transfer live control
                        # or serialized launch configuration to a new results center.
                        for identifier, raw in rows:
                            saved = json.loads(raw)
                            job = saved['job']
                            if job['status'] not in ('completed', 'partial', 'error', 'stopped') or not job.get('source_synced'):
                                target.execute('DELETE FROM evaluation_jobs WHERE id=?', (identifier,))
                                if 'evaluation_notes' in tables:
                                    target.execute('DELETE FROM evaluation_notes WHERE job_id=?', (identifier,))
                                omitted += 1
                                continue
                            saved['source'] = {}
                            target.execute('UPDATE evaluation_jobs SET payload=? WHERE id=?',
                                           (json.dumps(saved, ensure_ascii=False), identifier))
                        target.commit()
                        target.execute('VACUUM')
                        if target.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                            raise ValueError('Portable history failed integrity_check')
                active = ('NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.host=runs.host '
                          'AND t.suite=runs.suite AND t.run_key=runs.run_key)') if 'tombstones' in tables else '1'
                total = target.execute('SELECT count(*) FROM runs').fetchone()[0]
                active_count = target.execute('SELECT count(*) FROM runs WHERE ' + active).fetchone()[0]
                counts = {'included_batches': history_count - omitted, 'omitted_batches': omitted, 'runs': active_count, 'active_runs': active_count, 'deleted_runs': total - active_count,
                          'retained_runs': total, 'notes': target.execute("SELECT count(*) FROM runs WHERE note != '' AND " + active).fetchone()[0],
                          'tombstones': target.execute('SELECT count(*) FROM tombstones').fetchone()[0] if 'tombstones' in tables else 0}
                # Retain the full database (including hidden records and durable
                # tombstones), but only visible experiment media is portable.
                runs = [json.loads(row[0]) for row in target.execute('SELECT payload FROM runs WHERE ' + active)]
        portable, included, skipped = {}, [], []
        sources_path = args.video_sources.resolve()
        sources = json.loads(sources_path.read_text()) if sources_path.is_file() and not args.no_videos else {}
        for run in runs:
            host = run['host']
            source = sources.get(host, {})
            for video in run.get('videos', []):
                relative = PurePosixPath(video['path'])
                identity = f'{host}/{relative}'
                if any(row['identity'] == identity for row in included):
                    continue
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', host) or relative.is_absolute() or '..' in relative.parts:
                    skipped.append(identity)
                    continue
                root = source.get('root')
                if not root or source.get('ssh'):
                    skipped.append(identity)
                    continue
                root = Path(root)
                root = (sources_path.parent / root).resolve() if not root.is_absolute() else root.resolve()
                origin = (root / Path(*relative.parts)).resolve()
                if (not origin.is_relative_to(root) or not origin.is_file() or
                        origin.suffix.lower() not in ('.mp4', '.webm') or
                        origin.stat().st_size != video['size_bytes'] or origin.stat().st_size > args.max_video_mib * 1024 * 1024):
                    skipped.append(identity)
                    continue
                destination = stage / 'media' / host / Path(*relative.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(origin, destination)
                portable[host] = {'root': 'media/' + host}
                included.append({'identity': identity, 'size_bytes': origin.stat().st_size})
        dump(stage / 'video-sources.json', portable)
        manifest = {'created_at': stamp, 'format': 'humanoiddojo-migration-v1', 'database': counts,
                    'portable_history': args.portable_history, 'catalog_tasks': len(catalog['tasks']), 'catalog_source_sha256': catalog.get('source_sha256'),
                    'videos': included, 'skipped_videos': skipped,
                    'excludes': ['SSH credentials/config/known_hosts', 'host-specific pull config', 'models/checkpoints/trajectories', 'raw result roots', 'video cache'],
                    'files': {p.relative_to(stage).as_posix(): sha256(p)
                              for p in sorted(stage.rglob('*')) if p.is_file()}}
        dump(stage / 'migration-manifest.json', manifest)
        output.parent.mkdir(parents=True, exist_ok=True)
        # Normalize tar metadata and gzip header; content is stable for a given snapshot.
        with output.open('xb') as raw:
            with gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as zipped:
                with tarfile.open(fileobj=zipped, mode='w') as tar:
                    for file in sorted(stage.rglob('*')):
                        info = tar.gettarinfo(str(file), arcname='HumanoidDojo-Results/' + file.relative_to(stage).as_posix())
                        info.uid = info.gid = 0
                        info.uname = info.gname = ''
                        info.mtime = 0
                        if file.is_file():
                            with file.open('rb') as stream:
                                tar.addfile(info, stream)
                        else:
                            tar.addfile(info)
    digest = sha256(output)
    output.with_suffix(output.suffix + '.sha256').write_text(f'{digest}  {output.name}\n')
    print(json.dumps({'archive': str(output), 'sha256': digest, 'database': counts, 'videos': included}, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT.parent / ('HumanoidDojo-Results-migration-' + dt.datetime.now().strftime('%Y%m%d-%H%M%S') + '.tar.gz'))
    parser.add_argument('--db', type=Path, default=ROOT / 'data' / 'results.sqlite3')
    parser.add_argument('--video-sources', type=Path, default=ROOT / 'video-sources.json')
    parser.add_argument('--portable-history', action='store_true', help='Omit live or unsynced batches and strip launch source configuration from history')
    parser.add_argument('--no-videos', action='store_true')
    parser.add_argument('--max-video-mib', type=int, default=16, help='Maximum per-file size for explicitly configured local media')
    args = parser.parse_args()
    if args.max_video_mib < 0:
        parser.error('--max-video-mib must be nonnegative')
    try:
        package(args)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f'Migration failed: {exc}\n')


if __name__ == '__main__':
    main()
