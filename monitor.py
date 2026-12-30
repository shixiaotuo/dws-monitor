"""DWS Observer. Python 3.8+, no pip packages."""
import argparse
import agentless
import topology
import web_access
import base64
import hmac
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as BaseThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from collector import Collector, problem, fetch, FetchError
from demo import demo
from storage import Store, stamp, summary

BASE = Path(__file__).resolve().parent


def config(path=None, web=None):
    c=json.loads((BASE/'config.example.json').read_text(encoding='utf8'))
    if path:
        changes=json.loads(Path(path).read_text(encoding='utf8'))
        if isinstance(changes,dict) and 'probes' in changes:
            if changes.pop('probes') != {}:
                raise ValueError('请移除 1.0 probes 配置，改用 discover 和 hosts_file')
        if not isinstance(changes,dict) or set(changes)-set(c):
            raise ValueError('配置含未知字段')
        c.update(changes)
    if web:
        c.update(web)
    web_access.validate(c)
    for key,low,high in [('port',1,65535),('web_port',1,65535),('interval',5,3600),
                         ('timeout',2,120),('limit',1,5000),('keep_days',1,365),
                         ('long_seconds',1,864000),('disk_pct',1,100),('min_table_mb',0,10**9),
                         ('dn_refresh_seconds',30,86400),('expected_hosts',0,10000),('ssh_workers',1,24),('ssh_timeout',3,120),('skew_interval',0,2592000)]:
        if type(c[key]) is not int or not low <= c[key] <= high:
            raise ValueError(key)
    if c['skew_interval'] and c['skew_interval'] < 3600:
        raise ValueError('skew_interval 需为 0 或至少 3600')
    if not isinstance(c['skew_ratio'],(float,int)) or not 0<c['skew_ratio']<100000:
        raise ValueError('skew_ratio')
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', c['report_time']):
        raise ValueError('report_time')
    for key in ('database','host','user'):
        if not re.fullmatch(r'[\w.:\-]+', c[key]) or c[key].startswith('-'):
            raise ValueError(key)
    if c['sql_text'] not in ('hidden','masked','raw'):
        raise ValueError('sql_text')
    if not isinstance(c['disk_paths'],list) or not all(os.path.isabs(p) for p in c['disk_paths']):
        raise ValueError('disk_paths')
    if not isinstance(c['hosts_file'],str):
        raise ValueError('hosts_file')
    if not isinstance(c['local_host'],str) or (c['local_host'] and not agentless.ALIAS.fullmatch(c['local_host'])):
        raise ValueError('local_host 应为主机清单中的一个名称或空字符串')
    c['ssh_known_hosts_file']=agentless.known_path(c['ssh_known_hosts_file'])
    if type(c['merge_localhost']) is not bool or (c['merge_localhost'] and
            c['local_host'].lower() in ('','localhost','127.0.0.1')):
        raise ValueError('合并 localhost 前须配置真实 local_host 清单键')
    c['hosts'] = {}
    return c


def validate_inventory(c, hosts):
    # 只在操作者确认清单中 localhost 指向本机后，才合并到指定主机。
    if c['merge_localhost'] and 'localhost' in hosts and c['local_host'] in hosts:
        dest = hosts[c['local_host']]
        src = hosts['localhost']
        combined = dict(instances={**dest['instances'], **src['instances']},
                        disk_paths=list(dict.fromkeys(dest['disk_paths']+src['disk_paths'])))
        merged = dict(hosts)
        del merged['localhost']
        merged[c['local_host']] = combined
        agentless.validate(merged)
        hosts.clear()
        hosts.update(merged)
    if c['expected_hosts'] and c['expected_hosts'] != len(hosts):
        raise ValueError('清单有 %d 台，预期 %d 台，请核对节点可见性及主备位置' %
                         (len(hosts), c['expected_hosts']))
    if c['local_host'] and c['local_host'] not in hosts:
        raise ValueError('local_host 不在主机清单中，请核对本机名称')


def load_inventory(c, config_path, override):
    path = override
    if not path and config_path and c['hosts_file']:
        path = Path(config_path).resolve().parent / c['hosts_file']
    if not path:
        validate_inventory(c, {})
        return {}
    try:
        hosts = agentless.read_hosts(path)
    except FileNotFoundError:
        raise ValueError('缺少无代理主机清单 %s，请先用 discover --output 生成并核对，或用 --hosts 指定清单' % path) from None
    validate_inventory(c, hosts)
    return hosts


class App:
    def __init__(self,c,folder,is_demo):
        self.c,self.demo=c,is_demo
        self.store=Store(folder)
        self.collector=Collector(c)
        self.status={}
        self.stop=threading.Event()
        self.latest=None
        self.report_busy=threading.Lock()

    def once(self):
        snapshot=demo(self.c) if self.demo else self.collector.sample()
        self.latest=snapshot
        self.store.save(snapshot,self.c['keep_days'])
        return snapshot

    def report(self):
        if not self.report_busy.acquire(blocking=False):
            return
        try:
            self.store.report(self.c)
            self.status.pop('report',None)
        except Exception as e:
            self.status['report']=problem(e)
            print(stamp(time.time()),'report',problem(e),file=sys.stderr,flush=True)
        finally:
            self.report_busy.release()

    def loop(self):
        next_report=0
        while not self.stop.is_set():
            start=time.monotonic()
            try:
                self.once()
                self.status.pop('sampler',None)
            except Exception as exc:
                self.status['sampler']=problem(exc)
                print(stamp(time.time()),'sampler',problem(exc),file=sys.stderr,flush=True)
            if start >= next_report:
                threading.Thread(target=self.report,daemon=True).start()
                next_report=start+60
            self.stop.wait(max(1,self.c['interval']-(time.monotonic()-start)))

    def state(self,ts=None):
        s=self.store.snapshot(ts) if ts is not None else self.latest or self.store.snapshot()
        if not s:
            return None
        c=self.c
        return dict(sample=s,summary=summary(s),trend=self.store.trend(),
                    reports=self.store.reports(),status=self.status.copy(),
                    stale=(ts is None and time.time()-s['ts']>max(c['interval']*2,30)),
                    settings={k:c[k] for k in ('interval','long_seconds','skew_ratio',
                              'skew_interval','disk_pct','report_time','keep_days','sql_text')},
                    agentless=bool(s.get('hosts')) or self.demo)


class ThreadingHTTPServer(BaseThreadingHTTPServer):
    # Windows 的 SO_REUSEADDR 可能让两个进程都绑定成功，显式独占监听地址。
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
        super().server_bind()


def make_server(app,port,secret):
    cfg=app.c
    networks=web_access.validate(cfg)
    context=web_access.tls_context(cfg)
    expected='Basic '+base64.b64encode(('monitor:'+secret).encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(12)

        def log_message(self,*args):
            pass  # request parameters can contain SQL

        def reply(self,code,obj,mime='application/json; charset=utf-8'):
            body=obj if isinstance(obj,bytes) else json.dumps(obj,ensure_ascii=False).encode()
            self.send_response(code)
            if code==401:
                self.send_header('WWW-Authenticate','Basic realm="DWS Observer"')
            self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(body)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Referrer-Policy','no-referrer')
            self.send_header('Content-Security-Policy',"default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            try:
                self.route()
            except (BrokenPipeError,ConnectionResetError):
                pass
            except (ValueError,OverflowError):
                self.reply(400,{'error':'请求参数有误'})
            except Exception:
                self.reply(503,{'error':'本地历史读取失败或超时，请缩小时间范围并检查磁盘'})

        def route(self):
            if not web_access.allowed(networks,self.client_address[0]):
                return self.reply(403,{'error':'来源地址未获授权'})
            if not hmac.compare_digest(self.headers.get('Authorization','').encode(), expected.encode()):
                return self.reply(401,{'error':'需要登录'})
            url=urlsplit(self.path)
            p=url.path
            args=parse_qs(url.query,max_num_fields=8)
            def arg(k,default=''):
                return args.get(k,[default])[0]
            assets={'/':('index.html','text/html'),'/app.js':('app.js','application/javascript'),
                    '/style.css':('style.css','text/css')}
            if p in assets:
                name,mime=assets[p]
                return self.reply(200,(BASE/'web'/name).read_bytes(),mime+'; charset=utf-8')
            if p=='/api/state':
                data=app.state(int(arg('ts')) if arg('ts') else None)
                if data is None:
                    return self.reply(404,{'error':'快照不存在或首轮采集尚未完成', 'status':app.status})
                return self.reply(200,data)
            if p=='/api/history':
                now=int(time.time())
                start,end=int(arg('start',now-3600)),int(arg('end',now))
                offset=int(arg('offset',0))
                if start>end or len(arg('q'))>128 or not 0<=offset<=100000:
                    raise ValueError()
                rows=app.store.history(arg('q'),start,end,offset)
                return self.reply(200,dict(rows=rows[:100],more=len(rows)>100))
            if re.fullmatch(r'/(report|manual)-\d{4}-\d{2}-\d{2}\.html',p) and p[1:] in app.store.reports():
                return self.reply(200,(app.store.folder/p[1:]).read_bytes(),'text/html; charset=utf-8')
            self.reply(404,{'error':'未找到'})

    try:
        server=ThreadingHTTPServer((cfg['web_host'],port), Handler)
    except OSError as exc:
        raise ValueError('无法监听 %s:%d，请检查本机 IP、端口占用和权限 (%s)' %
                         (cfg['web_host'],port,exc)) from exc
    if context:
        try:
            # 在带超时的请求线程首次读写时握手，避免慢客户端阻塞接收循环。
            server.socket=context.wrap_socket(server.socket,server_side=True,do_handshake_on_connect=False)
        except Exception:
            server.server_close()
            raise
    return server


def password(folder):
    path=folder/'web.password'
    if not path.exists():
        with path.open('x',encoding='ascii') as f:
            f.write(secrets.token_urlsafe(24)+'\n')
    if os.name=='posix' and path.stat().st_mode & 0o077:
        raise ValueError('web.password 权限应为 600')
    secret=path.read_text(encoding='ascii').strip()
    if len(secret)<16:
        raise ValueError('Web 密码过短')
    return secret


def upgrade(old, dest, web=None):
    """从旧版导入已核对的本地配置，不登录数据库，不复制口令、私钥和运行数据。"""
    old = old.resolve()
    dest = dest.resolve()
    source = old/'config.json'
    c = config(source, web)
    # 保持原始 localhost 清单，加载时按原设置合并。
    load_inventory(c, source, None)
    if not c['hosts_file']:
        raise ValueError('旧配置未指定主机清单，请手动迁移')
    inv = agentless.read_hosts(old/c['hosts_file'])
    cfg = json.loads(source.read_text(encoding='utf8'))
    cfg['hosts_file'] = 'hosts.json'
    # 只导入声明的配置。旧版手工修改过的监听常量不作为绑定依据。
    for field,value in c.items():
        if field.startswith('web_'):
            cfg[field] = value
    if c['password_file']:
        pw = Path(c['password_file']).expanduser()
        pw = pw if pw.is_absolute() else old/pw
        if not pw.is_file():
            raise ValueError('旧口令文件不可用，请检查 password_file')
        cfg['password_file'] = str(pw)
    if '/' in c['gsql'] and not Path(c['gsql']).is_absolute():
        cfg['gsql'] = str(old/c['gsql'])
    files = [(dest/'hosts.json',inv),(dest/'config.json',cfg)]
    if any(p.exists() or p.is_symlink() for p,_ in files):
        raise ValueError('当前目录已有配置或清单，未覆盖。请直接执行 fix 或手动核对')
    created = []
    try:
        for path,body in files:
            with path.open('x',encoding='utf8') as f:
                created.append(path)
                json.dump(body,f,indent=2,ensure_ascii=False)
                f.write('\n')
        load_inventory(config(dest/'config.json'),dest/'config.json',None)
    except Exception:
        for path in created:
            path.unlink()
        raise
    print('已导入 config.json、hosts.json。保留旧口令文件引用，未复制历史或启动服务。')
    print('下一步执行 python3 monitor.py fix')
    return 0


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['serve','once','report','check','discover','check-hosts','init-ssh','fix','upgrade'],nargs='?',default='serve')
    parser.add_argument('--demo',action='store_true')
    parser.add_argument('--config',help='配置路径，默认读取当前目录 config.json')
    parser.add_argument('--only',nargs='+',help='fix 可选，仅检查所列 DN')
    parser.add_argument('--data',type=Path,default=BASE/'var')
    parser.add_argument('--port',type=int,help='临时指定 Web 端口')
    parser.add_argument('--bind',help='指定 Web 监听 IPv4，serve 临时使用，upgrade 写入新配置')
    parser.add_argument('--allow-http',action='store_true',help='仅限隔离测试环境，允许非本机 HTTP 明文访问')
    parser.add_argument('--hosts',type=Path, help='集中主机清单，覆盖 hosts_file')
    parser.add_argument('--output',type=Path, help='discover 或 fix 的新清单路径，文件已存在则拒绝覆盖')
    parser.add_argument('--from-dir',type=Path,help='upgrade 的旧目录，默认同级 1.3.0 目录，不存在时使用 1.2.1')
    a=parser.parse_args()
    web={}
    if a.bind is not None:
        web['web_host']=a.bind
    if a.allow_http:
        web['web_allow_http']=True
    if web and a.action not in ('serve','upgrade'):
        parser.error('--bind 和 --allow-http 仅用于 serve 或 upgrade')
    if a.port is not None and (a.action!='serve' or not 1<=a.port<=65535):
        parser.error('--port 仅用于 serve，范围 1～65535')
    if a.action=='upgrade':
        if a.demo or a.hosts or a.config or a.output or a.only:
            parser.error('upgrade 可用 --from-dir、--bind 和 --allow-http')
        old=Path('../dws-monitor-1.3.0')
        if old.resolve()==Path.cwd().resolve() or not old.exists():
            old=Path('../dws-monitor-1.2.1')
        return upgrade(a.from_dir or old,Path.cwd(),web)
    if a.from_dir:
        parser.error('--from-dir 仅适用于 upgrade')
    if a.only and a.action!='fix':
        parser.error('--only 仅适用于 fix')
    if not a.demo and not a.config and (not a.hosts or a.action not in ('check-hosts','init-ssh')) and Path('config.json').is_file():
        a.config='config.json'
    if a.output and a.action not in ('discover','fix'):
        parser.error('--output 仅适用于 discover 或 fix')
    if a.demo and (a.hosts or a.action in ('discover','check-hosts','init-ssh','fix')):
        parser.error('模拟模式不支持远程主机操作')
    if a.action=='discover' and a.hosts:
        parser.error('discover 请使用 --output')
    if not a.demo and not a.config and a.action not in ('check-hosts','init-ssh'):
        parser.error('实库模式必须指定 --config，模拟请使用 --demo')
    c=config(a.config,web)
    if a.demo:
        c['interval']=5
    elif a.action not in ('check-hosts','init-ssh') and c['database']=='your_database':
        raise ValueError('请设置目标 database')
    if a.action=='discover':
        try:
            rows, capped=fetch(c,'inventory')
            if capped:
                raise ValueError('主机清单达到上限，拒绝保存不完整结果')
            inventory=agentless.discover(rows)
            validate_inventory(c, inventory)
            content=json.dumps(inventory,ensure_ascii=False,indent=2)+'\n'
            if a.output:
                with a.output.open('x',encoding='utf8') as dest:
                    dest.write(content)
                print('已生成 %d 台主机、%d 个实例的清单，请核对后启用。'%(len(inventory),len(rows)))
            else:
                print(content,end='')
            return 0
        except FileExistsError:
            print('输出文件已存在，请使用新的文件名',file=sys.stderr)
            return 2
        except Exception as exc:
            print('发现失败',str(exc) if isinstance(exc,ValueError) else problem(exc),file=sys.stderr)
            return 2
    if not a.demo and a.action!='report':
        c['hosts']=load_inventory(c, a.config, a.hosts)
        if not c['hosts'] and a.action not in ('check-hosts','init-ssh'):
            print('hosts_file 为空，未启用集群主机采集。请配置 hosts_file 或 --hosts。',file=sys.stderr)
        elif c['hosts']:
            print('无代理采集 · %d 台主机 · %d 个实例 · 本机直采 %s' %
                  (len(c['hosts']),sum(len(h['instances']) for h in c['hosts'].values()),
                   c['local_host'] or '未指定'),file=sys.stderr,flush=True)
    if a.action=='init-ssh':
        if not c['hosts']:
            parser.error('请在配置中设置 hosts_file 或指定 --hosts')
        return agentless.enroll_hosts(c['hosts'],c['local_host'],c['ssh_known_hosts_file'])
    if (c['ssh_known_hosts_file'] and any(h != c['local_host'] for h in c['hosts'])):
        agentless.check_keyfile(c['ssh_known_hosts_file'])
    if a.action=='fix':
        try:
            return topology.repair(c,fetch,a.output or a.data/'hosts.fixed.json',a.only)
        except (ValueError,OSError,FetchError,subprocess.TimeoutExpired) as exc:
            print('未写入新清单',str(exc) if isinstance(exc,ValueError) else problem(exc),file=sys.stderr)
            return 2
    if a.action=='check-hosts':
        print('仅检查清单路径与权限，不查数据库。核验 DN 实际归属请用 fix。',file=sys.stderr)
        if not c['hosts']:
            parser.error('请使用 --hosts 指定主机清单，或设置 hosts_file')
        failed=0
        for alias,data,error in agentless.collect(c['hosts'],{},c['ssh_workers'],c['ssh_timeout'],local_host=c['local_host'],known_hosts=c['ssh_known_hosts_file']):
            print(json.dumps(agentless.status(alias,data,error,c['local_host']),ensure_ascii=False))
            failed+=int(bool(error))
        print('共 %d 台，异常 %d 台'%(len(c['hosts']),failed))
        return int(bool(failed))
    if a.action=='check':
        web_access.tls_context(c)
    folder=a.data/('demo' if a.demo else 'live')
    app=App(c,folder,a.demo)
    if a.action=='report':
        print(app.store.report(c,force=True) or '近 24 小时无样本')
        return
    if a.action in ('once','check'):
        if not a.demo and a.action=='check':
            try:
                rows,_=fetch(c,'check')
                if rows != [{'flag':'on'}]:
                    raise FetchError('事务只读状态或 gsql 输出格式异常')
                print('只读事务与 gsql 输出检查通过')
            except Exception as exc:
                print('预检失败',problem(exc),file=sys.stderr)
                return 2
        s=app.once() if a.action=='once' else (demo(c) if a.demo else app.collector.sample())
        print(json.dumps(dict(summary=summary(s),sources=s['sources'],errors=s['errors'],
                              topology=s.get('topology'),lock_source=s.get('lock_source'),coverage=s.get('coverage'),hosts=s.get('hosts',[])),ensure_ascii=False))
        return int(bool(s['errors']))
    if a.demo and not app.store.snapshot():
        now=int(time.time())
        for i in range(90,0,-1):
            app.store.save(demo(c,now-i*5),c['keep_days'])
        app.store.report(c,force=True)
    server=make_server(app,a.port or c['web_port'],password(folder))
    if not c['web_cert'] and not c['web_host'].startswith('127.'):
        print('警告：HTTP 直连未加密，登录口令与监控数据存在泄露风险。仅限隔离测试。',file=sys.stderr)
    print('%s   用户 monitor   密码文件 %s' %
          (web_access.url(server,c),folder/'web.password'),flush=True)
    worker=threading.Thread(target=app.loop,daemon=True)
    worker.start()
    def stop(*_):
        app.stop.set()
        threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    try:
        server.serve_forever()
    finally:
        app.stop.set()
        server.server_close()
        worker.join(timeout=12)


if __name__=='__main__':
    try:
        sys.exit(main())
    except (ValueError,OSError,TypeError) as exc:
        print('启动失败', type(exc).__name__, str(exc),file=sys.stderr)
        sys.exit(2)
