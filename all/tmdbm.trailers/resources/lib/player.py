import os
import sys
import json
import socket
import glob
import random
import time
import struct
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import unquote, quote, urljoin

import xbmc
import xbmcgui
import xbmcaddon
import xbmcvfs

ADDON = xbmcaddon.Addon('tmdbm.trailers')
ADDON_PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
ADDON_ID = ADDON.getAddonInfo('id')
ADDON_PATH = xbmcvfs.translatePath(ADDON.getAddonInfo('path'))


def _get_setting(name, default=''):
    """Read a setting fresh at call time.
    With reuselanguageinvoker the single ADDON object caches setting values
    at import time, so values changed in Settings while the Python process
    stays alive are not seen. Reading through JSON-RPC (Settings Manager)
    bypasses that stale C++ cache; falls back to the cached getter."""
    try:
        import config as _cfg
        return _cfg.get_setting(name, default)
    except Exception:
        pass
    try:
        import xbmc as _x
        res = _x.executeJSONRPC(
            '{{"jsonrpc":"2.0","method":"Settings.GetSettingValue",'
            '"params":{{"setting":"{}.{}"}},"id":1}}'.format(_ADDON_NS, name))
        import json as _json
        obj = _json.loads(res)
        val = obj.get('result', {}).get('value')
        if val is not None:
            return str(val)
    except Exception:
        pass
    try:
        return ADDON.getSetting(name)
    except Exception:
        return default


_ADDON_NS = 'tmdbm.trailers'



_lib_path = os.path.join(ADDON_PATH, 'resources', 'lib')
if _lib_path not in sys.path:
    sys.path.insert(0, _lib_path)

if not os.path.exists(ADDON_PROFILE):
    os.makedirs(ADDON_PROFILE)

import netproxy

KODI_VERSION = int(xbmc.getInfoLabel('System.BuildVersion').split('.')[0])
IA_PROP = 'inputstream' if KODI_VERSION >= 20 else 'inputstreamaddon'

_proxy_server = None
_proxy_port = None
_DIRECT_PLAYBACK = [False]  # this video bypasses the proxy (YouTube blocked it)


def _log(msg, level=xbmc.LOGINFO, always=False):
    try:
        import config
    except Exception:
        xbmc.log('[{}] {}'.format(ADDON_ID, msg), level)
        return
    config.log(msg, level, always=always)


# An MPD is written by the clip that is about to play, and Kodi reads it a few
# hundred milliseconds later through the proxy. Removing every one of them at
# the start of the next playback therefore deletes the manifest of a clip that
# is still opening: opening another track a couple of seconds apart, or Kodi
# retrying a failed start, then asks the proxy for a file that is gone, and the
# answer is a playback failed dialog. Anything younger than this is left alone,
# and the manifest is also kept in memory so the file cannot break playback.
_MPD_GRACE_SECS = 10 * 60
_MPD_MEM = {}
_MPD_MEM_MAX = 8


def _mpd_remember(path, text):
    """Hold the manifest beside its file, so the file is only a convenience."""
    payload = text.encode('utf-8') if isinstance(text, str) else text
    _MPD_MEM[path] = (time.time(), payload)
    while len(_MPD_MEM) > _MPD_MEM_MAX:
        oldest = min(_MPD_MEM, key=lambda key: _MPD_MEM[key][0])
        _MPD_MEM.pop(oldest, None)


def _mpd_from_memory(path):
    item = _MPD_MEM.get(path)
    return item[1] if item else None


def _cleanup_old_mpd():
    cutoff = time.time() - _MPD_GRACE_SECS
    dirs = set()
    dirs.add(xbmcvfs.translatePath('special://temp'))
    profile = xbmcvfs.translatePath('special://profile')
    if profile:
        kodi_root = os.path.dirname(profile.rstrip('/\\'))
        dirs.add(os.path.join(kodi_root, 'cache'))
    for temp_dir in dirs:
        if not temp_dir or not os.path.exists(temp_dir):
            continue
        for f in os.listdir(temp_dir):
            is_mpd = f.startswith('yt') and f.endswith('.mpd')
            is_live_m3u8 = f.startswith('yt_live_') and f.endswith('.m3u8')
            if is_mpd or is_live_m3u8:
                full = os.path.join(temp_dir, f)
                try:
                    if os.path.getmtime(full) > cutoff:
                        continue
                    os.remove(full)
                except Exception:
                    pass
    for path in [key for key, item in _MPD_MEM.items() if item[0] <= cutoff]:
        _MPD_MEM.pop(path, None)


def _find_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


_YT_UA = 'com.google.android.youtube/19.17.36 (Linux; U; Android 14; MiTV-AFMU0 Build/AP3A.240805.005) gzip'
_YT_HEADERS = {
    'User-Agent': _YT_UA,
    'Origin': 'https://www.youtube.com',
    'Referer': 'https://www.youtube.com/',
    'Accept': '*/*',
    'Accept-Language': 'en-US,en;q=0.5',
}

def _new_session(profile=0):
    import config
    return config.new_session(profile)


def _is_video_url(url):
    try:
        host = url.split('://', 1)[1].split('/', 1)[0].split('@')[-1]
        host = host.split(':', 1)[0].lower()
    except Exception:
        return False
    return host.endswith('googlevideo.com')


def _relay_video(url, port):
    if _DIRECT_PLAYBACK[0] or not port or not netproxy.video_enabled():
        return url
    return netproxy.relay_url(url, port)


def _relay_hls_uri(uri, base, port):
    uri = str(uri or '').strip()
    if not uri or uri.startswith(('data:', 'skd:', 'http://127.0.0.1:')):
        return uri
    absolute = urljoin(base, uri)
    if not absolute.startswith(('http://', 'https://')):
        return uri
    return netproxy.relay_url(absolute, port)


def _rewrite_hls(text, base, port):
    """Point a manifest's variants, keys and segments back at the relay."""
    import re as _re
    uri_attr = _re.compile(r'(URI=")([^"]+)(")')
    out = []
    for line in (text or '').splitlines():
        tag = line.strip()
        if tag.startswith('#'):
            out.append(uri_attr.sub(
                lambda m: m.group(1) + _relay_hls_uri(m.group(2), base, port) +
                m.group(3), line))
        elif tag:
            out.append(_relay_hls_uri(tag, base, port))
        else:
            out.append(line)
    return '\n'.join(out) + '\n'


_VTT_CENTER_SETTINGS = 'align:center'
# Kodi renders WebVTT through a 1920x1080 ASS track (SubtitlesStyle.h) and, for
# bottom cues, pins the text 75px above the bottom edge no matter what the
# Subtitles margin setting says - which is why these captions sat higher than
# the subtitles of other add-ons. An explicit ASS position inside the cue text
# lowers them to ~45px from the edge, only for this add-on's subtitles.
_VTT_POSITION_TAG = '{\\an2\\pos(960,1035)}'
_VTT_TIMING_RE = __import__('re').compile(
    r'^((?:\d{2,}:)?\d{2}:\d{2}\.\d{3})\s*-->\s*((?:\d{2,}:)?\d{2}:\d{2}\.\d{3})')


def _clean_caption_line(text):
    """Drop SDH annotations like [music], (laughs), {SFX} and music notes,
    keeping only the spoken text. Returns '' when nothing is left."""
    import re as _re
    from html import unescape
    s = unescape(str(text or ''))
    s = _re.sub(r'<[^>]+>', '', s)
    for _ in range(3):
        cleaned = _re.sub(r'\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}', ' ', s)
        if cleaned == s:
            break
        s = cleaned
    s = _re.sub(r'[\u266a\u266b\u2669\u266c][^\u266a\u266b\u2669\u266c]*'
                r'[\u266a\u266b\u2669\u266c]', ' ', s)
    s = _re.sub(r'[\u266a\u266b\u2669\u266c\u266d\u266f]+', ' ', s)
    s = _re.sub(r'>{2,}', ' ', s)
    s = _re.sub(r'(^|\s)>+\s*', ' ', s)
    s = _re.sub(r'\s+', ' ', s).strip().strip(' -\u2013\u2014,;:')
    s = _re.sub(r'\s+', ' ', s).strip()
    if not s or not _re.search(r'[^\W_]', s, _re.UNICODE):
        return ''
    return s


def _vtt_seconds(stamp):
    try:
        parts = [float(p) for p in str(stamp or '').split(':')]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
    except (TypeError, ValueError):
        pass
    return 0.0


def _vtt_timing(line):
    m = _VTT_TIMING_RE.match(str(line or '').strip())
    if not m:
        return '', 0.0
    timing = '{} --> {} {}'.format(m.group(1), m.group(2), _VTT_CENTER_SETTINGS)
    duration = _vtt_seconds(m.group(2)) - _vtt_seconds(m.group(1))
    return timing, duration


def _sanitize_vtt_text(text):
    """Clean SDH cue text and pin every cue to the bottom centre."""
    import re as _re
    raw = str(text or '').lstrip('\ufeff')
    blocks = _re.split(r'(?:\r?\n){2,}', raw.strip('\r\n '))
    out = []
    header_done = False
    prev_last = ''
    for block in blocks:
        lines = block.splitlines()
        timing = next((i for i, line in enumerate(lines) if '-->' in line), None)
        if timing is None:
            head = [ln for ln in lines if ln.strip()]
            if head and not header_done:
                header_done = True
                out.append('\n'.join(head) if head[0].strip().upper().startswith('WEBVTT')
                           else 'WEBVTT')
            continue
        timing_line, duration = _vtt_timing(lines[timing])
        if not timing_line or duration <= 0.05:
            continue
        cleaned = []
        for line in lines[timing + 1:]:
            if not line.strip():
                continue
            value = _clean_caption_line(line)
            if value and (not cleaned or cleaned[-1] != value):
                cleaned.append(value)
        if prev_last and cleaned and cleaned[0] == prev_last:
            cleaned = cleaned[1:]
        if not cleaned:
            continue
        prev_last = cleaned[-1]
        out.append(timing_line + '\n' + _VTT_POSITION_TAG + '\n'.join(cleaned))
    if not out:
        return text
    if not out[0].upper().startswith('WEBVTT'):
        out.insert(0, 'WEBVTT')
    return '\n\n'.join(out) + '\n'


def _sanitize_vtt_bytes(payload):
    try:
        return _sanitize_vtt_text(payload.decode('utf-8', 'replace')).encode('utf-8')
    except Exception:
        return payload


class _ProxyHandler(BaseHTTPRequestHandler):
    _mpd_content = None
    _mpd_headers = None
    _segment_headers = None
    _session = None
    _direct_session = None
    _subs_cache_dir = None
    _SUBS_CACHE_TTL = 30 * 86400
    _SUBS_CACHE_CAP = 200

    def log_message(self, format, *args):
        pass

    @classmethod
    def _subs_cache_path(cls, url):
        try:
            import re as _re
            from urllib.parse import urlparse as _up, parse_qs as _pq
            query = _pq(_up(url).query)
            vid = (query.get('v', ['']) or [''])[0]
            vid = _re.sub(r'[^A-Za-z0-9_-]', '', vid)[:16]
            lang = (query.get('tlang') or query.get('lang') or ['und'])[0]
            lang = _re.sub(r'[^A-Za-z-]', '', lang)[:12] or 'und'
            fmt = (query.get('fmt') or ['vtt'])[-1].strip().lower()
            fmt = 'ttml' if fmt == 'ttml' else 'vtt'
            if not vid:
                return ''
            if cls._subs_cache_dir is None:
                cls._subs_cache_dir = xbmcvfs.translatePath('special://temp/yt_subs')
            try:
                os.makedirs(cls._subs_cache_dir, exist_ok=True)
            except OSError:
                pass
            version = '_v3' if (query.get('tlang') or 'tlang=' in url) else ''
            return os.path.join(cls._subs_cache_dir,
                                '{}_{}{}.{}'.format(vid, lang, version, fmt))
        except Exception:
            return ''

    def _serve_cached_subs(self, path):
        try:
            if not path or not os.path.isfile(path):
                return False
            if time.time() - os.path.getmtime(path) > _ProxyHandler._SUBS_CACHE_TTL:
                return False
            with open(path, 'rb') as handle:
                payload = handle.read()
            if not payload:
                return False
            if not path.endswith('.ttml'):
                payload = _sanitize_vtt_bytes(payload)
            self.send_response(200)
            self.send_header(
                'Content-Type',
                'application/ttml+xml' if path.endswith('.ttml') else 'text/vtt')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            _log('Subtitle served from cache')
            return True
        except Exception:
            return False

    @classmethod
    def _prune_subs_cache(cls):
        try:
            entries = [(os.path.getmtime(os.path.join(cls._subs_cache_dir, name)), name)
                       for name in os.listdir(cls._subs_cache_dir)]
        except (OSError, TypeError):
            return
        for _, name in sorted(entries)[:-cls._SUBS_CACHE_CAP]:
            try:
                os.remove(os.path.join(cls._subs_cache_dir, name))
            except OSError:
                pass

    def _store_cached_subs(self, path, payload):
        try:
            if not path or not payload:
                return
            tmp_path = path + '.tmp'
            with open(tmp_path, 'wb') as handle:
                handle.write(payload)
            os.replace(tmp_path, path)
            self._prune_subs_cache()
        except Exception:
            pass

    def _mpd_path(self, raw):
        """Map /mpd/<id>.mpd (what Kodi and ISA get) to the temp file.

        A bare URL path instead of /special://temp/...: the latter made
        Kodi's CCurlFile::Stat on the resolved item wait out its whole 20 s
        timeout once (kodi.log: 'Stat ... Failed: Timeout was reached'), and
        the item only opened after that.
        """
        if not raw.startswith('mpd/') or not raw.endswith('.mpd'):
            return None
        vid = raw[4:-4]
        if not vid or not all(c.isalnum() or c in '_-' for c in vid):
            return None
        return 'special://temp/yt_{}.mpd'.format(vid)

    def _serve_mpd(self, raw, body=True):
        canonical = self._mpd_path(raw)
        if canonical:
            raw = canonical
        local_path = xbmcvfs.translatePath(raw)
        payload = _mpd_from_memory(raw)
        if payload is None and os.path.exists(local_path):
            try:
                with open(local_path, 'rb') as f:
                    payload = f.read()
            except Exception:
                payload = None
        if payload is None:
            # nothing to serve: a plain 404 keeps ISA and the log calm
            # instead of an unreadable file raised inside the handler
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/dash+xml')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        if body:
            self.wfile.write(payload)

    def do_HEAD(self):
        raw = self.path.lstrip('/')
        if raw == '__tmdbm_ping':
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', '2')
            self.end_headers()
            return
        if self._mpd_path(raw) or (raw.startswith('special://')
                                   and raw.endswith('.mpd')):
            self._serve_mpd(raw, body=False)
            return
        self.send_error(404)

    def do_GET(self):
        global _proxy_last_req
        _proxy_last_req = time.time()
        raw = self.path.lstrip('/')

        if raw == '__tmdbm_ping':
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'ok')
            return

        if raw.startswith('__tmdbm_subs_warm'):
            try:
                from urllib.parse import urlsplit, parse_qs
                target = (parse_qs(urlsplit(self.path).query).get('url')
                          or [''])[0]
                if (target.startswith('https://') and '/api/timedtext' in target
                        and 'tlang=' in target):
                    _start_subtitle_translation(target, 429)
                    body = b'ok'
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/plain')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_error(400)
            except Exception:
                try:
                    self.send_error(400)
                except Exception:
                    pass
            return

        if self._mpd_path(raw):
            self._serve_mpd(raw)
            return

        if raw.startswith('special://'):
            local_path = xbmcvfs.translatePath(raw)
            if raw.endswith('.mpd'):
                self._serve_mpd(raw)
                return

            if raw.endswith('.m3u8'):
                if os.path.exists(local_path):
                    try:
                        with open(local_path, 'rb') as f:
                            payload = f.read()
                    except Exception:
                        payload = None
                    if payload is not None:
                        self.send_response(200)
                        self.send_header('Content-Type', 'application/x-mpegURL')
                        self.send_header('Content-Length', str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                self.send_error(404)
                return


            if os.path.exists(local_path):
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.end_headers()
                with open(local_path, 'rb') as f:
                    self.wfile.write(f.read())
                return
        url = unquote(raw).replace('&amp;', '&')
        if not url.startswith(('http://', 'https://')):
            self.send_error(404)
            return

        subs_path = ''
        is_timedtext = '/api/timedtext' in url
        if is_timedtext:
            subs_path = _ProxyHandler._subs_cache_path(url)
            if subs_path and self._serve_cached_subs(subs_path):
                return
            if 'tlang=' in url and subs_path:
                job = _SUBS_TRANSLATE_JOBS.get(subs_path)
                if job is None:
                    job = _start_subtitle_translation(url, 429)
                if job is not None and not job['event'].is_set():
                    job['event'].wait(2.5)
                if self._serve_cached_subs(subs_path):
                    return

        max_attempts = 5
        backoff = (0.3, 0.6, 1.2, 2.4)
        # A subtitle track is optional, but the stream adapter waits for it
        # before the picture shows up. A rate limited timedtext request
        # (HTTP 429) therefore has to fail at once: spending the whole retry
        # budget there (4.5s of sleep) delays the video for nothing.
        if is_timedtext:
            max_attempts = 1
        for attempt in range(max_attempts):
            try:
                session = _upstream_session(url)

                headers = dict(_YT_HEADERS)
                if self._segment_headers:
                    for k, v in self._segment_headers.items():
                        headers[k] = v

                range_header = self.headers.get('Range')
                if range_header:
                    headers['Range'] = range_header
                headers['Accept-Encoding'] = 'identity'

                resp = session.get(
                    url, headers=headers,
                    timeout=10 if is_timedtext else 120, stream=True)
                do_retry = attempt < max_attempts - 1 and (
                    (resp.status_code in (403, 429)
                     and ('googlevideo.com' in url or 'youtube.com' in url))
                    or resp.status_code >= 500)
                if do_retry:
                    _log('Proxy HTTP {} retry {}/{} (Range: {})'.format(
                        resp.status_code, attempt + 1, max_attempts - 1, range_header or '-'))
                    resp.close()
                    time.sleep(backoff[attempt] if attempt < len(backoff) else 4.0)
                    continue
                if resp.status_code >= 400:
                    _log('Proxy segment HTTP {} (Range: {}) for {}'.format(
                        resp.status_code, range_header or '-', url[:140]), xbmc.LOGWARNING)
                playlist = (url.split('?', 1)[0].lower().endswith('.m3u8') or
                            'mpegurl' in (resp.headers.get(
                                'Content-Type') or '').lower())
                if (playlist and resp.status_code == 200 and _proxy_port
                        and netproxy.configured()):
                    try:
                        text = resp.content.decode('utf-8', 'replace')
                        content_type = (resp.headers.get('Content-Type')
                                        or 'application/vnd.apple.mpegurl')
                        final_url = resp.url or url
                    except Exception:
                        text = ''
                        content_type = 'application/vnd.apple.mpegurl'
                        final_url = url
                    resp.close()
                    body = (_rewrite_hls(text, final_url, _proxy_port)
                            if text else '').encode('utf-8')
                    try:
                        self.send_response(200 if text else 502)
                        self.send_header('Content-Type', content_type)
                        self.send_header('Content-Length', str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except ConnectionError:
                        pass
                    return
                if subs_path and resp.status_code == 200 and not range_header:
                    try:
                        payload = resp.content
                    except Exception:
                        payload = b''
                    ttml = subs_path.endswith('.ttml')
                    if not ttml:
                        payload = _sanitize_vtt_bytes(payload)
                    body = payload.lstrip()
                    good = (body.startswith((b'<?xml', b'<tt')) if ttml
                            else body.startswith(b'WEBVTT'))
                    if good:
                        self._store_cached_subs(subs_path, payload)
                    try:
                        self.send_response(200)
                        self.send_header(
                            'Content-Type',
                            'application/ttml+xml' if ttml else 'text/vtt')
                        self.send_header('Content-Length', str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                    except ConnectionError:
                        _log('Proxy client aborted during response (Range: {})'.format(
                            range_header or '-'))
                    finally:
                        resp.close()
                    return
                try:
                    self.send_response(resp.status_code)
                    with_lower = {k.lower() for k in resp.headers}
                    has_content_range = 'content-range' in with_lower
                    for key, value in resp.headers.items():
                        kl = key.lower()
                        if kl in ('transfer-encoding', 'connection',
                                  'content-encoding'):
                            continue
                        if not has_content_range and kl == 'content-length':
                            continue
                        self.send_header(key, value)
                    if not has_content_range:
                        self.send_header('Accept-Ranges', 'bytes')
                    self.end_headers()
                    for chunk in resp.iter_content(chunk_size=65536):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except ConnectionError:
                    # Client (Kodi/ISA) aborted the connection while we were
                    # forwarding — e.g. it gave up on the segment after the
                    # 403-retry backoff. Nothing to deliver, nothing to log.
                    _log('Proxy client aborted during response (Range: {})'.format(
                        range_header or '-'))
                    return
                finally:
                    resp.close()
                return
            except Exception as e:
                _log('Proxy segment error (attempt {}): {}'.format(attempt + 1, str(e)), xbmc.LOGERROR)
                if attempt < max_attempts - 1:
                    time.sleep(backoff[attempt] if attempt < len(backoff) else 4.0)
                    continue
                try:
                    self.send_error(502)
                except Exception:
                    pass
                _log('Proxy 502 after {} retries: {}'.format(max_attempts, url[:120]), xbmc.LOGERROR)


class _ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


# ---------------------------------------------------------------------------
# Shutdown hygiene: Kodi's Python invoker waits (up to 5s, then force-kills)
# for the resident interpreter to exit. Any non-daemon thread blocks that
# via threading._shutdown -> Kodi hangs ~20s on exit with the process stuck
# in Task Manager. We never rely on thread completion after playback, so
# EVERY thread in this interpreter is forced daemonic.
_orig_thread_init = threading.Thread.__init__


def _force_daemon_thread_init(self, *args, **kwargs):
    _orig_thread_init(self, *args, **kwargs)
    try:
        self.daemon = True
    except Exception:
        pass


threading.Thread.__init__ = _force_daemon_thread_init
# ---------------------------------------------------------------------------

_proxy_last_req = 0.0  # last time a client hit the proxy
_PROXY_IDLE_SECS = 120  # stop proxy after this much idle time w/o playback


def _proxy_idle_watchdog():
    """Daemon: shuts the local proxy down once playback stopped and no
    request arrived for _PROXY_IDLE_SECS - releases port/sockets so neither
    Kodi shutdown nor the next launch ever waits on them."""
    mon = xbmc.Monitor()
    pl = xbmc.Player()
    while not mon.abortRequested():
        if mon.waitForAbort(5):
            break
        try:
            playing = pl.isPlayingVideo()
        except Exception:
            playing = False
        if playing:
            continue
        try:
            idle = time.time() - _proxy_last_req
        except Exception:
            continue
        if idle > _PROXY_IDLE_SECS:
            break
    _cleanup_player('idle watchdog')


def _cleanup_player(reason):
    """Close proxy server + pooled session; log any surviving threads so a
    future shutdown hang is diagnosable from kodi.log."""
    global _proxy_server, _proxy_port
    try:
        names = sorted(t.name for t in threading.enumerate() if t.is_alive())
        _log('Cleanup ({}): live_threads={}'.format(reason, names))
    except Exception:
        pass
    srv = _proxy_server
    if srv:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        _proxy_server = None
        _proxy_port = None
        _log('Proxy stopped ({})'.format(reason))
    sess = getattr(_ProxyHandler, '_session', None)
    if sess:
        try:
            sess.close()
        except Exception:
            pass
        _ProxyHandler._session = None


import atexit as _atexit

_atexit.register(_cleanup_player, 'atexit')


_PROXY_PORT_FILE = os.path.join(ADDON_PROFILE, 'proxy_port.txt')


def _start_proxy(watchdog=True):
    global _proxy_server, _proxy_port, _proxy_last_req
    if _proxy_server:
        return _proxy_port

    _proxy_last_req = time.time()
    _proxy_port = _find_free_port()
    _proxy_server = _ThreadedHTTPServer(('127.0.0.1', _proxy_port), _ProxyHandler)
    t = threading.Thread(target=_proxy_server.serve_forever, daemon=True)
    t.start()
    if watchdog:
        w = threading.Thread(target=_proxy_idle_watchdog, daemon=True)
        w.start()
    _log('Proxy started on port {}'.format(_proxy_port))
    return _proxy_port


def start_shared_proxy():
    """Start the proxy once, from the service, and publish its port.

    Kodi's python invoker does not finish a script while any thread of its
    interpreter is alive: `CPythonInvoker::execute` spins in a 100 ms loop
    logging "waiting on thread" until the last one is gone. The proxy has to
    stay up for the whole clip, so starting it from the plugin kept that
    invocation open for the playback and the 120 s idle tail after it - and
    every navigation meanwhile opened a fresh interpreter (invoker 6, 7, 8,
    9, 10 in one log), which on a 32 bit box is exactly the kind of pressure
    that ends in a crash. The service lives for the whole session, so a thread
    started there costs nothing.

    No idle watchdog here: this proxy must outlive a clip and be reusable by
    the next one. `stop_shared_proxy` closes it when the service ends.
    """
    port = _start_proxy(watchdog=False)
    try:
        with open(_PROXY_PORT_FILE, 'w') as handle:
            handle.write(str(port))
    except Exception as exc:
        _log('shared proxy port not published: {}'.format(str(exc)[:80]),
             xbmc.LOGWARNING)
    return port


def stop_shared_proxy():
    global _proxy_server, _proxy_port
    try:
        os.remove(_PROXY_PORT_FILE)
    except Exception:
        pass
    _stop_proxy()


def shared_proxy_port():
    """Port of the service proxy, or None when it cannot be used.

    The port is read from the file the service published and confirmed with a
    request first, so a stale file (Kodi restarted, service not up yet) never
    points playback at a dead socket; the caller starts its own proxy then.
    """
    try:
        with open(_PROXY_PORT_FILE) as handle:
            port = int((handle.read() or '').strip())
    except Exception:
        return None
    try:
        import urllib.request as _ur
        opener = _ur.build_opener(_ur.ProxyHandler({}))
        with opener.open('http://127.0.0.1:{}/__tmdbm_ping'.format(port),
                         timeout=1) as resp:
            # The body, not just the status: a stale port may be taken by an
            # unrelated local server, and playback must not be sent there.
            if resp.status != 200 or resp.read(2) != b'ok':
                return None
    except Exception:
        return None
    return port


def _stop_proxy():
    global _proxy_server, _proxy_port
    if _proxy_server:
        _proxy_server.shutdown()
        _proxy_server = None
        _proxy_port = None


def _true_fps(url, declared=None, headers=None, timeout=15,
              init_range=None, after_index=None):
    """Measure the real frame rate from tfhd default sample duration.

    YouTube reports integer fps (24 for 23.976 content), and our MPD repeats
    it: Kodi picks 24.0 at start, then resyncs mid-play when the demuxer
    measures 23.976 (the 1-2s freeze ~9s in). Neither stts (empty in DASH
    init segments) nor SPS VUI timing (absent in YouTube encodes) is usable,
    but the first moof carries tfhd default_sample_duration, which combined
    with the video mdhd timescale gives the exact rate (24000/1001 here).
    Cross-checked against declared: full and half candidates, whichever lands
    within 2% wins. Returns '24000/1001', '24', etc., or None.
    """
    import math as _math
    try:
        session = _upstream_session(url)
        h = dict(_YT_HEADERS)
        for k, v in (headers or {}).items():
            if k.lower() not in ('user-agent', 'accept'):
                h[k] = v

        def _u32(buf, off):
            return struct.unpack('>I', buf[off:off + 4])[0]

        def _kids(buf, start, end):
            off = start
            while off + 8 <= end:
                size = _u32(buf, off)
                typ = buf[off + 4:off + 8].decode('latin1', 'replace')
                head = 8
                if size == 1:
                    if off + 16 > end:
                        return
                    size = struct.unpack('>Q', buf[off + 8:off + 16])[0]
                    head = 16
                if size == 0:
                    size = end - off
                if size < head or off + size > end:
                    return
                yield typ, off + head, off + size
                off += size

        def parse_timescale(data):
            for _typ, _ps, _pe in _kids(data, 0, len(data)):
                if _typ != 'moov':
                    continue
                for _t, tps, tpe in _kids(data, _ps, _pe):
                    if _t != 'trak':
                        continue
                    _handler = ''
                    _ts = 0
                    for _m, mps, mpe in _kids(data, tps, tpe):
                        if _m != 'mdia':
                            continue
                        for _d, dps, dpe in _kids(data, mps, mpe):
                            if _d == 'mdhd':
                                ver = data[dps]
                                tpos = dps + 20 if ver == 1 else dps + 12
                                if tpos + 4 <= dpe:
                                    _ts = _u32(data, tpos)
                            elif _d == 'hdlr' and dps + 12 <= dpe:
                                _handler = data[dps + 8:dps + 12].decode(
                                    'latin1', 'replace')
                        if _handler == 'vide' and _ts:
                            return _ts
                        if _handler == 'vide':
                            break
            return 0

        def parse_tfhd_duration(data):
            for _typ, _ps, _pe in _kids(data, 0, len(data)):
                if _typ != 'moof':
                    continue
                for _t, tps, tpe in _kids(data, _ps, _pe):
                    if _t != 'traf':
                        continue
                    for _u, ups, upe in _kids(data, tps, tpe):
                        if _u != 'tfhd':
                            continue
                        flags = (data[ups + 1] << 16) | (data[ups + 2] << 8) | data[ups + 3]
                        if not flags & 8:
                            continue
                        _p = ups + 8
                        if flags & 2:
                            _p += 4
                        if _p + 4 <= upe:
                            return _u32(data, _p)
            return 0

        timescale = 0
        duration = 0
        if init_range is not None and after_index is not None:
            try:
                if int(init_range.get('start', 0)) != 0:
                    raise ValueError('init range not at start')
                start = int(after_index) + 1
                ranges = (
                    'bytes={}-{}'.format(int(init_range.get('start', 0)),
                                         int(init_range['end'])),
                    'bytes={}-{}'.format(start, start + 65535),
                )

                def fetch_range(value):
                    hh = dict(h)
                    hh['Range'] = value
                    try:
                        resp = session.get(url, headers=hh, timeout=timeout,
                                           stream=True)
                        try:
                            return (resp.content
                                    if resp.status_code in (200, 206) else b'')
                        finally:
                            resp.close()
                    except Exception:
                        return b''

                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=2) as pool:
                    init_buf, moof_buf = list(pool.map(fetch_range, ranges))
                timescale = parse_timescale(init_buf)
                duration = parse_tfhd_duration(moof_buf)
            except Exception:
                timescale = 0
                duration = 0
        if not timescale or not duration:
            timescale = 0
            duration = 0
            buf = b''
            pos = 0
            chunk = 65536
            while (not timescale or not duration) and len(buf) < 262144:
                h['Range'] = 'bytes={}-{}'.format(pos, pos + chunk - 1)
                resp = session.get(url, headers=h, timeout=timeout, stream=True)
                if resp.status_code not in (200, 206):
                    resp.close()
                    break
                got = resp.raw.read(chunk + 1)
                resp.close()
                if not got:
                    break
                buf += got
                pos += len(got)
                for _typ, _ps, _pe in _kids(buf, 0, len(buf)):
                    if _typ == 'moov' and not timescale:
                        timescale = parse_timescale(buf)
                    elif _typ == 'moof' and not duration:
                        duration = parse_tfhd_duration(buf)
                    if timescale and duration:
                        break
                if len(got) < chunk:
                    break
        if not timescale or not duration:
            return None
        try:
            declared = float(declared)
        except (TypeError, ValueError):
            declared = 0
        best = None
        for num, den in ((timescale, duration), (timescale, 2 * duration)):
            val = num / float(den)
            if val < 19 or val > 65:
                continue
            if declared and abs(val - declared) / declared > 0.02:
                continue
            best = (val, num, den)
            break
        if best is None:
            return None
        val, num, den = best
        if abs(val - round(val)) < 0.005:
            return str(int(round(val)))
        gcd = _math.gcd(int(num), int(den))
        return '{}/{}'.format(int(num) // gcd, int(den) // gcd)
    except Exception as e:
        _log('fps probe failed: {}'.format(str(e)[:120]), xbmc.LOGWARNING)
        return None


def _discover_dash_ranges(url, headers=None, timeout=15):
    """Discover initRange/indexRange by walking top-level MP4 boxes (ftyp/moov/sidx).

    YouTube responses sometimes omit initRange/indexRange (and even bitrate).
    For gir=yes streams the layout is ftyp|moov|sidx|moof|mdat..., so the init
    segment is bytes 0..moov_end-1 and the sidx is the next box.
    Fetched in small 64KB chunks: large range requests are intermittently
    rejected by googlevideo (HTTP 403), so we never ask for more than a chunk.
    Returns ((init_start, init_end), (idx_start, idx_end)) or (None, None).
    """
    try:
        session = _upstream_session(url)
        h = dict(_YT_HEADERS)
        for k, v in (headers or {}).items():
            if k.lower() not in ('user-agent', 'accept'):
                h[k] = v
        buf = b''
        pos = 0
        chunk = 65536
        while len(buf) < 2097152:
            h['Range'] = 'bytes={}-{}'.format(pos, pos + chunk - 1)
            resp = session.get(url, headers=h, timeout=timeout, stream=True)
            if resp.status_code not in (200, 206):
                resp.close()
                time.sleep(0.5)
                resp = session.get(url, headers=h, timeout=timeout, stream=True)
            if resp.status_code not in (200, 206):
                resp.close()
                return None, None
            got = resp.raw.read(chunk + 1)
            resp.close()
            if not got:
                break
            buf += got
            if len(got) < chunk:
                break
            pos += len(got)
        if len(buf) < 64:
            return None, None
        moov_end = None
        sidx_off = None
        sidx_size = None
        off = 0
        n = len(buf)
        while off + 8 <= n:
            size = struct.unpack('>I', buf[off:off + 4])[0]
            typ = buf[off + 4:off + 8].decode('latin1', 'replace')
            if size == 1:
                if off + 16 > n:
                    break
                size = struct.unpack('>Q', buf[off + 8:off + 16])[0]
            if size == 0:
                size = n - off
            if size < 8 or off + size > n:
                break
            if typ == 'moov':
                moov_end = off + size
            elif typ == 'sidx' and sidx_off is None:
                sidx_off = off
                sidx_size = size
            off += size
        if moov_end is not None and sidx_off is not None and sidx_size:
            return (0, moov_end - 1), (sidx_off, sidx_off + sidx_size - 1)
    except Exception as e:
        _log('Range discovery failed: {}'.format(str(e)[:150]), xbmc.LOGWARNING)
    return None, None


_IOS_TS_UA = ('com.google.ios.youtube/20.20.7'
              ' (iPhone16,2; U; CPU iOS 18_5_0 like Mac OS X)')


_SESSION_PROXY = [None]


def _api_session():
    if _DIRECT_PLAYBACK[0]:
        return _direct_session()
    proxy = netproxy.configured()
    session = _ProxyHandler._session
    if session is None or _SESSION_PROXY[0] != proxy:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        session = _new_session(0)
        _ProxyHandler._session = session
        _SESSION_PROXY[0] = proxy
    return session


def _direct_session():
    session = _ProxyHandler._direct_session
    if session is None:
        import requests
        session = requests.Session()
        try:
            session.trust_env = False
        except Exception:
            pass
        _ProxyHandler._direct_session = session
    return session


def _upstream_session(url):
    """Proxied for images and subtitles; video only when that switch is on."""
    if _DIRECT_PLAYBACK[0]:
        return _direct_session()
    if (netproxy.configured() and not netproxy.video_enabled()
            and _is_video_url(url)):
        return _direct_session()
    return _api_session()


def _flip_ip_family_on_gate():
    """Auto mode: try the other address family while the gate is active.

    YouTube decides the anonymous gate on the address the request arrives from,
    and one device can present two of them (shared IPv4 through the router, its
    own IPv6). With the setting on auto the cheapest test is to switch family
    for the next attempt; when that attempt succeeds the family is remembered
    (config.learn_ip_family), so later sessions start with the working one.
    Returns True when a switch was applied. Never flips toward a family whose
    own gate bucket is still active, so two banned families cannot ping-pong.
    """
    try:
        import config
        if config.ip_family_setting() != config.IP_FAMILY_AUTO:
            _log('Anti-bot gate; IP family stays {} (pinned in settings)'.format(
                config.current_ip_family()), xbmc.LOGWARNING)
            return False
        current = config.current_ip_family()
        if current == config.IP_FAMILY_AUTO:
            target = 'ipv4' if config.family_reachable('ipv6', fresh=True) \
                else 'ipv6'
        else:
            target = 'ipv4' if current == 'ipv6' else 'ipv6'
        if not config.family_reachable(target, fresh=True):
            _log('Anti-bot gate; no other IP family is usable here (v4 {}, v6 {}), '
                 'the gate is not a family problem'.format(
                     config.family_reachable('ipv4', fresh=True),
                     config.family_reachable('ipv6', fresh=True)),
                 xbmc.LOGWARNING)
            return False
        if _gate_remaining(target) > 0:
            _log('Anti-bot gate; {} is also rate-limited right now, '
                 'staying on {}'.format(target, current), xbmc.LOGWARNING)
            return False
        config.force_ip_family(target)
        _log('Anti-bot gate; switched IP family {} -> {} for the next attempt'.format(
            current, target), xbmc.LOGWARNING)
        return True
    except Exception as exc:
        _log('IP family switch failed: {}'.format(str(exc)[:100]))
        return False


def _norm_fps(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _best_thumbnail(vd):
    thumbs = (((vd or {}).get('thumbnail') or {}).get('thumbnails') or [])
    best, area = '', -1
    for thumb in thumbs:
        if not isinstance(thumb, dict):
            continue
        url = str(thumb.get('url') or '')
        if not url:
            continue
        size = int(thumb.get('width') or 0) * int(thumb.get('height') or 0)
        if size >= area:
            area = size
            best = url
    return best


_VISITOR_CACHE = {'value': '', 'ts': 0.0}


def _visitor_data():
    """Visitor id for player requests; YouTube gates requests without one."""
    now = time.time()
    if _VISITOR_CACHE['value'] and now - _VISITOR_CACHE['ts'] < 86400:
        return _VISITOR_CACHE['value']
    try:
        import store as _store
        provider = _store.get_auth_provider() or {}
        visitor = str(provider.get('visitor_data') or '')
        if visitor:
            _VISITOR_CACHE.update(value=visitor, ts=now)
            return visitor
    except Exception:
        pass
    try:
        version = '7.20261201.16.00'
        try:
            from account import youtube_sync
            provider = youtube_sync.tv_provider() or {}
            version = str(provider.get('tv_client_version') or version)
            visitor = str(provider.get('visitor_data') or '')
            if visitor:
                _VISITOR_CACHE.update(value=visitor, ts=now)
                return visitor
        except Exception:
            pass
        body = {
            'context': {'client': {
                'clientName': 'TVHTML5',
                'clientVersion': version,
                'userAgent': _TV_UA,
            }},
        }
        headers = {
            'Content-Type': 'application/json',
            'User-Agent': _TV_UA,
            'X-YouTube-Client-Name': '7',
            'X-YouTube-Client-Version': version,
            'Origin': 'https://www.youtube.com',
        }
        r = _api_session().post(
            'https://www.youtube.com/youtubei/v1/guide?prettyPrint=false',
            data=json.dumps(body), headers=headers, timeout=15)
        visitor = str(((r.json() or {}).get('responseContext') or {}).get('visitorData') or '')
        if visitor:
            _VISITOR_CACHE.update(value=visitor, ts=now)
            return visitor
    except Exception as exc:
        _log('visitor data fetch failed: {}'.format(str(exc)[:100]),
             xbmc.LOGWARNING)
    return ''


_INNERTUBE_PLAYER_CLIENTS = (
    {
        'key': 'visionos',
        'name': '101',
        'version': '1.02',
        'context': {
            'clientName': 'VISIONOS',
            'clientVersion': '1.02',
            'deviceMake': 'Apple',
            'deviceModel': 'RealityDevice17,1',
            'osName': 'visionOS',
            'osVersion': '26.5.23O471',
        },
        'ua': ('Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) '
               'AppleWebKit/605.1.15 (KHTML, like Gecko) '
               'Version/26.0 Safari/605.1.15'),
        'origin': 'https://www.youtube.com',
    },
    {
        'key': 'ios',
        'name': '5',
        'version': '20.20.7',
        'params': '2AMB',
        'context': {
            'clientName': 'IOS',
            'clientVersion': '20.20.7',
            'deviceMake': 'Apple',
            'deviceModel': 'iPhone16,2',
            'osName': 'iPhone',
            'osVersion': '18.5.0.22F76',
        },
        'ua': 'com.google.ios.youtube/20.20.7 (iPhone16,2; U; CPU iOS 18_5_0 like Mac OS X;)',
        'origin': 'https://www.youtube.com',
    },
    {
        'key': 'android',
        'name': '3',
        'version': '20.10.38',
        'params': '2AMB',
        'context': {
            'clientName': 'ANDROID',
            'clientVersion': '20.10.38',
            'androidSdkVersion': 32,
            'osName': 'Android',
            'osVersion': '15',
        },
        'ua': 'com.google.android.youtube/20.10.38 (Linux; U; Android 15) gzip',
        'origin': 'https://www.youtube.com',
    },
)


def _extract_innertube_ios(video_id):
    """Pure-innertube extraction matching plugin.video.youtube's player clients.

    Uses the stored visitor id and tries the visionOS, iOS and ANDROID app
    clients in order; YouTube's anti-bot gate rejects requests without a
    visitor id and can gate one client while another still returns clean
    direct URLs.
    """
    import re as _re
    visitor = _visitor_data()
    body = None
    last_err = ''
    for client in _INNERTUBE_PLAYER_CLIENTS:
        cpn = ''.join(random.choice(
            'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_')
            for _ in range(16))
        ctx = dict(client['context'], userAgent=client['ua'])
        if visitor:
            ctx['visitorData'] = visitor
        payload = {
            'context': {
                'client': ctx,
                'user': {'lockedSafetyMode': False},
                'request': {'useSsl': True},
            },
            'cpn': cpn,
            'videoId': video_id,
            'contentCheckOk': True,
            'racyCheckOk': True,
            'playbackContext': {
                'contentPlaybackContext': {'html5Preference': 'HTML5_PREF_WANTS'},
            },
        }
        if client.get('params'):
            payload['params'] = client['params']
        headers = {
            'Origin': client['origin'],
            'User-Agent': client['ua'],
            'X-YouTube-Client-Name': client['name'],
            'X-YouTube-Client-Version': client['version'],
            'Content-Type': 'application/json',
        }
        if visitor:
            headers['X-Goog-Visitor-Id'] = visitor
        try:
            r = _api_session().post(
                'https://www.youtube.com/youtubei/v1/player?prettyPrint=false',
                data=json.dumps(payload), headers=headers, timeout=20)
            candidate = r.json()
        except Exception as exc:
            last_err = '{} request failed: {}'.format(client['key'], str(exc)[:100])
            _log('innertube {}'.format(last_err), xbmc.LOGWARNING)
            continue
        status = ((candidate.get('playabilityStatus') or {}).get('status') or '')
        if status != 'OK':
            reason = (candidate.get('playabilityStatus') or {}).get('reason') or ''
            last_err = 'playability {} {}'.format(status, reason)[:120]
            _log('innertube {} failed: {}'.format(client['key'], last_err),
                 xbmc.LOGWARNING)
            continue
        body = candidate
        break
    if body is None:
        raise Exception(last_err or 'innertube extraction failed')
    vd = body.get('videoDetails') or {}
    sd = body.get('streamingData') or {}
    raw = list(sd.get('formats') or []) + list(sd.get('adaptiveFormats') or [])
    formats = []
    for f in raw:
        if not f.get('url'):
            continue  # signatureCipher needs JS deciphering - skip
        mime = f.get('mimeType', '')
        m = _re.search(r'codecs="([^"]+)"', mime)
        codecs = m.group(1) if m else ''
        kind = mime.split('/', 1)[0]
        sub = (mime.split('/', 1)[1].split(';')[0].strip() if '/' in mime else '')
        fmt = {
            'format_id': str(f.get('itag')),
            'url': f['url'],
            'width': f.get('width', 0) or 0,
            'height': f.get('height', 0) or 0,
            'fps': _norm_fps(f.get('fps')),
            'bitrate': f.get('bitrate'),
            'ext': sub,
            'protocol': 'https',
        }
        color = f.get('colorInfo') or {}
        if (str(color.get('primaries') or '') in ('BT.2020', 'SMPTE_ST_432')
                or str(color.get('transferCharacteristics') or '') in
                ('PQ', 'SMPTE_ST_2084', 'HLG', 'ARIB_STD_B67')):
            fmt['hdr'] = True
        if f.get('contentLength'):
            fmt['filesize'] = int(f['contentLength'])
        if f.get('approxDurationMs'):
            try:
                fmt['duration'] = int(int(f['approxDurationMs']) / 1000)
            except Exception:
                pass
        ir = f.get('indexRange')
        ini = f.get('initRange')
        if ir and ini:
            fmt['indexRange'] = {'start': int(ir['start']), 'end': int(ir['end'])}
            fmt['initRange'] = {'start': int(ini['start']), 'end': int(ini['end'])}
        if ',' in codecs:
            # Muxed format (e.g. itag 18): keep both codecs for fallback paths
            vc, _, ac = codecs.partition(',')
            fmt['container'] = sub
            fmt['vcodec'] = vc.strip()
            fmt['acodec'] = ac.strip()
        elif kind == 'video' and sub == 'mp4':
            fmt['container'] = 'mp4_dash'
            fmt['vcodec'] = codecs or 'unknown'
            fmt['acodec'] = 'none'
        elif kind == 'audio' and sub == 'mp4':
            fmt['container'] = 'm4a_dash'
            fmt['vcodec'] = 'none'
            fmt['acodec'] = codecs or 'unknown'
            # Audio track role: '.4' = original/main, '.3' = dub,
            # '.6' = secondary, '.0' = descriptive (yt-dlp convention).
            at_id = (f.get('audioTrack') or {}).get('id') or ''
            fmt['_arole'] = at_id.rsplit('.', 1)[-1] if '.' in at_id else '4'
        elif kind == 'video' and sub == 'webm':
            # VP9 - only used when the user caps at 4K (no h264 exists >1080p)
            fmt['container'] = 'webm_dash'
            fmt['vcodec'] = codecs or 'vp9'
            fmt['acodec'] = 'none'
        else:
            continue  # webm/vp9 etc - not used by our MPD pipeline
        formats.append(fmt)
    if not formats:
        ps = body.get('playabilityStatus') or {}
        raise Exception('playability {} {} no usable formats'.format(
            status, (ps.get('reason') or ''))[:160])
    # Original audio only: when the response carries multiple audio tracks
    # (original + dubs), keep exclusively the original/main ones.
    orig_audio = [f for f in formats
                  if f.get('container') == 'm4a_dash' and f.get('_arole') == '4']
    if orig_audio:
        kept = set(id(f) for f in orig_audio)
        formats = [f for f in formats
                   if f.get('container') != 'm4a_dash' or id(f) in kept]
    return {
        'formats': formats,
        'title': vd.get('title'),
        'duration': int(vd.get('lengthSeconds') or 0),
        'manifest_url': sd.get('hlsManifestUrl'),
        'is_live': bool(vd.get('isLive') or
                        (vd.get('isLiveContent') and not vd.get('isPostLiveDvr'))),
        'thumbnail': _best_thumbnail(vd),
        'captions': _collect_captions(body),
        'audio_language': _detect_audio_language(body),
        'caption_tracks': _raw_caption_tracks(body),
    }


def _fast_extract(video_id):
    """Try the innertube ios_testsuite fast path; verify servability.
    Returns data dict or None (caller falls back to yt-dlp rotation)."""
    try:
        data = _extract_innertube_ios(video_id)
    except Exception as e:
        _log('innertube fast path failed: {}'.format(str(e)[:150]), xbmc.LOGWARNING)
        return None
    n = len(data.get('formats', []))
    ok, bad = _check_urls_servable(data)
    if not ok:
        _log('innertube URLs tainted on {}; discarding'.format(bad), xbmc.LOGWARNING)
        return None
    _log('innertube OK: {} formats, servable'.format(n))
    return data


_TV_UA = ('Mozilla/5.0 (Linux armeabi-v7a; Android 7.1.2; Fire OS 6.0) '
          'Cobalt/22.lts.3.306369-gold (unlike Gecko) v8/8.8.278.8-jit gles '
          'Starboard/13, Amazon_ATV_mediatek8695_2019/NS6294 '
          '(Amazon, AFTMM, Wireless) com.amazon.firetv.youtube/22.3.r2.v66.0')


def _account_connected():
    try:
        from account import youtube_sync
        return bool(youtube_sync.status().get('connected'))
    except Exception:
        return False


def _extract_innertube_tv_auth(video_id):
    """Last resort extraction with the linked YouTube TV account.

    Only reached when the anonymous client is rejected by YouTube's anti bot
    gate, which is an IP level decision. The TV client pair is the one already
    discovered at activation time, so no credential is embedded here. The
    returned dict has the same shape as _extract_innertube_ios, so the MPD
    builder, the progressive fallback and the resolution cap are untouched.
    """
    import re as _re
    import requests as _rq
    import store as _store
    from account import youtube_sync
    provider = youtube_sync.tv_provider()
    token = youtube_sync.access_token()
    page_id = (_store.get_oauth_token() or {}).get('page_id') or ''
    version = provider.get('tv_client_version') or '7.20260901.15.00'
    visitor_data = provider.get('visitor_data') or ''
    payload = {
        'context': {
            'client': {
                'clientName': 'TVHTML5',
                'clientVersion': version,
                'clientScreen': 'WATCH',
                'userAgent': _TV_UA,
                'browserName': 'Cobalt',
                'browserVersion': '22.lts.3.306369-gold',
                'tvAppInfo': {'appQuality': 'TV_APP_QUALITY_FULL_ANIMATION',
                              'zylonLeftNav': True},
                'webpSupport': False,
                'animatedWebpSupport': True,
                'visitorData': visitor_data,
            },
            'user': {'lockedSafetyMode': False},
        },
        'videoId': video_id,
        'contentCheckOk': True,
        'racyCheckOk': True,
    }
    if page_id:
        payload['context']['user']['pageId'] = page_id
    headers = {
        'Authorization': 'Bearer {}'.format(token),
        'Origin': 'https://www.youtube.com',
        'Referer': 'https://www.youtube.com/tv',
        'User-Agent': _TV_UA,
        'X-Youtube-Client-Name': '7',
        'X-Youtube-Client-Version': version,
        'Content-Type': 'application/json',
    }
    if visitor_data:
        headers['X-Goog-Visitor-Id'] = visitor_data
    if page_id:
        headers['X-Goog-Pageid'] = page_id
    r = _api_session().post('https://www.youtube.com/youtubei/v1/player?prettyPrint=false',
                              data=json.dumps(payload), headers=headers, timeout=25)
    body = r.json()
    status = ((body.get('playabilityStatus') or {}).get('status') or '')
    if status != 'OK':
        reason = (body.get('playabilityStatus') or {}).get('reason') or ''
        raise Exception('playability {} {}'.format(status, reason)[:120])
    vd = body.get('videoDetails') or {}
    sd = body.get('streamingData') or {}
    raw = list(sd.get('formats') or []) + list(sd.get('adaptiveFormats') or [])
    formats = []
    for f in raw:
        if not f.get('url'):
            continue
        mime = f.get('mimeType', '')
        match = _re.search(r'codecs="([^"]+)"', mime)
        codecs = match.group(1) if match else ''
        kind = mime.split('/', 1)[0]
        sub = mime.split('/', 1)[1].split(';')[0].strip() if '/' in mime else ''
        fmt = {
            'format_id': str(f.get('itag')),
            'url': f['url'],
            'width': f.get('width', 0) or 0,
            'height': f.get('height', 0) or 0,
            'fps': _norm_fps(f.get('fps')),
            'bitrate': f.get('bitrate') or f.get('averageBitrate'),
            'ext': sub,
            'protocol': 'https',
        }
        color = f.get('colorInfo') or {}
        if (str(color.get('primaries') or '') in ('BT.2020', 'SMPTE_ST_432')
                or str(color.get('transferCharacteristics') or '') in
                ('PQ', 'SMPTE_ST_2084', 'HLG', 'ARIB_STD_B67')):
            fmt['hdr'] = True
        if f.get('contentLength'):
            fmt['filesize'] = int(f['contentLength'])
        if f.get('approxDurationMs'):
            try:
                fmt['duration'] = int(int(f['approxDurationMs']) / 1000)
            except Exception:
                pass
        ir = f.get('indexRange')
        ini = f.get('initRange')
        if ir and ini:
            fmt['indexRange'] = {'start': int(ir['start']), 'end': int(ir['end'])}
            fmt['initRange'] = {'start': int(ini['start']), 'end': int(ini['end'])}
        if ',' in codecs:
            vc, _, ac = codecs.partition(',')
            fmt['container'] = sub
            fmt['vcodec'] = vc.strip()
            fmt['acodec'] = ac.strip()
        elif kind == 'video' and sub == 'mp4':
            fmt['container'] = 'mp4_dash'
            fmt['vcodec'] = codecs or 'unknown'
            fmt['acodec'] = 'none'
        elif kind == 'audio' and sub == 'mp4':
            fmt['container'] = 'm4a_dash'
            fmt['vcodec'] = 'none'
            fmt['acodec'] = codecs or 'unknown'
            at_id = (f.get('audioTrack') or {}).get('id') or ''
            fmt['_arole'] = at_id.rsplit('.', 1)[-1] if '.' in at_id else '4'
        else:
            continue
        formats.append(fmt)
    if not formats:
        raise Exception('TV client returned no usable format')
    orig_audio = [f for f in formats
                  if f.get('container') == 'm4a_dash' and f.get('_arole') == '4']
    if orig_audio:
        kept = set(id(f) for f in orig_audio)
        formats = [f for f in formats
                   if f.get('container') != 'm4a_dash' or id(f) in kept]
    _log('authenticated TV extraction OK: {} formats'.format(len(formats)))
    return {
        'formats': formats,
        'title': vd.get('title'),
        'duration': int(vd.get('lengthSeconds') or 0),
        'manifest_url': sd.get('hlsManifestUrl'),
        'is_live': bool(vd.get('isLive') or
                        (vd.get('isLiveContent') and not vd.get('isPostLiveDvr'))),
        'thumbnail': _best_thumbnail(vd),
        'captions': _collect_captions(body),
        'audio_language': _detect_audio_language(body),
        'caption_tracks': _raw_caption_tracks(body),
        'authenticated': True,
    }


def _authenticated_extract(video_id):
    """Run the TV extraction and keep it only when the URLs really serve."""
    try:
        data = _extract_innertube_tv_auth(video_id)
    except Exception as exc:
        _log('authenticated extraction failed: {}'.format(str(exc)[:150]),
             xbmc.LOGWARNING)
        return None
    try:
        ok, bad = _check_urls_servable(data)
    except Exception:
        ok = False
    if not ok:
        _log('authenticated URLs tainted on {}; discarding'.format(bad),
             xbmc.LOGWARNING)
        return None
    return data


_TMDB_API_KEY = '8ad3c21a92a64da832c559d58cc63ab4'

SUBTITLE_OFF = 0
SUBTITLE_ORIGINAL = 1
SUBTITLE_PREFERRED = 2
# Mirrors the Content language enum in settings.xml. Kept local so this module
# never depends on the browsing package.
_CONTENT_LANGUAGES = ('pt-PT', 'pt-BR', 'en', 'es', 'fr', 'de', 'it', 'nl',
                      'ro', 'tr', 'ja', 'ko')


def _subtitle_setting(name, default=''):
    """A playback setting straight from the settings file.

    These are flipped in the settings dialog while the add-on is running. The
    add-on object keeps what it read when its interpreter was created, and the
    snapshot published by the service is only refreshed on a settings event, so
    both can still answer with the value from before the change - which is why
    enabling subtitles (or switching to the preferred language) used to need a
    Kodi restart.
    """
    try:
        import config as _cfg
        return _cfg.file_setting(name, default)
    except Exception:
        return _get_setting(name, default)


def _subtitle_mode():
    raw = str(_subtitle_setting('subtitles', '') or '').strip().lower()
    if raw in ('original', '1'):
        return SUBTITLE_ORIGINAL
    if raw in ('preferred language', 'preferred', '2'):
        return SUBTITLE_PREFERRED
    try:
        return int(raw) if int(raw) in (SUBTITLE_ORIGINAL, SUBTITLE_PREFERRED) else SUBTITLE_OFF
    except (TypeError, ValueError):
        return SUBTITLE_OFF


def _subs_format():
    raw = str(_subtitle_setting('subs_format', '') or '').strip().lower()
    return 'ttml' if raw == 'ttml' else 'vtt'


def _video_codec_pref():
    raw = str(_subtitle_setting('video_codec', '') or '').strip().lower()
    return raw if raw in ('auto', 'h264', 'vp9', 'av1') else 'auto'


def _allow_hdr():
    raw = str(_subtitle_setting('allow_hdr', 'true') or '').strip().lower()
    return raw in ('true', '1', 'on', 'yes')


def _preferred_subtitle_lang():
    custom = str(_subtitle_setting('subtitle_language', '') or '').strip().replace('_', '-')
    if not custom:
        custom = str(_subtitle_setting('content_language_custom', '') or '').strip().replace('_', '-')
    if not custom:
        raw = str(_subtitle_setting('content_language', '') or '').strip()
        if raw in _CONTENT_LANGUAGES:
            custom = raw
        else:
            try:
                index = int(raw)
                if 0 <= index < len(_CONTENT_LANGUAGES):
                    custom = _CONTENT_LANGUAGES[index]
            except (TypeError, ValueError):
                custom = 'en'
    return custom or 'en'


def _subtitle_label(track):
    name = ((track or {}).get('name') or {})
    if isinstance(name.get('simpleText'), str) and name['simpleText']:
        return name['simpleText']
    runs = name.get('runs') or []
    label = ''.join(str(run.get('text') or '') for run in runs
                    if isinstance(run, dict)).strip()
    if label:
        return label
    return (track or {}).get('languageCode') or ''


def _subtitle_url(track, translate_to='', fmt=None):
    base = (track or {}).get('baseUrl') or ''
    if not base:
        return ''
    base = base.replace('&amp;', '&')
    if 'xosf' in base:
        parts = [part for part in base.split('&') if not part.startswith('xosf=')]
        base = '&'.join(parts)
    joiner = '&' if '?' in base else '?'
    url = '{}{}fmt={}'.format(base, joiner, fmt or _subs_format())
    if translate_to:
        url = '{}&tlang={}'.format(url, translate_to)
    return url


_SUBS_PROBE_TIMEOUT = 2.5
_SUBS_PROBE_SEEN = {}
_SUBS_TRANSLATE_JOBS = {}
_SUBS_TRANSLATE_LOCK = threading.Lock()


def _start_subtitle_translation(url, status=429):
    """Build a translated caption track in the background.

    Runs in the shared proxy process: a thread started by the plugin
    invocation would keep Kodi waiting on that interpreter to finish.
    """
    try:
        path = _ProxyHandler._subs_cache_path(url)
        if not path:
            return None
    except Exception:
        return None
    with _SUBS_TRANSLATE_LOCK:
        job = _SUBS_TRANSLATE_JOBS.get(path)
        if job is not None and not job['event'].is_set():
            return job
        try:
            if (os.path.isfile(path) and os.path.getsize(path)
                    and time.time() - os.path.getmtime(path)
                    <= _ProxyHandler._SUBS_CACHE_TTL):
                job = {'event': threading.Event(), 'ok': True}
                job['event'].set()
                return job
        except OSError:
            pass
        event = threading.Event()
        job = {'event': event, 'ok': False}
        _SUBS_TRANSLATE_JOBS[path] = job
        if len(_SUBS_TRANSLATE_JOBS) > 32:
            for key in [k for k, v in _SUBS_TRANSLATE_JOBS.items()
                        if v['event'].is_set() and k != path][:16]:
                _SUBS_TRANSLATE_JOBS.pop(key, None)

    def worker():
        try:
            job['ok'] = bool(_translate_subtitle_fallback(url, status))
        except Exception:
            job['ok'] = False
        finally:
            event.set()

    threading.Thread(target=worker, name='tmdbm-sub-translate',
                     daemon=True).start()
    return job


def _warm_subtitle_translation(url, status=429):
    """Hand the translation to the shared proxy without waiting for it."""
    try:
        port = shared_proxy_port()
        if not port:
            return False
        from urllib.parse import quote
        target = 'http://127.0.0.1:{}/__tmdbm_subs_warm?url={}'.format(
            port, quote(url, safe=''))
        resp = _direct_session().get(target, timeout=1.5)
        return resp.status_code == 200
    except Exception:
        return False


def _store_probed_subs(url, payload):
    """Write a probed track into the proxy subtitle cache."""
    try:
        path = _ProxyHandler._subs_cache_path(url)
        if not path:
            return
        if not path.endswith('.ttml'):
            payload = _sanitize_vtt_bytes(payload)
        tmp_path = path + '.tmp'
        with open(tmp_path, 'wb') as handle:
            handle.write(payload)
        os.replace(tmp_path, path)
        _ProxyHandler._prune_subs_cache()
    except Exception as exc:
        _log('subtitle probe cache failed: {}'.format(str(exc)[:120]))


def _strip_url_param(url, name):
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k != name]
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def _translate_texts_individual(texts, source_lang, target_lang):
    """Translate texts one by one; fallback when a block loses line breaks."""
    from urllib.parse import quote, urlencode
    src = str(source_lang or '').split('-')[0].lower() or 'auto'
    dst = str(target_lang or '').split('-')[0].lower() or 'en'
    if not texts:
        return []
    endpoint = ('https://translate.googleapis.com/translate_a/t'
                '?client=gtx&sl={}&tl={}'.format(quote(src), quote(dst)))
    headers = {
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/131.0.0.0 Safari/537.36'),
        'Content-Type': 'application/x-www-form-urlencoded',
    }
    translated = []
    session = _api_session()
    pos = 0
    while pos < len(texts):
        chunk = []
        size = 0
        while (pos < len(texts) and len(chunk) < 32
               and (size + len(texts[pos]) < 2500 or not chunk)):
            chunk.append(texts[pos])
            size += len(texts[pos]) + 8
            pos += 1
        body = urlencode([('q', text) for text in chunk]).encode('utf-8')
        result = None
        try:
            resp = session.post(endpoint, data=body, headers=headers, timeout=12)
            if resp.status_code == 200:
                result = resp.json()
            else:
                _log('subtitle translate HTTP {}'.format(resp.status_code),
                     xbmc.LOGWARNING)
        except Exception as exc:
            _log('subtitle translate failed: {}'.format(str(exc)[:100]),
                 xbmc.LOGWARNING)
        if isinstance(result, list) and len(result) == len(chunk):
            for item in result:
                if isinstance(item, list):
                    item = item[0] if item else ''
                elif isinstance(item, dict):
                    item = item.get('trans') or item.get('text') or ''
                translated.append(str(item or '').replace('\r', ''))
        else:
            translated.extend(chunk)
    return translated


def _translate_subtitle_cues(texts, source_lang, target_lang):
    """Translate caption units with surrounding context.

    Units are sent as newline separated blocks so Google sees the whole
    sentence and keeps each unit on its own line; separate blocks run in
    parallel. A block whose answer loses the line split is retried unit by
    unit, so the mapping back to cues is never guessed.
    """
    from urllib.parse import quote, urlencode
    src = str(source_lang or '').split('-')[0].lower() or 'auto'
    dst = str(target_lang or '').split('-')[0].lower() or 'en'
    if not texts:
        return []
    endpoint = ('https://translate.googleapis.com/translate_a/single'
                '?client=gtx&sl={}&tl={}&dt=t'.format(quote(src), quote(dst)))
    headers = {
        'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                       'AppleWebKit/537.36 (KHTML, like Gecko) '
                       'Chrome/131.0.0.0 Safari/537.36'),
        'Content-Type': 'application/x-www-form-urlencoded',
    }
    blocks = []
    current = []
    size = 0
    for text in texts:
        if current and (size + len(text) > 700 or len(current) >= 12):
            blocks.append(current)
            current = []
            size = 0
        current.append(text)
        size += len(text) + 1
    if current:
        blocks.append(current)

    session = _api_session()

    def run(block):
        try:
            body = urlencode({'q': '\n'.join(block)}).encode('utf-8')
            resp = session.post(endpoint, data=body, headers=headers, timeout=15)
            if resp.status_code != 200:
                return None
            data = resp.json()
            if not isinstance(data, list) or not data:
                return None
            out = ''.join(str(seg[0] or '') for seg in (data[0] or [])
                          if isinstance(seg, list) and seg)
            lines = out.replace('\r', '').split('\n')
            if len(lines) == len(block):
                return lines
        except Exception as exc:
            _log('subtitle translate block failed: {}'.format(str(exc)[:100]),
                 xbmc.LOGWARNING)
        return None

    if len(blocks) == 1:
        results = [run(blocks[0])]
    else:
        from concurrent.futures import ThreadPoolExecutor
        try:
            with ThreadPoolExecutor(max_workers=min(4, len(blocks))) as pool:
                results = list(pool.map(run, blocks))
        except Exception:
            results = [None] * len(blocks)
    translated = []
    for block, lines in zip(blocks, results):
        if lines is None:
            translated.extend(_translate_texts_individual(block, source_lang, target_lang))
        else:
            translated.extend(lines)
    return translated


def _translate_vtt_text(text, source_lang, target_lang):
    import re as _re
    from html import unescape
    raw = str(text or '').lstrip('\ufeff')
    blocks = _re.split(r'(?:\r?\n){2,}', raw.strip('\r\n '))
    cues = []
    header = []
    prev_last = ''
    for block in blocks:
        lines = block.splitlines()
        timing = next((i for i, line in enumerate(lines) if '-->' in line), None)
        if timing is None:
            if not cues and not header:
                head = [ln for ln in lines if ln.strip()]
                if head:
                    header = head
            continue
        timing_line, duration = _vtt_timing(lines[timing])
        if not timing_line or duration <= 0.05:
            continue
        parts = []
        for line in lines[timing + 1:]:
            if not line.strip():
                continue
            value = _clean_caption_line(line)
            if value and (not parts or parts[-1] != value):
                parts.append(value)
        if prev_last and parts and parts[0] == prev_last:
            parts = parts[1:]
        if not parts:
            continue
        prev_last = parts[-1]
        try:
            start = _vtt_seconds(timing_line.split('-->', 1)[0].strip())
        except Exception:
            start = 0.0
        cues.append({'timing': timing_line, 'start': start,
                     'end': start + duration, 'lines': parts})

    def starts_lower(value):
        return bool(_re.match(r'[a-z\u00df-\u00ff\u0100-\u024f]', value or ''))

    def ends_terminal(value):
        return bool(_re.search(r'[.!?]["\u201d\u2019\']?\s*$', value or ''))

    units = []
    for cue_index, cue in enumerate(cues):
        joined = False
        if units:
            previous = units[-1]
            last_cue = cues[previous['cue_indices'][-1]]
            last_line = last_cue['lines'][-1]
            gap = cue['start'] - last_cue['end']
            starts_lower_now = starts_lower(cue['lines'][0])
            previous_open = ((not ends_terminal(last_line))
                             or last_line.endswith('...'))
            previous_continues = (bool(_re.search(r'[,;:\-\u2013\u2014]$', last_line))
                                  or last_line.endswith('...'))
            if (gap <= 6.0
                    and (starts_lower_now
                         or (gap <= 1.5 and previous_open and previous_continues))):
                previous['cue_indices'].append(cue_index)
                joined = True
        if not joined:
            units.append({'cue_indices': [cue_index]})

    unit_texts = []
    for unit in units:
        pieces = []
        mapping = []
        for cue_index in unit['cue_indices']:
            for line_index, line in enumerate(cues[cue_index]['lines']):
                pieces.append(line)
                mapping.append((cue_index, line_index,
                                max(1, len(line.split()))))
        unit['text'] = ' '.join(pieces)
        unit['mapping'] = mapping
        unit_texts.append(unit['text'])

    translated_units = _translate_subtitle_cues(unit_texts, source_lang, target_lang)

    def split_by_weights(value, weights):
        words = str(value or '').split()
        count = len(weights)
        if count <= 1:
            return [' '.join(words)]
        total = sum(weights) or count
        if len(words) <= count:
            return [' '.join(words)] + [''] * (count - 1)
        pieces = []
        start = 0
        acc = 0
        for index, weight in enumerate(weights):
            acc += weight
            if index == count - 1:
                end = len(words)
            else:
                target = int(round(len(words) * acc / float(total)))
                max_end = len(words) - (count - index - 1)
                target = max(start + 1, min(target, max_end))
                best = None
                for candidate in range(max(start + 1, target - 2),
                                       min(max_end - 1, target + 2) + 1):
                    if _re.search(r'(\.\.\.|[.!?\u2026,;:])["\u201d\u2019\']?$',
                                  words[candidate - 1]):
                        if best is None or abs(candidate - target) < abs(best - target):
                            best = candidate
                end = best if best is not None else target
                end = max(start + 1, min(end, max_end))
            pieces.append(' '.join(words[start:end]))
            start = end
        return pieces

    per_cue = [{} for _ in cues]
    for unit, translated in zip(units, translated_units):
        weights = [weight for _, _, weight in unit['mapping']]
        pieces = split_by_weights(translated, weights)
        for (cue_index, line_index, _), piece in zip(unit['mapping'], pieces):
            cleaned = _clean_caption_line(unescape(str(piece or '').strip()))
            if cleaned:
                per_cue[cue_index][line_index] = cleaned

    out = []
    if header and any('WEBVTT' in ln.upper() for ln in header):
        out.append('\n'.join(header))
    else:
        out.append('WEBVTT')
    for index, cue in enumerate(cues):
        mapped = per_cue[index]
        if mapped:
            lines_out = [mapped[li] for li in range(len(cue['lines']))
                         if mapped.get(li)]
        else:
            lines_out = list(cue['lines'])
        lines_out = [value for i, value in enumerate(lines_out)
                     if value and (i == 0 or lines_out[i - 1] != value)]
        if not lines_out:
            continue
        out.append(cue['timing'] + '\n' + '\n'.join(lines_out))
    return '\n\n'.join(out) + '\n'


def _translate_subtitle_fallback(url, status=0):
    """Build the translated VTT locally when YouTube's tlang answers 429."""
    from urllib.parse import urlsplit, parse_qsl
    try:
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        target = query.get('tlang') or ''
        if not target or query.get('fmt') == 'ttml':
            return False
        base = _strip_url_param(_strip_url_param(url, 'tlang'), 'fmt')
        source_url = _subtitle_url({'baseUrl': base}, '', 'vtt')
        source_lang = query.get('lang') or ''
    except Exception:
        return False
    payload = None
    try:
        cached = _ProxyHandler._subs_cache_path(source_url)
        if cached and os.path.isfile(cached) and os.path.getsize(cached):
            with open(cached, 'rb') as handle:
                payload = handle.read()
    except Exception:
        payload = None
    if not payload:
        try:
            resp = _api_session().get(source_url, headers=_YT_HEADERS, timeout=8)
            if resp.status_code == 200 and resp.content.lstrip().startswith(b'WEBVTT'):
                payload = resp.content
                _store_probed_subs(source_url, payload)
        except Exception as exc:
            _log('subtitle fallback source failed: {}'.format(str(exc)[:100]),
                 xbmc.LOGWARNING)
    if not payload:
        return False
    try:
        translated = _translate_vtt_text(
            payload.decode('utf-8', 'replace'), source_lang, target)
        data = translated.encode('utf-8')
        if not data.lstrip().startswith(b'WEBVTT'):
            return False
        _store_probed_subs(url, data)
        _log('subtitle probe: translated {} via fallback (YouTube HTTP {})'.format(
            target, status), xbmc.LOGINFO, always=True)
        return True
    except Exception as exc:
        _log('subtitle fallback failed: {}'.format(str(exc)[:100]),
             xbmc.LOGWARNING)
        return False


def _probe_subtitle_track(url):
    """True when YouTube really serves this caption track.

    A translated track (`tlang=`) is rate limited (HTTP 429) far more often
    than the original one, and listing a track that cannot be downloaded is
    worse than not listing it: it appears in Kodi's subtitle menu and then
    draws nothing while the original track of the same video works. The body
    is written into the proxy subtitle cache, so the fetch inputstream.adaptive
    makes for it at playback is a cache hit and costs nothing extra.
    """
    if not url:
        return False
    if url in _SUBS_PROBE_SEEN:
        return _SUBS_PROBE_SEEN[url]
    # Already downloaded earlier (rewatch, or the proxy cached it): no request,
    # the track is known to work and playback will hit the same cache entry.
    try:
        cached = _ProxyHandler._subs_cache_path(url)
        if (cached and os.path.isfile(cached) and os.path.getsize(cached)
                and time.time() - os.path.getmtime(cached)
                <= _ProxyHandler._SUBS_CACHE_TTL):
            _SUBS_PROBE_SEEN[url] = True
            return True
    except OSError:
        pass
    ok = False
    try:
        resp = _api_session().get(url, headers=_YT_HEADERS,
                                  timeout=_SUBS_PROBE_TIMEOUT, stream=True)
        status = resp.status_code
        try:
            payload = resp.content if status == 200 else b''
        finally:
            resp.close()
        body = payload.strip()
        if 'fmt=ttml' in url:
            ok = body.startswith((b'<?xml', b'<tt'))
        else:
            ok = body.startswith(b'WEBVTT')
        if ok:
            _store_probed_subs(url, payload)
        elif 'tlang=' in url and 'fmt=ttml' not in url:
            if (_warm_subtitle_translation(url, status)
                    or _translate_subtitle_fallback(url, status)):
                ok = True
        if not ok:
            _log('subtitle probe: translated track unavailable (HTTP {}), '
                 'not listed'.format(status), xbmc.LOGWARNING,
                 always=True)
    except Exception as exc:
        _log('subtitle probe failed: {}'.format(str(exc)[:120]),
             xbmc.LOGWARNING)
    _SUBS_PROBE_SEEN[url] = ok
    return ok


def _detect_audio_language(body):
    """Original spoken language of the clip, ignoring auto-dubbed tracks."""
    try:
        sd = (body or {}).get('streamingData') or {}
        first = ''
        for fmt in sd.get('adaptiveFormats') or []:
            if not str(fmt.get('mimeType') or '').startswith('audio/'):
                continue
            track = fmt.get('audioTrack') or {}
            if track.get('isAutoDubbed'):
                continue
            tid = str(track.get('id') or '')
            if '.' in tid:
                lang, role = tid.rsplit('.', 1)
            else:
                lang, role = tid, ''
            if not lang:
                continue
            if role == '4':
                return lang
            if not first:
                first = lang
        if first:
            return first
        renderer = (((body or {}).get('captions') or {})
                    .get('playerCaptionsTracklistRenderer') or {})
        tracks = renderer.get('audioTracks') or []
        for entry in tracks:
            aid = str((entry or {}).get('audioTrackId') or '')
            if '.' in aid:
                lang, role = aid.rsplit('.', 1)
                if lang and role == '4':
                    return lang
        idx = renderer.get('defaultAudioTrackIndex')
        if isinstance(idx, int) and 0 <= idx < len(tracks):
            aid = str((tracks[idx] or {}).get('audioTrackId') or '')
            if '.' in aid:
                return aid.rsplit('.', 1)[0]
        for track in renderer.get('captionTracks') or []:
            if (track.get('kind') or '') == 'asr' and track.get('languageCode'):
                return str(track.get('languageCode'))
    except Exception:
        pass
    return ''


def _same_language(a, b):
    a = str(a or '').strip().lower()
    b = str(b or '').strip().lower()
    return bool(a and b and a.split('-')[0] == b.split('-')[0])


def _clip_language(raw_tracks, audio_language=''):
    if audio_language:
        return str(audio_language)
    tracks = [t for t in (raw_tracks or []) if isinstance(t, dict)]
    for track in tracks:
        if track.get('kind') == 'asr' and track.get('languageCode'):
            return str(track.get('languageCode'))
    original = next((t for t in tracks
                     if t.get('audioTrackType') == 'default'), None)
    if original is None:
        original = next((t for t in tracks if t.get('kind') != 'asr'),
                        tracks[0] if tracks else None)
    return str((original or {}).get('languageCode') or '')


def _raw_caption_tracks(body):
    """Normalize raw captionTracks; the extract cache keeps them so a
    Subtitles mode change re-selects at playback without a new extract."""
    try:
        renderer = ((body.get('captions') or {})
                    .get('playerCaptionsTracklistRenderer') or {})
        tracks = renderer.get('captionTracks') or []
    except AttributeError:
        return []
    raw = []
    for track in tracks:
        if not isinstance(track, dict) or not track.get('baseUrl'):
            continue
        raw.append({
            'baseUrl': track.get('baseUrl'),
            'languageCode': track.get('languageCode') or '',
            'label': _subtitle_label(track),
            'kind': track.get('kind') or '',
            'audioTrackType': track.get('audioTrackType') or '',
            'isTranslatable': bool(track.get('isTranslatable')),
        })
    return raw


def _captions_for_mode(raw_tracks, audio_language=''):
    """Pick the subtitle tracks to expose, following the Subtitles setting.

    Mirrors plugin.video.youtube: fmt=vtt is requested so Kodi receives plain
    WebVTT with no conversion, and tlang asks YouTube for its own automatic
    translation when the uploader has no track in that language.
    """
    mode = _subtitle_mode()
    if mode == SUBTITLE_OFF:
        return []
    tracks = [t for t in (raw_tracks or [])
              if isinstance(t, dict) and t.get('baseUrl')]
    if not tracks:
        return []
    preferred = _preferred_subtitle_lang()
    picked = []

    def add(track, translate_to='', default=False):
        fmt = _subs_format()
        url = _subtitle_url(track, translate_to, fmt)
        if not url:
            return
        if fmt == 'ttml' and default and not _probe_subtitle_track(url):
            # Not every YouTube track is served as TTML (some return 404).
            # Fall back to WebVTT for this track instead of listing one that
            # draws nothing and delays the open.
            fmt = 'vtt'
            url = _subtitle_url(track, translate_to, fmt)
        lang = track.get('languageCode') or ''
        if translate_to:
            label = '{} (auto)'.format(translate_to)
            lang = translate_to
        else:
            label = track.get('label') or lang
        # An automatic track only needs the marker when it is not already the
        # translated one and YouTube did not name it "(auto-generated)" itself
        # - otherwise the label read "ro (auto) (auto)".
        if (track.get('kind') == 'asr' and not translate_to
                and 'auto' not in label.lower()):
            label = '{} (auto)'.format(label)
        picked.append({'url': url, 'lang': lang or 'und',
                       'label': label or lang,
                       'format': fmt,
                       'default': bool(default)})

    def base_lang(track):
        return str(track.get('languageCode') or '').lower()

    exact = None
    asr = None
    original = None
    translatable = None
    for track in tracks:
        lang = base_lang(track)
        if lang == preferred.lower() or lang.split('-')[0] == preferred.lower().split('-')[0]:
            if track.get('kind') == 'asr':
                asr = asr or track
            else:
                exact = exact or track
        if track.get('audioTrackType') == 'default' and not original:
            original = track
        if track.get('isTranslatable') and not translatable:
            translatable = track
    if original is None:
        original = next((t for t in tracks if t.get('kind') != 'asr'), tracks[0])

    if mode == SUBTITLE_ORIGINAL:
        add(original, default=True)
        return picked
    try:
        skip_same = str(_subtitle_setting('skip_same_language', 'true')).strip().lower() not in (
            'false', '0', 'off', 'no')
    except Exception:
        skip_same = True
    clip_lang = _clip_language(raw_tracks, audio_language)
    if skip_same and _same_language(clip_lang, preferred):
        _log('subtitle selection: clip is already {}; subtitles hidden'.format(preferred),
             xbmc.LOGINFO, always=True)
        return []
    if exact:
        add(exact, default=True)
    elif asr:
        add(asr, default=True)
    elif translatable:
        skip_translation = False
        if skip_same and _same_language(translatable.get('languageCode'), preferred):
            skip_translation = True
            _log('subtitle selection: source subtitles already {}; translation skipped'.format(preferred),
                 xbmc.LOGINFO, always=True)
        # Pre-flight: only offer the translated track when YouTube serves it.
        # Otherwise the original track is the default, so subtitles still show.
        if (not skip_translation
                and _probe_subtitle_track(_subtitle_url(translatable, preferred))):
            add(translatable, translate_to=preferred, default=True)
        else:
            add(original, default=True)
    if not picked and original:
        add(original, default=True)
    if original is not None and len(picked) < 4:
        for track in tracks:
            if any(item['url'] == _subtitle_url(track) for item in picked):
                continue
            add(track)
            if len(picked) >= 4:
                break
    return picked


def _collect_captions(body):
    return _captions_for_mode(_raw_caption_tracks(body),
                              _detect_audio_language(body))


def _playback_captions(data):
    """Re-select subtitles from the cached raw tracks; legacy extracts keep
    their frozen list until the extract cache TTL expires."""
    raw = (data or {}).get('caption_tracks')
    if raw is None:
        if _subtitle_mode() == SUBTITLE_OFF:
            return []
        return (data or {}).get('captions') or []
    return _captions_for_mode(raw, (data or {}).get('audio_language') or '')


SUBS_PLAN_PROP = 'tmdbm.trailers.subs_plan'


def _publish_subtitle_plan(video_id, captions):
    """Hand the desired subtitle choice to the service.

    Kodi picks the visible subtitle from its own "Subtitle language" setting,
    which is why an English track of an English clip stays disabled when that
    setting is Romanian. The service overrides Kodi for this add-on only: it
    matches the plan against the streams Kodi really reports and switches the
    stream itself.
    """
    plan = {'video_id': video_id or '', 'mode': _subtitle_mode(),
            'preferred': _preferred_subtitle_lang(), 'langs': [],
            'labels': []}
    for track in captions or []:
        lang = str(track.get('lang') or '').lower()
        if lang and lang not in plan['langs']:
            plan['langs'].append(lang)
        plan['labels'].append(track.get('label') or '')
    try:
        xbmcgui.Window(10000).setProperty(SUBS_PLAN_PROP, json.dumps(plan))
    except Exception as exc:
        _log('subtitle plan failed: {}'.format(str(exc)[:90]), xbmc.LOGWARNING)


def _is_permanent_error(msg):
    """True when an extraction error means the video can never be played
    (private/geo-block/deleted/age-restricted), so retries are pointless and
    we should skip straight to an alternate trailer."""
    if not msg:
        return False
    low = msg.lower()
    if _is_bot_gate(msg):
        return False
    return any(h in low for h in ('unplayable', 'not available',
                                  'unavailable', 'private', 'deleted',
                                  'removed')) or 'country' in low


def _is_bot_gate(msg):
    """True for YouTube's IP level anti bot challenge.

    LOGIN_REQUIRED carrying "not a bot" is not permanent: it clears after a
    pause, an alternate video is gated exactly the same way, and an
    authenticated client is accepted. Retrying with a longer pause is worth
    more than switching trailer.
    """
    if not msg:
        return False
    low = msg.lower()
    if 'not a bot' in low or 'confirm you' in low or 'are not a bot' in low:
        return True
    return 'login_required' in low and 'sign in' in low

# Clip/spot alternative videos shorter than this (seconds) are deprioritized
# in favor of real trailer-length clips.
_MIN_TRAILER_DURATION = 30


def _search_innertube(query, max_results=5):
    """Search YouTube via the same ios_testsuite client used for playback.
    Returns a list of (video_id, title) for real video results."""
    import re as _re
    import requests as _rq
    cpn = ''.join(random.choice(
        'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_')
        for _ in range(16))
    payload = {
        'context': {'client': {
            'clientName': 'IOS',
            'clientVersion': '20.20.7',
            'deviceMake': 'Apple',
            'deviceModel': 'iPhone16,2',
            'osName': 'iOS',
            'osVersion': '18.5.0.22F76',
            'platform': 'MOBILE',
            'hl': 'en',
            'gl': 'US',
        }},
        'cpn': cpn,
        'query': query,
    }
    headers = {
        'Origin': 'https://m.youtube.com',
        'User-Agent': _IOS_TS_UA,
        'X-YouTube-Client-Name': '5',
        'X-YouTube-Client-Version': '20.20.7',
        'Content-Type': 'application/json',
    }
    try:
        r = _rq.post('https://www.youtube.com/youtubei/v1/search?prettyPrint=false',
                     data=json.dumps(payload), headers=headers, timeout=20)
        body = r.json()
    except Exception as e:
        _log('search innertube error: {}'.format(str(e)[:120]), xbmc.LOGWARNING)
        return []

    out = []
    seen_ids = set()

    def push(vid, title):
        if vid in seen_ids or not vid:
            return
        seen_ids.add(vid)
        out.append((vid, title.strip()))
        return len(out) >= max_results

    def walk(node, cur_title=''):
        if len(out) >= max_results:
            return True
        if isinstance(node, dict):
            vr = node.get('videoRenderer')
            if isinstance(vr, dict):
                vid = vr.get('videoId') or ''
                runs = (vr.get('title') or {}).get('runs') or []
                t = ''.join(x.get('text', '') for x in runs) if runs else (
                    (vr.get('title') or {}).get('simpleText') or '')
                if push(vid, t):
                    return True
            # New 'element' format: compactVideoModel holds title+watchEndpoint
            cvm = node.get('compactVideoModel')
            if isinstance(cvm, dict):
                try:
                    cur_title = cvm['compactVideoData']['videoData']['metadata']['title']
                except Exception:
                    cur_title = ''
            w = node.get('watchEndpoint')
            if isinstance(w, dict) and w.get('videoId'):
                if push(w['videoId'], cur_title or ''):
                    return True
            for v in node.values():
                if walk(v, cur_title):
                    return True
        elif isinstance(node, list):
            for v in node:
                if walk(v, cur_title):
                    return True
        return False

    try:
        contents = body['contents']['sectionListRenderer']['contents']
    except Exception:
        contents = None
    if contents is None:
        try:
            contents = body['contents']['twoColumnSearchResultsRenderer'][
                'primaryContents']['sectionListRenderer']['contents']
        except Exception:
            contents = []

    done = False
    for sec in contents:
        if done:
            break
        done = walk(sec)

    if not out and contents:
        _log('search returned no parseable results for "{}"'.format(query),
             xbmc.LOGWARNING)
    return out


def _tmdb_alt_videos(tmdb_id, dbtype, season=None, excluded=None):
    """Other playable TMDb videos for the same title, prioritizing by what the
    user actually clicked:
      - season context: the requested season's trailer first (#100), else the
        show-level trailer as fallback (#40); other seasons are dropped.
      - show/tv context: show-level trailers only - season trailers are
        excluded so a show click never falls on a season 4 trailer.
    Real trailers (name contains 'trailer') outrank teasers/clips/spots."""
    import re as _re
    import requests as _rq
    if not tmdb_id:
        return []
    excluded = excluded or set()
    media_type = 'tv' if (dbtype or '').lower() in ('tvshow', 'tv', 'season') else 'movie'
    want_season = season is not None and str(season).isdigit()
    try:
        url = ('https://api.themoviedb.org/3/{}/{}'
               '/videos?api_key={}&language=en-US').format(
                   media_type, tmdb_id, _TMDB_API_KEY)
        r = _rq.get(url, timeout=10)
        data = r.json()
    except Exception as e:
        _log('TMDb alt videos error: {}'.format(str(e)[:120]), xbmc.LOGWARNING)
        return []
    scored = []
    for v in (data.get('results') or []):
        if not (v.get('site') == 'YouTube' and v.get('key')):
            continue
        if v['key'] in excluded:
            continue
        name = (v.get('name') or '')
        low = name.lower()
        vtype = (v.get('type') or '').lower()
        m = _re.search(r'(?:season|sezonul|sezoane|sezon)\s*(\d{1,2})|\bs(\d{1,2})\b', low)
        named_season = int(m.group(1) or m.group(2)) if m else None
        is_season_trailer = named_season is not None
        score = 0
        if media_type == 'tv':
            if want_season:
                if named_season == int(season):
                    score = 100
                elif is_season_trailer:
                    continue  # other seasons are not what we want
                else:
                    score = 40  # show-level trailer as fallback
            else:
                if is_season_trailer:
                    continue  # show click must not pick a season trailer
                score = 0
        if 'trailer' in low:
            score += 3
        if vtype == 'trailer':
            score += 2
        elif vtype == 'teaser':
            score += 1
        scored.append((score, v['key']))
    scored.sort(key=lambda x: -x[0])
    result = [k for _, k in scored]
    if result:
        _log('Found {} alt TMDb trailer candidate(s) (dbtype={}, season={})'.format(
            len(result), dbtype, season))
    return result


def _try_alt_trailer(video_id, title, year, tmdb_id, dbtype, season=None, excluded=None):
    """Find and return playable data for an ALTERNATIVE trailer when the
    requested one is blocked (private/geo/availability).

    TMDb alternates are authoritative: they share the same tmdb_id and are
    already filtered by context (_tmdb_alt_videos excludes season trailers on
    a show click, and prefers the requested season on a season click), so they
    are tried first in priority order. The YouTube search is only a last resort
    when every TMDb candidate is unservable, and its loose results are filtered
    by title match + season context so we never return a trailer from a
    different show or the wrong season. Returns data or None."""
    import re as _re
    excluded = excluded or set()
    excluded.add(video_id)
    want_season = season is not None and str(season).isdigit()

    def _pick_servable(cands, prefer_first):
        """Return extracted data for a servable candidate. When prefer_first is
        True the candidate order is meaningful (TMDb priority: requested season
        first, then show-level), so we keep that order; otherwise we fall back
        to a longer-trailer preference like the original code."""
        servable = []
        for vid in cands:
            if vid in excluded or vid in _pick_servable._seen:
                continue
            _pick_servable._seen.add(vid)
            try:
                data = _extract_innertube_ios(vid)
            except Exception:
                continue
            try:
                ok, _bad = _check_urls_servable(data)
            except Exception:
                ok = False
            if not ok:
                continue
            dur = 0
            try:
                dur = int(float(data.get('duration') or 0))
            except Exception:
                dur = 0
            _log('Alt trailer {vid} playable (duration {d}s)'.format(vid=vid, d=dur))
            servable.append((dur, vid, data))
        if not servable:
            return None
        if prefer_first:
            for dur, vid, data in servable:
                if dur >= _MIN_TRAILER_DURATION:
                    _log('Selected alt trailer {vid} (duration {d}s)'.format(
                        vid=vid, d=dur))
                    return data
            return servable[0][2]
        servable.sort(key=lambda x: x[0], reverse=True)
        for dur, vid, data in servable:
            if dur >= _MIN_TRAILER_DURATION:
                _log('Selected alt trailer {vid} (duration {d}s)'.format(vid=vid, d=dur))
                return data
        return servable[0][2]
    _pick_servable._seen = set()

    # 1) Authoritative TMDb alternates, in priority order (season-first).
    tmdb_candidates = []
    try:
        tmdb_candidates = _tmdb_alt_videos(tmdb_id, dbtype, season=season,
                                           excluded=excluded)
    except Exception:
        pass
    if tmdb_candidates:
        data = _pick_servable(tmdb_candidates, prefer_first=True)
        if data:
            return data

    # 2) Last resort: strict YouTube search, filtered by context + title match.
    if not title:
        return None
    title_low = title.lower()
    show_query = title
    if want_season:
        show_query = '{} season {}'.format(title, season)
    queries = []
    if year and str(year).isdigit():
        queries.append('{title} {year} official trailer'.format(
            title=show_query, year=year))
    queries.append('{t} trailer'.format(t=show_query))
    if not want_season:
        queries.append(title)

    def _yt_search(strict, require_title=True, require_kw=True):
        found = []
        for q in queries:
            for vid, t in _search_innertube(q):
                tl = (t or '').lower()
                if require_kw and 'trailer' not in tl and 'teaser' not in tl:
                    continue
                if require_title and not _title_similar(title_low, tl):
                    continue
                if strict and not want_season and _re.search(
                        r'\b(?:season|sezon|sezoane)\b|\bs\d{1,2}\b', tl):
                    continue
                if vid in excluded or vid in found:
                    continue
                found.append(vid)
            if found:
                break
        return found

    def _try_yt(strict, **kw):
        cands = _yt_search(strict, **kw)
        if not cands:
            return None
        return _pick_servable(cands, prefer_first=False)

    # Prefer exact show + trailer + context, then relax step by step so a
    # private/odd search result never leaves the user with no fallback trailer.
    data = _try_yt(strict=True)
    if data:
        return data
    data = _try_yt(strict=False, require_kw=True)
    if data:
        return data
    # last resorts: give up on the title/season match but still want a real
    # trailer clip (and finally any servable video) so playback never blanks.
    data = _try_yt(strict=False, require_title=False, require_kw=True)
    if data:
        return data
    data = _try_yt(strict=False, require_title=False, require_kw=False)
    return data


def _title_similar(show_low, result_low):
    """Return True when a YouTube result title plausibly belongs to the show we
    are looking for. The show's base name must appear in the result; this stops
    loose searches from picking a trailer of a completely different show (e.g.
    'Outer Banks ...' returning a 'From ...' trailer)."""
    base = show_low.strip()
    if not base:
        return True
    base = base.split('  ')[0].strip()
    if base in result_low:
        return True
    # tolerate a parenthetical year in the show part
    no_year = base.split('(')[0].strip()
    return bool(no_year) and no_year in result_low


_RES_LEVELS = (720, 1080, 2160)


def _screen_height():
    """Native display height (second dimension of System.ScreenResolution),
    e.g. '3840x2160@60.00' -> 2160. Returns 0 when unavailable."""
    import re as _re
    try:
        res = xbmc.getInfoLabel('System.ScreenResolution') or ''
        m = _re.search(r'(\d{3,5})\s*x\s*(\d{3,5})', res)
        if m:
            return int(m.group(2))
    except Exception:
        pass
    return 0


_RES_HEIGHTS = {'720p': 720, '1080p': 1080, '2160p': 2160,
                 '2160p (4k)': 2160}


_PLAY_OVERRIDES = {'audio_only': None, 'max_res': None, 'quality': None}


def _audio_only():
    override = _PLAY_OVERRIDES.get('audio_only')
    if override is not None:
        return override
    try:
        raw = str(_get_setting('audio_only', '') or '').strip().lower()
        return raw in ('true', '1', 'on', 'yes')
    except Exception:
        return False


def _max_res_height():
    """User-selected maximum trailer resolution.

    Stored either as text (Auto, 720p, 1080p, 2160p) or as the previous
    enum index (0=Auto, 1=720p, 2=1080p, 3=4K). Auto follows the TV's native
    resolution and falls back to 1080p when the display size is unknown.

    A fixed choice is a ceiling, never a target: 4K stays 4K even on a
    1080p panel, so the clip is grabbed at the highest quality YouTube has
    for it. The screen only decides the Auto mode.
    """
    raw = str(_get_setting('trailer_max_res', '') or '').strip()
    override = _PLAY_OVERRIDES.get('max_res')
    if override:
        return int(override)
    low = raw.lower()
    if low in _RES_HEIGHTS:
        height = _RES_HEIGHTS[low]
    else:
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            idx = 0
        height = {1: 720, 2: 1080, 3: 2160}.get(idx, 0)
    h = _screen_height()
    if height:
        _log('max_res: raw={} screen={} cap={}'.format(raw, h, height),
             always=True)
        return height
    if h >= 2160:
        return 2160
    if h >= 1080:
        return 1080
    if h > 0:
        return 720
    return 1080


def _max_video_height(data):
    """Tallest video format in an extraction (0 when there is none)."""
    best = 0
    for fmt in (data or {}).get('formats', []):
        if fmt.get('vcodec', 'none') == 'none':
            continue
        height = fmt.get('height', 0) or 0
        if height > best:
            best = height
    return best


_HIRES_FILE = 'yt_hires.json'
_HIRES_TTL = 86400


def _hires_read():
    try:
        p = xbmcvfs.translatePath('special://temp/' + _HIRES_FILE)
        with open(p, 'r') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _hires_write(data):
    try:
        p = xbmcvfs.translatePath('special://temp/' + _HIRES_FILE)
        with open(p, 'w') as f:
            json.dump(data, f)
    except Exception:
        pass


def _hires_known_absent(video_id):
    """True when this clip was already answered without a 4K version."""
    try:
        stamp = float(_hires_read().get(video_id) or 0)
    except (TypeError, ValueError):
        return False
    return stamp > 0 and (time.time() - stamp) < _HIRES_TTL


def _hires_mark_absent(video_id):
    try:
        data = _hires_read()
        data[video_id] = time.time()
        while len(data) > 300:
            data.pop(min(data, key=lambda k: data[k]), None)
        _hires_write(data)
    except Exception:
        pass


def _hires_forget_absent(video_id):
    try:
        data = _hires_read()
        if video_id in data:
            data.pop(video_id, None)
            _hires_write(data)
    except Exception:
        pass


def _maybe_fetch_hires(video_id, data, fresh=True):
    """Ask again when a clip asked for in 4K came back without a 4K version.

    YouTube answers the same request with the high resolutions only now and
    then (measured on one clip: 6 of 8 answers carried 1440p/2160p, 2 did
    not), so the same trailer can come as 4K on one device and as 1080p on
    another one, minutes apart. The ask is repeated and the next answer
    usually carries the full set. A clip that really has no high resolution
    is remembered, so the extra requests happen once and not on every
    playback, and a clip that came from the cache is left alone - its
    answer was already asked for.
    """
    if not data or not fresh:
        return data
    if _audio_only():
        return data
    if _max_res_height() < 2160:
        return data
    if _hires_known_absent(video_id):
        return data
    best = _max_video_height(data)
    if best >= 1440:
        _hires_forget_absent(video_id)
        return data
    for _try in range(2):
        _log('No 4K in this answer (max {}); asking again'.format(best),
             always=True)
        xbmc.sleep(1200)
        better = _fast_extract(video_id)
        if not better:
            break
        taller = _max_video_height(better)
        if taller > best:
            data = better
            best = taller
        if best >= 1440:
            break
    if best >= 1440:
        _hires_forget_absent(video_id)
    else:
        _hires_mark_absent(video_id)
    _log('Highest version found: {}p'.format(best), always=True)
    return data


_RANGE_CACHE = {}
_RANGE_CACHE_LOADED = False


def _range_cache_load():
    global _RANGE_CACHE_LOADED
    if _RANGE_CACHE_LOADED:
        return
    _RANGE_CACHE_LOADED = True
    try:
        p = xbmcvfs.translatePath('special://temp/yt_ranges.json')
        with open(p, 'r') as f:
            data = json.load(f)
        if isinstance(data, dict):
            now = time.time()
            _RANGE_CACHE = {k: v for k, v in data.items()
                            if isinstance(v, dict) and now - v.get('ts', 0) < 2592000}
    except:
        pass


def _range_cache_store(video_id, format_id, dinit, dindex):
    if not video_id or not format_id:
        return
    try:
        _RANGE_CACHE['{}:{}'.format(video_id, format_id)] = {
            'init': list(dinit), 'index': list(dindex), 'ts': time.time()}
        while len(_RANGE_CACHE) > 200:
            _RANGE_CACHE.pop(next(iter(_RANGE_CACHE)))
        p = xbmcvfs.translatePath('special://temp/yt_ranges.json')
        with open(p, 'w') as f:
            json.dump(_RANGE_CACHE, f)
    except:
        pass


_FPS_CACHE = {}
_FPS_CACHE_LOADED = False


def _fps_cache_load():
    global _FPS_CACHE_LOADED
    if _FPS_CACHE_LOADED:
        return
    _FPS_CACHE_LOADED = True
    try:
        p = xbmcvfs.translatePath('special://temp/yt_fps.json')
        with open(p, 'r') as f:
            data = json.load(f)
        if isinstance(data, dict):
            now = time.time()
            _FPS_CACHE = {k: v for k, v in data.items()
                          if isinstance(v, dict) and now - v.get('ts', 0) < 2592000}
    except:
        pass


def _fps_cache_store(video_id, format_id, fps):
    """The measured frame rate never changes for a given video, so it is
    asked for once. It used to be measured on every single start, which cost
    an extra range request (and the time it takes) per playback."""
    if not video_id or not format_id or not fps:
        return
    try:
        _FPS_CACHE['{}:{}'.format(video_id, format_id)] = {
            'fps': str(fps), 'ts': time.time()}
        while len(_FPS_CACHE) > 200:
            _FPS_CACHE.pop(next(iter(_FPS_CACHE)))
        p = xbmcvfs.translatePath('special://temp/yt_fps.json')
        with open(p, 'w') as f:
            json.dump(_FPS_CACHE, f)
    except:
        pass


def _build_mpd(data, proxy_base='', video_id='', subs_base=None, captions=None):
    from collections import defaultdict

    if subs_base is None:
        subs_base = proxy_base

    duration = data.get('duration', 0) or 0
    if not duration:
        for fmt in data.get('formats', []):
            if fmt.get('duration'):
                duration = int(fmt['duration'])
                break
    groups = defaultdict(list)
    audio_only = _audio_only()
    picked = _PLAY_OVERRIDES.get('quality')
    codec_pref = _video_codec_pref()
    allow_hdr = _allow_hdr()
    if codec_pref in ('h264', 'vp9', 'av1'):
        families = {'h264': ('avc', 'h264'), 'vp9': ('vp',), 'av1': ('av01',)}
        starts = families[codec_pref]

        def _has_pref(fmt):
            vc = str(fmt.get('vcodec') or '')
            return (fmt.get('container') in ('mp4_dash', 'webm_dash')
                    and vc not in ('', 'none') and vc.startswith(starts)
                    and (allow_hdr or not fmt.get('hdr')))

        if not any(_has_pref(fmt) for fmt in data.get('formats', [])):
            _log('No {} stream in this clip; using auto'.format(codec_pref),
                 always=True)
            codec_pref = 'auto'

    def _pick_match(fmt):
        if not picked:
            return False
        fid = str(picked.get('format_id') or '')
        if fid and str(fmt.get('format_id') or '') == fid:
            return True
        if fmt.get('height', 0) != picked.get('height'):
            return False
        if picked.get('fps') and fmt.get('fps') != picked.get('fps'):
            return False
        vc = str(picked.get('vcodec') or '')
        return bool(vc) and str(fmt.get('vcodec') or '').startswith(vc[:4])

    # YouTube has NO h264 above 1080p - 1440p/2160p exist only as VP9 (webm)
    # or AV1. VP9 groups are included ONLY when the user explicitly selects
    # the 4K cap; an explicit per-stream pick overrides the cap.
    allow_vp9 = (picked is not None or _max_res_height() >= 2160
                 or codec_pref in ('vp9', 'any'))
    for fmt in data.get('formats', []):
        if 'container' not in fmt:
            continue
        container = fmt['container']
        if container == 'mp4_dash':
            if fmt['vcodec'] != 'none':
                if fmt['vcodec'].startswith('av01') and not _pick_match(fmt):
                    continue
            else:
                groups['audio/mp4'].append(fmt)
        elif container == 'm4a_dash':
            groups['audio/mp4'].append(fmt)

    cap_height = int(picked.get('height') or 0) if picked else _max_res_height()
    target_height = cap_height

    _all_formats = data.get('formats', []) or []

    def _mp4_at_height(height):
        """True when an H.264 or AV1 mp4 stream exists at this height."""
        return any(
            o.get('container') == 'mp4_dash'
            and str(o.get('vcodec') or '').startswith(('avc', 'h264', 'av01'))
            and o.get('height') == height
            and (allow_hdr or not o.get('hdr'))
            for o in _all_formats)

    def _is_video_codec(fmt):
        vc = fmt.get('vcodec', 'none')
        if vc == 'none':
            return False
        if picked:
            # An explicit stream pick always wins over the codec preferences.
            return _pick_match(fmt)
        if fmt.get('hdr') and not allow_hdr:
            return False
        if codec_pref == 'h264':
            return vc.startswith(('avc', 'h264'))
        if codec_pref == 'av1':
            return vc.startswith('av01')
        if codec_pref == 'vp9':
            if vc.startswith('vp'):
                # VP9 is the heavy codec and stays last: at 4K, when the
                # same height also has an mp4 (H.264/AV1) stream, use
                # that and leave VP9 out.
                if (fmt.get('height', 0) >= 2160
                        and _mp4_at_height(fmt.get('height', 0))):
                    return False
                return True
            # A chosen VP9 still yields to H.264/AV1 at 4K.
            return (fmt.get('height', 0) >= 2160
                    and vc.startswith(('avc', 'h264', 'av01')))
        # Auto: H.264 first, then AV1, then VP9 last. AV1 is offered only
        # above 1080p, where H.264 does not exist; at 4K it is preferred
        # over VP9.
        if vc.startswith('av01'):
            return fmt.get('height', 0) > 1080
        if not allow_vp9 and vc.startswith('vp') and not fmt.get('hdr'):
            return False
        return True

    heights = set() if audio_only else {
        fmt.get('height', 0) for fmt in data.get('formats', [])
        if fmt.get('container') in ('mp4_dash', 'webm_dash')
        and _is_video_codec(fmt)
        and fmt.get('height', 0) > 0}
    if heights:
        candidates = [h for h in heights if h <= cap_height]
        target_height = max(candidates) if candidates else min(heights)

    probe = None
    if not audio_only:
        probe = next((fmt for fmt in data.get('formats', [])
                      if (fmt.get('container') == 'mp4_dash'
                          and _is_video_codec(fmt)
                          and fmt.get('height') == target_height
                          and fmt.get('fps') in (24, 30, 60)
                          and fmt.get('url'))), None)
        if probe is None:
            probe = next((fmt for fmt in data.get('formats', [])
                          if (fmt.get('container') == 'mp4_dash'
                              and _is_video_codec(fmt)
                              and fmt.get('fps') in (24, 30, 60)
                              and fmt.get('url'))), None)
    if probe is not None:
        exact = None
        if video_id:
            _fps_cache_load()
            hit = _FPS_CACHE.get('{}:{}'.format(video_id, probe.get('format_id')))
            if hit:
                exact = hit.get('fps')
        if not exact:
            probe_index = probe.get('indexRange') or {}
            exact = _true_fps(
                probe['url'], declared=probe['fps'],
                init_range=probe.get('initRange'),
                after_index=probe_index.get('end'))
            if exact and video_id:
                _fps_cache_store(video_id, probe.get('format_id'), exact)
        if exact and exact != probe['fps']:
            _log('Measured fps {} instead of declared {}'.format(exact, probe['fps']))
            for fmt in data.get('formats', []):
                if fmt.get('fps') == probe['fps']:
                    fmt['fps'] = exact

    # Fixed mode (1=720p, 2=1080p, 3=4K): pin the video ladder to the single
    # target height so ISA cannot drop below it on a smaller window/network.
    # Auto (0) keeps the full ladder below the cap (adaptive).
    fixed_mode = False
    try:
        raw = str(_get_setting('trailer_max_res', '') or '').strip()
        fixed_mode = raw.lower() in _RES_HEIGHTS or raw in ('1', '2', '3')
    except Exception:
        fixed_mode = False

    if not audio_only:
        for fmt in data.get('formats', []):
            if 'container' not in fmt:
                continue
            container = fmt['container']
            if container == 'mp4_dash' and _is_video_codec(fmt):
                # Full ladder below the cap so ISA can adapt to network speed
                if fixed_mode:
                    if fmt.get('height', 0) == target_height:
                        groups['video/mp4'].append(fmt)
                elif 0 < fmt.get('height', 0) <= target_height:
                    groups['video/mp4'].append(fmt)
            elif (allow_vp9 and container == 'webm_dash'
                  and _is_video_codec(fmt)):
                if fixed_mode:
                    if fmt.get('height', 0) == target_height:
                        groups['video/webm'].append(fmt)
                elif 0 < fmt.get('height', 0) <= target_height:
                    groups['video/webm'].append(fmt)

    if not groups:
        return None, {}

    def fix_url(url):
        return unquote(url).replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;')

    headers = {}
    mpd = '<MPD minBufferTime="PT1.5S" mediaPresentationDuration="PT{}S" type="static" profiles="urn:mpeg:dash:profile:isoff-main:2011">\n<Period>'.format(duration)

    written_sets = 0
    disc_needed = []
    for group, formats in groups.items():
        for fmt in formats:
            if not fmt.get('indexRange') or not fmt.get('initRange'):
                disc_needed.append(fmt)
    disc_results = {}
    if disc_needed:
        _range_cache_load()
        pending = []
        for fmt in disc_needed:
            hit = _RANGE_CACHE.get('{}:{}'.format(video_id, fmt.get('format_id'))) if video_id else None
            if hit and hit.get('init') and hit.get('index'):
                disc_results[id(fmt)] = (tuple(hit['init']), tuple(hit['index']))
            else:
                pending.append(fmt)
        if pending:
            try:
                from concurrent.futures import ThreadPoolExecutor, wait
                ex = ThreadPoolExecutor(max_workers=2)
                try:
                    fm = {ex.submit(_discover_dash_ranges, unquote(fmt['url']), fmt.get('http_headers', {})): fmt for fmt in pending}
                    done, _ = wait(set(fm), timeout=90)
                finally:
                    try:
                        ex.shutdown(wait=False, cancel_futures=True)
                    except:
                        pass
                for f in done:
                    try:
                        dinit, dindex = f.result()
                    except:
                        dinit, dindex = None, None
                    fmt = fm[f]
                    if dinit and dindex:
                        disc_results[id(fmt)] = (dinit, dindex)
                        _range_cache_store(video_id, fmt.get('format_id'), dinit, dindex)
            except Exception as e:
                _log('Parallel range discovery error: {}'.format(str(e)[:120]), xbmc.LOGWARNING)

    # A second video group in another codec, at a resolution the mp4 group
    # already covers, is a trap. The stream adapter takes the representation
    # with the lowest bandwidth, so a box that reports a VP9 decoder silently
    # switches to VP9 - and software VP9 on a weak 32 bit ARM box needs
    # seconds for the first frame (measured: 8.8s instead of 0.25s). VP9 is
    # the last choice: the mp4 group (H.264, then AV1) keeps the heights it
    # covers, and at 4K AV1 beats VP9.
    mp4_video_heights = set()
    for fmt in groups.get('video/mp4', []):
        if (fmt.get('indexRange') and fmt.get('initRange')) \
                or disc_results.get(id(fmt)):
            mp4_video_heights.add(fmt.get('height', 0))
    if (codec_pref in ('auto', 'vp9') and not picked and mp4_video_heights
            and groups.get('video/webm')):
        kept = [fmt for fmt in groups['video/webm']
                if fmt.get('height', 0) not in mp4_video_heights]
        if len(kept) != len(groups['video/webm']):
            dropped = sorted({fmt.get('height', 0) for fmt in groups['video/webm']
                              if fmt.get('height', 0) in mp4_video_heights})
            _log('VP9 dropped at {} - H.264/AV1 covers it'.format(dropped), always=True)
            groups['video/webm'] = kept
    _log('MPD video groups: {}'.format(', '.join(
        '{}={}'.format(g, sorted({f.get('height', 0) for f in fs}))
        for g, fs in groups.items() if g.startswith('video'))), always=True)

    for idx, (group, formats) in enumerate(groups.items()):
        contentType = 'audio' if group == 'audio/mp4' else 'video'
        reps = []
        for fmt in formats:
            headers.update(fmt.get('http_headers', {}))
            fmt_url = fix_url(proxy_base + fmt['url'])
            codec = fmt.get('vcodec') if fmt.get('vcodec', 'none') != 'none' else fmt.get('acodec', '')
            index_range = fmt.get('indexRange')
            init_range = fmt.get('initRange')
            if not index_range or not init_range:
                got = disc_results.get(id(fmt))
                if got:
                    dinit, dindex = got
                    index_range = {'start': dindex[0], 'end': dindex[1]}
                    init_range = {'start': dinit[0], 'end': dinit[1]}
                else:
                    _log('Skipping format {} (no discoverable ranges)'.format(fmt.get('format_id')), xbmc.LOGWARNING)
                    continue
            bandwidth = fmt.get('bitrate') or fmt.get('tbr') or 0
            rep = '\n<Representation id="{}" codecs="{}" bandwidth="{}"'.format(
                fmt.get('format_id', '?'), codec, int(bandwidth)
            )
            if fmt.get('vcodec', 'none') != 'none':
                rep += ' width="{}" height="{}"'.format(fmt.get('width', 0), fmt.get('height', 0))
                if fmt.get('fps'):
                    rep += ' frameRate="{}"'.format(fmt['fps'])
            rep += '>'
            if fmt.get('acodec', 'none') != 'none':
                rep += '\n<AudioChannelConfiguration schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="2"/>'
            rep += '\n<BaseURL>{}</BaseURL>\n<SegmentBase indexRange="{}-{}" timescale="1000">\n<Initialization range="{}-{}" />\n</SegmentBase>'.format(
                fmt_url,
                index_range['start'], index_range['end'],
                init_range['start'], init_range['end']
            )
            rep += '\n</Representation>'
            reps.append(rep)
        if not reps:
            continue
        written_sets += 1
        mpd += '\n<AdaptationSet id="{}" group="{}" contentType="{}" mimeType="{}" subsegmentAlignment="true" subsegmentStartsWithSAP="1" bitstreamSwitching="true"><Role schemeIdUri="urn:mpeg:DASH:role:2011" value="main"/>'.format(
            idx, idx + 1, contentType, group
        )
        mpd += ''.join(reps)
        mpd += '\n</AdaptationSet>'

    if not written_sets:
        return None, {}

    if captions is None:
        captions = _playback_captions(data)
    for index, track in enumerate(captions):
        url = fix_url(subs_base + track['url'])
        flag = 'yes' if track.get('default') else 'no'
        label = track.get('label') or track.get('lang') or ''
        fmt = track.get('format') or ('ttml' if 'fmt=ttml' in track['url'] else 'vtt')
        if fmt == 'ttml':
            mime = 'application/ttml+xml'
            rep = ('\n    <Representation id="subs_{i}">\n'
                   '        <BaseURL>{url}</BaseURL>\n'
                   '    </Representation>').format(i=written_sets + index, url=url)
        else:
            mime = 'text/vtt'
            rep = ('\n    <Representation id="subs_{i}" codecs="wvtt" '
                   'mimeType="text/vtt">\n'
                   '        <BaseURL>{url}</BaseURL>\n'
                   '    </Representation>').format(i=written_sets + index, url=url)
        mpd += ('\n<AdaptationSet id="subs_{i}" contentType="text" '
                'mimeType="{mime}" lang="{lang}" name="[B]{label}[/B]" '
                'original="{flag}" default="{flag}">\n'
                '    <Label>{label}</Label>\n'
                '    <Role schemeIdUri="urn:mpeg:dash:role:2011" '
                'value="subtitle"/>').format(i=written_sets + index,
                                             mime=mime,
                                             lang=track.get('lang') or 'und',
                                             label=label, flag=flag)
        mpd += rep
        mpd += '\n</AdaptationSet>'
        written_sets += 1
    if captions:
        _log('MPD subtitle sets: {}'.format(len(captions)))
    mpd += '\n</Period>\n</MPD>'
    return mpd, headers


def _check_urls_servable(data):
    """Probe a byte near 80% of the top video and top audio files.

    googlevideo sometimes issues URL-sets whose tail is rejected (HTTP 403):
    only the first ~47% of every file in the set is servable (audio and video
    alike, identical byte fraction). The stream plays ~70s then audio dies and
    ISA aborts the whole playback (ActiveAE sync errors). The taint is baked
    into the URL at extraction time and does not heal (verified 20+ min).
    A re-extraction usually returns a clean set. Taint hits whole URL-sets
    uniformly, so probing the top video plus the top audio detects it with
    2 requests instead of ~20. One retry per probe before verdict (transient
    403s happen). Returns (ok, failed_format_id).
    """
    import re as _re
    try:
        h = dict(_YT_HEADERS)
        formats = data.get('formats', []) or []
        videos = [] if _audio_only() else [
            fmt for fmt in formats
            if fmt.get('container') in ('mp4_dash', 'webm_dash')
            and fmt.get('vcodec', 'none') != 'none'
            and not fmt.get('vcodec', '').startswith('av01')]
        audios = [fmt for fmt in formats
                  if fmt.get('container') == 'm4a_dash']
        picks = []
        if audios:
            picks.append(max(audios, key=lambda f: f.get('bitrate', 0) or 0))
        if not picks and videos:
            picks.append(max(videos, key=lambda f: f.get('height', 0) or 0))
        if not picks:
            return True, None
        def probe(fmt):
            url = fmt.get('url', '')
            size = fmt.get('filesize') or fmt.get('filesize_approx')
            if not size:
                m = _re.search(r'[?&]clen=(\d+)', url)
                if m:
                    size = int(m.group(1))
            if not size:
                return True, 206, fmt, 0, 0
            pos = int(size * 0.8)
            headers = dict(_YT_HEADERS)
            headers['Range'] = 'bytes={}-{}'.format(pos, pos)
            status = 0
            session = _upstream_session(url)
            for _ in range(2):
                resp = session.get(url, headers=headers, timeout=10)
                status = resp.status_code
                resp.close()
                if status == 206:
                    break
            return status == 206, status, fmt, pos, size

        if len(picks) == 1:
            results = [probe(picks[0])]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(picks)) as pool:
                results = list(pool.map(probe, picks))
        for ok, status, fmt, pos, size in results:
            if not ok:
                _log('Format {} NOT fully servable (HTTP {} at byte {}/{})'.format(
                    fmt.get('format_id'), status, pos, size), xbmc.LOGWARNING)
                return False, fmt.get('format_id')
        _log('URL servability check passed ({} formats)'.format(len(picks)))
        return True, None
    except Exception as e:
        _log('Servability check error: {}'.format(str(e)[:150]), xbmc.LOGWARNING)
        return True, None


def _find_clean_progressive(data):
    """Emergency fallback: return the first progressive (muxed) format whose
    URL is fully servable, or None. Used when every DASH extraction was tainted.
    """
    import re as _re
    try:
        h = dict(_YT_HEADERS)
        for fmt in data.get('formats', []):
            if fmt.get('container', '') != 'mp4':
                continue
            if fmt.get('vcodec', 'none') == 'none' or fmt.get('acodec', 'none') == 'none':
                continue
            url = fmt.get('url', '')
            session = _upstream_session(url)
            size = fmt.get('filesize') or fmt.get('filesize_approx')
            if not size:
                m = _re.search(r'[?&]clen=(\d+)', url)
                if m:
                    size = int(m.group(1))
            if not size:
                continue
            pos = int(size * 0.8)
            h['Range'] = 'bytes={}-{}'.format(pos, pos)
            resp = session.get(url, headers=h, timeout=10)
            status = resp.status_code
            resp.close()
            if status == 206:
                _log('Progressive fallback: itag {} fully servable'.format(fmt.get('format_id')))
                return fmt
            _log('Progressive itag {} also tainted (HTTP {})'.format(fmt.get('format_id'), status), xbmc.LOGWARNING)
    except Exception as e:
        _log('Progressive fallback error: {}'.format(str(e)[:150]), xbmc.LOGWARNING)
    return None


_last_extract_time = 0

_EXTRACT_CAP = 50
_GATE_MINUTES = 15
_gate_until = {}


def _gate_key():
    try:
        import config as _config
        family = _config.current_ip_family()
    except Exception:
        family = 'auto'
    if not _DIRECT_PLAYBACK[0]:
        try:
            proxy = netproxy.configured()
            if proxy is not None:
                # A rotating proxy's next exit may be clean; never let a gate
                # learned on one exit block the whole IP family for 15 min.
                return 'proxy:{}:{}:{}:{}'.format(
                    proxy.kind, proxy.host, proxy.port, family)
        except Exception:
            pass
    return family


def _gate_read_file():
    try:
        import json as _js
        with open(_gate_file()) as _fh:
            data = _js.load(_fh)
        if isinstance(data, dict):
            return {str(k): float(v) for k, v in data.items()}
        return {'ipv4': float(data), 'ipv6': float(data),
                'auto': float(data)}
    except Exception:
        return {}


def _gate_write_file():
    try:
        import json as _js
        with open(_gate_file(), 'w') as _fh:
            _js.dump({k: v for k, v in _gate_until.items() if v}, _fh)
    except Exception:
        pass


def _extract_ttl():
    try:
        return max(3600, int(str(_get_setting('extract_cache_ttl', '') or '').split()[0]) * 3600)
    except Exception:
        return 6 * 3600


def _extract_cache_dir():
    import os as _os
    path = os.path.join(ADDON_PROFILE, 'extract_cache')
    try:
        _os.makedirs(path, exist_ok=True)
    except Exception:
        pass
    return path


def _extract_expiry(data):
    """The soonest googlevideo URL expiry in an extract, or None."""
    import re as _re
    soonest = None
    for fmt in (data or {}).get('formats') or []:
        match = _re.search(r'[?&]expire=(\d+)', str(fmt.get('url') or ''))
        if not match:
            continue
        try:
            stamp = int(match.group(1))
        except (TypeError, ValueError):
            continue
        soonest = stamp if soonest is None else min(soonest, stamp)
    return soonest


def _cached_extract(video_id):
    import os as _os
    import pickle as _pk
    path = _os.path.join(_extract_cache_dir(), '{}.bin'.format(video_id))
    try:
        if time.time() - _os.path.getmtime(path) > _extract_ttl():
            try:
                _os.remove(path)
            except Exception:
                pass
            return None
        with open(path, 'rb') as _fh:
            data = _pk.load(_fh)
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get('formats'):
        return None
    # The file is rewritten on every playback (verified/created stamps), so
    # its mtime is not the age of the stream URLs. Use the extraction time,
    # and reject an answer whose googlevideo links already expired: serving
    # it only produces HTTP 403s and a failed/stalled playback.
    created = data.get('_created_at')
    try:
        created = float(created)
    except (TypeError, ValueError):
        created = _os.path.getmtime(path)
    if time.time() - created > _extract_ttl():
        _log('Extract cache too old ({}), asking again'.format(video_id),
             always=True)
        try:
            _os.remove(path)
        except Exception:
            pass
        return None
    expiry = _extract_expiry(data)
    if expiry and expiry <= time.time() + 300:
        _log('Extract cache has expired stream URLs ({}), asking again'.format(
            video_id), always=True)
        try:
            _os.remove(path)
        except Exception:
            pass
        return None
    # The taint these probes look for is baked into the URL at extraction
    # time; once a set was verified it stays clean for the life of the cache
    # file. Re-probing on every playback cost two googlevideo round trips
    # (~0.3-0.8 s) before the manifest could even be built.
    if not data.get('_verified_at'):
        try:
            ok, _bad = _check_urls_servable(data)
        except Exception:
            return None
        if not ok:
            try:
                _os.remove(path)
            except Exception:
                pass
            return None
        data['_verified_at'] = time.time()
        try:
            with open(path, 'wb') as _fh:
                _pk.dump(data, _fh)
        except Exception:
            pass
    _log('Extraction cache hit: {} ({} formats)'.format(video_id, len(data.get('formats') or [])), always=True)
    return data


def _store_extract(video_id, data):
    import os as _os
    import pickle as _pk
    if not isinstance(data, dict) or not data.get('formats'):
        return
    # Every path that reaches here ran _check_urls_servable already (fast
    # extract, authenticated extract, or a previous cache hit).
    data.setdefault('_created_at', time.time())
    data.setdefault('_verified_at', time.time())
    try:
        path = _os.path.join(_extract_cache_dir(), '{}.bin'.format(video_id))
        with open(path, 'wb') as _fh:
            _pk.dump(data, _fh)
        entries = sorted(
            ((_os.path.getmtime(_os.path.join(_extract_cache_dir(), name)), name)
             for name in _os.listdir(_extract_cache_dir())),
            reverse=False)
        for _, name in entries[:-_EXTRACT_CAP]:
            try:
                _os.remove(_os.path.join(_extract_cache_dir(), name))
            except Exception:
                pass
    except Exception:
        pass


def _codec_family(vcodec):
    vc = str(vcodec or '').lower()
    if vc.startswith(('av01', 'av1')):
        return 'av1'
    if vc.startswith(('vp9', 'vp09', 'vp8')):
        return 'vp9'
    if vc.startswith(('avc', 'h264')):
        return 'h264'
    return vc.split('.')[0] or vc


def _codec_name(vcodec):
    family = _codec_family(vcodec)
    return {'av1': 'AV1', 'vp9': 'VP9', 'h264': 'H.264 (AVC)'}.get(
        family, str(vcodec or '').upper())


def _quality_label(height, fps, vcodec, bitrate):
    text = '{}p{}'.format(height, fps) if fps and fps > 30 else '{}p'.format(height)
    codec = _codec_name(vcodec)
    if codec:
        text += ' \u2022 ' + codec
    if bitrate:
        text += ' \u2022 {:.1f} Mbps'.format(bitrate / 1000000.0)
    return text


def _quality_options_from(data):
    seen = set()
    options = []
    for fmt in data.get('formats', []):
        if fmt.get('container') not in ('mp4_dash', 'webm_dash'):
            continue
        vc = str(fmt.get('vcodec') or 'none')
        height = int(fmt.get('height') or 0)
        if vc == 'none' or height <= 0:
            continue
        fps = int(fmt.get('fps') or 0)
        rate = int(fmt.get('bitrate') or 0)
        key = (height, fps, _codec_family(vc))
        if key in seen:
            continue
        seen.add(key)
        label = _quality_label(height, fps, vc, rate)
        if fmt.get('hdr'):
            label += ' \u2022 HDR'
        options.append({
            'label': label,
            'quality': {'format_id': str(fmt.get('format_id') or ''),
                        'height': height, 'fps': fps, 'vcodec': vc},
            '_rate': rate,
        })
    options.sort(key=lambda o: (o['quality']['height'], o['_rate']), reverse=True)
    for opt in options:
        opt.pop('_rate', None)
    return options


def quality_options(video_id):
    """Extract once and list the real video streams for the chooser.

    Returns (data, options). Extraction failures yield empty options and the
    caller plays normally (same errors as a regular play). Live streams have
    no adaptive ladder, so they get no list either.
    """
    if not video_id:
        return None, []
    try:
        if _gate_remaining(_gate_key()) > 0:
            return None, []
    except Exception:
        pass
    try:
        data = _cached_extract(video_id)
    except Exception:
        data = None
    if data is None:
        try:
            data = _fast_extract(video_id)
        except Exception as exc:
            _log('quality options: extraction failed: {}'.format(str(exc)[:120]),
                 xbmc.LOGWARNING)
            data = None
        if data:
            try:
                _store_extract(video_id, data)
            except Exception:
                pass
    if not data or _detect_live_stream(data):
        return data, []
    return data, _quality_options_from(data)


def _clear_extract_cache():
    import os as _os
    import shutil as _sh
    try:
        _sh.rmtree(_extract_cache_dir(), ignore_errors=True)
        return True
    except Exception:
        return False


def _gate_file():
    return xbmcvfs.translatePath('special://temp/yt_gate_until')


def _gate_remaining(family=None):
    now = time.time()
    key = family or _gate_key()
    until = _gate_until.get(key, 0.0)
    if now < until:
        return until - now
    for stored_key, stored_until in _gate_read_file().items():
        if stored_until > _gate_until.get(stored_key, 0.0):
            _gate_until[stored_key] = stored_until
    until = _gate_until.get(key, 0.0)
    if now < until:
        return until - now
    return 0


def _other_family_clean(key):
    other = {'ipv4': 'ipv6', 'ipv6': 'ipv4'}.get(key)
    if not other:
        return ''
    if _gate_remaining(other) > 0:
        return ''
    try:
        import config as _config
        if not _config.family_reachable(other, fresh=True):
            return ''
    except Exception:
        pass
    return other


def _set_gate(family=None):
    if family is None and not _DIRECT_PLAYBACK[0]:
        try:
            if netproxy.configured() is not None:
                # Do not cache a proxy gate: its exit IP can rotate, and the
                # next attempt may be clean. The next play tries again.
                return
        except Exception:
            pass
    key = family or _gate_key()
    _gate_until[key] = time.time() + _GATE_MINUTES * 60
    _gate_write_file()



def _tmdb_details_plot(tmdb_id, dbtype):
    try:
        import requests as _rq
        media_type = 'tv' if (dbtype or '').lower() in ('tvshow', 'tv', 'season', 'episode') else 'movie'
        r = _rq.get('https://api.themoviedb.org/3/{}/{}?api_key={}&language=en-US'.format(
            media_type, tmdb_id, _TMDB_API_KEY), timeout=10)
        d = r.json()
        if not isinstance(d, dict):
            return '', '', '', ''
        ov = d.get('overview') or ''
        cos = d.get('production_companies') or [] or d.get('networks') or []
        st = cos[0].get('name') if cos and isinstance(cos, list) and cos[0].get('name') else ''
        tg = (d.get('tagline') or '').strip()
        gn = [g.get('name') for g in (d.get('genres') or []) if g.get('name')]
        return ov, st, tg, gn
    except Exception as e:
        _log('TMDb details plot error: {}'.format(str(e)[:120]), xbmc.LOGWARNING)
        return '', '', '', []


def _youtube_info_plot(channel='', views='', vdate='', dur=0, snippet=''):
    """Info panel block, identical to the TMDb Movies one."""
    views = views or ''
    import config
    vdate = config.relative_date(vdate)
    if vdate and vdate in views:
        vdate = ''
    lines = []
    if channel:
        lines.append('[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(channel))
    stats = []
    if views:
        stats.append('[B][COLOR FFFFD700]{}[/COLOR][/B]'.format(views))
    if vdate:
        stats.append('[B][COLOR FFFF69B4]{}[/COLOR][/B]'.format(vdate))
    if dur:
        try:
            seconds = int(dur)
        except (TypeError, ValueError):
            seconds = 0
        if seconds > 0:
            hours, rest = divmod(seconds, 3600)
            minutes, secs = divmod(rest, 60)
            label = ('{}:{:02d}:{:02d}'.format(hours, minutes, secs) if hours
                     else '{}:{:02d}'.format(minutes, secs))
            stats.append('[B][COLOR FF87CEEB]{}[/COLOR][/B]'.format(label))
    if stats:
        lines.append(' - '.join(stats))
    head = '\n'.join(lines)
    try:
        from lists import clean_title
        body = clean_title(snippet, single_line=False)
    except Exception:
        body = str(snippet or '').strip()
    if body:
        return (head + '\n\n' + body) if head else body
    return head


def _set_progressive_subtitles(li, captions, port):
    """External subtitle tracks for the non DASH playback paths."""
    if not captions:
        return
    base = 'http://127.0.0.1:{}/'.format(port) if port else ''
    urls = []
    for track in captions:
        url = unquote(track.get('url') or '')
        if not url:
            continue
        urls.append(base + url)
    if urls:
        try:
            li.setSubtitles(urls)
            _log('External subtitle tracks attached: {}'.format(len(urls)))
        except Exception as exc:
            _log('setSubtitles failed: {}'.format(str(exc)[:90]), xbmc.LOGWARNING)


def _detect_live_stream(data):
    """True only for a stream that is live *and* carries its HLS manifest.

    `isLiveContent` stays true after a stream ends (premieres, concerts, news),
    so the flag alone is not enough: on such a video the live branch would skip
    DASH (`mpd = None`) and, with no `hlsManifestUrl`, leave no playable source
    at all. No manifest also means there is no playlist to filter, so live mode
    has nothing to do - the video is treated as VOD.

    Fallback for cached extracts made before the field existed: the
    `manifest_duration/` token only appears in live manifest URLs.
    """
    data = data or {}
    manifest = data.get('manifest_url') or ''
    flag = data.get('is_live', None)
    if flag is None:
        live = isinstance(manifest, str) and 'manifest_duration/' in manifest
    else:
        live = bool(flag)
    return bool(live) and bool(manifest)


def _stream_headers_string(*maps):
    """`K=V&K2=V2` from several header maps, without duplicate keys.

    ISA receives headers as one string; gluing two maps together put
    `User-Agent` in twice (the extractor returns it again), and two values for
    the same key are not guaranteed to be resolved the same way. Keys are
    compared case-insensitively and later maps win.
    """
    merged = {}
    for mapping in maps:
        for key, value in (mapping or {}).items():
            if not key or value is None:
                continue
            merged[str(key).strip().lower()] = (str(key), str(value))
    return '&'.join('{}={}'.format(key, value)
                    for key, value in merged.values())


def _filter_live_playlist(text):
    """Master playlist without audio group 233, keeping the AAC-LC 234 one.

    Group 233 is the stream YouTube ships without working audio on some live
    channels; dropping its `#EXT-X-MEDIA` line and every variant that asks for
    it (`AUDIO="233"` plus the URI line that follows) leaves only 234.

    Returns None when nothing playable is left, so the caller can fall back to
    the untouched manifest instead of handing the player an empty playlist.
    """
    out = []
    skip_uri = False
    for line in (text or '').splitlines():
        tag = line.strip()
        if skip_uri:
            # The dropped variant's URI is the next line that is not a tag.
            if tag and not tag.startswith('#'):
                skip_uri = False
                continue
            out.append(line)
            continue
        if tag.startswith('#EXT-X-MEDIA:') and 'GROUP-ID="233"' in tag:
            continue
        if tag.startswith('#EXT-X-STREAM-INF:') and 'AUDIO="233"' in tag:
            skip_uri = True
            continue
        out.append(line)
    if not any('#EXT-X-STREAM-INF' in line for line in out):
        return None
    # Hint for the live edge (60s back). Not every player reads it from a
    # master playlist; the seek that matters is the resume point set on the
    # list item in play_youtube.
    if out and out[0].strip().upper() == '#EXTM3U':
        out.insert(1, '#EXT-X-START:TIME-OFFSET=-60.0')
    else:
        out.insert(0, '#EXT-X-START:TIME-OFFSET=-60.0')
    return '\n'.join(out) + '\n'


def play_youtube(video_id, title=None, genre=None, year=None,
                 tmdb_id=None, dbtype=None, season=None, episode_num=None,
                 plot=None, studio=None, tagline=None, lang=None,
                 channel=None, views=None, vdate=None, dur=None, snippet=None,
                 image=None, audio_only=None, max_res=None, quality=None):
    _PLAY_OVERRIDES['audio_only'] = (
        bool(audio_only) if audio_only is not None else None)
    try:
        _PLAY_OVERRIDES['max_res'] = int(max_res) if max_res else None
    except (TypeError, ValueError):
        _PLAY_OVERRIDES['max_res'] = None
    _PLAY_OVERRIDES['quality'] = quality if isinstance(quality, dict) else None
    _t_start = time.time()
    _cleanup_old_mpd()
    _DIRECT_PLAYBACK[0] = False
    _proxy_fallback = False
    try:
        _proxy_fallback = bool(netproxy.configured()
                               and netproxy.fallback_enabled())
    except Exception:
        pass

    _gate_family = _gate_key()
    _remaining = _gate_remaining(_gate_family)
    if _remaining > 0:
        _mins = int(_remaining // 60) + 1
        if _proxy_fallback and _gate_family.startswith('proxy:'):
            _log('Proxy gate cached; using the direct connection for this video',
                 xbmc.LOGWARNING, always=True)
            _DIRECT_PLAYBACK[0] = True
        else:
            _alt = _other_family_clean(_gate_family)
            if _alt:
                raise Exception('YouTube is rate-limiting {} right now (anti-bot). '
                                'Switch IP family to {} and retry at once, or leave '
                                'it alone for about {} min.'.format(
                                    _gate_family.upper(), _alt, _mins))
            raise Exception('YouTube is rate-limiting this IP right now (anti-bot). '
                            'Leave it alone for about {} min, then retry.'.format(_mins))

    # Rate-limit: random delay between extractions to avoid bot detection.
    # Cache hits skip the wait entirely (no API call follows anyway).
    data = None if _DIRECT_PLAYBACK[0] else _cached_extract(video_id)
    raw_tainted = None
    last_err = ''
    permanent = False
    gated = False
    fresh = False
    family_switched = False
    if data is None:
        global _last_extract_time
        elapsed = time.time() - _last_extract_time
        min_gap = 3 + random.random() * 5  # 3-8 seconds
        if _last_extract_time > 0 and elapsed < min_gap:
            wait = min_gap - elapsed
            _log('Waiting {:.1f}s before next extraction to avoid bot detection'.format(wait))
            xbmc.sleep(int(wait * 1000))
        _last_extract_time = time.time()

        url = 'https://www.youtube.com/watch?v={}'.format(video_id)
        _log('Extracting: {}'.format(url), always=True)

    # Innertube-only extraction (pure Python, no yt-dlp, no JS runtime,
    # no third-party binaries): replicates plugin.video.youtube's working
    # ios_testsuite client. Falls back to an emergency progressive (muxed)
    # format when the DASH URL-set is tainted/blocked.
    for attempt in range(3):
        if data is None:
            data = _fast_extract(video_id)
            fresh = bool(data)
        if data:
            break
        try:
            raw_tainted = _extract_innertube_ios(video_id)
        except Exception as _e:
            last_err = str(_e)
            raw_tainted = None
        gated = _is_bot_gate(last_err)
        permanent = _is_permanent_error(last_err)
        if permanent:
            _log('Permanent unavailability (private/geo-block); skipping retries',
                 xbmc.LOGWARNING)
            try:
                import store as _store
                _store.mark_unplayable(video_id, last_err)
            except Exception:
                pass
            break
        if gated:
            if _proxy_fallback and not _DIRECT_PLAYBACK[0]:
                _log('YouTube blocked the proxy exit IP; using the direct '
                     'connection for this video', xbmc.LOGWARNING, always=True)
                _DIRECT_PLAYBACK[0] = True
                last_err = ''
                gated = False
                continue
            # IP level penalty: seconds matter far more than milliseconds.
            _pause = 8000 + int(random.random() * 4000)
            _log('YouTube anti bot gate; retrying in {}ms (attempt {}/3)'.format(
                _pause, attempt + 1), xbmc.LOGWARNING)
            if _flip_ip_family_on_gate():
                family_switched = True
            xbmc.sleep(_pause)
            continue
        _log('Extraction attempt {} failed; retrying ({}/3)'.format(
            attempt + 1, attempt + 1), xbmc.LOGWARNING)
        xbmc.sleep(int(1500 + random.random() * 2000))

    fallback_fmt = None
    if not data:
        fallback_fmt = _find_clean_progressive(raw_tainted) if raw_tainted else None
        if fallback_fmt:
            _log('All DASH extractions tainted; falling back to progressive itag {}'.format(
                fallback_fmt.get('format_id')), xbmc.LOGWARNING)
        elif (gated and _account_connected() and not _DIRECT_PLAYBACK[0]):
            # Alternate trailers are gated exactly the same way, so go straight
            # to the account instead of burning more requests.
            if _gate_remaining() > 0:
                _log('Bot gate already known active; skipping authenticated retry')
            else:
                _log('Bot gate active and no alternate trailer; trying the linked account')
                data = _authenticated_extract(video_id)
                if data:
                    fresh = True
                    gated = False
        if gated and not data and not fallback_fmt:
            if _DIRECT_PLAYBACK[0]:
                _log('Bot gate active on both the proxy and the direct connection',
                     xbmc.LOGWARNING)
                _set_gate()
                raise Exception('YouTube blocked both the proxy and this direct '
                                'connection ("Sign in to confirm you are not a '
                                'bot"). Try another proxy or wait about 15 min.')
            try:
                _on_proxy = netproxy.configured() is not None
            except Exception:
                _on_proxy = False
            _set_gate()
            if _on_proxy:
                _log('Bot gate active on the proxy; cannot recover',
                     xbmc.LOGWARNING)
                raise Exception('YouTube blocked the configured proxy '
                                '("Sign in to confirm you are not a bot"). Use '
                                'another proxy, or turn on "Play directly if the '
                                'proxy is blocked" in Settings.')
            _log('Bot gate active, authenticated extract failed too; cannot recover',
                 xbmc.LOGWARNING)
            raise Exception('YouTube blocked this IP ("Sign in to confirm you are '
                            'not a bot"). Wait about 15 min without playing, then retry.')
        elif gated:
            _log('Bot gate active and no account linked; cannot recover',
                 xbmc.LOGWARNING)
            _set_gate()
            if _DIRECT_PLAYBACK[0]:
                raise Exception('YouTube blocked both the proxy and this direct '
                                'connection ("Sign in to confirm you are not a '
                                'bot"). Try another proxy or wait about 15 min.')
            raise Exception('YouTube blocked this IP ("Sign in to confirm you are '
                            'not a bot"). Link your YouTube account in My YouTube '
                            'to keep playing, or try another network.')
        else:
            permanent = _is_permanent_error(last_err)
            if permanent:
                alt = _try_alt_trailer(video_id, title, year, tmdb_id, dbtype,
                                       season=season, excluded={video_id})
                if alt:
                    data = alt
                    fresh = True
            if not data:
                err_msg = 'Extraction failed for ' + video_id
                _log(err_msg, xbmc.LOGERROR)
                raise Exception(err_msg)

    if data and fresh and family_switched:
        # A fresh extraction succeeded only after the family switch: that is
        # evidence, so auto mode keeps using it from now on.
        import config
        _log('Extraction succeeded on IP family {}'.format(
            config.current_ip_family()), xbmc.LOGWARNING)
        config.learn_ip_family(config.current_ip_family())

    # A clip asked for in 4K and answered with 1080p is asked again: YouTube
    # hands out the high resolutions only now and then, so the same trailer
    # can come as 4K on one device and as 1080p on another one, minutes
    # apart. The better answer is the one that gets cached.
    if data:
        _better = _maybe_fetch_hires(video_id, data, fresh=fresh)
        if _better is not data:
            data = _better
            fresh = True

    if data and fresh and not _DIRECT_PLAYBACK[0]:
        # Direct stream URLs are bound to the direct exit IP; caching them
        # would hand proxy playback an URL the proxy cannot fetch. A cache
        # hit is not written again: rewriting resets the file time and kept
        # expired URLs alive forever.
        _store_extract(video_id, data)
    _log('Title: {} | Duration: {}s'.format(
        (data or {}).get('title', '?'), (data or {}).get('duration', '?')))

    li = xbmcgui.ListItem()
    # Kodi's content lookup HEADs the resolved URL with a 20 s timeout before
    # OpenFile; when the local proxy thread cannot answer in time the whole
    # GUI waits out that timeout ("CCurlFile::Stat ... Timeout") and only then
    # the clip opens. ISA reads the manifest itself, so the lookup is pure
    # risk - plugin.video.youtube disables it for the same reason.
    try:
        li.setContentLookup(False)
    except Exception:
        pass
    display_title = (data or {}).get('title') or title or 'Trailer'
    try:
        from lists import clean_title
        display_title = clean_title(display_title) or display_title
    except Exception:
        pass
    tag = li.getVideoInfoTag()
    tag.setTitle(display_title)
    tag.setOriginalTitle(display_title)
    if year and str(year).isdigit():
        tag.setYear(int(year))
    if season is not None:
        try:
            tag.setSeason(int(season))
            if episode_num:
                tag.setEpisode(int(episode_num))
        except Exception:
            pass
    genres_list = []
    if genre:
        genres_list = [g.strip() for g in genre.replace('/', ',').split(',') if g.strip()]
        tag.setGenres(genres_list)
    if tagline:
        tag.setTagLine(tagline)
    _art = (data or {}).get('thumbnail') or image or ''
    try:
        from lists import player_art
        _thumb = player_art(_art, video_id)
    except Exception:
        _thumb = _art
    li.setArt({'thumb': _thumb, 'poster': _thumb, 'fanart': _thumb})
    yt_plot = _youtube_info_plot(channel, views, vdate, dur, snippet)
    try:
        from lists import clean_title
    except Exception:
        clean_title = None

    def _cleaned(text):
        try:
            return clean_title(text, single_line=False) if clean_title else text
        except Exception:
            return text

    if plot:
        tag.setPlot(_cleaned(plot))
    elif yt_plot:
        tag.setPlot(yt_plot)
    if studio:
        tag.setStudios([studio])
    try:
        if dur and int(dur) > 0:
            tag.setDuration(int(dur))
    except (TypeError, ValueError):
        pass
    if dbtype and (dbtype.lower() in ('episode', 'season')) and tmdb_id and season is not None and not plot:
        # Episoade: overview-ul EPISODULUI cu eticheta SxxEyy (plotul serialului
        # e separat si derutant, ex "The Chronicle of 1812"). Sezoane:
        # overview-ul SEZONULUI. Interogam direct: harta veche dbtype->tip
        # mediu nu cunostea 'episode' si interoga /movie/{id}!
        try:
            import requests as _rq2
            _lng = lang or 'en-US'

            def _req(path):
                r2 = _rq2.get('https://api.themoviedb.org/3/{}?api_key={}&language={}'.format(
                    path, _TMDB_API_KEY, _lng), timeout=10)
                d2 = r2.json() if r2.status_code == 200 else {}
                if (not d2 or d2.get('success') is False) and _lng != 'en-US':
                    r2 = _rq2.get('https://api.themoviedb.org/3/{}?api_key={}&language=en-US'.format(
                        path, _TMDB_API_KEY), timeout=10)
                    d2 = r2.json() if r2.status_code == 200 else {}
                return d2 or {}

            if dbtype.lower() == 'episode' and episode_num:
                _ep = _req('tv/{}/season/{}/episode/{}'.format(tmdb_id, season, episode_num))
                if _ep.get('overview'):
                    tag.setPlot('[COLOR FF20B2AA]S{:02d}E{:02d}[/COLOR]  {}'.format(
                        season, episode_num, _cleaned(_ep['overview'])))
            else:
                _se = _req('tv/{}/season/{}'.format(tmdb_id, season))
                if _se.get('overview'):
                    tag.setPlot(_cleaned(_se['overview']))
        except Exception as _e:
            _log('Season/episode plot error: {}'.format(str(_e)[:120]), xbmc.LOGWARNING)
    elif (not plot or not studio) and tmdb_id:
        _dov, _dst, _dtg, _dgn = _tmdb_details_plot(tmdb_id, dbtype)
        if not plot and (_dov or _dtg):
            _head = ''
            _gns = ', '.join(_dgn) if isinstance(_dgn, list) else (_dgn or '')
            if _dtg and _gns:
                _head = '[B][COLOR yellow]' + _dtg + '[/COLOR][/B] | [B][COLOR FF00CED1]' + _gns + '[/COLOR][/B]\n'
            elif _dtg:
                _head = '[B][COLOR yellow]' + _dtg + '[/COLOR][/B]\n'
            elif _gns:
                _head = '[B][COLOR FF00CED1]' + _gns + '[/COLOR][/B]\n'
            tag.setPlot(_head + _cleaned(_dov))
        if _dst and not studio:
            tag.setStudios([_dst])
    try:
        _log('Resolve tag plot={} chars studios={} tagline={} genre_len={}'.format(len(plot or ''), [studio] if studio else [], len(tagline or ''), len(genre or '')))
    except:
        pass

    # Build YouTube CDN headers for InputStream Adaptive segment requests
    yt_headers = dict(_YT_HEADERS)
    for fmt in (data or {}).get('formats', []):
        fh = fmt.get('http_headers') or {}
        for k, v in fh.items():
            if k.lower() not in ('user-agent', 'accept'):
                yt_headers[k] = v

    # A stream is "live" only when YouTube says so (isLive / isLiveContent
    # without isPostLiveDvr). Merely exposing an HLS manifest URL is NOT
    # enough: every VOD also ships hlsManifestUrl, and treating those as live
    # made normal tracks resume ~59 min in (setResumePoint fallback). Fall back
    # to the manifest URL's manifest_duration token for older cached extracts
    # that predate the is_live field.
    _is_live_stream = _detect_live_stream(data)

    _subs = [] if _is_live_stream else _playback_captions(data)
    _publish_subtitle_plan(video_id, _subs)

    port = None
    if data and (data.get('formats') or _is_live_stream):
        # Proxy is needed for DASH (non-live) and to serve the filtered HLS
        # manifest for live streams. Un live fara `formats` are nevoie de proxy
        # exact pentru manifest, deci nu-l conditionam doar de DASH.
        # The service keeps one running for the session; only when it is not
        # there (it starts a moment after Kodi, or it failed) does this
        # invocation start its own, which then holds the invoker open for the
        # playback - see start_shared_proxy().
        port = shared_proxy_port() or _start_proxy()
    proxy_base = 'http://127.0.0.1:{}/'.format(port) if port else ''
    # Segments go straight to googlevideo unless a proxy really has to carry
    # them: the local hop is Python (one GIL, 64 KB chunks) and only exists to
    # forward through the configured proxy or to retry tainted URLs. Without a
    # configured proxy it just adds latency to the start and to every segment,
    # which is exactly what plugin.video.youtube avoids by rewriting the MPD
    # only when its relay is enabled.
    try:
        _relay_segments = bool(port and not _DIRECT_PLAYBACK[0]
                               and netproxy.video_enabled())
    except Exception:
        _relay_segments = False
    _stream_base = proxy_base if _relay_segments else ''
    if _is_live_stream:
        mpd, headers = None, {}
    else:
        mpd, headers = _build_mpd(
            data, _stream_base, video_id, subs_base=proxy_base,
            captions=_subs
        ) if data else (None, {})
    _log('Startup: {:.2f}s from the play request to the stream, {} formats'.format(
        time.time() - _t_start, len((data or {}).get('formats', []))), always=True)

    if fallback_fmt:
        direct_url = fallback_fmt.get('url')
        _log('Progressive fallback direct URL (ext={})'.format(fallback_fmt.get('ext', '?')))
        li.setPath(_relay_video(direct_url, port or netproxy.relay_port()))
        fh = fallback_fmt.get('http_headers') or {}
        hdr = '&'.join('{}={}'.format(k, v) for k, v in fh.items())
        if hdr:
            li.setProperty('inputstream.adaptive.stream_headers', hdr)
        li.setProperty(IA_PROP, 'inputstream.adaptive')
        _set_progressive_subtitles(li, _playback_captions(data), port)
        return li

    if mpd:

        mpd_path = 'special://temp/yt_{}.mpd'.format(video_id)
        local_mpd = xbmcvfs.translatePath(mpd_path)
        try:
            with open(local_mpd, 'w') as f:
                f.write(mpd)
        except Exception as exc:
            _log('MPD write failed: {}'.format(str(exc)[:90]),
                 xbmc.LOGWARNING)
        _mpd_remember(mpd_path, mpd)

        # Set stream_headers so Kodi sends YouTube UA/Origin/Referer directly to CDN
        hdr_parts = []
        for k, v in yt_headers.items():
            hdr_parts.append('{}={}'.format(k, v))
        if hdr_parts:
            li.setProperty('inputstream.adaptive.stream_headers', '&'.join(hdr_parts))

        proxy_url = 'http://127.0.0.1:{}/mpd/{}.mpd'.format(port, video_id)

        max_height = 0
        max_width = 0
        _picked = _PLAY_OVERRIDES.get('quality')
        cap_h = (int(_picked.get('height') or 0) if _picked
                 else _max_res_height())
        if not _audio_only():
            for fmt in data.get('formats', []):
                h = fmt.get('height', 0) or 0
                if (fmt.get('vcodec', 'none') != 'none'
                        and 0 < h <= cap_h and h > max_height):
                    max_height = h
                    max_width = fmt.get('width', 0) or 0

        li.setPath(proxy_url)
        li.setProperty(IA_PROP, 'inputstream.adaptive')
        if max_width and max_height:
            li.setProperty('inputstream.adaptive.stream_res', '{}x{}'.format(max_width, max_height))
        _log('DASH MPD via proxy on port {} (max res: {}x{})'.format(port, max_width, max_height))
        return li

    if data and data.get('manifest_url'):
        _log('HLS manifest' + (' (live)' if _is_live_stream else ''))
        play_path = _relay_video(
            data['manifest_url'], port or netproxy.relay_port())
        if _is_live_stream and port:
            # The master playlist is 1-2 KB, so a 4s ceiling is plenty; a slow
            # answer must not hold the start back. Every failure below keeps the
            # untouched manifest, which still plays (only without the audio
            # group fix), instead of leaving the player with no source.
            try:
                import urllib.request as _ur
                req = _ur.Request(data['manifest_url'], headers=yt_headers)
                _open = (netproxy.urlopen
                         if netproxy.video_enabled() and not _DIRECT_PLAYBACK[0]
                         else _ur.urlopen)
                with _open(req, timeout=4) as _resp:
                    _text = _resp.read().decode('utf-8', 'replace')
                _filtered = _filter_live_playlist(_text)
                if not _filtered:
                    _log('Live HLS filter left no variants; using the original manifest',
                         xbmc.LOGWARNING)
                else:
                    _m3u8 = 'special://temp/yt_live_{}.m3u8'.format(video_id)
                    _local = xbmcvfs.translatePath(_m3u8)
                    if (netproxy.video_enabled() and port
                            and not _DIRECT_PLAYBACK[0]):
                        _filtered = _rewrite_hls(
                            _filtered, data['manifest_url'], port)
                    with open(_local, 'w', encoding='utf-8') as _f:
                        _f.write(_filtered)
                    _local_url = 'http://127.0.0.1:{}/{}'.format(port, _m3u8)
                    # Read it back through the proxy before handing it to ISA:
                    # if the local path were wrong the player would fail with no
                    # way back, and the original manifest is one line away.
                    try:
                        # Direct connection: a system proxy in the environment
                        # must not swallow a 127.0.0.1 request, or every live
                        # stream would quietly fall back to the unfiltered list.
                        _probe = _ur.build_opener(_ur.ProxyHandler({}))
                        with _probe.open(_local_url, timeout=3) as _check:
                            _check.read(512)
                        play_path = _local_url
                        _log('Live HLS filtered to AAC-LC (group 234): {} -> {} variants'.format(
                            sum(1 for l in _text.splitlines() if 'EXT-X-STREAM-INF' in l),
                            sum(1 for l in _filtered.splitlines() if 'EXT-X-STREAM-INF' in l)))
                    except Exception as _pexc:
                        _log('Live HLS filtered manifest not served ({}); using the '
                             'original'.format(str(_pexc)[:70]), xbmc.LOGWARNING)
            except Exception as _exc:
                _log('Live HLS filter failed ({}); using the original manifest'.format(
                    str(_exc)[:90]), xbmc.LOGWARNING)
        li.setPath(play_path)
        li.setProperty(IA_PROP, 'inputstream.adaptive')
        # Mirror plugin.video.youtube: tell ISA explicitly that this is HLS.
        if KODI_VERSION < 21:
            li.setProperty('inputstream.adaptive.manifest_type', 'hls')
        # Headers for both manifest and segments (YouTube plugin sets both).
        # O singura harta: extractorul retrimite chei care exista deja in
        # yt_headers, iar lipirea a doua stringuri le dublea.
        joined = _stream_headers_string(yt_headers,
                                        data.get('http_headers') or {})
        if joined:
            li.setProperty('inputstream.adaptive.stream_headers', joined)
            li.setProperty('inputstream.adaptive.manifest_headers', joined)
        li.setProperty('inputstream.adaptive.stream_selection_type', 'adaptive')
        if _is_live_stream:
            if KODI_VERSION < 21:
                li.setProperty('inputstream.adaptive.live_delay', '60')
            try:
                import json as _json
                import re as _re
                _m = _re.search(r'manifest_duration/(\d+)', data['manifest_url'] or '')
                if _m:
                    _dur = int(_m.group(1))
                    _limit = min(_dur, 4 * 60 * 60)
                    # No `live_delay` here: ISA 21.5 rejects it as an unknown
                    # manifest_config key ("Unsupported \"live_delay\" config")
                    # and prints an error on every live start.
                    li.setProperty('inputstream.adaptive.manifest_config',
                                   _json.dumps({'timeshift_bufferlimit': _limit,
                                                'hls_fix_mediasequence': True}))
                    # Start near the live edge (60s before the end of the DVR window)
                    # instead of the beginning, where audio is often missing.
                    try:
                        _info = li.getVideoInfoTag()
                        _info.setDuration(int(_dur))
                        _info.setResumePoint(max(0, int(_dur) - 60), float(_dur))
                    except Exception:
                        pass
                else:
                    # No DVR window length in the URL: keep the timeshift
                    # behaviour but do not force a bogus resume point.
                    li.setProperty('inputstream.adaptive.manifest_config',
                                   _json.dumps({'hls_fix_mediasequence': True}))
                # Allow ISA to timeshift so a lagging audio stream can catch up.
                li.setProperty('inputstream.adaptive.play_timeshift_buffer', 'true')
            except Exception:
                pass
        return li

    direct_url = (data or {}).get('url')
    if direct_url:
        _log('Direct URL: ext={}'.format(data.get('ext', '?')))
        li.setPath(_relay_video(direct_url, port or netproxy.relay_port()))
        http_headers = data.get('http_headers', {})
        if http_headers:
            hdr = '&'.join('{}={}'.format(k, v) for k, v in http_headers.items())
            li.setProperty('inputstream.adaptive.stream_headers', hdr)
        return li

    raise Exception('No playable streams found for video_id: {}'.format(video_id))
