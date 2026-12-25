import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import agentless as ssh
import collector
import monitor


def inventory():
    rows=[]
    for i in range(23):
        host='dws%02d'%(i+1)
        for j in range(4):
            rows.append(dict(host=host,node='dn_%s'%(6001+i*4+j),datapath='/data%d/dn'%j))
        if i<3:
            rows.append(dict(host=host,node='cn_%s'%(5001+i),datapath='/data0/cn'))
    return rows


def ok(host, spec):
    return dict(protocol=1,host=host,disks=[],tasks=[],errors=0,missing=0,denied=0,
                instances={n:i+1 for i,n in enumerate(spec['instances'])})


class Agentless(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root=Path(d.name)
        self.spec=dict(instances={'dn1':'/d/postmaster.pid'},disk_paths=[])
        self.cfg=self.root/'config.json'
        self.cfg.write_text('{"database":"db1"}',encoding='utf8')
        self.out=self.root/'hosts.json'

    def cli(self,*args):
        out,err=io.StringIO(),io.StringIO()
        with patch.object(sys,'argv',['monitor.py',*map(str,args)]), \
             contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            mask=os.umask(0o077)
            try:
                result=monitor.main()
            finally:
                os.umask(mask)
        return result,out.getvalue(),err.getvalue()

    def test_inventory_23_hosts(self):
        hosts=ssh.discover(inventory())
        self.assertEqual(len(hosts),23)
        self.assertEqual(sum(len(h['instances']) for h in hosts.values()),95)
        self.assertEqual(len(hosts['dws01']['instances']),5)
        self.assertEqual(hosts['dws23']['instances']['dn_6092'],'/data3/dn/postmaster.pid')

    @patch('agentless.subprocess.run')
    @patch('monitor.fetch')
    def test_discover_only_sql_no_overwrite(self,fetch,run):
        fetch.return_value=inventory(),False
        args=['discover','--config',self.cfg,'--output',self.out]
        self.assertEqual(self.cli(*args)[0],0)
        self.assertEqual(len(ssh.read_hosts(self.out)),23)
        self.assertEqual(fetch.call_args.args[1],'inventory')
        self.out.write_text('keep',encoding='utf8')
        self.assertEqual(self.cli(*args)[0],2)
        self.assertEqual(self.out.read_text(encoding='utf8'),'keep')
        run.assert_not_called()

    @patch('monitor.fetch',return_value=([],True))
    def test_capped_inventory(self,_):
        self.assertEqual(self.cli('discover','--config',self.cfg,'--output',self.out)[0],2)
        self.assertFalse(self.out.exists())

    def test_invalid_hosts(self):
        for bad in ({}, {'-oProxyCommand=x':self.spec}, {'name;bad':self.spec},
                    {'ok':{'instances':{'n':'/a/../postmaster.pid'},'disk_paths':[]}},
                    {'a':self.spec,'b':self.spec}):
            self.assertRaises(ValueError,ssh.validate,bad)
        self.out.write_text('{"a":{},"a":{}}')
        self.assertRaises(ValueError,ssh.read_hosts,self.out)

    @patch('agentless.subprocess.run')
    def test_no_sql_or_password_sent(self,run):
        response=ok('h',self.spec)
        run.return_value=subprocess.CompletedProcess([],0,json.dumps(response).encode(),b'')
        ssh.remote('host1',self.spec,{'dn1':[123]},10)
        cmd=run.call_args.args[0]
        body=run.call_args.kwargs['input']
        self.assertEqual(cmd[-1],'python3 -I -B -S -')
        self.assertIn('-oStrictHostKeyChecking=yes',cmd)
        self.assertIn('-oBatchMode=yes',cmd)
        self.assertFalse(run.call_args.kwargs.get('shell',False))
        self.assertIn(b'123',body)
        for key in (b'pg_catalog',b'password_file',b'/opt/',b'from collector',b'probe.json'):
            self.assertNotIn(key,body)

    def test_stdin_isolated_process(self):
        # Real isolated interpreter, temporary Linux counter fixtures.
        proc=self.root/'proc'
        task=proc/'17'/'task'/'23'
        task.mkdir(parents=True)
        (task/'stat').write_text('23 (name with )) '+' '.join(map(str,range(3,30))))
        (task/'io').write_text('read_bytes: 123\nwrite_bytes: 456\n')
        pid=self.root/'postmaster.pid'
        pid.write_text('17\n')
        blank=self.root/'isolated'
        blank.mkdir()
        spec=dict(instances={'dn1':str(pid)},disk_paths=[str(blank)])
        actual_run=subprocess.run
        def local(cmd,**kw):
            self.assertEqual(cmd[-1],ssh.COMMAND)
            payload=kw['input'].replace(b"Path('/proc')",('Path(%r)'%str(proc)).encode())
            kw['input']=b'import os\nos.sysconf=lambda name: 100\n'+payload
            return actual_run([sys.executable,'-I','-B','-S','-'],cwd=blank,**kw)
        with patch('agentless.subprocess.run',side_effect=local):
            data=ssh.remote('h',spec,{'dn1':[23]},10)
        self.assertFalse(list(blank.iterdir()))
        self.assertEqual(data['tasks'][0][4:],[.29,123,456])
        self.assertGreater(data['disks'][0]['total'],0)

    @patch('agentless.subprocess.run')
    def test_host_preflight_no_database(self,run):
        self.out.write_text(json.dumps({'host1':self.spec}))
        self.cfg.write_text('{"hosts_file":"hosts.json"}')
        run.return_value=subprocess.CompletedProcess([],0,json.dumps(ok('h',self.spec)).encode(),b'')
        with patch('monitor.fetch') as fetch:
            status,out,_=self.cli('check-hosts','--config',self.cfg)
            self.assertEqual(status,0)
            self.assertIn('host1',out)
            fetch.assert_not_called()
            self.assertEqual(run.call_count,1)
        run.return_value=subprocess.CompletedProcess([],255,b'',b'Permission denied')
        self.assertEqual(self.cli('check-hosts','--hosts',self.out)[0],1)

    @patch('agentless.subprocess.run')
    def test_transport_failures(self,run):
        for code,err,expected in [(255,b'Permission denied SECRET','免密'),
                                  (255,b'Host key verification failed','密钥'),
                                  (127,b'python3 not found','Python'),
                                  (0,b'','格式')]:
            run.return_value=subprocess.CompletedProcess([],code,b'bad banner',err)
            with self.assertRaises(ssh.RemoteError) as ctx:
                ssh.remote('h',self.spec,{},8)
            self.assertIn(expected,str(ctx.exception))
            self.assertNotIn('SECRET',str(ctx.exception))
        run.side_effect=subprocess.TimeoutExpired('ssh',10)
        self.assertRaisesRegex(ssh.RemoteError,'超时',ssh.remote,'h',self.spec,{},10)

    @patch('agentless.subprocess.run')
    def test_unrequested_thread_rejected(self,run):
        data=ok('h',self.spec)
        data['tasks']=[['dn1',444,'1',2,3,4,5]]
        run.return_value=subprocess.CompletedProcess([],0,json.dumps(data).encode(),b'')
        self.assertRaises(ssh.RemoteError,ssh.remote,'h',self.spec,{'dn1':[22]},8)

    def test_concurrency_and_failure_isolation(self):
        hosts=ssh.discover(inventory())
        calls=[]
        lock=threading.Lock()
        active=peak=0
        def runner(alias,spec,req,timeout):
            nonlocal active,peak
            with lock:
                active+=1
                peak=max(active,peak)
                calls.append((alias,req))
            time.sleep(.012)
            with lock:
                active-=1
            if alias=='dws02':
                raise ssh.RemoteError('超时')
            return ok(alias,spec)
        jobs=list(ssh.collect(hosts,{('dn_6001',13),('dn_6002',22),('cn_5001',88)},4,9,runner))
        self.assertEqual(len(calls),23)
        self.assertLessEqual(peak,4)
        self.assertEqual(len(dict(calls)['dws01']),3)
        self.assertEqual(dict(calls)['dws02'],{})
        self.assertEqual(sum(data is not None for _,data,_ in jobs),22)
        self.assertEqual(jobs[1][-1],'超时')

    def test_demo_no_ssh(self):
        self.cfg.write_text('{"hosts_file":"missing.json"}')
        with patch('agentless.subprocess.run') as run:
            self.assertEqual(self.cli('check','--demo','--config',self.cfg,'--data',self.root)[0],0)
            run.assert_not_called()

    def test_mixed_query_ambiguous_lwtid(self):
        c=collector.Collector(monitor.config())
        s=dict(active=[dict(qid='1',db='b'),dict(qid='2',db='b')],errors={},io=[],cpu=[])
        threads=[dict(qid=q,db='b',status='',lwtid='33',tid='43',node='dn1') for q in ('1','2')]
        c.host_metrics(s,threads)
        self.assertIn('mapping',s['errors'])
        self.assertFalse(s['io'])

    def test_default_inventory_required(self):
        for action in ('check','once','serve','check-hosts'):
            with patch('agentless.subprocess.run') as run:
                self.assertRaisesRegex(ValueError,'discover',self.cli,action,'--config',self.cfg)
                run.assert_not_called()
        self.out.write_text(json.dumps({'dws01':self.spec}))
        self.assertEqual(monitor.load_inventory(monitor.config(self.cfg),self.cfg,None),
                         {'dws01':self.spec})

    def test_blank_inventory_from_v11(self):
        self.cfg.write_text('{"hosts_file":""}')
        self.assertEqual(monitor.load_inventory(monitor.config(self.cfg),self.cfg,None),{})
        self.out.write_text(json.dumps({'dws01':self.spec}))
        self.assertIn('dws01',monitor.load_inventory(monitor.config(self.cfg),self.cfg,self.out))

    def test_topology_validation(self):
        self.out.write_text(json.dumps({'dws01':self.spec}))
        for settings in ({'expected_hosts':23},{'local_host':'dws02'}):
            self.cfg.write_text(json.dumps(settings))
            with patch('agentless.subprocess.run') as run:
                self.assertRaises(ValueError,self.cli,'check-hosts','--config',self.cfg)
                run.assert_not_called()
        for settings in ({'expected_hosts':True},{'local_host':'a b'},{'expected_hosts':-1}):
            self.cfg.write_text(json.dumps(settings))
            self.assertRaises(ValueError,monitor.config,self.cfg)
        self.assertRaises(ValueError,ssh.validate,{'DWS01':self.spec,'dws01':dict(instances={},disk_paths=['/'])})

    @patch('monitor.fetch',return_value=(inventory(),False))
    def test_incomplete_discovery_blocked(self,_):
        self.cfg.write_text('{"database":"db1","expected_hosts":24}')
        rc,_,err=self.cli('discover','--config',self.cfg,'--output',self.out)
        self.assertEqual(rc,2)
        self.assertIn('预期 24',err)
        self.assertFalse(self.out.exists())

    @patch('agentless.subprocess.run')
    def test_mixed_preflight(self,run):
        hosts=ssh.discover(inventory())
        self.out.write_text(json.dumps(hosts))
        self.cfg.write_text('{"expected_hosts":23,"local_host":"dws01"}')
        def execute(cmd,**kwargs):
            alias=cmd[-2] if cmd[0]=='ssh' else 'dws01'
            if alias=='dws02':
                raise subprocess.TimeoutExpired(cmd,10)
            data=ok(alias,hosts[alias])
            data['disks']=[dict(host=alias,path=d,pct=90,total=100,free=10)
                           for d in hosts[alias]['disk_paths']]
            return subprocess.CompletedProcess(cmd,0,json.dumps(data).encode(),b'')
        run.side_effect=execute
        code,out,_=self.cli('check-hosts','--config',self.cfg)
        self.assertEqual(code,1)
        records=[json.loads(x) for x in out.splitlines()[:-1]]
        self.assertEqual(len(records),23)
        self.assertEqual(records[0]['transport'],'本机')
        self.assertEqual(len(records[0]['pids']),5)
        self.assertIn('超时',records[1]['error'])
        self.assertEqual(sum(not row['error'] for row in records),22)
        cmds=[c.args[0] for c in run.call_args_list]
        self.assertEqual([cmd for cmd in cmds if cmd[0]!='ssh'],[[sys.executable,'-I','-B','-S','-']])
        self.assertCountEqual([cmd[-2] for cmd in cmds if cmd[0]=='ssh'],list(hosts)[1:])

    @patch('agentless.subprocess.run',side_effect=subprocess.TimeoutExpired('python',10))
    def test_local_timeout(self,run):
        self.assertRaisesRegex(ssh.RemoteError,'本机采集超时',ssh.local,'h',self.spec,{},10)
        self.assertEqual(run.call_args.kwargs['timeout'],10)

    @patch('collector.remote')
    @patch('agentless.local')
    def test_mixed_two_cycles_and_gap(self,local,remote):
        c=monitor.config()
        c['hosts']={'h1':self.spec,'h2':dict(instances={'dn2':'/p/postmaster.pid'},disk_paths=[])}
        c['local_host']='h1'
        sampler=collector.Collector(c)
        a=dict(node='cn',db='a',qid='7',started='1',pid='22')
        threads=[dict(node=n,db='a',qid='7',status='wait io',event='read',tid='78',lwtid='99')
                 for n in ['dn1','dn2','dn3']]
        def tick(t,failed=False):
            def response(alias,spec,req,timeout):
                if failed and alias=='h2':
                    raise ssh.RemoteError('SSH 执行超时')
                node=next(iter(spec['instances']))
                self.assertEqual(req,{node:[99]})
                data=ok(alias,spec)
                data['tasks']=[[node,99,'10',t,t*.5,t*1048576,t*2097152]]
                return data
            local.side_effect=remote.side_effect=response
            s=dict(active=[a],cpu=[],io=[],errors={},disks=[])
            sampler.host_metrics(s,threads)
            return s
        self.assertIsNone(tick(10)['io'][0]['read'])
        data=tick(20)
        self.assertEqual(data['io'][0]['read'],2)
        self.assertEqual(data['coverage'],'2 / 3')
        self.assertIn('dn3',data['errors']['inventory'])
        self.assertEqual(data['hosts'][0]['transport'],'本机')
        self.assertEqual(tick(30,True)['io'][0]['read'],1)
        self.assertEqual(tick(40)['io'][0]['read'],1)
        self.assertEqual(tick(50)['io'][0]['read'],2)
        self.assertEqual(local.call_count,5)
        self.assertEqual(remote.call_count,5)

    def test_invalid_known_path(self):
        for name in ('/dev/null','/a/../null','/tmp/dir name','/a\nHost other',
                     '/tmp/%h','/tmp/$HOME','/tmp/f#ignored','/tmp/known f','relative',False):
            self.assertRaises(ValueError,ssh.known_path,name)

    def test_strict_override(self):
        with patch('agentless.os.path.isabs',return_value=True):
            cmd=ssh.ssh_command('node','/secure/dws_known_hosts')
        self.assertIn('-oUserKnownHostsFile=/secure/dws_known_hosts',cmd)
        self.assertIn('-oControlPath=none',cmd)
        self.assertIn('-oStrictHostKeyChecking=yes',cmd)
        self.assertIn('-oBatchMode=yes',cmd)
        self.assertNotIn('-oStrictHostKeyChecking=ask',cmd)
        self.assertEqual(cmd[-2:],['node',ssh.COMMAND])
        self.assertFalse(any('KnownHostsFile' in arg for arg in ssh.ssh_command('node')))

    @patch('agentless.subprocess.run')
    def test_error_classes(self,run):
        for stderr,expect in [(b'No ECDSA host key is known for host. Host key verification failed.', '未找到'),
                     (b'WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! Host key verification failed.', '变化'),
                     (b'Permission denied (publickey).','认证失败')]:
            run.return_value=subprocess.CompletedProcess([],255,b'',stderr)
            self.assertRaisesRegex(ssh.RemoteError,expect,ssh.remote,'h',self.spec,{},10)
        self.assertEqual(run.call_count,3)

    @patch('agentless.subprocess.run')
    @patch('monitor.fetch')
    def test_enroll_cli_skips_local_and_stops_on_failure(self,fetch,run):
        self.cfg.write_text('{"local_host":"dws01","ssh_known_hosts_file":"/secure/dws_known_hosts"}')
        self.out.write_text(json.dumps(ssh.discover(inventory())))
        run.side_effect=[subprocess.CompletedProcess([],0),subprocess.CompletedProcess([],255)]
        with patch('sys.stdin.isatty',return_value=True),patch('agentless.check_keyfile') as ck, \
             patch('agentless.os.path.isabs',return_value=True):
            rc,_,_=self.cli('init-ssh','--config',self.cfg)
        self.assertEqual(rc,1)
        ck.assert_called_once_with('/secure/dws_known_hosts',create=True)
        self.assertEqual([v.args[0][-2] for v in run.call_args_list],['dws02','dws03'])
        cmd=run.call_args.args[0]
        self.assertIn('-oStrictHostKeyChecking=ask',cmd)
        self.assertIn('-oPasswordAuthentication=no',cmd)
        self.assertEqual(cmd[-1],'hostname')
        fetch.assert_not_called()

    @patch('agentless.subprocess.run')
    def test_no_unattended_enroll(self,run):
        with patch('sys.stdin.isatty',return_value=False):
            self.assertRaisesRegex(ValueError,'交互',ssh.enroll_hosts,{'h':self.spec},'','/tmp/kh')
        run.assert_not_called()

    def test_keyfile_never_truncated(self):
        path=self.root/'dedicated'
        self.assertRaises(ValueError,ssh.check_keyfile,path)
        ssh.check_keyfile(path,True)
        path.write_bytes(b'preserve\n')
        ssh.check_keyfile(path,True)
        self.assertEqual(path.read_bytes(),b'preserve\n')
        self.assertRaises(ValueError,ssh.check_keyfile,self.root)

    @patch('agentless.subprocess.run')
    def test_check_and_collector_use_same_file(self,run):
        self.cfg.write_text('{"ssh_known_hosts_file":"/secure/known"}')
        self.out.write_text(json.dumps({'node':self.spec}))
        run.return_value=subprocess.CompletedProcess([],0,json.dumps(ok('node',self.spec)).encode(),b'')
        with patch('agentless.check_keyfile'),patch('agentless.os.path.isabs',return_value=True):
            self.assertEqual(self.cli('check-hosts','--config',self.cfg)[0],0)
            c=monitor.config(self.cfg)
            c['hosts']=ssh.read_hosts(self.out)
            s=dict(active=[],cpu=[],io=[],errors={},disks=[])
            collector.Collector(c).host_metrics(s,[])
            self.assertFalse(s['errors'])
        self.assertEqual(run.call_count,2)
        for call in run.call_args_list:
            self.assertIn('-oUserKnownHostsFile=/secure/known',call.args[0])
            self.assertIn('-oStrictHostKeyChecking=yes',call.args[0])
            self.assertNotIn(b'/secure/known',call.kwargs['input'])

    def test_localhost_merge_opt_in(self):
        hosts={'n1':dict(instances={'dn1':'/d/postmaster.pid'},disk_paths=['/d']),
               'localhost':dict(instances={'cn1':'/cn/postmaster.pid'},disk_paths=['/d','/cn'])}
        self.out.write_text(json.dumps(hosts))
        c=monitor.config()
        c.update(local_host='n1')
        self.assertEqual(len(monitor.load_inventory(c,self.cfg,self.out)),2)
        c.update(merge_localhost=True,expected_hosts=1)
        merged=monitor.load_inventory(c,self.cfg,self.out)
        self.assertEqual(list(merged),['n1'])
        self.assertEqual(set(merged['n1']['instances']),{'cn1','dn1'})
        self.assertEqual(merged['n1']['disk_paths'],['/d','/cn'])
        self.assertEqual(ssh.read_hosts(self.out),hosts)
        hosts['localhost']['instances']['cn1']='/d/postmaster.pid'
        self.out.write_text(json.dumps(hosts))
        self.assertRaisesRegex(ValueError,'共用',monitor.load_inventory,c,self.cfg,self.out)
