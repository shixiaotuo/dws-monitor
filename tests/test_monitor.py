import base64
import datetime as dt
import io
import json
import subprocess
import tempfile
import stat
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import collector as col
import monitor
from demo import demo
from storage import Store,summary


class Suite(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp=Path(tmp.name)
        self.c=monitor.config()
        self.c['disk_paths']=[str(self.tmp)]
        self.app=monitor.App(self.c,self.tmp,True)
        self.store=self.app.store

    def test_demo_thresholds(self):
        s=self.app.once()
        self.assertEqual(summary(s)['slow'],3)
        self.assertEqual(summary(s)['waits'],2)
        self.assertEqual(s['locks'][0]['path'],'82144 → 82141 → 82147')
        self.assertGreater(summary(s)['io'],100)
        self.assertGreater(summary(s)['cpu'],10)
        self.assertEqual(sum(r['alert'] for r in s['skew']),2)
        self.assertEqual(sum(r['alert'] for r in s['disks']),1)

    def test_history(self):
        s=self.app.once()
        now=s['ts']
        self.assertEqual(s,self.store.snapshot(now))
        self.store.save(s,7)
        self.assertEqual(len(self.store.history('',now,now)),len(s['active']))
        self.assertEqual(len(self.store.history(s['active'][0]['qid'],now,now)),1)
        self.assertFalse(self.store.history("' OR 1=1 --",0,now))
        self.assertNotIn('20261223',str(self.store.history('',now,now)))

    def test_retention(self):
        start=1700000000
        self.store.save(demo(self.c,start),1)
        self.store.save(demo(self.c,start+90000),1)
        self.assertIsNone(self.store.snapshot(start))
        self.assertFalse(self.store.history('',0,start))
        self.assertEqual(len(self.store.trend()),1)

    def test_report_schedule_escape(self):
        now=dt.datetime(2026,12,23,7,59,30)
        s=demo(self.c,int(now.timestamp()))
        s['active'][0]['sql']='<script>alert(1)</script>'
        self.store.save(s,7)
        self.assertIsNone(self.store.report(self.c,now))
        after=now+dt.timedelta(minutes=1)
        p=self.store.report(self.c,after)
        self.assertEqual(p.name,'report-2026-12-23.html')
        self.assertIn('&lt;script&gt;',p.read_text(encoding='utf8'))
        self.assertEqual(self.store.report(self.c,after),p)
        self.assertNotEqual(self.store.report(self.c,after,True),p)
        self.assertEqual(len(self.store.reports()),2)

    def test_mask(self):
        for text in ("select 'sensitive''word',123456", "select $$sensitive$$",
                     "alter user x password sensitive","select 'sensitive","select 1 -- sensitive",
                     "select /*sensitive*/1",'select "sensitive"'):
            self.assertNotIn('sensitive',col.mask(text,'masked'))
        self.assertNotIn('123456',col.mask('values(123456)','masked'))
        self.assertNotIn('select',col.mask('select 1','hidden'))

    def test_decode(self):
        self.assertEqual(col.decode('中文|\n\0\0'.encode(),['a','b']),[{'a':'中文|\n','b':''}])
        self.assertRaises(ValueError,col.decode,b'x\0',['a','b'])
        self.assertRaises(ValueError,col.decode,b'notice\n',['a'])

    @patch('collector.subprocess.run')
    def test_readonly_command(self,run):
        run.return_value=subprocess.CompletedProcess([],0,b'on\0',b'')
        pwd=self.tmp/'pw'
        pwd.write_bytes(b'not-actual-secret')
        pwd.chmod(stat.S_IRUSR | stat.S_IWUSR)
        self.c['password_file']=str(pwd)
        self.assertEqual(col.fetch(self.c,'check')[0],[{'flag':'on'}])
        cmd=run.call_args.args[0]
        self.assertNotIn('not-actual-secret',repr(cmd))
        self.assertIn('START TRANSACTION READ ONLY;',cmd[-1])
        self.assertNotIn('-W',cmd)
        for _,sql in col.VIEWS.values():
            self.assertTrue(sql.startswith('SELECT '))
            self.assertNotRegex(sql.lower(),r'terminate_backend|cancel_backend|;\s*\w|for update')

    @patch('collector.subprocess.run')
    def test_gsql_error_no_leak(self,run):
        run.return_value=subprocess.CompletedProcess([],1,b'',b'ERROR: permission denied SECRET')
        with self.assertRaises(col.FetchError) as err:
            col.fetch(self.c,'active')
        self.assertNotIn('SECRET',str(err.exception))

    @patch('collector.fetch',side_effect=subprocess.TimeoutExpired('x',1))
    def test_timeout(self,fetch):
        c=col.Collector(self.c)
        s=c.sample()
        self.assertIn('暂停重试',c.sample()['errors']['active'])
        self.assertIsNone(summary(s)['active'])
        self.assertIsNone(summary(s)['waits'])
        self.assertIn('超时',s['errors']['active'])
        self.assertEqual(fetch.call_count,1)
        self.assertTrue(s['disks'])

    def test_detail_lock_duplicate_paths(self):
        def fake(cfg,key):
            rows=[dict(node='dn',pid='10',blocker='20',mode='AccessExclusiveLock',kind='relation',object='1',sql='select x'),
                  dict(node='dn',pid='20',blocker='',sql='select y')]
            if key=='detail':
                return rows*2,False
            return [],False
        with patch('collector.fetch',side_effect=fake):
            s=col.Collector(self.c).sample()
        self.assertEqual(len(s['locks']),1)
        self.assertEqual(s['locks'][0]['holder_sql'],'select y')

    def test_lock_fallback(self):
        a=dict.fromkeys('db schema rel part page tuple xid'.split(),'')
        a.update(kind='relation',node='cn1',rel='x',mode='RowExclusiveLock',granted='f',pid='7')
        b=dict(a,granted='t',mode='AccessExclusiveLock',pid='8')
        edges=col.infer([a,b,dict(b,mode='AccessShareLock',pid='10'),dict(b,node='cn2',pid='9')])
        self.assertEqual([e['blocker'] for e in edges],['8'])
        self.assertEqual(col.chains(col.infer([a]))[0]['status'],'未匹配')

    def test_cycles_multibranch(self):
        rs=[dict(node='cn',pid=a,blocker=b) for a,b in [('1','2'),('2','1'),('2','3')]]
        paths=col.chains(rs)
        self.assertIn('疑似环路',[r['status'] for r in paths])
        self.assertIn('1 → 2 → 3',[r['path'] for r in paths])

    def test_fake_database(self):
        self.c['skew_interval']=3600
        active=dict(node='cn1',pid='1',qid='99999999999999999',user='u',db='a',
                    started='2026',seconds='300',sql="select 'secret'")
        cpu=[0]
        def fake(cfg,key):
            if key=='detail':
                raise col.FetchError('旧版本')
            if key=='wlm':
                return [dict(active,cpu_ms=str(cpu[0]))],False
            if key=='threads':
                return [dict(qid=active['qid'],db='a',node='dn',tid='1',lwtid='22',
                             status='wait io',event='DataFileRead')],False
            return {'visibility':[dict(hidden='1')],'active':[dict(active)],
                    'skew':[dict(ratio='1.8')],'conflicts':[]}[key],False
        c=col.Collector(self.c)
        with patch('collector.fetch',side_effect=fake),patch('collector.time.monotonic',side_effect=[10,12,15]):
            s=c.sample()
            self.assertIsNone(summary(s)['cpu'])
            self.assertIsNone(summary(s)['io'])
            self.assertTrue(s['skew'][0]['alert'])
            self.assertIn('visibility',s['errors'])
            self.assertEqual(s['lock_source'],'冲突视图推断')
            self.assertTrue(s['active'][0]['long'])
            self.assertNotIn('secret',str(s))
            cpu[0]=5000
            self.assertEqual(summary(c.sample())['cpu'],2.5)
            cpu[0]=1
            self.assertIsNone(summary(c.sample())['cpu'])

    @patch('collector.remote')
    def test_probe_delta_reused_tid(self,remote):
        self.c['hosts']={'host01':dict(instances={'dn1':'/dn/postmaster.pid'},disk_paths=[])}
        c=col.Collector(self.c)
        a=dict(node='cn',db='a',qid='7',started='1',pid='22')
        t=dict(node='dn1',db='a',qid='7',status='wait io',event='read',tid='78',lwtid='99')
        def go(stamp,start):
            remote.return_value=dict(host='test',instances={'dn1':1},missing=0,denied=0,disks=[],errors=0,tasks=[
                ['dn1',99,start,stamp,0.5*stamp,stamp*1048576,stamp*2097152]])
            s=dict(active=[a],cpu=[],io=[],errors={},disks=[])
            c.host_metrics(s,[t])
            return s
        self.assertIsNone(go(10,'x')['io'][0]['read'])
        s=go(20,'x')
        self.assertEqual(s['cpu'][0]['cores'],0.5)
        self.assertEqual(s['io'][0]['read'],1)
        self.assertEqual(s['io'][0]['write'],2)
        self.assertIsNone(go(30,'y')['io'][0]['read'])
        a['qid']=t['qid']='0'
        self.assertFalse(go(40,'y')['io'])

    def test_proc_fixture(self):
        import linux_sample as probe
        pid=self.tmp/'postmaster.pid'
        pid.write_text('18\n')
        task=self.tmp/'18'/'task'/'88'
        task.mkdir(parents=True)
        (task/'stat').write_text('88 (one ) two) '+' '.join(map(str,range(3,30))))
        (task/'io').write_text('read_bytes: 100\nwrite_bytes: 200\n')
        with patch.object(probe.os,'sysconf',create=True,return_value=100):
            s=probe.sample(dict(disk_paths=[],instances={'dn':str(pid)}),{'dn':[88,89]},self.tmp)
        self.assertEqual(s['tasks'][0][:3],['dn',88,'22'])
        self.assertEqual(s['tasks'][0][4:],[0.29,100,200])
        self.assertEqual(s['errors'],1)

    def test_validate(self):
        f=self.tmp/'bad.json'
        for bad in ({'interval':0},{'skew_interval':3},{'password':'secret'},
                    {'probes':{'-bad':['dn']}},{'sql_text':'clear'},{'report_time':'29:10'}):
            f.write_text(json.dumps(bad))
            self.assertRaises(ValueError,monitor.config,f)

    def test_http_in_memory(self):
        self.app.once()
        with patch('monitor.ThreadingHTTPServer') as server:
            monitor.make_server(self.app,8899,'demo')
            addr,handler=server.call_args.args
        self.assertEqual(addr[0],'127.0.0.1')
        def request(path,auth=True,method='GET'):
            req=method+' '+path+' HTTP/1.0\r\n'
            if auth:
                req+='Authorization: Basic '+base64.b64encode(b'monitor:demo').decode()+'\r\n'
            output=io.BytesIO()
            class Conn:
                def settimeout(self,t): pass
                def makefile(self,*args): return io.BytesIO((req+'\r\n').encode())
                def sendall(self,b): output.write(b)
            handler(Conn(),('127.0.0.1',12),None)
            return output.getvalue()
        self.assertIn(b'401 Unauthorized',request('/',False))
        self.assertIn(b'200 OK',request('/api/state'))
        self.assertIn(b'200 OK',request('/api/history'))
        self.assertIn(b'400 Bad Request',request('/api/state?ts=xx'))
        self.assertIn(b'404 Not Found',request('/../config.json'))
        self.assertIn(b'501',request('/api/state',True,'POST'))
        self.assertIn(b'no-store',request('/'))
        self.assertIn(b'200 OK',request('/'+self.store.report(self.c,force=True).name))

    def test_sampling_resumes(self):
        with patch.object(self.app,'once',side_effect=[OSError(),None]), \
             patch.object(self.app.stop,'wait',return_value=False), \
             patch('monitor.threading.Thread'):
            with patch.object(self.app.stop,'is_set',side_effect=[False,False,True]), patch('sys.stderr',new=io.StringIO()):
                self.app.loop()
        self.assertFalse(self.app.status)
