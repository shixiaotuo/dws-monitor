"""Read-only Linux sampler, delivered over stdin. No local application imports."""
import json
import os
import shutil
import socket
import time
from pathlib import Path


def sample(cfg, request, proc=Path('/proc')):
    host = socket.gethostname()
    result = dict(protocol=1, host=host, disks=[], tasks=[], errors=0,
                  instances={}, missing=0, denied=0)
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
        try:
            with open(pid_file, 'rb') as f:
                pid = int(f.readline(32))
            if pid <= 0 or pid in seen:
                raise ValueError()
            base = proc / str(pid) / 'task'
            if not base.is_dir():
                raise FileNotFoundError()
            seen.add(pid)
            result['instances'][node] = pid
        except (OSError, ValueError):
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
