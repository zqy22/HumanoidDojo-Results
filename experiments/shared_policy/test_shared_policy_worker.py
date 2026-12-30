import json
import socket
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import numpy as np

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from shared_policy_worker import serve

RUNTIME = Path('/home/eai/HumanoidDojo-Benchmark/portable/evaluation')
sys.path.insert(0, str(RUNTIME))
from policy_api import PolicyClient


class SharedTest(unittest.TestCase):
    def test_one_load_concurrent_clients_prompt_seed_sequence_isolation(self):
        loads, calls, errors = [], [], []
        class Fake:
            def __init__(self, config):
                loads.append(config)
                self.active = False
            def reset(self, episode):
                self.prompt = episode['instruction']
            def predict(self, observation):
                self_outer.assertFalse(self.active)
                self.active = True
                prompt = self.prompt
                time.sleep(.01)
                self_outer.assertEqual(prompt, self.prompt)
                calls.append((prompt, observation['seed']))
                self.active = False
                return np.full((1, 78), int(prompt)+observation['seed'], np.float32)
            def close(self):
                pass
        self_outer = self
        spec = dict(schema='humanoiddojo-eval-model-v1', name='mock', factory='pi05:create_policy',
                    action_space='sonic64+hands14', action_rate_hz=1, action_horizon=1,
                    state_joint_names=['joint'+str(n) for n in range(43)], state_dim=43)
        with tempfile.TemporaryDirectory(prefix='dojo-share-') as tmp:
            base = Path(tmp)
            clients = [dict(id=str(i), socket=str(base/str(i)/'policy.sock')) for i in range(2)]
            def broker():
                try:
                    serve(spec, clients, RUNTIME, base/'service', factory=Fake)
                except Exception as error:
                    errors.append(error)
            thread = threading.Thread(target=broker)
            thread.start()
            deadline = time.monotonic()+10
            while not (base/'service/service-ready.json').exists():
                if errors or time.monotonic()>deadline:
                    self.fail(str(errors))
                time.sleep(.01)
            barrier = threading.Barrier(2)
            def episode(i):
                try:
                    client = PolicyClient(clients[i]['socket'], str(i), spec, 10)
                    barrier.wait()
                    for seq in range(3):
                        result = client(np.zeros((480,640,3),np.uint8), np.zeros(43), i*10+seq)
                        np.testing.assert_array_equal(result, i+i*10+seq)
                    client.close()
                except Exception as error:
                    errors.append(error)
            episodes = [threading.Thread(target=episode,args=(i,)) for i in range(2)]
            for episode in episodes:
                episode.start()
            for episode in episodes:
                episode.join(10)
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(loads), 1)
            self.assertCountEqual(calls, [(str(i),i*10+s) for i in range(2) for s in range(3)])
            for i in range(2):
                completion = json.loads((base/str(i)/'policy-complete.json').read_text())
                self.assertEqual(completion['calls'], 3)
                timings = [json.loads(s) for s in (base/str(i)/'policy-timings.jsonl').read_text().splitlines()]
                self.assertEqual([r['sequence'] for r in timings], [0,1,2])

    def test_dynamic_retry_keeps_one_model_and_other_clients_after_error(self):
        from policy_api import API_VERSION, receive, send
        loads, errors = [], []
        class Fake:
            def __init__(self, config):
                loads.append(config)
            def reset(self, episode):
                pass
            def predict(self, observation):
                return np.zeros((1, 78), np.float32)
            def close(self):
                pass
        spec = dict(schema='humanoiddojo-eval-model-v1', name='mock', factory='pi05:create_policy',
                    action_space='sonic64+hands14', action_rate_hz=1, action_horizon=1,
                    state_joint_names=['joint'+str(n) for n in range(43)], state_dim=43)
        with tempfile.TemporaryDirectory(prefix='dojo-retry-') as tmp:
            base = Path(tmp)
            inbox = base/'registrations'
            inbox.mkdir()
            stop_file = base/'stop'
            clients = [dict(id=str(i), socket=str(base/str(i)/'policy.sock')) for i in range(2)]
            def broker():
                try:
                    serve(spec, clients, RUNTIME, base/'service', factory=Fake,
                          registrations=inbox, stop_file=stop_file)
                except Exception as error:
                    errors.append(error)
            thread = threading.Thread(target=broker)
            thread.start()
            def wait(path):
                deadline = time.monotonic()+10
                while not path.exists():
                    if errors or time.monotonic() > deadline:
                        self.fail(str(errors) or 'Timed out: '+str(path))
                    time.sleep(.01)
            try:
                wait(base/'service/service-ready.json')
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.connect(clients[0]['socket'])
                    send(connection, op='invalid', api_version=API_VERSION)
                    self.assertIn('error', receive(connection))
                wait(base/'0/policy-complete.json')
                self.assertEqual(json.loads((base/'0/policy-complete.json').read_text())['status'], 'error')
                self.assertTrue(thread.is_alive())
                retry = dict(id='0-attempt-2', socket=str(base/'retry/policy.sock'))
                temporary = inbox/'retry.tmp'
                temporary.write_text(json.dumps(retry))
                temporary.replace(inbox/'retry.json')
                wait(base/'retry/policy-ready.json')
                for client in (clients[1], retry):
                    policy = PolicyClient(client['socket'], 'retry-test', spec, 10)
                    np.testing.assert_array_equal(policy(np.zeros((480,640,3), np.uint8),
                        np.zeros(43), 42), np.zeros((1,78)))
                    policy.close()
                wait(base/'1/policy-complete.json')
                wait(base/'retry/policy-complete.json')
            finally:
                stop_file.touch()
                thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(loads), 1)
            completion = json.loads((base/'service/service-complete.json').read_text())
            self.assertEqual(completion['clients'], ['0', '1', '0-attempt-2'])
            self.assertEqual(len(completion['errors']), 1)


if __name__ == '__main__':
    unittest.main()
