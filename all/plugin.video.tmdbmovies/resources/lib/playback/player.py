import os
import re
import sys
import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs
import threading
import time
import urllib.parse
from urllib.parse import urlparse
import json
from resources.lib.core.config import get_headers, BASE_URL, API_KEY, IMG_BASE, ADDON, kodi_abort_requested, lazy_requests as requests
from resources.lib.core.utils import log, get_json, extract_details, get_language, clean_text
from resources.lib.playback.scraper import get_external_ids, get_stream_data, filter_streams_for_display, _extract_release_group, _stream_source_kind, _fake_stream_reason
from resources.lib.providers import trakt_sync
from resources.lib.core.cache import MainCache

# daemon guard: nothing we start may hold Kodi open at exit (AGENTS.md pattern)
try:
    from resources.lib.core.daemon_guard import install as _install_daemon_guard
    _install_daemon_guard()
except Exception:
    pass


_VOE_DOMAINS = None
_VOE_CANON = {'voe.sx'}


def _voe_domains_from_source():
    # Citim lista 'domains' din voesx.py fara sa importam resolveurl
    # (importul resolveurl incarca toate pluginurile, ~1s).
    import ast
    for base in list(sys.path):
        if not base:
            continue
        path = os.path.join(base, 'resolveurl', 'plugins', 'voesx.py')
        if not os.path.isfile(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as fh:
                tree = ast.parse(fh.read())
        except Exception:
            return set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == 'domains':
                        try:
                            vals = ast.literal_eval(node.value)
                        except Exception:
                            return set()
                        return {str(d).lower().strip() for d in (vals or []) if d}
        return set()
    return set()


def _voe_domains():
    global _VOE_DOMAINS
    if _VOE_DOMAINS is not None:
        return _VOE_DOMAINS
    doms = _voe_domains_from_source()
    if not doms:
        try:
            from resolveurl.plugins.voesx import VoeResolver
            doms = {str(d).lower().strip() for d in (VoeResolver.domains or []) if d}
        except Exception as e:
            log(f"[PLAYER] lista de domenii VOE din ResolveURL indisponibila ({e}); "
                f"folosesc doar domeniile canonice")
    _VOE_DOMAINS = doms
    return _VOE_DOMAINS


_RESOLVEURL = None
_RESOLVEURL_DONE = False


def _get_resolveurl():
    # Importul resolveurl incarca toate pluginurile (~1s): doar la nevoie.
    global _RESOLVEURL, _RESOLVEURL_DONE
    if not _RESOLVEURL_DONE:
        _RESOLVEURL_DONE = True
        try:
            import resolveurl as _ru
            _RESOLVEURL = _ru
        except Exception:
            _RESOLVEURL = None
    return _RESOLVEURL


def _is_voe_url(url):
    try:
        host = (urlparse(url).netloc or '').lower()
    except Exception:
        host = url.lower().split('/')[0].split('?')[0]
    if not host:
        return False
    bare = host.split('@')[-1].split(':')[0]
    if 'voe' in bare:
        return True
    if bare in _VOE_CANON:
        return True
    return any(d in bare for d in _voe_domains())


_DIRECT_PLAY = {'on': False}


def _current_handle():
    """Get the current Kodi plugin handle dynamically (avoids stale HANDLE from config)."""
    if _DIRECT_PLAY['on']:
        return -1
    try:
        return int(sys.argv[1])
    except Exception:
        return -1


# Sub aceasta durata (secunde) un video e tratat ca sample/DUMMY: nu se marcheaza ca vazut.
MIN_REAL_VIDEO_SECONDS = 300


def _duration_seconds(tmdb_id, c_type):
    """Durata in secunde (filme: runtime, seriale: episode_run_time)."""
    duration_secs = 0
    try:
        if c_type == 'movie':
            url = f"{BASE_URL}/movie/{tmdb_id}?api_key={API_KEY}&language=en-US"
            data = get_json(url)
            runtime = data.get('runtime') if data else 0
            if runtime:
                duration_secs = int(runtime) * 60
        else:
            url = f"{BASE_URL}/tv/{tmdb_id}?api_key={API_KEY}&language=en-US"
            data = get_json(url)
            if data:
                runtimes = data.get('episode_run_time', [])
                if runtimes and runtimes[0]:
                    duration_secs = int(runtimes[0]) * 60
                else:
                    duration_secs = 2700
    except Exception:
        pass
    if duration_secs <= 0:
        duration_secs = 7200
    return duration_secs


def _resume_seconds(progress_value, tmdb_id, c_type):
    """Pozitia de resume (secunde) din valoarea stocata local.

    >= 1000000 -> timp exact (secunde); 0-90 -> procent din durata.
    """
    try:
        if progress_value >= 1000000:
            return int(progress_value - 1000000)
        if 0 < progress_value < 90:
            return int((progress_value / 100.0) * _duration_seconds(tmdb_id, c_type))
    except Exception:
        pass
    return 0


RESUME_EARLY_DEFAULT = 15


def _resume_early_seconds():
    """Cate secunde se scad din pozitia salvata la pornire (0 = dezactivat)."""
    try:
        if ADDON.getSetting('resume_start_early') == 'false':
            return 0
    except Exception:
        return 0
    try:
        seconds = int(float(ADDON.getSetting('resume_start_early_seconds') or RESUME_EARLY_DEFAULT))
    except Exception:
        seconds = RESUME_EARLY_DEFAULT
    return max(0, min(seconds, 120))


def _resume_start_position(saved_pos):
    """Pozitia efectiva de pornire: pozitia salvata minus secundele setate (nu sub 0)."""
    try:
        saved_pos = int(saved_pos or 0)
    except Exception:
        return 0
    if saved_pos <= 0:
        return 0
    early = _resume_early_seconds()
    if early <= 0:
        return saved_pos
    return max(0, saved_pos - early)


def _seek_to_resume(player, target_pos):
    """Seek dupa ce redarea a pornit, cu re-verificare (pozitionarea se stabileste)."""
    for _ in range(30):
        if player.isPlaying():
            break
        xbmc.sleep(500)
    else:
        log("[RESUME] player-ul nu a pornit in 15s, abandon")
        return
    for _ in range(120):
        if not player.isPlaying():
            return
        try:
            if float(player.getTime() or 0) > 0:
                break
        except Exception:
            pass
        xbmc.sleep(500)
    else:
        log("[RESUME] redarea nu a pornit in 60s, abandon")
        return
    try:
        current_pos = player.getTime()
        log("[RESUME] current=%s, target=%s" % (current_pos, target_pos))
        # Toleranta mica: cu "start earlier" playerul poate porni deja la pozitia
        # salvata (ex. resume nativ), iar seek-ul inapoi cu 15s tot trebuie facut.
        if abs(current_pos - target_pos) < 5:
            log("[RESUME] deja la pozitia tinta, fara seek")
            return
        player.seekTime(target_pos)
        log("[RESUME] seekTime executat")
    except Exception as e:
        log("[RESUME] eroare do_resume: %s" % e)
        return
    for _ in range(20):
        xbmc.sleep(500)
        if not player.isPlaying():
            return
        try:
            new_pos = player.getTime()
        except Exception:
            continue
        if abs(new_pos - target_pos) < 60:
            log("[RESUME] seek confirmat: new_pos=%s" % new_pos)
            return
    try:
        new_pos = player.getTime()
    except Exception:
        new_pos = 0
    log("[RESUME] seek inca in curs dupa 10s: new_pos=%s, target=%s" % (new_pos, target_pos))


def _kodi_resume_bookmark_exists(tmdb_id, c_type, season=None, episode=None):
    """Verifica daca baza video Kodi are bookmark de resume pentru acest episod/film.
    Kodi salveaza bookmark-urile keyed by plugin URL (original_listitem_url), deci un
    bookmark existent = dialogul NATIV de resume a aparut la click in ferestrele video
    (GUIWindowVideoBase::OnSelect -> OnResumeItem -> GetResumeString). La orice eroare
    returneaza False -> dialogul nostru ramane fallback (mai bine intrebam decat sa
    presupunem ca s-a raspuns deja)."""
    try:
        import glob
        import os
        import sqlite3
        c_type = 'tv' if c_type in ('tv', 'episode') else 'movie'
        db_dir = xbmcvfs.translatePath('special://userdata/Database/')
        dbs = glob.glob(os.path.join(db_dir, 'MyVideos*.db'))
        if not dbs:
            return False
        db_path = max(dbs, key=os.path.getmtime)
        conn = sqlite3.connect(db_path, timeout=2)
        cur = conn.cursor()
        params = ['%mode=sources%', f'%tmdb_id={tmdb_id}%', f'%type={c_type}%']
        query = ("SELECT 1 FROM bookmark b JOIN files f ON b.idFile=f.idFile "
                 "WHERE b.type=1 AND f.strFilename LIKE ? AND f.strFilename LIKE ? AND f.strFilename LIKE ?")
        if c_type == 'tv' and season is not None and episode is not None:
            params += [f'%season={season}%', f'%episode={episode}%']
            query += " AND f.strFilename LIKE ? AND f.strFilename LIKE ?"
        query += " LIMIT 1"
        cur.execute(query, params)
        found = cur.fetchone() is not None
        conn.close()
        log(f"[RESUME] Bookmark check (db={os.path.basename(db_path)}): {found}")
        return found
    except Exception as e:
        log(f"[RESUME] Bookmark check error: {e}")
        return False
# run_wyzie_service se importa local la folosire (subtitle.* importa requests).
# resolveurl se incarca lazy (vezi _get_resolveurl): importul sau incarca toate pluginurile.

_IS_ANDROID = xbmc.getCondVisibility('System.Platform.Android')
import pprint
from resources.lib.core.log_safe import clean as _log_clean

LANG = get_language()

ADDON_PATH = ADDON.getAddonInfo('path')
TMDbmovies_ICON = os.path.join(ADDON_PATH, 'icon.png')

# Player configuration.
PLAYER_CHECK_TIMEOUT = 10  # Secunde pentru verificare sursa (mareste daca surse mari)
PLAYER_AUDIO_CHECK_ONLY_SD = True  # True = verifica audio-only doar pe SD/720p, False = verifica toate
# Post-stop budget: waits share it, they do not add up (Kodi waits on threads).
NEXT_PREP_FILE = 'next_prep.json'
NEXT_PREP_PROP = 'tmdbmovies.next_prep'
NEXT_PREP_MAX_AGE = 6 * 3600
POST_STOP_BUDGET = 6.0
POST_STOP_WAIT = 2.5      # plafon pentru o singura asteptare (prebuild, modal, varianta)
# PLAYER_KEEP_DUPLICATES toggle (kept/dropped duplicates).
_active_player = None

# A slow preparation must not start playback after the user picked another source.
_play_attempt = 0
_play_attempt_lock = threading.Lock()
_PLAY_ATTEMPT_PROPERTY = 'tmdbmovies.play_attempt'


def _read_play_token():
    try:
        stored = (xbmcgui.Window(10000).getProperty(_PLAY_ATTEMPT_PROPERTY) or '').strip()
        return int(stored) if stored else 0
    except Exception:
        return 0


def begin_play_attempt():
    """A token every process shares, so an older prepare cannot start over a newer one.

    The number is taken from the window property, not from a local counter: the
    service and the short-lived plugin windows are separate processes and each
    used to count from 1, so both believed they were current.
    """
    global _play_attempt
    with _play_attempt_lock:
        attempt = max(_play_attempt + 1, _read_play_token() + 1, time.time_ns())
        _play_attempt = attempt
    try:
        xbmcgui.Window(10000).setProperty(_PLAY_ATTEMPT_PROPERTY, str(attempt))
    except Exception:
        pass
    return attempt


def invalidate_play_attempts():
    """Any preparation still running is stale: the source list was left."""
    begin_play_attempt()


def _play_attempt_is_current(attempt):
    stored = _read_play_token()
    if stored:
        return attempt == stored
    with _play_attempt_lock:
        return attempt == _play_attempt


def _record_usenet_outcome(indexer_name, ok):
    try:
        from resources.lib.usenet import stats as usenet_stats
        usenet_stats.indexer(indexer_name, **({'ok': 1} if ok else {'bad': 1}))
    except Exception:
        pass


def _show_usenet_failover(reason):
    try:
        text = str(reason or '').replace('\n', ' ').strip()
        low = text.lower()
        if 'gone' in low or 'missing' in low or 'not enough' in low:
            text = 'Articles missing on your providers. Trying next source...'
        elif text:
            text = 'Usenet: %s. Trying next source...' % text[:80]
        else:
            text = 'Usenet source failed. Trying next source...'
        xbmcgui.Dialog().notification(
            "[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]",
            "[B][COLOR FFCCCCFF]%s[/COLOR][/B]" % text, TMDbmovies_ICON, 3500)
    except Exception:
        pass


# Globals for reopening sources window on P2P cancel
_saved_window_items = None
_saved_meta_dict = None
_saved_filtered_streams = None

# AIO/Stremio provider IDs for type grouping
_AIO_STREMIO_IDS = {'aiostreams', 'torrentio', 'mediafusion', 'comet', 'meteor', 'torz', 'usenet', 'easynewspp', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5'}


def _provider_ready(pid):
    if pid != 'easynews_direct':
        return True
    try:
        if ((ADDON.getSetting('easynews_direct_user') or '').strip()
                and ADDON.getSetting('easynews_direct_pass')):
            return True
    except Exception:
        pass
    try:
        from resources.lib.api import easynews_direct
        return easynews_direct.configured()
    except Exception:
        return False


# Source classification (HTTP/AIO/Stremio/P2P).
def classify_stream_source(stream):
    """Returneaza categoria sursei: 'p2p' (p2p_*), 'aio' (aiostreams + Usenet NZB),
    'stremio' (torrentio/mediafusion/comet/meteor/usenet/custom1-5) sau 'http'."""
    pid = str(stream.get('provider_id', ''))
    if pid.startswith('p2p_'):
        return 'p2p'
    if pid in ('aiostreams', 'usenet_nzb', 'easynews_direct'):
        return 'aio'
    if pid in _AIO_STREMIO_IDS:
        return 'stremio'
    return 'http'


def _is_usenet_stream(stream):
    """Usenet e sortat cu AIO, dar la redare are ramura lui (prepare_stream)."""
    return bool(stream.get('usenet')) or str(stream.get('provider_id', '')) == 'usenet_nzb'


def _usenet_dedup_key(stream):
    title = stream.get('name') or ''
    if not title:
        return None
    from resources.lib.usenet.nzb import release_key
    try:
        size = int((stream.get('usenet') or {}).get('size') or 0)
    except (TypeError, ValueError):
        size = 0
    return (release_key(title), size // (100 * 1024 * 1024) if size else 0)


def _is_instant_source(s):
    """True = sursa porneste fara descarcare in debrid (instant sau deja in cache).

    Folosit de auto-play si de binge ca sa nu aleaga un torrent necached, care
    ar necesita mai intai transferul lui in debrid ("downloading into debrid").
    HTTP si P2P nu sunt atinse aici; P2P este eliminat separat de ierarhia din
    _autoplay_tier (nu intra in autoplay deloc).
    """
    if classify_stream_source(s) not in ('aio', 'stremio'):
        return True
    if s.get('usenet'):
        # An NZB starts immediately: our engine reads the articles itself.
        return True
    info = s.get('info') or {}
    if info.get('is_cached') or info.get('is_cloud'):
        return True
    prov = ('%s %s %s' % (s.get('source_provider', ''), s.get('provider_id', ''),
                          info.get('debrid_service', ''))).lower()
    return 'usenet' in prov or 'easynews' in prov


def _split_instant(streams):
    """(eligibile, amanate) fara sa modifice lista primita."""
    ok = []
    later = []
    for s in streams:
        try:
            (ok if _is_instant_source(s) else later).append(s)
        except Exception:
            ok.append(s)
    return ok, later


# Autoplay tiers: usenet direct, then debrid services, then http (no P2P).
_AUTOPLAY_TIERS = ('usenet', 'debrid', 'http')


def _autoplay_tier(s):
    """0..2 conform ierarhiei de mai sus, sau None daca sursa nu intra in autoplay."""
    cat = classify_stream_source(s)
    if cat == 'p2p':
        return None
    if cat == 'http':
        return _AUTOPLAY_TIERS.index('http')

    info = s.get('info') or {}
    debrid = str(info.get('debrid_service', '')).lower()
    addon = str(info.get('addon', '')).lower()
    src_prov = str(s.get('source_provider', '')).lower()
    pid = str(s.get('provider_id', '')).lower()

    # EasyNews web (same rule as the play path).
    if 'easynews' in addon or 'easynews' in debrid or 'easynews' in s.get('url', '').lower():
        return _AUTOPLAY_TIERS.index('debrid')

    # Usenet direct: dedicated provider or usenet manifest in a custom slot.
    if (pid in ('usenet', 'usenet_nzb') or 'usenet' in addon or 'usenet' in src_prov
            or bool(s.get('usenet'))):
        return _AUTOPLAY_TIERS.index('usenet')

    for srv in ('premiumize', 'torbox', 'realdebrid', 'offcloud', 'alldebrid'):
        if srv in debrid:
            return _AUTOPLAY_TIERS.index('debrid')
    return _AUTOPLAY_TIERS.index('http')


def _autoplay_pool(streams):
    """([(nume_tier, surse), ...] in ordine prioritara, nr amanate).

    Trec mai intai prin regula C1 (necached debrid = amanat) si elimina P2P
    (nu porneste instant). Tier-urile goale sunt scoase, deci apelatorul itereaza
    doar peste tier-uri cu surse. In interiorul unui tier sursele raman in
    ordinea primita - departajarea o face sortarea existenta a apelatorului
    (sort_streams_for_autoplay / find_best_stream_index).
    """
    eligible, deferred = _split_instant(streams)
    groups = [[] for _ in _AUTOPLAY_TIERS]
    for s in eligible:
        try:
            tier = _autoplay_tier(s)
        except Exception:
            tier = None
        if tier is not None:
            groups[tier].append(s)
    return [(_AUTOPLAY_TIERS[i], g) for i, g in enumerate(groups) if g], len(deferred)


# Binge remembers the manual pick; similarity orders, not tiers.
_PRIVATE_P2P = ('p2p_filelist', 'p2p_speedapp', 'p2p_seedpool')
_HDR_OK = {'sdr': ('sdr',), 'hdr': ('hdr', 'hybrid'),
           'dv': ('hdr', 'hybrid', 'dv'), 'hybrid': ('hdr', 'hybrid', 'dv')}
_SECRET_QS = ('passkey', 'authkey', 'rsskey', 'apikey', 'token',
              'secret', 'auth', 'passwd', 'password', 'key')


def _hdr_class(tags):
    has_dv = any(t in tags for t in ('DV', 'DOVI'))
    has_hdr = any(t in tags for t in ('HDR', 'HDR10', 'HDR10+', 'HLG'))
    if has_dv:
        return 'hybrid' if has_hdr else 'dv'
    return 'hdr' if has_hdr else 'sdr'


def _magnet_hash(url):
    m = re.search(r'xt=urn:btih:([0-9a-fA-F]{40})', str(url or ''))
    return m.group(1).lower() if m else ''


def _url_key(url):
    """URL fara parametrii secreti (passkey ajunge in log prin URL-ul de plugin)."""
    u = str(url or '')
    if '?' not in u:
        return u
    base, qs = u.split('?', 1)
    keep = [p for p in qs.split('&') if p
            and not any(s in p.split('=', 1)[0].lower() for s in _SECRET_QS)]
    return base + ('?' + '&'.join(keep) if keep else '')


def _pack_title_key(s):
    raw = s.get('title') or s.get('name') or ''
    t = re.sub(r'[sS]\d{1,2}[eE]\d{1,3}', ' ', str(raw))
    return re.sub(r'[^a-z0-9]+', ' ', t.lower()).strip()


def _pack_exact_key(s, url):
    """Cheie exacta de pack: btih la magnet, hash al linkului privat la rest."""
    h = _magnet_hash(url)
    if h:
        return h
    if str(s.get('provider_id', '')).lower() in _PRIVATE_P2P:
        uk = _url_key(url)
        if uk.startswith('http'):
            import hashlib
            return hashlib.sha1(uk.encode('utf-8', 'replace')).hexdigest()[:16]
    return ''


def _stream_ctx(s):
    ex = extract_stream_info(s)
    info = s.get('info') or {}
    return {'cat': classify_stream_source(s),
            'pid': str(s.get('provider_id', '')).lower(),
            'hdr': _hdr_class(ex.get('tags', [])),
            'exact': _pack_exact_key(s, s.get('url', '')),
            'title': _pack_title_key(s),
            'free': bool(info.get('freeleech')),
            'server': str(ex.get('server') or ''),
            'debrid': str(info.get('debrid_service', '')).lower()}


def _pack_match(p_exact, p_title, c_exact, c_title):
    if p_exact and c_exact:
        if p_exact == c_exact:
            return True
    if not p_title or not c_title:
        return False
    short, long = (p_title, c_title) if len(p_title) <= len(c_title) else (c_title, p_title)
    return len(short) >= 12 and len(short) >= 0.6 * len(long) and short in long


def _binge_pool(streams):
    """([(idx, stream), ...] eligibile, nr amanate). Fara ierarhia de debrid."""
    ok, deferred = _split_instant(streams)
    keep = {id(s) for s in ok}
    return [(i, s) for i, s in enumerate(streams) if id(s) in keep], len(deferred)


def _binge_lanes(cands, prev):
    """Trepte de relaxare; prima nevida castiga. cands = [(idx, stream, ctx)]."""
    hdr_ok = _HDR_OK.get(prev.get('hdr') or 'sdr', ('sdr',))
    strict = [c for c in cands if c[2]['hdr'] in hdr_ok]
    need_free = bool(prev.get('free')) and prev.get('pid') in _PRIVATE_P2P
    p_exact, p_title = prev.get('hash') or '', prev.get('pack') or ''

    def _free(c):
        return (not need_free) or c[2]['free']

    def _pack(c):
        return _pack_match(p_exact, p_title, c[2]['exact'], c[2]['title'])

    def _srv(c):
        return bool(prev.get('server')) and c[2]['server'] == prev.get('server')

    l_pack = [c for c in strict if _free(c) and _pack(c)]
    l_pid = [c for c in strict if _free(c) and c[2]['pid'] == prev.get('pid')]
    l_cat = [c for c in strict if _free(c) and c[2]['cat'] == prev.get('cat')]
    l_cat_r = [c for c in strict if c[2]['cat'] == prev.get('cat')]
    return [('pack+host', [c for c in l_pack if _srv(c)]),
            ('pack', l_pack),
            ('pid+pack', [c for c in l_pid if _pack(c)]),
            ('pid', l_pid),
            ('cat', l_cat),
            ('cat+', l_cat_r),
            ('instant', cands)]


# Tier table per Source Priority option (first = highest score).
_SORT_TIERS = {
    1: ['aio_orig', 'stremio', 'http', 'p2p'],
    2: ['aio_orig', 'stremio', 'p2p', 'http'],
    3: ['aio_c', 'stremio_c', 'http', 'aio_u', 'stremio_u', 'p2p'],
    4: ['aio_stremio_c', 'p2p', 'http', 'aio_stremio_u'],
    5: ['aio_stremio_c', 'http', 'aio_stremio_u', 'p2p'],
    6: ['stremio_c', 'aio_c', 'http', 'aio_stremio_u', 'p2p'],
    7: ['http', 'aio_stremio_c', 'p2p', 'aio_stremio_u'],
    8: ['http', 'aio_stremio_c', 'aio_stremio_u', 'p2p'],
    9: ['p2p', 'aio_stremio_c', 'http', 'aio_stremio_u'],
}
# 10 = Mixed + TRaSH (no tiers); bump _SORT_CACHE_REV on algorithm changes.
_SORT_CACHE_REV = 101
# Non-TRaSH modes: source type between resolution and size.
_SOURCE_SORT_RANK = {'remux': 6, 'bluray': 5, 'webdl': 4, 'webrip': 3, 'hdtv': 2, 'dvd': 1}


def _tier_matches(tier, cat, is_cached):
    """Verifica daca un stream (categoria + cached) apartine tier-ului."""
    if tier in ('aio_orig', 'aio'):
        return cat == 'aio'
    if tier == 'stremio':
        return cat == 'stremio'
    if tier == 'http':
        return cat == 'http'
    if tier == 'p2p':
        return cat == 'p2p'
    if tier == 'aio_c':
        return cat == 'aio' and is_cached
    if tier == 'aio_u':
        return cat == 'aio' and not is_cached
    if tier == 'stremio_c':
        return cat == 'stremio' and is_cached
    if tier == 'stremio_u':
        return cat == 'stremio' and not is_cached
    if tier == 'aio_stremio_c':
        return cat in ('aio', 'stremio') and is_cached
    if tier == 'aio_stremio_u':
        return cat in ('aio', 'stremio') and not is_cached
    return False

ALL_KNOWN_PROVIDERS = ['sooti', 'webstreamr', 'streamvix', 'vidlink', 'vsembed', 'videasy', 'netmirror', 'vidmody', 'movieblast', 'moviebox', 'onlykdrama', 'primesrcme', 'vaplayer', 'flixer', 'cineby', 'cinefreak', 'fshdnet', 'hdhub4u', 'mkvcinemas', 'moviesdrive', 'hdhub', 'torrentio', 'mediafusion', 'comet', 'meteor', 'torz', 'usenet', 'easynewspp', 'easynews_direct', 'usenet_nzb', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5', 'aiostreams', 'p2p_yts', 'p2p_torrentio', 'p2p_comet', 'p2p_mediafusion', 'p2p_filelist', 'p2p_speedapp', 'p2p_seedpool', 'p2p_knaben', 'p2p_thepiratebay', 'p2p_claw', 'p2p_till', 'p2p_vela', 'p2p_viptorrent', 'p2p_torz', 'p2p_custom1', 'p2p_custom2', 'p2p_custom3', 'p2p_custom4', 'p2p_custom5']

# Provider display name (respects custom names).
def get_provider_display_name(provider_id):
    """Numele vizibil al unui provider, respectand setarile custom_*_name."""
    if not provider_id:
        return ''
    pid = str(provider_id).lower()
    try:
        custom_val = ADDON.getSetting(f'{pid}_name')
    except Exception:
        custom_val = ''
    if custom_val:
        return custom_val
    display_map = {
        'sooti': 'Sootio', 'webstreamr': 'Webstreamr', 'streamvix': 'StreamVix',
        'vidlink': 'VidLink', 'vsembed': 'VSEmbed', 'videasy': 'VidEasy',
        'netmirror': 'NetMirror', 'vidmody': 'Vidmody', 'movieblast': 'MovieBlast',
        'moviebox': 'MovieBox', 'onlykdrama': 'OnlyKDrama', 'hdhub4u': 'HDHub4u',
        'mkvcinemas': 'MKVCinemas', 'moviesdrive': 'MoviesDrive', 'hdhub': 'HDHub',
        'torrentio': 'Torrentio', 'primesrcme': 'PrimeSrc', 'vaplayer': 'VAPlayer',
        'flixer': 'Flixer', 'fshdnet': 'FSHDnet', 'aiostreams': 'AIOStreams',
        'mediafusion': 'MediaFusion', 'comet': 'Comet', 'meteor': 'Meteor', 'torz': 'Torz',
        'usenet': 'Usenet', 'usenet_nzb': 'Usenet', 'easynewspp': 'EasyNews++', 'easynews_direct': 'EasyNews Direct',
        'p2p_yts': 'YTS', 'p2p_torrentio': 'Torrentio P2P', 'p2p_comet': 'Comet P2P',
        'p2p_mediafusion': 'MediaFusion P2P', 'p2p_filelist': 'FileList',
        'p2p_speedapp': 'SpeedApp', 'p2p_seedpool': 'SeedPool', 'p2p_knaben': 'Knaben',
        'p2p_thepiratebay': 'TPB',
        'p2p_claw': 'Claw P2P', 'p2p_till': 'TILL P2P', 'p2p_vela': 'Vela P2P',
        'p2p_viptorrent': 'VipTorrent P2P', 'p2p_torz': 'Torz P2P',
        'real-debrid': 'Real-Debrid', 'premiumize': 'Premiumize',
        'torbox': 'TorBox', 'alldebrid': 'AllDebrid',
    }
    return display_map.get(pid, pid.replace('p2p_', '').replace('custom', 'Custom ').title() or pid.upper())


# Global provider identification helper (fallback).
def get_fallback_provider_id(name_string):
    """Identifica provider-ul dintr-un string daca acesta lipseste din dictionar."""
    if not name_string:
        return None
        
    name_lower = name_string.lower()
    
    # ATENTIE LA ORDINE: Cele mai lungi/specifice primele (ex: hdhub4u inainte de hdhub)
    mapping = {
        'webstreamr': 'webstreamr', 'sooti': 'sooti',
        'vidlink': 'vidlink', 'vsembed': 'vsembed', 'videasy': 'videasy',
        'netmirror': 'netmirror', 'vidmody': 'vidmody', 'movieblast': 'movieblast',
        'moviebox': 'moviebox', 'onlykdrama': 'onlykdrama',
        'streamvix': 'streamvix', 'mkvcinemas': 'mkvcinemas', 'moviesdrive': 'moviesdrive',
        'hdhub4u': 'hdhub4u', 'hdhub': 'hdhub', 'primesrcme': 'primesrcme',
        'vaplayer': 'vaplayer', 'flixer': 'flixer', 'fshd': 'fshdnet',
        'torrentio': 'torrentio', 'mediafusion': 'mediafusion', 'comet': 'comet', 'meteor': 'meteor', 'torz': 'torz',
        'usenet': 'usenet', 'easynews++': 'easynewspp', 'easynews direct': 'easynews_direct', 'custom1': 'custom1', 'custom2': 'custom2', 'custom3': 'custom3', 'custom4': 'custom4', 'custom5': 'custom5',
        'aio': 'aiostreams',
        # Cache vechi / Istoric (sa nu se piarda daca exista deja stocate):
        'vidzee': 'vidzee', 'rogflix': 'rogflix', 'xdmovies': 'xdmovies'
    }
    
    for key, provider_id in mapping.items():
        if key in name_lower:
            return provider_id
            
    return None


# Stream deduplication (identical URLs).
def deduplicate_streams(streams):
    """
    Elimina stream-urile duplicate bazat pe URL-ul de baza.
    Pastreaza prima aparitie pentru fiecare URL unic.
    """
    log(f"[DEDUP] === STARTING DEDUPLICATION ===")
    
    if not streams:
        log(f"[DEDUP] Empty streams list, returning")
        return streams
    
    # Verifica daca filtrarea URL e activata
    try:
        filter_enabled = ADDON.getSetting('filter_duplicate_urls') == 'true'
    except Exception as e:
        log(f"[DEDUP] Error reading setting: {e}, defaulting to True")
        filter_enabled = True
    
    log(f"[DEDUP] filter_enabled = {filter_enabled}, streams count = {len(streams)}")
    
    seen_urls = set()
    seen_usenet = set()
    unique_streams = []
    duplicates_removed = 0
    
    for stream in streams:
        if _is_usenet_stream(stream):
            # Same Usenet release from several indexers is the NZB form of a
            # duplicate: it follows the same "Filter duplicate sources" setting.
            if not filter_enabled:
                unique_streams.append(stream)
                continue
            key = _usenet_dedup_key(stream)
            if key is not None:
                if key in seen_usenet:
                    duplicates_removed += 1
                    continue
                seen_usenet.add(key)
            unique_streams.append(stream)
            continue

        if not filter_enabled:
            unique_streams.append(stream)
            continue

        url = stream.get('url', '')
        if not url:
            unique_streams.append(stream)
            continue
        
        # Extrage URL-ul de baza (fara headere |...)
        base_url = url.split('|')[0].strip()
        
        # Normalizare URL pentru comparatie
        try:
            parsed = urlparse(base_url.lower())
            host = parsed.netloc
            if host.startswith('www.'):
                host = host[4:]
            normalized = f"{parsed.scheme}://{host}{parsed.path.rstrip('/')}"
            if parsed.query:
                normalized += f"?{parsed.query}"
        except:
            normalized = base_url.lower().rstrip('/')
        
        if normalized not in seen_urls:
            seen_urls.add(normalized)
            unique_streams.append(stream)
        else:
            duplicates_removed += 1
    
    log(f"[DEDUP] ✓ Result: {len(streams)} -> {len(unique_streams)} (removed {duplicates_removed} duplicates)")
    
    return unique_streams
    


def _netmirror_prepare(stream, url, headers):
    """Re-semnare URL NetMirror din cache. Returneaza (url, headers, skip)."""
    base = str(url or '').split('|')[0]
    if 'net52.cc' not in base.lower() or '.m3u8' not in base.lower():
        return url, headers, False
    timeout = max(2.0, min(6.0, PLAYER_CHECK_TIMEOUT / 2))
    try:
        body = (requests.get(base, headers=headers or {}, timeout=timeout, verify=False).text or '')
    except Exception as e:
        log(f"[PLAYER-CHECK] NetMirror master error: {e}")
        return url, headers, False
    if 'in=unknown' not in body.lower() and (
            '#EXT-X-STREAM-INF' in body or '#EXTINF' in body or '#EXT-X-TARGETDURATION' in body):
        return url, headers, False
    try:
        from resources.lib.playback.scraper import netmirror_refresh_stream
        fresh_url, fresh_headers = netmirror_refresh_stream(stream)
    except Exception as e:
        log(f"[PLAYER-CHECK] NetMirror refresh error: {e}")
        return '', None, True
    if not fresh_url:
        log("[PLAYER-CHECK] NetMirror refresh failed - sursa sarita")
        return '', None, True
    try:
        fresh_body = (requests.get(fresh_url, headers=fresh_headers or {}, timeout=timeout, verify=False).text or '')
        if 'in=unknown' in fresh_body.lower() or not (
                '#EXT-X-STREAM-INF' in fresh_body or '#EXTINF' in fresh_body or '#EXT-X-TARGETDURATION' in fresh_body):
            log("[PLAYER-CHECK] NetMirror refresh tot invalid - sursa sarita")
            return '', None, True
    except Exception as e:
        log(f"[PLAYER-CHECK] NetMirror refresh verify error: {e}")
    log("[PLAYER-CHECK] NetMirror URL re-semnat pentru play")
    return f"{fresh_url}|{urllib.parse.urlencode(fresh_headers or {})}", fresh_headers, False


def check_url_validity(url, headers=None, max_timeout=None):
    """Verifica daca URL-ul este accesibil si NU e intermediar."""
    if max_timeout is None:
        max_timeout = PLAYER_CHECK_TIMEOUT
    
    if not url:
        return False
    
    result = {'valid': False, 'done': False}
    
    def _check():
        try:
            clean_url = url.split('|')[0]
            
            if not clean_url.startswith(('http://', 'https://')):
                if clean_url.startswith(('file://', 'tmdbm://')):
                    result['valid'] = True
                    result['done'] = True
                    return
                result['done'] = True
                return
            
            clean_url_lower = clean_url.lower()

            # Bypass for workers/M3U8/Google/signed CDNs.
            if 'workers.dev' in clean_url_lower or '.m3u8' in clean_url_lower or 'googleusercontent.com' in clean_url_lower or 'googlevideo.com' in clean_url_lower or 'bcdnxw.hakunaymatata.com' in clean_url_lower or 'baby-beamup.club' in clean_url_lower:
                log(f"[PLAYER-CHECK] M3U8 / Worker / Google / Hakuna bypass - Assume VALID")
                result['valid'] = True
                result['done'] = True
                return
            # =========================================================

            # Intermediate URL check (skip direct).
            intermediate_patterns = [
                'adl.php',
                'fdownload.php', 
                '/dl.php?',
                '/download.php?',
            ]
            
            if any(p in clean_url_lower for p in intermediate_patterns):
                log(f"[PLAYER-CHECK] Intermediate URL detected - SKIP: {clean_url[:50]}...")
                result['done'] = True
                return
            # =========================================================
            
            # AM ELIMINAT COMPLET GOOGLE DE AICI!
            bad_domains = [
                'video-leech.pro',
                'video-seed.pro'
            ]
            
            for bad in bad_domains:
                if bad in clean_url_lower:
                    log(f"[PLAYER-CHECK] Bad domain ({bad}) - SKIP")
                    result['done'] = True
                    return
            
            custom_headers = headers if headers else {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
            internal_timeout = max(1.5, max_timeout / 2)
            
            try:
                r = requests.head(clean_url, headers=custom_headers, timeout=internal_timeout, verify=False, allow_redirects=True)
                final_url = r.url.lower() if r.url else ''
                
                log(f"[PLAYER-CHECK] Original: {clean_url[:80]}...")
                if final_url and final_url != clean_url.lower():
                    log(f"[PLAYER-CHECK] Redirect: {final_url[:80]}...")
                
                for bad in bad_domains:
                    if bad in final_url:
                        log(f"[PLAYER-CHECK] Redirects to bad domain ({bad}) - SKIP")
                        result['done'] = True
                        return
                
                for p in intermediate_patterns:
                    if p in final_url:
                        log(f"[PLAYER-CHECK] Redirects to intermediate ({p}) - SKIP")
                        result['done'] = True
                        return
                
                if r.status_code < 400:
                    result['valid'] = True
                    result['done'] = True
                    return
                    
                if r.status_code in [405, 403]:
                    r2 = requests.get(clean_url, headers=custom_headers, timeout=internal_timeout, verify=False, allow_redirects=True, stream=True)
                    final_url2 = r2.url.lower() if r2.url else ''
                    r2.close()
                    
                    for bad in bad_domains:
                        if bad in final_url2:
                            log(f"[PLAYER-CHECK] Redirects to bad domain ({bad}) - SKIP")
                            result['done'] = True
                            return
                    
                    for p in intermediate_patterns:
                        if p in final_url2:
                            log(f"[PLAYER-CHECK] Redirects to intermediate ({p}) - SKIP")
                            result['done'] = True
                            return
                    
                    if r2.status_code < 400:
                        result['valid'] = True
                        result['done'] = True
                        return
                
                log(f"[PLAYER-CHECK] FAIL ({r.status_code})")
                result['done'] = True
                
            except Exception as e:
                log(f"[PLAYER-CHECK] Network/Timeout error: {type(e).__name__}")
                result['done'] = True

        except Exception as e:
            log(f"[PLAYER-CHECK] Outer error: {type(e).__name__}")
            result['done'] = True
    
    thread = threading.Thread(target=_check)
    thread.daemon = True
    thread.start()
    thread.join(timeout=max_timeout)
    
    if not result['done']:
        log(f"[PLAYER-CHECK] TIMEOUT FORTAT ({max_timeout}s) - SKIP")
        return False
    
    return result['valid']


# Debrid "downloading" clips are KBs or HTML, never real releases.
PLACEHOLDER_MAX_BYTES = 20 * 1024 * 1024
PLACEHOLDER_BODY = 2048          # citim doar inceputul, cit sa recunoastem un text
PLACEHOLDER_WORDS = (
    b'download in progress', b'downloading', b'not downloaded', b'not ready',
    b'please wait', b'preparing', b'queued', b'not cached',
)
PLACEHOLDER_TYPES = ('text/html', 'application/xhtml+xml', 'application/json',
                     'application/xml')
PLACEHOLDER_PATHS = ('download_failed', 'download-failed', '/failed.mp4',
                     '/downloading.mp4')
VIDEO_SIGNATURES = (b'\x1aE\xdf\xa3', b'ftyp', b'RIFF')   # mkv/webm, mp4/mov/m4v, avi/wmv
HLS_TYPES = ('application/vnd.apple.mpegurl', 'application/x-mpegurl')


def _probe_total(status, headers):
    """Dimensiunea intregului fisier din raspunsul sondei, sau None."""
    match = re.match(r'bytes\s+\d+-\d+/(\d+)', headers.get('Content-Range') or '')
    if match:
        return int(match.group(1))
    length = (headers.get('Content-Length') or '').strip()
    if status == 200 and length.isdigit():
        return int(length)
    return None


def _placeholder_reason(status, headers, body, final_url):
    """De ce raspunsul nu e un video adevarat (text pentru log), sau '' daca pare video."""
    ctype = (headers.get('Content-Type') or '').split(';')[0].strip().lower()
    if ctype in HLS_TYPES or b'#EXTM3U' in body[:1024] or b'#EXTINF' in body[:2048]:
        return ''                                   # playlist HLS: mic si text, dar redabil
    path = final_url.split('?', 1)[0].lower()
    if any(mark in path for mark in PLACEHOLDER_PATHS):
        return 'path'
    # Size before type: downloading.mp4 is real but only KBs.
    total = _probe_total(status, headers)
    if total is not None and total < PLACEHOLDER_MAX_BYTES:
        return 'size %d B' % total
    if any(sig in body[:64] for sig in VIDEO_SIGNATURES) or ctype.startswith('video/'):
        return ''
    if ctype in PLACEHOLDER_TYPES:
        return 'type %s' % ctype
    low = body.lower()
    for word in PLACEHOLDER_WORDS:
        if word in low:
            return 'text "%s"' % word.decode('ascii', 'ignore')
    return ''


def _fast_aio_resolve_link(url, timeout=10):
    """Rezolva URL-uri AIO/Stremio la link-ul final: 4xx/5xx/timeout = None, fara retry.

    Sonda cere doar inceputul fisierului, ca la Lucent: un link rece (torrent inca
    nepus in debrid) raspunde repede cu eroare sau cu un placeholder, iar unul bun
    trimite redirectul adevarat. GET-ul fara Range statea pana la 25s pe un server
    rece, iar sursa parea ca "nu se deschide" fara sa se vada de ce.
    """
    clean_url = url.split('|')[0]
    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
    if '|' in url:
        try: headers = dict(urllib.parse.parse_qsl(url.split('|')[1]))
        except: pass
    probe = dict(headers)
    if not any(k.lower() == 'range' for k in probe):
        probe['Range'] = 'bytes=0-%d' % (PLACEHOLDER_BODY - 1)   # only for the probe
    try:
        r = requests.get(clean_url, headers=probe, timeout=timeout, verify=False, allow_redirects=True, stream=True)
        code = r.status_code
        final = r.url
        response_headers = dict(r.headers or {})
        body = b''
        try:
            body = next(r.iter_content(PLACEHOLDER_BODY), b'') or b''
        except Exception as read_error:
            log(f"[PLAYER-AIOCHECK] probe body error: {type(read_error).__name__}")
        r.close()
        if code >= 400 and code != 416:   # 416 = the range was answered, the file exists
            log(f"[PLAYER-AIOCHECK] FAIL ({code}): {clean_url[:60]}...")
            return None
        why = _placeholder_reason(code, response_headers, body, final)
        if why:
            log(f"[PLAYER-AIOCHECK] FAIL placeholder ({why}): {final[:60]}...")
            return None
        if headers and '|' not in final:
            final = f"{final}|" + urllib.parse.urlencode(headers)
        log(f"[PLAYER-AIOCHECK] OK ({code}) -> {final[:60]}...")
        return final
    except Exception as e:
        log(f"[PLAYER-AIOCHECK] ERROR {type(e).__name__}: {clean_url[:60]}...")
        return None


def check_sooti_audio_only(url, headers=None, max_timeout=None):
    """Verifica daca sursa Sooti este audio-only. Returneaza True daca e AUDIO (adica invalida)."""
    if max_timeout is None:
        max_timeout = PLAYER_CHECK_TIMEOUT  # <-- Foloseste constanta globala
    
    result = {'is_audio': False, 'done': False}
    
    def _check():
        try:
            clean_url = url.split('|')[0]
            custom_headers = headers if headers else {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
            
            internal_timeout = max(1.5, max_timeout / 2)
            
            r = requests.get(clean_url, headers=custom_headers, timeout=internal_timeout, verify=False, allow_redirects=True)
            
            if r.status_code >= 400:
                result['is_audio'] = True
                result['done'] = True
                return
            
            content_str = r.text[:4096]
            content_lower = content_str.lower()
            
            if '#extm3u' not in content_lower:
                result['done'] = True
                return
            
            if 'type=audio' in content_lower and 'type=video' not in content_lower:
                log(f"[SOOTI-CHECK] Audio-only (type=audio)")
                result['is_audio'] = True
                result['done'] = True
                return
            
            if 'codecs=' in content_lower:
                has_video_codec = any(x in content_lower for x in ['avc', 'hvc', 'hevc', 'vp9', 'av01'])
                has_audio_only = 'mp4a' in content_lower and not has_video_codec
                
                if has_audio_only:
                    log(f"[SOOTI-CHECK] Audio-only (codec)")
                    result['is_audio'] = True
                    result['done'] = True
                    return
            
            if '#ext-x-stream-inf' in content_lower and 'resolution=' not in content_lower:
                log(f"[SOOTI-CHECK] Audio-only (no resolution)")
                result['is_audio'] = True
                result['done'] = True
                return
            
            result['done'] = True
            
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError,
                requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout) as e:
            log(f"[SOOTI-CHECK] Network error: {type(e).__name__}")
            result['is_audio'] = True
            result['done'] = True
        except Exception as e:
            log(f"[SOOTI-CHECK] Error: {type(e).__name__}")
            result['is_audio'] = True
            result['done'] = True
    
    thread = threading.Thread(target=_check)
    thread.daemon = True
    thread.start()
    thread.join(timeout=max_timeout)
    
    if not result['done']:
        log(f"[SOOTI-CHECK] TIMEOUT FORTAT ({max_timeout}s) - SKIP")
        return True
    
    return result['is_audio']


# Full RAM cache system.
def get_window():
    return xbmcgui.Window(10000)


def get_search_id(tmdb_id, content_type, season=None, episode=None):
    if content_type == 'movie':
        return f"movie_{tmdb_id}"
    else:
        return f"tv_{tmdb_id}_s{season}_e{episode}"


def save_sources_to_ram(streams, tmdb_id, content_type, season=None, episode=None):
    try:
        window = get_window()
        search_id = get_search_id(tmdb_id, content_type, season, episode)
        window.setProperty('tmdbmovies.src_id', search_id)
        window.setProperty('tmdbmovies.src_data', json.dumps(streams))
        log(f"[RAM-SRC] Salvat {len(streams)} surse pentru: {search_id}")
    except Exception as e:
        log(f"[RAM-SRC] Error salvare: {e}", xbmc.LOGERROR)


def load_sources_from_ram(tmdb_id, content_type, season=None, episode=None):
    try:
        window = get_window()
        current_id = get_search_id(tmdb_id, content_type, season, episode)
        cached_id = window.getProperty('tmdbmovies.src_id')
        
        if current_id == cached_id:
            data = window.getProperty('tmdbmovies.src_data')
            if data:
                streams = json.loads(data)
                if streams and len(streams) > 0:
                    log(f"[RAM-SRC] Incarcat {len(streams)} surse din cache")
                    return streams
    except Exception as e:
        log(f"[RAM-SRC] Error citire: {e}", xbmc.LOGERROR)
    return None


def clear_sources_cache():
    try:
        window = get_window()
        window.clearProperty('tmdbmovies.src_id')
        window.clearProperty('tmdbmovies.src_data')
        log("[RAM-SRC] Cache curatat complet")
    except Exception as e:
        log(f"[RAM-SRC] Error cleanup: {e}", xbmc.LOGERROR)


def save_return_path():
    try:
        window = get_window()
        window.setProperty('tmdbmovies.need_fast_return', 'true')
        log("[RAM-NAV] Marcat pentru intoarcere rapida")
    except Exception as e:
        log(f"[RAM-NAV] Error: {e}", xbmc.LOGERROR)


def check_fast_return():
    try:
        window = get_window()
        need_return = window.getProperty('tmdbmovies.need_fast_return')
        if need_return == 'true':
            window.clearProperty('tmdbmovies.need_fast_return')
            return True
    except:
        pass
    return False


def clear_fast_return():
    try:
        window = get_window()
        window.clearProperty('tmdbmovies.need_fast_return')
    except:
        pass


# Helper functions.
def get_poster_url(tmdb_id, content_type, season=None):
    poster_url = "DefaultVideo.png"
    
    cached_poster = trakt_sync.get_poster_from_db(tmdb_id, content_type)
    if cached_poster and cached_poster.startswith('http'):
        return cached_poster

    try:
        found_poster = None
        
        if content_type == 'tv' and season:
            try:
                meta_url = f"{BASE_URL}/tv/{tmdb_id}/season/{season}?api_key={API_KEY}&language={LANG}"
                data = get_json(meta_url)
                if data and data.get('poster_path'):
                    found_poster = IMG_BASE + data.get('poster_path')
            except: 
                pass
            
        if not found_poster:
            endpoint = 'movie' if content_type == 'movie' else 'tv'
            meta_url = f"{BASE_URL}/{endpoint}/{tmdb_id}?api_key={API_KEY}&language={LANG}"
            data = get_json(meta_url)
            if data and data.get('poster_path'):
                found_poster = IMG_BASE + data.get('poster_path')
        
        if found_poster:
            poster_url = found_poster
            trakt_sync.set_poster_to_db(tmdb_id, content_type, poster_url)

    except Exception as e:
        log(f"[PLAYER] Poster Error: {e}", xbmc.LOGWARNING)
    
    return poster_url


# Stream info extractor (server extraction fix).
def extract_stream_info(stream):
    """
    Extrage informatii detaliate (Undercover Mode).
    V4 - FIX: Extragere corecta server din MKV | Server | Size format.
    """
    raw_name = stream.get('name', '')
    raw_title = stream.get('title', '')
    provider_id = stream.get('provider_id', '')
    url = stream.get('url', '').lower()
    
    # Campuri noi pentru Sooti
    source_provider = stream.get('source_provider', '')
    stream_size = stream.get('size', '')
    
    binge_group = ''
    behavior_hints = stream.get('behaviorHints', {})
    if isinstance(behavior_hints, dict):
        binge_group = behavior_hints.get('bingeGroup', '')
    if not binge_group:
        binge_group = stream.get('bingeGroup', '')
    
    full_info = (raw_name + ' ' + raw_title).lower()
    
    # 1. DETECTARE PROVIDER PRINCIPAL
    provider = ""
    
    if provider_id:
        provider_map = {
            'sooti': 'Sootio',
            'webstreamr': 'Webstreamr',
            'streamvix': 'StreamVix',
            'vidlink': 'VidLink',
            'vsembed': 'VSEmbed',
            'videasy': 'VidEasy',
            'netmirror': 'NetMirror',
            'vidmody': 'Vidmody',
            'movieblast': 'MovieBlast',
            'moviebox': 'MovieBox',
            'onlykdrama': 'OnlyKDrama',
            'hdhub4u': 'HDHub4u',
            'mkvcinemas': 'MKVCinemas',
            'moviesdrive': 'MoviesDrive',
            'hdhub': 'HDHub',
            'torrentio': 'Torrentio',
            'mediafusion': 'MediaFusion',
            'comet': 'Comet',
            'meteor': 'Meteor',
            'torz': 'Torz',
            'usenet': 'Usenet',
            'usenet_nzb': 'Usenet',
            'easynewspp': 'EasyNews++',
            'easynews_direct': 'EasyNews Direct',
            'aiostreams': 'AIOStreams',
            'primesrcme': 'PrimeSrc',
            'vaplayer': 'VAPlayer',
            'flixer': 'Flixer',
            'fshdnet': 'FSHDnet',
            'custom1': ADDON.getSetting('custom1_name') or 'Custom 1',
            'custom2': ADDON.getSetting('custom2_name') or 'Custom 2',
            'custom3': ADDON.getSetting('custom3_name') or 'Custom 3',
            'custom4': ADDON.getSetting('custom4_name') or 'Custom 4',
            'custom5': ADDON.getSetting('custom5_name') or 'Custom 5',
            'p2p_yts': 'YTS',
            'p2p_torrentio': 'Torrentio P2P',
            'p2p_comet': 'Comet P2P',
            'p2p_mediafusion': 'MediaFusion P2P',
            'p2p_filelist': 'FileList',
            'p2p_speedapp': 'SpeedApp',
            'p2p_seedpool': 'SeedPool',
            'p2p_knaben': 'Knaben',
            'p2p_thepiratebay': 'TPB',
            'p2p_claw': 'Claw P2P',
            'p2p_till': 'TILL P2P',
            'p2p_vela': 'Vela P2P',
            'p2p_viptorrent': 'VipTorrent P2P',
            'p2p_torz': 'Torz P2P',
            'p2p_custom1': ADDON.getSetting('p2p_custom1_name') or 'P2P Custom 1',
            'p2p_custom2': ADDON.getSetting('p2p_custom2_name') or 'P2P Custom 2',
            'p2p_custom3': ADDON.getSetting('p2p_custom3_name') or 'P2P Custom 3',
            'p2p_custom4': ADDON.getSetting('p2p_custom4_name') or 'P2P Custom 4',
            'p2p_custom5': ADDON.getSetting('p2p_custom5_name') or 'P2P Custom 5'
        }
        provider = provider_map.get(provider_id.lower(), provider_id)
    
    if not provider:
        name_lower = raw_name.lower()
        if 'sootio' in name_lower or 'sooti' in name_lower or '[hs+]' in name_lower: provider = 'Sootio'
        elif 'webstreamr' in name_lower: provider = 'Webstreamr'
        elif 'vidlink' in name_lower: provider = 'VidLink'
        elif 'vsembed' in name_lower: provider = 'VSEmbed'
        elif 'videasy' in name_lower: provider = 'VidEasy'
        elif 'netmirror' in name_lower: provider = 'NetMirror'
        elif 'vidmody' in name_lower: provider = 'Vidmody'
        elif 'movieblast' in name_lower: provider = 'MovieBlast'
        elif 'moviebox' in name_lower: provider = 'MovieBox'
        elif 'onlykdrama' in name_lower: provider = 'OnlyKDrama'
        elif 'streamvix' in name_lower: provider = 'StreamVix'
        elif 'mkv |' in name_lower or 'mkvcinemas' in name_lower: provider = 'MKVCinemas'
        elif 'hdhub' in name_lower: provider = 'HDHub4u'
        elif 'moviesdrive' in name_lower or 'mdrive' in name_lower: provider = 'MoviesDrive'
        elif 'torrentio' in name_lower: provider = 'Torrentio'
        elif 'flixer' in name_lower: provider = 'Flixer'
        elif 'fshdnet' in name_lower or 'fshd' in name_lower: provider = 'FSHDnet'
        elif 'yts' in name_lower or 'yify' in name_lower: provider = 'YTS'
        else: provider = 'Unknown'
    
    # 2. SERVER (din URL sau din name)
    server = ""
    
    # 2a. Extragere din URL (prioritate maxima)
    if 'pixeldrain' in url: 
        server = 'PixelDrain'
    elif 'trashbytes' in url:
        server = 'TrashBytes'
    elif 'awsdllaaa' in url or 'aws-storage' in url:
        server = 'FastCloud'
    elif 'instant.busycdn' in url or 'busycdn' in url:
        server = 'InstantDL'
    elif 'r2.cloudflarestorage.com' in url:
        server = 'FSL-V2'
    elif 'r2.dev' in url or 'pub-' in url: 
        server = 'CloudR2'
    elif 'fsl-lover' in url or 'fsl.gdboka' in url: 
        server = 'FSL'
    elif 'fsl-buckets' in url: 
        server = 'CDN'
    elif 'fsl' in url and 'filesdl' not in url: 
        server = 'Flash'
    elif 'polgen.buzz' in url: 
        server = 'Flash'
    elif 'pixel.hubcdn' in url: 
        server = 'HubPixel'
    elif 'workers.dev' in url: 
        server = 'CFWorker'
    elif 'hubcloud' in url: 
        server = 'HubCloud'
    elif 'hubcdn' in url: 
        server = 'HubCDN'
    elif 'gofile' in url: 
        server = 'GoFile'
    elif 'filesdl' in url and 'bbdownload' not in url: 
        server = 'FilesDL'
    elif 'bbdownload' in url:
        if 'adl.php' in url:
            server = 'FastCloud-02'
        elif 'fdownload.php' in url:
            server = 'DirectDL'
    
    # 2b. Extragere din name pentru WebStreamr
    if not server and (provider == 'Webstreamr' or 'webstreamr' in raw_name.lower()):
        webstr_server_match = re.search(r'🔗\s*(.+?)(?:\n|$)', raw_title)
        if webstr_server_match: 
            server = webstr_server_match.group(1).strip()
        elif binge_group:
            if 'fsl' in binge_group.lower(): 
                server = 'HubCloud (FSL)'
            elif 'pixel' in binge_group.lower(): 
                server = 'HubCloud (Pixel)'

    # 2c. Extragere din name pentru MKVCinemas/HDHub4u/MoviesDrive (format: MKV | Server | Size)
    if not server and '|' in raw_name and provider in ['MKVCinemas', 'HDHub4u', 'MoviesDrive', 'Unknown']:
        parts = [p.strip() for p in raw_name.split('|')]
        
        for part in parts:
            part_lower = part.lower()
            
            # Skip "MKV" sau nume provider
            if part_lower in ['mkv', 'mkvcinemas', 'hdhub4u', 'moviesdrive', 'hdhub', '']:
                continue
            
            # Skip daca e marime (ex: "5.28 GB", "707.78 MB")
            if re.search(r'^[\d.,]+\s*(gb|mb|tb|gib|mib)$', part_lower):
                continue
            
            # Skip daca e doar numere cu punct
            if re.match(r'^[\d.,]+$', part_lower):
                continue
            
            # Am gasit un candidat valid - verifica pattern-uri cunoscute
            if 'fastcloud-02' in part_lower:
                server = 'FastCloud-02'
                break
            elif 'fastcloud' in part_lower:
                server = 'FastCloud'
                break
            elif 'pixel' in part_lower:
                server = 'PixelDrain'
                break
            elif 'instantdl' in part_lower or 'instant' in part_lower:
                server = 'InstantDL'
                break
            elif 'cloudr2' in part_lower:
                server = 'CloudR2'
                break
            elif 'trashbytes' in part_lower:
                server = 'TrashBytes'
                break
            elif 'directdl' in part_lower:
                server = 'DirectDL'
                break
            elif 'cfworker' in part_lower or 'worker' in part_lower:
                server = 'CFWorker'
                break
            elif 'hubcdn' in part_lower:
                server = 'HubCDN'
                break
            elif 'flash' in part_lower:
                server = 'Flash'
                break
            elif 'cdn' in part_lower and len(part_lower) <= 5:
                server = 'CDN'
                break
            elif 'direct' in part_lower:
                server = 'Direct'
                break
            elif 'gofile' in part_lower:
                server = 'GoFile'
                break
            elif 'cloud' in part_lower and 'fastcloud' not in part_lower:
                server = 'Cloud'
                break
            elif len(part) >= 2 and len(part) <= 25:
                # Use the part as server name (capitalized, no leading digit).
                if not re.match(r'^\d', part):
                    server = part
                    break
    
    # 2e. Fallback final - identifica din URL
    if not server:
        # Incearca sa extraga domeniul din URL
        try:
            from urllib.parse import urlparse
            parsed = urlparse(url.split('|')[0])
            domain = parsed.netloc.lower().replace('www.', '')
            domain_parts = domain.split('.')
            if domain_parts and len(domain_parts[0]) >= 2:
                potential_server = domain_parts[0].title()
                # Filtram hash-urile lungi (MD5/UUID) ca sa nu apara ca nume de server
                if potential_server not in ['Http', 'Https', 'Www', ''] and len(potential_server) < 25:
                    server = potential_server
        except:
            pass
    
    # 2f. P2P/Stremio: parser-ul a extras indexerul real in 'server' la top-level
    if not server:
        server = stream.get('server', '')
    
    # 3. GROUP (doar daca nu avem source_provider)
    group = ""
    if not source_provider:
        group_match = re.search(r'\|\s*([A-Za-z0-9]+(?:Hub|hub|HUB)?)\s*$', raw_title)
        if group_match: 
            group = group_match.group(1)
        if group and server and group.lower() == server.lower(): 
            group = ""

    # 4. SIZE - Prioritate: campul 'size' din stream, apoi extragere din text
    size = stream_size if stream_size else ""
    
    if not size:
        # --- PROTECTIE TYPEERROR (Daca info e dict, regex va crapa) ---
        info_val = stream.get('info', '')
        if isinstance(info_val, dict):
            info_str = str(info_val.get('original_info_str', '')) + " " + str(info_val.get('size', ''))
        else:
            info_str = str(info_val)
            
        search_texts =[raw_name, raw_title, info_str]
        # -------------------------------------------------------------
        
        size_patterns = [
            r'💾\s*([\d.]+)\s*(GB|MB|TB)',                    # Emoji format
            r'💾\s*([\d.]+)\s*(GiB|MiB|TiB|KiB)',
            r'\[([\d.]+)\s*(GB|MB|TB)\]',                     # [5.28 GB]
            r'\|\s*([\d.]+)\s*(GB|MB|TB)\s*(?:\||$)',         # | 5.28 GB |
            r'Size\s*:\s*([\d.]+)\s*(GB|MB|TB)',              # Size: 5.28 GB
            r'Size\s*:\s*([\d.]+)(GB|MB|TB)',                 # Size: 5.28GB (no space)
            r'[\(\[]([\d.]+)\s*(GB|MB|TB)[\)\]]',             # (5.28 GB) or [5.28GB]
            r'([\d.]+)\s*(GB|MB|TB)(?:\s*\||$|<)',            # 5.28 GB| or end
            r'-([\d.]+)(GB|MB|TB)-',                          # -5.28GB-
            r'\s([\d.]+)(GB|MB|TB)\.',                        # space5.28GB.
        ]
        
        for text in search_texts:
            if not text:
                continue
            for pattern in size_patterns:
                match = re.search(pattern, text, re.IGNORECASE)
                if match:
                    val = match.group(1)
                    unit = match.group(2).upper()
                    # Validare: marimea trebuie sa fie rezonabila (0.1 - 100 GB/MB)
                    try:
                        num = float(val)
                        if 0.1 <= num <= 100:
                            size = f"{val} {unit}"
                            break
                    except:
                        pass
            if size:
                break

    # 5. QUALITY
    quality = stream.get('quality', '')
    
    if not quality or quality.upper() in ['SD', '480P', '360P', 'N/A', '']:
        clean_info = full_info.replace('ds4k', '').replace('sdr4k', '').replace('hdr4k', '').replace('4khdhub', '')
        res_count = sum(1 for r in ['2160p', '1080p', '720p', '480p', '360p'] if r in full_info)
        if re.search(r'(?:^|[\.\-\s_])4k(?:$|[\.\-\s_])', clean_info) and '2160p' not in full_info: res_count += 1
        
        if res_count >= 2:
            if '2160p' in full_info or re.search(r'(?:^|[\.\-\s_])4k(?:$|[\.\-\s_])', clean_info):
                quality = "4K"
            elif '1080p' in full_info:
                quality = "1080p"
            elif '720p' in full_info:
                quality = "720p"
            else:
                quality = "SD"
        elif '2160p' in full_info or re.search(r'(?:^|[\.\-\s_])4k(?:$|[\.\-\s_])', clean_info):
            quality = "4K"
        elif '1080p' in full_info:
            quality = "1080p"
        elif '720p' in full_info:
            quality = "720p"
        elif '480p' in full_info or '360p' in full_info or ' sd ' in full_info:
            quality = "SD"
    
    if not quality:
        quality = "SD"

    # 6. TAGS - Sistem de detectie extins
    tags = []
    
    # Video Codecs
    if any(x in full_info for x in ['hevc', 'x265', 'h.265', 'h265']): 
        tags.append("HEVC")
    elif any(x in full_info for x in ['x264', 'h.264', 'h264', 'avc']): 
        tags.append("x264")
    
    # Audio Codecs & Channels
    if 'atmos' in full_info: 
        tags.append("Atmos")
    if any(x in full_info for x in ['truehd', 'true.hd']): 
        tags.append("TrueHD")
    if 'dts-hd' in full_info or 'dtshd' in full_info: 
        tags.append("DTS-HD")
    elif 'dts' in full_info: 
        tags.append("DTS")
    if 'dd+' in full_info or 'eac3' in full_info or 'digital+' in full_info: 
        tags.append("DD+")
    elif 'ac3' in full_info or 'dd5' in full_info: 
        tags.append("DD")
    
    if '7.1' in full_info: 
        tags.append("7.1")
    elif '5.1' in full_info or '6ch' in full_info: 
        tags.append("5.1")
    
    # HDR / DV (Fix: Ignora HDRip)
    if 'dolby vision' in full_info or '.dv.' in full_info or ' dv ' in full_info or re.search(r'\bdovi\b', full_info) or re.search(r'\bdv\b', full_info):
        tags.append("DV")
    
    # Verificare HDR curata (fara HDRip)
    if 'hdr' in full_info:
        if 'hdrip' not in full_info:
            tags.append("HDR")
    elif 'hdr10' in full_info:
        tags.append("HDR10")
        
    if 'hlg' in full_info: 
        tags.append("HLG")
    
    # Source Type
    if 'remux' in full_info: 
        tags.append("REMUX")
    if 'bluray' in full_info or 'bdrip' in full_info: 
        tags.append("BluRay")
    elif 'web-dl' in full_info or 'webdl' in full_info: 
        tags.append("WEB-DL")
    elif 'webrip' in full_info: 
        tags.append("WEBRip")
    elif 'hdtv' in full_info: 
        tags.append("HDTV")
    
    # Extra Tags
    if 'multi' in full_info: 
        tags.append("Multi")
    if any(x in full_info for x in ['ro-ro', 'romana', 'subs ro', 'sub ro']):
        tags.append("RO")
    if 'dual' in full_info and 'audio' in full_info:
        tags.append("Dual-Audio")
    
    _stream_info = stream.get('info') if isinstance(stream.get('info'), dict) else {}
    _usenet_meta = stream.get('usenet') if isinstance(stream.get('usenet'), dict) else {}
    _pid = str(provider_id or '').lower()
    indexer = str(_stream_info.get('indexer') or _usenet_meta.get('indexer') or '').strip()
    if not indexer and _pid in ('usenet', 'usenet_nzb'):
        indexer = str(stream.get('server') or '').strip()
    if _pid in ('easynews_direct', 'easynewspp'):
        indexer = 'EasyNews'
    return {
        'provider': provider, 
        'source_provider': source_provider,
        'group': group, 
        'server': server, 
        'size': size, 
        'quality': quality, 
        'tags': tags,
        'indexer': indexer
    }

def build_display_items(streams, poster_url):
    """
    Construieste lista de ListItem-uri pentru dialog.
    Format: [B]{idx}. {quality} {provider} {size} {source_provider} {server} {tags}[/B]
    """
    display_items = []
    
    for idx, s in enumerate(streams, 1):
        info = extract_stream_info(s)
        is_usenet = (s.get('provider_id') == 'usenet_nzb') or bool(s.get('usenet'))
        
        quality = info['quality']
        provider = info['provider']
        source_provider = info['source_provider']  # NOU! UHDMovies, etc
        group = info['group']
        server = info['server']
        size = info['size']
        tags = info['tags']
        
        # Quality colors.
        c_qual = "FF00BFFF"
        if quality == "4K": 
            c_qual = "FF00FFFF"
        elif quality == "1080p": 
            c_qual = "FF00FF7F"
        elif quality == "720p": 
            c_qual = "FFFFD700"
        
        # Build tags string.
        tags_parts = []
        for tag in tags:
            if tag == "DV":
                tags_parts.append("[COLOR FFDA70D6]DV[/COLOR]")
            elif tag in ["HDR", "HDR10", "HDR10+"]:
                tags_parts.append(f"[COLOR FFADFF2F]{tag}[/COLOR]")
            elif tag == "REMUX":
                tags_parts.append("[COLOR FFFF0000]REMUX[/COLOR]")
            elif tag == "Atmos":
                tags_parts.append("[COLOR FF87CEEB]Atmos[/COLOR]")
            elif tag in ["DTS", "DTS-HD", "TrueHD"]:
                tags_parts.append(f"[COLOR FF98FB98]{tag}[/COLOR]")
            elif tag in ["5.1", "7.1"]:
                tags_parts.append(f"[COLOR FFFAFAD2]{tag}[/COLOR]")
            elif tag == "HEVC":
                tags_parts.append("[COLOR FFADD8E6]HEVC[/COLOR]")
            elif tag in ["BluRay", "WEB-DL", "WEBRip"]:
                tags_parts.append(f"[COLOR FFB0C4DE]{tag}[/COLOR]")
            else:
                tags_parts.append(f"[COLOR FFDDDDDD]{tag}[/COLOR]")
        
        tags_str = " ".join(tags_parts)
        
        # Main label (01. 4K Sootio 24.35GB ... HDR DV).
        parts = []
        
        # Index (alb)
        parts.append(f"[COLOR FFFFFFFF]{idx:02d}.[/COLOR]")

        # NZB marked so it is not confused with Stremio Usenet.
        if is_usenet:
            parts.append("[B][COLOR FF00CED1]NZB+[/COLOR][/B]")
        
        # Quality (colorat)
        parts.append(f"[COLOR {c_qual}]{quality}[/COLOR]")
        
        # Provider principal (roz)
        if provider:
            parts.append(f"[COLOR FFFF69B4]{provider}[/COLOR]")
        
        # Size (galben)
        if size:
            parts.append(f"[COLOR FFFFEA00]{size}[/COLOR]")
        
        # Source provider (orange) only if present and different.
        if source_provider and source_provider.lower() not in [provider.lower(), server.lower() if server else '']:
            parts.append(f"[COLOR FFFFA500]{source_provider}[/COLOR]")
        
        # Server (verde-cyan) - PixelDrain, Worker, Flash, etc
        if server:
            # Nu afisa server-ul daca e identic cu source_provider
            if not source_provider or server.lower() != source_provider.lower():
                parts.append(f"[COLOR FF20B2AA]{server}[/COLOR]")
        
        # Group (mov) - doar daca nu avem source_provider si e diferit
        if group and not source_provider:
            if group.lower() != server.lower() and group.lower() != provider.lower():
                parts.append(f"[COLOR FFBA55D3]{group}[/COLOR]")
        
        # Tags (la final)
        if tags_str:
            parts.append(tags_str)
        
        label = "[B]" + "  ".join(parts) + "[/B]"
        
        # Label2 (filename).
        raw_title = s.get('title', '')
        raw_name = s.get('name', '')
        
        label2 = raw_title if raw_title else raw_name
        label2 = re.sub(r'[💾🔗🇬🇧🇺🇸🇮🇳]', '', label2)
        label2 = label2.replace('\n', ' ').strip()
        label2 = re.sub(r'\s*\|\s*[A-Za-z0-9]+Hub\s*$', '', label2)
        label2 = re.sub(r'\s*🔗\s*\w+\s*\(\w+\)\s*$', '', label2)
        
        if is_usenet:
            _usenet_meta = s.get("usenet") or {}
            _usenet_name = ((s.get("info") or {}).get("provider_name")
                            or _usenet_meta.get("provider_name") or "Usenet")
            _usenet_head = "[B][COLOR FFFFEA00]%s[/COLOR][/B]" % _usenet_name
            if _usenet_meta.get("indexer"):
                _usenet_head += "  [COLOR FFCCCCFF]%s[/COLOR]" % _usenet_meta["indexer"]
            if _usenet_meta.get("age_text"):
                _age_on = ADDON.getSetting('usenet_nzb.age_badge')
                if _age_on == '':
                    _age_on = 'true'
                if _age_on == 'true':
                    _usenet_head += "  [COLOR FF87CEEB]AGE %s[/COLOR]" % _usenet_meta["age_text"]
            label2 = _usenet_head + "  " + (label2 or "")

        if len(label2) > 110:
            label2 = label2[:107] + "..."
        
        # Create ListItem.
        li = xbmcgui.ListItem(label=label)
        li.setLabel2(label2)
        li.setArt({'icon': poster_url, 'thumb': poster_url})
        display_items.append(li)
    
    return display_items


# TRaSH-style score: source, resolution, HDR/audio, editions; junk last.
_RELEASE_TIERS = (
    (re.compile(r'\b(?:remux|bdremux)\b'), 1000),
    (re.compile(r'\b(?:blu[-. ]?ray|bdrip)\b'), 900),
    (re.compile(r'\b(?:web[-. ]?dl|webdl)\b'), 850),
    (re.compile(r'\b(?:web[-. ]?rip|web)\b'), 810),
    (re.compile(r'\b(?:hd|pd)tv\b'), 700),
    (re.compile(r'\bdvd(?:rip|r)?\b'), 500),
)
_RELEASE_JUNK = re.compile(r'\b(?:cam|hdcam|hdts|hdtc|ts|telesync|telecine|dvdscr|scr)\b')
_RELEASE_DV = re.compile(r'\b(?:dv|dovi)\b|\bdolby[ ._-]?vision\b')
_RELEASE_HDR_PLUS = re.compile(r'\bhdr10\+\b')
_RELEASE_HDR = re.compile(r'\bhdr(?:10)?\b')
_RELEASE_AUDIO = (
    (re.compile(r'\b(?:atmos|truehd|dts[-. ]?x)\b'), 25),
    (re.compile(r'\bdts[-. ]?hd\b'), 20),
    (re.compile(r'\b(?:ddp|dd\+|eac3)\b'), 10),
    (re.compile(r'\b(?:ac3|dd)\b'), 5),
)
_RELEASE_EDITION = (
    (re.compile(r'\bimax\b'), 15),
    (re.compile(r'\b(?:extended|director\'?s|remastered|uncut|ultimate|theatrical)\b'), 5),
    (re.compile(r'\bproper\b|\brepack\b'), 3),
)
_RELEASE_RES_BONUS = {4: 250, 3: 100, 2: 50, 1: 10}

# Release groups dupa TRaSH: primele doua liste urca, ultima coboara.
_GROUP_TOP = frozenset((
    '3l', 'atelier', 'bizkit', 'bluranium', 'bmf', 'cinephiles', 'framestor',
    'piramidehead', 'pmp', 'wildcat', 'zq', 'ctrlhd', 'mainframe', 'w4nk3r',
    'bbq', 'c0ke', 'chotab', 'crisc', 'd-z0n3', 'dariush', 'decibel', 'ebp',
    'edph', 'lolhd', 'ncmt', 'pter', 'tayto', 'tdd', 'tnp', 'viethd',
    'zorosenpai', 'abbie', 'ajp69', 'blutonium', 'byndr', 'cmrg', 'crfw',
    'crud', 'hone', 'kitsune', 'madsky', 'nosivid', 'ntb', 'ntg', 'paxa',
    'pexa', 'rawr', 'sic', 'tepes', 'thefarm', 'xepa', 'flux', 'gnome', 'sigma',
))
_GROUP_GOOD = frozenset((
    'playbd', 'sicfoi', 'surfinbird', '12gaugeshotgun', 'epslon', 'hifi',
    'kralimarko', 'triton', 'ift', 'sumvision', 'toa', 'db', 'miu', 'monkee',
    'mzabi', 'playweb', 'sbr', 'smurf', 'xebec', '4kbec', 'cebex', 'bloom',
    'dooky', 'gnomission', 'ninjacentral', 'npms', 'roccat', 'slignome',
    'swaglandr', 'hidt', 'hqmux', 'randombytes', 'bhdstudio', 'hallowed',
    'sphd', 'webdv', 'deflate', 'inflate',
))
_GROUP_LOW = frozenset((
    'evo', 'psa', 'galaxyrg', 'yify', 'yts', 'rarbg', 'megusta', 'feranki1980',
    'teewee', 'sasukeduck', 'depraved', '126811', '24xhd', '4k4u', 'axxo',
    'chx', 'ctfoh', 'tigole', 'videohole',
))


def _release_group_bonus(group):
    folded = str(group or '').strip().lower()
    if not folded:
        return 0
    if folded in _GROUP_TOP:
        return 80
    if folded in _GROUP_GOOD:
        return 45
    if folded in _GROUP_LOW:
        return -70
    return 0


def _release_score(text, q_score, group=''):
    """Un singur scor pentru ordinea surselor, indiferent de provider."""
    score = 620
    for pattern, value in _RELEASE_TIERS:
        if pattern.search(text):
            score = value
            break
    if _RELEASE_JUNK.search(text):
        score -= 1000
    score += _RELEASE_RES_BONUS.get(q_score, 0)
    score += _release_group_bonus(group)
    if _RELEASE_DV.search(text):
        score += 60
    if _RELEASE_HDR_PLUS.search(text):
        score += 50
    elif _RELEASE_HDR.search(text):
        score += 40
    for pattern, value in _RELEASE_AUDIO:
        if pattern.search(text):
            score += value
            break
    for pattern, value in _RELEASE_EDITION:
        if pattern.search(text):
            score += value
    return score


def sort_streams_by_quality(streams):
    """Quality e primul criteriu in toate modurile; TRaSH ordoneaza doar in interiorul aceleiasi rezolutii."""
    import re
    try: sort_opt = int(ADDON.getSetting('source_sorting') or '0')
    except: sort_opt = 0
    tiers = _SORT_TIERS.get(sort_opt)
    trash = sort_opt in (1, 2, 10)

    def get_sort_key(s):
        quality_field = s.get('quality', '').lower()
        name_lower = s.get('name', '').lower()
        title_lower = s.get('title', '').lower()
        text_combined = f"{name_lower} {title_lower} {quality_field}"
        
        # Scor Calitate — quality_field e sursa autoritara
        q_score = 0
        if quality_field == '4k' or quality_field == '2160p' or quality_field == 'uhd':
            q_score = 4
        elif quality_field == '1080p':
            q_score = 3
        elif quality_field == '720p':
            q_score = 2
        elif quality_field in ('480p', '360p', 'sd'):
            q_score = 1
        
        # Fallback: parseaza text doar daca quality_field nu a dat un scor
        if q_score == 0:
            clean_text = text_combined.replace('ds4k', '').replace('sdr4k', '').replace('hdr4k', '').replace('4khdhub', '')
            res_count = sum(1 for r in ['2160p', '1080p', '720p', '480p', '360p'] if r in text_combined)
            if re.search(r'(?:^|[\.\-\s_])4k(?:$|[\.\-\s_])', clean_text) and '2160p' not in text_combined:
                res_count += 1
            if res_count >= 2:
                if '2160p' in text_combined or re.search(r'(?:^|[\.\-\s_])4k(?:$|[\.\-\s_])', clean_text):
                    q_score = 4
                elif '1080p' in text_combined:
                    q_score = 3
                elif '720p' in text_combined:
                    q_score = 2
                else:
                    q_score = 1
            elif '2160p' in text_combined or re.search(r'(?:^|[\.\-\s_])4k(?:$|[\.\-\s_])', clean_text):
                q_score = 4
            elif '1080p' in text_combined:
                q_score = 3
            elif '720p' in text_combined:
                q_score = 2
            elif '480p' in text_combined or '360p' in text_combined:
                q_score = 1

        group = ''
        release = q_score
        if trash:
            _info = s.get('info')
            if isinstance(_info, dict):
                group = _info.get('releaseGroup') or ''
            if not group:
                group = _extract_release_group(s.get('name') or '')
            release = _release_score(text_combined, q_score, group)

        source_rank = _SOURCE_SORT_RANK.get(_stream_source_kind(s), 0)

        # Marime MB
        size_mb = 0.0
        size_field = s.get('size', '')
        if size_field and isinstance(size_field, str):
            match = re.search(r'([\d.,]+)\s*(TB|GB|GIB|MB|MIB)', size_field, re.IGNORECASE)
            if match:
                try:
                    val = float(match.group(1).replace(',', '.'))
                    unit = match.group(2).upper()
                    if 'TB' in unit: size_mb = val * 1024 * 1024
                    elif 'GB' in unit or 'GIB' in unit: size_mb = val * 1024
                    else: size_mb = val
                except: pass
        
        if size_mb == 0:
            for pattern in [r'\|\s*([\d.,]+)\s*(tb|gb|gib|mb|mib)', r'\[([\d.,]+)\s*(tb|gb|gib|mb|mib)\]', r'([\d.,]+)\s*(tb|gb|gib|mb|mib)(?:\s|$|\|)']:
                match = re.search(pattern, name_lower)
                if match:
                    try:
                        val = float(match.group(1).replace(',', '.'))
                        unit = match.group(2).upper()
                        if 'TB' in unit: size_mb = val * 1024 * 1024
                        elif 'G' in unit: size_mb = val * 1024
                        else: size_mb = val
                        break
                    except: continue
        
        # Seeders extraction
        seeders = 0
        info_dict = s.get('info', {})
        if isinstance(info_dict, dict):
            try: seeders = int(info_dict.get('seeders', 0))
            except: pass
        if seeders == 0:
            m = re.search(r'(?:👤|👥|S:)\s*(\d+)', name_lower + ' ' + title_lower)
            if m: seeders = int(m.group(1))

        # NZB: mai nou = mai bine; varsta necunoscuta coboara
        freshness = 0
        if trash and isinstance(s.get('usenet'), dict):
            try:
                age_days = int(info_dict.get('age_days', -1)) if isinstance(info_dict, dict) else -1
            except (TypeError, ValueError):
                age_days = -1
            freshness = -age_days if age_days >= 0 else -99999

        # Group Score pt Setari (4 categorii: HTTP / AIO / Stremio / P2P)
        cat = classify_stream_source(s)
        is_cached = isinstance(info_dict, dict) and info_dict.get('is_cached', False)
        # Usenet si EasyNews se redau direct, deci nu au ce cauta la uncached.
        _pid_l = str(s.get('provider_id', '')).lower()
        _svc_l = str(info_dict.get('debrid_service', '')).lower() if isinstance(info_dict, dict) else ''
        if _pid_l == 'usenet_nzb' or _svc_l == 'easynews':
            is_cached = True

        if tiers:
            n = len(tiers)
            for ti, tier in enumerate(tiers):
                if _tier_matches(tier, cat, is_cached):
                    g_score = n - 1 - ti
                    # AIO Original group: quality > size inside.
                    if tier == 'aio_orig':
                        return (g_score, q_score, source_rank, size_mb, seeders)
                    if trash:
                        return (g_score, q_score, release, freshness, size_mb, seeders)
                    return (g_score, q_score, source_rank, size_mb, seeders)
            if trash:
                return (0, q_score, release, freshness, size_mb, seeders)
            return (0, q_score, source_rank, size_mb, seeders)

        if trash:
            return (0, q_score, release, freshness, size_mb, seeders)
        return (0, q_score, source_rank, size_mb, seeders)

    streams.sort(key=get_sort_key, reverse=True)
    return streams


# English metadata.
def get_english_metadata(tmdb_id, content_type, season=None, episode=None):
    eng_title = ""
    eng_tvshowtitle = ""
    found_imdb_id = ""
    show_parent_imdb_id = ""
    
    try:
        if content_type == 'movie':
            url = f"{BASE_URL}/movie/{tmdb_id}?api_key={API_KEY}&language=en-US&append_to_response=external_ids"
            data = get_json(url)
            eng_title = data.get('title', '')
            found_imdb_id = data.get('imdb_id') or data.get('external_ids', {}).get('imdb_id', '')
        else:
            url_show = f"{BASE_URL}/tv/{tmdb_id}?api_key={API_KEY}&language=en-US&append_to_response=external_ids"
            data_show = get_json(url_show)
            eng_tvshowtitle = data_show.get('name', '')
            show_parent_imdb_id = data_show.get('external_ids', {}).get('imdb_id', '')
            
            if season and episode:
                url_ep = f"{BASE_URL}/tv/{tmdb_id}/season/{season}/episode/{episode}?api_key={API_KEY}&language=en-US&append_to_response=external_ids"
                data_ep = get_json(url_ep)
                eng_title = data_ep.get('name', '')
                ep_imdb = data_ep.get('external_ids', {}).get('imdb_id')
                if ep_imdb:
                    found_imdb_id = ep_imdb
                else:
                    if not found_imdb_id: 
                        found_imdb_id = show_parent_imdb_id

    except Exception as e:
        log(f"[PLAYER] Error fetching metadata: {e}", xbmc.LOGERROR)
        
    return eng_title, eng_tvshowtitle, found_imdb_id, show_parent_imdb_id


def get_filename_from_url(url, stream_title=''):
    try:
        if stream_title and len(stream_title) > 5 and '.' in stream_title:
            return stream_title
        
        clean = url.split('|')[0].split('?')[0]
        filename = urllib.parse.unquote(clean.split('/')[-1])
        return filename
    except:
        return ""


# Player class + monitor thread.
_active_player = None
_player_monitor = None

class TMDbPlayer(xbmc.Player):
    def __init__(self, tmdb_id, content_type, season=None, episode=None, title='', year='', tvshowtitle=''):
        super().__init__()
        self.tmdb_id = str(tmdb_id)
        self.content_type = content_type
        
        try: 
            self.season = int(season) if season else None
        except: 
            self.season = None
            
        try: 
            self.episode = int(episode) if episode else None
        except: 
            self.episode = None
        
        self.title = title
        self.year = str(year)
        self.tvshowtitle = tvshowtitle  # <--- AM ADAUGAT ASTA AICI
        
        self.playback_started = False
        self.user_stopped = False
        self.watched_marked = False
        self.playback_start_time = 0
        self.last_progress_sent = 0
        self.scrobble_threshold = 5.0
        
        # Last known position (updated each monitor iteration).
        self.last_known_position = 0
        self.last_known_total = 0
        
        # Data pentru Rollover Automat
        self.streams = None
        self.start_index = 0
        self.rollover_args = None
        self.rollover_triggered = False
        self.source_type = None
        self._playing_token = '{}:{}'.format(id(self), time.time())

    def _mark_own_playing(self):
        try:
            win = xbmcgui.Window(10000)
            win.setProperty('tmdbmovies.playing_token', self._playing_token)
            path = self.getPlayingFile() or ''
            if path:
                win.setProperty('tmdbmovies.playing_file', path)
        except Exception:
            pass

    def _clear_own_playing(self, force=False):
        try:
            if not force:
                try:
                    still_playing = bool(self.isPlaying())
                except Exception:
                    still_playing = False
                if still_playing:
                    return
            win = xbmcgui.Window(10000)
            if win.getProperty('tmdbmovies.playing_token') == self._playing_token:
                win.clearProperty('tmdbmovies.playing_token')
                try:
                    path = self.getPlayingFile() or ''
                except Exception:
                    path = ''
                if (not path or
                        win.getProperty('tmdbmovies.playing_file') == path):
                    win.clearProperty('tmdbmovies.playing_file')
        except Exception:
            pass

    def onAVStarted(self):
        _av_started_event.set()
        self._mark_own_playing()
        log("[PLAYER-CLASS] onAVStarted: Stream is playing stable.")
        self.playback_started = True
        self.playback_start_time = time.time()
        
        xbmc.PlayList(xbmc.PLAYLIST_VIDEO).clear()
        xbmc.PlayList(xbmc.PLAYLIST_MUSIC).clear()
        xbmc.executebuiltin('Playlist.Clear')
        
        def close_error_dialogs():
            for _ in range(40):
                xbmc.executebuiltin('Dialog.Close(okdialog,true)')
                xbmc.executebuiltin('Dialog.Close(progressdialog,true)')
                xbmc.executebuiltin('Dialog.Close(busydialog,true)')
                xbmc.executebuiltin('Dialog.Close(busydialognocancel,true)')
                xbmc.sleep(150)
        threading.Thread(target=close_error_dialogs, daemon=True).start()
        
        self._send_trakt_scrobble('start', 0)

    def onPlayBackError(self):
        log("[PLAYER-CLASS] onPlayBackError: Playback failed to start.")
        self._clear_own_playing(force=True)
        # Inchidem imediat dialogul de eroare Kodi INAINTE de rollover
        xbmc.executebuiltin('Dialog.Close(okdialog,true)')
        xbmc.executebuiltin('Dialog.Close(yesnodialog,true)')
        xbmc.executebuiltin('Dialog.Close(all,true)')
        self.trigger_rollover()

    def trigger_rollover(self, allow_started=False):
        if self.rollover_triggered or self.user_stopped:
            return
        if self.playback_started and not allow_started:
            return
        
        if not self.streams or self.rollover_args is None:
            return
        
        self.rollover_triggered = True
        
        source_prov = str(self.streams[self.start_index].get('provider_id', ''))
        is_p2p = source_prov.startswith('p2p_') or self.source_type == 'p2p'
        
        # P2P sources: no rollover, reopen sources window instead
        if is_p2p:
            log("[PLAYER-CLASS] P2P source blocked rollover, reopening sources window")
            xbmc.executebuiltin('Dialog.Close(all,true)')
            self._open_sources_window()
            return
        
        # Determine the current source's group type (same logic as play_with_rollover)
        current_is_aio = (not _is_usenet_stream(self.streams[self.start_index])
                          and classify_stream_source(self.streams[self.start_index]) in ('aio', 'stremio'))
        current_group = 'aio_stremio' if current_is_aio else 'http'
        
        # Scan forward for next source of the SAME group
        next_idx = -1
        for i in range(self.start_index + 1, len(self.streams)):
            prov = str(self.streams[i].get('provider_id', ''))
            if prov.startswith('p2p_'):
                continue
            s_aio = (not _is_usenet_stream(self.streams[i])
                     and classify_stream_source(self.streams[i]) in ('aio', 'stremio'))
            s_group = 'aio_stremio' if s_aio else 'http'
            if s_group == current_group:
                next_idx = i
                break
        
        if next_idx >= 0:
            log(f"[PLAYER-CLASS] Auto-Rollover triggered: trying source {next_idx + 1}")
            xbmc.executebuiltin('Dialog.Close(all,true)')
            
            t = threading.Thread(target=play_with_rollover, args=(
                self.streams, next_idx, self.tmdb_id, self.content_type, 
                self.season, self.episode, *self.rollover_args
            ), kwargs={'from_resolve': True, 'seek_override': getattr(self, 'seek_override', None)})
            t.daemon = True
            t.start()
        else:
            log("[PLAYER-CLASS] Rollover failed: No more sources of the same type.")
            xbmcgui.Dialog().notification("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", "No source could be played", TMDbmovies_ICON)
            xbmc.executebuiltin('Dialog.Close(all,true)')
    
    def _open_sources_window(self):
        """Reopen the sources window after P2P cancel"""
        global _saved_window_items, _saved_meta_dict, _saved_filtered_streams
        if not _saved_window_items or not _saved_filtered_streams:
            return
        try:
            from resources.lib.playback.results_window import ResultsWindow
            win = ResultsWindow('results.xml', ADDON.getAddonInfo('path'), 'Default', '1080i',
                               results=_saved_window_items, meta=_saved_meta_dict)
            _show_modal_abortable(win)
            selected_data = win.selected
            selected_index = getattr(win, 'selected_index', -1)
            win_override = getattr(win, 'seek_override', None)
            del win
            
            if selected_data and self.rollover_args:
                i = _resolve_selected_index(selected_index, selected_data, _saved_filtered_streams)
                if i >= 0:
                    self.rollover_triggered = False
                    info_tag, unique_ids, art, properties, resume_time = self.rollover_args
                    t = threading.Thread(target=play_with_rollover, args=(
                        _saved_filtered_streams, i, self.tmdb_id, self.content_type,
                        self.season, self.episode, info_tag, unique_ids, art, properties, resume_time
                    ), kwargs={'from_resolve': True,
                               'seek_override': win_override or getattr(self, 'seek_override', None)})
                    t.daemon = True
                    t.start()
                    return
        except Exception as e:
            log(f"[PLAYER-CLASS] Error reopening sources window: {e}")

    def onPlayBackStopped(self):
        log(f"[PLAYER-CLASS] onPlayBackStopped called")
        self._clear_own_playing(force=True)
        self.user_stopped = True

    def onPlayBackEnded(self):
        log("[PLAYER-CLASS] onPlayBackEnded called")
        self._clear_own_playing(force=True)
        self.watched_marked = True
        # Nu facem nimic aici - monitorul se ocupa

    def onPlayBackPaused(self):
        try:
            curr = self.getTime()
            total = self.getTotalTime()
        except:
            curr, total = 0, 0
        try:
            progress = (curr / total) * 100 if total > 0 else 0
        except:
            progress = 0
        log(f"[PLAYER-CLASS] onPlayBackPaused at {progress:.1f}%")
        self._send_trakt_scrobble('pause', progress, duration_seconds=total, position_seconds=curr)

    def onPlayBackResumed(self):
        try:
            curr = self.getTime()
            total = self.getTotalTime()
        except:
            curr, total = 0, 0
        try:
            progress = (curr / total) * 100 if total > 0 else 0
        except:
            progress = 0
        log(f"[PLAYER-CLASS] onPlayBackResumed at {progress:.1f}%")
        self._send_trakt_scrobble('resume', progress, duration_seconds=total, position_seconds=curr)

    def _send_trakt_scrobble(self, action, progress, duration_seconds=0, position_seconds=0, watched=None, watched_threshold=None):
        try:
            from resources.lib.providers.watched_provider import dispatch_scrobble
            dispatch_scrobble(action, self.tmdb_id, self.content_type, self.season, self.episode, progress,
                              duration_seconds=duration_seconds, position_seconds=position_seconds,
                              watched=watched, watched_threshold=watched_threshold)
        except: 
            pass


NEXT_EP_INFO_PROP = 'tmdbmovies.next_ep_info'


def _next_episode_job_payload(player_instance):
    """Snapshot for the next-episode jobs (ghost scrape / prep / season warm).

    They run in the service: Kodi waits at the end of the play invocation for
    every thread of its interpreter, so a scrape or VFS prep thread here kept
    the reusable invoker busy during the last minutes of an episode (and a
    stop in that window delayed the list re-list).
    """
    link = ''
    try:
        link = str(xbmc.Player().getPlayingFile() or '')
    except Exception:
        link = ''
    return {
        'tmdb_id': str(getattr(player_instance, 'tmdb_id', '') or ''),
        'season': getattr(player_instance, 'season', None),
        'episode': getattr(player_instance, 'episode', None),
        'title': getattr(player_instance, 'title', ''),
        'year': getattr(player_instance, 'year', ''),
        'tvshowtitle': getattr(player_instance, 'tvshowtitle', ''),
        'prev_quality': getattr(player_instance, 'prev_quality', ''),
        'prev_group': getattr(player_instance, 'prev_group', ''),
        'prev_is_sdr': getattr(player_instance, 'prev_is_sdr', True),
        'prev_debrid': getattr(player_instance, 'prev_debrid', ''),
        'prev_provider': getattr(player_instance, 'prev_provider', ''),
        'prev_codec': getattr(player_instance, 'prev_codec', ''),
        'prev_source': getattr(player_instance, 'prev_source', ''),
        'prev_ctx': getattr(player_instance, 'prev_ctx', None) or {},
        'link': link,
        'grace': 90.0,
    }


def _submit_next_episode_job(kind, payload):
    """Hand a next-episode job to the service (False -> caller runs it locally)."""
    try:
        from resources.lib.playback import post_stop_prompt as _psp
        return bool(_psp.submit_next_episode_job(kind, payload))
    except Exception:
        return False


class _NextEpisodeStub(object):
    """Player stand-in for the next-episode jobs running in the service."""

    _ATTRS = ('tmdb_id', 'season', 'episode', 'title', 'year', 'tvshowtitle',
              'prev_quality', 'prev_group', 'prev_is_sdr', 'prev_debrid',
              'prev_provider', 'prev_codec', 'prev_source', 'prev_ctx')

    def __init__(self, data):
        data = data or {}
        for key in self._ATTRS:
            setattr(self, key, data.get(key))
        self._link = str(data.get('link') or '')
        try:
            self._grace = float(data.get('grace') or 90.0)
        except Exception:
            self._grace = 90.0
        self._last_alive = time.time()
        self._next_ep_info = None

    @property
    def next_ep_info(self):
        if self._next_ep_info:
            return self._next_ep_info
        try:
            raw = xbmcgui.Window(10000).getProperty(NEXT_EP_INFO_PROP) or ''
            if raw:
                info = json.loads(raw)
                if isinstance(info, dict) and info:
                    return info
        except Exception:
            pass
        return None

    @next_ep_info.setter
    def next_ep_info(self, value):
        self._next_ep_info = value
        try:
            xbmcgui.Window(10000).setProperty(NEXT_EP_INFO_PROP,
                                              json.dumps(value or {}, default=str))
        except Exception:
            pass

    def isPlaying(self):
        """Our episode is playing, or it just ended (skip-outro -> end).

        A short grace after the end lets the prep finish while the post-stop
        binge prompt is on screen; a different video playing aborts it.
        getPlayingFile() is only called while the player is playing (it raises
        "Kodi is not playing any file" otherwise, which Kodi logs as an error).
        """
        try:
            player = xbmc.Player()
            playing = bool(player.isPlaying())
        except Exception:
            return False
        if not playing:
            return (time.time() - self._last_alive) < self._grace
        cur = ''
        try:
            cur = str(player.getPlayingFile() or '')
        except Exception:
            cur = ''
        if not self._link or not cur:
            self._last_alive = time.time()
            return True
        if cur.split('|', 1)[0] == self._link.split('|', 1)[0]:
            self._last_alive = time.time()
            return True
        return False


def make_next_episode_stub(payload):
    return _NextEpisodeStub(payload)


def _warmup_next_season(player):
    try:
        from resources.lib.api.tmdb_api import get_smart_season_details
        if getattr(player, 'season', None) is None:
            return
        try:
            get_smart_season_details(player.tmdb_id, int(player.season))
        except:
            pass
        try:
            get_smart_season_details(player.tmdb_id, int(player.season) + 1)
        except:
            pass
    except:
        pass


def _warm_upnext_lists():
    """Pre-render both Up Next lists (provider + TMDb) while the film plays.

    Local fallback only: normally the service runs this (_prebuild_both_variants
    via post_stop_prompt.submit_upnext_job), because Kodi waits at the end of
    the play invocation for every thread of its interpreter - a prebuild thread
    here kept the reusable invoker busy for ~8 s around 90%, and a stop in that
    window delayed the list re-list.
    """
    try:
        from resources.lib.providers.watched_provider import _prebuild_upnext_cache
        _variants = ['provider']
        try:
            if (ADDON.getSetting('tmdb_upnext_enabled') or 'true') != 'false':
                _variants.append('tmdb')
        except Exception:
            _variants.append('tmdb')
        try:
            from resources.lib.core.list_render import get_last_upnext_variant
            _vis = get_last_upnext_variant()
        except Exception:
            _vis = ''
        if _vis in _variants:
            _variants = [_vis] + [v for v in _variants if v != _vis]
        for _v in _variants:
            try:
                _prebuild_upnext_cache('', 0.0, warm_only=False, variant=_v)
            except Exception:
                pass
    except Exception:
        pass


def _silent_scrape_next_episode(player):
    """
    Background worker invizibil. Cauta sezonul/episodul urmator si face 
    scrape la surse fara a deschide nicio fereastra pe ecran.
    """
    try:
        from resources.lib.api.tmdb_api import get_smart_season_details, get_tmdb_item_details
        from resources.lib.core.cache import MainCache
        from resources.lib.playback.scraper import get_stream_data
        
        tmdb_id = player.tmdb_id
        curr_s = player.season
        curr_e = player.episode
        
        show_details = get_tmdb_item_details(tmdb_id, 'tv')
        if not show_details: return
        
        show_title = show_details.get('name', 'Unknown')
        imdb_id = show_details.get('external_ids', {}).get('imdb_id', f"tmdb:{tmdb_id}")
        from resources.lib.core.config import BACKDROP_BASE, IMG_BASE
        show_fanart = f"{BACKDROP_BASE}{show_details.get('backdrop_path', '')}" if show_details.get('backdrop_path') else ''
        # Construim link-ul complet pentru logo
        show_logo = f"{IMG_BASE}{show_details.get('clearlogo', '')}" if show_details.get('clearlogo') else ''
        
        # 1. Cautam episodul urmator logic
        season_data = get_smart_season_details(tmdb_id, curr_s)
        next_s = curr_s
        next_e = curr_e + 1
        next_title = ""
        found = False
        
        import datetime
        today = datetime.date.today()
        
        if season_data:
            for ep in season_data.get('episodes', []):
                if int(ep.get('episode_number', 0)) == next_e:
                    air_date_str = ep.get('air_date', '')
                    if air_date_str:
                        try:
                            parts = str(air_date_str).split('-')
                            if datetime.date(int(parts[0]), int(parts[1]), int(parts[2])) > today:
                                log(f"[AUTO-SCRAPE] Episodul S{next_s:02d}E{next_e:02d} NU e lansat inca. Abort.")
                                return # Ne oprim complet, fereastra YES/NO nu va mai aparea
                        except: pass
                    else:
                        log(f"[AUTO-SCRAPE] Episodul S{next_s:02d}E{next_e:02d} nu are data (TBA). Abort.")
                        return

                    next_title = ep.get('name', f"Episode {next_e}")
                    found = True
                    break
                    
        # Daca nu e in sezonul curent, verificam sezonul urmator, episodul 1
        if not found:
            next_s = curr_s + 1
            next_e = 1
            next_season_data = get_smart_season_details(tmdb_id, next_s)
            if next_season_data:
                for ep in next_season_data.get('episodes', []):
                    if int(ep.get('episode_number', 0)) == next_e:
                        air_date_str = ep.get('air_date', '')
                        if air_date_str:
                            try:
                                parts = str(air_date_str).split('-')
                                if datetime.date(int(parts[0]), int(parts[1]), int(parts[2])) > today:
                                    log(f"[AUTO-SCRAPE] Sezonul urmator NU e lansat inca. Abort.")
                                    return
                            except: pass
                        else:
                            return

                        next_title = ep.get('name', f"Episode 1")
                        found = True
                        break
                        
        if not found:
            log("[AUTO-SCRAPE] Niciun episod urmator gasit (Final de serial).")
            return
            
        log(f"[AUTO-SCRAPE] UP NEXT: S{next_s:02d}E{next_e:02d} - {next_title}")
        # Salvam info in player ca sa stie dialogul de la final ce sa afiseze
        player.next_ep_info = {
            'season': next_s, 'episode': next_e, 'title': next_title, 
            'show_title': show_title, 'fanart': show_fanart, 'clearlogo': show_logo
        }
        
        # 2. Verificam daca nu a fost deja dat scrape manual inainte
        search_id = f"src_{tmdb_id}_tv_s{next_s}e{next_e}"
        cache_db = MainCache()
        cached_streams, _, _, _, _ = cache_db.get_source_cache(search_id)
        
        if cached_streams:
            log("[AUTO-SCRAPE] Sursele sunt deja in cache. Ne oprim aici.")
            return
            
        # 3. Aflam providerii activi
        active_providers = []
        http_master_enabled = ADDON.getSetting('enable_http_scrapers') == 'true'
        p2p_master_enabled = ADDON.getSetting('enable_p2p_providers') == 'true'
        debrid_ids = ['aiostreams', 'torrentio', 'mediafusion', 'comet', 'meteor', 'torz', 'usenet', 'easynewspp', 'easynews_direct', 'usenet_nzb', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5']
        p2p_ids = ['p2p_yts', 'p2p_torrentio', 'p2p_comet', 'p2p_mediafusion', 'p2p_filelist', 'p2p_speedapp', 'p2p_seedpool', 'p2p_knaben', 'p2p_thepiratebay', 'p2p_claw', 'p2p_till', 'p2p_vela', 'p2p_viptorrent', 'p2p_torz', 'p2p_custom1', 'p2p_custom2', 'p2p_custom3', 'p2p_custom4', 'p2p_custom5']
        for pid in ALL_KNOWN_PROVIDERS:
            is_enabled = ADDON.getSetting(f'use_{pid}') == 'true' or (pid == 'aiostreams' and ADDON.getSetting('aiostreams') == 'true')
            if not is_enabled or not _provider_ready(pid):
                continue
            if pid in debrid_ids:
                active_providers.append(pid)
            elif pid in p2p_ids:
                if p2p_master_enabled:
                    active_providers.append(pid)
            else:
                if http_master_enabled:
                    active_providers.append(pid)

        # Functie fantoma (Mock) pentru a bloca deschiderea dialogului de progres!
        def dummy_progress(percent, text): return True
            
        log("[AUTO-SCRAPE] Incepe Scraping-ul Invizibil in Background...")
        streams, new_error, new_empty, canceled = get_stream_data(
            imdb_id, 'tv', next_s, next_e, 
            progress_callback=dummy_progress, 
            target_providers=active_providers,
            tmdb_id=tmdb_id
        )
        
        if streams:
            try: dur = int(ADDON.getSetting('cache_sources_duration'))
            except: dur = 24
            cache_db.set_source_cache(search_id, streams, new_error, new_empty, active_providers, dur)
            log(f"[AUTO-SCRAPE] Gata! Am stocat {len(streams)} surse pentru vizionare instantanee.")
        else:
            log("[AUTO-SCRAPE] Nicio sursa gasita in background.")
            
    except Exception as e:
        log(f"[AUTO-SCRAPE] Error Fatala: {e}", xbmc.LOGERROR)


def _next_prep_path():
    try:
        from resources.lib.core.config import ADDON_DATA_DIR
        return os.path.join(ADDON_DATA_DIR, NEXT_PREP_FILE)
    except Exception:
        return ''


def _write_next_prep(payload):
    path = _next_prep_path()
    if not path:
        return False
    try:
        temp = path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle)
        os.replace(temp, path)
        try:
            xbmcgui.Window(10000).setProperty(NEXT_PREP_PROP, str(payload.get('at') or time.time()))
        except Exception:
            pass
        return True
    except Exception as err:
        log('[BINGE-PREP] write error: %s' % str(err)[:100])
        return False


def load_next_prep(tmdb_id, season, episode):
    """The next episode prepared during playback, if it is still valid."""
    try:
        path = _next_prep_path()
        if not path or not os.path.exists(path):
            return None
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        if not isinstance(payload, dict):
            return None
        if str(payload.get('tmdb_id') or '') != str(tmdb_id or ''):
            return None
        if int(payload.get('season')) != int(season) or int(payload.get('episode')) != int(episode):
            return None
        if time.time() - float(payload.get('at') or 0) > NEXT_PREP_MAX_AGE:
            return None
        streams = payload.get('streams') or []
        index = int(payload.get('start_index') or 0)
        if not streams or index < 0 or index >= len(streams):
            return None
        if not payload.get('info_tag'):
            return None
        return payload
    except Exception:
        return None


def _clear_next_prep():
    try:
        path = _next_prep_path()
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
    try:
        xbmcgui.Window(10000).clearProperty(NEXT_PREP_PROP)
    except Exception:
        pass


def _prepared_stream_index(streams, prep):
    """Index of the prepared source inside the (re-sorted) list, or -1."""
    try:
        nzb_url = prep.get('nzb_url') or ''
        name = prep.get('name') or ''
        pid = str(prep.get('provider_id') or '')
        if nzb_url:
            for index, stream in enumerate(streams):
                if ((stream.get('usenet') or {}).get('nzb_url') or '') == nzb_url:
                    return index
        if name:
            for index, stream in enumerate(streams):
                if (stream.get('name') or '') == name and (
                        not pid or str(stream.get('provider_id') or '') == pid):
                    return index
    except Exception:
        pass
    return -1


def _next_prep_prev(player_instance):
    return {
        'quality': getattr(player_instance, 'prev_quality', ''),
        'group': getattr(player_instance, 'prev_group', ''),
        'is_sdr': getattr(player_instance, 'prev_is_sdr', True),
        'debrid': getattr(player_instance, 'prev_debrid', ''),
        'provider': getattr(player_instance, 'prev_provider', ''),
        'codec': getattr(player_instance, 'prev_codec', ''),
        'source': getattr(player_instance, 'prev_source', ''),
        'ctx': getattr(player_instance, 'prev_ctx', None) or {},
    }


def _build_next_play_meta(tmdb_id, season, episode, n_info):
    """info_tag / art / ids for the next episode, built ahead of the click."""
    n_info = n_info or {}
    poster_url = 'DefaultVideo.png'
    details = None
    try:
        from resources.lib.api.tmdb_api import get_tmdb_item_details
        details = get_tmdb_item_details(str(tmdb_id), 'tv')
    except Exception:
        details = None
    final_imdb_id = ''
    show_title = n_info.get('show_title') or ''
    year = ''
    meta = {'title': n_info.get('title') or show_title, 'plot': '', 'rating': 0.0, 'votes': 0}
    fanart = n_info.get('fanart') or ''
    clearlogo = n_info.get('clearlogo') or ''
    try:
        if details:
            if details.get('name'):
                show_title = details['name']
            if details.get('poster_path'):
                poster_url = 'https://image.tmdb.org/t/p/w500%s' % details['poster_path']
            ext = details.get('external_ids') or {}
            final_imdb_id = ext.get('imdb_id') or details.get('imdb_id') or ''
            if final_imdb_id and not str(final_imdb_id).startswith('tt'):
                final_imdb_id = ''
            if details.get('first_air_date'):
                year = str(details['first_air_date'])[:4]
            if details.get('backdrop_path'):
                fanart = 'https://image.tmdb.org/t/p/w1280%s' % details['backdrop_path']
            if details.get('clearlogo'):
                clearlogo = 'https://image.tmdb.org/t/p/w500%s' % details['clearlogo']
            meta['plot'] = details.get('overview') or ''
            meta['rating'] = details.get('vote_average') or 0.0
            meta['votes'] = details.get('vote_count') or 0
            if details.get('genres'):
                meta['genre'] = [g.get('name') for g in details['genres'] if g.get('name')]
            if details.get('networks'):
                meta['studio'] = [n.get('name') for n in details['networks'] if n.get('name')]
            if details.get('tagline'):
                meta['tagline'] = details['tagline']
            rt = details.get('runtime')
            if rt:
                try:
                    meta['duration'] = int(rt) * 60
                except Exception:
                    pass
            elif details.get('episode_run_time'):
                try:
                    meta['duration'] = int(details['episode_run_time'][0]) * 60
                except Exception:
                    pass
    except Exception:
        pass
    try:
        from resources.lib.api.tmdb_api import get_smart_season_details
        season_data = get_smart_season_details(tmdb_id, season)
        if season_data:
            for ep in season_data.get('episodes', []):
                if int(ep.get('episode_number', -1)) == int(episode):
                    if ep.get('name'):
                        meta['title'] = ep['name']
                    if ep.get('overview'):
                        meta['plot'] = ep['overview']
                    if ep.get('vote_average'):
                        meta['rating'] = ep['vote_average']
                    if ep.get('runtime'):
                        try:
                            meta['duration'] = int(ep['runtime']) * 60
                        except Exception:
                            pass
                    if ep.get('air_date'):
                        meta['premiered'] = ep['air_date']
                    break
    except Exception:
        pass
    title = meta.get('title') or n_info.get('title') or show_title
    info_tag = {
        'title': title,
        'mediatype': 'episode',
        'year': int(year) if str(year).isdigit() else 0,
        'plot': meta.get('plot') or '',
        'rating': float(meta.get('rating') or 0.0),
        'votes': int(meta.get('votes') or 0),
        'tvshowtitle': show_title,
        'season': int(season),
        'episode': int(episode),
    }
    for key in ('genre', 'studio', 'premiered', 'mpaa', 'tagline', 'duration'):
        if meta.get(key):
            info_tag[key] = meta[key]
    if final_imdb_id:
        info_tag['imdbnumber'] = final_imdb_id
    unique_ids = {'tmdb': str(tmdb_id)}
    if final_imdb_id:
        unique_ids['imdb'] = final_imdb_id
    art = {'poster': poster_url, 'thumb': poster_url}
    if fanart:
        art['fanart'] = fanart
    if clearlogo:
        art['clearlogo'] = clearlogo
        art['tvshow.clearlogo'] = clearlogo
    properties = {'tmdb_id': str(tmdb_id)}
    if final_imdb_id:
        properties['tvshow.imdb_id'] = final_imdb_id
        properties['imdb_id'] = final_imdb_id
        properties['ImdbNumber'] = final_imdb_id
    return {'info_tag': info_tag, 'unique_ids': unique_ids, 'art': art,
            'properties': properties}


def _preprepare_next_episode(player_instance):
    """Prepare the next episode's source while the current one is still playing.

    Runs once after the watched threshold: tries the current pack first, then
    the cached sources the ghost scraper already stored. The VFS plan is built
    without activating it, so the playing source keeps the VFS; clicking
    Auto-Play only activates the ready plan and starts at once.
    """
    started = time.time()
    try:
        if ADDON.getSetting('auto_scrape_next_episode') == 'false':
            return
        tmdb_id = str(getattr(player_instance, 'tmdb_id', '') or '')
        if not tmdb_id:
            return
        info = None
        wait_end = time.time() + 90.0
        while time.time() < wait_end:
            if kodi_abort_requested() or not player_instance.isPlaying():
                return
            info = getattr(player_instance, 'next_ep_info', None)
            if info:
                break
            xbmc.sleep(500)
        if not info:
            return
        try:
            next_s = int(info.get('season'))
            next_e = int(info.get('episode'))
        except (TypeError, ValueError):
            return
        log('[BINGE-PREP] start S%02dE%02d (from S%sE%s)'
            % (next_s, next_e, getattr(player_instance, 'season', '?'),
               getattr(player_instance, 'episode', '?')))

        def _still_playing():
            try:
                if kodi_abort_requested() or not player_instance.isPlaying():
                    return False
            except Exception:
                return False
            return True

        def _publish(streams, index, kind, prepared, nzb_url='', name='',
                     provider_id='', quality='', indexer='', size=0):
            meta = _build_next_play_meta(tmdb_id, next_s, next_e, info)
            payload = {
                'at': time.time(),
                'tmdb_id': tmdb_id,
                'season': next_s,
                'episode': next_e,
                'streams': streams,
                'start_index': int(index),
                'kind': kind,
                'prepared': bool(prepared),
                'nzb_url': nzb_url,
                'name': name,
                'provider_id': provider_id,
                'quality': quality,
                'indexer': indexer,
                'size': int(size or 0),
                'prev': _next_prep_prev(player_instance),
            }
            payload.update(meta)
            if _write_next_prep(payload):
                log('[BINGE-PREP] S%02dE%02d ready in %.1fs (%s, prepared=%s, source=%s)'
                    % (next_s, next_e, time.time() - started, kind, prepared,
                       (name or '')[:60]))

        # 1. The release that is playing now, when it is a pack (or an open pack guess).
        try:
            import json as _pj
            from resources.lib.usenet import config as _pc
            cur = _pj.loads(xbmcgui.Window(10000).getProperty('tmdbmovies.usenet_continue') or '{}')
            cur_url = cur.get('url') or ''
            if cur_url and str(cur.get('tmdb') or '') == tmdb_id:
                key = _pc.nzb_key(cur_url)
                record = _pc.release_records().get(key) or {}
                pair = 'S%02dE%02d' % (next_s, next_e)
                if record.get('pack') and (pair in (record.get('per_episode') or {})
                                           or record.get('open_pack')):
                    path = _pc.nzb_path(key)
                    if path and os.path.exists(path):
                        from resources.lib.usenet import vfs as _vfs
                        if _vfs.enabled() and _vfs.available():
                            log('[BINGE-PREP] trying the current pack for S%02dE%02d' % (next_s, next_e))
                            url, why, _retry = _vfs.prepare_stream(
                                cur_url, season=next_s, episode=next_e,
                                should_continue=_still_playing, activate=False,
                                indexer_name=cur.get('indexer') or '')
                            if url:
                                record2 = _pc.release_records().get(key) or record
                                stream = _pack_stream_dict(cur, record2, next_s, next_e)
                                if stream:
                                    _publish([stream], 0, 'pack', True, nzb_url=cur_url,
                                             name=stream.get('name') or '',
                                             provider_id='usenet_nzb',
                                             quality=stream.get('quality') or '',
                                             indexer=stream.get('server') or '',
                                             size=int((stream.get('usenet') or {}).get('size') or 0))
                                    return
                            else:
                                log('[BINGE-PREP] current pack did not open S%02dE%02d: %s'
                                    % (next_s, next_e, str(why)[:100]))
                                if ('could not be located' in str(why).lower()
                                        or 'not carry' in str(why).lower()):
                                    _clear_pack_open({'usenet': {'nzb_url': cur_url}})
        except Exception as pack_err:
            log('[BINGE-PREP] pack prep error: %s' % str(pack_err)[:120])

        # 2. Cached sources for the next episode (the ghost scraper at 80%).
        try:
            cache = MainCache()
            search_id = 'src_%s_tv_s%de%d' % (tmdb_id, next_s, next_e)
            cached = None
            cache_end = time.time() + 120.0
            while time.time() < cache_end:
                if not _still_playing():
                    return
                try:
                    cached, _, _, _, _ = cache.get_source_cache(search_id)
                except Exception:
                    cached = None
                if cached:
                    break
                xbmc.sleep(1000)
            if not cached:
                log('[BINGE-PREP] no cached sources yet for S%02dE%02d' % (next_s, next_e))
                return
            active_providers = []
            http_master_enabled = ADDON.getSetting('enable_http_scrapers') == 'true'
            p2p_master_enabled = ADDON.getSetting('enable_p2p_providers') == 'true'
            debrid_ids = ['aiostreams', 'torrentio', 'mediafusion', 'comet', 'meteor', 'torz', 'usenet', 'easynewspp', 'easynews_direct', 'usenet_nzb', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5']
            p2p_ids = ['p2p_yts', 'p2p_torrentio', 'p2p_comet', 'p2p_mediafusion', 'p2p_filelist', 'p2p_speedapp', 'p2p_seedpool', 'p2p_knaben', 'p2p_thepiratebay', 'p2p_claw', 'p2p_till', 'p2p_vela', 'p2p_viptorrent', 'p2p_torz', 'p2p_custom1', 'p2p_custom2', 'p2p_custom3', 'p2p_custom4', 'p2p_custom5']
            for pid in ALL_KNOWN_PROVIDERS:
                is_enabled = ADDON.getSetting(f'use_{pid}') == 'true' or (pid == 'aiostreams' and ADDON.getSetting('aiostreams') == 'true')
                if not is_enabled or not _provider_ready(pid):
                    continue
                if pid in debrid_ids:
                    active_providers.append(pid)
                elif pid in p2p_ids:
                    if p2p_master_enabled:
                        active_providers.append(pid)
                else:
                    if http_master_enabled:
                        active_providers.append(pid)
            streams = []
            for stream in cached:
                s_pid = stream.get('provider_id')
                if not s_pid:
                    s_pid = get_fallback_provider_id(stream.get('name', ''))
                if s_pid and s_pid not in active_providers:
                    continue
                streams.append(stream)
            if not streams:
                log('[BINGE-PREP] cached sources for S%02dE%02d filtered out' % (next_s, next_e))
                return
            streams = deduplicate_streams(streams)
            streams = sort_streams_by_quality(streams)
            try:
                _inject_known_packs(streams, cache, tmdb_id, next_s, next_e)
            except Exception:
                pass
            filtered, _stats = filter_streams_for_display(streams)
            if not filtered:
                return
            prev = _next_prep_prev(player_instance)
            remaining = list(filtered)
            attempts = 0
            while remaining and attempts < 4:
                if not _still_playing():
                    return
                attempts += 1
                try:
                    index, _deferred = _pick_binge_index(
                        remaining, prev.get('quality', ''), prev.get('group', ''),
                        bool(prev.get('is_sdr', True)), prev.get('debrid', ''),
                        prev.get('provider', ''), prev.get('codec', ''),
                        prev.get('source', ''), prev.get('ctx') or None)
                except Exception:
                    index = -1
                if index < 0 or index >= len(remaining):
                    break
                cand = remaining[index]
                usenet_meta = cand.get('usenet') or {}
                nzb_url = usenet_meta.get('nzb_url') or ''
                if nzb_url:
                    try:
                        from resources.lib.usenet import vfs as _vfs
                        if not (_vfs.enabled() and _vfs.available()):
                            break
                        log('[BINGE-PREP] preparing cached source for S%02dE%02d (%d/%d)'
                            % (next_s, next_e, attempts, len(remaining)))
                        url, why, _retry = _vfs.prepare_stream(
                            nzb_url, season=next_s, episode=next_e,
                            should_continue=_still_playing, activate=False,
                            indexer_name=(usenet_meta.get('indexer')
                                          or cand.get('server') or ''))
                        if url:
                            _publish(remaining, index, 'usenet', True, nzb_url=nzb_url,
                                     name=cand.get('name') or '',
                                     provider_id=str(cand.get('provider_id') or 'usenet_nzb'),
                                     quality=cand.get('quality') or '',
                                     indexer=usenet_meta.get('indexer') or '',
                                     size=int(usenet_meta.get('size') or 0))
                            return
                        log('[BINGE-PREP] source failed to prepare: %s' % str(why)[:100])
                        if 'could not be located' in str(why).lower():
                            _clear_pack_open(cand)
                    except Exception as prep_err:
                        log('[BINGE-PREP] prepare error: %s' % str(prep_err)[:100])
                    remaining.pop(index)
                    continue
                _publish(remaining, index, 'source', False,
                         name=cand.get('name') or '',
                         provider_id=str(cand.get('provider_id') or ''),
                         quality=cand.get('quality') or '')
                return
        except Exception as cache_err:
            log('[BINGE-PREP] cached prep error: %s' % str(cache_err)[:120])
    except Exception as err:
        log('[BINGE-PREP] error: %s' % str(err)[:120])


def start_prepared_playback(payload, fallback_url=''):
    """Start the prepared next episode straight from the service (no new plugin invoker)."""
    try:
        try:
            xbmcgui.Window(10000).setProperty('tmdbmovies.binge_auto_next',
                                              json.dumps({'prev': payload.get('prev') or {}}))
        except Exception:
            pass

        def _run():
            _DIRECT_PLAY['on'] = True
            try:
                play_with_rollover(
                    payload.get('streams') or [], int(payload.get('start_index') or 0),
                    str(payload.get('tmdb_id')), 'tv',
                    int(payload.get('season')), int(payload.get('episode')),
                    payload.get('info_tag') or {}, payload.get('unique_ids') or {},
                    payload.get('art') or {}, payload.get('properties') or {}, 0)
            except Exception as err:
                log('[BINGE-PREP] direct playback error: %s' % str(err)[:120])
                if fallback_url:
                    try:
                        xbmc.executebuiltin('RunPlugin(%s)' % fallback_url)
                    except Exception:
                        pass
            finally:
                _DIRECT_PLAY['on'] = False

        threading.Thread(target=_run, name='tmdbmovies-next-play', daemon=True).start()
        return True
    except Exception as err:
        log('[BINGE-PREP] direct playback start failed: %s' % str(err)[:120])
        return False


def _pack_stream_dict(data, record, season, episode):
    """Stream dict for one episode of a pack already on disk (None if missing)."""
    try:
        pair = 'S%02dE%02d' % (int(season), int(episode))
        per_episode = (record or {}).get('per_episode') or {}
        size = int(per_episode.get(pair) or 0)
        size_text = ('%.2f GB' % (size / 1073741824.0)) if size >= 1073741824 else (
            ('%.0f MB' % (size / 1048576.0)) if size else '')
        try:
            total = int(data.get('size') or 0)
        except (TypeError, ValueError):
            total = 0
        total_text = ('%.2f GB' % (total / 1073741824.0)) if total >= 1073741824 else ''
        name = data.get('name') or 'Usenet pack'
        url = data.get('url') or ''
        return {
            'name': name,
            'title': name + (('\n' + size_text) if size_text else ''),
            'url': '',
            'quality': data.get('quality') or '',
            'size': size_text,
            'pack_size': total_text,
            'provider': 'NZB',
            'provider_id': 'usenet_nzb',
            'server': data.get('indexer') or 'Indexer',
            'info': {'indexer': data.get('indexer') or 'Indexer',
                     'quality': data.get('quality') or ''},
            'usenet': {'nzb_url': url, 'indexer': data.get('indexer') or 'Indexer',
                       'size': size},
            'direct': False,
            '_continue_pack': True,
        }
    except Exception:
        return None


def _upnext_update_in_flight():
    """True cit tim lista Up Next e pe cale sa fie randata sau rescrisa.

    Doua semnale, pentru ca niciunul singur nu acopera tot: `Container.IsUpdating`
    (Kodi are un `CGUIMediaWindow::GetDirectory` in curs pe container) si
    `tmdbmovies.prebuild_busy` (pre-randarea noastra tine randarea in asteptare).
    Orice eroare = False: nu blocam niciodata dialogul degeaba.
    """
    try:
        if xbmc.getCondVisibility('Container.IsUpdating'):
            return True
    except Exception:
        pass
    try:
        return (xbmcgui.Window(10000).getProperty('tmdbmovies.prebuild_busy') or '') == 'true'
    except Exception:
        return False


class AutoPlayWindow(xbmcgui.WindowXMLDialog):
    def __init__(self, *args, **kwargs):
        self.n_info = kwargs.get('n_info', {})
        self.action_result = 0 # 0 = Not Now, 1 = Auto-Play, 2 = Choose Source
        self._close_requested = False
        self.timer = 60 # De la cate secunde sa inceapa
        self.is_closed = False

    def onInit(self):
        # Transmitem datele catre XML
        self.setProperty('tmdbmovies.show_title', self.n_info.get('show_title', ''))
        self.setProperty('tmdbmovies.ep_label', f"S{self.n_info.get('season', 1):02d}E{self.n_info.get('episode', 1):02d} - {self.n_info.get('title', '')}")
        self.setProperty('tmdbmovies.fanart', self.n_info.get('fanart', ''))
        self.setProperty('tmdbmovies.clearlogo', self.n_info.get('clearlogo', ''))
        self.setProperty('tmdbmovies.next_ep_countdown', str(self.timer))
        
        # Start Countdown intr-un thread separat
        threading.Thread(target=self._start_countdown, daemon=True).start()

    def _start_countdown(self):
        while self.timer > 0 and not self.is_closed:
            self.setProperty('tmdbmovies.next_ep_countdown', str(self.timer))
            xbmc.sleep(1000)
            self.timer -= 1
            
        if not self.is_closed and self.timer <= 0:
            # MODIFICAT: Acum rezultatul este 0 (Nu Acum / Inchide), nu 1 (Auto-Play)
            self.action_result = 0 
            self.close()

    def onClick(self, controlId):
        if controlId == 3021:   # Auto-Play
            self.action_result = 1
            self.close()
        elif controlId == 3022: # Not Now
            self.action_result = 0
            self.close()
        elif controlId == 3023: # Choose Source
            self.action_result = 2
            self.close()

    def onAction(self, action):
        if action.getId() in (9, 10, 13, 92, 110): # Apasare pe butonul Back
            self.action_result = 0
            self.close()

    def close(self):
        """Inchide dialogul doar cind containerul nu mai are un update in curs.

        Toate cele patru iesiri (cele trei butoane, Back si numaratoarea inversa)
        trec pe aici. Dump-urile arata de fiecare data acelasi lucru: la ~20-100
        ms dupa ce dialogul de binge dispare, Kodi crapa in threadul "Thread
        waiting" al unui `CGUIMediaWindow::GetDirectory` (copie de std::string
        dintr-o lista nula, in zona `CDirectoryCache::SetDirectory`). Update-ul
        listei Up Next pornit la stop traieste 0.5-1.6s; daca dialogul se inchide
        peste el, threadul acela copiaza lista intr-o fereastra care tocmai se
        re-aranjeaza. Un dialog care mai sta 0.2-1s nu deranjeaza pe nimeni - un
        update de container retezat de inchiderea lui a crapat Kodi de fiecare
        data cind s-a suprapus.
        """
        if getattr(self, '_close_requested', False):
            return
        self._close_requested = True
        self.is_closed = True
        # Deferred: GUI thread must not sleep during a container update.
        if _upnext_update_in_flight():
            threading.Thread(target=self._close_when_idle, daemon=True).start()
        else:
            self._close_now()

    def _close_when_idle(self):
        for _ in range(20):
            if not _upnext_update_in_flight():
                break
            try:
                if kodi_abort_requested():
                    break
            except Exception:
                pass
            xbmc.sleep(100)
        self._close_now()

    def _close_now(self):
        try:
            super(AutoPlayWindow, self).close()
        except Exception:
            pass


def _monitor_session_key(player_instance):
    try:
        return '%s|%s|%s|%s' % (
            player_instance.tmdb_id or '', player_instance.content_type or '',
            player_instance.season if player_instance.season is not None else '',
            player_instance.episode if player_instance.episode is not None else '')
    except Exception:
        return ''


def _monitor_claim(player_instance):
    """Rezerva monitorul pentru acest item, vizibil si din alte procese.

    Plugin-ul ruleaza in cate un interpretor Python separat pentru fiecare
    invocare, deci `_player_monitor` (global de proces) nu poate vedea un al
    doilea monitor. Cand Kodi cheama de doua ori `mode=sources` pentru acelasi
    item (widget + click, sau dublu click), ambele procese porneau monitorul si
    la stop rulau DOUA cicluri complete: doua dialoguri de binge, doua marcaje,
    doua pre-randari care se calcau pe acelasi cache si doua refresh-uri.

    Returneaza (token, key) daca procesul curent poate porni monitorul, sau
    (None, key) daca alt proces il are deja (beat proaspat).
    """
    key = _monitor_session_key(player_instance)
    token = '%s-%s' % (os.getpid(), time.time_ns())
    try:
        w = xbmcgui.Window(10000)
        raw = w.getProperty('tmdbmovies.playback_monitor') or ''
        if raw:
            try:
                d = json.loads(raw)
            except Exception:
                d = {}
            if (d.get('key') == key and d.get('token') != token
                    and (time.time() - float(d.get('ts') or 0)) < 15.0):
                log("[PLAYER-MONITOR] monitor deja activ pentru %s (pid %s) - al doilea nu porneste"
                    % (key, d.get('pid')))
                return None, key
        _payload = json.dumps(
            {'key': key, 'token': token, 'pid': os.getpid(), 'ts': time.time()})
        w.setProperty('tmdbmovies.playback_monitor', _payload)
        # Last writer wins the claim after a short pause (double-click race).
        time.sleep(0.1)
        try:
            _cur = json.loads(w.getProperty('tmdbmovies.playback_monitor') or '{}')
        except Exception:
            _cur = {}
        if _cur.get('token') != token:
            log("[PLAYER-MONITOR] alt proces a revendicat monitorul pentru %s - nu pornesc" % key)
            return None, key
    except Exception:
        pass
    return token, key


def _monitor_beat(token):
    """Inima claim-ului: cat timp monitorul traieste, alt proces nu porneste altul."""
    try:
        w = xbmcgui.Window(10000)
        d = json.loads(w.getProperty('tmdbmovies.playback_monitor') or '{}')
        if d.get('token') != token:
            return
        d['ts'] = time.time()
        w.setProperty('tmdbmovies.playback_monitor', json.dumps(d))
    except Exception:
        pass


def _monitor_release(token):
    try:
        w = xbmcgui.Window(10000)
        d = json.loads(w.getProperty('tmdbmovies.playback_monitor') or '{}')
        if d.get('token') == token:
            w.clearProperty('tmdbmovies.playback_monitor')
    except Exception:
        pass


def _resume_prompt_choice(key, wait_seconds=0.0):
    """Decizia de resume a ALTUI proces pentru acelasi item.

    Returneaza (choice, ask):
      ask=False -> choice e raspunsul deja dat (0=Resume, 1=De la inceput, -1=anulat)
      ask=True  -> intrebam noi si scriem decizia cu _resume_prompt_store()
    """
    now = time.time()
    w = xbmcgui.Window(10000)
    try:
        d = json.loads(w.getProperty('tmdbmovies.resume_prompt') or '{}')
    except Exception:
        d = {}
    if (d.get('key') == key and d.get('pid') != os.getpid()
            and now - float(d.get('ts') or 0) < 12.0):
        end = time.time() + max(0.0, float(wait_seconds or 0))
        while d.get('choice') is None and time.time() < end:
            if kodi_abort_requested():
                break
            xbmc.sleep(200)
            try:
                d = json.loads(w.getProperty('tmdbmovies.resume_prompt') or '{}')
            except Exception:
                d = {}
        if d.get('key') == key and d.get('choice') is not None:
            log("[RESUME] folosesc alegerea altui proces (%s) - nu mai intreb" % d.get('choice'))
            return int(d.get('choice')), False
    try:
        w.setProperty('tmdbmovies.resume_prompt', json.dumps(
            {'key': key, 'pid': os.getpid(), 'ts': now, 'choice': None}))
    except Exception:
        pass
    return None, True


def _resume_prompt_store(key, choice):
    try:
        xbmcgui.Window(10000).setProperty('tmdbmovies.resume_prompt', json.dumps(
            {'key': key, 'pid': os.getpid(), 'ts': time.time(), 'choice': int(choice)}))
    except Exception:
        pass


def _nzb_damage_since(log_path, mark):
    """Intoarce linia fatala a VFS-ului daca a aparut DUPA offsetul `mark`.

    Un NZB cu articole lipsa produce in kodi.log:
        vfs.tmdbm: read failed at X MB: missing articles are Y% of the release
    Eroarea e scrisa imediat inainte de EOF, deci e in ultimele ~256 KB.
    Verificam doar segmentul scris dupa pornirea sursei curente: linia ramasa
    de la o sursa anterioara (rollover) e inainte de `mark` si nu conteaza.
    """
    try:
        f = xbmcvfs.File(log_path)
    except Exception:
        return ''
    try:
        end = f.size()
        if end <= mark:
            return ''
        start = max(mark, end - 262144)
        f.seek(start, 0)
        data = f.readBytes(end - start) or b''
        if isinstance(data, str):
            data = data.encode('utf-8', 'ignore')
    except Exception:
        return ''
    finally:
        try:
            f.close()
        except Exception:
            pass
    lines = data.splitlines()
    if start == mark and mark > 0 and lines:
        lines = lines[1:]  # prima linie poate incepe inainte de mark
    for line in lines:
        if b'read failed at' in line and b'missing articles are' in line:
            return line.decode('utf-8', 'ignore').strip()
    return ''


def _close_busy_dialogs():
    closed = 0
    for dialog in ('busydialognocancel', 'busydialog'):
        try:
            if xbmc.getCondVisibility('Window.IsActive(%s)' % dialog):
                xbmc.executebuiltin('Dialog.Close(%s,true)' % dialog)
                closed += 1
        except Exception:
            pass
    return closed


def _busy_watcher_loop(player_instance):
    log('[PLAYER] busy watcher started')
    deadline = time.time() + 35
    polls = 0
    closes = 0
    while time.time() < deadline:
        polls += 1
        closes += _close_busy_dialogs()
        try:
            # isPlaying() is true during open; HasVideo means first frame.
            if (player_instance.isPlaying()
                    and xbmc.getCondVisibility('Player.HasVideo')):
                log('[PLAYER] busy watcher exit: playing (polls=%d closes=%d)'
                    % (polls, closes))
                return
        except Exception as e:
            log('[PLAYER] busy watcher exit: error %s' % e)
            return
        xbmc.sleep(50)
    log('[PLAYER] busy watcher exit: timeout (polls=%d closes=%d)'
        % (polls, closes))


def _busy_watcher(player_instance):
    try:
        _busy_watcher_loop(player_instance)
    finally:
        # Always clear TV play flags here (no-op for classic launches).
        try:
            win = xbmcgui.Window(10000)
            win.clearProperty('tmdbmovies.play_resolving')
            win.clearProperty('tmdbmovies.from_tv')
        except Exception:
            pass


def _close_error_dialogs_for(seconds=6.0):
    """Close Kodi's playback error dialogs for a short while after a failed open.

    Kodi shows its own "Playback failed" okdialog when the demuxer cannot be
    opened, and the Python player callbacks (onPlayBackError) do not fire on
    this path.  The monitor calls this when playback stopped before the first
    frame so the failed source ends silently, like a normal stop.
    """
    def _worker():
        deadline = time.time() + seconds
        while time.time() < deadline:
            xbmc.executebuiltin('Dialog.Close(okdialog,true)')
            xbmc.executebuiltin('Dialog.Close(yesnodialog,true)')
            xbmc.sleep(150)
    threading.Thread(target=_worker, daemon=True,
                     name='tmdbmovies-close-error').start()


_loading_dialog = {'active': False, 'token': '', 'done': False, 'monitor': None, 'av_event': None, 'lines': [], 'percent': 0}

# "Testing source..." bar shown at the top while sources are validated. It is
# not part of any dialog stack, so an early return (viewer cancels the loading
# screen with Back, stale attempt, ...) used to leave it on screen forever.
# Tracked here and closed in play_with_rollover()'s finally.
_progress_bg = {'dlg': None}


def _track_progress_bg(dialog):
    _progress_bg['dlg'] = dialog
    return dialog


def _close_progress_bg(dialog=None):
    dlg = dialog if dialog is not None else _progress_bg.get('dlg')
    _progress_bg['dlg'] = None
    if dlg is not None:
        try:
            dlg.close()
        except Exception:
            pass

# Never fires on the setResolvedUrl path; watchdog uses fullscreen+HasVideo.
_av_started_event = threading.Event()


def build_source_info_lines(stream, index):
    if not isinstance(stream, dict):
        return []
    _raw_n = stream.get('name', 'Unknown') or 'Unknown'
    _inf = stream.get('info', {}) or {}
    if not isinstance(_inf, dict):
        _inf = {}
    _usn = stream.get('usenet') or {}
    if not isinstance(_usn, dict):
        _usn = {}
    _pr = get_provider_display_name(stream.get('provider_id', ''))
    _p1 = [f'[COLOR FFCCCCFF][B]{index + 1:02d}[/B][/COLOR]']
    if _pr:
        _p1.append(f'[COLOR FFDAA520][B]{_pr}[/B][/COLOR]')
    if _inf.get('freeleech', 0) == 1:
        _p1.append('[COLOR FF00FF00][B]FREE[/B][/COLOR]')
    if _inf.get('doubleup', 0) == 1:
        _p1.append('[COLOR FFFFFF00][B]2X[/B][/COLOR]')
    _fmt_m = re.search(r'\.(mkv|mp4|avi|ts|m4v|mov|flv|webm)', _raw_n.lower())
    if _fmt_m:
        _p1.append(f'[COLOR FFCCCCFF][B]{_fmt_m.group(1).upper()}[/B][/COLOR]')
    _idxr = _inf.get('indexer', '') or _usn.get('indexer', '') or ''
    if _idxr:
        _p1.append(f'[COLOR lightskyblue][B]{_idxr}[/B][/COLOR]')
    _p2 = []
    _st = stream.get('size', '') or _inf.get('size', '') or ''
    if not _st and _usn.get('size'):
        try:
            _sz = int(_usn.get('size') or 0)
        except Exception:
            _sz = 0
        if _sz > 0:
            _st = ('%.2f GB' % (_sz / 1073741824.0)) if _sz >= 1073741824 else ('%.0f MB' % (_sz / 1048576.0))
    if _st:
        _p2.append(f'[COLOR lime][B]{_st}[/B][/COLOR]')
    _rg = _inf.get('releaseGroup', '') or ''
    if _rg:
        _p2.append(f'[COLOR FFFF69B4][B]{_rg.upper()}[/B][/COLOR]')
    _ei = extract_stream_info(stream)
    for _t in _ei.get('tags', []):
        _tc = _t.upper()
        if _tc in ('DV', 'HDR', 'HDR10'):
            _p2.append(f'[COLOR FFFFCC00]{_t}[/COLOR]')
        elif _tc == 'ATMOS':
            _p2.append('[COLOR FFFF4500]Atmos[/COLOR]')
        elif _tc == 'REMUX':
            _p2.append('[COLOR FFFF0000]REMUX[/COLOR]')
        elif _tc == 'HEVC':
            _p2.append('[COLOR FFFF0000]HEVC[/COLOR]')
        elif _tc == 'TRUEHD':
            _p2.append('[COLOR FFFF4500]TrueHD[/COLOR]')
        elif _tc in ('DTS', 'DTS-HD'):
            _p2.append(f'[COLOR FF1E90FF]{_t}[/COLOR]')
        elif _tc == 'MULTI':
            _p2.append('[COLOR FFFFCC00]Multi[/COLOR]')
        elif _tc in ('5.1', '7.1'):
            _p2.append(f'[COLOR FFFAFAD2]{_t}[/COLOR]')
        elif _tc in ('WEB-DL', 'WEBRIP'):
            _p2.append(f'[COLOR FF00FA9A]{_t}[/COLOR]')
        elif _tc == 'BLURAY':
            _p2.append('[COLOR FF00BFFF]BluRay[/COLOR]')
        else:
            _p2.append(f'[COLOR FFDDDDDD]{_t}[/COLOR]')
    _p2_line = ' | '.join(_p2) if _p2 else ''
    _dname = clean_text(_raw_n).replace('\n', ' ')
    _dname = _dname.replace('Sooti', 'Sootio').replace('XDM', 'XDMovies')[:180]
    _p3 = f'[B][COLOR FFCCCCFF]{_dname.upper()}[/COLOR][/B]'
    lines = [' | '.join(_p1)]
    if _p2_line:
        lines.append(_p2_line)
    lines.append(_p3)
    return lines


def _stream_quality_flag(stream):
    q = str((stream or {}).get('quality') or '').strip().upper()
    if q in ('4K', '2160P', '2160', 'UHD'):
        return '4K'
    if q in ('1080P', '1080', 'FHD'):
        return '1080p'
    if q in ('720P', '720', 'HD'):
        return '720p'
    if q:
        return 'SD'
    name = ((stream or {}).get('name') or '') + ' ' + ((stream or {}).get('title') or '')
    n = name.lower()
    if '2160' in n or '4k' in n:
        return '4K'
    if '1080' in n:
        return '1080p'
    if '720' in n:
        return '720p'
    return 'SD'


def _loading_header_suffix(stream):
    try:
        pid = str((stream or {}).get('provider_id', ''))
        if _is_usenet_stream(stream) or pid == 'easynews_direct':
            return 'USENET'
        if classify_stream_source(stream) in ('aio', 'stremio'):
            return 'AIO'
    except Exception:
        pass
    return 'HTTP'


def _wants_loading_dialog(stream):
    """EasyNews Direct / NZB sources open slowly (cold CDN, engine start).

    The TV interface always shows the loading screen; in the classic
    interface these sources get it too so the wait is not a blank screen.
    """
    try:
        pid = str((stream or {}).get('provider_id') or '')
        if pid in ('easynews_direct', 'easynewspp', 'usenet', 'usenet_nzb'):
            return True
        if _is_usenet_stream(stream):
            return True
        info = (stream or {}).get('info') or {}
        if isinstance(info, dict):
            if ('easynews' in str(info.get('addon') or '').lower()
                    or 'easynews' in str(info.get('debrid_service') or '').lower()):
                return True
    except Exception:
        pass
    return False


def _set_dialog_header(suffix):
    try:
        xbmcgui.Window(10000).setProperty(
            'tmdbmovies.dialog_header',
            '[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR] | %s[/B]' % suffix)
    except Exception:
        pass


def _loading_text():
    return '[CR]'.join(_loading_dialog.get('lines') or [])


def _set_loading_lines(info_lines, flag=None):
    lines = list(info_lines or [])
    if flag:
        try:
            xbmcgui.Window(10000).setProperty('tmdbmovies.torrserver_flag', flag)
        except Exception:
            pass
    if lines == (_loading_dialog.get('lines') or []):
        return
    _loading_dialog['lines'] = lines
    if _loading_dialog.get('active'):
        try:
            xbmcgui.Window(10000).setProperty('tmdbmovies.loading_lines', _loading_text())
        except Exception:
            pass


def _close_loading_dialog(reason=''):
    token = _loading_dialog.get('token') or ''
    was_active = bool(_loading_dialog.get('active') or token)
    _loading_dialog['active'] = False
    _loading_dialog['token'] = ''
    if was_active:
        log('[PLAYER] loading dialog closed (%s)' % (reason or 'close'))
        try:
            win = xbmcgui.Window(10000)
            if token and (win.getProperty('tmdbmovies.loading_open') or '') == token:
                win.clearProperty('tmdbmovies.loading_open')
            win.clearProperty('tmdbmovies.torrserver_flag')
        except Exception:
            pass


def _loading_cancelled():
    """True when the viewer closed the dialog (the service clears the token)."""
    token = _loading_dialog.get('token') or ''
    if not token or not _loading_dialog.get('active'):
        return False
    try:
        win = xbmcgui.Window(10000)
        return (win.getProperty('tmdbmovies.loading_open') or '') != token
    except Exception:
        return False


def _open_loading_dialog(art, info_lines=None, stream=None):
    """Simple fanart + clearlogo + source info screen while the picked
    source prepares. The dialog is shown by the service (loading_dialog_host);
    this invocation only publishes its state through Window(10000) properties,
    so no dialog/modal thread is left in the play invocation for Kodi's
    invoker to wait on at script end."""
    _close_loading_dialog('superseded')
    try:
        win = xbmcgui.Window(10000)
        win.clearProperty('tmdbmovies.scanning_mode')
        _set_dialog_header(_loading_header_suffix(stream))
        win.setProperty('tmdbmovies.torrserver_flag',
                        _stream_quality_flag(stream) if stream else 'SD')
        if art.get('fanart'):
            win.setProperty('tmdbmovies.fanart', art['fanart'])
        if art.get('poster'):
            win.setProperty('tmdbmovies.poster', art['poster'])
        if art.get('clearlogo'):
            win.setProperty('tmdbmovies.clearlogo', art['clearlogo'])
    except Exception:
        return
    token = '%s-%s' % (os.getpid(), int(time.time() * 1000))
    _loading_dialog['token'] = token
    _loading_dialog['active'] = True
    _loading_dialog['done'] = False
    _av_started_event.clear()
    _loading_dialog['monitor'] = None
    _loading_dialog['av_event'] = _av_started_event
    _loading_dialog['lines'] = list(info_lines or [])
    _loading_dialog['percent'] = 0
    try:
        win.setProperty('tmdbmovies.loading_lines', _loading_text())
        win.setProperty('tmdbmovies.loading_percent', '0')
        win.setProperty('tmdbmovies.loading_open', token)
    except Exception:
        _loading_dialog['active'] = False
        _loading_dialog['token'] = ''
        return
    log('[PLAYER] loading dialog opened')

    def _watch():
        # Close at fullscreen+HasVideo (+hold); never while resolving/playing.
        HOLD_AV = 0.0
        HV_ONLY_GRACE = 3.0
        deadline = time.time() + 120.0
        next_tick = time.time() + 1.0
        play_since = None
        hv_since = None
        idle_since = None
        saw_gap = False
        close_reason = 'cap120'
        while time.time() < deadline:
            if _loading_dialog.get('token') != token:
                return
            try:
                _fs = xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)')
                _hv = xbmc.getCondVisibility('Player.HasVideo')
                try:
                    _resolving = xbmcgui.Window(10000).getProperty(
                        'tmdbmovies.play_resolving') == '1'
                except Exception:
                    _resolving = False
                try:
                    _playing = xbmc.Player().isPlaying()
                except Exception:
                    _playing = False
            except Exception:
                _fs = _hv = _resolving = _playing = False
            _now = time.time()
            if not _hv:
                saw_gap = True
                hv_since = None
            elif hv_since is None:
                hv_since = _now
            if _fs and _hv and saw_gap:
                if play_since is None:
                    play_since = _now
                elif _now - play_since >= HOLD_AV:
                    close_reason = 'av+hold'
                    break
            else:
                play_since = None
                # Windowed fallback: close after the presentation grace.
                if saw_gap and _hv and _playing and not _fs and \
                        hv_since is not None and _now - hv_since > HV_ONLY_GRACE:
                    close_reason = 'hv-only'
                    break
            # Failure grace: truly idle for 2s after rollover.
            if _loading_dialog.get('done') and not _resolving and \
                    not _playing and not _hv:
                if idle_since is None:
                    idle_since = _now
                elif _now - idle_since > 2.0:
                    close_reason = 'done-idle'
                    break
            else:
                idle_since = None
            if _now >= next_tick:
                next_tick = _now + 1.0
                pct = min(95, int(_loading_dialog.get('percent', 0)) + 5)
                _loading_dialog['percent'] = pct
                try:
                    xbmcgui.Window(10000).setProperty('tmdbmovies.loading_percent', str(pct))
                except Exception:
                    pass
            time.sleep(0.15)
        _close_loading_dialog(close_reason)

    threading.Thread(target=_watch, daemon=True, name='tmdbmovies-loading-watch').start()


def _apply_usenet_subtitles(player_instance, subtitles):
    """Save the NZB's own subtitles and hand them to Kodi once playing."""
    try:
        import urllib.request
        from resources.lib.usenet import config as _usenet_config
        folder = _usenet_config.profile_dir() + 'usenet-subs/'
        if not folder or folder == 'usenet-subs/':
            return
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception:
            pass
        for _ in range(120):
            try:
                if player_instance.getTime() > 0:
                    break
            except Exception:
                pass
            if not player_instance.isPlaying():
                return
            xbmc.sleep(250)
        applied = 0
        for item in subtitles:
            url = item.get('url') or ''
            if not url:
                continue
            name = re.sub(r'[^A-Za-z0-9._-]+', '_', item.get('name') or 'subtitle.srt')
            if not os.path.splitext(name)[1]:
                name += '.srt'
            path = folder + name[:90]
            try:
                with urllib.request.urlopen(url, timeout=10) as response:
                    data = response.read()
                if not data:
                    continue
                with open(path, 'wb') as handle:
                    handle.write(data)
                player_instance.setSubtitles(path)
                applied += 1
                xbmc.sleep(200)
            except Exception as exc:
                log(f"[USENET-SUBS] {name}: {exc}", xbmc.LOGWARNING)
        if applied:
            try:
                player_instance.showSubtitles(True)
            except Exception:
                pass
            log(f"[USENET-SUBS] attached {applied} subtitle(s)")
    except Exception as exc:
        log(f"[USENET-SUBS] error: {exc}", xbmc.LOGWARNING)


def run_post_stop(payload):
    """Post-stop pipeline, executed by the service (post_stop_worker).

    Kodi's reusable Python invoker waits at the end of a plugin invocation for
    every thread of its interpreter (daemon or not, no timeout). While this
    code ran inside the play invocation, the monitor / mark chain / safety
    pass / library update kept that invoker busy for seconds (tens of seconds
    when Trakt was slow), so the directory re-list after stop queued behind
    it: blank media window, BusyDialog, and a Back press cancelled the listing
    ("CGUIMediaWindow::GetDirectory(...) failed" -> Kodi fell back to the
    empty root = black page). Running it in the service leaves the play
    invocation with no thread after stop.
    """
    payload = payload or {}
    _stopped_at = float(payload.get('stopped_at') or time.time())
    last_known_progress = float(payload.get('last_known_progress') or 0.0)
    last_known_position = float(payload.get('last_known_position') or 0.0)
    last_known_total = float(payload.get('last_known_total') or 0.0)
    watched_duration = float(payload.get('watched_duration') or 0.0)

    class _PlayerStub(object):
        """Only the fields the post-stop code reads from the player object."""

        def __init__(self, data):
            for _key, _value in (data or {}).items():
                setattr(self, _key, _value)

        def _send_trakt_scrobble(self, action, progress, duration_seconds=0,
                                 position_seconds=0, watched=None,
                                 watched_threshold=None):
            try:
                from resources.lib.providers.watched_provider import dispatch_scrobble
                dispatch_scrobble(
                    action, self.tmdb_id, self.content_type, self.season,
                    self.episode, progress, duration_seconds=duration_seconds,
                    position_seconds=position_seconds, watched=watched,
                    watched_threshold=watched_threshold)
            except Exception:
                pass

    player_instance = _PlayerStub(payload.get('pi') or {})

    try:
        xbmcgui.Window(10000).setProperty('tmdbmovies.binge_open', str(time.time()))
    except:
        pass
    # What this stop changed (drives the safety-pass refresh).
    try:
        xbmcgui.Window(10000).setProperty('tmdbmovies.stop_change', 'none')
    except Exception:
        pass
    try:
        from resources.lib.providers import trakt_sync

        if (player_instance.watched_marked or last_known_progress >= 90) and last_known_total >= MIN_REAL_VIDEO_SECONDS:
            log(f"[PLAYER-MONITOR] Marking as WATCHED ({last_known_progress:.2f}%)")
            try:
                xbmcgui.Window(10000).setProperty('tmdbmovies.stop_change', 'watched')
            except Exception:
                pass
            from resources.lib.providers.watched_provider import dispatch_mark_watched
            dispatch_mark_watched(
                player_instance.tmdb_id, player_instance.content_type,
                player_instance.season, player_instance.episode,
                notify=True, do_refresh=False, async_tmdb=True, skip_library_hack=True,
                defer_cache_clear=True
            )
            # Background pre-render while the binge dialog is up.
            try:
                import xbmcgui as _xg2
                _xg2.Window(10000).setProperty('tmdbmovies.upnext_rerender_pending', 'true')
            except Exception:
                pass

            def _prebuild_upnext_after_stop(_min_ts):
                try:
                    from resources.lib.providers.watched_provider import _prebuild_upnext_cache
                    # Mark already builds both variants; don't duplicate.
                    _prebuild_upnext_cache('', _min_ts, allow_pending=False)
                except Exception:
                    pass
                finally:
                    # Signal cleared wherever pre-render ended.
                    try:
                        import xbmcgui as _xg3
                        _xg3.Window(10000).clearProperty('tmdbmovies.upnext_rerender_pending')
                    except Exception:
                        pass
            try:
                _is_movie_stop = str(getattr(player_instance, 'content_type', '') or '').lower() in ('movie', 'movies', 'film')
            except Exception:
                _is_movie_stop = False
            if _is_movie_stop:
                # Up Next lists episodes only: a movie mark keeps its cache
                # (keep_upnext), so the prebuild would wait 8s for a row stamp
                # that never comes and rebuild the same list (11s on a Mi Box).
                try:
                    import xbmcgui as _xg_mv
                    _xg_mv.Window(10000).clearProperty('tmdbmovies.upnext_rerender_pending')
                except Exception:
                    pass
            else:
                _prebuild_thread = threading.Thread(target=_prebuild_upnext_after_stop, args=(time.time() - 0.05,), daemon=True)
                _prebuild_thread.start()
            # Stergem punctul de resume
            trakt_sync.update_local_playback_progress(
                player_instance.tmdb_id, player_instance.content_type, 
                player_instance.season, player_instance.episode, 
                100, player_instance.title, player_instance.year
            )
            _stop_net_thread = threading.Thread(target=player_instance._send_trakt_scrobble, args=('stop', 100), kwargs={'duration_seconds': last_known_total, 'position_seconds': last_known_position, 'watched': True, 'watched_threshold': 0.90}, daemon=True)
            _stop_net_thread.start()

            # BIFAM CA E ELIGIBIL PENTRU RATING LA FINAL
            player_instance.should_prompt_rating = True

        elif watched_duration > 180 or last_known_position > 180:  # Salvam progresul daca vizionarea curenta > 3m SAU pozitia in film e deja avansata
            # Magic offset: +1000000 separates seconds from percents.
            exact_seconds_value = last_known_position + 1000000

            try:
                xbmcgui.Window(10000).setProperty('tmdbmovies.stop_change', 'resume')
            except Exception:
                pass
            trakt_sync.update_local_playback_progress(
                player_instance.tmdb_id, player_instance.content_type, 
                player_instance.season, player_instance.episode, 
                exact_seconds_value,  # Trimitem numarul magic la DB
                player_instance.title, player_instance.year
            )

            _stop_net_thread = threading.Thread(target=player_instance._send_trakt_scrobble, args=('pause', last_known_progress), kwargs={'duration_seconds': last_known_total, 'position_seconds': last_known_position}, daemon=True)
            _stop_net_thread.start()
            log(f"[PLAYER-MONITOR] ✓ Resume saved locally (Exact Seconds stored as {exact_seconds_value})")
            # The resume save keeps the rendered rows servable for the stale
            # window (stale_ok in update_local_playback_progress), so the
            # post-stop listing renders instantly. This background rebuild
            # rewrites the rows with the new progress. min_ts stays 0: a resume
            # save writes no row stamp, and a min_ts target made the prebuild
            # wait its full 8s cap per variant. watch=False: a watcher
            # Container.Refresh right after the stop re-ran the listing in a
            # fresh interpreter (~5s of imports) and flashed an empty list a
            # second time; the fresh rows are picked up on the next navigation.
            try:
                from resources.lib.playback import post_stop_prompt as _ps_upnext
                _ps_upnext.submit_upnext_job(0.0, False)
            except Exception:
                pass

        else:
            # FIX RESUME: Verificam daca exista deja un resume valid (>3min) inainte de a-l sterge
            try:
                from resources.lib.providers import trakt_sync
                conn = trakt_sync.get_connection()
                c = conn.cursor()
                c.execute("SELECT progress FROM playback_progress WHERE tmdb_id=? AND season=? AND episode=?", 
                             (str(player_instance.tmdb_id), player_instance.season or 0, player_instance.episode or 0))
                row = c.fetchone()

                old_resume_seconds = 0
                if row:
                    val = float(row[0])
                    if val >= 1000000:
                        old_resume_seconds = val - 1000000
                    elif val > 0 and val < 100 and last_known_total > 0:
                        old_resume_seconds = (val / 100.0) * last_known_total

                if old_resume_seconds > 180:
                    # Pastram resume-ul vechi valid - nu-l stergem!
                    log(f"[PLAYER-MONITOR] Watched <3min, dar exista resume vechi valid ({int(old_resume_seconds)}s). Il PASTRAM!")
                    old_pct = (old_resume_seconds / last_known_total * 100) if last_known_total > 0 else 0
                    _stop_net_thread = threading.Thread(target=player_instance._send_trakt_scrobble, args=('pause', old_pct), kwargs={'duration_seconds': last_known_total, 'position_seconds': old_resume_seconds}, daemon=True)
                    _stop_net_thread.start()
                else:
                    # Nu exista resume valid sau era si el sub 3 min -> stergem tot
                    log(f"[PLAYER-MONITOR] Watched <3min and near start ({int(watched_duration)}s). Deleting ghost session.")
                    _stop_net_thread = threading.Thread(target=player_instance._send_trakt_scrobble, args=('stop', 0), kwargs={'watched': False}, daemon=True)
                    _stop_net_thread.start()
                    if row:
                        # Resume deleted: circle disappears, list must re-render.
                        try:
                            xbmcgui.Window(10000).setProperty('tmdbmovies.stop_change', 'resume')
                        except Exception:
                            pass
                    conn.execute("DELETE FROM playback_progress WHERE tmdb_id=? AND season=? AND episode=?", 
                                 (str(player_instance.tmdb_id), player_instance.season or 0, player_instance.episode or 0))
                    if player_instance.content_type == 'movie':
                        conn.execute("DELETE FROM playback_progress WHERE tmdb_id=? AND media_type='movie'", (str(player_instance.tmdb_id),))

                conn.commit()
                conn.close()
            except Exception as e:
                log(f"[PLAYER-MONITOR] Error procesare resume scurt: {e}")

    except Exception as e:
        log(f"[PLAYER-MONITOR] Error saving progress: {e}", xbmc.LOGERROR)

    # REFRESH CONTAINER

    # Post-playback dialogs + refresh (separate thread).
    def _post_playback_dialogs():
        log("[PLAYER-MONITOR] post-playback thread started")
        _post_started_at = time.time()
        # Kodi is closing: do not sit in sleeps while it waits for this script
        if kodi_abort_requested():
            return

        class _NoStart(object):
            """Stands in for a thread that must not run any more."""
            def start(self):
                return None
            def join(self, timeout=None):
                return None
            def is_alive(self):
                return False

        def _spawn_thread(*args, **kwargs):
            """A thread that does not even start when Kodi is closing."""
            if kodi_abort_requested():
                return _NoStart()
            kwargs["daemon"] = True
            return threading.Thread(*args, **kwargs)
        def _nap(milliseconds):
            """Sleep that gives up at once when Kodi is closing."""
            if kodi_abort_requested():
                return False
            xbmc.sleep(milliseconds)
            return not kodi_abort_requested()
        # List refresh is ours until the safety pass (single refresh after build).
        try:
            xbmcgui.Window(10000).setProperty('tmdbmovies.stop_refresh_pending', str(time.time()))
        except Exception:
            pass
        is_ep = (player_instance.content_type in ['tv', 'episode']) and (player_instance.season is not None) and (player_instance.episode is not None)

        # Post-stop prompts are shown by the service, not this invocation.
        _binge_payload = None
        if (is_ep and getattr(player_instance, 'next_ep_info', None)
                and ADDON.getSetting('auto_scrape_next_episode') != 'false'
                and (player_instance.watched_marked or last_known_progress >= 90)):
            _binge_payload = {
                'n_info': dict(player_instance.next_ep_info),
                'tmdb_id': player_instance.tmdb_id,
                'prev': {
                    'quality': getattr(player_instance, 'prev_quality', ''),
                    'group': getattr(player_instance, 'prev_group', ''),
                    'is_sdr': getattr(player_instance, 'prev_is_sdr', True),
                    'debrid': getattr(player_instance, 'prev_debrid', ''),
                    'provider': getattr(player_instance, 'prev_provider', ''),
                    'codec': getattr(player_instance, 'prev_codec', ''),
                    'source': getattr(player_instance, 'prev_source', ''),
                    'ctx': getattr(player_instance, 'prev_ctx', None) or {},
                },
            }
        _rating_payload = None
        if getattr(player_instance, 'should_prompt_rating', False):
            try:
                if ((player_instance.content_type == 'movie'
                     and ADDON.getSetting('trakt_rate_movies') == 'true')
                        or (is_ep and ADDON.getSetting('trakt_rate_episodes') == 'true')):
                    _rating_payload = {
                        'tmdb_id': player_instance.tmdb_id,
                        'content_type': player_instance.content_type,
                        'season': player_instance.season,
                        'episode': player_instance.episode,
                        'title': player_instance.title,
                    }
            except Exception:
                _rating_payload = None
        _prompt_sent = False
        if _binge_payload or _rating_payload:
            try:
                from resources.lib.playback.post_stop_prompt import submit as _submit_prompt
                _prompt_sent = _submit_prompt(binge=_binge_payload, rating=_rating_payload)
            except Exception as _prompt_error:
                log(f"[PLAYER-MONITOR] Prompt spre service eroare: {_prompt_error}")
        # binge_open guard: service prompt clears it; clear here if unsent.
        if not _prompt_sent:
            try:
                xbmcgui.Window(10000).clearProperty('tmdbmovies.binge_open')
            except Exception:
                pass
        # Classic: the binge dialog owns the list refresh - it opens first,
        # and the safety pass refreshes the list after it closes.
        try:
            _w_prompt = xbmcgui.Window(10000)
            _w_prompt.clearProperty('tmdbmovies.prompt_owns_refresh')
            _w_prompt.clearProperty('tmdbmovies.binge_choice')
            if _prompt_sent and _binge_payload:
                try:
                    from resources.lib.tvui import alive as _tv_alive_now
                    _tv_prompt = _tv_alive_now()
                except Exception:
                    _tv_prompt = False
                if not _tv_prompt:
                    _w_prompt.setProperty('tmdbmovies.prompt_owns_refresh', '1')
        except Exception:
            pass

        if (player_instance.watched_marked or last_known_progress >= 90) and last_known_total >= MIN_REAL_VIDEO_SECONDS:
            try:
                from resources.lib.providers.trakt_sync import update_kodi_library_watchstatus as _update_lib_watch
                _lib_title = player_instance.title
                if player_instance.season is not None and player_instance.episode is not None:
                    _lib_title = f"{_lib_title} - S{int(player_instance.season):02d}E{int(player_instance.episode):02d}"
                _spawn_thread(target=_update_lib_watch, args=(player_instance.content_type, 'mark_as_watched', _lib_title, player_instance.tmdb_id, player_instance.season, player_instance.episode), daemon=True).start()
            except:
                pass
        # No GUI queries here (they can stall 5s during window re-init).
        _fs_started = time.time()
        time.sleep(0.2)
        log("[PLAYER-MONITOR] post-playback settle %.1fs"
            % (time.time() - _fs_started))
        # No refresh here (media window re-init crash risk); safety pass only.
        log("[PLAYER-MONITOR] Container refresh amanat (fereastra media se initializeaza) - preia safety pass")
        # Safety net (3s): the only post-stop list refresh, fully guarded.
        _folder_at_stop = ''
        try:
            _folder_at_stop = xbmc.getInfoLabel('Container.FolderPath') or ''
        except Exception:
            _folder_at_stop = ''

        # Single budget shared by all waits below. It starts when this
        # thread starts, not at the stop: the synchronous mark chain
        # (TMDb details + Trakt) can run 10-30s on a slow network, and a
        # stop-anchored budget was already spent when the pass began, so
        # the refresh was skipped and the list kept the old checkmark.
        _budget_end = max(_stopped_at, _post_started_at) + POST_STOP_BUDGET

        def _left(cap):
            return max(0.0, min(cap, _budget_end - time.time()))

        def _safety_refresh():
            nonlocal _budget_end
            try:
                try:
                    from resources.lib.tvui import alive as _tv_alive
                    if _tv_alive():
                        log("[PLAYER-MONITOR] Safety refresh sarit (TV interface)")
                        return
                except Exception:
                    pass
                # Classic with a post-stop prompt: the dialog opens first and
                # this pass refreshes the list only after it closes. If the
                # user picked the next episode, skip the refresh - the next
                # stop brings its own pass.
                _prompt_first = False
                try:
                    _prompt_first = (xbmcgui.Window(10000).getProperty(
                        'tmdbmovies.prompt_owns_refresh') == '1')
                except Exception:
                    _prompt_first = False
                if _prompt_first:
                    _prompt_seen = False
                    _seen_end = time.time() + 3.0
                    while time.time() < _seen_end:
                        if kodi_abort_requested():
                            return
                        try:
                            if xbmcgui.Window(10000).getProperty(
                                    'tmdbmovies.post_stop_prompt_open'):
                                _prompt_seen = True
                                break
                        except Exception:
                            break
                        _nap(100)
                    if not _prompt_seen:
                        log("[PLAYER-MONITOR] Safety pass: promptul nu a pornit - refresh normal")
                        _prompt_first = False
                if _prompt_first:
                    _closed_end = time.time() + 150.0
                    while time.time() < _closed_end:
                        if kodi_abort_requested():
                            return
                        try:
                            if not xbmcgui.Window(10000).getProperty(
                                    'tmdbmovies.post_stop_prompt_open'):
                                break
                        except Exception:
                            break
                        _nap(200)
                    try:
                        _choice = (xbmcgui.Window(10000).getProperty(
                            'tmdbmovies.binge_choice') or '').strip()
                    except Exception:
                        _choice = ''
                    if _choice:
                        log("[PLAYER-MONITOR] Safety refresh sarit (episod urmator ales: %s)"
                            % _choice)
                        return
                    log("[PLAYER-MONITOR] Safety pass: dialog inchis fara episod - refresh lista")
                    _budget_end = time.time() + POST_STOP_BUDGET
                # Budget counted from the stop; keep at least 1s settle.
                _elapsed = max(0.0, time.time() - _stopped_at)
                if _prompt_first:
                    # Dialog already sat over the re-initialized window.
                    _wait_budget = _left(0.3)
                else:
                    _wait_budget = _left(max(0.0, 3.0 - _elapsed))
                _settle_end = time.time() + _wait_budget
                while time.time() < _settle_end:
                    if kodi_abort_requested():
                        return
                    _nap(250)
                # Wait out the pre-render build; refresh during it shows old cache.
                _pb_end = time.time() + _left(POST_STOP_WAIT)
                while time.time() < _pb_end:
                    try:
                        if xbmcgui.Window(10000).getProperty('tmdbmovies.prebuild_busy') != 'true':
                            break
                    except Exception:
                        break
                    if kodi_abort_requested():
                        return
                    _nap(250)
                # PluginName iese gol cit se re-initializeaza fereastra dupa stop (00:42:41) - reincercam in buget.
                _label_end = time.time() + _left(1.5)
                while True:
                    try:
                        _plugin_now = (xbmc.getInfoLabel('Container.PluginName') or '').lower()
                    except Exception:
                        return
                    if _plugin_now or time.time() >= _label_end:
                        break
                    if kodi_abort_requested():
                        return
                    _nap(250)
                if 'tmdbmovies' not in _plugin_now:
                    log("[PLAYER-MONITOR] Safety refresh sarit (container: %s)" % (_plugin_now or 'gol'))
                    return
                try:
                    # New playback already started: skip refresh now.
                    if xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
                        log("[PLAYER-MONITOR] Safety refresh sarit (player activ)")
                        return
                except Exception:
                    return
                if _folder_at_stop:
                    try:
                        if (xbmc.getInfoLabel('Container.FolderPath') or '') != _folder_at_stop:
                            log("[PLAYER-MONITOR] Safety refresh sarit (alta lista)")
                            return
                    except Exception:
                        return
                # Own stamp (the shared one is written by dropped mark refreshes).
                try:
                    _s = float(xbmcgui.Window(10000).getProperty('tmdbmovies.last_stop_refresh') or 0)
                except Exception:
                    _s = 0.0
                if time.time() - _s < 5.0:
                    log("[PLAYER-MONITOR] Safety refresh sarit (refresh recent)")
                    return
                # Only post-stop refresh; waits out modal dialogs within budget.
                _dlg_end = time.time() + _left(POST_STOP_WAIT)
                while time.time() < _dlg_end:
                    try:
                        if not xbmc.getCondVisibility('System.HasModalDialog'):
                            break
                    except Exception:
                        break
                    if kodi_abort_requested():
                        return
                    _nap(500)
                try:
                    if xbmc.getCondVisibility('System.HasModalDialog'):
                        log("[PLAYER-MONITOR] Safety refresh amanat (dialog modal deschis)")
                        return
                except Exception:
                    pass
                # Wait for the post-mark pre-render within the stop budget.
                try:
                    from resources.lib.core.cache import upnext_stale_since as _read_stale, \
                        upnext_built_for as _built_for
                except Exception:
                    _read_stale = None
                    _built_for = None
                try:
                    _stale_target = _read_stale() if _read_stale else 0.0
                except Exception:
                    _stale_target = 0.0

                # 0.5s tolerance: mark-chain stamps land ms apart, inverted.
                _stale_ok = max(0.0, _stale_target - 0.5) if _stale_target > 0 else 0.0

                def _visible_variant():
                    """Varianta Up Next de pe ecran: (varianta, sursa).

                    Ordinea surselor: calea CAPTURATA la stop (cea mai buna
                    dovada - a fost citita dupa ce fereastra media s-a
                    inchis, deci e exact lista in care userul se intoarce),
                    calea LIVE (poate lipsi cit Kodi re-initializeaza
                    containerul), amintirea ultimei randari reale.

                    Tokenii de folder vin din list_render
                    (upnext_variant_from_path): acolo sint toate modurile,
                    inclusiv mdblist_upnext / simkl_upnext / punchplay_upnext,
                    pe care vechea verificare (doar 'mode=tmdb_up_next' si
                    'mode=next_episodes') nu le stia. De aici a pornit
                    bugul de la 19:34: varianta cadea pe amintire (otravita de
                    un build de fundal) si pass-ul randa cache-ul vechi.
                    """
                    try:
                        from resources.lib.core.list_render import upnext_variant_from_path as _from_path
                    except Exception:
                        _from_path = None
                    if _from_path:
                        try:
                            _v = _from_path(_folder_at_stop)
                            if _v:
                                return _v, 'calea de la stop'
                        except Exception:
                            pass
                        try:
                            _v = _from_path(xbmc.getInfoLabel('Container.FolderPath') or '')
                            if _v:
                                return _v, 'calea live'
                        except Exception:
                            pass
                    try:
                        _vw = (xbmcgui.Window(10000).getProperty(
                            'tmdbmovies.upnext_view') or '').strip()
                        if _vw in ('tmdb', 'provider'):
                            return _vw, 'amintirea ultimei randari'
                    except Exception:
                        pass
                    return '', 'nerezolvata'

                # Captured once (re-resolving per poll caused variant mixups).
                _vv, _vv_src = _visible_variant()
                log(f"[PLAYER-MONITOR] Safety pass: varianta vizibila "
                    f"'{_vv or '?'}' ({_vv_src}), tinta={_stale_target:.2f}, "
                    f"asteptare={_wait_budget:.1f}s dupa {_elapsed:.1f}s de la stop")

                # Nothing changed at stop: skip the (crash-prone) free refresh.
                if _stale_target <= 0:
                    try:
                        _chg = (xbmcgui.Window(10000).getProperty(
                            'tmdbmovies.stop_change') or '').lower()
                    except Exception:
                        _chg = ''
                    if _chg == 'none':
                        log("[PLAYER-MONITOR] Safety refresh sarit "
                            "(nimic modificat la stop)")
                        return

                def _upnext_built_now():
                    try:
                        return _built_for(_vv) if _built_for else 0.0
                    except Exception:
                        return 0.0

                # Gate on the visible variant's build stamp, not the pending flag.
                _pend_end = time.time() + _left(POST_STOP_WAIT)
                while time.time() < _pend_end:
                    if _stale_target <= 0:
                        # Nothing marked: resume/tick refresh below still runs.
                        break
                    if _upnext_built_now() >= _stale_ok:
                        break
                    if kodi_abort_requested():
                        return
                    _nap(250)
                else:
                    # Cap reached; a just-finished build still refreshes.
                    if _upnext_built_now() >= _stale_ok:
                        pass
                    else:
                        # Never render old cache; the late build re-renders itself.
                        try:
                            log(f"[PLAYER-MONITOR] Safety refresh amanat (varianta vizibila "
                                f"inca nescrisa: '{_vv or '?'}' stamp="
                                f"{_upnext_built_now():.2f}, prag={_stale_ok:.2f}, "
                                f"tinta={_stale_target:.2f})")
                        except Exception:
                            log("[PLAYER-MONITOR] Safety refresh amanat "
                                "(varianta vizibila inca nescrisa)")
                        return
                _upd_budget = _left(2.0)
                if _upd_budget <= 0.05:
                    log("[PLAYER-MONITOR] Safety refresh amanat (buget epuizat)")
                    return
                _upd_end = time.time() + _upd_budget
                while time.time() < _upd_end:
                    try:
                        if not xbmc.getCondVisibility('Container.IsUpdating'):
                            break
                    except Exception:
                        return
                    if kodi_abort_requested():
                        return
                    _nap(100)
                else:
                    log("[PLAYER-MONITOR] Safety refresh amanat (container tot se actualizeaza)")
                    return
                def _still_in_same_list():
                    """Suntem inca in lista de la stop?

                    Garda de la intrarea in pass se face o singura data,
                    iar intre ea si refresh pot trece citiva secunde de
                    asteptari (dialog modal, build, Container.IsUpdating,
                    asezare). Un Back in acel interval schimba containerul,
                    iar Container.Refresh aruncat atunci navigheaza peste ce
                    face userul - de acolo iesirea din addon. Re-verificam
                    imediat inainte de builtin, citirea e ieftina.
                    """
                    try:
                        _pl = (xbmc.getInfoLabel('Container.PluginName') or '').lower()
                        if 'tmdbmovies' not in _pl:
                            return False
                        if _folder_at_stop:
                            return ((xbmc.getInfoLabel('Container.FolderPath') or '')
                                    == _folder_at_stop)
                        return True
                    except Exception:
                        return False

                def _drop_stale_marker_if_fresh():
                    """Un build a scris lista dupa marcaj -> markerul nu mai apara nimic.

                    Il stingem si cind renuntam la refresh (userul a iesit din
                    lista), altfel urmatoarea randare ar servi cache-ul vechi
                    pina la carpe-ul de 30s din tmdb_api.
                    """
                    try:
                        if _stale_target > 0 and _upnext_built_now() >= _stale_ok:
                            xbmcgui.Window(10000).clearProperty('tmdbmovies.upnext_stale_since')
                    except Exception:
                        pass

                # Settle 0.8s after build, rechecking the list each step.
                _settle_end = time.time() + _left(0.8)
                while time.time() < _settle_end:
                    if kodi_abort_requested():
                        return
                    _nap(200)
                # One list check after settling (each call can stall seconds).
                if not _still_in_same_list():
                    _drop_stale_marker_if_fresh()
                    log("[PLAYER-MONITOR] Safety refresh sarit (alta lista)")
                    return
                # Keep pending unless a post-mark build wrote the cache.
                _drop_stale_marker_if_fresh()
                # Last check same-frame as the builtin (user may have left).
                if not _still_in_same_list():
                    log("[PLAYER-MONITOR] Safety refresh sarit (alta lista)")
                    return
                xbmc.executebuiltin('Container.Refresh')
                try:
                    xbmcgui.Window(10000).setProperty('tmdbmovies.last_stop_refresh', str(time.time()))
                except Exception:
                    pass
                log("[PLAYER-MONITOR] Container refreshed (dupa stop, fereastra asezata)")
            except Exception:
                pass
            finally:
                try:
                    _w_end = xbmcgui.Window(10000)
                    _w_end.clearProperty('tmdbmovies.stop_refresh_pending')
                    _w_end.clearProperty('tmdbmovies.prompt_owns_refresh')
                    _w_end.clearProperty('tmdbmovies.binge_choice')
                except Exception:
                    pass
        _spawn_thread(target=_safety_refresh, daemon=True).start()
        # Skin widgets refresh via UpdateLibrary, after the container update.
        def _widget_refresh_later():
            try:
                # Modern skins only (widget reload needs library update).
                try:
                    from resources.lib.providers.watched_provider import widget_refresh_enabled as _wr_on
                    if not _wr_on():
                        return
                except Exception:
                    pass
                _widget_end = time.time() + _left(3.0)
                while time.time() < _widget_end:
                    if kodi_abort_requested():
                        return
                    _nap(250)
                try:
                    if xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
                        return
                    if xbmc.getCondVisibility('System.HasModalDialog'):
                        log("[PLAYER-MONITOR] Widget refresh amanat (dialog modal deschis)")
                        return
                except Exception:
                    return
                _upd_end = time.time() + _left(3.0)
                while time.time() < _upd_end:
                    if kodi_abort_requested():
                        return
                    try:
                        if not xbmc.getCondVisibility('Container.IsUpdating'):
                            break
                    except Exception:
                        return
                    _nap(100)
                else:
                    return
                try:
                    _stamp = float(xbmcgui.Window(10000).getProperty('tmdbmovies.last_widget_refresh') or 0)
                except Exception:
                    _stamp = 0.0
                if time.time() - _stamp < 20.0:
                    return
                try:
                    xbmcgui.Window(10000).setProperty('tmdbmovies.last_widget_refresh', str(time.time()))
                except Exception:
                    pass
                from resources.lib.providers.watched_provider import widget_refresh
                if widget_refresh():
                    log("[PLAYER-MONITOR] Widget refresh triggered (UpdateLibrary, dupa stop)")
            except Exception as e:
                log(f"[PLAYER-MONITOR] Widget refresh error: {e}")
        _spawn_thread(target=_widget_refresh_later, daemon=True).start()

    try:
        from resources.lib.cloud import debrid as _debrid_post
        _debrid_post.invalidate_playback_cache(getattr(player_instance, 'prev_debrid', ''))
    except Exception:
        pass
    threading.Thread(target=_post_playback_dialogs, daemon=True).start()
    # Playback ended: Up Next may empty normally again.
    try:
        from resources.lib.core.cache import set_playback_active as _spa0
        _spa0(False)
    except Exception:
        pass


def start_playback_monitor(player_instance, dialog=None):
    """Monitor thread care verifica periodic si salveaza la oprire."""
    global _player_monitor
    
    if _player_monitor and _player_monitor.is_alive():
        return

    _claim_token, _claim_key = _monitor_claim(player_instance)
    if _claim_token is None:
        return
    
    def monitor_loop():
        log("[PLAYER-MONITOR] Monitor thread started")

        # Next episode info belongs to one playback (the ghost scrape in the
        # service writes it): never reuse the previous episode's value.
        try:
            xbmcgui.Window(10000).clearProperty(NEXT_EP_INFO_PROP)
        except Exception:
            pass

        # While playing, Up Next must not be emptied (see cache._playback_active).
        try:
            from resources.lib.core.cache import set_playback_active as _spa
            _spa(True)
        except Exception:
            pass
        
        # Wait for start (30s; slow opens can take ~20s).
        for attempt in range(120):  # 120 x 250ms = 30 secunde
            if attempt % 8 == 0:
                _monitor_beat(_claim_token)
            if player_instance.isPlaying():
                break
            xbmc.executebuiltin('Dialog.Close(okdialog,true)')
            xbmc.executebuiltin('Dialog.Close(yesnodialog,true)')
            xbmc.sleep(250)
        else:
            log("[PLAYER-MONITOR] Player did not start, exiting monitor")
            if dialog:
                try: dialog.close()
                except: pass
            xbmc.executebuiltin('Dialog.Close(all,true)')
            try: xbmcgui.Window(10000).clearProperty('tmdbmovies.release_name')
            except: pass
            
            # Stuck in OpenFile: Stop can still cancel the open.
            try:
                xbmc.Player().stop()
            except Exception:
                pass
            if hasattr(player_instance, 'trigger_rollover') and getattr(player_instance, 'source_type', None) != 'p2p':
                player_instance.trigger_rollover()
            elif getattr(player_instance, 'source_type', None) == 'p2p':
                log("[PLAYER-MONITOR] P2P source timeout - not rolling over")
                if hasattr(player_instance, '_open_sources_window'):
                    player_instance._open_sources_window()
            return
        
        log("[PLAYER-MONITOR] Player is playing, monitoring...")
        if dialog:
            try: dialog.close()
            except: pass
        player_instance.playback_start_time = time.time()
        _usenet_subs = getattr(player_instance, 'usenet_subtitles', None)
        if _usenet_subs:
            try:
                threading.Thread(target=_apply_usenet_subtitles,
                                 args=(player_instance, list(_usenet_subs)), daemon=True).start()
            except Exception as _sub_error:
                log(f"[USENET-SUBS] start failed: {_sub_error}", xbmc.LOGWARNING)

        # kodi.log offset at source start (see _nzb_damage_since).
        _log_path = ''
        _log_mark = 0
        _lf = None
        try:
            _log_path = xbmcvfs.translatePath('special://logpath/kodi.log')
            _lf = xbmcvfs.File(_log_path)
            _log_mark = _lf.size()
        except Exception:
            _log_path = ''
        finally:
            try:
                _lf.close()
            except Exception:
                pass
        
        # Skip Recap / Intro / Outro (episodes) and Credits (movies): per-segment mode (Off / Auto / Manual).
        _skip_on = False
        for _skip_key in ('skip_recap.mode', 'skip_intro.mode', 'skip_outro.mode', 'skip_credits.mode'):
            if str(ADDON.getSetting(_skip_key) or '').strip().lower() not in ('0', 'off', 'false'):
                _skip_on = True
                break
        if _skip_on and player_instance.content_type in ('tv', 'episode', 'movie'):
            try:
                from resources.lib.playback.skip_intro import execute_skip_segments
                threading.Thread(target=execute_skip_segments, args=(player_instance,), daemon=True).start()
            except Exception as e:
                log(f"[SKIP-INTRO] Trigger error: {e}", xbmc.LOGWARNING)
        # ============================================================

        if ADDON.getSetting('use_osv3_subs') == 'true':
            from resources.lib.subtitle.subtitles import _playback_imdb as subs_ctx
            from resources.lib.subtitle import run_wyzie_service
            if subs_ctx:
                log(f"[PLAYER-MONITOR] scheduling subs for {subs_ctx} in 10s")
                def _delayed_subs():
                    xbmc.sleep(10000)
                    run_wyzie_service(subs_ctx, player_instance.season, player_instance.episode)
                threading.Thread(target=_delayed_subs, daemon=True).start()
        
        last_known_progress = 0
        last_known_position = 0
        last_known_total = 0
        _last_beat = 0.0
        
        _monitor = xbmc.Monitor()
        _playback_ok = bool(getattr(player_instance, 'playback_started', False))
        while player_instance.isPlaying() and not _monitor.abortRequested():
            if time.time() - _last_beat >= 2.0:
                _monitor_beat(_claim_token)
                _last_beat = time.time()
            try:
                curr = player_instance.getTime()
                total = player_instance.getTotalTime()
                
                if curr > 0 and total > 0:
                    last_known_position = curr
                    last_known_total = total
                    last_known_progress = (curr / total) * 100
                    _playback_ok = True
                
                # Scrobble periodic la Trakt si Auto-Scrape
                if total > 0 and curr > 60: # Scadem limita la 60 secunde pentru episoade mai scurte
                    progress = (curr / total) * 100
                    
                    # --- START INVISIBLE AUTO SCRAPE (Declansat la 80% ca sa aiba timp sa caute) ---
                    # Both the ghost scrape and the next-episode prep run in the
                    # service, starting at 80%: with Skip Outro the player jumps
                    # straight to the end of the episode, so a 90% prep had no
                    # time to prepare the next source before the binge prompt.
                    is_ep = (player_instance.content_type in ['tv', 'episode']) and (player_instance.season is not None) and (player_instance.episode is not None)
                    if is_ep and progress >= 80:
                        if ADDON.getSetting('auto_scrape_next_episode') != 'false':
                            _ne_payload = None
                            if not getattr(player_instance, 'next_episode_scraped', False):
                                player_instance.next_episode_scraped = True
                                log("[PLAYER-MONITOR] 80% reached. Triggering Ghost Scraper.")
                                _ne_payload = _next_episode_job_payload(player_instance)
                                if not _submit_next_episode_job('scrape', _ne_payload):
                                    threading.Thread(target=_silent_scrape_next_episode, args=(player_instance,), daemon=True).start()
                            if not getattr(player_instance, 'next_prep_started', False):
                                player_instance.next_prep_started = True
                                log("[PLAYER-MONITOR] 80% reached. Preparing the next episode in the background.")
                                if _ne_payload is None:
                                    _ne_payload = _next_episode_job_payload(player_instance)
                                if not _submit_next_episode_job('prep', _ne_payload):
                                    threading.Thread(target=_preprepare_next_episode, args=(player_instance,),
                                                     daemon=True, name='tmdbmovies-next-prep').start()
                    # ------------------------------------------------------------------------------

                    if not player_instance.watched_marked and progress >= 90:
                        log(f"[PLAYER-MONITOR] 90% reached. Will mark on stop.")
                        player_instance.watched_marked = True
                        if not getattr(player_instance, 'next_episode_scraped', False):
                            if not _submit_next_episode_job('season', _next_episode_job_payload(player_instance)):
                                threading.Thread(target=_warmup_next_season, args=(player_instance,), daemon=True).start()
                        # Full Up Next pre-render ~35s before stop (import cost
                        # dominated). Runs in the service: a prebuild thread in
                        # this invocation kept the reusable invoker busy for
                        # ~8 s around 90% (a stop in that window delayed the
                        # list re-list). Local thread only if the service
                        # request cannot be written.
                        if not getattr(player_instance, 'upnext_warmed', False):
                            player_instance.upnext_warmed = True
                            _warm_ok = False
                            try:
                                from resources.lib.playback import post_stop_prompt as _post_stop_warm
                                _warm_ok = bool(_post_stop_warm.submit_upnext_job(0.0, watch=False))
                            except Exception:
                                _warm_ok = False
                            if not _warm_ok:
                                threading.Thread(target=_warm_upnext_lists, daemon=True).start()
                    
                    if abs(progress - player_instance.last_progress_sent) >= player_instance.scrobble_threshold:
                        player_instance._send_trakt_scrobble('scrobble', progress, duration_seconds=total, position_seconds=curr)
                        player_instance.last_progress_sent = progress
                        
            except Exception as e:
                log(f"[PLAYER-MONITOR] Loop error: {e}")
            
            # Opening (no first frame yet): swallow any error dialog early.
            if not _playback_ok:
                xbmc.executebuiltin('Dialog.Close(okdialog,true)')
                xbmc.executebuiltin('Dialog.Close(yesnodialog,true)')
            # wakes up immediately when Kodi asks the script to stop
            _monitor.waitForAbort(0.25)
        
        # Player stopped.
        _stopped_at = time.time()
        watched_duration = 0
        if player_instance.playback_start_time > 0:
            watched_duration = time.time() - player_instance.playback_start_time
        
        log(f"[PLAYER-MONITOR] Player stopped after {int(watched_duration)}s")
        # Kodi's invoker waits at script end for every Python thread of this
        # interpreter, daemon or not. One stuck thread here keeps the invoker
        # alive forever (and Kodi hangs at exit), so log what is still running.
        try:
            from resources.lib.core.threads import alive as _alive_threads
            _still = _alive_threads()
            if _still:
                log("[PLAYER-MONITOR] threads alive at stop: %s" % ', '.join(_still))
        except Exception:
            pass
        
        # Failed before the first frame: Kodi's "Playback failed" okdialog must
        # not stay on screen (the loading dialog closes ~2s after this).
        _never_started = (not _playback_ok) and last_known_progress <= 0
        if _never_started:
            log("[PLAYER-MONITOR] Playback never started - closing Kodi error dialogs")
            _close_error_dialogs_for(6.0)
        
        # Inchidem dialogurile busy ca sa nu mai apara rotita
        xbmc.executebuiltin('Dialog.Close(busydialog,true)')
        xbmc.executebuiltin('Dialog.Close(busydialognocancel,true)')
        
        # CURATAM PROPRIETATILE
        log("[PLAYER-MONITOR] Clearing Window Properties.")
        try:
            win = xbmcgui.Window(10000)
            props_to_clear = [
                'tmdb_id', 'TMDb_ID', 'tmdb', 'TMDb', 'VideoPlayer.TMDb',
                'imdb_id', 'IMDb_ID', 'imdb', 'IMDb', 'VideoPlayer.IMDb', 'VideoPlayer.IMDBNumber',
                'season', 'episode',
                'tmdbmovies.release_name', 'tmdbmovies.title', 'tmdbmovies.poster', 'tmdbmovies.plot',
                'tmdbmovies.fanart', 'tmdbmovies.clearlogo', 'tmdbmovies.total_results', 'tmdbmovies.icon',
                'tmdbmovies.flag_ro', 'tmdbmovies.torrent.name', 'tmdbmovies.count_4k', 'tmdbmovies.count_1080p',
                'tmdbmovies.count_720p', 'tmdbmovies.count_sd', 'tmdbmovies.has_ro_sub', 'tmdbmovies.sub_text_label',
            ]
            for prop in props_to_clear: win.clearProperty(prop)
            if hasattr(player_instance, '_clear_own_playing'):
                player_instance._clear_own_playing()
        except Exception as e:
            log(f"[PLAYER-MONITOR] Error clearing properties: {e}")
        try:
            from resources.lib.providers.watched_provider import wipe_plugin_bookmarks
            wipe_plugin_bookmarks()
        except Exception as e:
            log(f"[PLAYER-MONITOR] Error wiping plugin bookmarks: {e}")
        
        # NZB damage rollover only on the real kodi.log signature.
        _failed_stream = None
        try:
            _failed_stream = player_instance.streams[player_instance.start_index]
        except Exception:
            pass
        _is_usenet_source = bool(_failed_stream) and (
            _failed_stream.get('provider_id') == 'usenet_nzb'
            or bool(_failed_stream.get('usenet')))
        _near_end = last_known_total > 0 and last_known_progress >= 95
        _damage_line = ''
        if (_is_usenet_source and _log_path
                and not getattr(player_instance, 'rollover_triggered', False)
                and not getattr(player_instance, 'user_stopped', False)):
            _damage_line = _nzb_damage_since(_log_path, _log_mark)
        if _damage_line and not _near_end:
            log("[PLAYER-MONITOR] Usenet source damaged (%s) - trying next" % _damage_line)
            _show_usenet_failover('articles missing')
            _monitor_release(_claim_token)
            player_instance.trigger_rollover(allow_started=True)
            return

        # A source that closed before the first frame (EasyNews Direct timeout,
        # empty stream) never fires onPlayBackError, so the rollover has to
        # start here or the viewer is left in the list with nothing playing.
        if (_never_started and not getattr(player_instance, 'user_stopped', False)
                and not getattr(player_instance, 'rollover_triggered', False)
                and getattr(player_instance, 'source_type', None) != 'p2p'
                and getattr(player_instance, 'streams', None)
                and getattr(player_instance, 'rollover_args', None) is not None):
            log("[PLAYER-MONITOR] Playback never started - trying the next source")
            _monitor_release(_claim_token)
            player_instance.trigger_rollover(allow_started=True)
            return
        
        # VALIDARE DATE PENTRU SALVARE
        if last_known_progress <= 0 or last_known_total <= 0:
            log(f"[PLAYER-MONITOR] No valid progress ({last_known_progress:.2f}%), skipping save")
            return
        
        mins = int(last_known_position) // 60
        secs = int(last_known_position) % 60
        log(f"[PLAYER-MONITOR] ✓ Final position: {mins}m {secs}s ({last_known_progress:.2f}%)")
        
        # Remove Kodi's wrongly-set watched tick.
        if last_known_total > 0 and last_known_total < MIN_REAL_VIDEO_SECONDS:
            log(f"[PLAYER-MONITOR] Video scurt detectat ({last_known_total}s). Este un video DUMMY! Anulam marcarea automata Kodi.")
            try:
                import json
                if player_instance.content_type == 'movie':
                    q = {"jsonrpc": "2.0", "method": "VideoLibrary.GetMovies", "params": {"properties": ["title", "year", "playcount"], "filter": {"field": "title", "operator": "is", "value": player_instance.title}}, "id": 1}
                    res = json.loads(xbmc.executeJSONRPC(json.dumps(q)))
                    for m in res.get('result', {}).get('movies', []):
                        if str(m.get('year', '')) == str(player_instance.year) or not player_instance.year:
                            if m.get('playcount', 0) != 0:
                                xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetMovieDetails", "params": {"movieid": m['movieid'], "playcount": 0}, "id": 1}))
                                log(f"[PLAYER-MONITOR] Success: Am sters bifa Kodi pentru filmul {player_instance.title}")
                            else:
                                log(f"[PLAYER-MONITOR] Bifa Kodi deja 0 pentru filmul {player_instance.title}, skip scriere")
                            break
                else:
                    if player_instance.tvshowtitle:
                        q = {"jsonrpc": "2.0", "method": "VideoLibrary.GetTVShows", "params": {"properties": ["title"], "filter": {"field": "title", "operator": "is", "value": player_instance.tvshowtitle}}, "id": 1}
                        res = json.loads(xbmc.executeJSONRPC(json.dumps(q)))
                        shows = res.get('result', {}).get('tvshows', [])
                        if shows:
                            tvshowid = shows[0]['tvshowid']
                            q_ep = {"jsonrpc": "2.0", "method": "VideoLibrary.GetEpisodes", "params": {"tvshowid": tvshowid, "season": player_instance.season, "properties": ["episode", "playcount"], "filter": {"field": "episode", "operator": "is", "value": str(player_instance.episode)}}, "id": 1}
                            res_ep = json.loads(xbmc.executeJSONRPC(json.dumps(q_ep)))
                            eps = res_ep.get('result', {}).get('episodes', [])
                            if eps:
                                if eps[0].get('playcount', 0) != 0:
                                    xbmc.executeJSONRPC(json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.SetEpisodeDetails", "params": {"episodeid": eps[0]['episodeid'], "playcount": 0}, "id": 1}))
                                    log(f"[PLAYER-MONITOR] Success: Am sters bifa Kodi pentru episodul S{player_instance.season}E{player_instance.episode}")
                                else:
                                    log(f"[PLAYER-MONITOR] Bifa Kodi deja 0 pentru episodul S{player_instance.season}E{player_instance.episode}, skip scriere")
            except Exception as e:
                log(f"[PLAYER-MONITOR] Delete errora bifei Kodi: {e}")
                
            # Fortam duratele la 0 ca sa fie considerata o vizionare fantoma si stearsa din baza de date locala
            watched_duration = 0
            last_known_position = 0
        # ============================================================

        # SALVARE PROGRES (LOGICA NOUA)
        # Post-stop work runs in the service, not in this invocation: Kodi's
        # reusable invoker waits at script end for every Python thread of this
        # interpreter, so threads left here block the next plugin call (the
        # list re-list after stop) until they finish -> blank window, BusyDialog
        # and Back cancels the listing (GetDirectory failed -> empty root).
        try:
            from resources.lib.playback import post_stop_prompt as _post_stop
            _ps_payload = _post_stop.build_stop_payload(
                player_instance, stopped_at=_stopped_at,
                progress=last_known_progress, position=last_known_position,
                total=last_known_total, watched_duration=watched_duration)
            if _post_stop.submit_stop(_ps_payload):
                log("[PLAYER-MONITOR] post-stop trimis la service")
            else:
                log("[PLAYER-MONITOR] post-stop submit esuat - rulez local")
                run_post_stop(_ps_payload)
        except Exception as _ps_error:
            log(f"[PLAYER-MONITOR] post-stop handoff error: {_ps_error}")
        log("[PLAYER-MONITOR] Monitor thread finished")
    
    def _monitor_entry():
        """Infasuratoare: garanteaza stingerea flagului 'redare activa'.

        monitor_loop() are 11 return-uri anticipate (playerul nu porneste, eroare
        de scanare, abandon de la scrobble etc.). Fara acest wrapper, oricare dintre
        ele ar lasa flagul aprins si, pana la plagiu, AR BLOCA invalidarea listelor
        in tot addonul (watchlist, favorite, cautare, trending) - nu doar Up Next.
        """
        try:
            monitor_loop()
        finally:
            try:
                from resources.lib.core.cache import set_playback_active as _spa1
                _spa1(False)
            except Exception:
                pass
            try:
                if hasattr(player_instance, '_clear_own_playing'):
                    player_instance._clear_own_playing()
            except Exception:
                pass
            _monitor_release(_claim_token)

    _player_monitor = threading.Thread(target=_monitor_entry, daemon=True,
                                      name='PLAYER-MONITOR')
    threading.Thread(target=_busy_watcher, args=(player_instance,),
                     daemon=True).start()
    _player_monitor.start()


def is_sd_or_720p(stream):
    """Verifica daca sursa este SD sau 720p (sub 1080p)."""
    full_info = (stream.get('name', '') + stream.get('title', '')).lower()
    
    # Eliminam fals-pozitivele pentru verificare 4K pur
    clean_info = full_info.replace('ds4k', '').replace('sdr4k', '').replace('hdr4k', '').replace('4khdhub', '')
    
    # Daca are mai multe rezolutii, e link generic, deci il tratam ca SD/720p
    res_count = sum(1 for r in ['2160p', '1080p', '720p', '480p', '360p'] if r in full_info)
    if '4k' in clean_info and '2160p' not in full_info: res_count += 1
    if res_count >= 2:
        return True
    
    # Daca are 1080p sau 4K pur, NU e SD/720p
    if '1080' in full_info or '2160' in full_info or '4k' in clean_info:
        return False
    
    # Daca are 720p sau rezolutie mai mica
    if '720' in full_info or '480' in full_info or '360' in full_info:
        return True
    
    # Daca nu are nicio rezolutie specificata
    has_quality = any(x in full_info for x in['1080', '720', '480', '360', '2160', '4k'])
    if not has_quality:
        return True  
    
    return False


# Results window formatter.
def format_for_results_window(streams, poster_url, meta=None):
    window_results =[]
    
    # Pre-compute override name from meta for custom providers
    _override_name = ''
    if meta:
        _title_name = meta.get('tvshowtitle') or meta.get('title', '')
        _title_season = meta.get('season')
        _title_episode = meta.get('episode')
        if _title_season is not None and _title_episode is not None:
            _override_name = f"{_title_name} S{int(_title_season):02d}E{int(_title_episode):02d}" if _title_name else ''
        else:
            _title_year = str(meta.get('year', ''))
            _override_name = f"{_title_name} ({_title_year})" if _title_name and _title_year else _title_name
    
    for src_index, s in enumerate(streams):
        info_extr = extract_stream_info(s)
        
        raw_name = s.get('title', '')
        if not raw_name or len(raw_name) < 5:
            raw_name = s.get('name', '')
        raw_name = ''.join(c for c in raw_name if ord(c) <= 0xFFFF)
        
        # Override name for custom providers with "Use movie title as name" enabled
        pid = s.get('provider_id', '')
        if pid in ('custom1', 'custom2', 'custom3', 'custom4', 'custom5') and _override_name:
            setting_val = ADDON.getSetting(f'{pid}_use_title')
            if setting_val == 'true':
                raw_name = _override_name
        # --- PROTECTIE STRICTA PENTRU 'info' ---
        original_info = s.get('info')
        stream_info = {}
        
        # Dict copied; text (old cache) isolated so .get() cannot fail.
        if isinstance(original_info, dict):
            stream_info = original_info.copy()
        elif isinstance(original_info, str):
            stream_info['original_info_str'] = original_info
            
        stream_info['quality'] = info_extr['quality']
        stream_info['size'] = info_extr['size']
        stream_info['provider'] = info_extr['provider']
        stream_info['source_provider'] = info_extr['source_provider']
        stream_info['server'] = info_extr['server']
        stream_info['tags'] = info_extr['tags']
        
        # Acum folosim get pe stream_info (care e GARANTAT dictionar), evitand AttributeError
        stream_info['debrid_service'] = stream_info.get('debrid_service', '')
        stream_info['is_cached'] = stream_info.get('is_cached', False)
        stream_info['is_cloud'] = stream_info.get('is_cloud', False)
        stream_info['addon'] = stream_info.get('addon', '')
        stream_info['indexer'] = stream_info.get('indexer', '')
        stream_info['seeders'] = stream_info.get('seeders', 0)
        stream_info['releaseGroup'] = stream_info.get('releaseGroup', '')
        if not stream_info['releaseGroup']:
            try:
                stream_info['releaseGroup'] = _extract_release_group(raw_name) or ''
            except:
                stream_info['releaseGroup'] = ''
        
        window_results.append({
            'name': raw_name,
            'url': s.get('url', ''),
            'info': stream_info,
            'src_index': src_index,
            'raw_stream_data': s 
        })
    return window_results


# Play with rollover (final version).
def play_with_rollover(*args, **kwargs):
    try:
        return _play_with_rollover_inner(*args, **kwargs)
    finally:
        # Loading dialog spans all attempts; watchdog closes it.
        _loading_dialog['done'] = True
        # The "Testing source..." bar must never outlive the attempt loop
        # (viewer cancel / stale attempt / error return before playback).
        _close_progress_bg()


def _play_with_rollover_inner(streams, start_index, tmdb_id, c_type, season, episode, info_tag, unique_ids, art, properties, resume_time=0, from_resolve=False, resolve_only=False, native_resume_mode=False, seek_override=None):

    log("[PLAYER] === PLAY_WITH_ROLLOVER START ===")
    _mark_searching(6.0)
    _attempt = begin_play_attempt()
    seek_override = seek_override if seek_override in ('seek', 'noseek') else None
    
    # Clear window properties at start (no traces from other addons).
    win = xbmcgui.Window(10000)

    try:
        win.clearProperty('tmdbmovies.usenet_continue')
    except Exception:
        pass
    try:
        _clear_next_prep()
    except Exception:
        pass

    try:
        _alt_prop = win.getProperty('tmdbmovies.alt_numbering') or ''
        _om, _am = _alt_prop.split('=') if '=' in _alt_prop else ('', '')
        _o = _om.split(':'); _a = _am.split(':')
        if len(_o) == 3 and len(_a) == 2 and _o == [str(tmdb_id), str(season), str(episode)]:
            _alt_s, _alt_e = int(_a[0]), int(_a[1])
        else:
            _alt_s, _alt_e = None, None
    except:
        _alt_s, _alt_e = None, None

    if _alt_s is None and c_type == 'tv' and season and episode and tmdb_id:
        try:
            _alt_on2 = ADDON.getSetting('anime_alt_numbering') == 'true'
        except:
            _alt_on2 = True
        if _alt_on2:
            try:
                from resources.lib.api.tmdb_api import get_episode_numbering_map as _getmap2
                _m2 = _getmap2(tmdb_id) or {}
                _a2 = _m2.get((int(season), int(episode)))
                if _a2 and tuple(_a2) != (int(season), int(episode)):
                    _alt_s, _alt_e = int(_a2[0]), int(_a2[1])
                    log(f"[PLAYER] Alt numbering from map (cache-hit play): S{season}E{episode} -> S{_alt_s}E{_alt_e}")
            except: pass

    props_to_clear = [
        'tmdb_id', 'TMDb_ID', 'tmdb', 'VideoPlayer.TMDb',
        'imdb_id', 'IMDb_ID', 'imdb', 'VideoPlayer.IMDb', 'VideoPlayer.IMDBNumber',
        'tmdbmovies.alt_numbering',
        'tmdbmovies.release_name',
        'tmdbmovies.title', 'tmdbmovies.poster', 'tmdbmovies.plot', 'tmdbmovies.fanart', 'tmdbmovies.clearlogo',
        'tmdbmovies.total_results', 'tmdbmovies.icon', 'tmdbmovies.flag_ro', 'tmdbmovies.torrent.name',
        'tmdbmovies.count_4k', 'tmdbmovies.count_1080p', 'tmdbmovies.count_720p', 'tmdbmovies.count_sd',
        'tmdbmovies.has_ro_sub', 'tmdbmovies.sub_text_label'
    ]
    for prop in props_to_clear:
        win.clearProperty(prop)
    
    log('[PLAYER] Window Properties curatate la inceput')

    # Loading screen: always on TV launches (flag the prepare phase for the TV
    # pill/busy guard); in the classic interface only for EasyNews Direct / NZB
    # sources, which take long to open.
    try:
        _from_tv = win.getProperty('tmdbmovies.from_tv') == '1'
        _start_stream = streams[start_index] if streams and 0 <= start_index < len(streams) else {}
        if _from_tv:
            win.setProperty('tmdbmovies.play_resolving', '1')
        if _from_tv or (not resolve_only and _wants_loading_dialog(_start_stream)):
            if not str((_start_stream or {}).get('provider_id', '')).startswith('p2p_'):
                _open_loading_dialog(art, build_source_info_lines(_start_stream, start_index), _start_stream)
            # No watcher thread here (one before PlayFile blocked all opens).
    except Exception:
        pass

    # SETAM ID-URILE CORECTE IMEDIAT (inclusiv variantele fara _ID pentru SubStudio)
    if tmdb_id:
        win.setProperty('tmdb_id', str(tmdb_id))
        win.setProperty('TMDb_ID', str(tmdb_id))
        win.setProperty('TMDb', str(tmdb_id))
    
    final_imdb_id = unique_ids.get('imdb') if unique_ids else None
    if final_imdb_id:
        win.setProperty('imdb_id', str(final_imdb_id))
        win.setProperty('IMDb_ID', str(final_imdb_id))
        win.setProperty('IMDb', str(final_imdb_id))
        
    if season:
        win.setProperty('season', str(_alt_s if _alt_s is not None else season))
    else:
        win.clearProperty('season')

    if episode:
        win.setProperty('episode', str(_alt_e if _alt_e is not None else episode))
    else:
        win.clearProperty('episode')
    # ===========================================================================
    
    xbmc.PlayList(xbmc.PLAYLIST_VIDEO).clear()
    xbmc.PlayList(xbmc.PLAYLIST_MUSIC).clear()
    xbmc.executebuiltin('Playlist.Clear')
    
    if not from_resolve:
        xbmc.executebuiltin('Dialog.Close(busydialog)')
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')
    
    if xbmc.Player().isPlaying():
        xbmc.Player().stop()
        xbmc.sleep(300)

    total_streams = len(streams)
    log(f"[PLAYER] Total sources: {total_streams}")
    log(f"[PLAYER] Starting from source {start_index + 1}")
    
    p_title = info_tag.get('title', 'Unknown')
    p_year = info_tag.get('year', '')

    from resources.lib.core.utils import clean_text
    
    bad_domains =[
        'video-leech.pro', 'video-seed.pro',
    ]
    
    valid_url = None
    valid_index = -1
    p_dialog = None
    p2p_aborted = False
    pack_file = ''
    _usenet_subs = []

    # Determine initial source type for rollover grouping
    first_stream = streams[start_index]
    first_prov = str(first_stream.get('provider_id', ''))
    if first_prov.startswith('p2p_'):
        initial_type = 'p2p'
    elif not _is_usenet_stream(first_stream) and classify_stream_source(first_stream) in ('aio', 'stremio'):
        initial_type = 'aio_stremio'
    else:
        initial_type = 'http'
    log(f"[PLAYER] Initial source type: {initial_type} (provider: {first_prov})")

    try:
        _allow_iso = ADDON.getSetting('usenet_nzb.allow_iso') == 'true'
    except Exception:
        _allow_iso = False

    for i in range(start_index, total_streams):
        if not _play_attempt_is_current(_attempt):
            log("[PLAYER] Stale rollover attempt cancelled")
            return
        if _loading_cancelled():
            log("[PLAYER] Loading dialog cancelled by viewer - aborting rollover")
            try:
                _cwin = xbmcgui.Window(10000)
                _cwin.clearProperty('tmdbmovies.play_resolving')
                _cwin.clearProperty('tmdbmovies.from_tv')
            except Exception:
                pass
            _close_loading_dialog('cancelled-rollover')
            return
        try:
            stream = streams[i]
            pack_file = ''
            url = stream.get('url', '')

            _why_fake = _fake_stream_reason(stream, _allow_iso)
            if _why_fake:
                log(f"[PLAYER] Skip source {i+1}: {_why_fake}")
                continue

            is_usenet = _is_usenet_stream(stream)
            is_aio = not is_usenet and classify_stream_source(stream) in ('aio', 'stremio')
            is_p2p = str(stream.get('provider_id', '')).startswith('p2p_')
            current_type = 'p2p' if is_p2p else ('aio_stremio' if is_aio else 'http')

            # Skip sources that don't match the initial type
            if current_type != initial_type:
                log(f"[PLAYER] Skip source {i+1}: type {current_type} != {initial_type}")
                continue

            if not is_p2p and _loading_dialog.get('active'):
                _set_loading_lines(build_source_info_lines(stream, i), _stream_quality_flag(stream))

            if is_p2p:
                try:
                    if _loading_dialog.get('active'):
                        _close_loading_dialog('p2p')
                    from resources.lib.torrserver.torrserver_engine import get_torrserver_url
                    item_info = {
                        'Title': info_tag.get('title', 'Torrent Stream'),
                        'Poster': art.get('poster', ''),
                        'Fanart': art.get('fanart', ''),
                        'ClearLogo': art.get('clearlogo', ''),
                        'Season': season,
                        'Episode': episode,
                        'year': info_tag.get('year', ''),
                    }
                    # Build bridge info for progress bar display
                    _raw_n = stream.get('name', 'Unknown')
                    _full_i = (_raw_n + stream.get('title', '')).lower()
                    _clean_i = _full_i.replace('ds4k', '').replace('sdr4k', '').replace('hdr4k', '').replace('4khdhub', '')
                    if '2160' in _clean_i: bridge_quality = '4K'
                    elif '1080' in _clean_i: bridge_quality = '1080p'
                    elif '720' in _clean_i: bridge_quality = '720p'
                    elif '4k' in _clean_i: bridge_quality = '4K'
                    else: bridge_quality = 'SD'
                    bridge_lines = build_source_info_lines(stream, i)
                    bridge_info = {
                        'lines': bridge_lines,
                        'quality': bridge_quality,
                    }
                    ts_url = get_torrserver_url(url, item_info, bridge_info=bridge_info,
                                                torrent_b64=stream.get('_torrent_b64') or '')
                    if ts_url:
                        log("[PLAYER] P2P resolved via TorrServer: %s" % ts_url[:60])
                        try:
                            pack_file = xbmcgui.Window(10000).getProperty('tmdbmovies.torrserver_file') or ''
                        except Exception:
                            pack_file = ''
                        if pack_file:
                            log("[PLAYER] P2P file: %s" % pack_file)
                        valid_url = ts_url
                        valid_index = i
                        break
                    else:
                        log("[PLAYER] P2P resolution failed, stopping all P2P attempts")
                        p2p_aborted = True
                        break
                except Exception as e:
                    log("[PLAYER] P2P error: %s" % str(e))
                    p2p_aborted = True
                    break

            # AIO/Debrid: skip intermediate code, go straight to playback
            if is_aio or any(x in (url or '').lower() for x in ['real-debrid.com', 'alldebrid', 'premiumize', 'torbox', 'debrid']):
                if (is_aio and str(stream.get('provider_id', '')) != 'easynews_direct'
                        and ADDON.getSetting('aio_verify_links') == 'true'):
                    if p_dialog is None:
                        p_dialog = _track_progress_bg(xbmcgui.DialogProgressBG())
                        p_dialog.create("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", "Testing source...")
                    counter_str = f"[B][COLOR yellow]{i+1}[/COLOR][COLOR gray]/[/COLOR][COLOR FF6AFB92]{total_streams}[/COLOR][/B]"
                    display_name = clean_text(stream.get('name', 'Unknown')).replace('\n', ' ')[:50]
                    try: skin_type = ADDON.getSetting('skin_type')
                    except: skin_type = '0'
                    if skin_type == '1':
                        msg = f"{counter_str} [COLOR FFFF69B4]{display_name}[/COLOR]"
                    else:
                        msg = f"Waiting for response from {counter_str}\n[COLOR FFFF69B4]{display_name}[/COLOR]"
                    p_dialog.update(int(((i - start_index + 1) / max(1, total_streams - start_index)) * 100), message=msg)
                    resolved = _fast_aio_resolve_link(url)
                    if not resolved:
                        log(f"[PLAYER] AIO source {i+1} resolve check failed, trying next")
                        continue
                    if not _play_attempt_is_current(_attempt):
                        log("[PLAYER] Stale rollover attempt cancelled")
                        return
                    url = resolved
                valid_url = url
                valid_index = i
                log(f"[PLAYER] AIO/Debrid source {i+1}: direct play")
                break
            
            # Usenet (NZB): the native VFS add-on reads it, the local server stays as fallback
            if stream.get('usenet') and not url:
                _usenet_meta = stream.get('usenet') or {}
                _usenet_nzb = _usenet_meta.get('nzb_url', '')
                _usenet_indexer = str(_usenet_meta.get('indexer') or stream.get('server') or '').strip()
                _usenet_url, _usenet_why, _usenet_retry = '', '', True
                try:
                    from resources.lib.usenet import vfs as _usenet_vfs
                    if _usenet_vfs.enabled() and _usenet_vfs.available():
                        _usenet_url, _usenet_why, _usenet_retry = _usenet_vfs.prepare_stream(
                            _usenet_nzb, season=season, episode=episode,
                            alt_season=_alt_s, alt_episode=_alt_e,
                            should_continue=lambda: _play_attempt_is_current(_attempt),
                            indexer_name=_usenet_indexer)
                        if not _play_attempt_is_current(_attempt):
                            log("[PLAYER] stale Usenet preparation ignored - a newer source was started")
                            return
                        if not _usenet_url:
                            if _usenet_retry:
                                log(f"[PLAYER] Usenet VFS handed over: {_usenet_why}", xbmc.LOGINFO)
                            else:
                                log(f"[PLAYER] Usenet VFS failed: {_usenet_why}", xbmc.LOGWARNING)
                                _record_usenet_outcome(_usenet_indexer, False)
                                if stream.get('_continue_pack'):
                                    _clear_pack_open(stream)
                                if i + 1 < total_streams:
                                    _show_usenet_failover(_usenet_why)
                                continue
                    else:
                        _usenet_why = 'the VFS add-on is off'
                except Exception as _usenet_error:
                    _usenet_why = str(_usenet_error)[:90]
                if not _usenet_url:
                    try:
                        from resources.lib.usenet import server as _usenet_server
                        _usenet_url, _usenet_why = _usenet_server.prepare_stream(
                            _usenet_nzb, season=season, episode=episode,
                            alt_season=_alt_s, alt_episode=_alt_e,
                            indexer_name=_usenet_indexer)
                    except Exception as _usenet_error:
                        _usenet_url, _usenet_why = '', str(_usenet_error)[:90]
                if not _usenet_url:
                    _record_usenet_outcome(_usenet_indexer, False)
                    log(f"[PLAYER] Usenet release skipped: {_usenet_why}", xbmc.LOGWARNING)
                    if stream.get('_continue_pack'):
                        _clear_pack_open(stream)
                    if i + 1 < total_streams:
                        _show_usenet_failover(_usenet_why)
                    continue
                if not _play_attempt_is_current(_attempt):
                    log("[PLAYER] stale Usenet preparation ignored - a newer source was started")
                    return
                _record_usenet_outcome(_usenet_indexer, True)
                url = _usenet_url
                log(f"[PLAYER] Usenet ready: {url}")
                _usenet_subs = []
                try:
                    from urllib.request import urlopen as _sub_open
                    _sp = urllib.parse.urlparse(url)
                    _segs = [piece for piece in _sp.path.split('/') if piece]
                    if _sp.scheme.startswith('http') and len(_segs) >= 2 and _segs[0] == 'stream':
                        _base = '%s://%s' % (_sp.scheme, _sp.netloc)
                        _tok = _segs[1]
                        with _sub_open(_base + '/subs/%s/list' % _tok, timeout=5) as _answer:
                            _manifest = json.loads(_answer.read().decode('utf-8'))
                        for _entry in (_manifest.get('subtitles') or []):
                            _sub_name = _entry.get('name') or 'subtitle.srt'
                            _usenet_subs.append({
                                'name': _sub_name,
                                'lang': _entry.get('lang') or 'und',
                                'url': '%s/subs/%s/%d/%s' % (
                                    _base, _tok, int(_entry.get('index') or 0),
                                    urllib.parse.quote(_sub_name)),
                            })
                        if _usenet_subs:
                            log(f"[PLAYER] Usenet subtitles: {len(_usenet_subs)} found")
                except Exception as _sub_error:
                    log(f"[PLAYER] Usenet subtitles list failed: {_sub_error}", xbmc.LOGWARNING)
                _pack_record = {}
                try:
                    from resources.lib.usenet import config as _pack_config
                    _pack_key = _pack_config.nzb_key(_usenet_nzb)
                    _pack_record = _pack_config.release_records().get(_pack_key) or {}
                except Exception:
                    pass
                _pack_episodes = _pack_record.get('per_episode') or {}
                try:
                    from resources.lib.playback.results_window import is_season_pack
                    _named_pack = bool(is_season_pack(stream.get('name') or ''))
                except Exception:
                    _named_pack = False
                if len(_pack_episodes) > 1 or _named_pack:
                    try:
                        _served_name = urllib.parse.unquote(url.split('?', 1)[0].rsplit('/', 1)[-1])
                        if _served_name and '.' in _served_name:
                            pack_file = _served_name
                            log(f"[PLAYER] Usenet pack file: {pack_file}")
                    except Exception:
                        pass
                try:
                    import json as _pack_json
                    if _pack_record.get('pack') and _pack_record.get('per_episode'):
                        win.setProperty('tmdbmovies.usenet_continue', _pack_json.dumps({
                            'url': _usenet_nzb,
                            'name': stream.get('name') or '',
                            'indexer': stream.get('server') or '',
                            'quality': stream.get('quality') or '',
                            'size': int(_usenet_meta.get('size') or 0),
                            'tmdb': str(tmdb_id),
                        }))
                except Exception:
                    pass

            if not url: continue
            if not url.startswith(('http://', 'https://', 'file://', 'tmdbm://')): continue
            
            base_url_check = url.split('|')[0].lower()
            if any(bad in base_url_check for bad in bad_domains):
                continue
            
            raw_name = stream.get('name', '').lower()
            provider_id = stream.get('provider_id', '').lower()
            is_sooti = 'sooti' in raw_name or 'sooti' in provider_id or 'sootio' in raw_name or 'sooti' in url.lower()
            
            raw_n = stream.get('name', 'Unknown')
            display_name = clean_text(raw_n).replace('\n', ' ')
            display_name = display_name.replace('Sooti', 'Sootio').replace('XDM', 'XDMovies')
            display_name = display_name[:50] 

            full_info = (raw_n + stream.get('title', '')).lower()
            c_qual = "FF1E90FF"
            stream_q = str(stream.get('quality') or '').strip().lower()
            qual_txt = {'4k': '4K', '2160p': '4K', '1080p': '1080p', '720p': '720p', '480p': '480p'}.get(stream_q, 'SD')
            
            clean_info = full_info.replace('ds4k', '').replace('sdr4k', '').replace('hdr4k', '').replace('4khdhub', '')
            res_count = sum(1 for r in['2160p', '1080p', '720p', '480p', '360p'] if r in full_info)
            if '4k' in clean_info and '2160p' not in full_info: res_count += 1
            
            if qual_txt == 'SD':
                if res_count >= 2:
                    if '2160' in clean_info or '4k' in clean_info:
                        qual_txt = "4K"; c_qual = "FFFF00FF"
                    elif '1080' in clean_info:
                        qual_txt = "1080p"; c_qual = "FF7CFC00"
                    elif '720' in clean_info:
                        qual_txt = "720p"; c_qual = "FFBA55D3"
                    else:
                        qual_txt = "SD"; c_qual = "FF1E90FF"
                elif '2160' in clean_info or '4k' in clean_info:
                    qual_txt = "4K"; c_qual = "FFFF00FF" 
                elif '1080' in clean_info:
                    qual_txt = "1080p"; c_qual = "FF7CFC00" 
                elif '720' in clean_info:
                    qual_txt = "720p"; c_qual = "FFBA55D3" 
                elif '480' in clean_info:
                    qual_txt = "480p"
            if qual_txt == '4K':
                c_qual = "FFFF00FF"
            elif qual_txt == '1080p':
                c_qual = "FF7CFC00"
            elif qual_txt == '720p':
                c_qual = "FFBA55D3"
            
            # Show progress dialog for ALL sources (AIO/Stremio included)
            if p_dialog is None:
                p_dialog = _track_progress_bg(xbmcgui.DialogProgressBG())
                p_dialog.create("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", "Testing source...")
                
            counter_str = f"[B][COLOR yellow]{i+1}[/COLOR][COLOR gray]/[/COLOR][COLOR FF6AFB92]{total_streams}[/COLOR][/B]"
            try: skin_type = ADDON.getSetting('skin_type')
            except: skin_type = '0'
            if skin_type == '1':
                msg = f"{counter_str} [COLOR FFFF69B4]{display_name}[/COLOR] • [B][COLOR {c_qual}]{qual_txt}[/COLOR][/B]"
            else:
                msg = f"Waiting for response from {counter_str}\n[COLOR FFFF69B4]{display_name}[/COLOR] • [B][COLOR {c_qual}]{qual_txt}[/COLOR][/B]"
            p_dialog.update(int(((i - start_index + 1) / max(1, total_streams - start_index)) * 100), message=msg)

            log(f"[PLAYER] Testing source {i+1}: {provider_id} | {display_name} [{qual_txt}]")

            try:
                base_url = url.split('|')[0]
                check_headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
                if '|' in url:
                    try: check_headers = dict(urllib.parse.parse_qsl(url.split('|')[1]))
                    except: pass
                
                is_valid = False
                if is_aio or any(x in base_url.lower() for x in['real-debrid.com', 'alldebrid', 'premiumize', 'torbox', 'debrid']):
                    is_valid = True
                    log(f"[PLAYER] Sursa AIO/Debrid detectata -> Bypass verificare.")
                
                # VOE resolve via ResolveURL (upstream voesx.py).
                if _is_voe_url(base_url) and not is_valid and _get_resolveurl():
                    try:
                        log(f"[PLAYER] Detectat link VOE: {base_url[:60]}. Incercam ResolveURL...")
                        final_link = _get_resolveurl().resolve(url)
                        if final_link and final_link != url:
                            url = final_link
                            if '|' not in url:
                                url = f"{url}|Referer=https://voe.sx/"
                            base_url = url.split('|')[0]
                            log(f"[PLAYER] VOE Resolved: {base_url[:60]}...")
                            is_valid = True
                        else:
                            log("[PLAYER] VOE Resolve FAILED. Vom sari peste aceasta sursa.")
                            is_valid = False
                    except Exception as e:
                        log(f"[PLAYER] VOE Resolve error: {e}")
                        is_valid = False
                
                # RESOLVE VSEMBED / PRIMESRC.ME via Thrax (ambele folosesc primesrc.me/api/v1/l?key=)
                if provider_id in ('vsembed', 'primesrcme') or 'primesrc.me/api/v1/l' in base_url.lower():
                    try:
                        log("[PLAYER] Resolving PrimeSrc.me link...")
                        from resources.lib.playback.scraper import resolve_primesrcme
                        resolved_url = resolve_primesrcme(url, tmdb_id=stream.get('tmdb_id'))
                        if resolved_url:
                            url = resolved_url
                            base_url = url.split('|')[0]
                            log(f"[PLAYER] PrimeSrc Resolved to: {base_url[:60]}...")

                            if _get_resolveurl():
                                log(f"[PLAYER] Incercam ResolveURL pentru: {url}")
                                try:
                                    final_link = _get_resolveurl().resolve(url)
                                    if final_link:
                                        url = final_link
                                        base_url = url.split('|')[0]
                                        log(f"[PLAYER] ResolveURL succes: {base_url[:60]}...")

                                except Exception as re_err:
                                    log(f"[PLAYER] ResolveURL eroare: {re_err}")

                            is_valid = True
                        else:
                            log("[PLAYER] PrimeSrc Resolve FAILED")
                            is_valid = False
                    except Exception as e:
                        log(f"[PLAYER] PrimeSrc Resolve error: {e}")
                        is_valid = False
                
                if 'net52.cc' in base_url.lower() and '.m3u8' in base_url.lower():
                    url, check_headers, nm_skip = _netmirror_prepare(stream, url, check_headers)
                    if nm_skip:
                        continue
                    if url != stream.get('url'):
                        stream['url'] = url
                    base_url = url.split('|')[0]

                if not is_valid:
                    if is_aio or any(x in base_url.lower() for x in['real-debrid.com', 'alldebrid', 'premiumize', 'torbox', 'debrid']):
                        is_valid = True
                        log(f"[PLAYER] Sursa AIO/Debrid detectata -> Bypass verificare.")
                    else:
                        is_valid = check_url_validity(base_url, headers=check_headers)

                if is_valid and is_sooti:
                    if PLAYER_AUDIO_CHECK_ONLY_SD:
                        if is_sd_or_720p(stream):
                            if check_sooti_audio_only(base_url, headers=check_headers):
                                is_valid = False
                    else:
                        if check_sooti_audio_only(base_url, headers=check_headers):
                            is_valid = False
                
                if is_valid:
                    valid_url = url
                    valid_index = i
                    log(f"[PLAYER] ✓ SURSA VALIDA: {i + 1}")
                    break
            except Exception as e:
                log(f"[PLAYER] Error verificare: {e}")
                continue
                
        except Exception as e:
            log(f"[PLAYER] Error sursa {i+1}: {e}", xbmc.LOGERROR)
            continue
    
    if valid_url:
        if not _play_attempt_is_current(_attempt):
            log("[PLAYER] stale source ignored before playback")
            return
        if _loading_cancelled():
            log("[PLAYER] Loading dialog cancelled by viewer - aborting before PlayFile")
            try:
                _cwin = xbmcgui.Window(10000)
                _cwin.clearProperty('tmdbmovies.play_resolving')
                _cwin.clearProperty('tmdbmovies.from_tv')
            except Exception:
                pass
            _close_loading_dialog('cancelled-before-playfile')
            return
        log(f"[PLAYER] === START PLAYBACK SOURCE {valid_index + 1} ===")
        
        # Android: skip Playlist.Clear (inutil, ca Redlight)
        if not _IS_ANDROID:
            xbmc.PlayList(xbmc.PLAYLIST_VIDEO).clear()
            xbmc.executebuiltin('Playlist.Clear')
        
        global _active_player
        

        # Extragem titlul serialului din info_tag, deoarece final_show_title nu exista in acest scop (scope)
        show_title_extracted = info_tag.get('tvshowtitle', '')
        _active_player = TMDbPlayer(tmdb_id, c_type, season, episode, title=p_title, year=str(p_year), tvshowtitle=show_title_extracted)
        player = _active_player
        player.usenet_subtitles = list(_usenet_subs)
        player.play_attempt = _attempt
        player.seek_override = seek_override if seek_override in ('seek', 'noseek') else None
        # imdb_id pentru Skip Intro (SegmentScraper cere imdb_id)
        player.imdb_id = (unique_ids or {}).get('imdb') or None
        
        # Setam datele pentru Rollover Automat in caz de eroare
        player.streams = streams
        player.start_index = valid_index
        player.rollover_args = (info_tag, unique_ids, art, properties, resume_time)
        player.source_type = initial_type
        
        current_stream = streams[valid_index]

        easynews_source = False
        try:
            info_dict = current_stream.get('info', {})
            if isinstance(info_dict, dict):
                if ('easynews' in str(info_dict.get('addon', '')).lower()
                        or 'easynews' in str(info_dict.get('debrid_service', '')).lower()):
                    easynews_source = True
            if not easynews_source and (
                    'easynews' in str(current_stream.get('name', '')).lower()
                    or 'easynews' in str(valid_url).lower()):
                easynews_source = True
        except Exception:
            pass
        player.easynews_source = easynews_source

        if str(current_stream.get('provider_id', '')) == 'easynews_direct':
            try:
                # EasyNews direct in URL (no local proxy replays).
                from resources.lib.api.easynews_direct import playback_url as _en_playback_url
                direct = _en_playback_url(valid_url)
                if direct:
                    valid_url = direct
                    log("[PLAYER] EasyNews direct: Kodi plays the EasyNews address itself (no proxy)")
                else:
                    log("[PLAYER] EasyNews direct address unavailable")
            except Exception as e:
                log("[PLAYER] EasyNews direct playback setup error: %s" % e)

        # EasyNews no-seek fix (connection errors).
        try:
            _pid = str(current_stream.get('provider_id') or '')
            _en_row = (easynews_source or _pid in ('easynews_direct', 'easynewspp', 'usenet'))
            if seek_override and _en_row:
                if seek_override == 'seek':
                    if 'seekable=0' in valid_url:
                        valid_url = valid_url.replace('seekable=0', 'seekable=1')
                    elif '|' in valid_url:
                        valid_url += '&seekable=1'
                    else:
                        valid_url += '|seekable=1'
                    log("[PLAYER] EasyNews context choice -> seekable=1")
                else:
                    if 'seekable=1' in valid_url:
                        valid_url = valid_url.replace('seekable=1', 'seekable=0')
                    elif '|' in valid_url:
                        valid_url += '&seekable=0'
                    else:
                        valid_url += '|seekable=0'
                    log("[PLAYER] EasyNews context choice -> seekable=0")
            elif not seek_override and (easynews_source and _pid != 'usenet'
                    and ADDON.getSetting('easynews_noseek') != 'false'):
                if 'seekable=1' in valid_url:
                    valid_url = valid_url.replace('seekable=1', 'seekable=0')
                elif '|' in valid_url:
                    valid_url += '&seekable=0'
                else:
                    valid_url += '|seekable=0'
                log(f"[PLAYER] EasyNews detectat -> Adaugat seekable=0 la URL pentru a preveni erorile.")
        except Exception as e:
            log("[PLAYER] EasyNews URL setup error: %s" % e)
        # ==============================================================
        
        # --- SALVARE METADATE PENTRU NEXT EPISODE ---
        info_extr = extract_stream_info(current_stream)
        player.prev_quality = info_extr.get('quality', '')
        player.prev_group = info_extr.get('group', '').lower() or current_stream.get('info', {}).get('releaseGroup', '').lower()
        player.prev_is_sdr = not any(t in info_extr.get('tags', []) for t in ['HDR', 'HDR10', 'HDR10+', 'DV', 'DOVI', 'HLG'])
        
        raw_stream_name = current_stream.get('title', '') + current_stream.get('name', '')
        
        # Salvam Serviciul Debrid (ex: Real-Debrid, EasyNews)
        debrid_srv = current_stream.get('info', {}).get('debrid_service', '').lower()
        if 'easynews' in str(current_stream.get('info', {}).get('addon', '')).lower() or 'easynews' in valid_url.lower():
            debrid_srv = 'easynews'
        player.prev_debrid = debrid_srv
            
        # Salvam Providerul (ex: Torrentio, Sootio)
        prov = info_extr.get('provider', '').lower()
        if current_stream.get('provider_id') == 'aiostreams':
            prov = current_stream.get('info', {}).get('addon', prov).lower()
        player.prev_provider = prov
        
        # Salvam Codecul si Sursa Video
        player.prev_codec = 'HEVC' if 'hevc' in raw_stream_name.lower() or '265' in raw_stream_name.lower() else ('x264' if '264' in raw_stream_name.lower() or 'avc' in raw_stream_name.lower() else '')
        player.prev_source = 'BluRay' if 'bluray' in raw_stream_name.lower() or 'bdrip' in raw_stream_name.lower() else ('WEB' if 'web' in raw_stream_name.lower() else '')
        # --------------------------------------------

        # Next-episode context (no secrets: btih or hashed private link).
        try:
            _c = _stream_ctx(current_stream)
            player.prev_ctx = {'pid': _c['pid'], 'cat': _c['cat'], 'hdr': _c['hdr'],
                               'pack': _c['title'], 'hash': _c['exact'],
                               'free': 1 if _c['free'] else 0,
                               'server': _c['server'][:60]}
        except Exception:
            player.prev_ctx = {}
        
        # --- LOGARE STREAM DATA (sanitizat) ---
        try:
            _sd = _log_clean(dict(current_stream))
            xbmc.log(f"[TMDb Movies] 🧲 STREAM DATA 🧲:\n{pprint.pformat(_sd, indent=2, width=120)}", xbmc.LOGINFO)
        except:
            pass
        # --------------------------
        
        release_name_for_subs = current_stream.get('title', '')
        if current_stream.get('_continue_pack') and current_stream.get('name'):
            release_name_for_subs = current_stream['name']
        if not release_name_for_subs or len(release_name_for_subs) < 10:
             release_name_for_subs = current_stream.get('name', '')
             
        try:
            win = xbmcgui.Window(10000)
            win.setProperty('tmdbmovies.release_name', str(release_name_for_subs))
        except: pass

        try:
            try:
                _skin = ADDON.getSetting('skin_type')
            except:
                _skin = '0'
            if _skin == '0':
                _plot_orig = info_tag.get('plot', '') or ''
                _tagline = info_tag.get('tagline', '') or ''
                _genre_list = info_tag.get('genre', []) or []
                if isinstance(_genre_list, str):
                    _genre_list = [g.strip() for g in _genre_list.split(',') if g.strip()]
                _genre_str = ', '.join(_genre_list) if _genre_list else ''
                _rating = float(info_tag.get('rating', 0) or 0)
                _votes = int(info_tag.get('votes', 0) or 0)
                _duration = int(info_tag.get('duration', 0) or 0)
                _quality = info_extr.get('quality', '') or current_stream.get('quality', '')
                _size = info_extr.get('size', '') or current_stream.get('size', '')
                if current_stream.get('_continue_pack') and current_stream.get('pack_size'):
                    # Episode file inside the pack, beside the pack total.
                    _size = '%s of %s' % (current_stream.get('size') or _size,
                                          current_stream['pack_size'])
                _provider = info_extr.get('provider', '') or ''
                _indexer = info_extr.get('indexer', '') or ''
                header_parts = []
                if _tagline:
                    header_parts.append(f"[B][COLOR FFFF69B4]{_tagline}[/COLOR][/B]")
                if _genre_str:
                    header_parts.append(f"[B][COLOR FF00CED1]{_genre_str}[/COLOR][/B]")
                header = " | ".join(header_parts) if header_parts else ""
                meta_line = []
                if _quality:
                    c_qual = "FF00FFFF" if _quality == "4K" else ("FF00FF7F" if _quality == "1080p" else ("FFFFD700" if _quality == "720p" else "FF00BFFF"))
                    meta_line.append(f"[B][COLOR {c_qual}]{_quality}[/COLOR][/B]")
                if _rating > 0:
                    meta_line.append(f"[B][COLOR FFFFD700]★ {_rating:.1f}[/COLOR][/B]" + (f"[COLOR FFAAAAAA] ({_votes})[/COLOR]" if _votes else ""))
                if _duration > 0:
                    mins = _duration // 60
                    h, m = divmod(mins, 60)
                    dur_str = f"{h}h {m}m" if h else f"{m}m"
                    meta_line.append(f"[B][COLOR FF87CEEB]{dur_str}[/COLOR][/B]")
                elif _size:
                    meta_line.append(f"[B][COLOR FFFFEA00]{_size}[/COLOR][/B]")
                if _provider:
                    meta_line.append(f"[COLOR FFBA55D3]{_provider}[/COLOR]")
                if _indexer and _indexer.lower() != _provider.lower():
                    meta_line.append(f"[COLOR FF87CEEB]{_indexer}[/COLOR]")
                meta_str = "  •  ".join(meta_line) if meta_line else ""
                enriched = ""
                if header:
                    enriched += header + "\n"
                if meta_str:
                    enriched += meta_str + "\n"
                enriched += _plot_orig
                _stream_label = clean_text(release_name_for_subs) if 'clean_text' in globals() else release_name_for_subs
                _stream_label = _stream_label.strip()
                if len(_stream_label) > 130:
                    _stream_label = _stream_label[:127] + "..."
                if _stream_label:
                    if current_stream.get('_continue_pack'):
                        # No row number: this episode was not picked from a list.
                        enriched += (f"\n[COLOR FF20B2AA]Continuing pack:"
                                     f"[/COLOR] [B][COLOR FFCCCCFF]{_stream_label}[/COLOR][/B]")
                    else:
                        # Row number is per-episode-list (packs sit elsewhere).
                        enriched += (f"\n[COLOR FF20B2AA]Source {valid_index + 1}/{len(streams)}:"
                                     f"[/COLOR] [B][COLOR FFCCCCFF]{_stream_label}[/COLOR][/B]")
                    if _size or _quality:
                        enriched += f"  • [B][COLOR yellow]{_size}[/COLOR][/B] • [B][COLOR {c_qual}]{_quality}[/COLOR][/B]" if _size and _quality else ""
                if pack_file:
                    enriched += (f"\n[COLOR FF20B2AA]File:[/COLOR] "
                                 f"[B][COLOR FFCCCCFF]{pack_file}[/COLOR][/B]")
                info_tag['plot'] = enriched
                info_tag['tagline'] = ""
        except:
            pass
        
        li = xbmcgui.ListItem(label=info_tag['title'], path=valid_url)
        # SKIP KODI HEAD REQUEST (STAT) - Previne lag-ul de 20 secunde la sursele Debrid/AIO
        li.setContentLookup(False)
        
        # Suport InputStream Adaptive pentru m3u8 (HLS)
        if '.m3u8' in valid_url.split('|')[0].lower():
            li.setMimeType("application/vnd.apple.mpegurl")
            li.setProperty('inputstream', 'inputstream.adaptive')
            # manifest_type deprecated; mime type above declares HLS.
            if '|' in valid_url:
                headers_str = valid_url.split('|', 1)[1]
                li.setProperty('inputstream.adaptive.stream_headers', headers_str)
                li.setProperty('inputstream.adaptive.manifest_headers', headers_str)
        # Custom HTTP headers via Kodi http-header.* properties (Kodi 20+)
        custom_hdrs = current_stream.get('custom_headers')
        if custom_hdrs and isinstance(custom_hdrs, dict):
            for hk, hv in custom_hdrs.items():
                li.setProperty(f'http-header.{hk}', str(hv))
        from resources.lib.api.tmdb_api import set_metadata
        set_metadata(li, info_tag, unique_ids)
        try:
            if _alt_s is not None and _alt_e is not None:
                _tag = li.getVideoInfoTag()
                _tag.setSeason(int(_alt_s))
                _tag.setEpisode(int(_alt_e))
                log(f"[PLAYER] VideoInfoTag S/E override for subtitles: S{season}E{episode} -> S{_alt_s}E{_alt_e}")
        except Exception as _e:
            log(f"[PLAYER] VideoInfoTag S/E override error: {_e}")
        if art: li.setArt(art)
        for k, v in properties.items(): li.setProperty(k, str(v))
        
        if unique_ids.get('imdb'):
            from resources.lib.subtitle.subtitles import set_playback_context
            set_playback_context(unique_ids["imdb"])
        
        if not _play_attempt_is_current(_attempt):
            log("[PLAYER] stale source ignored before playback")
            return
        if resolve_only:
            # TMDb Helper: doar resolve prin setResolvedUrl, fara player.play()
            xbmcplugin.setResolvedUrl(_current_handle(), True, li)
            if p_dialog:
                _close_progress_bg(p_dialog)
                p_dialog = None
        elif native_resume_mode:
            # Native Resume: seek from local DB; never player.play() here.
            if p_dialog:
                _close_progress_bg(p_dialog)
                p_dialog = None
            xbmcplugin.setResolvedUrl(_current_handle(), True, li)
            start_playback_monitor(player, dialog=None)
            if resume_time > 0:
                log("[RESUME] resume nativ: facem noi seek-ul la %ds" % resume_time)
                threading.Thread(target=_seek_to_resume, args=(player, float(resume_time)), daemon=True).start()
        else:
            # Un singur PlayFile: player.play separat ar deschide inca o sesiune si codecul o data.
            if p_dialog:
                _close_progress_bg(p_dialog)
                p_dialog = None
            li.setPath(valid_url)
            _play_handle = _current_handle()
            if _play_handle >= 0:
                log("[PLAYER] resolve-only (single PlayFile, fara cursa)")
                xbmcplugin.setResolvedUrl(_play_handle, True, li)
            else:
                log("[PLAYER] RunPlugin handle -1 - play direct")
                player.play(valid_url, li)
            
            start_playback_monitor(player, dialog=None)
            
            if resume_time > 0:
                log(f"[RESUME] play_with_rollover a primit resume_time={resume_time} - do_resume va rula")
                threading.Thread(target=_seek_to_resume, args=(player, float(resume_time)), daemon=True).start()
        
    else:
        if p_dialog:
            _close_progress_bg(p_dialog)
            p_dialog = None
        log(f"[PLAYER] FAIL - No valid source din {total_streams}")
        if total_streams == 1 and streams and streams[0].get('_continue_pack'):
            # The episode was meant to come straight from the pack on disk and
            # the pack does not hold it: search sources the normal way instead
            # of ending on "No valid source".
            _clear_pack_open(streams[0])
            _pack_fallback_search(tmdb_id, c_type, season, episode, info_tag)
            if resolve_only:
                xbmcplugin.setResolvedUrl(_current_handle(), False, xbmcgui.ListItem())
            log("[PLAYER] === PLAYBACK COMMAND SENT ===")
            return
        if resolve_only:
            xbmcplugin.setResolvedUrl(_current_handle(), False, xbmcgui.ListItem())
        elif p2p_aborted or initial_type == 'p2p':
            log("[PLAYER] P2P sources failed - reopening sources window immediately")
            global _saved_window_items, _saved_meta_dict, _saved_filtered_streams
            if _saved_window_items and _saved_filtered_streams:
                try:
                    from resources.lib.playback.results_window import ResultsWindow
                    win = ResultsWindow('results.xml', ADDON.getAddonInfo('path'), 'Default', '1080i',
                                       results=_saved_window_items, meta=_saved_meta_dict)
                    _show_modal_abortable(win)
                    selected_data = win.selected
                    selected_index = getattr(win, 'selected_index', -1)
                    win_override = getattr(win, 'seek_override', None)
                    del win
                    if selected_data:
                        i = _resolve_selected_index(selected_index, selected_data, _saved_filtered_streams)
                        if i >= 0:
                            t = threading.Thread(target=play_with_rollover, args=(
                                _saved_filtered_streams, i, tmdb_id, c_type, season, episode,
                                info_tag, unique_ids, art, properties, resume_time
                            ), kwargs={'from_resolve': True,
                                       'seek_override': win_override or seek_override})
                            t.daemon = True
                            t.start()
                            return
                except Exception as e:
                    log(f"[PLAYER] Error reopening sources window: {e}")
        elif not p2p_aborted:
            xbmcgui.Dialog().notification("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", "No source could be played", TMDbmovies_ICON)
    
    log("[PLAYER] === PLAYBACK COMMAND SENT ===")

# Autoplay logic (Windows/Android).
def sort_streams_for_autoplay(streams, profile_idx):
    """
    profile_idx: 0 = Windows 1080p, 1 = Android 4K, 2 = Android 1080p
    """
    log(f"[AUTOPLAY] Processing profile index: {profile_idx}")
    
    # Exclude 4K daca profilul e 1080p (Windows sau Android 1080p)
    if profile_idx == 0 or profile_idx == 2:
        streams = [s for s in streams if '4k' not in s.get('quality', '').lower() and '2160' not in s.get('name', '')]
    
    # 1. Android 4K sau Android 1080p -> Sortare standard (Vix primul > Calitate > Marime)
    if profile_idx == 1 or profile_idx == 2:
        return sort_streams_by_quality(streams)
    
# 2. Windows 1080p -> Logica speciala 
    if profile_idx == 0:
        top_streams = []
        priority_streams = [] # Pixel + CloudR2
        other_streams = []
        
        for s in streams:
            raw_name = s.get('name', '').lower()
            provider_id = s.get('provider_id', '').lower()
            url = s.get('url', '').lower()
            
            is_vaplayer = 'vaplayer' in provider_id or 'vaplayer' in raw_name
            is_fshdnet = 'fshdnet' in provider_id or 'fshd' in raw_name
            is_flixer = 'flixer' in provider_id or 'flixer' in raw_name
            is_cinefreak = 'cinefreak' in provider_id or 'cinefreak' in raw_name
            
            # Detectare Pixel & CloudR2 (Prioritate 2 - merg bine pe Windows)
            is_good_windows = False
            if 'pixel' in raw_name or 'pix' in raw_name or 'hubpix' in raw_name:
                is_good_windows = True
            elif 'pixeldrain' in url or 'pixel' in url:
                is_good_windows = True
            elif 'cloudr2' in raw_name:
                is_good_windows = True
            elif 'pub-' in url or 'r2.dev' in url: 
                is_good_windows = True
                
            # Distribuire
            if is_fshdnet or is_flixer or is_vaplayer or is_cinefreak:
                top_streams.append(s)
            elif is_good_windows:
                priority_streams.append(s)
            else:
                other_streams.append(s)
        
        # Sortam standard pe calitate/marime
        top_streams = sort_streams_by_quality(top_streams)
        priority_streams = sort_streams_by_quality(priority_streams)
        other_streams = sort_streams_by_quality(other_streams)
        
        # Sorteaza top_streams: FSHDnet (5) > Flixer (4) > VAPlayer (3) > CineFreak (2)
        def get_top_score(stream):
            p_id = stream.get('provider_id', '').lower()
            n_m = stream.get('name', '').lower()
            if 'fshdnet' in p_id or 'fshd' in n_m: return 5
            if 'flixer' in p_id or 'flixer' in n_m: return 4
            if 'vaplayer' in p_id or 'vaplayer' in n_m: return 3
            if 'cinefreak' in p_id or 'cinefreak' in n_m: return 2
            return 0
            
        top_streams.sort(key=get_top_score, reverse=True)
        
        final_list = top_streams + priority_streams + other_streams
        log(f"[AUTOPLAY] Windows Logic: {len(top_streams)} Top (FSHDnet>Flixer>VAPlayer>CineFreak), {len(priority_streams)} Pixel/Cloud")
        return final_list


def _pick_autoplay_index(streams, profile_idx):
    """Index in lista ORIGINALA ales de auto-play, sau -1 daca nu exista sursa instant.

    Ierarhia de provideri decide primul tier cu surse; in interiorul tier-ului
    sort_streams_for_autoplay face departajarea (calitate / logica Windows /
    filtrul de profil). Nu muta lista primita: mapeaza inapoi pe indicele
    original, ca fereastra de surse sa ramana in ordinea source_sorting.
    """
    try:
        groups, deferred = _autoplay_pool(streams)
        for tier, group in groups:
            ordered = sort_streams_for_autoplay(group, profile_idx)
            if ordered:
                log(f"[AUTOPLAY] Tier ales: {tier} ({len(ordered)} surse) din {len(streams)} "
                    f"({deferred} amanate)")
                return streams.index(ordered[0])
            log(f"[AUTOPLAY] Tier {tier} exclus de profil {profile_idx} -> tier urmator")
        log("[AUTOPLAY] Nicio sursa instant (toate necached debrid) -> fereastra de surse, fara autoplay")
        return -1
    except Exception as exc:
        log("[AUTOPLAY] Cautare esuita: %s" % exc)
        return -1


def _pick_binge_index(streams, prev_quality='', prev_group='', prev_is_sdr=False,
                      prev_debrid='', prev_provider='', prev_codec='', prev_source='', ctx=None):
    """(index in lista ORIGINALA, nr amanate) pentru binge, sau (-1, n) fara sursa instant.

    ctx gol = calea legacy (pool de autoplay, P2P exclus). ctx plin = treptele de
    similaritate: pack -> provider -> categorie -> categorie relaxata -> orice instant.
    """
    if not ctx:
        try:
            groups, deferred = _autoplay_pool(streams)
            for tier, group in groups:
                local = find_best_stream_index(group, prev_quality, prev_group, prev_is_sdr,
                                               prev_debrid, prev_provider, prev_codec, prev_source)
                if local is not None and local >= 0:
                    log(f"[BINGE-WATCH] Tier ales: {tier} (index local {local} din {len(group)})")
                    return streams.index(group[local]), deferred
            return -1, deferred
        except Exception:
            return -1, 0
    try:
        pool, deferred = _binge_pool(streams)
        cands = [(i, s, _stream_ctx(s)) for i, s in pool]
        prev = dict(ctx)
        prev['debrid'] = prev_debrid
        hdr_ok = _HDR_OK.get(prev.get('hdr') or 'sdr', ('sdr',))
        for label, group in _binge_lanes(cands, prev):
            if not group:
                continue
            note = ''
            if label == 'instant' and len(group) != len([c for c in cands if c[2]['hdr'] in hdr_ok]):
                note = ' hdr=relaxed'
            local = find_best_stream_index([c[1] for c in group], prev_quality, prev_group,
                                           prev_is_sdr, prev_debrid, prev_provider,
                                           prev_codec, prev_source)
            if local is not None and local >= 0:
                idx = group[local][0]
                log('[BINGE] treapta=%s pid=%s cat=%s pack=%s hdr=%s free=%s%s -> idx %s'
                    % (label, prev.get('pid', ''), prev.get('cat', ''),
                       (prev.get('hash') or prev.get('pack') or '-')[:24],
                       prev.get('hdr', ''), 1 if prev.get('free') else 0, note, idx))
                return idx, deferred
        log('[BINGE] treapta=nimic pid=%s cat=%s hdr=%s -> fereastra surselor'
            % (prev.get('pid', ''), prev.get('cat', ''), prev.get('hdr', '')))
        return -1, deferred
    except Exception as e:
        log(f'[BINGE] pick error: {e}')
        return -1, 0


def find_best_stream_index(streams, prev_quality, prev_group, prev_is_sdr, prev_debrid='', prev_provider='', prev_codec='', prev_source=''):
    """Gaseste cel mai bun stream pentru Auto-Play bazat pe istoricul detaliat."""
    best_idx = -1
    best_score = -1
    
    qual_scores = {'4K': 40, '1080p': 30, '720p': 20, '480p': 10, 'SD': 10}
    prev_q_val = qual_scores.get(prev_quality, 0)
    
    log(f"[BINGE-WATCH] Cautam: Qual={prev_quality}, Group={prev_group}, Debrid={prev_debrid}, Provider={prev_provider}, Codec={prev_codec}, Source={prev_source}")
    
    for i, s in enumerate(streams):
        info = extract_stream_info(s)
        s_qual = info.get('quality', '')
        s_q_val = qual_scores.get(s_qual, 0)
        s_group = info.get('group', '').lower() or s.get('info', {}).get('releaseGroup', '').lower()
        s_tags = info.get('tags', [])
        
        # Extrageri Suplimentare pentru Noul Sistem de Scor
        raw_name = s.get('title', '') + s.get('name', '')
        s_debrid = s.get('info', {}).get('debrid_service', '').lower()
        if 'easynews' in str(s.get('info', {}).get('addon', '')).lower() or 'easynews' in s.get('url', '').lower():
            s_debrid = 'easynews'
            
        s_provider = info.get('provider', '').lower()
        if s.get('provider_id') == 'aiostreams':
            s_provider = s.get('info', {}).get('addon', s_provider).lower()
            
        s_codec = 'HEVC' if 'hevc' in raw_name.lower() or '265' in raw_name.lower() else ('x264' if '264' in raw_name.lower() or 'avc' in raw_name.lower() else '')
        s_source = 'BluRay' if 'bluray' in raw_name.lower() or 'bdrip' in raw_name.lower() else ('WEB' if 'web' in raw_name.lower() else '')
        
        s_has_hdr = any(t in s_tags for t in ['HDR', 'HDR10', 'HDR10+', 'DV', 'DOVI', 'HLG'])
        s_is_sdr = not s_has_hdr
        
        s_is_cached = s.get('info', {}).get('is_cached', False)
        if s.get('provider_id') not in ['aiostreams', 'torrentio', 'mediafusion', 'comet', 'meteor', 'torz', 'usenet', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5']:
            s_is_cached = True
            
        # Usenet/EasyNews direct servers always count as cached.
        if 'usenet' in s_provider or 'easynews' in s_provider or 'usenet' in s_debrid:
            s_is_cached = True
            
        score = 0
        
        # 1. PROTECTIE SDR / HDR
        if prev_is_sdr:
            if not s_is_sdr: continue 
        else:
            # FIX: Am crescut de la 500 la 5000 pentru a forta pastrarea HDR-ului!
            if not s_is_sdr: score += 5000 
                
        # 2. CACHED (Pastram 10.000 ca sa protejam torrentele necached de la buffering)
        if s_is_cached: score += 10000
            
        # 3. REZOLUTIE
        if s_qual == prev_quality: score += 5000
        elif s_q_val <= prev_q_val: score += 2000 + s_q_val
        else: score += s_q_val
            
        # 4. POTRIVIRI DETALIATE (Am marit bonusul pentru Provider la 4000)
        if prev_debrid and prev_debrid == s_debrid: score += 3000
        if prev_provider and prev_provider == s_provider: score += 4000
        if prev_group and s_group and prev_group == s_group: score += 1500
        if prev_codec and prev_codec == s_codec: score += 1000
        if prev_source and prev_source == s_source: score += 500
            
        if score > best_score:
            best_score = score
            best_idx = i
            
    # FALLBACK GARANTAT
    if best_idx == -1 and len(streams) > 0:
        log("[BINGE-WATCH] Nu s-a gasit match exact. Fallback la prima sursa valida.")
        for i, s in enumerate(streams):
            if s.get('info', {}).get('is_cached', False) and '1080p' in extract_stream_info(s).get('quality', ''):
                return i
        return 0
        
    return best_idx


# List sources (results window version).
_SCRAPE_LOCK_TIMEOUT = 10  # seconds before stale lock auto-clears

def _scrape_lock_acquire():
    """Prevent multiple simultaneous scraping sessions."""
    try:
        import time as _t
        win = xbmcgui.Window(10000)
        lock_val = win.getProperty('tmdbmovies_scrape_busy')
        if lock_val:
            try:
                start_time = float(lock_val)
                if _t.time() - start_time < _SCRAPE_LOCK_TIMEOUT:
                    xbmcgui.Dialog().notification(
                        '[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]',
                        '[B][COLOR FFFDBD01]A search is already in progress![/COLOR][/B]',
                        ADDON.getAddonInfo('icon'), 3000, False
                    )
                    return False
            except:
                pass
        win.setProperty('tmdbmovies_scrape_busy', str(_t.time()))
        return True
    except:
        return True

_PACK_HANDOFF = [False]


def _scrape_lock_release():
    if _PACK_HANDOFF[0]:
        # The search was handed to a fresh invocation (pack fallback) which
        # already released the lock; do not clear the lock it takes next.
        _PACK_HANDOFF[0] = False
        return
    try:
        xbmcgui.Window(10000).clearProperty('tmdbmovies_scrape_busy')
    except:
        pass

def _scrape_locked(func):
    """Decorator: acquire lock before, release after (even on exception)."""
    import functools
    @functools.wraps(func)
    def wrapper(params):
        if not _scrape_lock_acquire():
            return
        try:
            return func(params)
        finally:
            _scrape_lock_release()
    return wrapper

def _resolve_selected_index(selected_index, selected_data, streams):
    if isinstance(selected_index, int) and 0 <= selected_index < len(streams):
        return selected_index
    try:
        sel = json.loads(selected_data)
    except Exception:
        return -1
    nzb_url = ''
    meta = sel.get('usenet')
    if isinstance(meta, dict):
        nzb_url = meta.get('nzb_url') or ''
    if nzb_url:
        for i, s in enumerate(streams):
            sm = s.get('usenet')
            if isinstance(sm, dict) and sm.get('nzb_url') == nzb_url:
                return i
    sel_url = sel.get('url') or ''
    if sel_url:
        for i, s in enumerate(streams):
            if s.get('url') == sel_url:
                return i
    sel_name = sel.get('name') or ''
    if sel_name:
        for i, s in enumerate(streams):
            if (s.get('name') or '') == sel_name and (s.get('provider_id') or '') == (sel.get('provider_id') or ''):
                return i
    return -1


def _show_modal_abortable(dialog):
    """doModal() for main-thread dialogs (ResultsWindow, post-stop prompts).

    Kodi 21 closes a modal dialog by itself when the application stops
    (Window::doModal checks g_application.m_bStop), so no watchdog thread is
    needed here - a thread closing the dialog from outside was one more way
    to leave a modal loop running at shutdown.
    """
    dialog.doModal()

# Heartbeat for the TV trailer guard; lapses when refreshing stops.
def _mark_searching(seconds=15.0):
    try:
        xbmcgui.Window(10000).setProperty(
            'tmdbmovies.searching_until', str(time.time() + seconds))
    except Exception:
        pass


def _clear_pack_open(stream):
    """Drop the open_pack guess for a release that did not carry the episode.

    A single-episode NZB whose inner file says SxxExx is marked as a possible
    pack until the next episode is tried; when that try fails the record must
    stop offering the NZB for the following episodes.
    """
    try:
        from resources.lib.usenet import config as _pack_config
        url = ((stream or {}).get('usenet') or {}).get('nzb_url') or ''
        if not url:
            return
        key = _pack_config.nzb_key(url)
        record = _pack_config.release_records().get(key) or {}
        if record.get('open_pack'):
            _pack_config.remember_release(key, {'open_pack': False}, played=False)
            log("[BINGE-WATCH] Release does not carry the next episode - open_pack cleared")
    except Exception:
        pass


def _pack_fallback_search(tmdb_id, c_type, season, episode, info_tag):
    """The pack on disk could not open this episode: list sources normally."""
    try:
        from resources.lib.core.utils import plugin_url
        info_tag = info_tag or {}
        params = {
            'mode': 'sources',
            'tmdb_id': str(tmdb_id),
            'type': c_type or '',
            'title': info_tag.get('title') or '',
            'tv_show_title': info_tag.get('tvshowtitle') or '',
            'year': str(info_tag.get('year') or ''),
        }
        if c_type == 'tv':
            params['season'] = str(season if season is not None else '')
            params['episode'] = str(episode if episode is not None else '')
        try:
            _auto = json.loads(xbmcgui.Window(10000).getProperty('tmdbmovies.binge_auto_next') or '{}') or {}
        except Exception:
            _auto = {}
        _prev = _auto.get('prev') if isinstance(_auto, dict) else None
        if isinstance(_prev, dict) and _prev:
            params.update({
                'auto_play_next': 'true',
                'prev_quality': _prev.get('quality', ''),
                'prev_group': _prev.get('group', ''),
                'prev_is_sdr': 'true' if _prev.get('is_sdr', True) else 'false',
                'prev_debrid': _prev.get('debrid', ''),
                'prev_provider': _prev.get('provider', ''),
                'prev_codec': _prev.get('codec', ''),
                'prev_source': _prev.get('source', ''),
                'prev_ctx': json.dumps(_prev.get('ctx') or {}),
            })
        url = plugin_url(params)
        log("[BINGE-WATCH] Pack failed - searching sources normally")
        # The scrape lock belongs to this invocation: release it first, then
        # launch the normal search from a short-lived thread (kept alive by
        # Kodi while the current invocation returns) so the new list_sources
        # finds the lock free and this invocation's finally does not clear it.
        try:
            xbmcgui.Window(10000).clearProperty('tmdbmovies_scrape_busy')
        except Exception:
            pass
        _PACK_HANDOFF[0] = True

        def _launch():
            time.sleep(0.5)
            xbmc.executebuiltin('RunPlugin(%s)' % url)

        threading.Thread(target=_launch, name='tmdbmovies-pack-handoff').start()
    except Exception as exc:
        _PACK_HANDOFF[0] = False
        log("[BINGE-WATCH] pack fallback search failed: %s" % exc)


def _continue_pack_source(tmdb_id, season, episode, streams):
    """The next episode, straight from the pack still on disk, or None.

    Autoplay next usually scrapes again; when the release that just played is a
    pack the same NZB already holds the next episode, so it is served from the
    cached file without a new grab.
    """
    try:
        import json as _json
        from resources.lib.usenet import config as _pack_config
        data = _json.loads(xbmcgui.Window(10000).getProperty('tmdbmovies.usenet_continue') or '{}')
        url = data.get('url') or ''
        if not url or str(data.get('tmdb') or '') != str(tmdb_id):
            return None
        try:
            season, episode = int(season), int(episode)
        except (TypeError, ValueError):
            return None
        key = _pack_config.nzb_key(url)
        record = _pack_config.release_records().get(key) or {}
        per_episode = record.get('per_episode') or {}
        pair = 'S%02dE%02d' % (season, episode)
        if not record.get('pack') or (pair not in per_episode
                                      and not record.get('open_pack')):
            return None
        path = _pack_config.nzb_path(key)
        if not path or not os.path.exists(path):
            return None
        for stream in streams:
            if ((stream.get('usenet') or {}).get('nzb_url') or '') == url:
                return None
        return _pack_stream_dict(data, record, season, episode)
    except Exception:
        return None


def _inject_known_packs(streams, cache_db, tmdb_id, season, episode):
    """Packs listed for another episode of this season, when they hold this one.

    Indexers title a pack after its first file, so "S01E01" can be the whole
    season and the request for E02 never returns it. The source cache of the
    episodes already listed still holds the URL, and the release record says
    which episodes the NZB really carries.
    """
    try:
        season, episode = int(season), int(episode)
    except (TypeError, ValueError):
        return 0
    try:
        if ADDON.getSetting('use_usenet_nzb') != 'true':
            return 0
        from resources.lib.usenet import config as _pack_config
        records = _pack_config.release_records()
    except Exception:
        return 0
    if not records:
        return 0
    pair = 'S%02dE%02d' % (season, episode)
    have = set(((stream.get('usenet') or {}).get('nzb_url') or '') for stream in streams)
    added = 0
    for cached in cache_db.get_source_caches_like('src_%s_tv_s%de' % (tmdb_id, season)):
        for stream in cached:
            url = (stream.get('usenet') or {}).get('nzb_url') or ''
            if not url or url in have:
                continue
            record = records.get(_pack_config.nzb_key(url)) or {}
            if not record.get('pack') or pair not in (record.get('per_episode') or {}):
                continue
            streams.append(stream)
            have.add(url)
            added += 1
    return added


def _continue_pack_index(streams, tmdb_id, season, episode):
    """Index of the pack that just played, when it also holds this episode."""
    try:
        import json as _json
        from resources.lib.usenet import config as _pack_config
        data = _json.loads(xbmcgui.Window(10000).getProperty('tmdbmovies.usenet_continue') or '{}')
        url = data.get('url') or ''
        if not url or str(data.get('tmdb') or '') != str(tmdb_id):
            return -1
        pair = 'S%02dE%02d' % (int(season), int(episode))
        record = _pack_config.release_records().get(_pack_config.nzb_key(url)) or {}
        per_episode = record.get('per_episode') or {}
        if not record.get('pack') or (pair not in per_episode
                                      and not record.get('open_pack')):
            return -1
        for index, stream in enumerate(streams):
            if ((stream.get('usenet') or {}).get('nzb_url') or '') == url:
                return index
    except Exception:
        pass
    return -1


@_scrape_locked
def list_sources(params):
    _mark_searching(15.0)
    tmdb_id = params.get('tmdb_id')
    c_type = params.get('type')
    title = params.get('title')
    year = params.get('year')
    season = params.get('season')
    episode = params.get('episode')
    override_title = params.get('custom_title') or None
    override_year = params.get('custom_year') or None
    resolve_only = params.get('resolve_only') == 'true'
    try:
        if params.get('auto_play_next') == 'true':
            import json as _bj_auto
            xbmcgui.Window(10000).setProperty('tmdbmovies.binge_auto_next', _bj_auto.dumps({'prev': {
                'quality': params.get('prev_quality', ''),
                'group': params.get('prev_group', ''),
                'is_sdr': params.get('prev_is_sdr') == 'true',
                'debrid': params.get('prev_debrid', ''),
                'provider': params.get('prev_provider', ''),
                'codec': params.get('prev_codec', ''),
                'source': params.get('prev_source', ''),
                'ctx': _bj_auto.loads(params.get('prev_ctx') or '{}') or {},
            }}))
        else:
            xbmcgui.Window(10000).clearProperty('tmdbmovies.binge_auto_next')
    except Exception:
        pass
    
    # Daca e mod interactiv, cerem valorile acum
    if params.get('custom_interactive') == 'true':
        current_title = title
        override_title = xbmcgui.Dialog().input("Enter custom title", defaultt=current_title)
        if not override_title: return
        if c_type == 'movie':
            custom_year = xbmcgui.Dialog().input("Enter custom year (optional)", defaultt=str(year))
            if custom_year: override_year = custom_year
        else:
            _alt_s, _alt_e = str(season), str(episode)
            try:
                _alt_on = ADDON.getSetting('anime_alt_numbering') == 'true'
            except:
                _alt_on = True
            if _alt_on:
                try:
                    from resources.lib.api.tmdb_api import get_episode_numbering_map
                    _amap = get_episode_numbering_map(tmdb_id) or {}
                    _a = _amap.get((int(season), int(episode)))
                    if _a and tuple(_a) != (int(season), int(episode)):
                        _alt_s, _alt_e = str(_a[0]), str(_a[1])
                except: pass
            custom_season = xbmcgui.Dialog().input("Season", defaultt=_alt_s)
            custom_episode = xbmcgui.Dialog().input("Episode", defaultt=_alt_e)
            if not custom_season or not custom_episode: return
            season = custom_season
            episode = custom_episode
    
    # Daca avem custom title, cautam TMDB ID-ul corect
    if override_title:
        try:
            from resources.lib.core.utils import get_json
            search_type = 'movie' if c_type == 'movie' else 'tv'
            search_url = f"{BASE_URL}/search/{search_type}?api_key={API_KEY}&query={urllib.parse.quote(override_title)}"
            if override_year and search_type == 'movie':
                search_url += f"&primary_release_year={override_year}"
            search_data = get_json(search_url)
            if search_data and search_data.get('results'):
                found = search_data['results'][0]
                new_tmdb = str(found['id'])
                log(f"[CUSTOM-SRC] TMDB search found: {found.get('title') or found.get('name')} (ID: {new_tmdb})")
                # Folosim noul tmdb_id in locul celui original
                tmdb_id = new_tmdb
                # Actualizam si titlul/anul cu datele corecte din TMDB
                title_override = found.get('title') or found.get('name') or override_title
                dt = found.get('release_date') or found.get('first_air_date') or ''
                year_override = dt[:4] if dt else (override_year or '')
                # Daca nu s-a specificat override_year explicit, il luam din TMDB
                if not override_year:
                    override_year = year_override
        except:
            log("[CUSTOM-SRC] TMDB search failed, using original IDs")
    
    # CURATAM WINDOW PROPERTIES LA INCEPUT
    win = xbmcgui.Window(10000)
    props_to_clear = [
        'tmdb_id', 'TMDb_ID', 'tmdb', 'VideoPlayer.TMDb',
        'imdb_id', 'IMDb_ID', 'imdb', 'VideoPlayer.IMDb', 'VideoPlayer.IMDBNumber',
        'tmdbmovies.release_name',
        'tmdbmovies.title', 'tmdbmovies.poster', 'tmdbmovies.plot', 'tmdbmovies.fanart', 'tmdbmovies.clearlogo',
        'tmdbmovies.total_results', 'tmdbmovies.icon', 'tmdbmovies.flag_ro', 'tmdbmovies.torrent.name',
        'tmdbmovies.count_4k', 'tmdbmovies.count_1080p', 'tmdbmovies.count_720p', 'tmdbmovies.count_sd',
        'tmdbmovies.has_ro_sub', 'tmdbmovies.sub_text_label'
    ]
    for prop in props_to_clear:
        win.clearProperty(prop)
    
    log('[LIST-SOURCES] Window Properties curatate la inceput')
    
    if tmdb_id:
        win.setProperty('tmdb_id', str(tmdb_id))
        win.setProperty('TMDb_ID', str(tmdb_id))
    
    ids = {}
    
    # Resume position: local DB is authoritative (Kodi bookmarks are wiped).
    resume_time = 0
    native_resume_mode = False
    try: resume_from_url = int(params.get('resume_time', 0))
    except: resume_from_url = 0

    resume_argv = sys.argv[3] if len(sys.argv) > 3 else ''

    if resolve_only:
        # TMDb Helper JSON player: skip resume calculation, just resolve
        pass
    elif resume_argv == 'resume:true':
        # Native Resume chosen: seek from local DB after start.
        native_resume_mode = True
        progress_value = trakt_sync.get_local_playback_progress(tmdb_id, c_type, season, episode)
        saved_resume = _resume_seconds(progress_value, tmdb_id, c_type)
        resume_time = _resume_start_position(saved_resume)
        log("[RESUME] resume:true -> dialog nativ a ales Resume; pozitie locala = %ds, pornire la %ds" % (saved_resume, resume_time))
    else:
        # Our dialog in all cases; URL value only as empty-DB fallback.
        progress_value = trakt_sync.get_local_playback_progress(tmdb_id, c_type, season, episode)
        log(f"[RESUME] progress_value: {progress_value}, tmdb_id: {tmdb_id}, c_type: {c_type}")
        
        if progress_value > 0 and progress_value < 90:
            duration_secs = _duration_seconds(tmdb_id, c_type)
            resume_time = int((progress_value / 100.0) * duration_secs)
        elif progress_value >= 1000000:
            resume_time = int(progress_value - 1000000)
        elif resume_from_url > 0:
            # Fallback: valoarea din URL (bazele locale golite, cache stale)
            resume_time = resume_from_url

        try:
            log("[RESUME] argv[3]=%r, fereastra=%s, home vizibil=%s" % (
                resume_argv, xbmcgui.getCurrentWindowId(),
                bool(xbmc.getCondVisibility('Window.IsVisible(home)'))))
        except Exception:
            pass

        # Our resume menu on title click (all skins, incl. AF3).
        if resume_time > 180:
            # Cu "start earlier" pornim inainte de pozitia salvata; meniul arata
            # pozitia efectiva de pornire.
            saved_time = resume_time
            start_time = _resume_start_position(saved_time)
            m, s = divmod(start_time, 60)
            h, m = divmod(m, 60)
            time_str = f"{h}h {m}m" if h > 0 else f"{m}m {s}s"
            _rkey = '%s|%s|%s|%s' % (tmdb_id, c_type, season, episode)
            # Double-open: second process waits for the first answer.
            _choice, _ask = _resume_prompt_choice(_rkey, wait_seconds=6.0)
            if _ask:
                choice = xbmcgui.Dialog().contextmenu([f"Resume from {time_str}", "Play from beginning"])
                _resume_prompt_store(_rkey, choice)
                log(f"[RESUME] contextmenu choice: {choice} (0=Resume, 1=Play from beginning, -1=cancel)")
            else:
                choice = _choice
            if choice == 1: resume_time = 0
            elif choice == -1:
                try: xbmcplugin.setResolvedUrl(_current_handle(), False, xbmcgui.ListItem())
                except: pass
                return
            else:
                resume_time = start_time
                if start_time != saved_time:
                    log("[RESUME] pornire cu %ds mai devreme: salvata=%ds -> start=%ds" % (saved_time - start_time, saved_time, start_time))
        elif resume_time > 0:
            resume_time = 0

    # CAUTARE / CACHE
    active_providers =[]
    http_master_enabled = ADDON.getSetting('enable_http_scrapers') == 'true'
    p2p_master_enabled = ADDON.getSetting('enable_p2p_providers') == 'true'
    debrid_ids = ['aiostreams', 'torrentio', 'mediafusion', 'comet', 'meteor', 'torz', 'usenet', 'easynewspp', 'easynews_direct', 'usenet_nzb', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5']
    p2p_ids = ['p2p_yts', 'p2p_torrentio', 'p2p_comet', 'p2p_mediafusion', 'p2p_filelist', 'p2p_speedapp', 'p2p_seedpool', 'p2p_knaben', 'p2p_thepiratebay', 'p2p_claw', 'p2p_till', 'p2p_vela', 'p2p_viptorrent', 'p2p_torz', 'p2p_custom1', 'p2p_custom2', 'p2p_custom3', 'p2p_custom4', 'p2p_custom5']
    for pid in ALL_KNOWN_PROVIDERS:
        is_enabled = ADDON.getSetting(f'use_{pid}') == 'true' or (pid == 'aiostreams' and ADDON.getSetting('aiostreams') == 'true')
        if not is_enabled or not _provider_ready(pid):
            continue
        if pid in debrid_ids:
            active_providers.append(pid)
        elif pid in p2p_ids:
            if p2p_master_enabled:
                active_providers.append(pid)
        else:
            if http_master_enabled:
                active_providers.append(pid)
    show_aio = any(pid in debrid_ids and pid != 'usenet_nzb' for pid in active_providers)
    show_usenet = any(pid == 'usenet_nzb' for pid in active_providers)
    show_http = any(pid not in debrid_ids and pid not in p2p_ids for pid in active_providers)
    show_p2p = any(pid in p2p_ids for pid in active_providers)
    visible_cats = {'aio': show_aio, 'usenet': show_usenet, 'http': show_http, 'p2p': show_p2p}

    use_cache = ADDON.getSetting('use_cache_sources') == 'true'
    try: cache_duration = int(ADDON.getSetting('cache_sources_duration'))
    except: cache_duration = 24
    try: cur_sort_opt = int(ADDON.getSetting('source_sorting') or '0')
    except: cur_sort_opt = 0
    
    # Dezactivam cache-ul daca folosim valori custom
    if override_title or override_year:
        use_cache = False
    
    search_id = f"src_{tmdb_id}_{c_type}"
    if c_type == 'tv': search_id += f"_s{season}e{episode}"
    
    cache_db = MainCache()
    cached_streams, error_providers_history, empty_providers_history, scanned_providers_history, cached_sort_opt = None, [], [], [], None

    # Binge autoplay: the next episode prepared during playback wins.
    _next_prep = None
    _pack_stream = None
    if params.get('auto_play_next') == 'true':
        _next_prep = load_next_prep(tmdb_id, season, episode)
        if _next_prep:
            log("[BINGE-WATCH] S%02dE%02d prepared ahead (%s) - no source search"
                % (int(season), int(episode), _next_prep.get('kind') or 'source'))
        else:
            # Pack autoplay: NZB on disk already holds it (skips listing/indexers).
            _pack_candidate = _continue_pack_source(tmdb_id, season, episode, [])
            if _pack_candidate:
                try:
                    _pack_kept, _ = filter_streams_for_display([_pack_candidate])
                except Exception:
                    _pack_kept = [_pack_candidate]
                if _pack_kept:
                    _pack_stream = _pack_candidate

    if use_cache and not _pack_stream and not _next_prep:
        cached_streams, error_providers_history, empty_providers_history, scanned_providers_history, cached_sort_opt = cache_db.get_source_cache(search_id)

    if scanned_providers_history is None: scanned_providers_history = []
    if error_providers_history is None: error_providers_history = []
    if empty_providers_history is None: empty_providers_history = []

    streams = []
    providers_to_scan = [] 

    if _next_prep:
        cached_streams = []
        streams = list(_next_prep.get('streams') or [])
    elif _pack_stream:
        cached_streams = []
        streams = [_pack_stream]
        log("[BINGE-WATCH] S%02dE%02d plays straight from the pack - no source search"
            % (int(season), int(episode)))
    if cached_streams is not None and not _pack_stream and not _next_prep:
        valid_cached_streams = []
        for s in cached_streams:
            s_pid = s.get('provider_id')
            if not s_pid:
                s_pid = get_fallback_provider_id(s.get('name', ''))
            
            if s_pid and s_pid not in active_providers:
                continue 
            valid_cached_streams.append(s)
        
        streams = valid_cached_streams
        retry_list = [p for p in error_providers_history if p in active_providers]
        missing_list = [p for p in active_providers if p not in scanned_providers_history and p not in error_providers_history and p not in empty_providers_history]
        providers_to_scan = list(set(retry_list + missing_list))
        # Reincercam providerii goi DOAR daca nu avem deloc surse in cache
        if not streams:
            empty_retry = [p for p in empty_providers_history if p in active_providers]
            providers_to_scan = list(set(providers_to_scan + empty_retry))
        
        # FIX BINGE WATCHING: Daca suntem in auto-play next si avem deja surse in cache, ignoram re-scanarea pentru a porni instant
        if params.get('auto_play_next') == 'true' and streams:
            providers_to_scan = []
            log("[BINGE-WATCH] Surse gasite in cache. Ignoram providerii esuati pentru a porni episodul instantaneu.")


    # Scan dialog also on the cache path (no DialogBusy while preparing).
    # The dialog itself is shown by the service (loading_dialog_host); this
    # invocation only publishes its state through Window(10000) properties,
    # so no modal dialog thread is left for Kodi's invoker to wait on.
    scan_token = ''

    def _open_scan_dialog():
        nonlocal scan_token
        if scan_token:
            return
        try:
            # Same header variant as the scan branch on every path.
            win.setProperty('tmdbmovies.scanning_mode', 'true')
            win.clearProperty('tmdbmovies.torrserver_flag')
            win.clearProperty('tmdbmovies.scan_cancelled')
            win.setProperty('tmdbmovies.scan_text', '')
            win.setProperty('tmdbmovies.scan_percent', '0')
            _set_dialog_header('[UPPERCASE]Press BACK to Exit[/UPPERCASE]')
        except Exception:
            pass
        scan_token = '%s-%s-scan' % (os.getpid(), int(time.time() * 1000))
        try:
            win.setProperty('tmdbmovies.scan_open', scan_token)
        except Exception:
            pass

    def _scan_update(text, percent):
        try:
            win.setProperty('tmdbmovies.scan_text', text or '')
            win.setProperty('tmdbmovies.scan_percent', str(int(percent or 0)))
        except Exception:
            pass

    def _scan_cancelled():
        if not scan_token:
            return False
        try:
            return (win.getProperty('tmdbmovies.scan_cancelled') or '') == scan_token
        except Exception:
            return False

    def _close_scan_dialog():
        nonlocal scan_token
        token, scan_token = scan_token, ''
        try:
            if token and (win.getProperty('tmdbmovies.scan_open') or '') == token:
                win.clearProperty('tmdbmovies.scan_open')
            if token and (win.getProperty('tmdbmovies.scan_cancelled') or '') == token:
                win.clearProperty('tmdbmovies.scan_cancelled')
            win.clearProperty('tmdbmovies.scanning_mode')
        except Exception:
            pass

    def _set_dialog_artwork():
        # Cached path must set dialog artwork too (else it opens on black).
        try:
            from resources.lib.api.tmdb_api import get_tmdb_item_details as _get_det
            det = _get_det(str(tmdb_id), c_type)
            if det:
                if det.get('backdrop_path'):
                    win.setProperty('tmdbmovies.fanart',
                                    'https://image.tmdb.org/t/p/w1280' + det['backdrop_path'])
                if det.get('poster_path'):
                    win.setProperty('tmdbmovies.poster',
                                    'https://image.tmdb.org/t/p/w500' + det['poster_path'])
                if det.get('clearlogo'):
                    win.setProperty('tmdbmovies.clearlogo',
                                    'https://image.tmdb.org/t/p/w500' + det['clearlogo'])
        except Exception:
            pass

    def _final_scan_lines(streams):
        # Finished-list category lines for the cached path (same format).
        cats = {'aio': {'total': 0, '4K': 0, '1080p': 0, '720p': 0, 'SD': 0},
                'usenet': {'total': 0, '4K': 0, '1080p': 0, '720p': 0, 'SD': 0},
                'http': {'total': 0, '4K': 0, '1080p': 0, '720p': 0, 'SD': 0},
                'p2p': {'total': 0, '4K': 0, '1080p': 0, '720p': 0, 'SD': 0}}
        for s in streams:
            pid = s.get('provider_id', '') or ''
            if pid == 'usenet_nzb':
                cat = cats['usenet']
            elif pid.startswith('p2p_'):
                cat = cats['p2p']
            elif pid in debrid_ids:
                cat = cats['aio']
            else:
                cat = cats['http']
            q = s.get('quality', 'SD')
            cat['total'] += 1
            cat[q if q in ('4K', '1080p', '720p') else 'SD'] += 1

        def fmt_row(name, color, d):
            lb = "[COLOR FFB7B4BB]"
            le = "[/COLOR]"
            return (f"[COLOR {color}][B]{name}:[/B][/COLOR] "
                    f"{lb}4K:{le} [B][COLOR {color}]{d.get('4K',0)}[/COLOR][/B] | "
                    f"{lb}1080p:{le} [B][COLOR {color}]{d.get('1080p',0)}[/COLOR][/B] | "
                    f"{lb}720p:{le} [B][COLOR {color}]{d.get('720p',0)}[/COLOR][/B] | "
                    f"{lb}SD:{le} [B][COLOR {color}]{d.get('SD',0)}[/COLOR][/B] | "
                    f"{lb}Total:{le} [B][COLOR {color}]{d.get('total',0)}[/COLOR][/B]")

        rows = []
        for label, color, key in [("AIO", "FFFF00FF", "aio"), ("Usenet", "FF00CED1", "usenet"),
                                  ("HTTP", "FF7CFC00", "http"), ("P2P", "FFF4A460", "p2p")]:
            if not visible_cats.get(key):
                continue
            d = cats.get(key)
            if d and d['total']:
                rows.append(fmt_row(label, color, d))
        return "[CR]".join(rows)

    if not _next_prep and (cached_streams is None or providers_to_scan):
        ids = get_external_ids(c_type, tmdb_id)
        imdb_id = ids.get('imdb_id')
        if not imdb_id: imdb_id = f"tmdb:{tmdb_id}"

        # Pornim OS checker devreme, in paralel cu scrapingul
        try:
            from resources.lib.subtitle import check_ro_subs_bg
            check_ro_subs_bg(imdb_id=imdb_id, tmdb_id=tmdb_id, season=season, episode=episode)
        except: pass

        target_list = providers_to_scan if cached_streams is not None else None
        final_target = [p for p in target_list if p in active_providers] if target_list else active_providers

        # Set artwork before opening the scan window so it starts with fanart,
        # not black while the metadata is fetched.
        fanart_url = None
        poster_url = None
        clearlogo_url = None
        try:
            from resources.lib.api.tmdb_api import get_tmdb_item_details
            det = get_tmdb_item_details(str(tmdb_id), c_type)
            if det:
                if det.get('backdrop_path'):
                    fanart_url = f"https://image.tmdb.org/t/p/w1280{det['backdrop_path']}"
                    win.setProperty('tmdbmovies.fanart', fanart_url)
                if det.get('poster_path'):
                    poster_url = f"https://image.tmdb.org/t/p/w500{det['poster_path']}"
                    win.setProperty('tmdbmovies.poster', poster_url)
                if det.get('clearlogo'):
                    clearlogo_url = f"https://image.tmdb.org/t/p/w500{det['clearlogo']}"
                    win.setProperty('tmdbmovies.clearlogo', clearlogo_url)
        except: pass
        # Preload imagini in cache-ul de texturi Kodi (ca dialogul sa le afiseze instant)
        try:
            for img in [fanart_url, poster_url, clearlogo_url]:
                if img:
                    li = xbmcgui.ListItem(path=img, offscreen=True)
                    li.setArt({'fanart': img, 'thumb': img})
        except: pass
        _open_scan_dialog()
        win.setProperty('tmdbmovies.scanning_mode', 'true')
        scan_canceled = threading.Event()
        scan_done = threading.Event()
        scan_result = {}
        _mon = xbmc.Monitor()

        def update_progress(percent, status_data):
            if scan_canceled.is_set() or _mon.abortRequested():
                return False
            try:
                cats = status_data.get('categories')
                if cats:
                    alive = status_data.get('alive', [])
                    def fmt_row(name, color, d, lbl_bold=False, lbl_color="FFB7B4BB"):
                        total = d.get('total', 0)
                        lb = f"[B][COLOR {lbl_color}]" if lbl_bold else f"[COLOR {lbl_color}]"
                        le = "[/COLOR][/B]" if lbl_bold else "[/COLOR]"
                        return (f"[COLOR {color}][B]{name}:[/B][/COLOR] "
                                f"{lb}4K:{le} [B][COLOR {color}]{d.get('4K',0)}[/COLOR][/B] | "
                                f"{lb}1080p:{le} [B][COLOR {color}]{d.get('1080p',0)}[/COLOR][/B] | "
                                f"{lb}720p:{le} [B][COLOR {color}]{d.get('720p',0)}[/COLOR][/B] | "
                                f"{lb}SD:{le} [B][COLOR {color}]{d.get('SD',0)}[/COLOR][/B] | "
                                f"{lb}Total:{le} [B][COLOR {color}]{total}[/COLOR][/B]")
                    rows = []
                    for label, color, key in [("AIO", "FFFF00FF", "aio"), ("Usenet", "FF00CED1", "usenet"),
                                              ("HTTP", "FF7CFC00", "http"), ("P2P", "FFF4A460", "p2p")]:
                        if not visible_cats.get(key):
                            continue
                        d = cats.get(key)
                        if d:
                            rows.append(fmt_row(label, color, d, lbl_bold=True, lbl_color="FFCCCCFF"))
                    if alive:
                        formatted = [f"[B][COLOR FFFF69B4]{alive[0].upper()}[/COLOR][/B]"]
                        for n in alive[1:4]:
                            formatted.append(f"[B][COLOR FFCCCCFF]{n.upper()}[/COLOR][/B]")
                        if len(alive) > 5:
                            formatted.append(f"[B][COLOR gray](+{len(alive)-5})[/COLOR][/B]")
                        rows.append(f"[B][COLOR FFCCCCFF]Scanning:[/COLOR][/B] " + ", ".join(formatted))
                    else:
                        rows.append("[B][COLOR lime]Finalizing...[/COLOR][/B]")
                    _scan_text = "[CR]".join(rows)
                    _scan_update(_scan_text, status_data.get('percent', percent))
                else:
                    _scan_text = str(status_data.get('estuary', str(status_data)))
                    _scan_update(_scan_text, percent)
            except Exception as e:
                log(f"[SCAN] Progress error: {e}")
            return True

        def _run_scan():
            if _mon.abortRequested():
                scan_result['data'] = ([], [], [], True)
                scan_done.set()
                return
            try:
                result = get_stream_data(
                    imdb_id, c_type, season, episode, 
                    progress_callback=update_progress,
                    target_providers=final_target,
                    override_title=override_title,
                    override_year=override_year,
                    tmdb_id=tmdb_id,
                    baseline_streams=streams
                )
                scan_result['data'] = result
            except Exception as e:
                log(f"[SCAN] Thread error: {e}")
                scan_result['data'] = ([], [], [], True)
            finally:
                scan_done.set()

        scan_thread = threading.Thread(target=_run_scan, daemon=True)
        scan_thread.start()

        # Scan dialog stays up until ResultsWindow is ready (no gap).

        # Asteapta scanare terminata SAU user apasa BACK
        while not scan_done.is_set() and not _mon.abortRequested():
            if _scan_cancelled():
                scan_canceled.set()
                break
            xbmc.sleep(100)

        if scan_canceled.is_set():
            _close_scan_dialog()
            for _ in range(50):
                if scan_done.is_set() or _mon.abortRequested():
                    break
                xbmc.sleep(100)

        for _ in range(10):
            if not scan_thread.is_alive() or _mon.abortRequested():
                break
            time.sleep(0.5)

        result = scan_result.get('data', ([], [], [], True))
        new_streams, new_error, new_empty, was_canceled = result
        if scan_canceled.is_set():
            was_canceled = True
        
        if was_canceled:
            log("[LIST-SOURCES] User cancelled scanning. Aborting without saving cache.")
            try: xbmcplugin.setResolvedUrl(_current_handle(), False, xbmcgui.ListItem())
            except: pass
            return
        
        new_failed = new_error + new_empty
        final_scanned = [p for p in scanned_providers_history if p in active_providers]
        providers_attempted_now = target_list if target_list else active_providers
        for p in providers_attempted_now:
            if p not in new_failed and p not in final_scanned:
                # Mark scanned only if it produced streams.
                p_has_streams = any(
                    s.get('provider_id') == p or s.get('raw_stream_data', {}).get('provider_id') == p
                    for s in new_streams
                )
                if p_has_streams:
                    final_scanned.append(p)
        
        # Consecutive errors: provider already in history goes to "empty".
        for p in list(new_error):
            if p in error_providers_history:
                new_error.remove(p)
                if p not in new_empty:
                    new_empty.append(p)
                
        final_error = new_error
        final_empty = new_empty

        if cached_streams is not None:
            if ('easynews_direct' in providers_attempted_now
                    and 'easynews_direct' not in new_failed
                    and any(s.get('provider_id') == 'easynews_direct' for s in new_streams)):
                _en_before = len(streams)
                streams = [s for s in streams
                           if s.get('provider_id') != 'easynews_direct']
                log('[DEDUP] EasyNews Direct: replaced %d old row(s) with fresh links'
                    % (_en_before - len(streams)))
            streams.extend(new_streams)
        else:
            streams = new_streams
            
        if streams or final_scanned:
            # Cache the list before dedup: dedup follows the current setting,
            # so toggling "Filter duplicate sources" changes a cached list at once.
            if use_cache:
                cache_db.set_source_cache(search_id, streams, final_error, final_empty, final_scanned, cache_duration)
            cached_sort_opt = None

        try:
            _alt_prop2 = win.getProperty('tmdbmovies.alt_numbering') or ''
            _om2, _am2 = _alt_prop2.split('=') if '=' in _alt_prop2 else ('', '')
            _o2 = _om2.split(':'); _a2 = _am2.split(':')
            if len(_o2) == 3 and len(_a2) == 2 and _o2 == [str(tmdb_id), str(season), str(episode)]:
                from resources.lib.subtitle import check_ro_subs_bg as _check_alt
                _check_alt(imdb_id=imdb_id, tmdb_id=tmdb_id, season=int(_a2[0]), episode=int(_a2[1]))
        except: pass

    _known_packs = 0
    if not _pack_stream and not _next_prep:
        _known_packs = _inject_known_packs(streams, cache_db, tmdb_id, season, episode)
        if _continue_pack_source(tmdb_id, season, episode, streams):
            _known_packs += 1
        if _known_packs:
            log('[BINGE-WATCH] Added %d pack(s) that carry S%02dE%02d'
                % (_known_packs, int(season), int(episode)))

    if not streams:
        _close_scan_dialog()
        xbmcgui.Dialog().notification("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", "No sources found", TMDbmovies_ICON)
        try: xbmcplugin.setResolvedUrl(_current_handle(), False, xbmcgui.ListItem())
        except: pass
        return

    # Dedup + sort at display time so the duplicate setting applies to cached lists too.
    streams = deduplicate_streams(streams)
    streams = sort_streams_by_quality(streams)
    all_streams_count = len(streams)
    filtered_streams, quality_stats = filter_streams_for_display(streams)
    
    if not filtered_streams:
        _close_scan_dialog()
        xbmcgui.Dialog().notification("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", f"All {all_streams_count} sources filtered!", TMDbmovies_ICON, 3000)
        try: xbmcplugin.setResolvedUrl(_current_handle(), False, xbmcgui.ListItem())
        except: pass
        return
    
    if scan_token:
        try:
            _final_text = _final_scan_lines(filtered_streams)
            if _final_text:
                _scan_update(_final_text, 100)
        except Exception:
            pass

    # Results metadata in one RAM-cached call.
    from resources.lib.api.tmdb_api import get_tmdb_item_details
    details = get_tmdb_item_details(str(tmdb_id), c_type)
    
    poster_url = "DefaultVideo.png"
    eng_title = ""
    eng_tvshowtitle = ""
    extra_imdb_id = ""
    tv_show_parent_imdb_id = ""
    
    if details:
        if details.get('poster_path'):
            poster_url = f"https://image.tmdb.org/t/p/w500{details['poster_path']}"
        eng_title = details.get('title', '') if c_type == 'movie' else ''
        eng_tvshowtitle = details.get('name', '') if c_type in ('tv', 'episode') else ''
        ext_ids = details.get('external_ids', {}) or {}
        extra_imdb_id = ext_ids.get('imdb_id', '') or details.get('imdb_id', '') or ''
        tv_show_parent_imdb_id = extra_imdb_id

    if c_type == 'tv':
        final_imdb_id = tv_show_parent_imdb_id or (ids.get('imdb_id', '') if ids else '')
    else:
        final_imdb_id = extra_imdb_id or (ids.get('imdb_id', '') if ids else '')
        
    if final_imdb_id and not str(final_imdb_id).startswith('tt'):
        final_imdb_id = ''

    if final_imdb_id:
        win.setProperty('imdb_id', str(final_imdb_id))
        win.setProperty('IMDb_ID', str(final_imdb_id))
        win.setProperty('IMDb', str(final_imdb_id))
        log(f'[LIST-SOURCES] Window Property imdb_id/IMDb setat devreme: {final_imdb_id}')

    if override_title:
        final_title = override_title
        final_show_title = override_title
    else:
        final_title = eng_title if eng_title else title
        final_show_title = eng_tvshowtitle if eng_tvshowtitle else params.get('tv_show_title', '')

    meta_dict = {
        'title': final_title,
        'tvshowtitle': final_show_title,
        'year': year,
        'poster': poster_url,
        'fanart': '',
        'plot': '',
        'imdb_id': final_imdb_id,
        'tmdb_id': tmdb_id,
        'season': season,
        'episode': episode,
        'clearlogo': '' 
    }
    
    try:
        if details:
            meta_dict['plot'] = details.get('overview', '')
            meta_dict['rating'] = details.get('vote_average', 0.0)
            meta_dict['votes'] = details.get('vote_count', 0)
            if details.get('tagline'):
                meta_dict['tagline'] = details.get('tagline')
            rt = details.get('runtime')
            if rt:
                try: meta_dict['duration'] = int(rt) * 60
                except: pass
            elif details.get('episode_run_time') and isinstance(details.get('episode_run_time'), list) and details.get('episode_run_time')[0]:
                try: meta_dict['duration'] = int(details.get('episode_run_time')[0]) * 60
                except: pass
            
            if details.get('genres'):
                meta_dict['genre'] = [g['name'] for g in details['genres']]
            
            if c_type == 'movie' and details.get('production_companies'):
                meta_dict['studio'] = [c['name'] for c in details['production_companies']]
            elif c_type in ['tv', 'episode'] and details.get('networks'):
                meta_dict['studio'] = [n['name'] for n in details['networks']]
                
            cast = []
            for p in details.get('credits', {}).get('cast', [])[:15]:
                if p.get('name'):
                    thumb = f"https://image.tmdb.org/t/p/w500{p['profile_path']}" if p.get('profile_path') else ''
                    cast.append({"name": p['name'], "role": p.get('character', ''), "thumbnail": thumb})
            if cast: meta_dict['cast'] = cast
            
            if details.get('poster_path'):
                meta_dict['poster'] = f"https://image.tmdb.org/t/p/w500{details['poster_path']}"
                poster_url = meta_dict['poster']
                
            if c_type == 'movie' and details.get('title'):
                final_title = details['title']
                meta_dict['title'] = final_title
                
            if c_type == 'tv' and season and episode:
                from resources.lib.api.tmdb_api import get_smart_season_details
                season_data = get_smart_season_details(tmdb_id, season)
                if season_data:
                    for ep in season_data.get('episodes',[]):
                        if int(ep.get('episode_number', -1)) == int(episode):
                            if ep.get('overview'):
                                meta_dict['plot'] = ep['overview']
                            if ep.get('name'):
                                final_title = ep['name']
                                meta_dict['title'] = final_title
                            if ep.get('vote_average'):
                                meta_dict['rating'] = ep.get('vote_average')
                            if ep.get('runtime'):
                                try: meta_dict['duration'] = int(ep.get('runtime')) * 60
                                except: pass
                            break
                            
            if details.get('backdrop_path'):
                meta_dict['fanart'] = f"https://image.tmdb.org/t/p/w1280{details['backdrop_path']}"
            if details.get('clearlogo'):
                meta_dict['clearlogo'] = f"https://image.tmdb.org/t/p/w500{details['clearlogo']}"
    except: pass

    # Fetch direct titlu episod in set language (sigur, bypass cache)
    from resources.lib.core.config import get_plot_language_code, LANG_TO_TMDB
    ep_lang = get_plot_language_code()
    if ep_lang != 'en' and c_type == 'tv' and season and episode:
        try:
            ep_tmdb_lang = LANG_TO_TMDB.get(ep_lang, 'en-US')
            url_ep_target = f"{BASE_URL}/tv/{tmdb_id}/season/{season}/episode/{episode}?api_key={API_KEY}&language={ep_tmdb_lang}"
            data_ep_target = get_json(url_ep_target)
            if data_ep_target and data_ep_target.get('name', '').strip():
                target_name = data_ep_target['name'].strip()
                if not re.match(r'^[A-Za-z\u00c0-\u024f]+\s+\d+$', target_name):
                    meta_dict['title'] = target_name
        except:
            pass

    # no_auto=1 (context-menu pick): open sources even with autoplay on.
    auto_play = ADDON.getSetting('auto_play') == 'true' and params.get('no_auto') != '1'
    ret = -1

    # Binge watching (smart autoplay) start.
    auto_play_next = params.get('auto_play_next') == 'true'
    log(f"[BINGE-WATCH] list_sources a primit auto_play_next={auto_play_next}")
    
    if auto_play_next:
        import json as _bjson  # 'json' e local in list_sources: referirea ar fi neinitiializata
        prev_quality = params.get('prev_quality', '')
        prev_group = params.get('prev_group', '')
        prev_is_sdr = params.get('prev_is_sdr') == 'true'
        prev_debrid = params.get('prev_debrid', '')
        prev_provider = params.get('prev_provider', '')
        prev_codec = params.get('prev_codec', '')
        prev_source = params.get('prev_source', '')
        try:
            _bctx = _bjson.loads(params.get('prev_ctx') or '{}') or {}
        except Exception:
            _bctx = {}

        # C1 absolute: uncached debrid torrents never enter the pool.
        _prep_index = _prepared_stream_index(filtered_streams, _next_prep) if _next_prep else -1
        _pack_index = _prep_index if _prep_index >= 0 else _continue_pack_index(filtered_streams, tmdb_id, season, episode)
        if _pack_index >= 0:
            ret, _deferred_n = _pack_index, 0
            if _prep_index >= 0:
                log("[BINGE-WATCH] S%02dE%02d prepared during playback - starting source %d"
                    % (int(season), int(episode), ret + 1))
            else:
                log("[BINGE-WATCH] Continuing the current pack (source %d)" % (ret + 1))
        else:
            ret, _deferred_n = _pick_binge_index(filtered_streams, prev_quality, prev_group, prev_is_sdr,
                                                 prev_debrid, prev_provider, prev_codec, prev_source,
                                                 _bctx or None)

        if ret >= 0:
            log(f"[BINGE-WATCH] Sursa aleasa {ret + 1} din {len(filtered_streams)} (instant; {_deferred_n} amanate)")
            xbmcgui.Dialog().notification("Binge Watching", "Auto-playing next episode...", TMDbmovies_ICON, 3000, False)
        else:
            log(f"[BINGE-WATCH] Nicio sursa instant ({_deferred_n} necached amanate) -> fereastra de surse, fara autoplay")
    # =========================================================

    # Standard autoplay: never uncached debrid torrents; none eligible = no autoplay.
    if ret < 0 and auto_play and not auto_play_next:
        try:
            profile_idx = int(ADDON.getSetting('autoplay_profile'))
            ret = _pick_autoplay_index(filtered_streams, profile_idx)
            if ret >= 0:
                xbmcgui.Dialog().notification("Auto Play", "Selecting best source...", TMDbmovies_ICON, 3000, False)
        except: pass

    seek_override = None
    if ret < 0:
        if _scan_cancelled():
            _close_scan_dialog()
            try: xbmcplugin.setResolvedUrl(_current_handle(), False, xbmcgui.ListItem())
            except: pass
            return
        from resources.lib.playback.results_window import ResultsWindow
        window_items = format_for_results_window(filtered_streams, poster_url, meta_dict)
        # Close scan dialog exactly when ResultsWindow is ready (zero gap).
        _close_scan_dialog()
        win = ResultsWindow('results.xml', ADDON.getAddonInfo('path'), 'Default', '1080i', results=window_items, meta=meta_dict)
        _show_modal_abortable(win)
        selected_data = win.selected
        selected_index = getattr(win, 'selected_index', -1)
        seek_override = getattr(win, 'seek_override', None)
        del win
        
        if selected_data:
            ret = _resolve_selected_index(selected_index, selected_data, filtered_streams)

    if ret >= 0:
        # Inchide dialogul de scanare (autoplay/binge — fara ResultsWindow)
        _close_scan_dialog()
        selected_streams = filtered_streams  
        properties = {'tmdb_id': str(tmdb_id)}
        if final_imdb_id:
            if c_type == 'tv': properties['tvshow.imdb_id'] = final_imdb_id
            properties['imdb_id'] = final_imdb_id
            properties['ImdbNumber'] = final_imdb_id

        # Extragem titlul curat (Garantat RO daca a fost gasit)
        safe_osd_title = meta_dict.get('title', final_title)

        info_tag = {
            'title': safe_osd_title,
            'mediatype': 'movie' if c_type == 'movie' else 'episode',
            'year': int(year) if year else 0,
            'plot': meta_dict.get('plot', ''),
            'rating': float(meta_dict.get('rating', 0.0)),
            'votes': int(meta_dict.get('votes', 0))
        }
        
        if meta_dict.get('genre'): info_tag['genre'] = meta_dict['genre']
        if meta_dict.get('studio'): info_tag['studio'] = meta_dict['studio']
        if meta_dict.get('cast'): info_tag['cast'] = meta_dict['cast']
        if meta_dict.get('premiered'): info_tag['premiered'] = meta_dict['premiered']
        if meta_dict.get('mpaa'): info_tag['mpaa'] = meta_dict['mpaa']
        if meta_dict.get('tagline'): info_tag['tagline'] = meta_dict['tagline']
        if meta_dict.get('duration'): info_tag['duration'] = meta_dict['duration']

        if final_imdb_id: info_tag['imdbnumber'] = final_imdb_id
        if c_type == 'tv':
            info_tag['tvshowtitle'] = final_show_title
            if season: info_tag['season'] = int(season)
            if episode: info_tag['episode'] = int(episode)

        unique_ids = {'tmdb': str(tmdb_id)}
        if final_imdb_id: unique_ids['imdb'] = final_imdb_id
            
        art = {'poster': poster_url, 'thumb': poster_url}
        if meta_dict.get('fanart'):
            art['fanart'] = meta_dict['fanart']
        
        # --- FIX KODI OSD CLEARLOGO ---
        if meta_dict.get('clearlogo'):
            art['clearlogo'] = meta_dict['clearlogo']
            art['tvshow.clearlogo'] = meta_dict['clearlogo'] # Obligatoriu pentru seriale in Kodi!
        # ------------------------------

        global _saved_window_items, _saved_meta_dict, _saved_filtered_streams
        try: _saved_window_items = window_items
        except: _saved_window_items = None
        _saved_meta_dict = meta_dict
        _saved_filtered_streams = filtered_streams

        play_with_rollover(
            selected_streams, ret, tmdb_id, c_type, season, episode, 
            info_tag, unique_ids, art, properties, resume_time, resolve_only=resolve_only,
            native_resume_mode=native_resume_mode, seek_override=seek_override
        )
            
    else:
        try: xbmcplugin.endOfDirectory(_current_handle())
        except: pass

   
# Download initiator.
def initiate_download(params):
    from resources.lib.playback.downloader import start_download_thread, get_dl_id
    from resources.lib.core.cache import MainCache
    
    tmdb_id = params.get('tmdb_id')
    c_type = params.get('type')
    title = params.get('title')
    season = params.get('season')
    episode = params.get('episode')
    year = params.get('year', '')
    
    # Smart toggle: already downloading means click stops it.
    unique_id = get_dl_id(tmdb_id, c_type, season, episode)
    window = xbmcgui.Window(10000)
    
    if window.getProperty(unique_id) == 'active':
        if xbmcgui.Dialog().yesno("Download Active", f"Title [COLOR cyan]{title}[/COLOR] is already downloading in the background.\n\nDo you want to STOP the download?"):
            window.setProperty(f"{unique_id}_stop", "true")
            window.clearProperty(unique_id)
            xbmcgui.Dialog().notification("Download", "Stopping...", TMDbmovies_ICON, 2000, False)
            xbmc.sleep(300)
            xbmc.executebuiltin("Container.Refresh")
        return
    # =================================================================
    
    # Metadata — single call replaces year + imdb_id + poster_url
    from resources.lib.api.tmdb_api import get_tmdb_item_details
    md = get_tmdb_item_details(str(tmdb_id), c_type)
    if md:
        if not year:
            year = str((md.get('release_date') or md.get('first_air_date') or ''))[:4]
        ext_ids = md.get('external_ids', {}) or {}
        imdb_id = ext_ids.get('imdb_id', '') or md.get('imdb_id', '') or f"tmdb:{tmdb_id}"
        if md.get('poster_path'):
            poster_url = f"https://image.tmdb.org/t/p/w500{md['poster_path']}"
        else:
            poster_url = "DefaultVideo.png"
    else:
        imdb_id = f"tmdb:{tmdb_id}"
        poster_url = "DefaultVideo.png"
        year = year or ''

    streams = []
    
    # ID Cache
    search_id = f"src_{tmdb_id}_{c_type}"
    if c_type == 'tv': search_id += f"_s{season}e{episode}"
        
    cache_db = MainCache()
    cached_streams, error_history, empty_history, scanned_history, _ = cache_db.get_source_cache(search_id)
    
    # 2. Cache + Filtrare
    active_providers = []
    http_master_enabled = ADDON.getSetting('enable_http_scrapers') == 'true'
    p2p_master_enabled = ADDON.getSetting('enable_p2p_providers') == 'true'
    debrid_ids = ['aiostreams', 'torrentio', 'mediafusion', 'comet', 'meteor', 'torz', 'usenet', 'easynewspp', 'easynews_direct', 'usenet_nzb', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5']
    p2p_ids = ['p2p_yts', 'p2p_torrentio', 'p2p_comet', 'p2p_mediafusion', 'p2p_filelist', 'p2p_speedapp', 'p2p_seedpool', 'p2p_knaben', 'p2p_thepiratebay', 'p2p_claw', 'p2p_till', 'p2p_vela', 'p2p_viptorrent', 'p2p_torz', 'p2p_custom1', 'p2p_custom2', 'p2p_custom3', 'p2p_custom4', 'p2p_custom5']
    for pid in ALL_KNOWN_PROVIDERS:
        is_enabled = ADDON.getSetting(f'use_{pid}') == 'true' or (pid == 'aiostreams' and ADDON.getSetting('aiostreams') == 'true')
        if not is_enabled or not _provider_ready(pid):
            continue
        if pid in debrid_ids:
            active_providers.append(pid)
        elif pid in p2p_ids:
            if p2p_master_enabled:
                active_providers.append(pid)
        else:
            if http_master_enabled:
                active_providers.append(pid)

    if cached_streams:
        log(f"[DOWNLOAD] Found {len(cached_streams)} streams in CACHE.")
        valid_cached_streams = []
        for s in cached_streams:
            s_pid = s.get('provider_id')
            if not s_pid:
                s_pid = get_fallback_provider_id(s.get('name', ''))
            
            if s_pid and s_pid in active_providers:
                valid_cached_streams.append(s)
            elif not s_pid:
                valid_cached_streams.append(s)
        streams = valid_cached_streams

    # 3. Scrape
    if not streams:
        # --- MODIFICARE: Folosim DialogProgressBG (dreapta-sus) in loc de DialogProgress (mijloc) ---
        p_dialog = xbmcgui.DialogProgressBG()
        p_dialog.create("[B][COLOR FFFDBD01]Download Manager[/COLOR][/B]", "Initializing...")
        
        # Citim setarea de compatibilitate a skin-ului (0 = Estuary, 1 = AF3)
        try: skin_compat = ADDON.getSetting('skin_type')
        except: skin_compat = '0'

        def update_progress(percent, status_data):
            if isinstance(status_data, str): 
                # Fallback de siguranta
                p_dialog.update(percent, message=status_data)
                return True

            if skin_compat == '1':
                # ARCTIC FUSE 3
                msg = status_data.get('af3', '')
            else:
                # ESTUARY (Design-ul tau complet cu detalii)
                msg = status_data.get('estuary', '')
                
            p_dialog.update(percent, message=msg)
            return True

        # DialogProgressBG has no cancel button (canceled stays False).
        streams, error_providers, empty_providers, canceled = get_stream_data(imdb_id, c_type, season, episode, update_progress, active_providers, tmdb_id=tmdb_id)
        p_dialog.close()
        
        if canceled: return
        
        if streams:
            scanned_now = [p for p in active_providers if p not in error_providers and p not in empty_providers]
            try: dur = int(ADDON.getSetting('cache_sources_duration'))
            except: dur = 24
            cache_db.set_source_cache(search_id, streams, error_providers, empty_providers, scanned_now, dur)

    if not streams:
        xbmcgui.Dialog().notification("Download", "No sources found!", TMDbmovies_ICON)
        return

    # 4. Deduplicare si sortare
    streams = deduplicate_streams(streams)
    streams = sort_streams_by_quality(streams)
    
    # Quality filtering for display.
    all_streams_count = len(streams)
    filtered_streams, quality_stats = filter_streams_for_display(streams)
    
    if not filtered_streams:
        xbmcgui.Dialog().notification("Download", f"All {all_streams_count} sources filtered!", TMDbmovies_ICON, 3000)
        return
    # =========================================================
    
    clean_title_backup = title
    if c_type == 'tv':
        st = params.get('tv_show_title', '')
        if st: clean_title_backup = st 

    display_items = build_display_items(filtered_streams, poster_url)  # <- filtered_streams!
    
    if len(filtered_streams) < all_streams_count:
        dlg_title = f"[DOWNLOAD] {len(filtered_streams)}/{all_streams_count} sources:"
    else:
        dlg_title = f"[DOWNLOAD] Select source:"
    
    if cached_streams: 
        dlg_title += " [COLOR lime][CACHE][/COLOR]"

    ret = xbmcgui.Dialog().select(dlg_title, display_items, useDetails=True)
    
    if ret >= 0:
        selected_stream = filtered_streams[ret]  # <- filtered_streams, nu streams!
        url = selected_stream['url']
        
        # Nume fisier
        raw_release_name = selected_stream.get('name', '')
        extra_title = selected_stream.get('title', '')
        if len(extra_title) > len(raw_release_name):
            raw_release_name = extra_title
        if len(raw_release_name) < 5:
             raw_release_name = None

        # START DOWNLOAD
        start_download_thread(url, clean_title_backup, year, tmdb_id, c_type, season, episode, release_name=raw_release_name,
                              provider_id=selected_stream.get('provider_id', ''))
        
        # Force list reload so the context menu sees the new Stop status.
        xbmc.sleep(200) # Pauza mica sa apuce sa seteze proprietatea
        xbmc.executebuiltin("Container.Refresh")
        # -----------------------------------

def stop_download_action(params):
    """Opreste download-ul curent pentru acest item."""
    tmdb_id = params.get('tmdb_id')
    c_type = params.get('type')
    season = params.get('season')
    episode = params.get('episode')
    
    from resources.lib.playback.downloader import get_dl_id
    unique_id = get_dl_id(tmdb_id, c_type, season, episode)
    
    window = xbmcgui.Window(10000)
    
    # 1. Trimitem semnalul de STOP catre thread-ul de download
    window.setProperty(f"{unique_id}_stop", "true")
    
    # 2. Clear 'active' at once (menu returns to Download immediately).
    window.clearProperty(unique_id) 
    
    xbmcgui.Dialog().notification("Download", "Stopping...", TMDbmovies_ICON, 1000, False)



