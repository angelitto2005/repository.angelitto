# -*- coding: utf-8 -*-
"""Embedded subtitles from a video played through the tmdbm:// Usenet VFS add-on.

TMDb Movies plays Usenet releases through vfs.tmdbm (tmdbm://<token>/<name>).
The VFS add-on reads the release from Usenet for the player and keeps a
read-ahead window of articles in memory. This module opens a second, permanent
side handle (tmdbm://<token>/<name>?side=1) that walks the same bytes as the
player and parses the MKV clusters on the way. Subtitle blocks are taken from
articles the player needs anyway, so no extra Usenet traffic is generated;
lines become available ahead of playback (the read-ahead window) and grow as
the film plays. A seek repositions the follower near the new playback time.

Only S_TEXT/UTF8 (SRT) tracks are read.
"""

import json
import os
import re
import threading
import time
import zlib

import mkv_remote as _mr


class MkvLiveError(Exception):
    pass


VOID = 0xEC
CRC32 = 0xBF
TAGS = 0x1254C367
CHAPTERS = 0x1043A770
ATTACHMENTS = 0x1941A469
POSITION = 0xA7
PREV_SIZE = 0xAB
SILENT_TRACKS = 0x5854
ENCRYPTED_BLOCK = 0xAF
TRACK_UID = 0x73C5
TAGS_ID_BYTES = b'\x12\x54\xc3\x67'
TAG = 0x7373
TARGETS = 0x63C0
TAG_TRACK_UID = 0x63C5
SIMPLE_TAG = 0x67C8
TAG_NAME = 0x45A3
TAG_STRING = 0x4487
MAX_TAGS_BYTES = 2 * 1024 * 1024

_TOP_IDS = {_mr.SEGMENT, _mr.SEEKHEAD, _mr.INFO, _mr.TRACKS, _mr.CUES, _mr.CLUSTER,
            TAGS, CHAPTERS, ATTACHMENTS, VOID, CRC32}
_CLUSTER_IDS = {_mr.CLUSTER_TIMESTAMP, _mr.SIMPLE_BLOCK, _mr.BLOCK_GROUP, POSITION,
                PREV_SIZE, SILENT_TRACKS, ENCRYPTED_BLOCK, VOID, CRC32}

_PLAN_FOLDER = 'special://profile/addon_data/plugin.video.tmdbmovies/usenet-vfs/'
_POS_FRESH_SECONDS = 15.0


# ── tmdbm:// links and the VFS plan folder ─────────────────────────
def vfs_link(raw_link):
    """Return the tmdbm:// playback link, or '' when the link is not Usenet VFS."""
    link = str(raw_link or '').split('|', 1)[0].strip()
    if link.lower().startswith('tmdbm://'):
        return link
    return ''


def link_token(link):
    parts = str(link or '').split('://', 1)
    if len(parts) != 2:
        return ''
    token = parts[1].split('/', 1)[0].split('?', 1)[0].strip()
    return token if re.fullmatch(r'[0-9a-fA-F]{8,64}', token or '') else ''


def _vfs_folder():
    import xbmcvfs
    return xbmcvfs.translatePath(_PLAN_FOLDER)


def plan_info(token):
    """Read the prefetch/cache/length values the VFS plan was built with."""
    info = {'prefetch': 64 * 1024 * 1024, 'cache': 128 * 1024 * 1024, 'length': 0, 'name': ''}
    if not token:
        return info
    try:
        path = os.path.join(_vfs_folder(), token + '.plan')
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                if line.startswith('prefetch '):
                    info['prefetch'] = max(1024 * 1024, int(line.split()[1]))
                elif line.startswith('cache '):
                    info['cache'] = max(1024 * 1024, int(line.split()[1]))
                elif line.startswith('length '):
                    info['length'] = int(line.split()[1])
                elif line.startswith('name '):
                    info['name'] = line[5:].strip()
                elif line.startswith('part '):
                    break
    except Exception:
        pass
    return info


def read_position(token):
    """Bytes the VFS engine last reported for the player's read position."""
    if not token:
        return None
    try:
        path = os.path.join(_vfs_folder(), token + '.pos')
        if not os.path.exists(path):
            return None
        if time.time() - os.path.getmtime(path) > _POS_FRESH_SECONDS:
            return None
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            parts = handle.read().split()
        if len(parts) >= 3 and parts[0] == 'tmdbm-pos' and parts[1] == '1':
            return int(parts[2])
    except Exception:
        pass
    return None


def default_workers():
    """Parallel side reads for ahead extraction: strong on a PC, gentle on low-RAM boxes."""
    try:
        cores = os.cpu_count() or 4
    except Exception:
        cores = 4
    mem_mb = 0
    try:
        with open('/proc/meminfo', 'r') as handle:
            for line in handle:
                if line.startswith('MemTotal:'):
                    mem_mb = int(line.split()[1]) // 1024
                    break
    except Exception:
        mem_mb = 0
    android = bool(os.environ.get('ANDROID_ROOT') or os.path.exists('/system/build.prop'))
    if android:
        # Measured on a 2 GB Mi Box S (Sidelined 3, 1481 cues): 6 -> 40 s, 12 -> 31 s,
        # 16 -> 31 s, 64 (PC level, 32 conns) -> 48 s / no gain: the box caps at ~24-27 MB/s.
        if mem_mb >= 5000:
            return 24
        if mem_mb >= 2500:
            return 16
        if mem_mb >= 1500:
            return 12
        return 8
    # 64 threads at pipeline 2 = ~32 side connections. Measured on PC: 32 conns -> 13.6 s,
    # 48-64 conns -> 13.9 s (same), so the provider aggregate (~80 MB/s) is the ceiling.
    return 64 if cores >= 4 else 32


# ── VFS side reader ────────────────────────────────────────────────
class VfsReader(object):
    """Range reads over a tmdbm:// stream through a permanent side handle."""

    def __init__(self, link, jobs=0):
        self.link = link
        self.token = link_token(link)
        self.jobs = int(jobs or 0)
        self._fh = None
        self.size = 0
        self.request_count = 0
        self.byte_count = 0

    def open(self):
        import xbmcvfs
        base = str(self.link).split('|', 1)[0].split('?', 1)[0]
        path = base + '?side=1'
        if self.jobs > 0:
            path += '&sidejobs=%d' % self.jobs
        self._fh = xbmcvfs.File(path)
        try:
            self.size = int(self._fh.size() or 0)
        except Exception:
            self.size = 0
        if self.size <= 0:
            self.close()
            raise MkvLiveError('the VFS side reader could not open the stream')
        return self

    def read(self, offset, length):
        if self._fh is None or length <= 0:
            return b''
        offset = max(0, int(offset))
        if offset >= self.size:
            return b''
        length = min(int(length), self.size - offset)
        try:
            pos = self._fh.seek(offset, 0)
            if pos != offset:
                raise MkvLiveError('VFS seek failed at %d (got %s)' % (offset, pos))
            data = self._fh.readBytes(length)
        except MkvLiveError:
            raise
        except Exception as exc:
            raise MkvLiveError('VFS read failed at %d: %s' % (offset, exc))
        if data is None:
            return b''
        if not isinstance(data, bytes):
            data = bytes(data)
        self.request_count += 1
        self.byte_count += len(data)
        return data

    def close(self):
        fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass


# ── EBML head / Tracks / Cues (buffers, no I/O) ────────────────────
def _find_segment(head):
    pos = 0
    while pos + 4 <= len(head):
        try:
            eid, elen = _mr._vint(head, pos, True)
            size, slen = _mr._vint(head, pos + elen, False)
        except Exception:
            return None, None
        data_start = pos + elen + slen
        if eid == _mr.SEGMENT:
            return data_start, size
        if size is None:
            return None, None
        pos = data_start + size
    return None, None


def _parse_info(buf):
    for eid, ds, size in _mr._children(buf, 0, len(buf)):
        if eid == _mr.TIMESTAMP_SCALE:
            return _mr._uint(buf, ds, size)
    return None


def _parse_seekhead(buf):
    found = {}
    for eid, ds, size in _mr._children(buf, 0, len(buf)):
        if eid != _mr.SEEK:
            continue
        seek_id = None
        seek_pos = None
        for fid, fds, fsz in _mr._children(buf, ds, ds + size):
            if fid == _mr.SEEKID:
                seek_id = bytes(buf[fds:fds + fsz])
            elif fid == _mr.SEEKPOS:
                seek_pos = _mr._uint(buf, fds, fsz)
        if seek_pos is None:
            continue
        if seek_id == _mr.CUES_ID_BYTES:
            found['cues'] = seek_pos
        elif seek_id == TAGS_ID_BYTES:
            found['tags'] = seek_pos
    return found


def _parse_tracks(buf):
    tracks = []
    for eid, ds, size in _mr._children(buf, 0, len(buf)):
        if eid != _mr.TRACK_ENTRY:
            continue
        track = {'num': None, 'uid': None, 'type': 0, 'codec': '', 'lang': '', 'name': '',
                 'default': 0, 'forced': 0, 'compression': None, 'strip': b''}
        for fid, fds, fsz in _mr._children(buf, ds, ds + size):
            if fid == _mr.TRACK_NUMBER:
                track['num'] = _mr._uint(buf, fds, fsz)
            elif fid == TRACK_UID:
                track['uid'] = _mr._uint(buf, fds, fsz)
            elif fid == _mr.TRACK_TYPE:
                track['type'] = _mr._uint(buf, fds, fsz)
            elif fid == _mr.CODEC_ID:
                track['codec'] = _mr._str(buf, fds, fsz)
            elif fid == _mr.LANGUAGE:
                track['lang'] = _mr._str(buf, fds, fsz)
            elif fid == _mr.NAME:
                track['name'] = _mr._str(buf, fds, fsz)
            elif fid == _mr.FLAG_DEFAULT:
                track['default'] = _mr._uint(buf, fds, fsz)
            elif fid == _mr.FLAG_FORCED:
                track['forced'] = _mr._uint(buf, fds, fsz)
            elif fid == _mr.CONTENT_ENCODINGS:
                for cid, cds, csz in _mr._children(buf, fds, fds + fsz):
                    if cid != _mr.CONTENT_COMPRESSION:
                        continue
                    algo = None
                    settings = b''
                    for pid, pds, psz in _mr._children(buf, cds, cds + csz):
                        if pid == _mr.CONTENT_COMP_ALGO:
                            algo = _mr._uint(buf, pds, psz)
                        elif pid == _mr.CONTENT_COMP_SETTINGS:
                            settings = bytes(buf[pds:pds + psz])
                    if algo == 0:
                        track['compression'] = 'zlib'
                    elif algo == 3:
                        track['compression'] = 'header'
                        track['strip'] = settings
        if track['num'] is not None:
            tracks.append(track)
    return tracks


def _parse_cues(buf, start):
    points = {}
    for eid, ds, size in _mr._children(buf, start, len(buf)):
        if eid != _mr.CUE_POINT:
            continue
        cue_time = None
        positions = []
        for fid, fds, fsz in _mr._children(buf, ds, ds + size):
            if fid == _mr.CUE_TIME:
                cue_time = _mr._uint(buf, fds, fsz)
            elif fid == _mr.CUE_TRACK_POSITIONS:
                pos = {}
                for gid, gds, gsz in _mr._children(buf, fds, fds + fsz):
                    if gid == _mr.CUE_TRACK:
                        pos['track'] = _mr._uint(buf, gds, gsz)
                    elif gid == _mr.CUE_CLUSTER_POSITION:
                        pos['cluster'] = _mr._uint(buf, gds, gsz)
                    elif gid == _mr.CUE_RELATIVE_POSITION:
                        pos['rel'] = _mr._uint(buf, gds, gsz)
                if pos.get('track') is not None:
                    positions.append(pos)
        if cue_time is None:
            continue
        for pos in positions:
            points.setdefault(pos['track'], []).append({
                't': cue_time, 'cluster': pos.get('cluster'), 'rel': pos.get('rel'),
            })
    return points


class Head(object):
    def __init__(self):
        self.tick_to_ms = 1.0
        self.segment_data = 0
        self.segment_end = 0
        self.tracks = []
        self.cues_pos = None
        self.tags_pos = None
        self.size = 0


def _scan_head(head, buf, seg_data):
    tracks_found = False
    complete = True
    for eid, ds, size in _mr._children(buf, seg_data, len(buf)):
        if eid == _mr.TRACKS:
            if ds + size > len(buf):
                complete = False
                continue
            head.tracks = _parse_tracks(buf[ds:ds + size])
            tracks_found = True
        elif eid == _mr.SEEKHEAD:
            if ds + size > len(buf):
                complete = False
                continue
            found = _parse_seekhead(buf[ds:ds + size])
            if found.get('cues') is not None:
                head.cues_pos = seg_data + found['cues']
            if found.get('tags') is not None:
                head.tags_pos = seg_data + found['tags']
        elif eid == _mr.INFO:
            if ds + size > len(buf):
                complete = False
                continue
            scale = _parse_info(buf[ds:ds + size])
            if scale:
                head.tick_to_ms = scale / 1000000.0
    return tracks_found, complete


def _read_head(reader):
    head = Head()
    head.size = reader.size
    buf = reader.read(0, _mr.HEAD_BYTES)
    if len(buf) < 4 or buf[:4] != b'\x1a\x45\xdf\xa3':
        raise MkvLiveError('not a Matroska file')
    seg_data, seg_size = _find_segment(buf)
    if seg_data is None:
        raise MkvLiveError('Segment element not found')
    head.segment_data = seg_data
    head.segment_end = seg_data + seg_size if seg_size else reader.size
    found, complete = _scan_head(head, buf, seg_data)
    if not found or not complete:
        more = reader.read(0, 2 * 1024 * 1024)
        if len(more) > len(buf):
            _scan_head(head, more, seg_data)
    if not head.tracks:
        raise MkvLiveError('no tracks in the file')
    return head


def _load_cues(reader, head):
    blob = None
    offset = None
    head.cues_end = None
    if head.cues_pos is not None:
        try:
            probe = reader.read(head.cues_pos, 24)
            eid, elen = _mr._vint(probe, 0, True)
            if eid == _mr.CUES:
                size, slen = _mr._vint(probe, elen, False)
                if size is not None and 0 < size <= _mr.MAX_CUES_BYTES:
                    blob = reader.read(head.cues_pos, elen + slen + size)
                    offset = elen + slen
                    head.cues_end = head.cues_pos + elen + slen + size
        except Exception:
            blob = None
    if blob is None:
        try:
            tail_len = min(_mr.TAIL_BYTES, reader.size)
            start = reader.size - tail_len
            tail = reader.read(start, tail_len)
            index = tail.rfind(_mr.CUES_ID_BYTES)
            if index < 0:
                return {}
            eid, elen = _mr._vint(tail, index, True)
            size, slen = _mr._vint(tail, index + elen, False)
            if size is None or size > _mr.MAX_CUES_BYTES:
                return {}
            need = elen + slen + size
            if index + need <= len(tail):
                blob = tail[index:index + need]
            else:
                blob = reader.read(start + index, need)
            offset = elen + slen
            head.cues_end = start + index + need
        except Exception:
            return {}
    if not blob or offset is None or len(blob) <= offset:
        return {}
    try:
        return _parse_cues(blob, offset)
    except Exception:
        return {}


def _parse_tag_frames(payload):
    """TrackUID -> NUMBER_OF_FRAMES from the Matroska Tags statistics block."""
    frames = {}
    for tid, tds, tsz in _mr._children(payload, 0, len(payload)):
        if tid != TAG:
            continue
        uid = None
        values = {}
        for cid, cds, csz in _mr._children(payload, tds, tds + tsz):
            if cid == TARGETS:
                for gid, gds, gsz in _mr._children(payload, cds, cds + csz):
                    if gid == TAG_TRACK_UID:
                        uid = _mr._uint(payload, gds, gsz)
            elif cid == SIMPLE_TAG:
                name = ''
                value = ''
                for gid, gds, gsz in _mr._children(payload, cds, cds + csz):
                    if gid == TAG_NAME:
                        name = bytes(payload[gds:gds + gsz]).decode('utf-8', 'replace')
                    elif gid == TAG_STRING:
                        value = bytes(payload[gds:gds + gsz]).decode('utf-8', 'replace')
                if name:
                    values[name] = value
        if uid is not None and values.get('NUMBER_OF_FRAMES'):
            try:
                count = int(values['NUMBER_OF_FRAMES'])
            except Exception:
                count = 0
            if count > 0:
                frames[uid] = count
    return frames


def _read_tags(reader, head):
    positions = []
    if head.tags_pos is not None:
        positions.append(head.tags_pos)
    if getattr(head, 'cues_end', None):
        positions.append(head.cues_end)
    for pos in positions:
        try:
            probe = reader.read(pos, 24)
            if len(probe) < 8:
                continue
            eid, elen = _mr._vint(probe, 0, True)
            if eid != TAGS:
                continue
            size, slen = _mr._vint(probe, elen, False)
            if size is None or size <= 0 or size > MAX_TAGS_BYTES:
                continue
            payload = reader.read(pos + elen + slen, size)
            if payload:
                return _parse_tag_frames(payload)
        except Exception:
            continue
    return {}


def _decode_payload(track, payload):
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
        text = payload.decode('utf-8')
    except UnicodeDecodeError:
        text = payload.decode('cp1252', errors='replace')
    return _mr._clean_subtitle_text(text)


def article_size(token):
    """Article size (bytes) learned by the VFS for this plan, or 0 if unknown."""
    if not token:
        return 0
    try:
        path = os.path.join(_vfs_folder(), token + '.hints')
        size = 0
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            for line in handle:
                if line.startswith('part '):
                    bits = line.split()
                    if len(bits) >= 3:
                        try:
                            size = max(size, int(bits[2]))
                        except Exception:
                            pass
                elif line.startswith('cues '):
                    break
        return size
    except Exception:
        return 0


def cue_index_at(points, tick_to_ms, seconds):
    """Index of the first cue at or after 'seconds' (points sorted by time)."""
    if not points:
        return 0
    target = float(seconds) * 1000.0 / max(1e-6, float(tick_to_ms or 1.0))
    lo, hi = 0, len(points)
    while lo < hi:
        mid = (lo + hi) // 2
        if points[mid]['t'] < target:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _cleanup_old_pos():
    """Drop .pos markers left by old viewings (the VFS cleanup does not know them)."""
    try:
        folder = _vfs_folder()
        now = time.time()
        for name in os.listdir(folder):
            if not name.endswith('.pos'):
                continue
            path = os.path.join(folder, name)
            try:
                if now - os.path.getmtime(path) > 86400:
                    os.remove(path)
            except Exception:
                pass
    except Exception:
        pass


def probe(link):
    """Tracks and Cues of a tmdbm:// stream (fast: head and Cues are kept in memory by the VFS)."""
    _cleanup_old_pos()
    reader = VfsReader(link).open()
    try:
        head = _read_head(reader)
        cues = _load_cues(reader, head)
        frames = _read_tags(reader, head)
        tracks = []
        for track in head.tracks:
            if track.get('type') != 17:
                continue
            if track.get('codec') != 'S_TEXT/UTF8':
                continue
            points = [p for p in (cues.get(track['num']) or []) if p.get('cluster') is not None]
            lines = len(points)
            if not lines and track.get('uid') is not None:
                lines = int(frames.get(track['uid']) or 0)
            tracks.append({
                'num': track['num'],
                'lang': track.get('lang') or '',
                'raw_lang': track.get('lang') or '',
                'name': track.get('name') or '',
                'codec': track.get('codec') or '',
                'cues': len(points),
                'lines': lines,
                'live': True,
            })
        return {'tracks': tracks, 'head': head, 'cues': cues, 'size': reader.size,
                'requests': reader.request_count, 'bytes': reader.byte_count}
    finally:
        reader.close()


def ahead_points(link, track_num):
    """Cue points (cluster + relative position) of a subtitle track, or None if not indexed.

    Ahead extraction needs the Cues index to know where each subtitle block sits.
    Releases muxed without subtitle cues (Cues only for video) return None and are
    read live instead.
    """
    reader = VfsReader(link).open()
    try:
        head = _read_head(reader)
        cues = _load_cues(reader, head)
        track = None
        for item in head.tracks:
            if item.get('num') == int(track_num):
                track = item
                break
        if track is None or track.get('type') != 17 or track.get('codec') != 'S_TEXT/UTF8':
            return None
        points = [p for p in (cues.get(track['num']) or [])
                  if p.get('cluster') is not None and p.get('rel') is not None]
        if not points:
            return None
        points.sort(key=lambda p: p['t'])
        return {'head': head, 'track': track, 'points': points}
    finally:
        reader.close()


def _block_in_window(track, window, anchor_pos):
    want = track['num']
    candidates = []
    seen = set()
    for needle in (bytes((_mr.SIMPLE_BLOCK,)), bytes((_mr.BLOCK_GROUP,))):
        pos = window.find(needle)
        while pos >= 0:
            if pos not in seen:
                seen.add(pos)
                block = _mr._parse_block_at(window, pos, want)
                if block:
                    candidates.append(block)
            pos = window.find(needle, pos + 1)
    candidates.sort(key=lambda b: abs(b['pos'] - anchor_pos))
    for block in candidates:
        if block['payload_start'] + block['payload_len'] > len(window):
            continue
        payload = window[block['payload_start']:block['payload_start'] + block['payload_len']]
        text = _decode_payload(track, payload)
        if not text:
            continue
        item = dict(block)
        item['text'] = text
        return item
    return None


def cue_window(points, max_cues=0, start_cue=None):
    """A contiguous slice of cues (start_cue=None -> from the middle of the track)."""
    total = len(points)
    if not max_cues or total <= max_cues:
        return list(points)
    if start_cue is None:
        start = max(0, (total - max_cues) // 2)
    else:
        start = max(0, min(int(start_cue), total - max_cues))
    return list(points[start:start + max_cues])


def extract_ahead(link, track_num, progress=None, workers=0, plan=None, max_cues=0,
                  start_cue=None):
    """Read indexed subtitle blocks of a tmdbm:// stream, like the HTTP reader does.

    Each cue is a ~4 KB window around the subtitle block. The VFS side handles fetch
    only the articles that hold those windows (no video data); several threads read
    in parallel. max_cues > 0 reads only a contiguous slice of that many cues from
    the middle (an auto-sync offset needs a sample, not the whole subtitle).
    Returns (srt_text, stats).
    """
    if not workers:
        workers = default_workers()
    if plan is None:
        plan = ahead_points(link, track_num)
    if not plan:
        raise MkvLiveError('the subtitle track has no Cues index')
    head = plan['head']
    track = plan['track']
    all_points = plan['points']
    start_index = 0
    if max_cues and len(all_points) > max_cues:
        if start_cue is None:
            start_index = max(0, (len(all_points) - max_cues) // 2)
        else:
            start_index = max(0, min(int(start_cue), len(all_points) - max_cues))
    points = all_points[start_index:start_index + max_cues] if max_cues and len(all_points) > max_cues else list(all_points)
    tick_to_ms = head.tick_to_ms
    total = len(points)
    got = [None] * total
    lock = threading.Lock()
    counter = {'done': 0, 'failed': 0, 'requests': 0, 'bytes': 0}
    started = time.time()

    def report():
        if not progress:
            return
        try:
            progress(min(total, counter['done']), total)
        except Exception:
            pass

    def read_window(reader, point):
        anchor = head.segment_data + point['cluster'] + point['rel']
        start = max(head.segment_data, anchor - _mr.BLOCK_WINDOW_BEFORE)
        end = min(head.size - 1, anchor + _mr.BLOCK_WINDOW_AFTER)
        if end <= start:
            return None
        chunk = reader.read(start, end - start + 1)
        return _block_in_window(track, chunk, anchor - start)

    def worker(indices):
        reader = None
        try:
            reader = VfsReader(link, jobs=count).open()
            for index in indices:
                block = None
                try:
                    block = read_window(reader, points[index])
                    if block is None:
                        point = points[index]
                        anchor = head.segment_data + point['cluster'] + point['rel']
                        start = max(head.segment_data, anchor - _mr.BLOCK_WINDOW_BEFORE * 2)
                        end = min(head.size - 1, anchor + _mr.BLOCK_WINDOW_AFTER * 2)
                        chunk = reader.read(start, end - start + 1)
                        block = _block_in_window(track, chunk, anchor - start)
                except Exception:
                    block = None
                with lock:
                    if block is not None:
                        got[index] = block
                    else:
                        counter['failed'] += 1
                    counter['done'] += 1
                    counter['requests'] += 1
                report()
        except Exception:
            with lock:
                counter['failed'] += total - counter['done']
                counter['done'] = total
        finally:
            if reader is not None:
                reader.close()

    count = max(1, int(workers))
    chunks = [list(range(w, total, count)) for w in range(count)]
    threads = [threading.Thread(target=worker, args=(chunk,), daemon=True)
               for chunk in chunks if chunk]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    srt = _mr._build_srt(points, got, tick_to_ms)
    stats = {
        'cues': len(all_points),
        'sampled': total,
        'from': start_index,
        'read': sum(1 for block in got if block is not None),
        'failed': counter['failed'],
        'requests': counter['requests'],
        'seconds': round(time.time() - started, 1),
    }
    return srt, stats


def build_srt(items):
    items = sorted(items, key=lambda block: block['start'])
    lines = []
    number = 0
    for index, block in enumerate(items):
        start = block['start']
        nxt = items[index + 1]['start'] if index + 1 < len(items) else None
        duration = block.get('dur')
        if duration and duration > 0:
            end = start + duration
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
            number, _mr._ms_to_srt(start), _mr._ms_to_srt(end), block['text']))
    return '\n'.join(lines)


# ── sequential follower ────────────────────────────────────────────
class Follower(object):
    """Walks the MKV behind the player and collects one subtitle track."""

    PEEK_BYTES = 64
    READ_CHUNK = 64
    MAX_GROUP_BYTES = 65536

    def __init__(self, link, track_num, plan=None, limit_fn=None,
                 player_time_fn=None, total_time_fn=None, cache_file=''):
        self.link = link
        self.token = link_token(link)
        self.track_num = int(track_num)
        self.plan = plan or plan_info(self.token)
        self.limit_fn = limit_fn
        self.player_time_fn = player_time_fn
        self.total_time_fn = total_time_fn
        self.cache_file = cache_file
        self.reader = None
        self.head = None
        self.cues = {}
        self.track = None
        self.blocks = {}
        self.cur = 0
        self.end = 0
        self.buf = b''
        self.eof = False
        self.done = False
        self.waiting = False
        self.in_cluster = False
        self.cluster_end = None
        self.cluster_unknown = False
        self.cluster_time_ticks = 0
        self.tick_to_ms = 1.0
        self.parse_time_ms = 0
        self.clusters_parsed = 0
        self.changed = False
        self.new_blocks = 0

    # -- lifecycle
    def _open_reader(self, reader, start_seconds=0.0, require_points=False):
        self.reader = reader
        self.head = _read_head(self.reader)
        self.tick_to_ms = self.head.tick_to_ms
        self.end = self.reader.size
        self.cues = _load_cues(self.reader, self.head)
        self.track = None
        for track in self.head.tracks:
            if track.get('num') == self.track_num:
                self.track = track
                break
        if self.track is None:
            self.close()
            raise MkvLiveError('track %s not found' % self.track_num)
        if require_points and not self._seek_points():
            self.close()
            raise MkvLiveError('no Cues index to locate the subtitle on this stream')
        self._position_at(start_seconds)
        return self

    def open(self, start_seconds=0.0, reader=None):
        if reader is not None:
            return self._open_reader(reader, start_seconds)
        return self._open_reader(VfsReader(self.link).open(), start_seconds)

    def close(self):
        reader, self.reader = self.reader, None
        if reader is not None:
            reader.close()

    def _position_at(self, seconds):
        target_ms = max(0.0, float(seconds)) * 1000.0
        offset = self.head.segment_data
        if target_ms > 1000.0:
            found = self._offset_for_time(target_ms)
            if found is not None:
                offset = found
        self._set_position(offset)
        self.parse_time_ms = int(target_ms)
        self.clusters_parsed = 0

    def _set_position(self, offset):
        self.cur = max(0, min(int(offset), self.end))
        self.buf = b''
        self.eof = False
        self.done = False
        self.waiting = False
        self.in_cluster = False
        self.cluster_end = None
        self.cluster_unknown = False
        self.cluster_time_ticks = 0

    # -- seek helpers
    def _seek_points(self):
        """Cue points of this track, or of another track (clusters hold all tracks)."""
        points = [p for p in (self.cues.get(self.track_num) or [])
                  if p.get('cluster') is not None]
        if points:
            return points
        best = []
        for track_points in self.cues.values():
            usable = [p for p in track_points if p.get('cluster') is not None]
            if len(usable) > len(best):
                best = usable
        return best

    def _offset_for_time(self, target_ms):
        points = self._seek_points()
        if points:
            ticks = target_ms / max(1e-6, self.tick_to_ms)
            best = None
            for point in points:
                if point['t'] <= ticks and (best is None or point['t'] > best['t']):
                    best = point
            if best is None:
                best = min(points, key=lambda item: item['t'])
            return self.head.segment_data + best['cluster']
        total = 0.0
        try:
            if self.total_time_fn:
                total = float(self.total_time_fn() or 0)
        except Exception:
            total = 0.0
        if total > 1.0 and self.end > self.head.segment_data:
            ratio = min(0.999, max(0.0, (target_ms / 1000.0) / total))
            guess = int(self.head.segment_data + (self.end - self.head.segment_data) * ratio)
            found = self._scan_for_cluster(guess)
            if found is not None:
                return found
        return None

    def _scan_for_cluster(self, start_offset, max_bytes=4 * 1024 * 1024):
        if self.reader is None:
            return None
        pos = max(self.head.segment_data, int(start_offset))
        limit = min(self.end, pos + max_bytes)
        while pos < limit:
            try:
                chunk = self.reader.read(pos, min(65536, limit - pos))
            except Exception:
                return None
            if not chunk:
                return None
            index = chunk.find(b'\x1f\x43\xb6\x75')
            while index >= 0:
                candidate = pos + index
                if self._valid_cluster(candidate):
                    return candidate
                index = chunk.find(b'\x1f\x43\xb6\x75', index + 1)
            if len(chunk) <= 3:
                break
            pos += len(chunk) - 3
        return None

    def _valid_cluster(self, pos):
        try:
            head = self.reader.read(pos, 16)
            eid, elen = _mr._vint(head, 0, True)
            if eid != _mr.CLUSTER:
                return False
            _size, slen = _mr._vint(head, elen, False)
            nxt = self.reader.read(pos + elen + slen, 16)
            cid, _clen = _mr._vint(nxt, 0, True)
            return cid in _CLUSTER_IDS
        except Exception:
            return False

    def reposition(self, target_seconds):
        offset = self._offset_for_time(max(0.0, float(target_seconds)) * 1000.0)
        if offset is None:
            return False
        self._set_position(offset)
        self.parse_time_ms = int(max(0.0, float(target_seconds)) * 1000.0)
        self.clusters_parsed = 0
        return True

    def check_seek(self, player_seconds, margin_seconds):
        """Jump the follower when the player seeks away from the parsed region."""
        if self.clusters_parsed <= 0:
            return False
        parse_seconds = self.parse_time_ms / 1000.0
        if player_seconds > parse_seconds + 3.0:
            return self.reposition(max(0.0, player_seconds - 2.0))
        if player_seconds < parse_seconds - margin_seconds - 10.0:
            return self.reposition(max(0.0, player_seconds - 2.0))
        return False

    # -- buffer
    def _frontier(self):
        if self.limit_fn is None:
            return self.end
        try:
            limit = self.limit_fn()
        except Exception:
            limit = None
        if limit is None:
            return self.end
        return min(self.end, max(self.cur, int(limit)))

    def _fill(self, need):
        while len(self.buf) < need:
            pos = self.cur + len(self.buf)
            if pos >= self.end:
                self.eof = True
                break
            frontier = self._frontier()
            if pos >= frontier:
                self.waiting = True
                break
            want = need - len(self.buf)
            if want < self.READ_CHUNK:
                want = self.READ_CHUNK
            want = min(want, frontier - pos, self.end - pos)
            if want <= 0:
                break
            data = self.reader.read(pos, want)
            if not data:
                self.eof = True
                break
            self.buf += data
        return len(self.buf) >= need

    def _avail(self, count):
        if len(self.buf) >= count:
            return True
        return self._fill(count)

    def _wait_avail(self, count):
        if self._avail(count):
            return True
        if self.eof:
            self.in_cluster = False
            self.done = True
        return False

    def _skip(self, count):
        count = int(count)
        if count <= 0:
            return
        self.cur += count
        if count < len(self.buf):
            self.buf = self.buf[count:]
        else:
            self.buf = b''

    def _take(self, count):
        count = int(count)
        if count <= 0:
            return b''
        self._fill(count)
        data = self.buf[:count]
        self.cur += len(data)
        self.buf = self.buf[len(data):]
        return data

    # -- parsing
    def _read_header(self):
        if not self._avail(12):
            if self.eof and len(self.buf) >= 2:
                try:
                    eid, elen = _mr._vint(self.buf, 0, True)
                    size, slen = _mr._vint(self.buf, elen, False)
                except Exception:
                    self.done = True
                    return None
                self._skip(elen + slen)
                return eid, size
            if self.eof and not self.buf:
                self.done = True
            return None
        try:
            eid, elen = _mr._vint(self.buf, 0, True)
            size, slen = _mr._vint(self.buf, elen, False)
        except Exception:
            return None
        self._skip(elen + slen)
        return eid, size

    def step(self, max_steps=20000):
        """Parse what the read-ahead window allows. Returns the number of new blocks."""
        if self.done or self.reader is None:
            return 0
        self.waiting = False
        self.new_blocks = 0
        steps = 0
        while steps < max_steps and not self.done:
            steps += 1
            if self.in_cluster:
                if not self._cluster_step():
                    break
                continue
            if self.cur >= self.end:
                self.done = True
                break
            header = self._read_header()
            if header is None:
                if self.eof and self.cur >= self.end:
                    self.done = True
                break
            eid, size = header
            if eid == _mr.CLUSTER:
                self.in_cluster = True
                self.cluster_unknown = size is None
                self.cluster_end = None if size is None else self.cur + size
                self.cluster_time_ticks = 0
            elif size is None:
                self.done = True
                break
            else:
                self._skip(size)
        return self.new_blocks

    def _cluster_step(self):
        if self.cluster_end is not None and self.cur >= self.cluster_end:
            self.in_cluster = False
            self._update_parse_time()
            return True
        if self.cur >= self.end:
            self.in_cluster = False
            self.done = True
            return False
        if not self._avail(12):
            if self.eof:
                self.in_cluster = False
                self.done = True
            return False
        try:
            eid, elen = _mr._vint(self.buf, 0, True)
            size, slen = _mr._vint(self.buf, elen, False)
        except Exception:
            return False
        hlen = elen + slen
        if self.cluster_unknown and eid in _TOP_IDS and eid not in _CLUSTER_IDS:
            self.in_cluster = False
            self._update_parse_time()
            return True
        if eid == _mr.CLUSTER_TIMESTAMP:
            if size is None or size > 8:
                self._skip(hlen + (size or 0))
                return True
            if not self._wait_avail(hlen + size):
                return False
            self._skip(hlen)
            payload = self._take(size)
            self.cluster_time_ticks = int.from_bytes(payload, 'big') if payload else 0
            return True
        if eid == _mr.SIMPLE_BLOCK:
            if size is None or size < 4:
                self._skip(hlen + (size or 0))
                return True
            if not self._wait_avail(hlen + 16):
                return False
            track = self._track_at(hlen)
            if track != self.track_num:
                self._skip(hlen + size)
                return True
            if not self._wait_avail(hlen + size):
                return False
            self._skip(hlen)
            body = self._take(size)
            header = _mr._block_header(body, 0)
            if header:
                trk, timecode, flags, bh = header
                if trk == self.track_num and not (flags & 0x06):
                    self._record_block(timecode, None, body[bh:])
            return True
        if eid == _mr.BLOCK_GROUP:
            if size is None or size <= 0 or size > self.MAX_GROUP_BYTES:
                self._skip(hlen + (size or 0))
                return True
            if not self._wait_avail(hlen + size):
                return False
            self._skip(hlen)
            body = self._take(size)
            self._handle_group_body(body)
            return True
        if size is None:
            self.in_cluster = False
            self._update_parse_time()
            return True
        self._skip(hlen + size)
        return True

    def _track_at(self, offset):
        try:
            track, _tlen = _mr._vint(self.buf, offset)
            return track
        except Exception:
            return None

    def _handle_group_body(self, body):
        payload = None
        timecode = 0
        duration = None
        for fid, fds, fsz in _mr._children(body, 0, len(body)):
            if fid == _mr.BLOCK:
                header = _mr._block_header(body, fds)
                if not header:
                    continue
                trk, tc, flags, bh = header
                if trk != self.track_num or (flags & 0x06):
                    continue
                payload = body[fds + bh:fds + fsz]
                timecode = tc
            elif fid == _mr.BLOCK_DURATION:
                duration = _mr._uint(body, fds, fsz)
        if payload is not None:
            self._record_block(timecode, duration, payload)

    def _record_block(self, timecode, duration_ticks, payload):
        if self.track is None:
            return
        text = _decode_payload(self.track, payload)
        if not text:
            return
        start_ticks = self.cluster_time_ticks + int(timecode)
        start_ms = int(round(start_ticks * self.tick_to_ms))
        if start_ms < 0:
            return
        dur_ms = int(round(duration_ticks * self.tick_to_ms)) if duration_ticks else None
        self._add_block(start_ms, dur_ms, text)

    def _add_block(self, start_ms, dur_ms, text):
        table = self.blocks.setdefault(self.track_num, {})
        key = (start_ms, text)
        existing = table.get(key)
        if existing is None:
            table[key] = {'start': start_ms, 'dur': dur_ms, 'text': text}
            self.changed = True
            self.new_blocks += 1
        elif dur_ms and not existing.get('dur'):
            existing['dur'] = dur_ms
            self.changed = True

    def _update_parse_time(self):
        self.parse_time_ms = int(round(self.cluster_time_ticks * self.tick_to_ms))
        self.clusters_parsed += 1

    # -- output
    def srt(self):
        table = self.blocks.get(self.track_num) or {}
        if not table:
            return ''
        return build_srt(table.values())

    def block_count(self):
        return len(self.blocks.get(self.track_num) or {})

    # -- block cache (reuse what an earlier viewing already read)
    def load_cache(self):
        if not self.cache_file:
            return 0
        try:
            with open(self.cache_file, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
            table = self.blocks.setdefault(self.track_num, {})
            added = 0
            for item in data.get('blocks') or []:
                if not isinstance(item, (list, tuple)) or len(item) < 3:
                    continue
                try:
                    start_ms = int(item[0])
                    dur_ms = int(item[1]) if item[1] else None
                    text = str(item[2])
                except Exception:
                    continue
                if not text:
                    continue
                key = (start_ms, text)
                if key in table:
                    continue
                table[key] = {'start': start_ms, 'dur': dur_ms, 'text': text}
                added += 1
            return added
        except Exception:
            return 0

    def save_cache(self):
        if not self.cache_file:
            return
        try:
            table = self.blocks.get(self.track_num) or {}
            items = sorted(table.values(), key=lambda block: block['start'])
            data = {'version': 1, 'token': self.token, 'track': self.track_num,
                    'blocks': [[block['start'], block.get('dur'), block['text']] for block in items]}
            folder = os.path.dirname(self.cache_file)
            if folder and not os.path.isdir(folder):
                os.makedirs(folder)
            temp = self.cache_file + '.tmp'
            with open(temp, 'w', encoding='utf-8') as handle:
                json.dump(data, handle, ensure_ascii=False)
            os.replace(temp, self.cache_file)
        except Exception:
            pass


class HttpFollower(Follower):
    """Walks an MKV served over HTTP (TorrServer / local P2P stream) behind the player.

    Only small ranges near the playback position are read (cluster headers and
    subtitle blocks, video payloads are skipped), so the pieces requested are the
    ones the player is already fetching. Needs a Cues index to find the cluster
    for the current playback time.
    """

    def __init__(self, link, track_num, **kwargs):
        Follower.__init__(self, link, track_num, **kwargs)

    def open(self, start_seconds=0.0, reader=None):
        if reader is None:
            url, headers = _mr.parse_kodi_link(self.link)
            base = _mr._Reader(url, headers)
            reader = _mr.SeqRangeReader(base)
        return self._open_reader(reader, start_seconds, require_points=True)

    def check_seek(self, player_seconds, margin_seconds):
        """Only a real jump repositions: a slow P2P read may lag behind playback."""
        if self.clusters_parsed <= 0:
            return False
        parse_seconds = self.parse_time_ms / 1000.0
        if player_seconds > parse_seconds + 45.0:
            return self.reposition(max(0.0, player_seconds - 2.0))
        if player_seconds < parse_seconds - margin_seconds - 10.0:
            return self.reposition(max(0.0, player_seconds - 2.0))
        return False


class HttpCueFollower(Follower):
    """HTTP/P2P live follower driven by the subtitle Cues index.

    One ~4 KB Range window per subtitle line, read only when the player gets
    within a few seconds of it. On TorrServer that window sits in the cluster the
    player is already fetching, so P2P traffic stays the same as watching.
    """

    WINDOW_BEFORE = _mr.BLOCK_WINDOW_BEFORE
    WINDOW_AFTER = _mr.BLOCK_WINDOW_AFTER
    AHEAD_SECONDS = 3.0

    def __init__(self, link, track_num, **kwargs):
        self.ahead_seconds = kwargs.pop('ahead_seconds', self.AHEAD_SECONDS)
        Follower.__init__(self, link, track_num, **kwargs)
        self.points = []
        self.times = []
        self.index = 0
        self.waiting = False
        self.done = False

    def open(self, start_seconds=0.0, reader=None):
        if reader is None:
            url, headers = _mr.parse_kodi_link(self.link)
            reader = _mr.SeqRangeReader(_mr._Reader(url, headers))
        self.reader = reader
        self.head = _read_head(self.reader)
        self.tick_to_ms = self.head.tick_to_ms
        self.end = self.reader.size
        self.cues = _load_cues(self.reader, self.head)
        self.track = None
        for track in self.head.tracks:
            if track.get('num') == self.track_num:
                self.track = track
                break
        if self.track is None:
            self.close()
            raise MkvLiveError('track %s not found' % self.track_num)
        points = [p for p in (self.cues.get(self.track_num) or [])
                  if p.get('cluster') is not None and p.get('rel') is not None]
        if not points:
            self.close()
            raise MkvLiveError('no Cues index for this subtitle track')
        points.sort(key=lambda p: p['t'])
        self.points = points
        self.times = [p['t'] for p in points]
        self.index = self._index_for_time(max(0.0, float(start_seconds)) * 1000.0)
        self.parse_time_ms = int(max(0.0, float(start_seconds)) * 1000.0)
        return self

    def _index_for_time(self, target_ms):
        import bisect
        ticks = target_ms / max(1e-6, self.tick_to_ms)
        return bisect.bisect_left(self.times, ticks)

    def check_seek(self, player_seconds, margin_seconds):
        target_ms = (float(player_seconds) - 1.0) * 1000.0
        threshold = max(15.0, float(margin_seconds)) * 1000.0
        if self.index >= len(self.points):
            # finished: only a real backward seek reopens the track
            if target_ms < self.parse_time_ms - threshold:
                self.done = False
                self.index = self._index_for_time(max(0.0, target_ms))
                self.parse_time_ms = int(max(0.0, target_ms))
                self.waiting = False
                return True
            return False
        next_ms = self.points[self.index]['t'] * self.tick_to_ms
        if abs(next_ms - target_ms) > threshold:
            self.index = self._index_for_time(max(0.0, target_ms))
            self.parse_time_ms = int(max(0.0, target_ms))
            self.waiting = False
            return True
        return False

    def _window(self, point):
        anchor = self.head.segment_data + point['cluster'] + point['rel']
        start = max(self.head.segment_data, anchor - self.WINDOW_BEFORE)
        end = min(self.end - 1, anchor + self.WINDOW_AFTER)
        if end <= start:
            return None
        chunk = self.reader.read(start, end - start + 1)
        if not chunk:
            return None
        return _block_in_window(self.track, chunk, anchor - start)

    def step(self, max_steps=20000):
        """Read the windows of the cues the player has reached. Returns new blocks."""
        self.new_blocks = 0
        if self.done or self.reader is None:
            return 0
        self.waiting = False
        steps = 0
        while self.index < len(self.points) and steps < max_steps:
            point = self.points[self.index]
            point_ms = point['t'] * self.tick_to_ms
            if self.player_time_fn is not None:
                try:
                    allowed = (float(self.player_time_fn() or 0.0) + self.ahead_seconds) * 1000.0
                except Exception:
                    allowed = point_ms
                if point_ms > allowed:
                    self.waiting = True
                    break
            steps += 1
            try:
                block = self._window(point)
            except Exception:
                self.waiting = True
                break
            if block and block.get('text'):
                duration = block.get('duration')
                dur_ms = int(round(duration * self.tick_to_ms)) if duration else None
                self._add_block(int(round(point_ms)), dur_ms, block['text'])
            self.parse_time_ms = max(self.parse_time_ms, int(point_ms))
            self.index += 1
            if self.new_blocks >= 50:
                break
        if self.index >= len(self.points):
            self.done = True
        return self.new_blocks

