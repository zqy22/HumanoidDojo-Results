#!/usr/bin/env python3
"""Relocate a copied deployment; validate without starting simulation or inference."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


class Invalid(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Invalid(message)


def run(command, cwd=None, env=None, timeout=120):
    try:
        result = subprocess.run(command, cwd=cwd, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise Invalid('无法运行验证命令或验证超时') from None
    require(result.returncode == 0, '验证命令失败：' + Path(str(command[0])).name)
    return result.stdout


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def verified(count):
    print(json.dumps({'verified': count}), flush=True)


def main():
    require(len(sys.argv) == 4, '需要绝对部署目录、旧 benchmark 路径和旧 runtime 路径')
    paths = [Path(value) for value in sys.argv[1:]]
    require(all(p.is_absolute() for p in paths), '三个参数都必须是绝对路径')
    base, old_benchmark, old_runtime = paths
    base = base.resolve(strict=True)
    benchmark, runtime = base / 'benchmark', base / 'runtime'
    require(benchmark.resolve() != old_benchmark.resolve() and runtime.resolve() != old_runtime.resolve(),
            '拒绝修改原本机部署')
    require(benchmark.is_dir() and runtime.is_dir(), '部署缺少 benchmark 或 runtime 目录')

    def inside(path, root=base):
        require(path.resolve().is_relative_to(root.resolve()), '资源路径越出部署目录')
        return path

    def local_file(path):
        inside(path)
        require(path.is_file(), '部署缺少必要文件')
        return path

    for item in (benchmark, runtime):
        inside(item)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', HF_HUB_OFFLINE='1',
               TRANSFORMERS_OFFLINE='1', JAX_PLATFORMS='cpu', CUDA_VISIBLE_DEVICES='')
    for key in ('PYTHONPATH', 'PYTHONHOME', 'LD_PRELOAD', 'LD_LIBRARY_PATH'):
        env.pop(key, None)
    git = ['git', '-c', 'safe.directory=' + str(benchmark), '-C', str(benchmark)]
    require(run(git + ['rev-parse', '--show-toplevel']).strip() == str(benchmark), 'benchmark 不是独立 Git 工作区')
    require(not run(git + ['status', '--porcelain', '--untracked-files=all']).strip(), 'benchmark Git 工作区不干净')
    require(run(git + ['rev-parse', 'HEAD']).strip() == '4ff6e0e9dda2a20cf4fe0cf493621d03de362947',
            'Benchmark 提交不匹配')
    run(git + ['fsck', '--full'], timeout=600)

    gpu_rows = run(['nvidia-smi', '--query-gpu=index', '--format=csv,noheader,nounits']).splitlines()
    require(bool(gpu_rows) and gpu_rows[0].strip().isdigit(), '未发现可用 NVIDIA GPU')
    gpu = int(gpu_rows[0].strip())
    icds = []
    for directory in ('/etc/vulkan/icd.d', '/usr/share/vulkan/icd.d'):
        for candidate in sorted(Path(directory).glob('*.json')):
            try:
                library = read(candidate)['ICD']['library_path']
                if 'nvidia' in str(library).lower():
                    icds.append(candidate.resolve())
            except (OSError, ValueError, KeyError, TypeError):
                continue
    require(bool(icds), '未发现 NVIDIA Vulkan ICD')
    icd = icds[0]
    verified(1)

    replacements = [(str(old_benchmark), str(benchmark)), (str(old_runtime), str(runtime))]

    def relocate(value):
        if isinstance(value, str):
            for before, after in replacements:
                value = value.replace(before, after)
            return value
        if isinstance(value, list):
            return [relocate(item) for item in value]
        if isinstance(value, dict):
            return {key: relocate(item) for key, item in value.items()}
        return value

    config_path = local_file(runtime / 'rtx-eval.json')
    model_path = local_file(runtime / 'policy/pi05-export/model.json')
    export_path = local_file(runtime / 'policy/pi05-export/export.json')
    checkpoint = runtime / 'policy/pi05-export/checkpoint'
    require(checkpoint.is_dir() and not checkpoint.is_symlink(), 'checkpoint 必须是真实目录')
    inside(checkpoint)
    tokenizer = local_file(runtime / 'policy/paligemma_tokenizer.model')
    require(tokenizer.stat().st_size > 0, 'tokenizer 文件为空')
    for path in checkpoint.rglob('*'):
        require(not path.is_symlink(), 'checkpoint 不允许符号链接')
    export = relocate(read(export_path))
    rows = export.get('checkpoint_files')
    require(isinstance(rows, list) and bool(rows), '导出清单缺少 checkpoint 文件记录')
    for row in rows:
        relative = Path(row['path'])
        require(not relative.is_absolute() and '..' not in relative.parts, 'checkpoint 清单含不安全路径')
        path = local_file(checkpoint / relative)
        require(path.stat().st_size == row['bytes'] and digest(path) == row['sha256'], 'checkpoint 完整性校验失败')
    export['checkpoint'] = str(checkpoint)
    verified(2)
    config = relocate(read(config_path))
    config.update(reference_runtime=str(runtime / 'xr1-runtime'), scene_bundle=str(runtime / 'full40/bundle'),
                  workspace=str(runtime / 'preflight'), backend='conda', gpu=gpu,
                  isaac_python=str(benchmark / 'envs/eval-isaac/bin/python'),
                  sim_python=str(benchmark / 'envs/eval-sim/bin/python'))
    model = relocate(read(model_path))
    model['policy_python'] = str(benchmark / 'envs/pi05-policy/bin/python')
    model.setdefault('resources', {})['tokenizer'] = str(tokenizer)
    model.setdefault('environment', {})['DOJO_TOKENIZER'] = str(tokenizer)
    for rel in ('full40/bundle/task-numbering.json', 'full40/bundle/assets-manifest.json'):
        local_file(runtime / rel)
    archive = local_file(runtime / 'full40/bundle/resources/full40.tar.zst')
    archive_record = read(local_file(runtime / 'full40/bundle/scene-archive.json'))
    require(archive.stat().st_size == archive_record['bytes'] and digest(archive) == archive_record['sha256'],
            '场景压缩包完整性校验失败')
    local_file(runtime / 'full40/bundle/resources/scene-files.json')
    verified(3)
    source = Path(model.get('source', ''))
    require(bool(str(source)) and not source.is_absolute(), '模型 source 必须是 benchmark 内相对路径')
    require(inside(benchmark / source).is_dir(), '缺少 pi05 模型源码')
    # Probe imports only: never instantiate SimulationApp, a simulator, or a model.
    checks = {'eval-isaac': ('isaacsim',), 'eval-sim': ('mujoco', 'numpy', 'onnxruntime', 'PIL'),
              'pi05-policy': ('jax', 'jaxlib', 'orbax.checkpoint', 'flax', 'sentencepiece')}
    for n, (name, modules) in enumerate(checks.items(),4):
        python = benchmark / 'envs' / name / 'bin/python'
        local_file(python)
        require(os.access(python, os.X_OK), 'Python 环境不可执行')
        # find_spec checks Isaac availability without importing its application bootstrap.
        script = ('import importlib.util,sys; assert sys.version_info[:2]==(3,11); '
                  'assert importlib.util.find_spec("isaacsim") is not None') if name == 'eval-isaac' else (
                      'import importlib; ' + '; '.join('importlib.import_module(' + repr(m) + ')' for m in modules))
        run([str(python), '-I', '-B', '-c', script], env=env)
        verified(n)

    root = runtime / 'xr1-runtime'
    receipt_path = local_file(root / 'INSTALL.json')
    receipt = read(receipt_path)
    changed = []
    pending = []
    for relative in receipt['relocated_text_files']:
        rel = Path(relative)
        require(not rel.is_absolute() and '..' not in rel.parts, 'XR1 安装记录含不安全路径')
        path = local_file(root / rel)
        before = path.read_text()
        after = relocate(before)
        pending.append((path, after))
        if before != after:
            changed.append(dict(path=relative, before_sha256=hashlib.sha256(before.encode()).hexdigest(),
                                after_sha256=hashlib.sha256(after.encode()).hexdigest()))
    for row in receipt.get('controllers_verified', []):
        path = local_file(root / row['path'])
        require(path.stat().st_size == row['bytes'] and digest(path) == row['sha256'], 'XR1 控制器完整性校验失败')
    for path, after in pending:
        path.write_text(after)
    inside(root / 'REMOTE-RELOCATION.json')
    write(root / 'REMOTE-RELOCATION.json', dict(schema='dojo-remote-relocation-v1',
          original_workspace=receipt['workspace'], workspace=str(root), files=changed))
    # INSTALL.json is the original installation evidence; retain it unchanged.
    for path, value in ((config_path, config), (model_path, model), (export_path, export)):
        write(path, value)
    inside(runtime / 'preflight').mkdir(exist_ok=True)
    inside(base / 'results').mkdir(exist_ok=True)
    verified(7)
    env.update(VK_ICD_FILENAMES=str(icd), VK_DRIVER_FILES=str(icd))
    # evaluate.py returns from --dry-run before the prepared-task check. No prepare needed.
    run([config['sim_python'], '-I', '-B', str(local_file(benchmark / 'evaluate.py')), 'run',
         '--config', str(config_path), '--model-config', str(model_path), '--checkpoint', str(checkpoint),
         '--tasks', *('H%02d' % n for n in range(1, 11)), '--dry-run'], cwd=benchmark, env=env, timeout=1800)
    require(not run(git + ['status', '--porcelain', '--untracked-files=all']).strip(), '验证后 benchmark Git 工作区发生变化')
    print(json.dumps(dict(icd=str(icd), gpu=gpu), ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except Invalid as error:
        print(json.dumps({'error': str(error)}, ensure_ascii=False))
        raise SystemExit(1)
    except Exception:
        print(json.dumps({'error': '部署内容或运行环境校验失败，请检查迁移文件和权限'}, ensure_ascii=False))
        raise SystemExit(1)
