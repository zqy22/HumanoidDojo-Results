#!/usr/bin/env python3
"""DIAGNOSTIC ONLY: original RGB transport with one static frame, no RTX renderer.

Native simulator physics and policy traffic remain active. These observations do
not reflect current physical state and cannot produce leaderboard evidence.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
from socketserver import BaseRequestHandler, ThreadingUnixStreamServer
import sys
import threading
import uuid


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(8 << 20), b''):
            h.update(block)
    return h.hexdigest()


def handler_class(send, receive, rgb, report, save):
    lock = threading.Lock()
    class Handler(BaseRequestHandler):
        def handle(self):
            try:
                self.request.settimeout(600)
                request = receive(self.request)
                if str(request.get('op')) != 'register':
                    raise ValueError('Registration required')
                if digest(str(request['model_path'])) != str(request['model_sha']):
                    raise ValueError('Registered physics model changed')
                settings = json.loads(str(request['settings']))
                if settings.get('task_id') != 'H01':
                    raise ValueError('Fixed-frame diagnostic restricted to H01')
                key = str(request['model_sha'])+'-'+uuid.uuid4().hex
                with lock:
                    report['registrations'].append(dict(key=key, model_sha=str(request['model_sha']),
                        task=settings['task_id'], worker_pid=int(request.get('worker_pid', -1))))
                    save(report)
                send(self.request, status='READY', key=key, pid=os.getpid())
                while True:
                    request = receive(self.request)
                    sequence, sim_time = int(request['sequence']), float(request['sim_time'])
                    # Preserve the renderer transport identities, but intentionally
                    # ignore dynamic model/data fields for this diagnostic only.
                    send(self.request, sequence=sequence, sim_time=sim_time, rgb=rgb)
                    with lock:
                        report.update(frames=report['frames']+1, last_sequence=sequence, last_sim_time=sim_time)
                        save(report)
            except (EOFError, BrokenPipeError, ConnectionResetError, socket.timeout):
                pass
            except Exception as error:
                with lock:
                    report.setdefault('errors', []).append(repr(error))
                    save(report)
                try:
                    send(self.request, error=type(error).__name__+': '+str(error))
                except OSError:
                    pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--request', type=Path, required=True)
    parser.add_argument('--fixed-rgb', type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.request.read_text())
    sys.path.insert(0, request['batch_dir'])
    from isaac_transport import send, receive
    import numpy as np
    from PIL import Image
    with Image.open(args.fixed_rgb) as image:
        if image.format != 'PNG' or image.size != (640, 480):
            raise ValueError('Fixed RGB requires an original 640x480 PNG; no resizing')
        rgb = np.array(image.convert('RGB'), dtype=np.uint8)
    output = Path(request['renderer_output'])
    output.mkdir(parents=True, exist_ok=True)
    def save(report):
        temporary = output/'stats.tmp'
        temporary.write_text(json.dumps(report, indent=2)+'\n')
        temporary.replace(output/'stats.json')
    report = dict(renderer='DIAGNOSTIC no RTX renderer/static RGB', diagnostic_only=True,
        leaderboard_eligible=False, physics_changed=False, dynamic_rgb=False,
        source_png=str(args.fixed_rgb.resolve()), source_png_sha256=digest(args.fixed_rgb),
        frames=0, registrations=[], status='ready')
    save(report)
    endpoint = Path(request['render_socket'])
    class Server(ThreadingUnixStreamServer):
        daemon_threads = True
        allow_reuse_address = False
    def interrupted(*_):
        raise KeyboardInterrupt('Diagnostic renderer terminated')
    signal.signal(signal.SIGTERM, interrupted)
    try:
        with Server(str(endpoint), handler_class(send, receive, rgb, report, save)) as server:
            print('READY DIAGNOSTIC no RTX renderer/static RGB', flush=True)
            server.serve_forever(poll_interval=.25)
    except KeyboardInterrupt:
        pass
    finally:
        report['status'] = 'closed'
        save(report)
        endpoint.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
