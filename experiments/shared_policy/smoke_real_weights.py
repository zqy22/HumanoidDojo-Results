"""Optional real-weight IPC smoke; synthetic inputs, no simulator or rollout claims."""
import argparse
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def client_test(output, runtime):
    import numpy as np
    sys.path.insert(0, str(runtime))
    from policy_api import PolicyClient
    output = Path(output)
    spec = json.loads((output/'model.json').read_text())
    clients = json.loads((output/'clients.json').read_text())
    prompt = json.loads((output/'prompt.json').read_text())['instruction']
    barrier = threading.Barrier(2)
    errors, actions = [], [None,None]
    def run(i):
        client = None
        try:
            client = PolicyClient(clients[i]['socket'], prompt, spec, 600)
            barrier.wait(timeout=30)
            actions[i] = client(np.zeros((480,640,3),np.uint8),
                                np.zeros(spec['state_dim'],np.float32), 20261201)
            np.save(output/f'actions-{i}.npy', actions[i], allow_pickle=False)
        except Exception as error:
            errors.append(repr(error))
        finally:
            if client is not None:
                client.close()
    threads = [threading.Thread(target=run,args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise RuntimeError(repr(errors))
    maximum = float(np.max(np.abs(actions[0]-actions[1])))
    result = dict(status='complete', synthetic_inputs=True, seed=20261201,
                  instruction=prompt, exact_equal=bool(np.array_equal(*actions)),
                  allclose_1e_5=bool(np.allclose(*actions,rtol=1e-5,atol=1e-5)),
                  max_absolute_difference=maximum, action_shape=list(actions[0].shape))
    (output/'client-comparison.json').write_text(json.dumps(result,indent=2)+'\n')
    if not result['allclose_1e_5']:
        raise RuntimeError('Identical requests produced differing actions')


def main():
    if len(sys.argv)>1 and sys.argv[1]=='--client-test':
        client_test(Path(sys.argv[2]),Path(sys.argv[3]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('benchmark','config','model-config','checkpoint','output'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--policy-python',type=Path)
    parser.add_argument('--cuda-compat-lib',type=Path)
    parser.add_argument('--resource',action='append',default=[])
    parser.add_argument('--timeout',type=float,default=1200)
    args = parser.parse_args()
    output = args.output.absolute()
    output.mkdir(parents=True,exist_ok=False)
    here = Path(__file__).resolve().parent
    # Stage exact pinned evaluator blobs using the existing workspace-only builder.
    builder = load(here.parents[1]/'frozen_evaluate.py','smoke_frozen_builder')
    entry = builder.build_overlay(args.benchmark,output/'overlay')
    runtime = entry.parent
    evaluator = load(entry,'smoke_evaluator')
    local = evaluator.local_config(args.config)
    if local['backend']!='conda':
        raise ValueError('Conda backend required')
    args.model = 'pi05'
    model = evaluator.model_config(args)
    if model['factory']!='pi05:create_policy':
        raise ValueError('Pi05 only')
    execution = evaluator.execution
    python = execution.policy_python(local,model)
    manifest = evaluator.read(Path(local['scene_bundle'])/'assets-manifest.json')
    numbering = evaluator.read(Path(local['scene_bundle'])/'task-numbering.json')['public_to_runtime']
    prompt = manifest['tasks'][numbering['H01']]['prompt']
    service = client = None
    with tempfile.TemporaryDirectory(prefix='dojo-smoke-') as short:
        paths = execution.context(local,model,args.checkpoint.resolve(strict=True),output,Path(short))
        model = dict(model,runtime_paths=paths)
        clients = [dict(id=f'client-{i}',socket=str(Path(short)/f'{i}.sock'),
                        exchange=str(output/f'client-{i}'), instruction=prompt,
                        accept_timeout=args.timeout) for i in range(2)]
        evaluator.write(output/'model.json',model)
        evaluator.write(output/'clients.json',clients)
        evaluator.write(output/'prompt.json',dict(task='H01',instruction=prompt))
        env = execution.environment(model,paths,0,python)
        try:
            with (output/'service.log').open('w') as log:
                service = subprocess.Popen([python,'-I','-B',str(here/'shared_policy_worker.py'),
                    '--spec',str(output/'model.json'),'--clients',str(output/'clients.json'),
                    '--runtime',str(runtime),'--output',str(output/'service')],
                    env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
                deadline = time.monotonic()+args.timeout
                while not (output/'service/service-ready.json').exists():
                    if service.poll() is not None:
                        raise RuntimeError('Service startup failed; inspect service.log')
                    if time.monotonic()>deadline:
                        raise TimeoutError('Service startup timed out')
                    time.sleep(.5)
                with (output/'client.log').open('w') as client_log:
                    client = subprocess.Popen([python,'-I','-B',str(Path(__file__).resolve()),
                        '--client-test',str(output),str(runtime)],env=env,
                        stdout=client_log,stderr=subprocess.STDOUT,start_new_session=True)
                    if client.wait(timeout=args.timeout):
                        raise RuntimeError('Client comparison failed; inspect client.log')
                if service.wait(timeout=60):
                    raise RuntimeError('Service failed')
            result = evaluator.read(output/'client-comparison.json')
            result['service'] = evaluator.read(output/'service/service-complete.json')
            result['clients'] = [evaluator.read(output/f'client-{i}/policy-complete.json') for i in range(2)]
            if result['service']['model_loads']!=1 or any(c['calls']!=1 for c in result['clients']):
                raise RuntimeError('Unexpected model load/client call counts')
            evaluator.write(output/'report.json',result)
            print(json.dumps(result,indent=2))
        finally:
            execution.stop_processes([p for p in (client,service) if p is not None and p.poll() is None],timeout=10)


if __name__=='__main__':
    main()
