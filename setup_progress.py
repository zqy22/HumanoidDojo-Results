"""Per-stage progress for setup. Only numerical rsync counters leave the reader."""
import os
import re
import selectors
import subprocess
import time

LABELS = (
    '本机模板检查', 'SSH 登录', '目标机预检', '配置免密登录', 'Benchmark 代码',
    '仿真环境 · eval-sim', '策略环境 · pi05-policy', '渲染环境 · eval-isaac',
    '评测配置', '场景 · full40', '控制器 · xr1-runtime', '分词器',
    '模型配置', '权重清单', 'Apartment π0.5 权重', '部署验证脚本',
    '环境校验与 H01–H10 预检', '注册主机'
)


def plan():
    return [dict(label=name, status='pending', percent=0, elapsed_seconds=None,
                 bytes=None, total_bytes=None, speed_bps=None, eta_seconds=None)
            for name in LABELS]


def update_stage(job, index, status, now):
    """A step is successful only after its command returned successfully."""
    current = job['steps'][index]
    if status == 'running':
        job['_start'] = now
        current['status'] = 'running'
        return
    duration = max(0, now-job['_start'])
    current.update(status=status, elapsed_seconds=round(duration, 2), eta_seconds=None)
    if status == 'success':
        current['percent'] = 100
        if current['bytes'] is not None:
            current['eta_seconds'] = 0
    if current['bytes'] is not None:
        current['speed_bps'] = round(current['bytes']/duration) if duration and current['bytes'] else None


def transfer_size(command):
    # Calculate the volume still needing transfer, excluding unchanged files.
    # Fall back to rsync percentages if an older rsync cannot provide stats.
    if os.path.isfile(command[-2]):
        return os.stat(command[-2]).st_size
    try:
        result = subprocess.run([command[0], '--dry-run', '--stats', '--no-human-readable', *command[1:]],
                                env=dict(os.environ, LC_ALL='C'), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=240)
        match = re.search(rb'^Total transferred file size:\s*([0-9]+) bytes',result.stdout,re.M)
        if not result.returncode and match:
            return int(match[1])
    except subprocess.TimeoutExpired:
        pass
    return None


def stream(command, callback, timeout):
    """Process CR-delimited transfer output and line-delimited probe events."""
    deadline = time.monotonic()+timeout
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=dict(os.environ, LC_ALL='C'), bufsize=0) as process:
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(process.stdout, selectors.EVENT_READ)
                pending = b''
                while True:
                    left = deadline-time.monotonic()
                    if left <= 0 or not sel.select(left):
                        raise subprocess.TimeoutExpired(command,timeout)
                    block = os.read(process.stdout.fileno(),65536)
                    if not block:
                        if pending:
                            callback(pending)
                        break
                    parts = (pending+block).replace(b'\r',b'\n').split(b'\n')
                    pending = parts.pop()[-8192:]
                    for line in parts:
                        if line:
                            callback(line)
                    # rsync prefixes updates with CR. Report the last complete
                    # counter now instead of waiting for next second's CR.
                    if re.match(rb'\s*\d+\s+\d+%', pending):
                        callback(pending)
                        pending = b''
            return process.wait(timeout=max(0, deadline-time.monotonic()))
        finally:
            if process.poll() is None:
                process.kill()


class Transfer:
    def __init__(self,total,notify):
        self.total, self.notify = total, notify
        self.last = time.monotonic()
        self.previous = None
        self.done = 0
        self.speed = None
        self.notify(bytes=0,total_bytes=total,percent=0)

    def read(self,line):
        final = re.match(rb'Total transferred file size:\s*(\d+) bytes',line)
        if final:
            self.total = self.done = int(final[1])
            self.notify(bytes=self.done,total_bytes=self.total)
            return
        match = re.match(rb'\s*(\d+)\s+(\d+)%',line)
        if not match:
            return
        now = time.monotonic()
        self.done = max(self.done,int(match[1]))
        delta = now-self.last
        if self.previous is None:
            self.last, self.previous = now, self.done
        elif delta < .4:
            return
        else:
            rate = (self.done-self.previous)/delta
            self.speed = rate if self.speed is None else .65*self.speed+.35*rate
            self.last, self.previous = now,self.done
        remaining = max(0,self.total-self.done) if self.total else None
        pct = 100*self.done/self.total if self.total else int(match[2])
        self.notify(bytes=self.done,total_bytes=self.total,percent=min(99.9,round(pct,1)),
                    speed_bps=round(self.speed) if self.speed is not None else None,
                    eta_seconds=max(1,round(remaining/self.speed)) if remaining and self.speed else None)


def sync_progress(command, notify):
    observer = Transfer(transfer_size(command),notify)
    return stream([command[0],'--info=progress2','--stats','--no-human-readable',
                   '--no-inc-recursive','--outbuf=N',*command[1:]],observer.read,12*3600)
