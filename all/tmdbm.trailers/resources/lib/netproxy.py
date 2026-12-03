"""The optional upstream proxy from Settings > Proxy.

Everything the add-on fetches goes through it: YouTube requests, sign-in,
subtitles, thumbnails and, when enabled, video. Stock Kodi's Python has no
SOCKS support, so a SOCKS5 proxy is reached through a small loopback CONNECT
bridge; HTTP proxies are handed to requests/urllib directly.
"""
import collections
import ipaddress
import re
import socket
import socketserver
import struct
import threading
import time
from urllib.parse import quote, unquote
from urllib.request import ProxyHandler, build_opener, urlopen as _urlopen

import config

NONE, HTTP, SOCKS5 = 'none', 'http', 'socks5'
Proxy = collections.namedtuple(
    'Proxy', 'kind host port username password')

_HTTP_PROXY = re.compile(r'^https?://', re.I)
_IMAGE_HOST = re.compile(
    r'(^|\.)(ytimg|ggpht)\.com$|^[a-z]+\d+\.googleusercontent\.com$')
_LOCAL_RELAY = re.compile(
    r'^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/(.+)$', re.I)

_CACHE = {'ts': 0.0, 'proxy': None}
_CACHE_SECS = 2.0
_PORT_CACHE = {'ts': 0.0, 'port': None}
_LOGGED = [None]


class ProxyError(ConnectionError):
    """The SOCKS proxy refused the sign-in or the connection."""


def _setting(name, default=''):
    try:
        return str(config.get_setting(name, default) or '').strip()
    except Exception:
        return default


def configured():
    """The proxy named in Settings, or None when it is off or incomplete."""
    now = time.time()
    if now - _CACHE['ts'] < _CACHE_SECS:
        return _CACHE['proxy']
    proxy = None
    raw = _setting('proxy_type', NONE).lower()
    if raw in ('1', 'http'):
        kind = HTTP
    elif raw in ('2', 'socks5'):
        kind = SOCKS5
    else:
        kind = NONE
    host = _setting('proxy_host')
    host = re.sub(r'^https?://', '', host, flags=re.I).split('/', 1)[0]
    if kind != NONE and host:
        try:
            port = int(_setting('proxy_port', '1080') or 1080)
        except (TypeError, ValueError):
            port = 1080
        if 0 < port < 65536:
            proxy = Proxy(kind, host, port, _setting('proxy_username'),
                          _setting('proxy_password'))
    _CACHE.update(ts=now, proxy=proxy)
    _log_choice(proxy)
    return proxy


def _log_choice(proxy):
    key = None if proxy is None else (proxy.kind, proxy.host, proxy.port)
    if _LOGGED[0] == key:
        return
    _LOGGED[0] = key
    if proxy is None:
        return
    try:
        config.log('Network proxy: {} {}:{}'.format(
            proxy.kind.upper(), proxy.host, proxy.port), always=True)
    except Exception:
        pass


def reset():
    """Settings changed: read them again and drop a stale SOCKS bridge."""
    _CACHE.update(ts=0.0, proxy=None)
    _PORT_CACHE.update(ts=0.0, port=None)
    _LOGGED[0] = None
    _stop_bridge()


def video_enabled():
    if configured() is None:
        return False
    return _setting('proxy_video', 'true').lower() in ('true', '1', 'yes')


def fallback_enabled():
    if configured() is None:
        return False
    return _setting('proxy_fallback', 'true').lower() in (
        'true', '1', 'yes')


def _http_url(proxy):
    auth = ''
    if proxy.username:
        auth = '{}:{}@'.format(quote(proxy.username, safe=''),
                               quote(proxy.password, safe=''))
    host = '[{}]'.format(proxy.host) if ':' in proxy.host else proxy.host
    return 'http://{}{}:{}'.format(auth, host, proxy.port)


def session_proxies(proxy=None):
    """Proxies for a requests.Session, or None when no proxy is set."""
    proxy = configured() if proxy is None else proxy
    if proxy is None:
        return None
    if proxy.kind == HTTP:
        url = _http_url(proxy)
        return {'http': url, 'https': url}
    return {'https': 'http://127.0.0.1:{}'.format(_bridge_port(proxy))}


def apply_session(session, proxy=None):
    """Put the configured proxy on a requests.Session."""
    proxies = session_proxies(proxy)
    if not proxies:
        return session
    try:
        session.trust_env = False
    except Exception:
        pass
    try:
        session.proxies.update(proxies)
    except Exception:
        pass
    return session


def urlopen(request, timeout=20):
    """urllib's urlopen through the proxy, for the few calls not using requests."""
    proxy = configured()
    if proxy is None:
        return _urlopen(request, timeout=timeout)
    if proxy.kind == HTTP:
        url = _http_url(proxy)
        handlers = {'http': url, 'https': url}
    else:
        handlers = {'https': 'http://127.0.0.1:{}'.format(
            _bridge_port(proxy))}
    opener = build_opener(ProxyHandler(handlers))
    return opener.open(request, timeout=timeout)


def relay_url(url, port):
    """The loopback address that fetches `url` through the player's relay."""
    return 'http://127.0.0.1:{}/{}'.format(port, quote(url, safe=''))


def relay_port():
    """Port of the service relay, or None when it has not published one."""
    now = time.time()
    if now - _PORT_CACHE['ts'] < _CACHE_SECS:
        return _PORT_CACHE['port']
    port = None
    try:
        with open(config.profile_path('proxy_port.txt')) as handle:
            port = int((handle.read() or '').strip())
        if not 0 < port < 65536:
            port = None
    except Exception:
        port = None
    if port is not None:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.settimeout(0.25)
            probe.connect(('127.0.0.1', port))
            probe.close()
        except OSError:
            port = None
    _PORT_CACHE.update(ts=now, port=port)
    return port


def _unwrap_relay(url):
    """The original URL behind one of our old loopback relay addresses.

    Relay addresses are stored in history and list caches, but the service
    gets a fresh port on every Kodi start. Without this, those saved pictures
    kept pointing at a dead port and Kodi logged connect/timeout errors.
    """
    match = _LOCAL_RELAY.match(url)
    if not match:
        return url
    inner = unquote(match.group(1)).replace('&amp;', '&')
    if inner.startswith(('http://', 'https://')):
        return inner
    return url


def relay_image(url):
    """A YouTube picture's loopback relay address; other pictures unchanged."""
    url = str(url or '')
    if not url:
        return url
    if url.startswith('//'):
        url = 'https:' + url
    url = _unwrap_relay(url)
    if configured() is None:
        return url
    if _HTTP_PROXY.match(url):
        host = url.split('://', 1)[1].split('/', 1)[0].split('@')[-1]
        host = host.split(':', 1)[0].strip('[]').lower()
        if not _IMAGE_HOST.search(host):
            return url
    else:
        return url
    port = relay_port()
    return relay_url(url, port) if port else url


# --- SOCKS5 through a loopback HTTP CONNECT bridge -------------------------

_BRIDGE = {'server': None, 'thread': None, 'port': None, 'key': None}
_BRIDGE_LOCK = threading.Lock()


def _bridge_port(proxy):
    key = (proxy.host, proxy.port, proxy.username, proxy.password)
    with _BRIDGE_LOCK:
        if _BRIDGE['server'] is not None and _BRIDGE['key'] == key:
            return _BRIDGE['port']
        _stop_bridge_locked()
        server = _BridgeServer(('127.0.0.1', 0), _BridgeHandler)
        server.bridge_proxy = proxy
        thread = threading.Thread(target=server.serve_forever,
                                  name='tmdbm-socks-bridge', daemon=True)
        thread.start()
        _BRIDGE.update(server=server, thread=thread,
                       port=server.server_address[1], key=key)
        return _BRIDGE['port']


def _stop_bridge_locked():
    server = _BRIDGE.get('server')
    _BRIDGE.update(server=None, thread=None, port=None, key=None)
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass


def _stop_bridge():
    with _BRIDGE_LOCK:
        _stop_bridge_locked()


class _BridgeServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64
    bridge_proxy = None


class _BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            line = self.rfile.readline(8192).decode('latin-1')
            parts = line.split()
            if len(parts) < 2 or parts[0].upper() != 'CONNECT':
                self._refuse(405, 'CONNECT required')
                return
            host, port = self._target(parts[1])
            while True:
                header = self.rfile.readline(8192)
                if not header or header in (b'\r\n', b'\n'):
                    break
            if not host or not 0 < port < 65536:
                self._refuse(400, 'Bad target')
                return
            try:
                upstream = _socks5_connect(
                    self.server.bridge_proxy, host, port, timeout=20)
            except Exception:
                self._refuse(502, 'Proxy connection failed')
                return
            try:
                self.wfile.write(
                    b'HTTP/1.1 200 Connection Established\r\n\r\n')
                self.wfile.flush()
            except OSError:
                upstream.close()
                return
            back = threading.Thread(
                target=_copy_stream, args=(upstream, self.connection),
                name='tmdbm-socks-back', daemon=True)
            back.start()
            _copy_stream(self.connection, upstream)
            back.join(30)
            try:
                upstream.close()
            except Exception:
                pass
        except Exception:
            pass

    @staticmethod
    def _target(value):
        try:
            if value.startswith('['):
                host, _, rest = value[1:].partition(']')
                port = rest.lstrip(':')
            else:
                host, _, port = value.rpartition(':')
            return host, int(port)
        except (TypeError, ValueError):
            return '', 0

    def _refuse(self, code, message):
        try:
            self.wfile.write(
                'HTTP/1.1 {} {}\r\nContent-Length: 0\r\n\r\n'.format(
                    code, message).encode('ascii', 'replace'))
            self.wfile.flush()
        except OSError:
            pass


def _copy_stream(source, destination):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            destination.sendall(data)
    except OSError:
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _recv_exact(sock, size):
    chunks = []
    while size:
        chunk = sock.recv(size)
        if not chunk:
            raise ProxyError('the SOCKS5 proxy closed the connection')
        chunks.append(chunk)
        size -= len(chunk)
    return b''.join(chunks)


def _socks5_connect(proxy, host, port, timeout=None):
    """A socket to host:port through the SOCKS5 proxy."""
    sock = socket.create_connection((proxy.host, proxy.port), timeout)
    try:
        username = (proxy.username or '').encode('utf-8')[:255]
        password = (proxy.password or '').encode('utf-8')[:255]
        methods = b'\x05\x02\x00\x02' if username else b'\x05\x01\x00'
        sock.sendall(methods)
        reply = _recv_exact(sock, 2)
        if len(reply) != 2 or reply[0] != 5:
            raise ProxyError('not a SOCKS5 proxy')
        if reply[1] == 2:
            if not username:
                raise ProxyError('the SOCKS5 proxy wants a sign-in')
            sock.sendall(b'\x01' + bytes([len(username)]) + username +
                         bytes([len(password)]) + password)
            auth = _recv_exact(sock, 2)
            if len(auth) != 2 or auth[1] != 0:
                raise ProxyError('the SOCKS5 proxy refused the sign-in')
        elif reply[1] != 0:
            raise ProxyError('the SOCKS5 proxy wants an unsupported sign-in')
        try:
            packed = ipaddress.ip_address(host)
        except ValueError:
            name = host.encode('idna')[:255]
            address = b'\x03' + bytes([len(name)]) + name
        else:
            if packed.version == 4:
                address = b'\x01' + packed.packed
            else:
                address = b'\x04' + packed.packed
        sock.sendall(b'\x05\x01\x00' + address + struct.pack('!H', port))
        head = _recv_exact(sock, 4)
        if len(head) != 4 or head[0] != 5 or head[1] != 0:
            raise ProxyError('the SOCKS5 proxy refused the connection')
        if head[3] == 1:
            _recv_exact(sock, 4)
        elif head[3] == 3:
            size = _recv_exact(sock, 1)
            _recv_exact(sock, size[0])
        elif head[3] == 4:
            _recv_exact(sock, 16)
        else:
            raise ProxyError('the SOCKS5 proxy sent an unknown address')
        _recv_exact(sock, 2)
        sock.settimeout(None)
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise