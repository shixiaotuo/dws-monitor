import datetime as dt
import html
import json
import os
import sqlite3
import time
import zlib
from contextlib import closing, contextmanager


def stamp(ts):
    return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))


def summary(s):
    # Missing values stay NULL. An unavailable view must not generate a green zero.
    active = 'active' in s['sources']
    locks = any(k in s['sources'] for k in ('locks','conflicts','detail'))
    return dict(ts=s['ts'], active=len(s['active']) if active else None,
                slow=sum(r['long'] for r in s['active']) if active else None,
                waits=len({(r['node'],r['pid']) for r in s['locks']}) if locks else None,
                cpu=max((r['cores'] for r in s['cpu'] if r['cores'] is not None), default=None),
                io=max((r['read']+r['write'] for r in s['io'] if r['read'] is not None), default=None),
                disk=max((r['pct'] for r in s['disks'] if 'pct' in r), default=None),
                errors=len(s['errors']))


class Store:
    def __init__(self, folder):
        self.folder = folder
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = folder/'history.sqlite3'
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS samples(
              ts INTEGER PRIMARY KEY,active INTEGER,slow INTEGER,waits INTEGER,
              cpu REAL,io REAL,disk REAL,errors INTEGER,payload BLOB);
            CREATE TABLE IF NOT EXISTS activity(
              ts INTEGER,node TEXT,pid TEXT,qid TEXT,username TEXT,db TEXT,seconds INTEGER,sql TEXT);
            CREATE INDEX IF NOT EXISTS activity_time ON activity(ts);
            CREATE INDEX IF NOT EXISTS activity_id ON activity(qid,ts);
            """)
        self.next_purge = 0

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(str(self.path),timeout=5)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def save(self,s,days):
        info = summary(s)
        ts = s['ts']
        blob = zlib.compress(json.dumps(s,ensure_ascii=False).encode(),3)
        with self.db() as db:
            db.execute('INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?,?,?,?)', (*info.values(),blob))
            db.execute('DELETE FROM activity WHERE ts=?',(ts,))
            db.executemany('INSERT INTO activity VALUES(?,?,?,?,?,?,?,?)',
                           [(ts,r['node'],r['pid'],r['qid'],r['user'],r['db'],r['seconds'],r['sql'])
                            for r in s['active']])
            if ts >= self.next_purge:
                cutoff = ts-days*86400
                db.execute('DELETE FROM samples WHERE ts < ?',(cutoff,))
                db.execute('DELETE FROM activity WHERE ts < ?',(cutoff,))
        if ts >= self.next_purge:
            self.next_purge = ts+3600
            for f in self.folder.glob('*-????-??-??.html'):
                if not f.name.startswith(('report-','manual-')):
                    continue
                if f.stat().st_mtime < ts-days*86400:
                    f.unlink()

    def snapshot(self,ts=None):
        with self.db() as db:
            row = (db.execute('SELECT payload FROM samples WHERE ts=?',(ts,)) if ts is not None
                   else db.execute('SELECT payload FROM samples ORDER BY ts DESC LIMIT 1')).fetchone()
        return json.loads(zlib.decompress(row[0])) if row else None

    def trend(self):
        with self.db() as db:
            return [dict(r) for r in db.execute(
                'SELECT ts,active,slow,waits,cpu,io,disk,errors FROM samples ORDER BY ts DESC LIMIT 90')][::-1]

    def history(self,q,start,end,offset=0):
        with self.db() as db:
            until=time.monotonic()+3
            db.set_progress_handler(lambda: int(time.monotonic()>until), 10000)
            return [dict(r) for r in db.execute("""
              SELECT * FROM activity WHERE ts BETWEEN ? AND ? AND
              (?='' OR qid=? OR pid=? OR instr(lower(username),lower(?)) OR
              instr(lower(sql),lower(?)) OR instr(lower(node),lower(?)))
              ORDER BY ts DESC,rowid DESC LIMIT 101 OFFSET ?
              """, (start,end,q,q,q,q,q,q,offset))]

    def reports(self):
        return sorted([p.name for p in self.folder.glob('*-????-??-??.html')
                       if p.name.startswith(('report-','manual-'))],key=lambda x:x[7:],reverse=True)

    def report(self,c,now=None,force=False):
        now = dt.datetime.now() if now is None else now
        hour,minute = map(int,c['report_time'].split(':'))
        due = now.replace(hour=hour,minute=minute,second=0,microsecond=0)
        if force:
            due = now
        elif now < due:
            due -= dt.timedelta(days=1)
        target = self.folder/(('manual-' if force else 'report-')+str(due.date())+'.html')
        if target.exists() and not force:
            return target
        start = int((due-dt.timedelta(days=1)).timestamp()) + 1
        end = int(due.timestamp())+1
        with self.db() as db:
            stats = db.execute("""SELECT count(*),sum(errors>0),max(active),max(slow),max(waits),
                                max(cpu),max(io),max(disk),min(ts),max(ts)
                                FROM samples WHERE ts>=? AND ts<?""",(start,end)).fetchone()
            if not stats[0]:
                return None
            # Read only snapshots at resource peaks and most recent sample.
            points = {}
            for field in ('cpu','io','disk','waits','ts'):
                t = db.execute('SELECT ts FROM samples WHERE ts>=? AND ts<? AND '+field+
                               ' IS NOT NULL ORDER BY '+field+' DESC LIMIT 1',(start,end)).fetchone()
                if t:
                    points[field]=self.snapshot(t[0])
            longest = db.execute("""SELECT max(seconds) AS age,node,pid,qid,username,sql
                 FROM activity WHERE ts>=? AND ts<? GROUP BY node,pid,qid,username,sql
                 ORDER BY age DESC LIMIT 10""",(start,end)).fetchall()
        parts = ['''<!doctype html><html lang="zh"><meta charset="utf-8">
        <title>DWS 每日巡检</title><style>body{margin:40px auto;padding:0 4%;max-width:1100px;
        font:15px/1.7 sans-serif;color:#19314a} h1,h2{color:#075966}table{width:100%;
        border-collapse:collapse}td,th{text-align:left;border-bottom:1px solid #dee7eb;
        padding:9px;overflow-wrap:anywhere}th{background:#eff5f7}small{color:#627485}
        </style><h1>DWS　每日巡检 · ''' + ('模拟' if points['ts']['mode']=='demo' else '只读采集')+'</h1>',
        '<p>统计窗口　%s 至 %s<br>实际首末样本　%s 至 %s</p>'%
        (stamp(start),stamp(end-1),stamp(stats[8]),stamp(stats[9])),
        '<small>按采样统计，短 SQL 可能遗漏。空值表示没有观测值。CPU 与读写取单条 SQL 峰值。</small>']
        def table(title,head,rows):
            parts.append('<h2>'+title+'</h2><table>')
            for i,row in enumerate([head]+list(rows)):
                tag='td' if i else 'th'
                parts.append('<tr>'+''.join('<%s>%s</%s>'%(tag,html.escape(str(v if v is not None else '—')),tag)
                                              for v in row)+'</tr>')
            parts.append('</table>')
        table('采样与峰值',['样本','异常样本','活跃','长 SQL','锁等待','CPU 核','读写 MiB/s','磁盘 %'],
              [[round(v,2) if isinstance(v,float) else v for v in stats[:8]]])
        top=[]
        for k in ('cpu','io','waits'):
            if k not in points:
                continue
            snap=points[k]
            for r in snap['locks' if k=='waits' else k][:3]:
                val = r.get('path') if k=='waits' else r.get('cores') if k=='cpu' else (
                    round(r['read']+r['write'],2) if r['read'] is not None else None)
                if val is not None:
                    source = snap.get('lock_source', '锁等待') if k=='waits' else r.get('source',k)
                    top.append([source,stamp(snap['ts']),r['node'],r['qid'],val,r['sql']])
        table('峰值时刻的会话',['指标','时间','节点','Query ID','核 / MiB/s / 等待链','SQL'],top)
        table('采到的最长 SQL',['秒','CN','PID','Query ID','用户','SQL'],longest)
        latest=points['ts']
        alerts=[]
        if stats[1]:
            alerts.append('%d 个样本有采集异常，请结合历史快照核对。'%stats[1])
        if stats[3]:
            alerts.append('单次采到最多 %d 条长 SQL。'%stats[3])
        if stats[4]:
            alerts.append('峰值有 %d 个会话等待锁，请复核阻塞方事务。'%stats[4])
        if stats[7] is not None and stats[7]>=c['disk_pct']:
            alerts.append('磁盘使用率达到 %s%% 告警线。'%c['disk_pct'])
        if any(r['alert'] for r in latest['skew']):
            alerts.append('最近一次扫描存在倾斜表，请复核分布键。')
        parts.insert(3,'<h2>巡检提示</h2><p>'+'<br>'.join(alerts or ['已采样的指标未触发阈值，请核对未采集项。'])+'</p>')
        if not latest.get('coverage'):
            parts.insert(4,'<small>缺少主机线程覆盖数据，无法据此确认每条 SQL 的实际读写速率。</small>')
        if latest.get('hosts'):
            table('末次无代理主机采集',['清单名称','采集方式','实际主机','可读实例','已读线程','磁盘路径','状态'],
                  [[h['alias'],h.get('transport','SSH'),h['host'],h['instances'],h['tasks'],h['disks'],h['error'] or '正常']
                   for h in latest['hosts']])
        topo=latest.get('topology')
        if topo:
            parts.append('<p>末次 DN 归属匹配 %d / %d，调整 %d 个。</p>' %
                         (topo['matched'],topo['total'],len(topo['moves'])))
            if topo['moves']:
                table('DN 归属调整',['实例','清单主机','实际主机','实际目录'],
                      [[m['node'],m['old'],m['new'],m['directory']] for m in topo['moves']])
        table('磁盘峰值时刻',['主机','路径','使用率 %','剩余 GiB'],
              [[r['host'],r['path'],r.get('pct'),round(r['free']/2**30,1) if 'free'in r else None]
               for r in points.get('disk',latest)['disks']])
        table('最近一次倾斜扫描 · '+(stamp(latest['skew_at']) if latest['skew_at'] else '未采集'),
              ['模式','表','倾斜率','最大 / 平均'],
              [[r['schema'],r['table'],r['ratio'],r['max_ratio']] for r in latest['skew'][:20]])
        table('末次采集异常',['模块','说明'],latest['errors'].items())
        temp=target.with_suffix('.tmp')
        temp.write_text(''.join(parts)+'</html>', encoding='utf8')
        os.replace(temp,target)
        return target
