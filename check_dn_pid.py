"""DWS 观测台 1.3.1 单机 PID 只读诊断。放到 monitor.py 同目录。

python3 -B check_dn_pid.py dn_6001_6002 [--config config.json] [--compare]
不改 PID、配置或数据库。默认仅检查目标实例所在主机。--compare 额外读取 CN 节点视图。
"""
import sys
sys.dont_write_bytecode = True
import argparse
import json
import subprocess

# 通过既有的 SSH 标准输入通道运行，只传本机的实例映射与磁盘路径。
PROBE = r'''
import json, os, socket, stat

def inspect_host(spec, proc='/proc'):
    result = dict(host=socket.gethostname(), nodes=[], disks=[])
    seen = {}
    for node, path in spec['instances'].items():
        row = dict(node=node, path=path)
        result['nodes'].append(row)
        stage = 'PID_FILE'
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                row['status'] = 'PID_NOT_REGULAR'
                continue
            with open(path, 'rb') as f:
                pid = int(f.readline(32))
            row['pid'] = pid
            if pid <= 0:
                row['status'] = 'PID_NONPOSITIVE'
                continue
            if pid in seen:
                row.update(status='PID_DUPLICATE', same_as=seen[pid])
                continue
            stage = 'PROC_TASK'
            base = os.path.join(proc, str(pid))
            if not stat.S_ISDIR(os.stat(os.path.join(base,'task')).st_mode):
                raise NotADirectoryError()
            seen[pid] = node
            # 只摘取进程名、数据目录，不输出完整命令行。
            try:
                with open(os.path.join(base,'comm'),'rb') as f:
                    row['comm'] = f.readline(128).strip().decode('utf8','replace')
                with open(os.path.join(base,'cmdline'),'rb') as f:
                    args = f.read(16384).split(b'\0')
                if b'-D' in args:
                    actual = os.fsdecode(args[args.index(b'-D')+1])
                    if os.path.isabs(actual):
                        row['process_data_dir'] = actual
                        row['dir_matches'] = os.path.realpath(actual) == os.path.realpath(os.path.dirname(path))
            except (OSError,IndexError):
                pass
            stage = 'THREAD_IO'
            with open(os.path.join(base,'task',str(pid),'io'),'rb') as f:
                f.read(1)
            row['status'] = 'DIR_MISMATCH' if row.get('dir_matches') is False else 'OK'
        except ValueError:
            row['status'] = 'PID_INVALID'
        except OSError as e:
            row.update(status=stage+'_'+type(e).__name__, errno=e.errno)
    for path in spec['disk_paths']:
        try:
            os.statvfs(path)
        except OSError as e:
            result['disks'].append(dict(path=path, error=type(e).__name__, errno=e.errno))
    return result
'''


def main():
    import agentless
    import monitor
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('node')
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--compare', action='store_true', help='额外只读查询 pgxc_node_env')
    args = parser.parse_args()
    c = monitor.config(args.config)
    hosts = monitor.load_inventory(c, args.config, None)
    alias = next((a for a, spec in hosts.items() if args.node in spec['instances']), None)
    if alias is None:
        parser.error('主机清单中无此实例，请核对实例名')
    spec = hosts[alias]
    print('清单主机',alias,'  目标',args.node,'  PID 文件',spec['instances'][args.node],flush=True)
    # 不根据数据库查询结果自动连接未知地址。
    if alias == c['local_host']:
        cmd = [sys.executable,'-I','-B','-S','-']
    else:
        path = c['ssh_known_hosts_file']
        if path:
            agentless.check_keyfile(path)
        cmd = agentless.ssh_command(alias,path)
    body = PROBE + '\nprint(json.dumps(inspect_host(json.loads(%r))))\n' % json.dumps(spec,ensure_ascii=True)
    run = subprocess.run(cmd,input=body.encode('utf-8'),stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE,timeout=c['ssh_timeout'])
    if run.returncode:
        print('采集进程返回',run.returncode,'，请使用 check-hosts 复核 SSH 及 Python 环境')
        return 2
    data = json.loads(run.stdout)
    if {r['node'] for r in data['nodes']} != set(spec['instances']):
        raise ValueError('返回实例与清单不符')
    print('实际主机',json.dumps(data['host'],ensure_ascii=False))
    for row in data['nodes']:
        print('>>' if row['node']==args.node else '  ',json.dumps(row,ensure_ascii=False))
    for disk in data['disks']:
        print('路径异常',json.dumps(disk,ensure_ascii=False))
    if args.compare:
        import collector
        try:
            rows,capped = collector.fetch(c,'inventory')
        except Exception as exc:
            print('CN 节点视图查询失败',collector.problem(exc))
            return 2
        matches = [r for r in rows if r['node']==args.node]
        print('CN 视图结果（仅供核对，localhost 指向需单独确认）',json.dumps(matches,ensure_ascii=False))
        if capped or len(matches)!=1:
            print('视图结果被截断或未唯一匹配，请核对主备、权限和节点清单')
            return 1
    return int(bool(data['disks']) or any(r['status']!='OK' for r in data['nodes']))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except subprocess.TimeoutExpired:
        sys.exit('诊断超时，请检查网络和磁盘路径')
    except (ValueError,OSError,KeyError,TypeError) as exc:
        sys.exit('诊断失败，请检查配置、路径及返回格式。%s' % exc)
