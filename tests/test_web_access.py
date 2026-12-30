"""仅在本机临时端口测试 Web 直连。临时证书不随版本包分发。"""
import base64
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import monitor
import web_access


class WebAccess(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.c = monitor.config()
        self.headers = {'Authorization': 'Basic ' + base64.b64encode(b'monitor:test').decode()}

    def run_server(self):
        app = monitor.App(self.c, self.root, True)
        app.once()
        server = monitor.make_server(app, 0, 'test')
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server

    def get(self, server, path='/', headers=None, context=None):
        if context:
            conn = http.client.HTTPSConnection(*server.server_address, timeout=3, context=context)
        else:
            conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        try:
            conn.request('GET', path, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def test_default_login_and_live_api(self):
        server = self.run_server()
        self.assertEqual(web_access.url(server,self.c),'http://127.0.0.1:%d'%server.server_port)
        code, headers, _ = self.get(server)
        self.assertEqual(code,401)
        self.assertIn('Basic',headers['WWW-Authenticate'])
        self.assertEqual(self.get(server,headers=self.headers)[0],200)
        code,_,body = self.get(server,'/api/state',self.headers)
        self.assertEqual(code,200)
        self.assertNotIn('web_key',json.loads(body)['settings'])

    def test_direct_bind_and_url(self):
        self.c.update(web_host='192.0.2.11',web_allow_http=True,web_port=9090)
        app = monitor.App(self.c,self.root,True)
        with patch('monitor.ThreadingHTTPServer') as server:
            monitor.make_server(app,self.c['web_port'],'test')
            self.assertEqual(server.call_args[0][0],('192.0.2.11',9090))
            server.return_value.server_address=server.call_args[0][0]
            self.assertEqual(web_access.url(server.return_value,self.c),'http://192.0.2.11:9090')
        self.assertEqual(self.c['local_host'],'')
        self.assertEqual(self.c['host'],'127.0.0.1')

    def test_invalid_addresses_and_unapproved_plaintext(self):
        for host in ('0.0.0.0','255.255.255.255','224.0.0.1','','bad','127.1','010.0.0.1',
                     '127.0.0.1:8787',' 127.0.0.1',True,None,[],3232235777):
            with self.subTest(host=host),self.assertRaises(ValueError):
                monitor.config(web={'web_host':host,'web_allow_http':True})
        with self.assertRaisesRegex(ValueError,'allow-http'):
            monitor.config(web={'web_host':'192.0.2.11'})
        with self.assertRaisesRegex(ValueError,'web_allow_http'):
            monitor.config(web={'web_allow_http':'false'})

    def test_conflict_returns_address(self):
        server = self.run_server()
        with self.assertRaisesRegex(ValueError,'127.0.0.1:%d'%server.server_port):
            monitor.make_server(monitor.App(self.c,self.root,True),server.server_port,'test')

    def test_allowed_networks(self):
        self.c.update(web_allow=['127.0.0.1','192.0.2.0/28'])
        networks=web_access.validate(self.c)
        self.assertTrue(web_access.allowed(networks,'192.0.2.15'))
        self.assertFalse(web_access.allowed(networks,'192.0.2.16'))
        self.assertEqual(self.get(self.run_server())[0],401)
        for rules in ('192.0.2.1', ['bad'], [True], ['0.0.0.0/0'], ['192.0.2.1/24']):
            with self.assertRaises(ValueError):
                monitor.config(web={'web_allow':rules})

    def test_forbidden_even_with_auth_and_forwarded_header(self):
        self.c['web_allow']=['192.0.2.1']
        server=self.run_server()
        for path in ('/','/api/state','/app.js','/api/history'):
            code, headers, _=self.get(server,path,{**self.headers,'X-Forwarded-For':'192.0.2.1'})
            self.assertEqual(code,403)
            self.assertIsNone(headers.get('WWW-Authenticate'))

    def test_invalid_pair_never_opens_http(self):
        for options in (dict(web_cert=str(self.root/'cert')),dict(web_key=str(self.root/'key')),
                        dict(web_cert='server.pem',web_key='server.key')):
            with self.assertRaises(ValueError):
                monitor.config(web=options)
        self.c.update(web_cert=str(self.root/'cert'),web_key=str(self.root/'key'),web_allow_http=True)
        with patch('monitor.ThreadingHTTPServer') as http:
            with self.assertRaises(ValueError):
                self.run_server()
            for file in ('key','cert'):
                (self.root/file).write_bytes(b'invalid')
                (self.root/file).chmod(0o600)
            with self.assertRaisesRegex(ValueError,'HTTPS'):
                self.run_server()
            http.assert_not_called()

    @unittest.skipUnless(shutil.which('openssl'),'需要 openssl 命令生成临时证书')
    def test_https_login_and_slow_client(self):
        cfg,cert,key = (self.root/n for n in ('openssl.cnf','cert.pem','private.key'))
        cfg.write_text('[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ext\n'
                       '[dn]\nCN=localhost\n[ext]\nsubjectAltName=IP:127.0.0.1\n')
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                        '-config',str(cfg),'-keyout',str(key),'-out',str(cert)],
                       check=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
        key.chmod(0o600)
        self.c.update(web_cert=str(cert),web_key=str(key),web_allow_http=True)
        server=self.run_server()
        self.assertTrue(web_access.url(server,self.c).startswith('https://127.0.0.1:'))
        ctx=ssl.create_default_context(cafile=str(cert))
        with socket.create_connection(server.server_address,timeout=3):
            self.assertEqual(self.get(server,context=ctx)[0],401)
            self.assertEqual(self.get(server,headers=self.headers,context=ctx)[0],200)
            self.assertEqual(self.get(server,'/api/state',self.headers,ctx)[0],200)

    def test_upgrade_130_saves_bind_no_secret_copy(self):
        old=self.root/'dws-monitor-1.3.0'
        old.mkdir()
        new=self.root/'dws-monitor-1.3.1'
        new.mkdir()
        raw=b'{"database":"example","password_file":"db.pass"}'
        (old/'config.json').write_bytes(raw)
        (old/'db.pass').write_bytes(b'only-for-test')
        (old/'hosts.json').write_text('{"h1":{"instances":{},"disk_paths":["/data"]}}')
        cwd=Path.cwd()
        mask=os.umask(0o077)
        try:
            os.chdir(new)
            with patch.object(sys,'argv',['monitor.py','upgrade','--bind','192.0.2.11','--allow-http']):
                self.assertEqual(monitor.main(),0)
            c=monitor.config('config.json')
            self.assertEqual(c['web_host'],'192.0.2.11')
            self.assertTrue(c['web_allow_http'])
            self.assertEqual((old/'config.json').read_bytes(),raw)
            self.assertFalse(Path('db.pass').exists())
            self.assertEqual(monitor.config('config.json',{'web_host':'127.0.0.1'})['web_host'],'127.0.0.1')
            self.assertEqual(monitor.config('config.json')['web_host'],'192.0.2.11')
        finally:
            os.chdir(cwd)
            os.umask(mask)
