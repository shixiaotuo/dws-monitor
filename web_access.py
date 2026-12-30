"""Web 监听与访问控制。独立于数据库 host、SSH 直采 local_host。"""
import ipaddress
import os
from pathlib import Path


def validate(c):
    host = c['web_host']
    try:
        ip = ipaddress.IPv4Address(host)
        # 旧版 Python 可能接受带前导零的地址，要求标准点分十进制。
        if str(ip) != host or ip.is_unspecified or ip.is_multicast or ip.is_reserved or host.startswith('0.'):
            raise ValueError()
    except (ValueError, TypeError):
        raise ValueError('web_host 请指定本机具体 IPv4 地址，不允许 0.0.0.0') from None
    if type(c['web_allow_http']) is not bool:
        raise ValueError('web_allow_http 必须为 true 或 false')
    cert, key = c['web_cert'], c['web_key']
    for name, path in [('web_cert', cert), ('web_key', key)]:
        if not isinstance(path, str) or (path and not Path(path).is_absolute()):
            raise ValueError(name + ' 请使用绝对路径')
    if bool(cert) != bool(key):
        raise ValueError('HTTPS 需要同时配置 web_cert 和 web_key')
    if not ip.is_loopback and not cert and not c['web_allow_http']:
        raise ValueError('直接访问请配置 web_cert 和 web_key。仅隔离测试环境可显式指定 --allow-http')
    rules = c['web_allow']
    if not isinstance(rules, list) or not all(isinstance(x, str) for x in rules):
        raise ValueError('web_allow 应为 IPv4 地址或网段数组')
    try:
        networks = tuple(ipaddress.IPv4Network(x) for x in rules)
        if any(x.prefixlen == 0 for x in networks):
            raise ValueError()
    except ValueError:
        raise ValueError('web_allow 含无效地址或网段，请填写具体 IPv4 或 CIDR，例如 192.0.2.10') from None
    return networks


def allowed(networks, source):
    # 只看 TCP 连接对端，不采信客户端自行提交的转发头。
    return not networks or any(ipaddress.IPv4Address(source) in net for net in networks)


def tls_context(c):
    if not c['web_cert']:
        return None
    cert, key = Path(c['web_cert']), Path(c['web_key'])
    if not cert.is_file() or not key.is_file():
        raise ValueError('请检查 web_cert、web_key 是否为可读文件')
    if os.name == 'posix' and key.stat().st_mode & 0o077:
        raise ValueError('web_key 私钥文件权限应为 600 或 400')
    try:
        import ssl
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
    except (ImportError, AttributeError, ValueError, OSError) as exc:
        raise ValueError('HTTPS 需要支持 TLS 1.2 的 Python ssl 模块') from exc
    try:
        # 后台服务不弹出口令提示，证书错误时禁止降级为 HTTP。
        context.load_cert_chain(str(cert), str(key), password=b'')
    except (OSError, ValueError) as exc:
        raise ValueError('HTTPS 证书或私钥加载失败，请核对 PEM 格式、权限和密钥配对') from exc
    return context


def url(server, c):
    scheme = 'https' if c['web_cert'] else 'http'
    return '%s://%s:%d' % (scheme, *server.server_address)
