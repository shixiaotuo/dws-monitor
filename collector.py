"""Only fixed SELECT statements are sent to a CN. Never interpolate web input."""
import os
import re
import shutil
import socket
import subprocess
import time
from collections import defaultdict
import agentless
import topology
from agentless import remote
from pathlib import Path

# Each entry has a stable column order. Keep large IDs as strings for JS.
VIEWS = {
    'dn_map': (
        'node pid datapath port',
        'SELECT node_name,process,datapath,port FROM pg_catalog.pgxc_node_env ORDER BY node_name'),
    'inventory': (
        'node host datapath',
        'SELECT node_name,host,datapath FROM pg_catalog.pgxc_node_env ORDER BY host,node_name'),
    'check': ('flag', "SELECT current_setting('transaction_read_only')"),
    'active': (
        'node db pid user app qid started seconds waiting sql',
        """SELECT coorname,datname,pid,usename,application_name,query_id,query_start,
           floor(extract(epoch FROM (now()-query_start))),waiting,substr(query,1,2048)
           FROM pg_catalog.pgxc_stat_activity
           WHERE state='active' AND coalesce(application_name,'') <> 'dws_observer'
           AND coalesce(query,'') NOT LIKE '/*dws_observer*/%'
           ORDER BY query_start"""),
    'visibility': (
        'hidden',
        """SELECT count(*) FROM pg_catalog.pgxc_stat_activity
           WHERE state IS NULL AND usename IS NOT NULL"""),
    'wlm': (
        'node db pid user qid started cpu_ms sql',
        """SELECT nodename,dbname,pid,username,queryid,start_time,total_cpu_time,substr(query,1,2048)
           FROM pg_catalog.pgxc_wlm_session_statistics
           WHERE coalesce(application_name,'') <> 'dws_observer'
           ORDER BY total_cpu_time DESC NULLS LAST"""),
    'detail': (
        'node pid blocker mode kind object qid sql',
        """SELECT node_name,pid,wait_for_pid,mode,lock_type,relation,query_id,substr(query,1,2048)
           FROM pg_catalog.pgxc_lockwait_detail"""),
    'conflicts': (
        'node kind db schema rel part page tuple xid pid mode granted qid sql',
        """SELECT nodename,locktype,dbname,nspname,relname,partname,page,tuple,transactionid,
           pid,mode,granted,queryid,substr(query,1,2048) FROM pg_catalog.pgxc_lock_conflicts"""),
    'threads': (
        'node db qid tid lwtid status event',
        """SELECT node_name,db_name,query_id,tid,lwtid,wait_status,wait_event
           FROM pg_catalog.pgxc_thread_wait_status WHERE query_id <> 0 AND lwtid > 0
           ORDER BY CASE WHEN lower(wait_status) LIKE 'wait io%' THEN 0 ELSE 1 END,query_id"""),
    'skew': (
        'schema table bytes ratio max_ratio',
        """SELECT schemaname,tablename,totalsize,skewratio,maxratio
           FROM pg_catalog.pgxc_get_table_skewness WHERE totalsize >= {min_bytes}
           AND skewratio IS NOT NULL ORDER BY skewratio DESC""")
}


def decode(data, names):
    # -z and -0 both use NUL. SQL text can contain newlines and pipes but no NUL.
    if not data:
        return []
    fields = data.split(b'\0')
    if fields[-1] != b'' or (len(fields)-1) % len(names):
        raise ValueError('unexpected gsql delimiters')
    vals = [x.decode('utf8') for x in fields[:-1]]
    return [dict(zip(names, vals[i:i+len(names)])) for i in range(0, len(vals), len(names))]


class FetchError(Exception):
    pass


def fetch(cfg, key):
    cols, stmt = VIEWS[key]
    cap = cfg['limit'] * (10 if key == 'threads' else 1)
    if key in ('inventory','dn_map'):
        cap = 10000
    timeout = cfg['timeout']
    sql = ("/*dws_observer*/ SET application_name='dws_observer'; "
           "SET search_path=pg_catalog; SET statement_timeout=%d; "
           "START TRANSACTION READ ONLY; " % (timeout*1000))
    # This connection is disposable and closes with an implicit rollback.
    sql += stmt.format(min_bytes=cfg['min_table_mb']*1048576) + ' LIMIT %d;' % (cap+1)
    cmd = [cfg['gsql'], '-X', '-q', '-A', '-t', '-z', '-0', '-h', cfg['host'],
           '-p', str(cfg['port']), '-U', cfg['user'], '-d', cfg['database'], '-c', sql]
    env = dict(os.environ, PGCLIENTENCODING='UTF8', PGAPPNAME='dws_observer')
    opts = {'stdin': subprocess.DEVNULL}
    if cfg['password_file']:
        path = Path(cfg['password_file'])
        if os.name == 'posix' and path.stat().st_mode & 0o077:
            raise FetchError('数据库口令文件权限应为 600')
        value = path.read_bytes().rstrip(b'\r\n')
        if not value or b'\n' in value or b'\r' in value or len(value) > 999:
            raise FetchError('口令文件须为单行')
        # -c supplies all SQL. The pipe is only for gsql's password prompt.
        opts = {'input': value+b'\n'}
    result = subprocess.run(cmd, stdout=subprocess.PIPE, start_new_session=(os.name=='posix'),
                            stderr=subprocess.PIPE, env=env, timeout=timeout+3, **opts)
    if result.returncode or b'ERROR:' in result.stderr or b'FATAL:' in result.stderr:
        err = result.stderr.lower()
        if b'password' in err or b'authentication' in err:
            raise FetchError('认证失败，请核对凭证及客户端非交互认证支持')
        if b'permission' in err or b'privilege' in err:
            raise FetchError('视图权限不足')
        if b'does not exist' in err:
            raise FetchError('视图或列不存在')
        if b'timeout' in err:
            raise FetchError('数据库超时')
        raise FetchError('gsql 失败，请检查连接、认证、版本与权限')
    try:
        rows = decode(result.stdout, cols.split())
    except ValueError as exc:
        raise FetchError('gsql 输出格式异常，请核对 -z -0、UTF-8 和客户端提示信息') from exc
    return rows[:cap], len(rows) > cap


def problem(exc):
    if isinstance(exc, FetchError):
        return str(exc)
    if isinstance(exc, subprocess.TimeoutExpired):
        return '采集超时'
    if isinstance(exc, FileNotFoundError):
        return '找不到程序或路径'
    if isinstance(exc, PermissionError):
        return '访问被拒绝'
    return '采集异常 ' + type(exc).__name__


# Conservative literal masking; hide the rest of malformed/truncated strings.
TOKEN = re.compile(r"""--[^\r\n]*|/\*.*?(?:\*/|\Z)|'(?:''|\\.|[^'\\])*(?:'|\Z)|"(?:[^"]|"")*(?:"|\Z)|(?<!\w)(?:0x[\da-f]+|\d+(?:\.\d*)?(?:e[+-]?\d+)?)""", re.I | re.S)


def mask(sql, policy):
    if not sql or policy == 'hidden':
        return '（已隐藏）'
    if policy == 'raw':
        return sql[:2048]
    if re.search(r'\$[\w]*\$|\b(?:password|identified|secret|token|credential)\b', sql, re.I) or '/*' in sql:
        return '（敏感或复杂语句已隐藏）'
    return ' '.join(TOKEN.sub('?', sql[:2048]).split())


# PG lock conflict matrix, ordered from AccessShare to AccessExclusive.
MODES = 'AccessShare RowShare RowExclusive ShareUpdateExclusive Share ShareRowExclusive Exclusive AccessExclusive'.split()
CONFLICT = ('7', '67', '4567', '34567', '23567', '234567', '1234567', '01234567')


def incompatible(a, b):
    try:
        i, j = [MODES.index(m.replace('Lock', '')) for m in (a, b)]
        return str(j) in CONFLICT[i]
    except ValueError:
        return False


def infer(rows):
    holders = defaultdict(list)
    edges = []
    keys = 'node kind db schema rel part page tuple xid'.split()
    for r in rows:
        r['object'] = '.'.join(r[k] for k in keys[2:] if r[k]) or '未知对象'
        if r['granted'] in ('t', 'true', '1'):
            holders[tuple(r[k] for k in keys)].append(r)
    for r in rows:
        if r['granted'] not in ('f', 'false', '0'):
            continue
        cand = holders[tuple(r[k] for k in keys)] if r['object'] != '未知对象' else []
        hits = [h for h in cand if h['pid'] != r['pid'] and incompatible(r['mode'], h['mode'])]
        for h in hits or [{}]:
            edges.append(dict(r, blocker=h.get('pid', ''), holder_sql=h.get('sql', '')))
            if len(edges) >= 5000:
                return edges
    return edges


def chains(edges):
    graph = defaultdict(set)
    for r in edges:
        if r['blocker']:
            graph[r['node'], r['pid']].add(r['blocker'])
    out = []
    # Follow every branch, stop cycles, bound work on pathological lock graphs.
    for edge in edges:
        stack = [[edge['pid'], edge['blocker'] or '?']]
        while stack:
            path = stack.pop()
            next_ids = graph.get((edge['node'], path[-1]))
            if path[-1] in path[:-1]:
                status = '疑似环路'
            elif len(path) >= 32 and next_ids:
                status = '深度截断'
            elif next_ids:
                stack.extend(path+[pid] for pid in sorted(next_ids, reverse=True))
                continue
            else:
                status = '未匹配' if path[-1] == '?' else '阻塞'
            out.append(dict(edge, path=' → '.join(path), status=status))
            if len(out) >= 1000:
                return out
    return out


def disks(paths):
    data = []
    for p in paths:
        try:
            total, used, free = shutil.disk_usage(p)
            data.append(dict(host=socket.gethostname(), path=p, total=total, free=free,
                             pct=round(100*used/total, 1)))
        except (OSError, ZeroDivisionError):
            data.append(dict(host=socket.gethostname(), path=p, error='路径不可用'))
    return data


def identity(r):
    return r['node'], r['pid'], r['qid'], r['started']


class Collector:
    def __init__(self, cfg):
        self.c = cfg
        self.router = topology.Router(cfg)
        self.prev_cpu = {}
        self.retry_after = 0
        self.prev_tasks = {}
        self.skew = []
        self.skew_at = 0
        self.skew_due = self.visibility_due = self.detail_due = 0
        self.visibility = self.skew_error = ''

    def sample(self):
        c = self.c
        ts = int(time.time())
        errors = {}
        s = dict(ts=ts, active=[], cpu=[], io=[], locks=[], errors=errors,
                 disks=disks(c['disk_paths']), mode='live', sources={})

        def get(key, optional=False):
            try:
                data, capped = fetch(c, key)
                s['sources'][key] = len(data)
                if capped:
                    errors[key] = '达到采样上限，统计不完整'
                for row in data:
                    if 'sql' in row:
                        row['sql'] = mask(row['sql'], c['sql_text'])
                return data
            except Exception as exc:
                if not optional:
                    errors[key] = problem(exc)
                return []

        if ts < self.retry_after:
            errors['active'] = '连接失败后暂停重试，下一次 '+time.strftime('%H:%M:%S', time.localtime(self.retry_after))
            active = []
        else:
            active = s['active'] = get('active')
            if 'active' not in s['sources']:
                # Reduce the risk of repeated failed login attempts.
                self.retry_after = ts + (900 if '认证' in errors['active'] else 60)
        for r in active:
            r['seconds'] = max(0, int(float(r['seconds'] or 0)))
        # Stop repeated connection attempts on a failed primary query.
        if 'active' in s['sources']:
            if ts >= self.visibility_due:
                rows = get('visibility')
                self.visibility = ('有会话状态不可见，请核对跨用户权限' if rows and int(rows[0]['hidden'])
                                   else '' if rows else '无法确认会话可见性')
                self.visibility_due = ts+300
            if self.visibility:
                errors['visibility'] = self.visibility
            edges = get('detail', True) if ts >= self.detail_due else []
            if 'detail' not in s['sources']:
                self.detail_due = ts+3600 if ts >= self.detail_due else self.detail_due
                edges = infer(get('conflicts'))
                s['lock_source'] = '冲突视图推断'
            else:
                s['lock_source'] = '等待明细'
                holders = {(r['node'],r['pid']):r['sql'] for r in edges}
                unique = {}
                for edge in edges:
                    if edge['blocker'] not in ('', '0'):
                        edge['holder_sql'] = holders.get((edge['node'],edge['blocker']),'')
                        key = tuple(edge[k] for k in ('node','pid','blocker','mode','kind','object'))
                        unique[key] = edge
                edges = list(unique.values())
            s['locks'] = chains(edges)
            if len(s['locks']) >= 1000 or len(edges) >= 5000:
                errors['chains'] = '阻塞链达到上限'
            wlm = get('wlm')
            now = time.monotonic()
            old, self.prev_cpu = self.prev_cpu, {}
            for r in wlm:
                if not r['cpu_ms'] or not r['started'] or int(r['cpu_ms']) < 0:
                    continue
                k, value = identity(r), int(r['cpu_ms'])
                self.prev_cpu[k] = (value, now)
                cores = None
                if k in old and value >= old[k][0] and now > old[k][1]:
                    cores = round((value-old[k][0])/1000/(now-old[k][1]), 3)
                s['cpu'].append(dict(r, cores=cores, source='WLM', cpu_ms=value))
            threads = get('threads')
            if active and not wlm and 'wlm' in s['sources']:
                errors['wlm'] = '有活跃 SQL 但 WLM 无记录，可能为短作业、权限或跟踪配置所致'
        else:
            threads = []
            self.prev_cpu.clear()
            errors['database'] = '本轮其余数据库指标已跳过'
        hosts,checks = c.get('hosts',{}),{}
        if self.router.names:
            try:
                if 'active' not in s['sources']:
                    raise FetchError('暂停 DN 映射核验，等待数据库恢复')
                hosts,checks,info,_ = self.router.plan(fetch)
                s['topology'] = info
                if info['issues'] or info['failed']:
                    errors['topology'] = '；'.join('%s %s'%pair for pair in
                        list({**info['failed'],**info['issues']}.items())[:6])
            except Exception as exc:
                errors['topology'] = str(exc) if isinstance(exc,ValueError) else problem(exc)
                if isinstance(exc,FetchError) and '认证' in str(exc):
                    self.retry_after = ts+900
                hosts = self.router.fallback()
                s['topology'] = dict(total=len(self.router.names),matched=0,moves=[])
        self.host_metrics(s, threads, hosts, checks)
        if c['skew_interval'] and ts >= self.skew_due and 'active' in s['sources']:
            rows = get('skew')
            self.skew_error = errors.get('skew', '')
            if 'skew' in s['sources']:
                self.skew, self.skew_at = rows, ts
            self.skew_due = ts+c['skew_interval']
        if self.skew_error:
            errors['skew'] = self.skew_error
        s.update(skew=self.skew, skew_at=self.skew_at)
        return finish(s, c)

    def host_metrics(self, s, threads, hosts=None, checks=None):
        sessions = defaultdict(list)
        for a in s['active']:
            if a['qid'] not in ('', '0'):
                sessions[a['qid']].append(a)
        groups = {}
        mapped = {}
        ambiguous = set()
        for t in threads:
            matches = sessions.get(t['qid'], [])
            if len(matches) != 1 or (t['db'] and t['db'] != matches[0]['db']):
                if t['status'].lower().startswith('wait io'):
                    s['errors']['mapping'] = '存在无法唯一对应活跃 SQL 的 I/O 等待'
                continue
            a = matches[0]
            g = groups.setdefault(t['qid'], dict(a, waits=0, read=None, write=None, host_cpu=None, tasks=0, event=''))
            if t['status'].lower().startswith('wait io'):
                g['waits'] += 1
                g['event'] = t['event']
            key = (t['node'], int(t['lwtid']))
            if key in mapped or key in ambiguous:
                ambiguous.add(key)
                mapped.pop(key, None)
                s['errors']['mapping'] = '存在重复的节点与线程标识，已跳过相关线程'
                continue
            mapped[key] = (g, t['tid'])
        old, self.prev_tasks = self.prev_tasks, {}
        if hosts is None:
            hosts = self.c.get('hosts', {})
        covered = set()
        s['hosts'] = []
        if hosts:
            configured = {name for h in hosts.values() for name in h['instances']}
            unmapped = sorted({node for node,tid in mapped} - configured)
            if configured and unmapped:
                s['errors']['inventory'] = '清单未覆盖 %d 个活跃节点，请核对主备映射。%s' % (
                    len(unmapped), ', '.join(unmapped[:10]))
            jobs = agentless.collect(hosts, mapped, self.c['ssh_workers'], self.c['ssh_timeout'], remote, self.c['local_host'], self.c.get('ssh_known_hosts_file',''),checks)
            for alias, data, error in jobs:
                s['hosts'].append(agentless.status(alias, data, error, self.c['local_host']))
                if error:
                    s['errors'][('local/' if alias == self.c['local_host'] else 'ssh/')+alias] = error
                if data is None:
                    continue
                if checks and any(n in checks and not pid for n,pid in data['instances'].items()):
                    self.router.due = 0
                s['disks'].extend(dict(d, alias=alias) for d in data['disks'])
                for node, tid, start, stamp, cpu, read, write in data['tasks']:
                    if (node,tid) not in mapped or node not in hosts[alias]['instances']:
                        continue
                    covered.add((node, tid))
                    g, db_tid = mapped[node, tid]
                    key = (alias, data['host'], node, data['instances'][node], tid,
                           db_tid, start, identity(g), tuple((checks or {}).get(node, ())))
                    self.prev_tasks[key] = stamp, cpu, read, write
                    if key not in old:
                        continue
                    dt, dc, dr, dw = [x-y for x,y in zip(self.prev_tasks[key], old[key])]
                    if dt <= 0 or min(dc,dr,dw) < 0:
                        continue
                    g['tasks'] += 1
                    for field, val in [('read',dr/1048576), ('write',dw/1048576), ('host_cpu',dc)]:
                        g[field] = (g[field] or 0)+val/dt
            s['coverage'] = '%d / %d' % (len(covered),len(mapped))
        for g in groups.values():
            if g['tasks'] or g['waits']:
                s['io'].append(g)
            if g['host_cpu'] is not None:
                s['cpu'].append(dict(g, cores=round(g['host_cpu'],3), source='Linux', cpu_ms=None))


def finish(s,c):
    for r in s['active']:
        r['long'] = r['seconds'] >= c['long_seconds']
    for d in s['disks']:
        d['alert'] = d.get('pct',0) >= c['disk_pct']
        if d.get('error'):
            s['errors']['disk'] = '部分磁盘路径不可读'
    for r in s['skew']:
        r['alert'] = float(r['ratio']) >= c['skew_ratio']
    s['active'].sort(key=lambda r:-r['seconds'])
    s['cpu'].sort(key=lambda r: (r['cores'] is not None, r['cores'] or 0, r['cpu_ms'] or 0), reverse=True)
    s['io'].sort(key=lambda r: ((r['read'] or 0)+(r['write'] or 0), r['waits']), reverse=True)
    return s
