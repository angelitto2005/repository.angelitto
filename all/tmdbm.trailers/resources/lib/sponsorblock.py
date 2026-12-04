"""SponsorBlock: the parts of a video its viewers marked (sponsor messages,
intros, ...) are looked up by a hash prefix of the video id, so the public API
never learns which video is playing. The service skips or mutes them while the
clip plays; nothing here delays the start and nothing is requested unless the
setting is on.
"""
import hashlib
import json
import threading
import time

import config

API_URL = 'https://sponsor.ajay.app/api/skipSegments/'
CACHE_TTL = 3600
CACHE = {}
_CACHE_LOCK = threading.Lock()


def _setting(name, default=''):
    try:
        return str(config.file_setting(name, default) or '')
    except Exception:
        return str(config.get_setting(name, default) or '')


def enabled():
    return _setting('sponsorblock', 'false').strip().lower() in (
        'true', '1', 'on', 'yes')


def categories():
    raw = _setting('sponsorblock_categories', 'sponsor,selfpromo,interaction')
    return [item.strip() for item in raw.split(',') if item.strip()]


def action():
    raw = _setting('sponsorblock_action', 'skip').strip().lower()
    return 'mute' if raw == 'mute' else 'skip'


def _merge(segments, max_gap=1.0):
    merged = []
    for start, end in sorted(segments):
        if merged and start <= merged[-1][1] + max_gap:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def fetch(video_id, timeout=4.0):
    """(start, end) pairs to skip, or [] when there are none or the lookup
    fails. Asked by hash prefix, so the server does not learn the id."""
    video_id = str(video_id or '')
    if not video_id or not enabled():
        return []
    cats = categories()
    if not cats:
        return []
    now = time.time()
    with _CACHE_LOCK:
        hit = CACHE.get(video_id)
    if hit and now - hit[0] < CACHE_TTL:
        return list(hit[1])
    prefix = hashlib.sha256(video_id.encode('utf-8')).hexdigest()[:4]
    params = {'categories': json.dumps(cats), 'actionType': 'skip'}
    segments = []
    try:
        import requests
        proxies = None
        try:
            import netproxy
            if netproxy.configured() is not None:
                proxies = netproxy.session_proxies()
        except Exception:
            proxies = None
        resp = requests.get(API_URL + prefix, params=params,
                            proxies=proxies, timeout=timeout,
                            headers={'User-Agent': 'tmdbm.trailers'})
        if resp.status_code == 200:
            for video in resp.json() or []:
                if video.get('videoID') != video_id:
                    continue
                segments = _merge(
                    tuple(seg['segment']) for seg in video.get('segments') or []
                    if seg.get('actionType') == 'skip' and seg.get('segment'))
    except Exception as exc:
        config.log('SponsorBlock lookup failed: {}'.format(str(exc)[:120]))
        segments = []
    with _CACHE_LOCK:
        CACHE[video_id] = (now, list(segments))
        while len(CACHE) > 200:
            CACHE.pop(next(iter(CACHE)))
    return segments