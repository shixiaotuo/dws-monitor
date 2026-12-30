"""Read-only Linux sampler, delivered over stdin. No local application imports."""
import json
import os
import shutil
import socket
import time
from pathlib import Path


def dn_identity(pid,proc):
    # 同一 PID 在不同机器上可能对应不同进程。确认 DN 身份、目录和启动时钟。
    root = proc/str(pid)
    def tick():
        return (root/'stat').read_bytes().rsplit(b')',1)[1].split()[19].decode('ascii')
    before = tick()
    with (root/'cmdline').open('rb') as f:
        args = f.read(65536).split(b'\0')
    if (os.path.basename(args[0])!=b'gaussdb' or b'--datanode' not in args
            or b'-D' not in args):
        raise ValueError()
    directory = os.fsdecode(args[args.index(b'-D')+1])
    if not os.path.isabs(directory) or before!=tick():
        raise ValueError()
    return os.path.normpath(directory),before


def locate_dns(pids,proc=Path('/proc')):
    rows = []
    for pid in pids:
        try:
            path,start = dn_identity(pid,proc)
            rows.append([pid,path,start])
        except (FileNotFoundError,ProcessLookupError,ValueError,IndexError):
            continue
        except PermissionError:
            # 别的主机可能有相同 PID 的无关进程，其命令行可能不可读。
            continue
    return rows


def sample(cfg, request, proc=Path('/proc')):
    host = socket.gethostname()
    result = dict(protocol=1, host=host, disks=[], tasks=[], errors=0,
                  instances={}, reasons={}, missing=0, denied=0)
    for path in cfg['disk_paths']:
        try:
            total, used, free = shutil.disk_usage(path)
            disk = dict(host=host, path=path, total=total, free=free,
                        pct=round(100*used/total, 1))
        except (OSError, ZeroDivisionError):
            disk = dict(host=host, path=path, error='path unavailable')
            result['errors'] += 1
        result['disks'].append(disk)
    hz = os.sysconf('SC_CLK_TCK')
    seen = set()
    for node, pid_file in cfg['instances'].items():
        reason = 'PID_FILE'
        try:
            with open(pid_file, 'rb') as f:
                reason = 'PID_INVALID'
                pid = int(f.readline(32))
            if pid <= 0:
                raise ValueError()
            if pid in seen:
                reason = 'PID_DUPLICATE'
                raise ValueError()
            expected = cfg.get('checks',{}).get(node)
            if expected:
                reason = 'PID_CHANGED'
                if pid != expected[0]:
                    raise ValueError()
                reason = 'DN_IDENTITY'
                actual,start = dn_identity(pid,proc)
                if actual != str(Path(pid_file).parent) or start != expected[1]:
                    raise ValueError()
            reason = 'TASK_PATH'
            base = proc / str(pid) / 'task'
            if not base.is_dir():
                raise FileNotFoundError()
            seen.add(pid)
            result['instances'][node] = pid
        except (OSError, ValueError, IndexError) as exc:
            result['reasons'][node] = 'DENIED' if isinstance(exc,PermissionError) else reason
            result['instances'][node] = None
            result['errors'] += 1
            continue
        if not request.get(node):
            # Check /proc access even when there is no live SQL to sample.
            try:
                with (base/str(pid)/'io').open('rb') as io_file:
                    io_file.read(1)
            except PermissionError:
                result['denied'] += 1
                result['errors'] += 1
            except OSError:
                result['missing'] += 1
                result['errors'] += 1
        for tid in set(request.get(node, [])):
            if type(tid) is not int or tid <= 0:
                continue
            try:
                root = base / str(tid)
                # Read the thread start tick twice to reject a recycled TID.
                stat = (root/'stat').read_bytes().rsplit(b')', 1)[1].split()
                io = dict(line.split(b': ') for line in (root/'io').read_bytes().splitlines())
                check = (root/'stat').read_bytes().rsplit(b')', 1)[1].split()
                if stat[19] != check[19]:
                    raise ValueError()
                cpu = (int(stat[11])+int(stat[12]))/hz
                result['tasks'].append([node, tid, stat[19].decode('ascii'), time.monotonic(),
                                        cpu, int(io[b'read_bytes']), int(io[b'write_bytes'])])
            except PermissionError:
                result['denied'] += 1
                result['errors'] += 1
            except (OSError, ValueError, IndexError, KeyError):
                result['missing'] += 1
                result['errors'] += 1
    return result
