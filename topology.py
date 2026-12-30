"""仅核对清单内的 DN。运行时映射和可选候选文件都不改变原清单。"""
import copy
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import agentless


def configured(hosts):
    return {n: (alias, path) for alias,h in hosts.items()
            for n,path in h['instances'].items() if n.lower().startswith('dn_')}


def read_catalog(cfg, fetch, names):
    rows, capped = fetch(cfg, 'dn_map')
    if capped:
        raise ValueError('节点视图结果被截断')
    result = {}
    for row in rows:
        n = row['node']
        if n not in names:
            continue
        if n in result:
            raise ValueError(n+' 在视图中重复，请核对主备')
        if not (row['pid'].isdigit() and 0 < int(row['pid']) < 2**31
                and agentless._path(row['datapath']) and row['datapath'] != '/'
                and row['port'].isdigit() and 0 < int(row['port']) <= 65535):
            raise ValueError(n+' 的 PID、端口或数据目录无效')
        result[n] = (int(row['pid']),str(PurePosixPath(row['datapath'])),int(row['port']))
    missing = sorted(set(names)-set(result))
    if missing:
        raise ValueError('节点视图缺少 '+', '.join(missing[:8]))
    return result


def scan(cfg, alias, pids):
    # 发送去重的数字 PID。每台只调用一次，返回匹配 DN 的绝对目录及启动时钟。
    cmd = ([sys.executable,'-I','-B','-S','-'] if alias == cfg['local_host'] else
           agentless.ssh_command(alias,cfg['ssh_known_hosts_file']))
    src = agentless.SOURCE + b'\nprint(json.dumps(locate_dns(' + json.dumps(pids).encode('ascii') + b')))\n'
    try:
        r = subprocess.run(cmd, input=src, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=cfg['ssh_timeout'])
    except subprocess.TimeoutExpired:
        raise ValueError('定位超时') from None
    if r.returncode:
        if b'host key' in r.stderr.lower() or b'host identification' in r.stderr.lower():
            raise ValueError('SSH 主机密钥校验失败')
        raise ValueError('定位失败，请执行 check-hosts 检查认证和 Python 环境')
    try:
        rows = json.loads(r.stdout)
        records = {}
        if not isinstance(rows,list):
            raise ValueError()
        for pid,path,tick in rows:
            if (type(pid) is not int or pid not in pids or pid in records
                    or not agentless._path(path) or not isinstance(tick,str) or not tick.isdigit()):
                raise ValueError()
            records[pid] = (path,tick)
        return records
    except (ValueError,TypeError):
        raise ValueError('定位响应格式无效') from None


def resolve(cfg, db, probe):
    pids = sorted({row[0] for row in db.values()})
    found, failed = {}, {}
    with ThreadPoolExecutor(max_workers=cfg['ssh_workers']) as pool:
        jobs = {h:pool.submit(probe,cfg,h,pids) for h in cfg['hosts']}
        for alias,job in jobs.items():
            try:
                found[alias] = job.result()
            except (ValueError,OSError) as e:
                failed[alias] = str(e) if isinstance(e,ValueError) else '调用采集进程失败'
    bindings, issues = {}, {}
    for n,(pid,path,port) in db.items():
        matches = [(h,rows[pid][1]) for h,rows in found.items()
                   if pid in rows and rows[pid][0]==path]
        if len(matches)!=1:
            issues[n] = '进程与 -D 目录无匹配' if not matches else '多台匹配，拒绝猜测'
        else:
            alias,tick = matches[0]
            bindings[n] = (alias,pid,path,tick)
    return bindings,issues,failed


def remap(hosts, names, bindings):
    """先移除再分配，支持两台互换。只移动清单内等于实例目录的磁盘项。"""
    out = copy.deepcopy(hosts)
    moved = []
    for n,(old,pidfile) in names.items():
        del out[old]['instances'][n]
        if n not in bindings:
            continue
        new,_,directory,_ = bindings[n]
        newfile = str(PurePosixPath(directory)/'postmaster.pid')
        out[new]['instances'][n] = newfile
        if (old,pidfile)!=(new,newfile):
            moved.append(dict(node=n,old=old,new=new,previous=str(PurePosixPath(pidfile).parent),
                              directory=directory))
    for row in moved:
        old,new = row['old'],row['new']
        before,after = row['previous'],row['directory']
        if before in hosts[old]['disk_paths']:
            used = {str(PurePosixPath(p).parent) for p in out[old]['instances'].values()}
            if before not in used:
                out[old]['disk_paths'] = [p for p in out[old]['disk_paths'] if p!=before]
            if after not in out[new]['disk_paths']:
                out[new]['disk_paths'].append(after)
    for alias,spec in out.items():
        paths = list(spec['instances'].values())
        if len(set(paths))!=len(paths):
            raise ValueError(alias+' 的多个实例指向同一 PID 文件')
    return out,moved


class Router:
    def __init__(self, cfg, probe=scan):
        self.cfg = cfg
        self.names = configured(cfg.get('hosts',{}))
        self.db = self.bindings = None
        self.due = 0
        self.probe = probe

    def plan(self, fetch, now=None):
        cfg,names = self.cfg,self.names
        if not names:
            raise ValueError('清单中没有 dn_ 开头的实例')
        if now is None:
            now = time.monotonic()
        db = read_catalog(cfg,fetch,names)
        issues,failed = {},{}
        if now>=self.due or db!=self.db or self.bindings is None:
            bindings,issues,failed = resolve(cfg,db,self.probe)
            if read_catalog(cfg,fetch,names)!=db:
                self.due = 0
                raise ValueError('定位期间节点发生变化，拒绝使用旧映射')
            # 离线时不能建立新的全局唯一归属。只沿用上次完整核对过的、不变的进程。
            if failed:
                bindings = {n:b for n,b in bindings.items()
                            if self.db and self.db.get(n)==db[n] and self.bindings.get(n)==b}
                for n in names:
                    if n not in bindings:
                        issues.setdefault(n,'主机未全部响应，暂不确认新归属')
            if failed or issues:
                self.due = 0
            else:
                self.db,self.bindings = db,bindings
                self.due = now + cfg['dn_refresh_seconds']
        else:
            bindings = self.bindings
        out,moved = remap(cfg['hosts'],names,bindings)
        checks = {n:[b[1],b[3]] for n,b in bindings.items()}
        summary = dict(total=len(names),matched=len(checks),moves=moved,
                       issues=issues,failed=failed)
        return out,checks,summary,db

    def fallback(self):
        # 保留 CN 和磁盘；不把未确认的 DN 计入 Linux SQL 差分。
        self.due = 0
        return remap(self.cfg['hosts'],self.names,{})[0]


def repair(cfg, fetch, output, names=None, probe=scan):
    """手工修正。核对成功才生成新清单，不在生产服务中写回。"""
    router = Router(cfg,probe)
    if names:
        unknown = set(names)-set(router.names)
        if unknown:
            raise ValueError('未配置 DN '+', '.join(sorted(unknown)))
        router.names = {n:old for n,old in router.names.items() if n in names}
    out,checks,summary,db = router.plan(fetch)
    for n,reason in {**summary['failed'],**summary['issues']}.items():
        print(n,reason,file=sys.stderr)
    if summary['matched']!=summary['total'] or summary['failed']:
        raise ValueError('归属不完整，未生成候选文件')
    for move in summary['moves']:
        n = move['node']
        print('%s  %s -> %s  PID %d  视图端口 %d  %s' %
              (n,move['old'],move['new'],db[n][0],db[n][2],move['directory']))
    agentless.validate(out)
    total = 0
    for alias,data,error in agentless.collect(out,{},cfg['ssh_workers'],cfg['ssh_timeout'],
            local_host=cfg['local_host'],known_hosts=cfg['ssh_known_hosts_file'],checks=checks):
        if error or not data:
            raise ValueError('候选清单预检失败 '+alias+' '+error)
        for n,pid in data['instances'].items():
            if n in checks and checks[n][0]!=pid:
                raise ValueError(n+' 预检期间 PID 改变')
        total += len(data['instances'])
    if db!=read_catalog(cfg,fetch,router.names):
        raise ValueError('预检期间节点变化，请重试')
    print('预检通过，%d 台，%d 个实例，核对 %d 个 DN，调整 %d 个' %
          (len(out),total,len(checks),len(summary['moves'])))
    path = Path(output)
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    if path.exists():
        if not path.is_symlink() and agentless.read_hosts(path)==out:
            print('已有相同清单',path)
            return 0
        raise ValueError('输出文件已存在且内容不同，请用 --output 指定新路径')
    with path.open('x',encoding='utf-8') as f:
        json.dump(out,f,indent=2,ensure_ascii=False)
        f.write('\n')
    print('候选清单已生成',path,'。未修改原配置。')
    return 0
