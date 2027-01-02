# -*- coding: utf-8 -*-
"""Subtitle tracks embedded in an MKV served over HTTP (Range requests).

Used for direct HTTP links (debrid services such as TorBox): Kodi plays the URL
and the subtitle add-on reads small pieces of the same file:

  * the first 512 KB -> Tracks (which subtitle tracks exist and their language);
  * the Cues index at the end of the file -> where each subtitle block sits;
  * one ~4 KB window per subtitle cue -> the text.

The whole file is never downloaded. Only S_TEXT/UTF8 (SRT) tracks that have
points in the Cues index can be read. A server that answers 200 instead of 206
(no partial requests) stops the reader.

The code is a small, self-contained Matroska reader written for this add-on.
"""

import re
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, unquote_plus

import simple_http as requests


class MkvRemoteError(Exception):
    pass


class MkvRateLimited(MkvRemoteError):
    """The server answered 429 (too many requests). wait = Retry-After seconds."""

    def __init__(self, wait=60.0):
        MkvRemoteError.__init__(self, 'HTTP 429 rate limited')
        self.wait = wait


class MkvNoMultiRange(MkvRemoteError):
    """The server does not answer a multi-range request with multipart data."""
    pass


class MkvTooManyRanges(MkvRemoteError):
    """The server refused a multi-range request (HTTP 416): use fewer ranges."""
    pass


def _retry_after_seconds(value):
    try:
        return max(1.0, float(str(value).strip()))
    except Exception:
        return 60.0


# ── EBML / Matroska element IDs ────────────────────────────────────
EBML = 0x1A45DFA3
SEGMENT = 0x18538067
SEEKHEAD = 0x114D9B74
SEEK = 0x4DBB
SEEKID = 0x53AB
SEEKPOS = 0x53AC
INFO = 0x1549A966
TIMESTAMP_SCALE = 0x2AD7B1
TRACKS = 0x1654AE6B
TRACK_ENTRY = 0xAE
TRACK_NUMBER = 0xD7
TRACK_TYPE = 0x83
CODEC_ID = 0x86
LANGUAGE = 0x22B59C
NAME = 0x536E
FLAG_DEFAULT = 0x88
FLAG_FORCED = 0x55AA
CONTENT_ENCODINGS = 0x6D80
CONTENT_COMPRESSION = 0x5034
CONTENT_COMP_ALGO = 0x4254
CONTENT_COMP_SETTINGS = 0x4255
CUES = 0x1C53BB6B
CUE_POINT = 0xBB
CUE_TIME = 0xB3
CUE_TRACK_POSITIONS = 0xB7
CUE_TRACK = 0xF7
CUE_CLUSTER_POSITION = 0xF1
CUE_RELATIVE_POSITION = 0xF0
CLUSTER = 0x1F43B675
CLUSTER_TIMESTAMP = 0xE7
SIMPLE_BLOCK = 0xA3
BLOCK_GROUP = 0xA0
BLOCK = 0xA1
BLOCK_DURATION = 0x9B
CUES_ID_BYTES = b'\x1c\x53\xbb\x6b'

HEAD_BYTES = 512 * 1024
TAIL_BYTES = 2 * 1024 * 1024
MAX_CUES_BYTES = 8 * 1024 * 1024
BLOCK_WINDOW_BEFORE = 1400
BLOCK_WINDOW_AFTER = 2600
BATCH_RANGES = 128
BATCH_WORKERS = 8  # single-range fallback: servers without multi-range answer one request per cue
RATE_LIMIT_RETRIES = 5
WORKERS = 4
RETRIES = 2
REQUEST_TIMEOUT = 20.0


def split_url_auth(url):
    """'https://user:pass@host/path' -> ('https://host/path', 'user:pass').

    EasyNews auto links carry a password with '@' in it
    (https://user:Angeli1234@@members.easynews.com/...): URL parsers split the
    port at the first ':' and fail with "nonnumeric port". The credentials are
    taken out of the URL (last '@' before the path) and sent as a Basic auth
    header instead.
    """
    text = str(url or '')
    if '://' not in text:
        return text, ''
    scheme, rest = text.split('://', 1)
    if scheme.lower() not in ('http', 'https'):
        return text, ''
    slash = rest.find('/')
    authority = rest if slash < 0 else rest[:slash]
    tail = '' if slash < 0 else rest[slash:]
    if '@' not in authority:
        return text, ''
    userinfo, host = authority.rsplit('@', 1)
    if not host:
        return text, ''
    # The link may carry the credentials percent-encoded (Kodi/TMDb Movies
    # quote the password: 'Angeli1234%40') or already decoded ('Angeli1234@'):
    # the Basic auth header always needs the real user:password text.
    if ':' in userinfo:
        user, password = userinfo.split(':', 1)
        userinfo = '%s:%s' % (unquote(user), unquote(password))
    else:
        userinfo = unquote(userinfo)
    return '%s://%s%s' % (scheme, host, tail), userinfo


def parse_kodi_link(raw_link):
    """Split a Kodi playback URL 'url|Header=value&Header=value' -> (url, headers)."""
    raw = str(raw_link or '')
    if '|' in raw:
        url, opts = raw.split('|', 1)
    else:
        url, opts = raw, ''
    headers = {}
    for pair in opts.split('&'):
        if '=' in pair:
            key, value = pair.split('=', 1)
            key = key.strip()
            if key:
                headers[key] = unquote_plus(value)
    url, auth = split_url_auth(url.strip())
    if auth and not any(k.lower() == 'authorization' for k in headers):
        try:
            import base64
            headers['Authorization'] = 'Basic ' + base64.b64encode(
                auth.encode('utf-8')).decode('ascii')
        except Exception:
            pass
    return url, headers


# ── EBML helpers ───────────────────────────────────────────────────
def _vint(buf, pos, keep_marker=False):
    """Read an EBML variable size integer. Returns (value, length).

    keep_marker=True returns the raw bytes (used for element IDs).
    keep_marker=False returns the value; None means 'unknown size'.
    """
    if pos < 0 or pos >= len(buf):
        raise MkvRemoteError('vint outside buffer')
    first = buf[pos]
    if first == 0:
        raise MkvRemoteError('bad vint')
    length = 1
    mask = 0x80
    while not (first & mask):
        mask >>= 1
        length += 1
    if pos + length > len(buf):
        raise MkvRemoteError('truncated vint')
    value = first if keep_marker else (first & (mask - 1))
    if not keep_marker and value == mask - 1:
        if all(b == 0xFF for b in buf[pos + 1:pos + length]):
            return None, length
    for k in range(1, length):
        value = (value << 8) | buf[pos + k]
    return value, length


def _children(buf, start, end):
    """Yield (element_id, data_start, size) for the elements in buf[start:end]."""
    pos = start
    while pos < end:
        try:
            eid, elen = _vint(buf, pos, True)
            size, slen = _vint(buf, pos + elen, False)
        except MkvRemoteError:
            break
        data_start = pos + elen + slen
        if data_start > end:
            break
        if size is None:
            yield eid, data_start, end - data_start
            break
        if data_start + size > end:
            yield eid, data_start, end - data_start
            break
        yield eid, data_start, size
        pos = data_start + size


def _uint(buf, start, size):
    return int.from_bytes(buf[start:start + size], 'big')


def _str(buf, start, size):
    return bytes(buf[start:start + size]).decode('utf-8', 'replace').strip('\x00')


def _parse_multipart(data, content_type):
    """Parse a multipart/byteranges body -> {range_start: bytes}."""
    match = re.search(r'boundary=([^;\s]+)', content_type or '', re.IGNORECASE)
    if not match:
        raise MkvNoMultiRange('multipart boundary missing')
    boundary = ('--' + match.group(1).strip('"')).encode('ascii', 'ignore')
    parts = {}
    for chunk in data.split(boundary):
        chunk = chunk.lstrip(b'\r\n')
        if not chunk or chunk.startswith(b'--'):
            continue
        if b'\r\n\r\n' not in chunk:
            continue
        head, body = chunk.split(b'\r\n\r\n', 1)
        if body.endswith(b'\r\n'):
            body = body[:-2]
        found = re.search(rb'Content-Range:\s*bytes\s+(\d+)-(\d+)/(\d+|\*)', head, re.IGNORECASE)
        if not found:
            continue
        parts[int(found.group(1))] = body
    return parts


# ── HTTP Range reader ──────────────────────────────────────────────
class _Reader(object):
    """Small Range reader with one keep-alive session per thread."""

    def __init__(self, url, headers):
        self.url = url
        self.headers = dict(headers or {})
        self.size = None
        self.request_count = 0
        self.byte_count = 0
        self._local = threading.local()
        self._lock = threading.Lock()

    def _session(self):
        session = getattr(self._local, 'session', None)
        if session is None:
            session = requests.Session()
            self._local.session = session
        return session

    def read(self, offset, length, retries=RETRIES, timeout=REQUEST_TIMEOUT):
        if length <= 0:
            return b''
        offset = max(0, int(offset))
        last_error = None
        for _attempt in range(retries + 1):
            try:
                return self._read_once(offset, length, timeout)
            except MkvRemoteError:
                raise
            except Exception as exc:
                last_error = exc
        raise MkvRemoteError('HTTP read failed at %d: %s' % (offset, last_error))

    def read_many(self, windows, retries=RETRIES, timeout=REQUEST_TIMEOUT):
        """Read several non-overlapping windows with ONE multi-range request.

        Returns a list of bytes (or None for a missing part), same order.
        Raises MkvNoMultiRange when the server cannot do multipart ranges.
        """
        if not windows:
            return []
        if len(windows) == 1:
            offset, length = windows[0]
            return [self.read(offset, length)]
        last_error = None
        for _attempt in range(retries + 1):
            try:
                return self._read_many_once(windows, timeout)
            except MkvRemoteError:
                raise
            except Exception as exc:
                last_error = exc
        raise MkvRemoteError('HTTP multi-read failed at %d: %s' % (windows[0][0], last_error))

    def _read_many_once(self, windows, timeout):
        headers = dict(self.headers)
        headers['Range'] = 'bytes=' + ','.join(
            '%d-%d' % (int(off), int(off) + int(ln) - 1) for off, ln in windows)
        resp = self._session().get(self.url, headers=headers, stream=True, timeout=timeout)
        try:
            with self._lock:
                self.request_count += 1
            if resp.status_code == 429:
                raise MkvRateLimited(_retry_after_seconds(resp.headers.get('Retry-After')))
            if resp.status_code == 200:
                raise MkvRemoteError('server ignores Range requests (answered 200)')
            if resp.status_code == 416:
                raise MkvTooManyRanges('HTTP 416 for a multi-range request')
            if resp.status_code != 206:
                raise MkvNoMultiRange('HTTP %s for a multi-range request' % resp.status_code)
            content_type = resp.headers.get('Content-Type') or ''
            data = resp.content
            with self._lock:
                self.byte_count += len(data)
            if 'multipart/byteranges' not in content_type.lower():
                raise MkvNoMultiRange('server answered a single range')
            parts = _parse_multipart(data, content_type)
            out = []
            for off, ln in windows:
                chunk = parts.get(int(off))
                if chunk is None or len(chunk) < int(ln):
                    out.append(None)
                else:
                    out.append(chunk[:int(ln)])
            return out
        finally:
            resp.close()

    def _read_once(self, offset, length, timeout):
        headers = dict(self.headers)
        headers['Range'] = 'bytes=%d-%d' % (offset, offset + length - 1)
        resp = self._session().get(self.url, headers=headers, stream=True, timeout=timeout)
        try:
            with self._lock:
                self.request_count += 1
            if resp.status_code == 429:
                raise MkvRateLimited(_retry_after_seconds(resp.headers.get('Retry-After')))
            if resp.status_code == 200:
                raise MkvRemoteError('server ignores Range requests (answered 200)')
            if resp.status_code != 206:
                raise MkvRemoteError('unexpected HTTP status %s' % resp.status_code)
            content_range = resp.headers.get('Content-Range') or ''
            match = re.match(r'bytes\s+(\d+)-(\d+)/(\d+|\*)', content_range)
            if match:
                first = int(match.group(1))
                if match.group(3) != '*':
                    self.size = int(match.group(3))
                if first != offset:
                    raise MkvRemoteError('wrong range start %d (wanted %d)' % (first, offset))
            data = resp.content
            with self._lock:
                self.byte_count += len(data)
            return data
        finally:
            resp.close()


class SeqRangeReader(object):
    """Buffered sequential reader over a _Reader, for the live follower.

    The follower peeks a few bytes at a time and skips video payloads. Sequential
    reads share one Range request (CHUNK bytes); after a skip only a small header
    window is fetched. On a P2P stream (TorrServer) that keeps every read inside
    the pieces the player is already fetching.
    """

    CHUNK = 64 * 1024
    MIN_READ = 1024
    RATE_LIMIT_WAITS = 8
    READ_TIMEOUT = 8.0

    def __init__(self, base, chunk=CHUNK, min_read=MIN_READ, on_rate_limit=None, timeout=READ_TIMEOUT):
        self.base = base
        self.chunk = chunk
        self.min_read = min_read
        self.on_rate_limit = on_rate_limit
        self.timeout = timeout
        self._buf = b''
        self._off = 0
        self._end = 0
        self.request_count = 0
        self.byte_count = 0

    @property
    def size(self):
        if self.base.size is None:
            self.base.read(0, 1)
        return self.base.size or 0

    def read(self, offset, length):
        offset = max(0, int(offset))
        length = int(length)
        if length <= 0:
            return b''
        if self._off <= offset and offset + length <= self._off + len(self._buf):
            start = offset - self._off
            return self._buf[start:start + length]
        sequential = (offset == self._end)
        want = max(length, self.chunk if sequential else self.min_read)
        data = self._fetch(offset, want)
        self._off = offset
        self._buf = data
        self._end = offset + len(data)
        return data[:length]

    def _fetch(self, offset, length):
        if self.base.size:
            length = min(length, max(1, self.base.size - offset))
        waits = 0
        while True:
            try:
                # one try only: on a P2P stream a piece that is not here yet must not
                # stall the follower for a minute; the caller retries shortly
                data = self.base.read(offset, length, retries=0, timeout=self.timeout)
                self.request_count += 1
                self.byte_count += len(data)
                return data
            except MkvRateLimited as exc:
                waits += 1
                if waits > self.RATE_LIMIT_WAITS:
                    raise
                wait = max(1.0, min(60.0, exc.wait))
                if self.on_rate_limit is not None:
                    self.on_rate_limit(wait)
                time.sleep(wait)

    def close(self):
        self._buf = b''


# ── Block parsing ──────────────────────────────────────────────────
def _block_header(buf, pos):
    """Block / SimpleBlock body: (track, timecode, flags, header_len) or None."""
    try:
        track, tlen = _vint(buf, pos)
    except MkvRemoteError:
        return None
    if pos + tlen + 3 > len(buf):
        return None
    timecode = int.from_bytes(buf[pos + tlen:pos + tlen + 2], 'big', signed=True)
    flags = buf[pos + tlen + 2]
    return track, timecode, flags, tlen + 3


def _parse_block_at(buf, pos, wanted_track):
    """Parse a SimpleBlock or BlockGroup at buf[pos]. Returns a dict or None."""
    try:
        eid, elen = _vint(buf, pos, True)
    except MkvRemoteError:
        return None
    if eid == SIMPLE_BLOCK:
        try:
            size, slen = _vint(buf, pos + elen, False)
        except MkvRemoteError:
            return None
        if size is None or size < 4:
            return None
        body = pos + elen + slen
        header = _block_header(buf, body)
        if not header:
            return None
        track, timecode, flags, hlen = header
        if track != wanted_track or (flags & 0x06):
            return None
        return {
            'pos': pos, 'kind': 'simple', 'time': timecode,
            'payload_start': body + hlen, 'payload_len': size - hlen,
            'duration': None, 'end': body + size,
        }
    if eid == BLOCK_GROUP:
        try:
            size, slen = _vint(buf, pos + elen, False)
        except MkvRemoteError:
            return None
        if size is None:
            return None
        group_start = pos + elen + slen
        group_end = min(len(buf), group_start + size)
        found = None
        duration = None
        for fid, fds, fsz in _children(buf, group_start, group_end):
            if fid == BLOCK:
                header = _block_header(buf, fds)
                if not header:
                    continue
                track, timecode, flags, hlen = header
                if track != wanted_track or (flags & 0x06):
                    continue
                found = {
                    'pos': pos, 'kind': 'group', 'time': timecode,
                    'payload_start': fds + hlen, 'payload_len': fsz - hlen,
                    'duration': None, 'end': fds + fsz,
                }
            elif fid == BLOCK_DURATION:
                duration = _uint(buf, fds, fsz)
        if found is not None:
            found['duration'] = duration
            found['group_end'] = group_start + size
        return found
    return None


def _clean_subtitle_text(raw_text):
    if not raw_text:
        return ''
    text = raw_text.replace('\x00', '').replace('\r\n', '\n').replace('\r', '\n')
    if not text.strip():
        return ''
    good = sum(1 for c in text if c.isprintable() or c in '\n\t')
    if good < len(text) * 0.85:
        return ''
    return text.strip('\n')


def _ms_to_srt(ms):
    ms = max(0, int(ms))
    hours = ms // 3600000
    ms %= 3600000
    minutes = ms // 60000
    ms %= 60000
    seconds = ms // 1000
    ms %= 1000
    return '%02d:%02d:%02d,%03d' % (hours, minutes, seconds, ms)


def _build_srt(points, blocks, tick_to_ms):
    items = []
    for point, block in zip(points, blocks):
        if not block:
            continue
        items.append((point['t'] * tick_to_ms, block))
    items.sort(key=lambda item: item[0])
    lines = []
    number = 0
    for index, (start, block) in enumerate(items):
        nxt = items[index + 1][0] if index + 1 < len(items) else None
        duration = block.get('duration')
        if duration:
            end = start + duration * tick_to_ms
        elif nxt is not None and nxt > start:
            end = nxt
        else:
            end = start + 3000
        if duration and nxt is not None and end > nxt and nxt > start:
            end = nxt
        if end <= start:
            end = start + 1000
        number += 1
        lines.append('%d\n%s --> %s\n%s\n' % (
            number, _ms_to_srt(start), _ms_to_srt(end), block['text']))
    return '\n'.join(lines)


# ── Remote MKV ─────────────────────────────────────────────────────
class RemoteMkv(object):
    """An MKV file behind an HTTP link, read with Range requests."""

    def __init__(self, raw_link):
        self.url, self.headers = parse_kodi_link(raw_link)
        if not self.url.lower().startswith(('http://', 'https://')):
            raise MkvRemoteError('not an HTTP link')
        self.reader = _Reader(self.url, self.headers)
        self.segment_data = 0
        self.segment_end = 0
        self.tick_to_ms = 1.0
        self.tracks = []
        self.cues_pos = None
        self.cue_points = {}
        self.last_stats = {}
        self.wait_rate_limit = False
        self.rate_waits = 0
        self._loaded = False

    def load(self):
        if self._loaded:
            return self
        self._load_head()
        self._load_cues()
        self._loaded = True
        return self

    # -- head: Info, Tracks, SeekHead
    def _find_segment(self, head):
        pos = 0
        while pos + 4 <= len(head):
            try:
                eid, elen = _vint(head, pos, True)
                size, slen = _vint(head, pos + elen, False)
            except MkvRemoteError:
                return None, None
            data_start = pos + elen + slen
            if eid == SEGMENT:
                return data_start, size
            if size is None:
                return None, None
            pos = data_start + size
        return None, None

    def _load_head(self):
        head = self._read(0, HEAD_BYTES)
        if head[:4] != b'\x1a\x45\xdf\xa3':
            raise MkvRemoteError('not a Matroska file')
        if self.reader.size is None:
            raise MkvRemoteError('server did not report the file size')
        seg_data, seg_size = self._find_segment(head)
        if seg_data is None:
            raise MkvRemoteError('Segment element not found')
        self.segment_data = seg_data
        self.segment_end = seg_data + seg_size if seg_size else self.reader.size
        tracks_found = self._scan_head(head, seg_data)
        if not tracks_found:
            head = self._read(0, 2 * 1024 * 1024)
            self._scan_head(head, seg_data)
        if not self.tracks:
            raise MkvRemoteError('no tracks in the file')

    def _scan_head(self, head, seg_data):
        tracks_found = False
        for eid, ds, size in _children(head, seg_data, len(head)):
            if eid == TRACKS:
                self._parse_tracks(head[ds:ds + size])
                tracks_found = True
            elif eid == SEEKHEAD:
                self._parse_seekhead(head[ds:ds + size])
            elif eid == INFO:
                self._parse_info(head[ds:ds + size])
        return tracks_found

    def _parse_info(self, buf):
        for eid, ds, size in _children(buf, 0, len(buf)):
            if eid == TIMESTAMP_SCALE:
                scale = _uint(buf, ds, size)
                if scale:
                    self.tick_to_ms = scale / 1000000.0

    def _parse_seekhead(self, buf):
        for eid, ds, size in _children(buf, 0, len(buf)):
            if eid != SEEK:
                continue
            seek_id = None
            seek_pos = None
            for fid, fds, fsz in _children(buf, ds, ds + size):
                if fid == SEEKID:
                    seek_id = bytes(buf[fds:fds + fsz])
                elif fid == SEEKPOS:
                    seek_pos = _uint(buf, fds, fsz)
            if seek_id == CUES_ID_BYTES and seek_pos is not None:
                self.cues_pos = self.segment_data + seek_pos

    def _parse_tracks(self, buf):
        self.tracks = []
        for eid, ds, size in _children(buf, 0, len(buf)):
            if eid != TRACK_ENTRY:
                continue
            track = {
                'num': None, 'type': 0, 'codec': '', 'lang': '', 'name': '',
                'default': 0, 'forced': 0, 'compression': None, 'strip': b'',
            }
            for fid, fds, fsz in _children(buf, ds, ds + size):
                if fid == TRACK_NUMBER:
                    track['num'] = _uint(buf, fds, fsz)
                elif fid == TRACK_TYPE:
                    track['type'] = _uint(buf, fds, fsz)
                elif fid == CODEC_ID:
                    track['codec'] = _str(buf, fds, fsz)
                elif fid == LANGUAGE:
                    track['lang'] = _str(buf, fds, fsz)
                elif fid == NAME:
                    track['name'] = _str(buf, fds, fsz)
                elif fid == FLAG_DEFAULT:
                    track['default'] = _uint(buf, fds, fsz)
                elif fid == FLAG_FORCED:
                    track['forced'] = _uint(buf, fds, fsz)
                elif fid == CONTENT_ENCODINGS:
                    self._parse_encodings(buf, fds, fds + fsz, track)
            if track['num'] is not None:
                self.tracks.append(track)

    def _parse_encodings(self, buf, start, end, track):
        for cid, cds, csz in _children(buf, start, end):
            if cid != CONTENT_COMPRESSION:
                continue
            algo = None
            settings = b''
            for pid, pds, psz in _children(buf, cds, cds + csz):
                if pid == CONTENT_COMP_ALGO:
                    algo = _uint(buf, pds, psz)
                elif pid == CONTENT_COMP_SETTINGS:
                    settings = bytes(buf[pds:pds + psz])
            if algo == 0:
                track['compression'] = 'zlib'
            elif algo == 3:
                track['compression'] = 'header'
                track['strip'] = settings

    # -- Cues
    def _load_cues(self):
        self.cue_points = {}
        blob = None
        offset = None
        if self.cues_pos is not None:
            try:
                probe = self._read(self.cues_pos, 24)
                eid, elen = _vint(probe, 0, True)
                if eid == CUES:
                    size, slen = _vint(probe, elen, False)
                    if size is not None and size <= MAX_CUES_BYTES:
                        blob = self._read(self.cues_pos, elen + slen + size)
                        offset = elen + slen
            except Exception:
                blob = None
        if blob is None:
            tail_len = min(TAIL_BYTES, self.reader.size)
            start = self.reader.size - tail_len
            tail = self._read(start, tail_len)
            index = tail.rfind(CUES_ID_BYTES)
            if index < 0:
                raise MkvRemoteError('no Cues index in the file')
            eid, elen = _vint(tail, index, True)
            size, slen = _vint(tail, index + elen, False)
            if size is None or size > MAX_CUES_BYTES:
                raise MkvRemoteError('Cues index too large')
            need = elen + slen + size
            if index + need <= len(tail):
                blob = tail[index:index + need]
            else:
                blob = self._read(start + index, need)
            offset = elen + slen
        if blob is None:
            raise MkvRemoteError('Cues index not readable')
        self._parse_cues(blob, offset)

    def _parse_cues(self, buf, start):
        for eid, ds, size in _children(buf, start, len(buf)):
            if eid != CUE_POINT:
                continue
            cue_time = None
            positions = []
            for fid, fds, fsz in _children(buf, ds, ds + size):
                if fid == CUE_TIME:
                    cue_time = _uint(buf, fds, fsz)
                elif fid == CUE_TRACK_POSITIONS:
                    pos = {}
                    for gid, gds, gsz in _children(buf, fds, fds + fsz):
                        if gid == CUE_TRACK:
                            pos['track'] = _uint(buf, gds, gsz)
                        elif gid == CUE_CLUSTER_POSITION:
                            pos['cluster'] = _uint(buf, gds, gsz)
                        elif gid == CUE_RELATIVE_POSITION:
                            pos['rel'] = _uint(buf, gds, gsz)
                    if pos.get('track') is not None:
                        positions.append(pos)
            if cue_time is None:
                continue
            for pos in positions:
                self.cue_points.setdefault(pos['track'], []).append({
                    't': cue_time, 'cluster': pos.get('cluster'), 'rel': pos.get('rel'),
                })

    # -- public
    def text_tracks(self, only_srt=True):
        """Subtitle tracks that can be read: SRT text and indexed in Cues."""
        out = []
        for track in self.tracks:
            if track.get('type') != 17:
                continue
            if only_srt and track.get('codec') != 'S_TEXT/UTF8':
                continue
            points = [p for p in (self.cue_points.get(track['num']) or [])
                      if p.get('cluster') is not None and p.get('rel') is not None]
            if not points:
                continue
            item = dict(track)
            item['cue_count'] = len(points)
            out.append(item)
        return out

    def extract_track(self, track_num, progress=None, workers=WORKERS,
                      time_window=None, max_cues=None, even_sampling=False):
        """Read cues of one subtitle track and return the SRT text.

        Cue windows are fetched in batches (one multi-range HTTP request for
        many cues) so the host does not rate-limit the reader. If the server
        does not support multipart ranges, it falls back to one read per cue.

        time_window: optional (start_ms, end_ms) — read only the cues whose
          timestamp falls inside it (used on P2P streams, where reading the
          whole track would pull torrent pieces across the entire file).
        max_cues: optional cap — keeps the first cues of the (filtered) list,
          mirroring the VFS near-playback window behavior.
        """
        points = [p for p in (self.cue_points.get(track_num) or [])
                  if p.get('cluster') is not None and p.get('rel') is not None]
        points.sort(key=lambda p: p['t'])
        if time_window:
            try:
                lo_ms, hi_ms = float(time_window[0]), float(time_window[1])
            except Exception:
                raise MkvRemoteError('bad time window')
            points = [p for p in points
                      if lo_ms <= p['t'] * self.tick_to_ms <= hi_ms]
        if max_cues is not None and max_cues >= 0 and len(points) > max_cues:
            if even_sampling:
                # Evenly spaced cues across the whole (filtered) timeline: a
                # sample of 200 covers a 2h film at 1 cue/36s - enough for a
                # confident scale+shift fit at a fraction of the reads.
                step = len(points) / float(max_cues)
                points = [points[int(i * step)] for i in range(max_cues)]
            else:
                points = points[:max_cues]
        if not points:
            raise MkvRemoteError(
                'no cue points for this track in the requested window')
        track = None
        for item in self.tracks:
            if item['num'] == track_num:
                track = item
                break
        if track is None:
            raise MkvRemoteError('track %s not found' % track_num)
        total = len(points)
        got = [None] * total
        lock = threading.Lock()
        counter = {'done': 0}
        started = time.time()

        def report():
            if not progress:
                return
            try:
                progress(min(total, counter['done']), total)
            except Exception:
                pass

        def make_batches(indices, before, after, limit):
            ordered = sorted(indices, key=lambda i: self.segment_data + points[i]['cluster'] + points[i]['rel'])
            batches = []
            batch = []
            last_end = -1
            for index in ordered:
                point = points[index]
                anchor = self.segment_data + point['cluster'] + point['rel']
                start, end = self._window(anchor, before, after)
                if end <= start:
                    continue
                if batch and start <= last_end:
                    batches.append(batch)
                    batch = []
                batch.append((index, start, end, anchor))
                last_end = end
                if len(batch) >= limit:
                    batches.append(batch)
                    batch = []
            if batch:
                batches.append(batch)
            return batches

        def fetch(batch):
            windows = [(start, end - start + 1) for _i, start, end, _a in batch]
            try:
                chunks = self._read_many(windows)
            except (MkvNoMultiRange, MkvTooManyRanges):
                raise
            except MkvRemoteError:
                chunks = [None] * len(batch)
            for (index, start, end, anchor), chunk in zip(batch, chunks):
                if chunk and got[index] is None:
                    block = self._block_in_window(track, chunk, anchor - start)
                    if block is not None:
                        with lock:
                            got[index] = block
            with lock:
                counter['done'] += len(batch)
            report()

        def run_batches(pending, before, after):
            """Fetch cues in multi-range batches; lower the batch size when the
            server refuses the request (HTTP 416), then fall back to single reads."""
            remaining = list(pending)
            limit = BATCH_RANGES
            while remaining:
                batches = make_batches(remaining, before, after, limit)
                if not batches:
                    return
                unresolved = []
                too_many = False
                with ThreadPoolExecutor(max_workers=min(BATCH_WORKERS, len(batches))) as pool:
                    pos = 0
                    while pos < len(batches):
                        wave = batches[pos:pos + BATCH_WORKERS]
                        pos += len(wave)
                        futures = [pool.submit(fetch, batch) for batch in wave]
                        for batch, future in zip(wave, futures):
                            try:
                                future.result()
                            except MkvTooManyRanges:
                                too_many = True
                                unresolved.extend(item[0] for item in batch)
                            except MkvNoMultiRange:
                                raise
                            except MkvRemoteError:
                                unresolved.extend(item[0] for item in batch)
                        if too_many:
                            for batch in batches[pos:]:
                                unresolved.extend(item[0] for item in batch)
                            break
                if not too_many:
                    return
                limit //= 2
                if limit < 8:
                    raise MkvNoMultiRange('server accepts only a few ranges per request')
                remaining = unresolved

        def run_single(pending):
            def one(index):
                block = None
                for attempt in range(2):
                    try:
                        block = self._cue_block(track, points[index])
                    except MkvRateLimited as exc:
                        block = None
                        time.sleep(max(1.0, min(30.0, exc.wait)))
                        continue
                    except Exception:
                        block = None
                    break
                with lock:
                    if block is not None:
                        got[index] = block
                    counter['done'] += 1
                report()

            with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
                list(pool.map(one, pending))

        pending = list(range(total))
        try:
            run_batches(pending, BLOCK_WINDOW_BEFORE, BLOCK_WINDOW_AFTER)
            retry = [i for i in pending if got[i] is None]
            if retry:
                run_batches(retry, BLOCK_WINDOW_BEFORE * 2, BLOCK_WINDOW_AFTER * 2)
        except MkvNoMultiRange:
            run_single([i for i in pending if got[i] is None])
            retry = [i for i in pending if got[i] is None]
            if retry:
                run_single(retry)

        self.last_stats = {
            'cues': total,
            'read': sum(1 for block in got if block is not None),
            'failed': sum(1 for block in got if block is None),
            'requests': self.reader.request_count,
            'bytes': self.reader.byte_count,
            'waits': self.rate_waits,
            'seconds': round(time.time() - started, 1),
        }
        return _build_srt(points, got, self.tick_to_ms)

    # -- internals
    def _decode_payload(self, track, payload):
        if track.get('compression') == 'zlib':
            for wbits in (15, -15, 47):
                try:
                    payload = zlib.decompress(payload, wbits)
                    break
                except Exception:
                    continue
        elif track.get('compression') == 'header':
            payload = (track.get('strip') or b'') + payload
        try:
            return payload.decode('utf-8')
        except UnicodeDecodeError:
            return payload.decode('cp1252', errors='replace')

    def _cue_block(self, track, point):
        anchor = self.segment_data + point['cluster'] + point['rel']
        before = BLOCK_WINDOW_BEFORE
        after = BLOCK_WINDOW_AFTER
        for attempt in range(2):
            start, end = self._window(anchor, before, after)
            if end <= start:
                return None
            window = self._read(start, end - start + 1)
            block = self._block_in_window(track, window, anchor - start)
            if block is not None:
                return block
            before = BLOCK_WINDOW_BEFORE * 2
            after = BLOCK_WINDOW_AFTER * 2
        return None

    def _window(self, anchor, before, after):
        start = max(self.segment_data, anchor - before)
        end = anchor + after
        size = self.reader.size
        if size:
            end = min(end, size - 1)
        return start, end

    def _block_in_window(self, track, window, anchor_pos):
        want = track['num']
        candidates = []
        for pos in range(len(window)):
            if window[pos] not in (SIMPLE_BLOCK, BLOCK_GROUP):
                continue
            block = _parse_block_at(window, pos, want)
            if block:
                candidates.append(block)
        candidates.sort(key=lambda b: abs(b['pos'] - anchor_pos))
        for block in candidates:
            if block['payload_start'] + block['payload_len'] > len(window):
                continue
            payload = window[block['payload_start']:block['payload_start'] + block['payload_len']]
            text = _clean_subtitle_text(self._decode_payload(track, payload))
            if not text:
                continue
            block = dict(block)
            block['text'] = text
            return block
        return None

    def _read(self, offset, length):
        if not self.wait_rate_limit:
            return self.reader.read(offset, length)
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                return self.reader.read(offset, length)
            except MkvRateLimited as exc:
                if attempt >= RATE_LIMIT_RETRIES:
                    raise
                self._wait_for_limit(exc)

    def _read_many(self, windows):
        if not self.wait_rate_limit:
            return self.reader.read_many(windows)
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                return self.reader.read_many(windows)
            except MkvRateLimited as exc:
                if attempt >= RATE_LIMIT_RETRIES:
                    raise
                self._wait_for_limit(exc)

    def _wait_for_limit(self, exc):
        self.rate_waits += 1
        time.sleep(min(600.0, max(1.0, float(exc.wait or 60.0))) + 1.5)


def probe(raw_link):
    """Open the remote MKV and return a RemoteMkv ready for questions."""
    return RemoteMkv(raw_link).load()


def fetch_track_srt(raw_link, track_num, progress=None, workers=WORKERS):
    """Read one embedded SRT track over HTTP and return the SRT text."""
    mkv = RemoteMkv(raw_link).load()
    return mkv.extract_track(track_num, progress=progress, workers=workers), mkv
