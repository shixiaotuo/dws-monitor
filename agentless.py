"""Controller-side host inventory and one-shot OpenSSH transport."""
import json
import math
import os
import stat
from functools import partial
import re
import subprocess
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

SOURCE = Path(__file__).with_name('linux_sample.py').read_bytes()
COMMAND = 'python3 -I -B -S -'
ALIAS = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,252}')
NODE = re.compile(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,254}')


class RemoteError(Exception):
    """Only constant user-safe messages. Do not expose stderr or banners."""


def _path(value):
    return (isinstance(value, str) and value.startswith('/') and not value.startswith('//')
            and len(value) <= 4096 and value.isprintable() and '..' not in PurePosixPath(value).parts)


def validate(hosts):
    if not isinstance(hosts, dict) or not hosts:
        raise ValueError('主机清单为空或格式错误')
    if len({alias.lower() for alias in hosts if isinstance(alias,str)}) != len(hosts):
        raise ValueError('主机清单含重复地址或无效名称')
    known = set()
    for alias, host in hosts.items():
        if not isinstance(alias,str) or not ALIAS.fullmatch(alias):
            raise ValueError('请使用 SSH 别名、主机名或 IPv4 地址')
        if not isinstance(host, dict) or set(host) != {'instances', 'disk_paths'}:
            raise ValueError('每台主机须包含 instances 和 disk_paths')
        dirs, nodes = host['disk_paths'], host['instances']
        if not isinstance(dirs, list) or not all(_path(p) for p in dirs):
            raise ValueError('磁盘路径应为 Linux 绝对路径')
        if not isinstance(nodes, dict):
            raise ValueError('instances 应为对象')
        # 主备切换可能迁出某台机器的最后一个 DN。保留其 SSH 地址以便回切。
        for node, path in nodes.items():
            if not NODE.fullmatch(node) or node in known:
                raise ValueError('实例名称不合法或跨主机重复')
            if not _path(path) or PurePosixPath(path).name != 'postmaster.pid':
                raise ValueError('请填写 postmaster.pid 的绝对路径')
            known.add(node)
        if len(set(nodes.values())) != len(nodes):
            raise ValueError('同一主机不同实例不能共用 PID 文件')
    if not any(spec['instances'] or spec['disk_paths'] for spec in hosts.values()):
        raise ValueError('清单至少需要一个实例或磁盘路径')
    return hosts


def discover(rows):
    hosts = {}
    for row in rows:
        path = row['datapath']
        if not _path(path):
            raise ValueError('节点数据目录无效，请手工核实')
        spec = hosts.setdefault(row['host'], dict(instances={}, disk_paths=[]))
        name = row['node']
        if name in spec['instances']:
            raise ValueError('节点视图含重复实例，请核实主备映射')
        spec['instances'][name] = str(PurePosixPath(path)/'postmaster.pid')
        if path not in spec['disk_paths']:
            spec['disk_paths'].append(path)
    return validate(hosts)


def _unique(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError('主机清单有重复键')
        obj[k] = v
    return obj


def read_hosts(path):
    return validate(json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=_unique))


def program(host, request):
    # JSON data is a Python string literal, not shell syntax or executable source.
    raw = json.dumps([host, request], ensure_ascii=True, separators=(',', ':'))
    line = 'print(json.dumps(sample(*json.loads(%r)), allow_nan=False))' % raw
    return SOURCE + b'\n' + line.encode('ascii') + b'\n'


def _validate_response(data, spec, request):
    if data['protocol'] != 1 or set(data['instances']) != set(spec['instances']):
        raise ValueError()
    if not isinstance(data['instances'],dict) or any(
            x is not None and (type(x) is not int or x <= 0) for x in data['instances'].values()):
        raise ValueError()
    if not isinstance(data['host'], str) or not data['host']:
        raise ValueError()
    if any(type(data[k]) is not int or data[k]<0 for k in ('errors','missing','denied')):
        raise ValueError()
    if [d['path'] for d in data['disks']] != spec['disk_paths']:
        raise ValueError()
    for d in data['disks']:
        if d['host'] != data['host'] or ('error' in d and not d['error']):
            raise ValueError()
        if 'error' not in d and not (0 <= d['pct'] <= 100 and 0 <= d['free'] <= d['total']):
            raise ValueError()
    reasons=data.get('reasons',{})
    if not isinstance(reasons,dict) or any(n not in spec['instances'] or code not in REASONS
                                          for n,code in reasons.items()):
        raise ValueError()
    for n,expected in spec.get('checks',{}).items():
        if data['instances'][n] not in (None,expected[0]):
            raise ValueError()
    wanted = {(n,t) for n, tids in request.items() for t in tids}
    for node, tid, start, stamp, cpu, read, write in data['tasks']:
        if ((node,tid) not in wanted or not data['instances'][node] or
                not isinstance(start,str) or not start.isdigit() or
                not all(math.isfinite(n) and n >= 0 for n in (stamp,cpu,read,write))):
            raise ValueError()
        wanted.remove((node,tid))


def known_path(value):
    """OpenSSH interprets the -o value as config syntax. Allow one literal path only."""
    if not isinstance(value, str):
        raise ValueError('ssh_known_hosts_file 必须是字符串')
    if not value:
        return ''
    path = os.path.expanduser(value) if value.startswith('~/') else value
    if (not os.path.isabs(path) or not re.fullmatch(r'[\w./-]+',path)
            or path.startswith('//') or '..' in PurePosixPath(path).parts
            or path == '/dev/null' or path.endswith('/')):
        raise ValueError('ssh_known_hosts_file 须为普通文件绝对路径或 ~/ 路径，不能含空格或特殊字符')
    return path


def check_keyfile(path, create=False):
    if not path:
        raise ValueError('请先配置 ssh_known_hosts_file，例如 ~/.ssh/dws_known_hosts')
    p = Path(path)
    if create and not p.exists():
        p.parent.mkdir(mode=0o700, exist_ok=True)
        with p.open('xb'):
            pass
    if p.is_symlink() or not p.is_file():
        raise ValueError('指定的主机密钥文件缺失或不是普通文件，请检查路径或先执行 init-ssh')
    info = p.stat()
    if os.name == 'posix' and (info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
                              or info.st_uid not in (0,os.geteuid())):
        raise ValueError('主机密钥文件须由当前用户或 root 持有，且组和其他用户不可写')
    if not os.access(p,os.R_OK | (os.W_OK if create else 0)):
        raise ValueError('无法访问主机密钥文件，请检查运行用户及文件权限')


def ssh_command(alias, known_hosts='', enroll=False):
    if not ALIAS.fullmatch(alias):
        raise RemoteError('SSH 地址无效')
    cmd = ['ssh','-T','-oClearAllForwardings=yes','-oForwardAgent=no','-oForwardX11=no',
           '-oConnectTimeout=4','-oConnectionAttempts=1']
    if known_hosts:
        cmd += ['-oUserKnownHostsFile='+known_path(known_hosts),'-oUpdateHostKeys=no',
                '-oControlPath=none','-oVerifyHostKeyDNS=no']
    if enroll:
        if not known_hosts:
            raise ValueError('登记主机密钥须指定专用文件')
        # 仅人工初始化使用 ask，保留终端提示。禁止输入远端账号密码。
        return cmd + ['-oBatchMode=no','-oStrictHostKeyChecking=ask',
                      '-oPreferredAuthentications=publickey','-oPasswordAuthentication=no',
                      '-oKbdInteractiveAuthentication=no',alias,'hostname']
    return cmd + ['-oBatchMode=yes','-oStrictHostKeyChecking=yes',alias,COMMAND]


def enroll_hosts(hosts, local_host, path):
    # 不在后台服务中自动登记，不修改现有密钥，不向远端下发采集代码。
    if not sys.stdin.isatty():
        raise ValueError('init-ssh 需要交互终端，请逐台核对指纹')
    targets = [alias for alias in hosts if alias != local_host]
    if not targets:
        print('清单仅含本机，无需 SSH 登记')
        return 0
    check_keyfile(path,create=True)
    print('专用文件',path,'。请通过可信渠道核对每台主机的指纹，一致后再输入 yes。',flush=True)
    for alias in targets:
        print('正在核对',alias,flush=True)
        result = subprocess.run(ssh_command(alias,path,enroll=True))
        if result.returncode:
            print('已停止，请检查该主机指纹或认证。已登记的记录保留。',file=sys.stderr)
            return 1
    print('已完成 %d 台远端连接，请运行 check-hosts 严格复核。' % len(targets))
    return 0


def remote(alias, spec, request, timeout, known_hosts=''):
    cmd = ssh_command(alias, known_hosts)
    try:
        result = subprocess.run(cmd, input=program(spec, request), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RemoteError('SSH 执行超时') from None
    except OSError:
        raise RemoteError('监控机无法调用 ssh') from None
    if result.returncode:
        msg = result.stderr.lower()
        if b'host identification has changed' in msg or b'offending ' in msg:
            raise RemoteError('主机密钥发生变化，请先核实变更，禁止直接覆盖')
        if b'host key is known for' in msg or b'requested strict checking' in msg:
            raise RemoteError('未找到可信主机密钥，请核对 ssh_known_hosts_file 并执行 init-ssh')
        if b'host key verification failed' in msg:
            raise RemoteError('主机密钥校验失败，请人工核对 known_hosts')
        if b'permission denied' in msg:
            raise RemoteError('SSH 免密认证失败，请核对运行账号')
        if result.returncode == 255:
            raise RemoteError('SSH 连接失败，请检查主机名、网络及认证')
        raise RemoteError('远端 Python 执行失败，请检查 python3 与远程命令权限')
    return decode_sample(result.stdout, spec, request)


def local(alias, spec, request, timeout):
    # Use the same payload and isolate blocked filesystem reads from the controller.
    try:
        result = subprocess.run([sys.executable,'-I','-B','-S','-'],
                                input=program(spec, request), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RemoteError('本机采集超时') from None
    except OSError:
        raise RemoteError('本机无法启动 Python') from None
    if result.returncode:
        raise RemoteError('本机采集失败，请检查 Linux /proc 与 Python 环境')
    return decode_sample(result.stdout, spec, request)


def decode_sample(output, spec, request):
    try:
        data = json.loads(output, object_pairs_hook=_unique)
        _validate_response(data, spec, request)
        return data
    except (ValueError, KeyError, TypeError, OverflowError, AttributeError, RecursionError):
        raise RemoteError('返回格式异常，请检查标准输出与 Python 环境') from None


REASONS = {'PID_FILE':'PID 文件不可用','PID_INVALID':'PID 内容无效',
           'PID_DUPLICATE':'同机 PID 重复','PID_CHANGED':'与视图 PID 不符',
           'DN_IDENTITY':'DN 进程、目录或启动时间不符','TASK_PATH':'进程任务目录不可见',
           'DENIED':'文件或进程访问被拒绝'}


def collect(hosts, mapped, workers, timeout, runner=remote, local_host='', known_hosts='', checks=None):
    if known_hosts:
        runner = partial(runner,known_hosts=known_hosts)
    requests = defaultdict(list)
    for node, tid in mapped:
        requests[node].append(tid)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {}
        for alias, spec in hosts.items():
            req = {node:requests[node] for node in spec['instances'] if node in requests}
            target = local if alias == local_host else runner
            if checks:
                spec = dict(spec,checks={n:checks[n] for n in spec['instances'] if n in checks})
            jobs[alias] = pool.submit(target,alias,spec,req,timeout)
        for alias, job in jobs.items():
            try:
                data = job.result()
            except RemoteError as exc:
                yield alias, None, str(exc)
                continue
            except Exception:
                yield alias, None, '主机采集异常'
                continue
            issues = []
            failed = [node for node,pid in data['instances'].items() if not pid]
            if failed:
                issues.extend(node+' '+REASONS.get(data.get('reasons',{}).get(node),
                                                      'PID 文件或进程不可用') for node in failed)
            if data['denied']:
                issues.append('%d 个线程权限不足'%data['denied'])
            if data['missing']:
                issues.append('%d 个线程已退出或无法读取'%data['missing'])
            if any('error' in r for r in data['disks']):
                issues.append('磁盘路径不可用')
            yield alias, data, '，'.join(issues)


def status(alias, data, error, local_host=''):
    return dict(alias=alias, transport='本机' if alias == local_host else 'SSH',
                pids=data['instances'] if data else {}, host=data['host'] if data else None,
                instances=sum(bool(pid) for pid in data['instances'].values()) if data else None,
                tasks=len(data['tasks']) if data else None,
                disks=sum('error' not in d for d in data['disks']) if data else None,
                error=error)
