"""离线回归。所有 IP、目录、PID 和数据库行为均为模拟。"""
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import agentless
import collector
import linux_sample
import monitor
import topology


def fixture(size=9):
    c=monitor.config()
    c.update(local_host='h0',expected_hosts=size)
    rows=[]
    hosts=c['hosts']
    actual={}
    for i in range(size):
        alias='h%d'%i
        spec=hosts[alias]=dict(instances={},disk_paths=['/custom'])
        if size==9 or i<3:
            spec['instances']['cn_%d'%i]='/cn/postmaster.pid'
        for j in range(3 if size==9 else 4):
            n='dn_%d_%d'%(i,j)
            path='/data%d/master%d'%(j,j)
            target=alias
            if i==1 and j in (0,2):
                target='h2' if j==0 else 'h3'
                path='/data1/slave%d'%j
            pid=10000+10*i+j
            spec['instances'][n]=path+'/postmaster.pid'
            spec['disk_paths'].append(path)
            rows.append(dict(node=n,pid=str(pid),datapath=path,port=str(25000+j)))
            actual.setdefault(target,{})[pid]=(path,'123')
    def probe(cfg,host,pids):
        return dict(actual.get(host,{}))
    def fetch(cfg,key):
        if key=='dn_map':
            return rows,False
        if key=='visibility':
            return [{'hidden':'0'}],False
        return [],False
    return c,rows,actual,probe,fetch


def simulated(hosts,mapped,*args,**kw):
    checks=kw.get('checks',args[5] if len(args)>5 else {})
    for h,s in hosts.items():
        ins={n:checks.get(n,[44])[0] for n in s['instances']}
        yield h,dict(host=h,instances=ins,disks=[],tasks=[],denied=0,missing=0,errors=0),''


class Routing(unittest.TestCase):
    def setUp(self):
        self.c,self.rows,self.live,self.scan,self.fetch=fixture()
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.out=self.base/'var'/'hosts.fixed.json'

    def test_9x4_and_23x4_plus_3(self):
        for size,count in [(9,36),(23,95)]:
            c,rows,live,scan,fetch=fixture(size)
            original=copy.deepcopy(c['hosts'])
            resolved,checks,info,db=topology.Router(c,scan).plan(fetch)
            self.assertEqual(sum(len(s['instances']) for s in resolved.values()),count)
            self.assertEqual(c['hosts'],original)
            self.assertEqual(len(info['moves']),2)
            self.assertEqual(info['matched'],len(rows))
            for n,alias in [('dn_1_0','h2'),('dn_1_2','h3')]:
                self.assertIn(n,resolved[alias]['instances'])
                self.assertIn(db[n][1],resolved[alias]['disk_paths'])
                self.assertNotIn(db[n][1],resolved['h1']['disk_paths'])
            self.assertTrue(all('/custom' in h['disk_paths'] for h in resolved.values()))

    def test_same_pid_wrong_dir_skipped(self):
        self.live['h1'][10010]=('/wrong','999')
        self.assertIn('dn_1_0',topology.Router(self.c,self.scan).plan(self.fetch)[0]['h2']['instances'])

    def test_zero_multiple_match_and_no_write(self):
        for removed in (False,True):
            if removed:
                self.live['h2'].pop(10010)
                self.live['h1'].pop(10010)
            else:
                self.live['h1'][10010]=self.live['h2'][10010]
            out,checks,info,_=topology.Router(self.c,self.scan).plan(self.fetch)
            self.assertIn('dn_1_0',info['issues'])
            self.assertNotIn('dn_1_0',checks)
            self.assertNotIn('dn_1_0',topology.configured(out))
            self.assertEqual(info['matched'],26)
            self.assertRaises(ValueError,topology.repair,self.c,self.fetch,self.out,probe=self.scan)
            self.assertFalse(self.out.exists())

    def test_rescan_ttl_and_restart(self):
        calls=[]
        def probe(c,h,p):
            calls.append(h)
            return self.scan(c,h,p)
        rt=topology.Router(self.c,probe)
        for t in [0,30,299,300]:
            rt.plan(self.fetch,now=t)
        self.assertEqual(len(calls),18)
        self.rows[3]['pid']='999'
        self.live['h4'][999]=self.live['h2'].pop(10010)
        out,checks,_,_=rt.plan(self.fetch,now=301)
        self.assertIn('dn_1_0',out['h4']['instances'])
        self.assertEqual(checks['dn_1_0'][0],999)
        self.assertEqual(len(calls),27)

    def test_refresh_offline_and_recovery(self):
        rt=topology.Router(self.c,self.scan)
        def faulty(c,h,p):
            if h=='h3':
                raise ValueError('offline')
            return self.scan(c,h,p)
        rt.probe=faulty
        self.assertEqual(rt.plan(self.fetch,now=0)[1],{})
        rt.probe=self.scan
        self.assertEqual(len(rt.plan(self.fetch,now=30)[1]),27)
        rt.probe=faulty
        _,checks,info,_=rt.plan(self.fetch,now=400)
        self.assertIn('h3',info['failed'])
        self.assertIn('dn_1_0',checks)
        self.assertNotIn('dn_1_2',checks)

    def test_invalid_view(self):
        cases=[(self.rows,True),(self.rows[:-1],False),(self.rows+self.rows,False)]
        for values in [dict(datapath='/a/../etc'),dict(port='0'),dict(pid='bad')]:
            cases.append(([dict(self.rows[0],**values)]+self.rows[1:],False))
        for feed in cases:
            self.assertRaises(ValueError,topology.Router(self.c,self.scan).plan,lambda *args:feed)

    def test_changed_between_queries(self):
        rows=copy.deepcopy(self.rows)
        rows[0]['pid']='89'
        q=iter([self.rows,rows])
        self.assertRaisesRegex(ValueError,'变化',topology.Router(self.c,self.scan).plan,lambda *a:(next(q),False))

    @patch('agentless.collect',side_effect=simulated)
    def test_fix_and_refuse_overwrite(self,collect):
        self.assertEqual(topology.repair(self.c,self.fetch,self.out,probe=self.scan),0)
        self.assertIn('dn_1_2',agentless.read_hosts(self.out)['h3']['instances'])
        self.out.write_bytes(b'{}')
        self.assertRaises(ValueError,topology.repair,self.c,self.fetch,self.out,probe=self.scan)
        self.assertEqual(self.out.read_bytes(),b'{}')

    def test_preflight_rejection(self):
        with patch('agentless.collect',return_value=[('h5',None,'不可读')]):
            self.assertRaisesRegex(ValueError,'不可读',topology.repair,self.c,self.fetch,self.out,None,self.scan)
        self.assertFalse(self.out.exists())

    def test_last_dn_empty_host_preserved(self):
        hosts={'a':dict(instances={'dn_1':'/d/postmaster.pid'},disk_paths=['/d']),
               'b':dict(instances={},disk_paths=['/x'])}
        out,_=topology.remap(hosts,topology.configured(hosts),{'dn_1':('b',2,'/d','1')})
        self.assertEqual(agentless.validate(out)['a'],dict(instances={},disk_paths=[]))

    def test_duplicate_path_rejected(self):
        self.live['h2'][10010]=('/data0/master0','87')
        self.rows[3]['datapath']='/data0/master0'
        self.assertRaisesRegex(ValueError,'同一 PID',topology.Router(self.c,self.scan).plan,self.fetch)

    @patch('agentless.collect',side_effect=simulated)
    def test_live_and_fail_closed(self,collect):
        sampler=collector.Collector(self.c)
        sampler.router.probe=self.scan
        with patch('collector.fetch',side_effect=self.fetch):
            s=sampler.sample()
        self.assertEqual(len(s['topology']['moves']),2)
        self.assertFalse(s['errors'])
        def bad(c,k):
            if k=='dn_map':
                raise collector.FetchError('视图无权限')
            return self.fetch(c,k)
        with patch('collector.fetch',side_effect=bad):
            s=sampler.sample()
        self.assertIn('topology',s['errors'])
        self.assertEqual(sum(h['instances'] for h in s['hosts']),9)
        self.assertEqual(s['topology']['matched'],0)

    def test_only_ids_sent_to_probe(self):
        self.c['ssh_known_hosts_file']='/private/known'
        with patch('agentless.os.path.isabs',return_value=True),patch('subprocess.run') as run:
            run.return_value=subprocess.CompletedProcess([],0,b'[[7,"/d","55"]]',b'')
            self.assertEqual(topology.scan(self.c,'h1',[7]),{7:('/d','55')})
            self.assertIn('-oStrictHostKeyChecking=yes',run.call_args.args[0])
            self.assertIn('-oUserKnownHostsFile=/private/known',run.call_args.args[0])
            self.assertNotIn(b'/private/known',run.call_args.kwargs['input'])
            self.assertNotIn(b'pg_catalog',run.call_args.kwargs['input'])
            run.return_value=subprocess.CompletedProcess([],0,b'[[8,"/d","55"]]',b'')
            self.assertRaises(ValueError,topology.scan,self.c,'h1',[7])

    def test_real_isolated_probe(self):
        self.assertEqual(topology.scan(self.c,'h0',[2147483646]),{})

    def test_proc_identity_guards(self):
        # Windows 和 Linux 都使用临时进程目录，模拟启动时间变化及 PID 重用。
        root=self.base/'45'
        task=root/'task'/'45'
        task.mkdir(parents=True)
        (task/'io').write_bytes(b'1')
        (root/'stat').write_bytes(b'45 (a)b) '+b'1 '*19+b'55 3')
        pid=self.base/'postmaster.pid'
        pid.write_bytes(b'45\n')
        data=('/'+str(self.base).replace('\\','/')).replace('//','/')
        cmd=root/'cmdline'
        cmd.write_bytes(b'/bin/gaussdb\0--datanode\0-D\0'+data.encode()+b'\0')
        loc=linux_sample.locate_dns([45],self.base)
        self.assertEqual(loc,[[45,os.path.normpath(data),'55']])
        spec=dict(instances={'dn_1':str(pid)},disk_paths=[],checks={'dn_1':[45,'55']})
        with patch.object(os,'sysconf',create=True,return_value=100),patch.object(linux_sample,'dn_identity',return_value=(str(self.base),'55')):
            self.assertEqual(linux_sample.sample(spec,{},self.base)['instances']['dn_1'],45)
            for number,tick,reason in [(45,'66','DN_IDENTITY'),(88,'55','PID_CHANGED')]:
                spec['checks']['dn_1']=[number,tick]
                s=linux_sample.sample(spec,{'dn_1':[45]},self.base)
                self.assertIsNone(s['instances']['dn_1'])
                self.assertFalse(s['tasks'])
                self.assertEqual(s['reasons']['dn_1'],reason)
        cmd.write_bytes(b'other\0--datanode\0-D\0/x')
        self.assertEqual(linux_sample.locate_dns([45],self.base),[])

    def test_upgrade_no_password_copy(self):
        old=self.base/'old'
        old.mkdir()
        (old/'config.json').write_text('{"password_file":"db.pass"}')
        (old/'hosts.json').write_text(json.dumps(self.c['hosts']))
        (old/'db.pass').write_bytes(b'test-only')
        monitor.upgrade(old,self.base)
        self.assertFalse((self.base/'db.pass').exists())
        c=monitor.config(self.base/'config.json')
        self.assertEqual(Path(c['password_file']),old/'db.pass')
        self.assertRaises(ValueError,monitor.upgrade,old,self.base)

    def test_cli_upgrade_and_fix(self):
        old=self.base/'dws-monitor-1.2.1'
        new=self.base/'dws-monitor-1.3.1'
        old.mkdir()
        new.mkdir()
        (old/'config.json').write_text(json.dumps(dict(database='db',local_host='h0',expected_hosts=9)))
        (old/'hosts.json').write_text(json.dumps(self.c['hosts']))
        original=topology.resolve
        def resolve(cfg,db,probe):
            return original(cfg,db,self.scan)
        cwd=Path.cwd()
        mask=os.umask(0o077)
        try:
            os.chdir(new)
            with patch.object(sys,'argv',['monitor.py','upgrade']):
                self.assertEqual(monitor.main(),0)
            before=Path('hosts.json').read_bytes()
            with patch('monitor.fetch',side_effect=self.fetch), patch('topology.resolve',side_effect=resolve), patch('agentless.collect',side_effect=simulated), patch.object(sys,'argv',['monitor.py','fix','--data','var']):
                self.assertEqual(monitor.main(),0)
            after=agentless.read_hosts(Path('var/hosts.fixed.json'))
            self.assertIn('dn_1_0',after['h2']['instances'])
            self.assertIn('dn_1_2',after['h3']['instances'])
            self.assertEqual(before,Path('hosts.json').read_bytes())
            self.assertEqual(json.loads((old/'hosts.json').read_bytes()),self.c['hosts'])
        finally:
            os.chdir(cwd)
            os.umask(mask)

    def test_new_cli_offline(self):
        with patch.object(sys,'argv',['monitor.py','fix','--demo']),patch('sys.stderr',new=io.StringIO()),patch('subprocess.run') as run:
            old=os.umask(0o077)
            try:
                self.assertRaises(SystemExit,monitor.main)
                run.assert_not_called()
            finally:
                os.umask(old)
