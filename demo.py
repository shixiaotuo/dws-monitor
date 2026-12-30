"""Fictitious data. Exercise the same normalization, persistence and web paths."""
import math
import time
from collector import finish, chains, mask

SQL = [
    "INSERT INTO dwd.account_daily SELECT * FROM ods.account WHERE data_dt = '20261223'",
    "UPDATE mart.loan_status SET flag = 1 WHERE branch_id = '610001'",
    "SELECT branch_id, sum(balance) FROM dwd.deposit GROUP BY branch_id",
    "SELECT count(*) FROM ods.transaction_flow WHERE batch_id = 2019",
    "SELECT a.id FROM mart.loan a JOIN dwd.contract b ON a.id=b.id",
    "CALL etl.sp_refresh_branch('20261223')",
    "SELECT * FROM ods.card WHERE status = 'A'",
    "ANALYZE dwd.account_daily",
    "SELECT max(data_dt) FROM mart.loan",
    "SELECT branch_id, count(*) FROM dwd.loan GROUP BY branch_id",
    "SELECT * FROM dim.branch ORDER BY parent_id",
    "SELECT * FROM dwd.deposit WHERE acct_no = '123456789'"
]


def demo(c, ts=None):
    ts = int(time.time()) if ts is None else ts
    tick = ts//c['interval']
    count = 9+int(3*math.sin(tick/3))
    s = dict(mode='demo', ts=ts, active=[], cpu=[], io=[], errors={}, sources={},
             disks=[], skew=[], skew_at=ts, lock_source='等待明细 · 模拟', coverage='48 / 48')
    for i in range(count):
        seconds = [1246,632,321,186,92,48,37,26,15,8,6,2][i]+tick%13
        a = dict(node='cn_500'+str(i%3+1),db='bank_dw',pid=str(82140+i),
                 user=['etl_batch','mart_job','bi_read'][i%3], app=['DataStage','gsql','DBeaver'][i%3],
                 qid=str(73183493945504001+i),started=time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(ts-seconds)),
                 seconds=seconds, waiting='t' if i in (1,4) else 'f', sql=mask(SQL[i],c['sql_text']))
        s['active'].append(a)
        cores = round((16+math.sin(tick/2)*3)/(i+1),2)
        s['cpu'].append(dict(a, cores=cores, source='WLM', cpu_ms=int(1000*cores*seconds)))
        s['io'].append(dict(a, read=round(109/(i+1)+tick%8,2),write=round(40/(i+1),2),
                            waits=3 if i==0 else 0,tasks=8,event='DataFileRead' if i==0 else ''))
    s['locks'] = chains([dict(s['active'][i], blocker=str(82140+j), mode='RowExclusiveLock',
                              kind='relation', object=str(19462+i)) for i,j in [(4,1),(1,7)]])
    s['hosts'] = [dict(alias='dws-%02d'%i,host='dws-%02d'%i,instances=5,
                        transport='本机' if i==1 else 'SSH',
                        pids=dict({'cn_500%d'%i:8000+i},
                                  **{'dn_%d'%(6001+4*(i-1)+j):9000+4*i+j for j in range(4)}),
                        tasks=16,disks=2,error='') for i in range(1,4)]
    for i,percent in enumerate([88.6,76.2,63.4,58.7,46.1,42.7]):
        total=4*1024**4
        s['disks'].append(dict(host='dws-0'+str(i//2+1),path='/data'+str(i%2+1),total=total,
                               free=int(total*(1-percent/100)),pct=percent))
    for name,gb,ratio in [('account_daily',580,2.43),('deposit',248,1.62),('loan',127,0.31),('contract',84,0.08)]:
        s['skew'].append(dict(schema='dwd',table=name,bytes=gb*1024**3,ratio=ratio,max_ratio=1+ratio*.72))
    for key in ('active','cpu','io','locks','skew'):
        s['sources'][key]=len(s[key])
    s['topology']=dict(total=12,matched=12,moves=[dict(node='dn_6005',old='dws-01',
                            new='dws-02',previous='/data1/master1',directory='/data1/slave1')])
    return finish(s,c)
