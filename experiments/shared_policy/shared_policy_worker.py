"""Experimental Main Pi05 broker; original renderer wire protocol, one weights load.

Each endpoint accepts one native episode; optional registration inbox admits retries.
Only Pi05 is supported because its reset state is exactly the instruction string.
"""
import argparse
import importlib
import json
from pathlib import Path
import socket
import sys
import threading
import time


def serve(spec, clients, runtime, output, factory=None, registrations=None, stop_file=None):
    sys.path.insert(0, str(runtime))
    from core import validate_model, write
    from policy_api import API_VERSION, receive, send, validate_actions
    import numpy as np
    spec = validate_model(spec)
    if spec['factory'] != 'pi05:create_policy' and factory is None:
        raise ValueError('Experimental sharing is restricted to the stateless Pi05 adapter')
    if (registrations is None) != (stop_file is None):
        raise ValueError('Dynamic registrations require a stop file')
    dynamic = registrations is not None
    stopping = threading.Event()
    connections = set()
    connections_lock = threading.Lock()
    ids = [str(c['id']) for c in clients]
    sockets = [str(Path(c['socket']).absolute()) for c in clients]
    if not clients or len(set(ids)) != len(ids) or len(set(sockets)) != len(sockets):
        raise ValueError('Clients require unique ids and socket paths')
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    paths = spec.get('runtime_paths', {})
    sys.path[:0] = [paths.get('adapter_dir') or str(Path(runtime)/'adapters')]
    started = time.monotonic()
    if factory is None:
        module, name = spec['factory'].split(':')
        factory = getattr(importlib.import_module(module), name)
    policy = factory(dict(checkpoint=paths.get('checkpoint', '/checkpoint'),
                          parameters=spec.get('parameters', {}), runtime_paths=paths, model=spec))
    lock = threading.Lock()
    failures = []
    listeners = []
    threads = []
    write(output/'service-loaded.json', dict(pid=__import__('os').getpid(), model=spec['name'],
          model_loads=1, load_seconds=time.monotonic()-started, clients=ids))

    def client_loop(client, server):
        exchange = Path(client.get('exchange', Path(client['socket']).parent))
        calls = 0
        status = 'complete'
        connection = None
        try:
            deadline = time.monotonic()+float(client.get('accept_timeout', 1200))
            while True:
                if stopping.is_set():
                    status = 'cancelled'
                    return
                try:
                    connection, _ = server.accept()
                    break
                except socket.timeout:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Policy client accept timed out')
            with connections_lock:
                connections.add(connection)
            connection.settimeout(float(client.get('timeout', 600)))
            request = receive(connection)
            if str(request.get('op')) != 'reset' or int(request.get('api_version', 0)) != API_VERSION:
                raise ValueError('Policy reset/API version required')
            instruction = str(request['instruction'])
            if 'instruction' in client and instruction != client['instruction']:
                raise ValueError('Episode instruction differs from declared client')
            write(exchange/'shared-client-reset.json', dict(client=client['id'], instruction=instruction))
            send(connection, status='READY')
            with (exchange/'policy-timings.jsonl').open('w') as timings:
                while True:
                    try:
                        request = receive(connection)
                    except EOFError:
                        break
                    if str(request.get('op')) != 'predict' or int(request['sequence']) != calls:
                        raise ValueError('Invalid policy request sequence')
                    rgb, state = request['rgb'], request['state']
                    if rgb.dtype != np.uint8 or rgb.shape != (480, 640, 3):
                        raise ValueError('Expected 640x480 uint8 RGB')
                    if state.shape != (spec['state_dim'],) or not np.isfinite(state).all():
                        raise ValueError('Policy state shape or values do not match model contract')
                    queued = time.monotonic()
                    with lock:
                        acquired = time.monotonic()
                        policy.reset(dict(instruction=instruction))
                        actions = validate_actions(policy.predict(dict(rgb=rgb, state=state,
                                                  seed=int(request['seed']))), spec['action_horizon'])
                        # Materialize device results while holding the sole inference lock.
                        actions = np.array(actions, copy=True)
                        finished = time.monotonic()
                    send(connection, sequence=calls, actions=actions)
                    timings.write(json.dumps(dict(client=client['id'], sequence=calls,
                         seed=int(request['seed']), seconds=time.monotonic()-queued,
                         queue_seconds=acquired-queued, inference_seconds=finished-acquired))+'\n')
                    timings.flush()
                    calls += 1
        except Exception as error:
            status = 'error'
            failures.append(dict(client=client['id'], error=repr(error)))
            if connection is not None:
                try:
                    send(connection, error=type(error).__name__+': '+str(error))
                except OSError:
                    pass
        finally:
            if connection is not None:
                with connections_lock:
                    connections.discard(connection)
                connection.close()
            server.close()
            write(exchange/'policy-complete.json', dict(model=spec['name'], client=client['id'],
                  calls=calls, status=status, shared_model=True))

    def register(client):
        endpoint = Path(client['socket'])
        client_id = str(client['id'])
        endpoint_text = str(endpoint.absolute())
        if client_id in registered_ids or endpoint_text in registered_sockets:
            raise ValueError('Duplicate shared policy registration')
        endpoint.parent.mkdir(parents=True, exist_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listeners.append(server)
        # Never unlink an existing endpoint: it may belong to another live job.
        server.bind(str(endpoint))
        endpoint.chmod(0o600)
        server.listen(1)
        server.settimeout(.25 if dynamic else float(client.get('accept_timeout', 1200)))
        registered_ids.add(client_id)
        registered_sockets.add(endpoint_text)
        exchange = Path(client.get('exchange', endpoint.parent))
        write(exchange/'policy-ready.json', dict(status='ready', model=spec['name'],
              api_version=API_VERSION, shared_model=True, client=client_id))
        thread = threading.Thread(target=client_loop, args=(client, server))
        thread.start()
        threads.append(thread)

    registered_ids, registered_sockets = set(), set()
    try:
        for client in clients:
            register(client)
        write(output/'service-ready.json', dict(status='ready', model_loads=1, clients=ids))
        if dynamic:
            seen = set()
            while not Path(stop_file).exists():
                for request in sorted(Path(registrations).glob('*.json')):
                    if request in seen:
                        continue
                    seen.add(request)
                    try:
                        client = json.loads(request.read_text())
                        register(client)
                        ids.append(str(client['id']))
                    except Exception as error:
                        # A broken retry cannot take down unrelated native episodes.
                        failures.append(dict(registration=str(request), error=repr(error)))
                        write(request.with_suffix('.error'), dict(error=repr(error)))
                time.sleep(.1)
            stopping.set()
            with connections_lock:
                for connection in connections:
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
        for thread in threads:
            thread.join()
    finally:
        stopping.set()
        for server in listeners:
            server.close()
        for thread in threads:
            thread.join()
        policy.close()
        write(output/'service-complete.json', dict(model_loads=1, clients=ids, errors=failures,
              seconds=time.monotonic()-started))
    if failures and not dynamic:
        raise RuntimeError('Shared policy client failures: '+repr(failures))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--spec', required=True)
    parser.add_argument('--clients', required=True)
    parser.add_argument('--runtime', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--registrations')
    parser.add_argument('--stop-file')
    args = parser.parse_args()
    serve(json.loads(Path(args.spec).read_text()), json.loads(Path(args.clients).read_text()),
          args.runtime, args.output, registrations=args.registrations, stop_file=args.stop_file)
