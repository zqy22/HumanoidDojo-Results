"""One-host SSH bootstrap for a trusted local HumanoidDojo reference installation."""
import base64
import copy
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import uuid
import time
from setup_progress import plan, stream, sync_progress, update_stage
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
REV = '4ff6e0e9dda2a20cf4fe0cf493621d03de362947'
HOST = r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}'
PATH = r'/[a-zA-Z0-9_./-]{0,600}'
ENVIRONMENTS = ('eval-sim', 'pi05-policy', 'eval-isaac')


class Failure(Exception):
    """Only fixed, user-safe diagnostics may leave this module."""


def endpoint(data):
    if not isinstance(data, dict) or not isinstance(data.get('ip'), str):
        raise ValueError('请填写目标 IP 地址')
    try:
        ip = ipaddress.ip_address(data['ip'])
    except ValueError:
        raise ValueError('请输入单台主机的有效 IP 地址') from None
    if ip.is_multicast or ip.is_unspecified or '%' in str(ip):
        raise ValueError('不支持该地址')
    port = data.get('port', 22)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('SSH 端口应为 1–65535')
    return str(ip), port


def params(data):
    ip, port = endpoint(data)
    if set(data) - {'username','ip','port','fingerprint','password','host','root'}:
        raise ValueError('配置字段无效')
    user, password = data.get('username'), data.get('password')
    if not isinstance(user, str) or not re.fullmatch('[a-zA-Z_][a-zA-Z0-9_.-]{0,63}', user):
        raise ValueError('Linux 用户名格式无效')
    if not isinstance(password, str) or not 1 <= len(password) <= 1024 or '\x00' in password:
        raise ValueError('请输入登录密码')
    host = data.get('host') or ('dojo-' + ip.replace(':','-'))
    root = data.get('root', '')
    if not isinstance(host,str) or not re.fullmatch(HOST,host):
        raise ValueError('主机标识仅可使用英文、数字、点、下划线和短横线')
    if not isinstance(root,str) or (root and (not re.fullmatch(PATH,root) or '..' in root.split('/'))):
        raise ValueError('请选择绝对路径，仅支持英文、数字、点、下划线、短横线和斜杠')
    pin = data.get('fingerprint')
    if not isinstance(pin,str) or not re.fullmatch('SHA256:[A-Za-z0-9+/]{43}',pin):
        raise ValueError('请先确认 SSH 主机指纹')
    return dict(ip=ip,port=port,username=user,host=host,root=root,fingerprint=pin)


@contextmanager
def connect(ip,port):
    try:
        import paramiko
    except ImportError:
        raise Failure('工作台缺少 Paramiko，请为服务使用的 Python 安装 python3-paramiko') from None
    try:
        with socket.create_connection((ip,port),timeout=10) as sock, paramiko.Transport(sock) as ssh:
            ssh.banner_timeout = ssh.auth_timeout = 12
            ssh.start_client(timeout=15)
            key = ssh.get_remote_server_key()
            pin = 'SHA256:' + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')
            yield ssh, key, pin
    except paramiko.AuthenticationException:
        raise Failure('SSH 认证失败，请核对用户名、密码和服务器密码登录设置') from None
    except (paramiko.SSHException, OSError, EOFError):
        raise Failure('SSH 连接或握手失败，请检查地址、端口和 SSH 服务') from None


def fingerprint(data):
    ip, port = endpoint(data)
    if set(data) - {'ip','port'}:
        raise ValueError('指纹查询仅接受 IP 和端口')
    with connect(ip,port) as (_,key,pin):
        return dict(fingerprint=pin,key_type=key.get_name())


def template():
    bench = Path(os.environ.get('DOJO_SETUP_BENCHMARK',ROOT.parent/'HumanoidDojo-Benchmark')).resolve()
    rt = Path(os.environ.get('DOJO_SETUP_RUNTIME',ROOT.parent/'HumanoidDojo-runtime')).resolve()
    for name in ('ssh','ssh-keygen','git','rsync'):
        if not shutil.which(name):
            raise Failure('工作台缺少工具 '+name)
    for path in [bench/'evaluate.py',rt/'rtx-eval.json',rt/'full40/bundle',rt/'xr1-runtime/INSTALL.json',
                 rt/'policy/paligemma_tokenizer.model',rt/'policy/pi05-export/model.json',
                 rt/'policy/pi05-export/export.json',rt/'policy/pi05-export/checkpoint/params',
                 *(bench/'envs'/e/'bin/python' for e in ENVIRONMENTS)]:
        if not path.exists():
            raise Failure('工作台缺少部署模板文件 '+str(path)+'，请按迁移说明准备本地评测栈')
    if subprocess.check_output(['git','-C',bench,'rev-parse','HEAD'],text=True).strip()!=REV:
        raise Failure('本机 Benchmark 提交与冻结评测版本不一致')
    export=json.loads((rt/'policy/pi05-export/export.json').read_text())
    if export.get('checkpoint_sha256')!='f44b61d174e600c137e8966d5d494d49c4010ccd13263ce3ca100a1c472bf52b':
        raise Failure('请使用已验证的官方 Apartment π0.5 导出')
    return bench,rt


# Executed under the supplied account. No sudo or system package changes.
PREFLIGHT = r"""
import json, os, pathlib, platform, re, shutil, subprocess, sys
def fail(msg):
    print(json.dumps({'error':msg}))
    sys.exit(1)
if sys.version_info < (3,10) or platform.system()!='Linux' or platform.machine()!='x86_64':
    fail('需要 Linux x86_64 和 Python 3.10+')
missing=[x for x in ('git','rsync','tmux','nvidia-smi') if not shutil.which(x)]
if missing: fail('目标机缺少 '+', '.join(missing))
if subprocess.run(['nvidia-smi','-L'],capture_output=True,timeout=15).returncode:
    fail('目标机 NVIDIA 驱动不可用')
if not any(pathlib.Path(x,'nvidia_icd.json').is_file() for x in ['/etc/vulkan/icd.d','/usr/share/vulkan/icd.d']):
    fail('未找到 NVIDIA Vulkan ICD')
parent=pathlib.Path(sys.argv[1] or pathlib.Path.home()).resolve()
if not re.fullmatch(r'/[a-zA-Z0-9_./-]{0,560}',str(parent)): fail('目标路径不支持，请指定普通绝对路径')
base=parent/'HumanoidDojo-Managed'
marker=base/'.dojo-managed'
if base.is_symlink() or (base.exists() and (not marker.is_file() or marker.read_text()!=sys.argv[2])):
    fail('目标目录已存在且不属于本次部署，请换一个父目录')
parent.mkdir(parents=True,exist_ok=True)
if not base.exists():
    if shutil.disk_usage(parent).free<55*1024**3: fail('目标磁盘可用空间不足 55 GiB')
    base.mkdir(mode=0o700)
    marker.write_text(sys.argv[2])
if (base/'results/.dojo-evaluations').exists():
    fail('此目录已有评测历史，请使用“添加主机”接入或更换安装父目录，避免覆盖运行环境')
for name in ('benchmark','benchmark/envs','runtime','runtime/policy','runtime/policy/pi05-export','results'):
    path=base/name
    if path.is_symlink(): fail('部署目录不能是软链接')
    path.mkdir(exist_ok=True)
print(json.dumps({'base':str(base)}))
"""
ADD_KEY = r"""
import os,pathlib,sys
d=pathlib.Path.home()/'.ssh'
d.mkdir(mode=0o700,exist_ok=True)
p=d/'authorized_keys'
key='restrict '+sys.argv[1]
with os.fdopen(os.open(p,os.O_RDWR|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600),'a+') as f:
    f.seek(0)
    if not any(line.strip()==key for line in f): f.write('\n'+key+'\n')
print('{}')
"""


def invoke(ssh,script,*args):
    with ssh.open_session(timeout=12) as channel:
        channel.settimeout(35)
        channel.exec_command(shlex.join(['python3','-I','-B','-c',script,*args]))
        out = channel.makefile('rb').read(8192)
        try:
            result = json.loads(out.decode().splitlines()[-1])
        except (ValueError, IndexError):
            raise Failure('远程命令失败，请检查 Python 3、目录写权限及 SSH 登录环境') from None
        if channel.recv_exit_status()!=0 or 'error' in result:
            raise Failure(str(result.get('error','请检查目标目录和当前账号权限'))[:240])
        return result


def provision(ssh,key,info,alias):
    directory = Path.home()/'.ssh'/'dojo-managed'/alias
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    private = directory/'identity'
    if not private.exists():
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-C',alias,'-f',private],
                       check=True,stdin=subprocess.DEVNULL,timeout=15)
    pub = (directory/'identity.pub').read_text().strip()
    if not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/=]+ '+alias,pub):
        raise Failure('专用 SSH 公钥格式不匹配')
    known=directory/'known_hosts'
    known.write_text(f'{alias} {key.get_name()} {key.get_base64()}\n')
    config=directory/'config'
    config.write_text(f"""Host {alias}
    HostName {info['ip']}
    Port {info['port']}
    User {info['username']}
    HostKeyAlias {alias}
    UserKnownHostsFile "{known}"
    GlobalKnownHostsFile /dev/null
    IdentityFile "{private}"
    IdentitiesOnly yes
    BatchMode yes
    StrictHostKeyChecking yes
    ClearAllForwardings yes
    ConnectTimeout 12
    ServerAliveInterval 20
    ServerAliveCountMax 4
""")
    config.chmod(0o600)
    invoke(ssh,ADD_KEY,pub)
    return config


def deploy(info,secret,report):
    bench,rt=template()
    user=info['username']
    alias='dojo-auto-'+hashlib.sha256(json.dumps([info[k] for k in ('ip','port','username','fingerprint')]).encode()).hexdigest()[:24]
    report('登录','验证主机指纹与 SSH 登录')
    with connect(info['ip'],info['port']) as (ssh,key,pin):
        if pin!=info['fingerprint']:
            raise Failure('SSH 指纹已变更，未发送密码。请重新核实主机身份')
        ssh.auth_password(user,secret.pop(),fallback=False)
        if not ssh.is_authenticated():
            raise Failure('该账号需要额外认证，请检查 SSH 登录策略')
        report('预检','检查目标机 GPU、磁盘、运行工具和目录权限')
        base=invoke(ssh,PREFLIGHT,info['root'],alias)['base']
        if not re.fullmatch(PATH,base) or '..' in base.split('/') or not base.endswith('/HumanoidDojo-Managed'):
            raise Failure('目标机返回的安装路径无效')
        report('免密配置','安装本工作台的专用公钥并验证无交互连接')
        cfg=provision(ssh,key,info,alias)
    transport=['ssh','-F',str(cfg),'-T']
    def remote(*argv,timeout=60):
        return subprocess.run([*transport,'--',alias,shlex.join(argv)],capture_output=True,timeout=timeout)
    if remote('true').returncode:
        raise Failure('专用公钥登录失败，请检查目标机 authorized_keys 权限及公钥认证策略')
    def sync(src,dest,*options):
        cmd=['rsync','-a','--no-owner','--no-group','--partial','--timeout=240','--safe-links',
             '--exclude=__pycache__/','--exclude=*.pyc','-e',shlex.join(transport),*options,
             '--',str(src),alias+':'+base+'/'+dest]
        code=sync_progress(cmd,report.metrics)
        if code:
            raise Failure(f'文件同步失败（rsync {code}），请检查磁盘、权限和网络。使用相同目录可重试')
    report('基准代码','安装目录 '+base+'，复制固定版本 Benchmark')
    with tempfile.TemporaryDirectory(prefix='dojo-reference-') as tmp:
        clone=Path(tmp)/'benchmark'
        subprocess.run(['git','clone','--quiet','--no-hardlinks',bench,clone],check=True,timeout=180)
        subprocess.run(['git','-C',clone,'remote','remove','origin'],check=True,timeout=15)
        sync(str(clone)+'/', 'benchmark/')
    for env in ENVIRONMENTS:
        report('环境同步','同步 '+env+' 运行环境')
        sync(str(bench/'envs'/env)+'/', 'benchmark/envs/'+env+'/','--exclude=/lib/python*/site-packages/isaacsim/kit/logs/',
             '--exclude=/lib/python*/site-packages/isaacsim/kit/cache/')
    for asset in ['rtx-eval.json','full40','xr1-runtime','policy/paligemma_tokenizer.model',
                  'policy/pi05-export/model.json','policy/pi05-export/export.json','policy/pi05-export/checkpoint']:
        report('资源同步','同步 '+asset)
        src=rt/asset
        if src.is_dir():
            sync(str(src.resolve())+'/', 'runtime/'+asset+'/')
        else:
            sync(src, 'runtime/'+asset)
    report('资源同步','同步部署验证脚本')
    sync(ROOT/'setup_remote.py','setup_remote.py')
    report('验证','重定位路径、核验依赖和权重，执行 H01–H10 dry-run')
    outcome={}
    def verification(line):
        try:
            row=json.loads(line)
        except (ValueError,UnicodeError):
            return
        if isinstance(row,dict):
            if type(row.get('verified')) is int:
                report.metrics(percent=min(99,round(row['verified']*100/8,1)))
            elif 'icd' in row or 'error' in row:
                outcome.update(row)
    command=shlex.join(['python3','-I','-B',base+'/setup_remote.py',base,str(bench),str(rt)])
    code=stream([*transport,'--',alias,command],verification,3600)
    if code or not outcome.get('icd'):
        raise Failure(str(outcome.get('error','H01 预检失败'))[:350])
    export=base+'/runtime/policy/pi05-export/'
    host=info['host']
    return dict(id=host,ssh=alias,root=base+'/results',benchmark=base+'/benchmark',
                renderer_host=host,inference_host=host,
                evaluation=dict(config=base+'/runtime/rtx-eval.json',vulkan_icd=outcome['icd'],
                                models={'pi05':dict(checkpoint=export+'checkpoint',model_config=export+'model.json')}))


class SetupManager:
    def __init__(self,hosts,history=None):
        self.hosts=hosts
        self.lock=threading.RLock()
        self.jobs={}
        self.history=history
        if history and history.is_file():
            try:
                last=json.loads(history.read_text())
                if last.get('status') in ('success','error') and re.fullmatch('[a-f0-9]{32}',last['id']):
                    if 'steps' not in last and last['status']=='success':
                        last['steps']=plan()
                        for step in last['steps']:
                            step.update(status='success',percent=100)
                    self.jobs[last['id']]=last
            except (OSError,ValueError,KeyError,TypeError,AttributeError):
                pass

    def archive(self,identifier):
        if not self.history:
            return
        try:
            with tempfile.NamedTemporaryFile('w',dir=self.history.parent,delete=False) as f:
                json.dump(self.get(identifier),f,ensure_ascii=False)
            os.replace(f.name,self.history)
        except OSError:
            pass  # A history write failure must never change a deployment verdict.

    def get(self,identifier):
        with self.lock:
            if identifier not in self.jobs:
                raise LookupError('配置任务不存在或工作台已重启')
            job=copy.deepcopy(self.jobs[identifier])
            now=time.monotonic()
            started=job.pop('_start',now)
            sampled=job.pop('_sampled',now)
            for step in job.get('steps',[]):
                if step['status']=='running':
                    step['elapsed_seconds']=round(now-started,1)
                    if now-sampled>8:
                        step.update(speed_bps=None,eta_seconds=None)
            return job

    def latest(self):
        with self.lock:
            return self.get(next(reversed(self.jobs))) if self.jobs else {}

    def start(self,data):
        info=params(data)
        secret=[data.pop('password')]
        with self.lock,self.hosts.pulls.lock:
            if info['host'] in self.hosts.pulls.sources:
                raise ValueError('主机标识已存在，不会覆盖现有主机')
            if any(j['status']=='running' for j in self.jobs.values()):
                raise ValueError('已有配置任务执行中，请等待完成')
            identifier=uuid.uuid4().hex
            if len(self.jobs)>=64:
                self.jobs.pop(next(iter(self.jobs)))
            self.jobs[identifier]=dict(id=identifier,host=info['host'],status='running',stage='本机检查',
                                       message='核对本机评测模板',logs=[],steps=plan())
            update_stage(self.jobs[identifier],0,'running',time.monotonic())
            threading.Thread(target=self.run,args=(identifier,info,secret),daemon=True).start()
            return self.get(identifier)

    def run(self,identifier,info,secret):
        index=0
        def metrics(**values):
            with self.lock:
                job=self.jobs[identifier]
                job['steps'][index].update(values)
                job['_sampled']=time.monotonic()

        def report(stage,message,status='running'):
            nonlocal index
            with self.lock:
                job=self.jobs[identifier]
                now=time.monotonic()
                update_stage(job,index,'error' if status=='error' else 'success',now)
                if status=='running':
                    index+=1
                    update_stage(job,index,'running',now)
                job.update(stage=stage,message=message,status=status)
                job['logs'].append(stage+' · '+message)
                if status!='running':
                    self.archive(identifier)
        report.metrics=metrics
        try:
            source=deploy(info,secret,report)
            report('注册','保存主机与 π0.5 模型配置')
            self.hosts.add(source)
            report('完成','H01–H10 配置预检通过，主机已添加。尚未运行完整仿真。','success')
        except Failure as exc:
            report(self.get(identifier)['stage'],str(exc),'error')
        except subprocess.TimeoutExpired:
            report(self.get(identifier)['stage'],'操作超时，请检查网络或主机负载后重试','error')
        except Exception:
            report(self.get(identifier)['stage'],'配置失败，请检查部署模板、权限、磁盘或主机标识冲突','error')
        finally:
            secret.clear()
