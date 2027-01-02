# -*- coding: utf-8 -*-
"""Auto Sync for Subs.ro subtitles.

Matches the timing of a downloaded Romanian SRT to the subtitle track inside
the playing video (HTTP/debrid MKV or TMDb Movies Usenet VFS).  When the video
has no readable embedded subtitle, another-language SRT from OpenSubtitles is
used as timing reference.

Only confident matches change timestamps.  If there is no confident match, the
original SRT stays unchanged.
"""

import hashlib
import json
import os
import re
import threading
import time
from urllib.parse import unquote

import simple_http as requests
import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

__addon__ = xbmcaddon.Addon()
__scriptname__ = __addon__.getAddonInfo('name')
__profile__ = xbmcvfs.translatePath(__addon__.getAddonInfo('profile'))
ICON = os.path.join(xbmcvfs.translatePath(__addon__.getAddonInfo('path')), 'icon.png')

subtitle_sync = None
try:
    import subtitle_sync
except Exception:
    subtitle_sync = None

mkv_remote = None
try:
    import mkv_remote
except Exception:
    mkv_remote = None

mkv_live = None
try:
    import mkv_live
except Exception:
    mkv_live = None

sdh_filter = None
try:
    import sdh_filter
except Exception:
    sdh_filter = None


_AUTO_SYNC_TOLERANCE_OPTIONS = (0, 100, 200, 300, 400, 500)
_AUTO_SYNC_ALT_LANGS = ('en', 'fr', 'es', 'de', 'it', 'pt', 'ru')
_AUTO_SYNC_ALT_PRIORITY = {'en': 70, 'fr': 65, 'es': 60, 'de': 55, 'it': 50, 'pt': 45, 'ru': 40}
_TMDB_API_KEY = "f090bb54758cabf231fb605d3e3e0468"
_HTTP_HEADERS = {
    'User-Agent': 'Dalvik/2.1.0 (Linux; U; Android 10; SM-G975F Build/QP1A.190711.020)',
    'Accept': 'application/json, text/plain, */*',
    'Connection': 'keep-alive',
}

NORM = {
    'eng': 'en', 'spa': 'es', 'fre': 'fr', 'fra': 'fr', 'ger': 'de', 'ita': 'it',
    'dut': 'nl', 'rum': 'ro', 'ron': 'ro', 'ro': 'ro', 'gre': 'el', 'ell': 'el',
    'cze': 'cs', 'pol': 'pl', 'hun': 'hu', 'tur': 'tr', 'bul': 'bg', 'rus': 'ru',
    'por': 'pt', 'spa_la': 'es', 'pb': 'pt', 'pob': 'pt', 'cat': 'ca', 'hrv': 'hr',
    'srp': 'sr', 'slv': 'sl', 'slo': 'sk', 'ukr': 'uk', 'ara': 'ar', 'heb': 'he',
    'tha': 'th', 'vie': 'vi', 'jpn': 'ja', 'kor': 'ko', 'chi': 'zh', 'swe': 'sv',
    'dan': 'da', 'fin': 'fi', 'nor': 'no', 'ind': 'id', 'may': 'ms', 'hin': 'hi',
    'per': 'fa', 'alb': 'sq', 'bos': 'bs', 'ice': 'is', 'mac': 'mk', 'baq': 'eu',
    'glg': 'gl', 'est': 'et', 'lav': 'lv', 'lit': 'lt',
}

_CP1252_BYTE = {}
for _i in range(256):
    try:
        _CP1252_BYTE[bytes([_i]).decode('cp1252')] = _i
    except UnicodeDecodeError:
        pass


def _repair_mojibake(text):
    if not text:
        return text
    text = text.lstrip('\ufeff')
    out = []
    i = 0
    n = len(text)
    while i < n:
        first_byte = _CP1252_BYTE.get(text[i])
        if first_byte is not None and 0xC2 <= first_byte <= 0xF4:
            if first_byte <= 0xDF:
                needed = 2
            elif first_byte <= 0xEF:
                needed = 3
            else:
                needed = 4
            if i + needed <= n:
                raw = [first_byte]
                ok = True
                for j in range(1, needed):
                    next_byte = _CP1252_BYTE.get(text[i + j])
                    if next_byte is None or not (0x80 <= next_byte <= 0xBF):
                        ok = False
                        break
                    raw.append(next_byte)
                if ok:
                    try:
                        out.append(bytes(raw).decode('utf-8'))
                        i += needed
                        continue
                    except UnicodeDecodeError:
                        pass
        out.append(text[i])
        i += 1
    return ''.join(out)


# ── settings ───────────────────────────────────────────────────────
def _bool_setting(name, default=False):
    try:
        return bool(__addon__.getSettingBool(name))
    except Exception:
        try:
            return str(__addon__.getSetting(name)).lower() == 'true'
        except Exception:
            return default


def _int_setting(name, default=0):
    try:
        return int(__addon__.getSettingInt(name))
    except Exception:
        try:
            return int(float(__addon__.getSetting(name) or default))
        except Exception:
            return default


def _enabled():
    return subtitle_sync is not None and _bool_setting('auto_sync_enabled', True)


def _tolerance_ms():
    index = _int_setting('auto_sync_tolerance', 3)
    if 0 <= index < len(_AUTO_SYNC_TOLERANCE_OPTIONS):
        return _AUTO_SYNC_TOLERANCE_OPTIONS[index]
    return 300


def _alt_mode():
    index = _int_setting('auto_sync_alt_lang', 0)
    return 'off' if index in (1, 8) else 'auto'


def _embedded_enabled():
    return _bool_setting('embedded_http', True) and (mkv_remote is not None or mkv_live is not None)


def _vfs_ahead_enabled():
    return _bool_setting('embedded_vfs_ahead', True)


def _strip_sdh_enabled():
    return sdh_filter is not None and _bool_setting('strip_sdh', False)


# ── small helpers ──────────────────────────────────────────────────
def _notify(message, duration=3500):
    if _bool_setting('auto_sync_hide_notifications', False):
        return
    try:
        xbmcgui.Dialog().notification(__scriptname__, message, ICON, duration)
    except Exception:
        pass


def _notify_playing(message, duration=3500):
    """End-of-sync toast only while the film is still playing.

    The background sync can finish after the user stopped the player; a toast
    about a sync for a video that is no longer on screen is just noise.
    """
    try:
        if not xbmc.Player().isPlaying():
            return
    except Exception:
        return
    _notify(message, duration)


_alive_miss = {'at': 0.0}
ALIVE_GRACE_SECONDS = 0.6


def _mask_link(link):
    """URL without credentials, for the log."""
    text = str(link or '')
    if '@' in text.split('|', 1)[0]:
        head, tail = text.split('@', 1)
        scheme = head.split('://', 1)[0] + '://' if '://' in head else ''
        text = scheme + '***@' + tail
    return text[:120]


def _playback_alive(raw_link, grace=False):
    """True while the player is still on the same file (auto sync runs for it).

    Kodi can report "not playing" or an unexpected playing file for a few ms
    while it switches the subtitle stream (setSubtitles) - exactly when the
    sync starts right after the subtitle is applied. So a negative answer is
    only trusted when it persists for ALIVE_GRACE_SECONDS (grace=True, the
    abort checks inside a running alignment); the start checks stay strict.
    """
    try:
        player = xbmc.Player()
        cur = ''
        try:
            cur = str(player.getPlayingFile() or '')
        except Exception:
            cur = ''
        playing = False
        try:
            playing = bool(player.isPlaying())
        except Exception:
            playing = False
        base = str(raw_link or '').split('|', 1)[0]
        cur_base = cur.split('|', 1)[0]
        alive = False
        if base and cur_base:
            alive = (cur_base == base)
            if not alive:
                # VFS links: same token is enough (the URL text may differ slightly).
                try:
                    token = mkv_live.link_token(raw_link) if mkv_live is not None else ''
                except Exception:
                    token = ''
                alive = bool(token and token in cur)
        elif not base:
            alive = playing
        else:
            # File could not be read (player switching subtitle stream or stopped):
            # isPlaying decides.
            alive = playing
        if alive:
            _alive_miss['at'] = 0.0
            return True
        if not grace:
            return False
        now = time.time()
        if not _alive_miss['at']:
            _alive_miss['at'] = now
            return True
        if now - _alive_miss['at'] < ALIVE_GRACE_SECONDS:
            return True
        try:
            xbmc.log('### [service.subtitles.subsro] - [AUTO_SYNC] playback gone: playing=%s cur=%s want=%s'
                     % (playing, _mask_link(cur), _mask_link(raw_link)), xbmc.LOGINFO)
        except Exception:
            pass
        return False
    except Exception:
        return False


def _log(log_fn, message):
    try:
        log_fn(__name__, "[AUTO_SYNC] %s" % message)
    except Exception:
        pass


def _read_text(path):
    raw = None
    try:
        handle = xbmcvfs.File(path)
        raw = handle.read()
        handle.close()
    except Exception:
        try:
            with open(path, 'rb') as handle:
                raw = handle.read()
        except Exception:
            return ''
    if isinstance(raw, bytes):
        text = None
        if subtitle_sync is not None:
            try:
                text = subtitle_sync.decode_subtitle_bytes(raw)
            except Exception:
                text = None
        if text is None:
            for encoding in ('utf-8-sig', 'cp1250', 'iso-8859-2'):
                try:
                    text = raw.decode(encoding)
                    break
                except Exception:
                    text = None
        if text is None:
            text = raw.decode('utf-8', errors='replace')
    else:
        text = raw or ''
    return _repair_mojibake(text).lstrip('\ufeff')


def _write_text(path, text):
    data = text.encode('utf-8')
    folder = os.path.dirname(path)
    if folder and not os.path.isdir(folder):
        try:
            os.makedirs(folder)
        except Exception:
            pass
    try:
        handle = xbmcvfs.File(path, 'wb')
        handle.write(data)
        handle.close()
    except Exception:
        with open(path, 'wb') as handle:
            handle.write(data)


def _read_cache(path):
    try:
        if not path or not os.path.exists(path):
            return ''
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            text = handle.read()
        return text if '-->' in text else ''
    except Exception:
        return ''


def _cache_folder():
    folder = os.path.join(__profile__, 'embedded_cache')
    try:
        if not os.path.isdir(folder):
            os.makedirs(folder)
    except Exception:
        pass
    return folder


def _link_key(raw_link):
    base = str(raw_link or '').split('|', 1)[0].split('?', 1)[0]
    return hashlib.sha1(base.encode('utf-8', 'ignore')).hexdigest()[:20]


def _http_link(raw_link):
    link = str(raw_link or '')
    if link.lower().startswith(('http://', 'https://')):
        return link
    return ''


def _is_p2p(link):
    try:
        from urllib.parse import urlsplit, parse_qs
        parts = urlsplit(str(link or '').split('|', 1)[0])
        host = (parts.hostname or '').lower()
        if host in ('127.0.0.1', 'localhost', '::1', '0.0.0.0'):
            return True
        query = parse_qs(parts.query)
        if '/stream/' in (parts.path or '') and 'link' in query and 'index' in query:
            return True
    except Exception:
        pass
    return False


def _vfs_link(raw_link):
    if mkv_live is None:
        return ''
    try:
        return mkv_live.vfs_link(raw_link)
    except Exception:
        return ''


def _same_playing(raw_link):
    try:
        now = str(xbmc.Player().getPlayingFile() or '')
    except Exception:
        return False
    if not now:
        return False
    if not raw_link:
        return True
    return now.split('|', 1)[0] == str(raw_link).split('|', 1)[0]


def _reload_if_same(raw_link, path):
    try:
        if xbmc.Player().isPlaying() and _same_playing(raw_link):
            xbmc.Player().setSubtitles(path)
    except Exception:
        pass


# ── stable target file ─────────────────────────────────────────────
def _display_stem(src_path, raw_link):
    """Readable subtitle name for the Kodi subtitle menu.

    Kodi builds the name of an external subtitle from its file name and strips
    the video's own file name from the front; a copy named exactly like the
    video (plus .ro) ends up with an empty name ("Romanian - (External)").
    So the release name is cleaned to spaces and the language tag is added
    back only at the end.
    """
    base = os.path.basename(src_path or '')
    stem = os.path.splitext(base)[0]
    stem = re.sub(r'(?i)([._\- ]ro)$', '', stem) or stem
    clean = re.sub(r'[._]+', ' ', stem)
    clean = re.sub(r'\s+', ' ', clean).strip(' -')
    video_base = ''
    try:
        link = str(raw_link or '').split('|', 1)[0].split('?', 1)[0]
        video_base = os.path.splitext(os.path.basename(unquote(link)))[0]
    except Exception:
        video_base = ''
    if video_base and clean.lower().startswith(video_base.lower()):
        # The stem would start with the video name (video file with spaces):
        # Kodi would strip it and show only the suffix, so keep the full name
        # after a neutral prefix that is not a language token.
        clean = 'subsro ' + clean
    clean = re.sub(r'[<>:"/\\|?*]+', '', clean).strip(' .')
    return clean or 'subtitle'


def prepare_target(src_path, raw_link='', log_fn=None):
    """Copy the downloaded SRT to a stable profile file and return its path."""
    if not src_path:
        return src_path
    try:
        text = _read_text(src_path)
        if not text or '-->' not in text:
            return src_path
        if _strip_sdh_enabled():
            try:
                filtered, removed, changed = sdh_filter.filter_sdh_srt(text)
                if filtered and (removed or changed):
                    text = filtered
                    if log_fn is not None:
                        _log(log_fn, 'SDH: removed %d cue(s), cleaned %d cue(s)' % (removed, changed))
            except Exception as exc:
                if log_fn is not None:
                    _log(log_fn, 'SDH filter failed: %s' % exc)
        root = os.path.join(__profile__, 'subsro_sync')
        token = ''
        try:
            if mkv_live is not None:
                token = mkv_live.link_token(_vfs_link(raw_link))
        except Exception:
            token = ''
        key = token if token else _link_key(raw_link)
        base = _display_stem(src_path, raw_link) + '.ro.srt'
        # One folder per video; the file carries a clean readable name.
        folder = os.path.join(root, key)
        if not os.path.isdir(folder):
            os.makedirs(folder)
        dest = os.path.join(folder, base)
        try:
            for name in os.listdir(folder):
                if name != base:
                    old = os.path.join(folder, name)
                    if os.path.isfile(old):
                        os.remove(old)
        except Exception:
            pass
        try:
            legacy = 'active_%s_' % key
            for name in os.listdir(root):
                if name.startswith(legacy):
                    old = os.path.join(root, name)
                    if os.path.isfile(old):
                        os.remove(old)
        except Exception:
            pass
        _write_text(dest, text)
        return dest
    except Exception:
        return src_path


# ── video identity and OpenSubtitles reference ─────────────────────
def _clean_id(value):
    value = str(value or '').strip()
    if value in ('None', '0', '') or value.startswith('VideoPlayer.') or value.startswith('ListItem.'):
        return ''
    return value


def _label(name):
    try:
        return _clean_id(xbmc.getInfoLabel(name))
    except Exception:
        return ''


def _imdb_from_tmdb(tmdb_id, is_tv):
    try:
        media_type = 'tv' if is_tv else 'movie'
        url = 'https://api.themoviedb.org/3/%s/%s/external_ids?api_key=%s' % (
            media_type, tmdb_id, _TMDB_API_KEY)
        req = requests.get(url, timeout=6)
        if req.status_code == 200:
            imdb = str(req.json().get('imdb_id') or '').strip()
            if imdb:
                return imdb if imdb.startswith('tt') else 'tt%s' % imdb
    except Exception:
        pass
    return ''


def _identity():
    junk = ('None', '', '0', 'VideoPlayer.TVShow.TMDbId', 'VideoPlayer.TMDbId',
            'VideoPlayer.IMDBNumber', 'VideoPlayer.IMDb')
    imdb_id = _label('VideoPlayer.IMDBNumber') or _label('ListItem.Property(imdb_id)')
    tmdb_id = _label('VideoPlayer.TMDbId') or _label('ListItem.Property(tmdb_id)')
    release = ''
    try:
        home = xbmcgui.Window(10000)
        for name in ('IMDb_ID', 'imdb_id', 'imdb', 'IMDb', 'VideoPlayer.IMDb'):
            if not imdb_id:
                value = str(home.getProperty(name) or '').strip()
                if value not in junk and not value.startswith('VideoPlayer.'):
                    imdb_id = value
        for name in ('TMDb_ID', 'tmdb_id', 'TMDb', 'tmdb', 'VideoPlayer.TMDb'):
            if not tmdb_id:
                value = str(home.getProperty(name) or '').strip()
                if value not in junk and not value.startswith('VideoPlayer.'):
                    tmdb_id = value
        release = str(home.getProperty('tmdbmovies.release_name') or '').strip()
    except Exception:
        pass
    if imdb_id and not imdb_id.startswith('tt') and imdb_id.isdigit():
        imdb_id = 'tt%s' % imdb_id
    title = (_label('VideoPlayer.TVShowTitle') or _label('VideoPlayer.OriginalTitle')
             or _label('VideoPlayer.Title'))
    season = _label('VideoPlayer.Season')
    episode = _label('VideoPlayer.Episode')
    is_tv = bool(season and season != '0')
    if not imdb_id and tmdb_id and str(tmdb_id).isdigit():
        imdb_id = _imdb_from_tmdb(tmdb_id, is_tv)
    return {
        'imdb': imdb_id, 'tmdb': tmdb_id, 'title': title,
        'season': season, 'episode': episode, 'release': release,
    }


def _release_tokens(text):
    return set(re.findall(r'[a-z0-9]+', str(text or '').lower()))


def _os_candidates(identity, exclude_lang, raw_link, log_fn):
    imdb_id = str(identity.get('imdb') or '')
    if not imdb_id:
        return []
    imdb_clean = imdb_id.replace('tt', '')
    season = str(identity.get('season') or '')
    episode = str(identity.get('episode') or '')
    if season and episode and season != '0':
        query_path = 'episode-%s/imdbid-%s/season-%s' % (episode, imdb_clean, season)
    else:
        query_path = 'imdbid-%s' % imdb_clean
    os_url = 'https://rest.opensubtitles.org/search/%s' % query_path
    try:
        response = requests.get(os_url, headers={'User-Agent': 'HotSubtitlesV1'}, timeout=12)
        data = response.json() if response.ok else []
    except Exception as exc:
        _log(log_fn, 'alternative SRT search failed: %s' % exc)
        return []
    if not isinstance(data, list):
        return []

    video_name = identity.get('release') or ''
    if not video_name:
        try:
            base = unquote(os.path.basename(str(raw_link or '').split('|', 1)[0].split('?', 1)[0]))
            if base and len(base) >= 8 and not re.fullmatch(r'[0-9a-fA-F\-]{16,}', base):
                video_name = base
        except Exception:
            video_name = ''
    if not video_name:
        video_name = str(identity.get('title') or '')
    video_tokens = _release_tokens(video_name)

    candidates = []
    seen = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        file_id = item.get('IDSubtitleFile')
        if not file_id:
            continue
        raw_lang = str(item.get('ISO639') or '').strip().lower()
        lang = NORM.get(raw_lang, raw_lang[:2])
        if lang not in _AUTO_SYNC_ALT_LANGS or lang == exclude_lang:
            continue
        file_name = str(item.get('SubFileName') or '').strip()
        fmt = str(item.get('SubFormat') or '').strip().lower()
        low_name = file_name.lower()
        if low_name.endswith(('.sub', '.idx', '.ass', '.ssa', '.vtt', '.sup')):
            continue
        if fmt and 'srt' not in fmt and not low_name.endswith('.srt'):
            continue
        url = 'https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/%s' % file_id
        if url in seen:
            continue
        seen.add(url)

        release_text = '%s %s' % (item.get('MovieReleaseName') or '', file_name)
        release_tokens = _release_tokens(release_text)
        shared = len(video_tokens & release_tokens)
        release_score = shared / float(max(1, len(video_tokens)))
        try:
            downloads = int(item.get('SubDownloadsCnt') or 0)
        except Exception:
            downloads = 0
        try:
            rating = float(item.get('SubRating') or 0.0)
        except Exception:
            rating = 0.0
        score = (release_score * 100.0 + _AUTO_SYNC_ALT_PRIORITY.get(lang, 0)
                 + min(downloads, 100000) / 100000.0 * 5.0 + rating * 0.2)
        candidates.append({
            'url': url, 'lang': lang, 'file_name': file_name, 'score': score,
        })
    candidates.sort(key=lambda item: (-item['score'], item['lang'], item['file_name']))
    return candidates[:6]


def _download_ref(url):
    try:
        response = requests.get(url, timeout=12, headers=_HTTP_HEADERS)
        if not response.ok:
            return ''
        content = response.content or b''
        if not content or len(content) > 4 * 1024 * 1024 or b'<html' in content[:2048].lower():
            return ''
        text = None
        if subtitle_sync is not None:
            try:
                text = subtitle_sync.decode_subtitle_bytes(content)
            except Exception:
                text = None
        if text is None:
            for encoding in ('utf-8-sig', 'cp1250', 'iso-8859-2'):
                try:
                    text = content.decode(encoding)
                    break
                except Exception:
                    text = None
        if text is None:
            text = content.decode('utf-8', errors='replace')
        return _repair_mojibake(text).lstrip('\ufeff')
    except Exception:
        return ''


def _summary(result, color=False):
    parts = []
    if result.get('variable'):
        segments = result.get('segments') or []
        try:
            low = float(result.get('shift_min_ms') or 0.0) / 1000.0
            high = float(result.get('shift_max_ms') or 0.0) / 1000.0
        except Exception:
            low = high = 0.0
        text = '%d steps, %+.2f..%+.2f s' % (len(segments), low, high)
        if color:
            return '[B][COLOR yellow]%s[/COLOR][/B]' % text
        return text
    try:
        scale = float(result.get('scale') or 1.0)
    except Exception:
        scale = 1.0
    try:
        shift_ms = float(result.get('shift_ms') or 0.0)
    except Exception:
        shift_ms = 0.0
    if abs(scale - 1.0) > 0.0002:
        if color:
            parts.append('speed [B][COLOR lime]x%.3f[/COLOR][/B]' % scale)
        else:
            parts.append('speed x%.3f' % scale)
    seconds = shift_ms / 1000.0
    if abs(seconds) >= 0.01:
        if color:
            parts.append('[B][COLOR yellow]%+.2f s[/COLOR][/B]' % seconds)
        else:
            parts.append('%+.2f s' % seconds)
    return ', '.join(parts)


def _variable_log(result):
    if not result.get('variable'):
        return ''
    segments = result.get('segments') or []
    try:
        low = float(result.get('shift_min_ms') or 0.0)
        high = float(result.get('shift_max_ms') or 0.0)
    except Exception:
        low = high = 0.0
    return ' variable=%dsegments shifts=%+.0f..%+.0fms' % (len(segments), low, high)


def _best_log(result):
    """Best rejected match (score@shift) for no_fit log lines."""
    try:
        if result.get('status') in ('synced', 'not_needed'):
            return ''
        score = float(result.get('best_score') or 0.0)
        if score > 0:
            out = ' best=%.3f@%+.0fms' % (score, float(result.get('best_shift_ms') or 0.0))
            reason = result.get('reason') or ''
            if reason:
                out += ' reason=%s' % reason
            try:
                out += ' oT=%.2f oR=%.2f sA=%.2f mT=%.2f med=%.0fms refCues=%s' % (
                    float(result.get('best_overlap_target')),
                    float(result.get('best_overlap_reference')),
                    float(result.get('best_start_agree_target')),
                    float(result.get('best_matched_target')),
                    float(result.get('best_median_residual_ms')),
                    result.get('best_reference_cues') or '?')
            except (TypeError, ValueError):
                pass
            return out
    except Exception:
        pass
    return ''


def _cross_srt(path, raw_link, exclude_lang, log_fn, abort_fn=None):
    mode = _alt_mode()
    if mode == 'off':
        return 'alt_off'
    if abort_fn is not None and abort_fn():
        return 'aborted'
    target_text = _read_text(path)
    if not target_text or '-->' not in target_text:
        return 'invalid'
    identity = _identity()
    if not identity.get('imdb'):
        _log(log_fn, 'alternative SRT: no IMDb/TMDb id for this video')
        return 'no_identity'
    candidates = _os_candidates(identity, exclude_lang, raw_link, log_fn)
    if not candidates:
        _log(log_fn, 'alternative SRT: no matching candidate found')
        return 'no_alt_srt'
    _log(log_fn, 'alternative SRT: %d candidate(s), mode=%s' % (len(candidates), mode))
    told_trying = False
    for candidate in candidates[:4]:
        if abort_fn is not None and abort_fn():
            return 'aborted'
        if not told_trying:
            told_trying = True
            _notify_playing('Auto Sync: no embedded SRT. Trying another SRT...', 3500)
        ref_text = _download_ref(candidate['url'])
        if not ref_text or '-->' not in ref_text:
            continue
        if abort_fn is not None and abort_fn():
            return 'aborted'
        try:
            ref_cues = subtitle_sync.parse_srt(ref_text)
        except Exception:
            ref_cues = []
        if len(ref_cues) < 20:
            continue
        ref_span = ref_cues[-1]['end'] - ref_cues[0]['start']
        if ref_span < 30000:
            continue
        try:
            result = subtitle_sync.sync_srt(
                target_text, ref_text, tolerance_ms=_tolerance_ms(), strict=True,
                abort_fn=abort_fn)
        except Exception as exc:
            _log(log_fn, 'alternative SRT align error: %s' % exc)
            continue
        _log(log_fn, 'alt lang=%s cues=%d status=%s scale=%.6f shift=%.0fms score=%.3f%s' % (
            candidate['lang'], len(ref_cues), result.get('status'),
            float(result.get('scale', 1.0)), float(result.get('shift_ms', 0.0)),
            float(result.get('score', 0.0)), _variable_log(result)))
        if result.get('status') == 'aborted':
            return 'aborted'
        if result.get('status') == 'synced':
            try:
                _write_text(path, result.get('srt') or target_text)
            except Exception as exc:
                _log(log_fn, 'could not write alternative-synced subtitle: %s' % exc)
                return 'write_failed'
            _reload_if_same(raw_link, path)
            detail = _summary(result)
            detail_color = _summary(result, color=True)
            message = ('Auto Sync: synced from [B][COLOR orange]%s[/COLOR][/B] SRT'
                       % candidate['lang'].upper())
            if detail_color:
                message += ' (%s)' % detail_color
            _notify_playing(message, 3500)
            _log(log_fn, 'applied from %s SRT %s' % (candidate['lang'], detail))
            return 'synced_from_srt'
        if result.get('status') == 'not_needed':
            _notify_playing('Auto Sync: timing matches [B][COLOR orange]%s[/COLOR][/B] SRT'
                            % candidate['lang'].upper(), 2500)
            return 'not_needed_from_srt'
    if abort_fn is not None and abort_fn():
        return 'aborted'
    _notify_playing('Auto Sync: no confident match. Original timing kept.', 3500)
    return 'no_fit'


# ── embedded subtitle sync ─────────────────────────────────────────
def _is_sdh_name(name):
    """SDH / hearing-impaired tracks are a weak sync reference: they split
    dialogue into extra cues and add [SOUND] events, so the aligner's
    consecutive-cue pairing degrades (validated: the non-SDH track of a file
    synced from a 40-cue window where the SDH track failed, median residual
    634 ms vs a clean fit). Deprioritize them hard, but keep them usable as a
    last resort when they are the only embedded tracks."""
    low = str(name or '').lower()
    if 'hearing impaired' in low or 'hearing-impaired' in low:
        return True
    tokens = set(re.findall(r'[a-z0-9]+', low))
    return bool(tokens & {'sdh', 'cc', 'ccs', 'hi', 'deaf'})


def _track_score(track):
    name = str(track.get('name') or '').lower()
    if 'forced' in name or 'commentary' in name:
        return -1
    try:
        cues = int(track.get('cues') or track.get('lines') or 0)
    except Exception:
        cues = 0
    if cues and cues < 8:
        return -1
    score = 100000 if not _is_sdh_name(name) else 0
    score += min(cues, 10000)
    return score


def _pick_tracks(tracks, require_index=False, limit=2):
    ranked = []
    seen = set()
    for track in tracks or []:
        try:
            number = int(track.get('num') or 0)
        except Exception:
            continue
        if number <= 0 or number in seen:
            continue
        if require_index:
            try:
                if int(track.get('cues') or 0) < 8:
                    continue
            except Exception:
                continue
        score = _track_score(track)
        if score < 0:
            continue
        seen.add(number)
        ranked.append((score, number))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [number for _score, number in ranked[:limit]]


def _embedded_http_cache_path(link, track_num):
    # wb = contiguous-window reference (v2): files from the even-sampled
    # era must never be served (they break the sync fit).
    return os.path.join(_cache_folder(), 'http_%s_t%s.wb.srt' % (_link_key(link), track_num))


def _embedded_vfs_srt_cache_path(link, track_num):
    token = ''
    try:
        token = mkv_live.link_token(link)
    except Exception:
        token = ''
    if not token:
        token = _link_key(link)
    return os.path.join(_cache_folder(), 'sync_vfs_%s_t%s.srt' % (token, track_num))


def _embedded_vfs_json_cache_path(link, track_num):
    token = ''
    try:
        token = mkv_live.link_token(link)
    except Exception:
        token = ''
    if not token:
        token = _link_key(link)
    return os.path.join(_cache_folder(), 'vfs_%s_t%s.json' % (token, track_num))


def _extract_http(link, track_num, log_fn):
    # The sync fit needs CONSECUTIVE cues (the aligner pairs adjacent timing
    # patterns; evenly spaced samples broke it - best found the right shift
    # but scored below the threshold). Read one contiguous block around the
    # playback position instead: full-file servers (EasyNews, AIO, debrid)
    # answer range reads freely, so the block can be wide.
    cache = _embedded_http_cache_path(link, track_num)
    cached = _read_cache(cache)
    if cached:
        # Only usable when the cached block covers the current position.
        if _cache_near_playback(cached, margin_s=600.0):
            _log(log_fn, 'HTTP cache hit for track %s' % track_num)
            return cached
        _log(log_fn, 'HTTP cache ignored for track %s (window from another position)' % track_num)
    try:
        now_ms = _p2p_playback_ms()
        window = (max(0, now_ms - HTTP_SYNC_BACK_MS), now_ms + HTTP_SYNC_AHEAD_MS)
        _log(log_fn, 'track %s: reading %.0f..%.0f s (max %s cues)' % (
            track_num, window[0] / 1000.0, window[1] / 1000.0, HTTP_SYNC_MAX_CUES))
        mkv = mkv_remote.RemoteMkv(link)
        mkv.wait_rate_limit = True
        mkv.load()
        text = mkv.extract_track(track_num, time_window=window,
                                 max_cues=HTTP_SYNC_MAX_CUES)
        _log(log_fn, 'track %s read: chars=%s, stats=%s' % (track_num, len(text or ''), mkv.last_stats))
        if text and '-->' in text:
            _write_text(cache, text)
            return text
    except Exception as exc:
        _log(log_fn, 'extraction failed: %s' % exc)
    return ''


# Contiguous reference block for the auto-sync on full-file HTTP servers
# (EasyNews direct, AIO, debrid): wide window around the playback position.
HTTP_SYNC_BACK_MS = 2 * 60 * 1000
HTTP_SYNC_AHEAD_MS = 10 * 60 * 1000
HTTP_SYNC_MAX_CUES = 250


# An auto-sync offset needs a sample of cues, not the whole subtitle track:
# reading every cue pulled gigabytes of articles through side connections on a
# 4K remux while the film was playing. The cost is capped by BYTES (a release
# with 4 MB articles costs 4 MB per cue, not 700 KB), and the window starts
# near the playback position where the player's own articles are already warm.
SYNC_BYTE_BUDGET = 250 * 1024 * 1024
SYNC_MAX_CUES = 600
SYNC_MIN_CUES = 60
SYNC_MAX_WORKERS = 6


def _sync_vfs_workers():
    try:
        base = int(mkv_live.default_workers())
    except Exception:
        base = SYNC_MAX_WORKERS
    return max(2, min(SYNC_MAX_WORKERS, base))


def _sync_window(link, plan, near_playback=True):
    """(start_cue, max_cues) for one side read, capped at SYNC_BYTE_BUDGET bytes."""
    size = 0
    try:
        size = mkv_live.article_size(mkv_live.link_token(link))
    except Exception:
        size = 0
    if size <= 0:
        size = 1024 * 1024
    # ~1.3 articles are fetched per cue (a window can cross an article edge).
    cues = int(SYNC_BYTE_BUDGET // max(1, int(size * 1.3)))
    cues = max(SYNC_MIN_CUES, min(SYNC_MAX_CUES, cues))
    total = len(plan.get('points') or [])
    if total <= cues:
        return None, cues
    start = None
    if near_playback:
        try:
            seconds = float(xbmc.Player().getTime() or 0.0)
        except Exception:
            seconds = 0.0
        if seconds > 0.5:
            index = mkv_live.cue_index_at(plan['points'], plan['head'].tick_to_ms,
                                          max(0.0, seconds - 1.0))
            start = max(0, min(int(index), total - cues))
    return start, cues


def _cache_near_playback(text, margin_s=300.0):
    """True when the cached window covers the current playback position."""
    try:
        seconds = float(xbmc.Player().getTime() or 0.0)
    except Exception:
        return True
    if seconds <= 0.5:
        return True
    try:
        cues = subtitle_sync.parse_srt(text) if subtitle_sync is not None else []
    except Exception:
        cues = []
    if not cues:
        return False
    first = cues[0]['start'] / 1000.0
    last = cues[-1]['end'] / 1000.0
    return (first - margin_s) <= seconds <= (last + margin_s)


def _extract_vfs(link, track_num, log_fn, plan=None, start_cue=None, max_cues=None,
                 near_playback=True, use_cache=True):
    cache = _embedded_vfs_srt_cache_path(link, track_num)
    if use_cache:
        cached = _read_cache(cache)
        if cached:
            if _cache_near_playback(cached):
                _log(log_fn, 'VFS cache hit for track %s' % track_num)
                return cached
            _log(log_fn, 'VFS cache ignored for track %s (window from another playback position)' % track_num)
    try:
        if plan is None:
            plan = mkv_live.ahead_points(link, track_num)
        if not plan:
            return ''
        if max_cues is None:
            start_cue, max_cues = _sync_window(link, plan, near_playback=near_playback)
        text, stats = mkv_live.extract_ahead(link, track_num, plan=plan,
                                             workers=_sync_vfs_workers(),
                                             max_cues=max_cues, start_cue=start_cue)
        _log(log_fn, 'VFS track %s read: chars=%s, stats=%s' % (track_num, len(text or ''), stats))
        if text and '-->' in text:
            # Only the near-playback window is cached: the middle window used to
            # overwrite it, so the next run hit a mid-film cache and failed.
            if use_cache:
                try:
                    _write_text(cache, text)
                except Exception:
                    pass
            return text
    except Exception as exc:
        _log(log_fn, 'VFS extraction failed: %s' % exc)
    return ''


# ── windowed embedded sync on P2P (TorrServer) HTTP streams ────────
# TorrServer assembles the file from torrent pieces: reading the whole
# subtitle track would pull pieces across the entire file and stall playback.
# Read only the cues near the playback position instead — those pieces are
# already warm in TorrServer's cache, so P2P traffic does not grow.
P2P_SYNC_BACK_MS = 60 * 1000
# Small ahead window: every cue read forces TorrServer to fetch the torrent
# piece holding it, so a wide window (6min) spread downloads across the file
# and starved the player's sequential buffer (repeated buffering). 90s ahead
# stays inside the region TorrServer preloads anyway.
P2P_SYNC_AHEAD_MS = 90 * 1000
P2P_SYNC_MAX_CUES = 40
# Second chance: 40 cues over ~150 s are often too few for the strict
# validation (median residual, start agreement) — the same file synced fine
# from the VFS reference with many more cues. On no_fit retry once with a
# wider window. The retry is one-shot and stays 3 min ahead of playback, so
# TorrServer only fetches pieces the player needs soon anyway.
P2P_RETRY_BACK_MS = 120 * 1000
P2P_RETRY_AHEAD_MS = 180 * 1000
P2P_RETRY_MAX_CUES = 120


def _p2p_playback_ms():
    try:
        return int(max(0.0, float(xbmc.Player().getTime() or 0.0)) * 1000.0)
    except Exception:
        return 0


def _embedded_sync_p2p(path, raw_link, log_fn, abort_fn=None):
    link_http = _http_link(raw_link)
    if not link_http:
        return 'p2p_no_embedded'
    target_text = _read_text(path)
    if not target_text or '-->' not in target_text:
        return 'invalid'
    try:
        mkv = mkv_remote.RemoteMkv(link_http)
        mkv.wait_rate_limit = True
        mkv.load()
        tracks = [{'num': t.get('num'), 'name': t.get('name') or '',
                   'cues': t.get('cue_count') or 0}
                  for t in mkv.text_tracks()]
    except Exception as exc:
        _log(log_fn, 'P2P probe failed: %s' % exc)
        return 'p2p_no_embedded'
    candidates = _pick_tracks(tracks, require_index=False, limit=3)
    if not candidates:
        _log(log_fn, 'P2P: no readable embedded SRT track')
        return 'p2p_no_embedded'
    by_num = {}
    for t in tracks:
        try:
            by_num[int(t.get('num') or 0)] = t
        except Exception:
            pass
    _log(log_fn, 'P2P track order: %s' % ', '.join(
        '%s "%s" (%s cues%s)' % (
            n, (by_num.get(n) or {}).get('name') or '?',
            (by_num.get(n) or {}).get('cues') or '?',
            ', sdh' if _is_sdh_name((by_num.get(n) or {}).get('name')) else '')
        for n in candidates))
    if abort_fn is not None and abort_fn():
        return 'aborted'
    # First the best track with the light window; then the wide window over
    # every candidate track — a lower-ranked embedded track can segment cues
    # far better for the aligner than the top pick.
    attempts = [(candidates[0], P2P_SYNC_BACK_MS, P2P_SYNC_AHEAD_MS,
                 P2P_SYNC_MAX_CUES, '')]
    for track in candidates:
        attempts.append((track, P2P_RETRY_BACK_MS, P2P_RETRY_AHEAD_MS,
                         P2P_RETRY_MAX_CUES, 'retry-wide'))
    result = None
    for track_num, back_ms, ahead_ms, max_cues, tag in attempts:
        if abort_fn is not None and abort_fn():
            return 'aborted'
        now_ms = _p2p_playback_ms()
        window = (max(0, now_ms - back_ms), now_ms + ahead_ms)
        suffix = ' (%s)' % tag if tag else ''
        _notify_playing('Auto Sync: reading subtitle from video...', 2500)
        _log(log_fn, 'P2P track %s: window read %.0f..%.0f ms (max %s cues)%s' % (
            track_num, window[0], window[1], max_cues, suffix))
        try:
            reference_text = mkv.extract_track(track_num, time_window=window,
                                               max_cues=max_cues)
            _log(log_fn, 'P2P track %s read: chars=%s, stats=%s' % (
                track_num, len(reference_text or ''), mkv.last_stats))
        except Exception as exc:
            _log(log_fn, 'P2P track %s window read failed: %s' % (track_num, exc))
            continue
        if abort_fn is not None and abort_fn():
            return 'aborted'
        if not reference_text or '-->' not in reference_text:
            continue
        try:
            result = subtitle_sync.sync_srt(target_text, reference_text,
                                            tolerance_ms=_tolerance_ms(),
                                            abort_fn=abort_fn)
        except Exception as exc:
            _log(log_fn, 'P2P align failed on track %s: %s' % (track_num, exc))
            continue
        _log(log_fn, 'P2P track=%s status=%s scale=%.6f shift=%.0fms score=%.3f cues=%s%s%s' % (
            track_num, result.get('status'), float(result.get('scale', 1.0)),
            float(result.get('shift_ms', 0.0)), float(result.get('score', 0.0)),
            result.get('cues', 0), _variable_log(result), _best_log(result)))
        if result.get('status') in ('synced', 'not_needed', 'aborted'):
            break
    if result is None:
        # every attempt failed before reaching the aligner (read errors)
        return 'p2p_no_embedded'
    if result.get('status') == 'aborted':
        return 'aborted'
    if result.get('status') == 'synced':
        try:
            _write_text(path, result.get('srt') or target_text)
        except Exception as exc:
            _log(log_fn, 'could not write synced subtitle: %s' % exc)
            return 'write_failed'
        _reload_if_same(raw_link, path)
        detail = _summary(result)
        detail_color = _summary(result, color=True)
        _notify_playing('Auto Sync: synced' + (' (%s)' % detail_color if detail_color else ''), 3500)
        _log(log_fn, 'applied P2P track=%s detail=%s' % (track_num, detail))
        return 'synced'
    if result.get('status') == 'not_needed':
        _notify_playing('Auto Sync: timing already matches', 2500)
        return 'not_needed'
    return 'p2p_no_fit'


def _embedded_sync(path, raw_link, log_fn, abort_fn=None):
    if not path or not os.path.exists(path):
        return 'invalid'
    if abort_fn is not None and abort_fn():
        return 'aborted'
    target_text = _read_text(path)
    if not target_text or '-->' not in target_text:
        return 'invalid'
    if not _embedded_enabled():
        return 'no_embedded'

    link_http = _http_link(raw_link)
    vfs_link = '' if link_http else _vfs_link(raw_link)
    if not link_http and not vfs_link:
        _log(log_fn, 'no HTTP or Usenet VFS playing link; skipped')
        return 'no_video_link'
    if link_http and _is_p2p(link_http):
        return _embedded_sync_p2p(path, raw_link, log_fn, abort_fn=abort_fn)

    candidates = []
    track_source = ''
    if link_http:
        if mkv_remote is None:
            return 'unavailable'
        try:
            mkv = mkv_remote.RemoteMkv(link_http)
            mkv.wait_rate_limit = True
            mkv.load()
            tracks = []
            for track in mkv.text_tracks():
                tracks.append({
                    'num': track.get('num'),
                    'name': track.get('name') or '',
                    'cues': track.get('cue_count') or 0,
                })
            candidates = _pick_tracks(tracks, require_index=False)
        except Exception as exc:
            _log(log_fn, 'embedded probe failed: %s' % exc)
            return 'no_embedded'
        track_source = 'http'
    else:
        if mkv_live is None:
            return 'unavailable'
        try:
            info = mkv_live.probe(vfs_link)
            raw_tracks = info.get('tracks') or []
            ahead_ok = _vfs_ahead_enabled()
            candidates = (_pick_tracks(raw_tracks, require_index=True, limit=1)
                          if ahead_ok else [])
            live_candidates = _pick_tracks(raw_tracks, require_index=False, limit=1)
            if not candidates:
                details = '; '.join(
                    '#%s %s cues=%s lines=%s' % (
                        t.get('num'), t.get('name') or '', t.get('cues'), t.get('lines'))
                    for t in raw_tracks
                )
                _log(log_fn, 'no indexed dialogue track; embedded tracks: %s' % (details or 'none'))
                if live_candidates:
                    if not ahead_ok:
                        _log(log_fn, 'Usenet ahead read disabled; using live sync')
                    else:
                        _log(log_fn, 'VFS track %s: no index, using live sync' % live_candidates[0])
                    return 'live_vfs:%d' % live_candidates[0]
                return 'no_embedded'
        except Exception as exc:
            _log(log_fn, 'VFS probe failed: %s' % exc)
            return 'no_embedded'
        track_source = 'vfs'

    if not candidates:
        _log(log_fn, 'no readable embedded dialogue subtitle track')
        return 'no_embedded'

    told_reading = False
    for track_num in candidates:
        if abort_fn is not None and abort_fn():
            return 'aborted'
        if not told_reading:
            told_reading = True
            _notify_playing('Auto Sync: reading subtitle from video...', 2500)
        # VFS: first the window near playback (byte-capped); the middle window
        # only if the article size makes it cheap; otherwise let the live
        # follower collect cues from the articles the player fetches anyway.
        if track_source == 'http':
            passes = [('http', None)]
        else:
            plan = None
            try:
                plan = mkv_live.ahead_points(vfs_link, track_num)
            except Exception as exc:
                _log(log_fn, 'VFS plan failed: %s' % exc)
                plan = None
            if plan:
                start_cue, max_cues = _sync_window(vfs_link, plan, near_playback=True)
                passes = [('near', (plan, start_cue, max_cues))]
                if max_cues >= 250:
                    passes.append(('middle', (plan, None, max_cues)))
                passes.append(('live', None))
            else:
                passes = [('live', None)]
        for label, info in passes:
            if abort_fn is not None and abort_fn():
                return 'aborted'
            if label == 'live':
                _log(log_fn, 'sync window not confident; following the playback live')
                return 'live_vfs:%d' % track_num
            if label == 'http':
                reference_text = _extract_http(link_http, track_num, log_fn)
            else:
                plan_i, start_i, cues_i = info
                reference_text = _extract_vfs(vfs_link, track_num, log_fn, plan=plan_i,
                                              start_cue=start_i, max_cues=cues_i,
                                              use_cache=(label == 'near'))
            if abort_fn is not None and abort_fn():
                return 'aborted'
            if not reference_text or '-->' not in reference_text:
                continue
            try:
                result = subtitle_sync.sync_srt(
                    target_text, reference_text, tolerance_ms=_tolerance_ms(),
                    abort_fn=abort_fn)
            except Exception as exc:
                _log(log_fn, 'align failed on track %s: %s' % (track_num, exc))
                continue
            _log(log_fn, 'track=%s status=%s scale=%.6f shift=%.0fms score=%.3f cues=%s%s%s' % (
                track_num, result.get('status'), float(result.get('scale', 1.0)),
                float(result.get('shift_ms', 0.0)), float(result.get('score', 0.0)),
                result.get('cues', 0), _variable_log(result), _best_log(result)))
            if result.get('status') == 'aborted':
                return 'aborted'
            if result.get('status') == 'synced':
                try:
                    _write_text(path, result.get('srt') or target_text)
                except Exception as exc:
                    _log(log_fn, 'could not write synced subtitle: %s' % exc)
                    return 'write_failed'
                _reload_if_same(raw_link, path)
                detail = _summary(result)
                detail_color = _summary(result, color=True)
                _notify_playing('Auto Sync: synced' + (' (%s)' % detail_color if detail_color else ''), 3500)
                _log(log_fn, 'applied track=%s detail=%s' % (track_num, detail))
                return 'synced'
            if result.get('status') == 'not_needed':
                _notify_playing('Auto Sync: timing already matches', 2500)
                return 'not_needed'
            if track_source == 'vfs' and label == 'near' and len(passes) > 1:
                _log(log_fn, 'no confident match near playback; next step: %s' % passes[1][0])
        if track_source == 'vfs':
            break
    if abort_fn is not None and abort_fn():
        return 'aborted'
    _notify_playing('Auto Sync: no confident match. Original timing kept.', 3500)
    return 'no_fit'


# ── live sync for unindexed Usenet VFS tracks ──────────────────────
def _live_vfs_worker(track_num, playing_link, path, log_fn):
    if subtitle_sync is None or mkv_live is None:
        return 'live_unavailable'
    link = _vfs_link(playing_link)
    if not link:
        return 'live_unavailable'
    target_text = _read_text(path)
    if not target_text or '-->' not in target_text:
        return 'invalid'

    player = xbmc.Player()
    token = ''
    try:
        token = mkv_live.link_token(link)
    except Exception:
        token = ''
    plan = mkv_live.plan_info(token)
    pos_state = {'last': None}

    def _still_playing():
        try:
            cur = ''
            try:
                cur = str(player.getPlayingFile() or '')
            except Exception:
                cur = ''
            if token and cur:
                # Same VFS link is playing (even if isPlaying() blips during a
                # subtitle switch): alive.
                return token in cur
            if not player.isPlaying():
                return False
            if token:
                return False
            return True
        except Exception:
            return False

    def _sync_abort():
        # sync_srt/subtitle_sync abort_fn contract: True = give up now.
        return not _still_playing()

    def limit_fn():
        # Stop reading ahead as soon as the player stops: otherwise the side
        # reader keeps fetching articles after stop and holds the VFS stream
        # open (network busy for 1-2 minutes, slowing the stop-time mark).
        if not _still_playing():
            return 0
        pos = mkv_live.read_position(token) if token else None
        if pos is not None:
            pos_state['last'] = pos
        pos = pos_state['last']
        if pos is None:
            try:
                t = float(player.getTime() or 0)
                total = float(player.getTotalTime() or 0)
                if total > 1 and plan.get('length'):
                    pos = int(plan['length'] * (t / total))
            except Exception:
                pos = None
        if pos is None:
            return None
        prefetch = plan.get('prefetch') or (64 * 1024 * 1024)
        return int(pos) + max(2 * 1024 * 1024, prefetch - 8 * 1024 * 1024)

    def player_time_fn():
        try:
            return float(player.getTime() or 0)
        except Exception:
            return 0.0

    def total_time_fn():
        try:
            return float(player.getTotalTime() or 0)
        except Exception:
            return 0.0

    cache_file = _embedded_vfs_json_cache_path(link, track_num)
    if not _still_playing():
        # Playback already stopped: do not open the side reader at all.
        return 'aborted'
    follower = mkv_live.Follower(link, track_num, plan=plan, limit_fn=limit_fn,
                                 player_time_fn=player_time_fn, total_time_fn=total_time_fn,
                                 cache_file=cache_file)
    try:
        seeded = follower.load_cache()
    except Exception:
        seeded = 0
    if seeded:
        follower.changed = True
    started_at = time.time()

    try:
        now_play = player_time_fn()
        total = total_time_fn()
        length = plan.get('length') or 0
        cache_bytes = plan.get('cache') or (128 * 1024 * 1024)
        bytes_per_sec = (length / total) if (total > 1 and length > 0) else (0.9 * 1024 * 1024)
        lookback_bytes = max(0.0, min(cache_bytes * 0.3, 32 * 1024 * 1024) - 16 * 1024 * 1024)
        lookback_sec = lookback_bytes / max(1.0, bytes_per_sec)
        start_sec = max(0.0, now_play - lookback_sec)
    except Exception:
        start_sec = 0.0

    published_srt = ''
    published_any = False
    applied_result = None
    status = 'live_no_fit'
    first_fit_toast = False
    last_attempt = 0.0
    last_attempt_cues = 0
    last_attempt_span = 0
    last_save = time.time()
    step_error_logged = False
    target_end = 0
    try:
        parsed_target = subtitle_sync.parse_srt(target_text)
        if parsed_target:
            target_end = parsed_target[-1]['end']
    except Exception:
        pass

    def write_active(text, activate=True):
        _write_text(path, text)
        if activate and _same_playing(playing_link):
            try:
                if token:
                    cur = str(player.getPlayingFile() or '')
                    if token in cur:
                        player.setSubtitles(path)
                else:
                    player.setSubtitles(path)
            except Exception:
                pass

    def publish(text, activate=True):
        nonlocal published_any, published_srt
        if published_srt == text and published_any:
            return
        write_active(text, activate=activate)
        published_any = True
        published_srt = text

    def should_update(new_result):
        if applied_result is None:
            return True
        if new_result.get('variable') or applied_result.get('variable'):
            return True
        try:
            old_scale = float(applied_result.get('scale') or 1.0)
            old_shift = float(applied_result.get('shift_ms') or 0.0)
            new_scale = float(new_result.get('scale') or 1.0)
            new_shift = float(new_result.get('shift_ms') or 0.0)
            start_diff = abs(new_shift - old_shift)
            end_diff = abs((new_scale - old_scale) * target_end + (new_shift - old_shift))
            threshold = max(150.0, float(_tolerance_ms()))
            return max(start_diff, end_diff) >= threshold
        except Exception:
            return True

    def apply_result(result, ref_cues, ref_span, final=False):
        nonlocal applied_result, status, first_fit_toast
        state = result.get('status')
        _log(log_fn, 'live track=%s ref_cues=%s ref_span=%ds status=%s scale=%.6f '
                     'shift=%.0fms score=%.3f margin=%.3f part_ref=%s%s%s' % (
                         track_num, ref_cues, int(ref_span / 1000), state,
                         float(result.get('scale', 1.0)), float(result.get('shift_ms', 0.0)),
                         float(result.get('score', 0.0)), float(result.get('margin', 0.0)),
                         result.get('partial_reference'), _variable_log(result), _best_log(result)))
        if state == 'synced':
            if not should_update(result):
                return
            applied_result = result
            status = 'live_synced'
            publish(result.get('srt') or target_text, activate=True)
            detail = _summary(result)
            detail_color = _summary(result, color=True)
            if not first_fit_toast:
                first_fit_toast = True
                _notify('Auto Sync: live synced' + (' (%s)' % detail_color if detail_color else ''), 3500)
            _log(log_fn, 'live applied track=%s detail=%s final=%s' % (track_num, detail, final))
        elif state == 'not_needed':
            if status == 'live_no_fit':
                status = 'live_not_needed'

    completed = False
    try:
        follower.open(start_sec)
        _log(log_fn, 'live track %s: following from %.0fs (cached blocks=%s, prefetch=%dMB)' % (
            track_num, start_sec, seeded, int((plan.get('prefetch') or 0) / 1048576)))
        while True:
            if not _still_playing():
                break
            play_t = player_time_fn()
            margin_sec = 15.0
            try:
                total = total_time_fn()
                length = plan.get('length') or 0
                if total > 1 and length > 0:
                    margin_sec = max(5.0, ((plan.get('prefetch') or 0) * 0.6) / max(1.0, length / total))
            except Exception:
                pass
            try:
                follower.check_seek(play_t, margin_sec)
            except Exception:
                pass
            try:
                follower.step()
            except Exception as exc:
                if not step_error_logged:
                    step_error_logged = True
                    _log(log_fn, 'live track %s: read problem, retrying (%s)' % (track_num, exc))
                time.sleep(0.3)
                continue
            if not _still_playing():
                break
            now = time.time()
            if follower.changed:
                ref_srt = follower.srt()
                ref_cues = follower.block_count()
                ref_span = 0
                if ref_srt:
                    try:
                        ref_parsed = subtitle_sync.parse_srt(ref_srt)
                        ref_cues = len(ref_parsed)
                        if ref_parsed:
                            ref_span = ref_parsed[-1]['end'] - ref_parsed[0]['start']
                    except Exception:
                        pass
                ready = (ref_srt and ref_cues >= subtitle_sync.PARTIAL_REF_MIN_CUES
                         and ref_span >= subtitle_sync.PARTIAL_REF_MIN_SPAN_MS)
                # Re-align only when the reference grew noticeably: a full-film
                # reference costs seconds on a Mi Box, and re-running it every
                # 6 cues starved the UI (list Back / stop mark) during playback.
                _step_cues = max(12, int(last_attempt_cues * 0.08)) if last_attempt else 0
                due = (last_attempt == 0.0 or
                       (now - last_attempt >= 8.0 and
                        (ref_cues >= last_attempt_cues + _step_cues or
                         ref_span >= last_attempt_span + 15000)))
                if ready and due:
                    last_attempt = now
                    last_attempt_cues = ref_cues
                    last_attempt_span = ref_span
                    try:
                        # abort_fn: at stop the alignment gives up at the next
                        # check, the worker closes the side reader and the VFS
                        # stream can close at once (no stream held open ~20s).
                        result = subtitle_sync.sync_srt(
                            target_text, ref_srt, tolerance_ms=_tolerance_ms(),
                            abort_fn=_sync_abort)
                    except Exception as exc:
                        _log(log_fn, 'live align error: %s' % exc)
                        result = None
                    if result is not None:
                        apply_result(result, ref_cues, ref_span, final=False)
                    follower.changed = False
            if follower.done:
                completed = True
                break
            if follower.new_blocks and now - last_save >= 10.0:
                follower.save_cache()
                last_save = now
            time.sleep(0.25)
    except Exception as exc:
        _log(log_fn, 'live worker failed: %s' % exc)
    finally:
        try:
            ref_srt = follower.srt()
            if ref_srt:
                ref_parsed = subtitle_sync.parse_srt(ref_srt)
                ref_cues = len(ref_parsed)
                ref_span = (ref_parsed[-1]['end'] - ref_parsed[0]['start']) if ref_parsed else 0
                if (ref_cues >= subtitle_sync.PARTIAL_REF_MIN_CUES and
                        ref_span >= subtitle_sync.PARTIAL_REF_MIN_SPAN_MS and
                        (last_attempt == 0.0 or ref_cues > last_attempt_cues)):
                    # Same reference as the last attempt: nothing new to align,
                    # skip the expensive full sync (it ran after stop and held
                    # the stream open for another minute).
                    result = subtitle_sync.sync_srt(
                        target_text, ref_srt, tolerance_ms=_tolerance_ms(),
                        abort_fn=_sync_abort)
                    apply_result(result, ref_cues, ref_span, final=True)
        except Exception as exc:
            _log(log_fn, 'live final align error: %s' % exc)
        try:
            follower.save_cache()
        except Exception:
            pass
        try:
            follower.close()
        except Exception:
            pass
        count = follower.block_count()
        _log(log_fn, 'live track %s stopped: status=%s blocks=%s, completed=%s, elapsed=%.1fs' % (
            track_num, status, count, completed, round(time.time() - started_at, 1)))
        if status == 'live_no_fit' and not first_fit_toast and _still_playing():
            _notify('Auto Sync: no confident match. Original timing kept.', 3500)
    return status


# ── public entry point ─────────────────────────────────────────────
def _run_sync(path, raw_link, log_fn):
    status = 'error'

    def _alive():
        # grace: a brief "not playing" blip (subtitle stream switch) must not
        # abort an alignment that is already running.
        return _playback_alive(raw_link, grace=True)

    def _abort():
        # abort_fn contract (embedded/cross/sync): True = give up now.
        return not _alive()

    try:
        if not _enabled():
            status = 'disabled'
        elif not _playback_alive(raw_link):
            # The player was stopped before the background sync began: no
            # download, no sync, no toast for a video that is not on screen.
            _log(log_fn, 'playback already stopped; auto sync skipped')
            status = 'stopped'
        else:
            _log(log_fn, 'start link=%s' % str(raw_link or '').split('?', 1)[0])
            status = _embedded_sync(path, raw_link, log_fn, abort_fn=_abort)
            if status == 'aborted' or (status not in ('synced', 'not_needed') and _abort()):
                status = 'aborted'
            elif status.startswith('live_vfs:'):
                try:
                    track_num = int(status.split(':', 1)[1])
                except Exception:
                    track_num = 0
                status = _live_vfs_worker(track_num, raw_link, path, log_fn)
            elif status in ('no_embedded', 'no_video_link', 'p2p_skipped',
                            'p2p_no_embedded', 'p2p_no_fit', 'disabled_vfs',
                            'no_fit'):
                if _alt_mode() != 'off':
                    status = _cross_srt(path, raw_link, 'ro', log_fn, abort_fn=_abort)
    except Exception as exc:
        _log(log_fn, 'background error: %s' % exc)
    _log(log_fn, 'background result=%s' % status)
    return status


def start_worker(path, raw_link, log_fn):
    """Start auto sync in a non-daemon thread (keeps the addon process alive)."""
    if subtitle_sync is None or not _enabled():
        return False
    if not path:
        return False
    if not _playback_alive(raw_link):
        _log(log_fn, 'start skipped (playback stopped)')
        return False
    try:
        thread = threading.Thread(target=_run_sync, args=(path, raw_link, log_fn),
                                  name='SubsroAutoSync')
        thread.daemon = False
        thread.start()
        return True
    except Exception as exc:
        _log(log_fn, 'could not start worker: %s' % exc)
        return False
