import xbmc
import xbmcvfs
import xbmcgui
import xbmcplugin  # NOU (necesar pentru meniuri)
import sys         # NOU (necesar pentru handle si argv)
import json
import re
import os
import math
import time
import glob
from urllib.parse import quote, unquote, urlencode # NOU

# Import WITHOUT HEADERS (which is now a function)
from resources.lib.core.config import ADDON, ADDON_DATA_DIR, GENRE_MAP, get_downloads_root, get_download_split_roots, PLUGIN_URL as _PLUGIN_URL

ADDON_PATH = ADDON.getAddonInfo('path')
TMDbmovies_ICON = os.path.join(ADDON_PATH, 'icon.png')

_AGE_RATINGS = {
    'G': 'ALL', 'TV-G': 'ALL', 'TV-Y': 'ALL', 'TV-Y7': 'ALL', 'U': 'ALL',
    'PG': '12+', 'TV-PG': '12+',
    'PG-13': '16+', 'TV-14': '16+',
    'R': '18+', 'TV-MA': '18+', 'NC-17': '18+', 'X': '18+',
}
_AGE_EMPTY = ('NR', 'NOTRATED', 'UNRATED', 'N/A', 'NA', 'NONE', 'UNKNOWN', '')


def age_rating(cert):
    """US certificate turned into the age text shown to the user.

    PG-13 -> 16+, TV-MA -> 18+, G -> ALL. A foreign certificate with a
    number (15, 12A, FSK 16, R18+) becomes that number with a plus.
    """
    text = str(cert or '').strip().upper()
    text = re.sub(r'^(?:RATED|CERTIFICAT(?:ION)?)\s+', '', text)
    if not text:
        return ''
    if text in _AGE_RATINGS:
        return _AGE_RATINGS[text]
    compact = text.replace(' ', '')
    if compact in _AGE_RATINGS:
        return _AGE_RATINGS[compact]
    if compact in _AGE_EMPTY:
        return ''
    match = re.search(r'(\d{1,2})', compact)
    if match:
        return match.group(1) + '+'
    return ''

# At the beginning of utils.py, after imports
_debug_cache = None

def _is_debug_enabled():
    """Check if debug is enabled (with cache for performance)."""
    global _debug_cache
    if _debug_cache is None:
        try:
            from resources.lib.core.config import ADDON
            _debug_cache = ADDON.getSetting('debug_enabled') == 'true'
        except:
            _debug_cache = True
    return _debug_cache

def reset_debug_cache():
    """Reset debug cache (called when settings change)."""
    global _debug_cache
    _debug_cache = None


def is_low_memory_device():
    """Android 32-bit cu cel mult 4 core (ex. Xiaomi TV): munca grea in fundal
    (sync complet, pre-randare Up Next) se amina cat timp ruleaza un film."""
    try:
        if sys.maxsize >= 2 ** 32:
            return False
        if not xbmc.getCondVisibility('System.Platform.Android'):
            return False
        return (os.cpu_count() or 4) <= 4
    except Exception:
        return False


_WARM_IMPORT_MODULES = (
    'resources.lib.lists.menus',
    'resources.lib.core.cache',
    'resources.lib.providers.watched_provider',
    'resources.lib.api.tmdb_api',
    'resources.lib.api.trakt_api',
    'resources.lib.providers.trakt_sync',
    'resources.lib.playback.scraper',
    'resources.lib.playback.player',
    'resources.lib.cloud.debrid',
    'resources.lib.cloud.detonate',
    'resources.lib.cloud.realdebrid_api',
    'resources.lib.cloud.premiumize_api',
    'resources.lib.cloud.offcloud_api',
    'resources.lib.cloud.torbox_api',
    'resources.lib.providers.mdblist',
    'resources.lib.providers.mdblist_api',
    'resources.lib.providers.mdblist_sync',
    'resources.lib.providers.simkl',
    'resources.lib.providers.simkl_api',
    'resources.lib.providers.simkl_sync',
    'resources.lib.providers.local_sync',
    'resources.lib.providers.local_library',
    'resources.lib.lists.library',
    'resources.lib.playback.downloader',
    'resources.lib.providers.history_import',
)

# Tripwire list: catches regressions, not omissions (add new strings manually).
_IMPORT_TRIPWIRES = _WARM_IMPORT_MODULES + (
    'resources.lib.core.config',
    'resources.lib.providers.punchplay',
    'resources.lib.providers.punchplay_api',
    'resources.lib.providers.punchplay_sync',
)

_tripwire_notified = False


def _check_import_tripwires():
    import importlib.util
    global _tripwire_notified
    missing = []
    for mod_name in _IMPORT_TRIPWIRES:
        try:
            if importlib.util.find_spec(mod_name) is None:
                missing.append(mod_name)
        except Exception:
            missing.append(mod_name)
    if not missing:
        return
    try:
        xbmc.log("[IMPORT TRIPWIRE] {} module lipsa: {}".format(
            len(missing), ', '.join(missing)), xbmc.LOGERROR)
    except Exception:
        pass
    if _tripwire_notified:
        return
    _tripwire_notified = True
    try:
        xbmcgui.Dialog().notification(
            '[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]',
            '[B][COLOR red]Module lipsa[/COLOR]: %d' % len(missing),
            TMDbmovies_ICON, 5000, False)
    except Exception:
        pass


def warm_import_modules():
    import importlib
    t0 = time.time()
    done = 0
    for mod_name in _WARM_IMPORT_MODULES:
        try:
            if mod_name in sys.modules:
                done += 1
                continue
            importlib.import_module(mod_name)
            done += 1
        except Exception as e:
            try:
                xbmc.log("[WARM IMPORT] fail {}: {!r}".format(mod_name, e),
                         xbmc.LOGWARNING)
            except Exception:
                pass
    try:
        xbmc.log("[WARM IMPORT] {}/{} modules in {:.2f}s".format(
            done, len(_WARM_IMPORT_MODULES), time.time() - t0), xbmc.LOGINFO)
    except Exception:
        pass
    _check_import_tripwires()


_SECRET_URL_RE = re.compile(r'//[^/@\s]+@')
_SECRET_QUERY_RE = re.compile(
    r'(?i)([?&](?:token|key|api[_-]?key|password|pass|sig|signature|auth|expires|hdnts)=)[^&\s]+')


def _mask_secrets(msg):
    try:
        text = msg.decode('utf-8', 'ignore') if isinstance(msg, bytes) else str(msg)
        text = _SECRET_URL_RE.sub('//***:***@', text)
        return _SECRET_QUERY_RE.sub(r'\1***', text)
    except Exception:
        return msg


def log(msg, level=xbmc.LOGINFO):
    msg = _mask_secrets(msg)
    if level in (xbmc.LOGERROR, xbmc.LOGWARNING):
        xbmc.log(f"[TMDb Movies] {msg}", level)
        return
    
    if _is_debug_enabled():
        xbmc.log(f"[TMDb Movies] {msg}", level)

def get_language():
    return 'en-US'

def ensure_addon_dir():
    if not xbmcvfs.exists(ADDON_DATA_DIR):
        xbmcvfs.mkdirs(ADDON_DATA_DIR)

def read_json(filepath):
    """Read JSON file with logging."""
    try:
        if not xbmcvfs.exists(filepath):
            # No log warning for files that normally don't exist yet
            return None
            
        f = xbmcvfs.File(filepath, 'r')
        content = f.read()
        f.close()
        
        if not content or content.strip() == '':
            log(f"[UTILS] ⚠️ Empty file: {filepath}", xbmc.LOGWARNING)
            return None
            
        data = json.loads(content)
        return data
    except json.JSONDecodeError as e:
        log(f"[UTILS] ❌ JSON decode error in {filepath}: {e}", xbmc.LOGERROR)
        return None
    except Exception as e:
        log(f"[UTILS] ❌ Error reading {filepath}: {e}", xbmc.LOGERROR)
        return None


def write_json(filepath, data):
    """Save JSON file."""
    ensure_addon_dir()
    try:
        content = json.dumps(data, indent=2)
        f = xbmcvfs.File(filepath, 'w')
        success = f.write(content)
        f.close()
        
        if not success:
            log(f"[UTILS] ⚠️ Write returned False for {filepath}", xbmc.LOGWARNING)
        return success
    except Exception as e:
        log(f"[UTILS] ❌ Error writing {filepath}: {e}", xbmc.LOGERROR)
        return False


def clean_text(text):
    if not text:
        return ""
    
    # 1. Ensure decoding
    if isinstance(text, bytes):
        try: text = text.decode('utf-8', errors='ignore')
        except: pass

    # Strip all non-ASCII (flags/emoji go too).
    text = re.sub(r'[^\x00-\x7F]+', '', text)
    
    # Keep only alphanumerics and safe signs.
    text = re.sub(r'[^a-zA-Z0-9\s\.\-\_\[\]\(\)\+]', '', text)

    # 4. Clean multiple spaces
    text = ' '.join(text.split())
    
    return text.strip()

class DebridError(Exception):
    pass

def get_json(url):
    try:
        from resources.lib.core.config import SESSION, get_headers
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        
        r = SESSION.get(url, headers=get_headers(), timeout=5, verify=False)
        r.raise_for_status()
        return r.json()
    except:
        return {}

def paginate_list(item_list, page, limit=20):
    if not item_list:
        return [], 0
    count = len(item_list)
    total_pages = math.ceil(count / limit)
    
    start = (page - 1) * limit
    end = start + limit
    
    current_items = item_list[start:end]
    
    return current_items, total_pages

def personal_lists_sort_az():
    try:
        return ADDON.getSetting('personal_lists_sort') == '1'
    except:
        return False

def sort_personal_list(items):
    if not items:
        return items
    try:
        az = ADDON.getSetting('personal_lists_sort') == '1'
    except:
        return items
    if not az:
        return items
    def _title(it):
        if not isinstance(it, dict):
            return ''
        t = it.get('title') or it.get('name') or ''
        if not t:
            for k in ('movie', 'show', 'anime'):
                sub = it.get(k)
                if isinstance(sub, dict):
                    t = sub.get('title') or sub.get('name') or ''
                    if t:
                        break
        return str(t).casefold()
    try:
        return sorted(items, key=_title)
    except:
        return items

def is_season_fully_watched(tmdb_id, season, count_fn):
    try:
        s_num = int(season)
    except:
        return False
    try:
        from resources.lib.api.tmdb_api import get_tmdb_item_details
        details = get_tmdb_item_details(str(tmdb_id), 'tv', lightweight=True) or {}
        ep_count = 0
        for s in details.get('seasons', []) or []:
            try:
                if int(s.get('season_number', -1)) == s_num:
                    ep_count = int(s.get('episode_count', 0) or 0)
                    break
            except:
                continue
        if ep_count <= 0:
            return False
        return int(count_fn(str(tmdb_id), s_num) or 0) >= ep_count
    except:
        return False

_AIR_TIME_TTL = 7 * 24 * 3600          # ora cunoscuta: valabila 7 zile
_AIR_TIME_NEG_TTL = 6 * 3600           # "nu exista (inca) ora": reincercam dupa 6h
_AIR_TIME_FALLBACK_MAX = 10            # cereri per-episod (Trakt, secvential) per deschidere
_AIR_TIME_BUDGET = 2.0                 # buget maxim (secunde) pentru reteaua din prefetch

# Air-time token in cached labels, replaced with the real time at render.
AIR_TIME_TOKEN = '[[AT]]'


def _air_time_cache_table():
    try:
        from resources.lib.providers import trakt_sync as _ts
        import sqlite3
        conn = sqlite3.connect(_ts.DB_PATH, timeout=10)
        conn.execute("CREATE TABLE IF NOT EXISTS trakt_airtime_cache "
                     "(tmdb_id TEXT, season INTEGER, episode INTEGER, first_aired TEXT, saved_at REAL, "
                     "UNIQUE(tmdb_id, season, episode))")
        conn.commit()
        return conn
    except:
        return None

def _air_time_rows_fresh(rows, now=None):
    """Randurile inca valide din trakt_airtime_cache: {(tmdb_id, season, episode): first_aired}.

    TTL separat pe tip de rand: ora cunoscuta = 7 zile, 'nu exista (inca) ora' = 6h
    (negative cache, ca sa nu reincercam aceleasi episoade la fiecare deschidere).
    """
    now = time.time() if now is None else now
    fresh = {}
    for r in rows or []:
        try:
            first_aired = str(r[3] or '')
            saved = float(r[4] or 0)
            ttl = _AIR_TIME_TTL if first_aired else _AIR_TIME_NEG_TTL
            if now - saved < ttl:
                fresh[(str(r[0]), int(r[1]), int(r[2]))] = first_aired
        except:
            continue
    return fresh


def get_episode_air_stamps(keys):
    """Data SI ora locale pentru mai multe episoade, dintr-o SINGURA conexiune.

    keys = iterable de (tmdb_id, season, episode); returneaza
    {(tmdb_id, season, episode): (date_locala, ora_locala)} pentru orele valide.
    Data vine din timestampul sursei (Trakt first_aired / CDN Simkl), nu din
    air_date al tabelelor de provider - acelea pot fi cu o zi gresite.
    """
    import datetime as _dtm
    out = {}
    try:
        wanted = set()
        for k in keys or []:
            try:
                wanted.add((str(k[0]), int(k[1]), int(k[2])))
            except:
                continue
        if not wanted:
            return out
        conn = _air_time_cache_table()
        if conn is None:
            return None   # citirea a esuat: apelantul poate cadea pe varianta per episod
        try:
            ids = tuple({t for (t, _s, _e) in wanted})
            marks = ','.join(['?'] * len(ids))
            rows = conn.execute(
                "SELECT tmdb_id, season, episode, first_aired, saved_at FROM trakt_airtime_cache "
                "WHERE tmdb_id IN (%s)" % marks, ids).fetchall()
        finally:
            try:
                conn.close()
            except:
                pass
        now = time.time()
        from resources.lib.core.config import utc_to_local_time
        for r in rows:
            try:
                key = (str(r[0]), int(r[1]), int(r[2]))
                if key not in wanted or not r[3]:
                    continue
                if now - float(r[4] or 0) >= _AIR_TIME_TTL:
                    continue
                _at = utc_to_local_time(str(r[3])) or ''
                if not _at:
                    continue
                _s = str(r[3]).replace('Z', '+00:00')
                _dt = _dtm.datetime.fromisoformat(_s)
                if _dt.tzinfo is None:
                    _dt = _dt.replace(tzinfo=_dtm.timezone.utc)
                out[key] = (_dt.astimezone().date(), _at)
            except:
                continue
    except:
        return None
    return out


def get_episode_air_times_map(keys):
    """Orele locale pentru mai multe episoade, dintr-o SINGURA conexiune sqlite.

    keys = iterable de (tmdb_id, season, episode); returneaza
    {(tmdb_id, season, episode): ora_locala} doar pentru orele valide.
    """
    stamps = get_episode_air_stamps(keys)
    if stamps is None:
        return None
    return {k: v[1] for k, v in stamps.items()}


_MOVIE_AIR_TRIED = False


def movie_release_air_time(tmdb_id, release_date, today):
    """Ora de lansare a unui film (azi / maine), din calendarul Trakt de filme.

    Cheia in trakt_airtime_cache este (tmdb_id, 0, 0). Calendarul se cere O SINGURA
    data per sesiune (o cerere pentru toate filmele), apoi timpul ramane in cache
    7 zile. Fara Trakt sau fara timp cunoscut -> sir gol, eticheta arata doar data.
    """
    global _MOVIE_AIR_TRIED
    try:
        if ADDON.getSetting('show_air_time') != 'true':
            return ''
    except:
        return ''
    tid = str(tmdb_id)
    if not tid or tid == 'None':
        return ''
    try:
        _st = get_episode_air_stamp(tid, 0, 0)
        if _st[1]:
            return _st[1]
        if _MOVIE_AIR_TRIED:
            return ''
        _MOVIE_AIR_TRIED = True
        prefetch_air_times([{'tmdb_id': tid, 'season': 0, 'episode': 0,
                             'air_date': release_date.isoformat(), 'title': ''}])
        _st = get_episode_air_stamp(tid, 0, 0)
        return _st[1] if _st[1] else ''
    except:
        return ''


def get_episode_air_stamp(tmdb_id, season, episode):
    """Varianta per episod: (data_locala, ora_locala) sau (None, '')."""
    try:
        if ADDON.getSetting('show_air_time') != 'true':
            return (None, '')
    except:
        return (None, '')
    try:
        conn = _air_time_cache_table()
        if conn is None:
            return (None, '')
        try:
            r = conn.execute("SELECT first_aired, saved_at FROM trakt_airtime_cache WHERE tmdb_id=? AND season=? AND episode=?",
                             (str(tmdb_id), int(season), int(episode))).fetchone()
        finally:
            try:
                conn.close()
            except:
                pass
        if not r or not r[0]:
            return (None, '')
        try:
            if time.time() - float(r[1] or 0) >= _AIR_TIME_TTL:
                return (None, '')
        except:
            pass
        res = get_episode_air_stamps([(tmdb_id, season, episode)])
        v = res.get((str(tmdb_id), int(season), int(episode)))
        return v if v else (None, '')
    except:
        return (None, '')


def air_effective_date(db_date, stamp, today):
    """Data pe care o arata eticheta cand sursa spune AZI.

    air_date din tabelele de provider vine din TMDb si poate fi cu o zi gresita
    (Lanterns S01E07: DB 27, calendarul Trakt si CDN-ul Simkl spun 28). Cand
    stampul rezolvat (data+ora din sursa) cade pe ziua de azi, el are prioritate.
    """
    import datetime
    try:
        if stamp and stamp[0]:
            sd = stamp[0]
            if isinstance(sd, str):
                # Normalize the local date stamp before comparing.
                sd = datetime.date(int(sd[0:4]), int(sd[5:7]), int(sd[8:10]))
            elif isinstance(sd, datetime.datetime):
                sd = sd.date()
            if sd == today:
                return today
    except Exception:
        pass
    return db_date


def _simkl_cdn_air_times(air_dates_map, today):
    """Ore locale din calendarul CDN public Simkl (fara auth).

    Sursa secundara: ruleaza DOAR dupa Trakt, doar pentru cheile care lipsesc.
    Citeste payload-ul CRUD din cache (cheia 'calendar', TTL 24h, populat si de
    sync-ul de 30 min) si pastreaza timestamp-ul complet - parserul din simkl.py
    taie ora la [:10], deci nu poate fi refolosit aici.
    Fereastra [azi, azi+7] se aplica pe data SURSEI, NU pe air_date din
    tabelele de provider: acelea vin din TMDb si pot fi cu o zi gresite
    (Lanterns S01E07: DB 27, CDN-ul spune 28), si atunci episodul de azi ar
    fi filtrat chiar de sursa care stie ora lui. Mai departe fereastra, CDN-ul
    are placeholder-uri 00:00:00Z care ar sta 7 zile prin TTL.
    """
    import datetime as _dt
    out = {}
    try:
        min_day = today.isoformat()
        max_day = (today + _dt.timedelta(days=7)).isoformat()
        wanted = set()
        for k in (air_dates_map or {}):
            try:
                wanted.add((str(k[0]), int(k[1]), int(k[2])))
            except:
                continue
        if not wanted:
            return out
        from resources.lib.providers.simkl_sync import get_cached
        data = get_cached('calendar', ttl=86400)
        if data is None:
            from resources.lib.providers.simkl_api import SIMKLAPI
            from resources.lib.providers.simkl_sync import set_cached
            data = SIMKLAPI().calendar_events()
            if data is not None:
                set_cached('calendar', data)
        if not isinstance(data, dict):
            return out
        cal = data.get('calendar') or []
        meta = data.get('metadata') or {}
        if not isinstance(cal, list) or not isinstance(meta, dict):
            return out
        for item in cal:
            try:
                if not isinstance(item, dict):
                    continue
                raw = str(item.get('date') or '')
                if 'T' not in raw:
                    continue
                day = raw[:10]
                if not (min_day <= day <= max_day):
                    continue
                sid = item.get('simkl_id')
                ids = (meta.get(str(sid)) or {}).get('ids') or {}
                tid = str(ids.get('tmdb') or '')
                if not tid:
                    continue
                ep = item.get('episode') or {}
                key = (tid, int(ep.get('season') or 0), int(ep.get('episode') or 0))
                if key in wanted and key not in out:
                    out[key] = raw
            except:
                continue
    except Exception as _e:
        log(f"[AIRTIME] Simkl CDN air times failed: {_e}", xbmc.LOGWARNING)
    return out


def prefetch_air_times(items, days=120):
    """Umple cache-ul sqlite cu orele de difuzare Trakt (bulk + fallback per episod).

    Returneaza True daca toate orele care SE POT afisa sint in cache, False daca mai
    lipsesc si None daca optiunea e oprita / nu exista conexiune Trakt (nimic de facut).
    Esecurile nu mai sint mute: bulk-ul cazut si listele incomplete ajung in kodi.log.
    """
    try:
        if ADDON.getSetting('show_air_time') != 'true':
            return None
    except:
        return None
    try:
        import datetime as _dt
        import time as _tm
        from resources.lib.api import trakt_api as _ta
        try:
            _trakt_ok = bool(_ta.get_trakt_token())
        except:
            _trakt_ok = False
        today = _dt.date.today()
        want = []
        # Provider air_date can be off by a day: query sources for every row.
        need_time = {}
        air_dates = {}
        names = {}
        for it in items or []:
            try:
                key = (str(it.get('tmdb_id') or ''), int(it.get('season') or 0), int(it.get('episode') or 0))
            except:
                continue
            if not key[0] or key[0] == 'None':
                continue
            # Filme: cheie (tmdb_id, 0, 0). Episodele: ambele > 0.
            if key[1] > 0 and key[2] > 0:
                pass
            elif key[1] == 0 and key[2] == 0:
                pass
            else:
                continue
            want.append(key)
            # Numele serialului doar pentru log (altfel ramine doar tmdb_id).
            try:
                names[key] = str(it.get('show_title') or it.get('name') or it.get('title') or '') or key[0]
            except:
                names[key] = key[0]
            try:
                _p = str(it.get('air_date') or '').split('T')[0].split('-')
                _pd = _dt.date(int(_p[0]), int(_p[1]), int(_p[2]))
                need_time[key] = (_pd - today).days >= -3
                air_dates[key] = _pd
            except:
                need_time[key] = True
        want = list(dict.fromkeys(want))
        if not want:
            return None
        # Nearest dates first (per-episode request cap).
        def _near(w):
            d = air_dates.get(w)
            return abs((d - today).days) if d else 10 ** 6
        want.sort(key=_near)
        _has_ep = any(w[1] > 0 and w[2] > 0 for w in want)
        try:
            conn = _air_time_cache_table()
            known_times = {}
            missing = list(want)
            if conn is not None:
                try:
                    rows = conn.execute("SELECT tmdb_id, season, episode, first_aired, saved_at FROM trakt_airtime_cache").fetchall()
                    known_times = _air_time_rows_fresh(rows, _tm.time())
                    missing = [w for w in want if w not in known_times]
                except:
                    known_times = {}
            # Negative rows mean checked recently, not have the time.
            _needed = [w for w in want if need_time.get(w)]
            _pn = [w for w in missing if need_time.get(w)]
            have = set(k for k, v in known_times.items() if v)
            found = {}
            bulk_ok = False
            simkl_filled = 0
            attempted = 0
            _t_start = _tm.time()

            # Warm cache costs 0 network requests.
            if _needed and _pn:
                # 1. BULK Trakt calendar; failures are logged now.
                try:
                    cal = (_ta.get_trakt_calendar_shows(start_date=today.strftime('%Y-%m-%d'), days=days)
                           if (_trakt_ok and _has_ep) else None) or []
                    bulk_ok = isinstance(cal, list) and len(cal) > 0
                    if not bulk_ok and _trakt_ok:
                        log("[AIRTIME] bulk calendar returned nothing (calendar 'my shows' gol sau cererea a esuat).", xbmc.LOGWARNING)
                    for entry in cal:
                        if not isinstance(entry, dict):
                            continue
                        show = entry.get('show', {}) or {}
                        ids = show.get('ids', {}) or {}
                        ep = entry.get('episode', {}) or {}
                        fa = entry.get('first_aired', '') or ep.get('first_aired', '') or ''
                        if not fa:
                            continue
                        try:
                            found[(str(ids.get('tmdb', '')), int(ep.get('season') or 0), int(ep.get('number') or 0))] = str(fa)
                        except:
                            continue
                except Exception as _bulk_err:
                    log(f"[AIRTIME] bulk calendar failed: {_bulk_err}", xbmc.LOGWARNING)

                # 2. Per-episode fallback for missing displayable rows; negatives cached 6h.
                try:
                    for (t, s, e) in (_pn if _trakt_ok else ()):
                        if attempted >= _AIR_TIME_FALLBACK_MAX:
                            break
                        if _tm.time() - _t_start > _AIR_TIME_BUDGET:
                            log(f"[AIRTIME] Buget depasit ({_AIR_TIME_BUDGET}s) dupa {attempted} cereri per episod.")
                            break
                        if s <= 0 or e <= 0:
                            continue   # filmele nu au sezon/episod (vezi pas 2c)
                        fa = found.get((t, s, e))
                        if not fa:
                            try:
                                from resources.lib.api.tmdb_api import get_trakt_id as _get_tid
                                tids = _get_tid(None, t, 'show')
                                epd = _ta.trakt_api_request(f"/shows/{tids}/seasons/{s}/episodes/{e}", params={'extended': 'full'}) if tids else None
                                if isinstance(epd, dict) and epd.get('first_aired'):
                                    fa = str(epd.get('first_aired'))
                            except:
                                fa = ''
                        attempted += 1
                        found[(t, s, e)] = fa or ''
                except:
                    pass

                # 2c. Trakt movie calendar: one request for all films in the window.
                movies_filled = 0
                try:
                    _mk = [w for w in _pn if w[1] == 0 and w[2] == 0
                           and air_dates.get(w) is not None
                           and 0 <= (air_dates.get(w) - today).days <= 1]
                    if _mk and _trakt_ok:
                        _mk_try = _ta.get_trakt_calendar_movies(
                            start_date=today.strftime('%Y-%m-%d'), days=2, limit=200)
                        _max_d = today + _dt.timedelta(days=1)
                        for _me in (_mk_try or []):
                            try:
                                if not isinstance(_me, dict):
                                    continue
                                _mi = _me.get('movie', {}) or {}
                                _mid = str((_mi.get('ids') or {}).get('tmdb', '') or '')
                                if not _mid:
                                    continue
                                _md = (_me.get('first_aired') or _me.get('released')
                                       or _mi.get('first_aired') or _mi.get('released') or '')
                                if not _md or 'T' not in str(_md):
                                    continue
                                _pd = str(_md).replace('Z', '+00:00')
                                _dd = _dt.datetime.fromisoformat(_pd).astimezone().date()
                                if not (today <= _dd <= _max_d):
                                    continue
                                _k = (_mid, 0, 0)
                                if _k not in found:
                                    found[_k] = str(_md)
                                    movies_filled += 1
                            except:
                                continue
                        if movies_filled:
                            log(f"[AIRTIME] Trakt movies calendar: {movies_filled} ore de lansare.")
                except Exception as _me_err:
                    log(f"[AIRTIME] movies calendar failed: {_me_err}", xbmc.LOGWARNING)

                # 2b. Simkl CDN fallback for still-missing keys (after Trakt).
                try:
                    _left = [w for w in missing if not found.get(w)]
                    if _left:
                        _sd = {}
                        for w in _left:
                            _d = air_dates.get(w)
                            if _d:
                                _sd[w] = _d
                        if _sd:
                            for _k, _v in _simkl_cdn_air_times(_sd, today).items():
                                found[_k] = _v
                                simkl_filled += 1
                        if simkl_filled:
                            log(f"[AIRTIME] Simkl CDN a adaugat {simkl_filled} ore.")
                except:
                    pass

                # 3. Write everything in one connection.
                try:
                    if conn is not None:
                        _wset = set(want)
                        for (t, s, e) in found:
                            # Episodes saved only if requested; films come in bulk.
                            if (t, s, e) not in _wset and not (s == 0 and e == 0):
                                continue
                            conn.execute("INSERT OR REPLACE INTO trakt_airtime_cache (tmdb_id, season, episode, first_aired, saved_at) VALUES (?,?,?,?,?)",
                                         (t, s, e, found[(t, s, e)], _tm.time()))
                        # Unrequested rows still get a negative line (no re-ask per open).
                        for w in _pn:
                            if w in found:
                                continue
                            conn.execute("INSERT OR REPLACE INTO trakt_airtime_cache (tmdb_id, season, episode, first_aired, saved_at) VALUES (?,?,?,?,?)",
                                         (w[0], w[1], w[2], '', _tm.time()))
                        conn.commit()
                except:
                    pass
            try:
                if conn is not None:
                    conn.close()
            except:
                pass

            # 4. Verdict computed always (negative cache is not completeness).
            try:
                have |= set(k for k, v in found.items() if v)
                unresolved = [w for w in _needed if w not in have]
                _worked = bool(_needed and _pn)   # s-a incercat ceva in acest pas?
                _bulk = 'ok' if bulk_ok else ('n/a' if not _trakt_ok else ('fail' if _worked else 'n/a'))
                if unresolved:
                    _sample = ', '.join(
                        f"{names.get((t, s, e)) or t} S{int(s):02d}E{int(e):02d}" for (t, s, e) in unresolved[:5])
                    _msg = (f"[AIRTIME] incomplete: {len(_needed) - len(unresolved)}/{len(_needed)} ore cunoscute "
                            f"(bulk={_bulk}, fallback={attempted}, simkl={simkl_filled}, lipsa: {_sample})")
                    if _worked:
                        # Diagnostic real: am cerut la toate sursele si tot nu avem ora.
                        log(_msg + " - nicio sursa (Trakt/Simkl) nu da ora pentru acest episod.", xbmc.LOGWARNING)
                    else:
                        # Nimic de reincercat acum (negative cache): doar informativ.
                        log(_msg + " - nimic de reincercat acum (negative cache).")
                    return False
                log(f"[AIRTIME] complete: {len(_needed)} ore cunoscute (bulk={_bulk}, fallback={attempted}, simkl={simkl_filled})")
                return True
            except:
                pass
        except Exception as _pf_err:
            log(f"[AIRTIME] prefetch failed: {_pf_err}", xbmc.LOGWARNING)
    except:
        pass
    return False

def get_episode_air_time(tmdb_id, season, episode):
    try:
        if ADDON.getSetting('show_air_time') != 'true':
            return ''
    except:
        return ''
    try:
        import time as _tm
        conn = _air_time_cache_table()
        if conn is None:
            return ''
        try:
            r = conn.execute("SELECT first_aired, saved_at FROM trakt_airtime_cache WHERE tmdb_id=? AND season=? AND episode=?",
                             (str(tmdb_id), int(season), int(episode))).fetchone()
        finally:
            try:
                conn.close()
            except:
                pass
        if not r or not r[0]:
            return ''
        try:
            if _tm.time() - float(r[1] or 0) >= _AIR_TIME_TTL:
                return ''
        except:
            pass
        from resources.lib.core.config import utc_to_local_time
        return utc_to_local_time(str(r[0])) or ''
    except:
        return ''


def apply_air_time(label, at):
    """Pune ora reala in locul AIR_TIME_TOKEN (sau scoate tokenul daca nu avem ora)."""
    try:
        if not label or AIR_TIME_TOKEN not in label:
            return label
        return label.replace(AIR_TIME_TOKEN, f' • {at}' if at else '')
    except:
        return label


def apply_air_times_to_cache_items(items):
    """Randare din fast cache: inlocuieste tokenul de ora cu ora reala din sqlite.

    Asa lista cache-uita se auto-vindeca de indata ce cache-ul de ore se umple,
    fara sa fie nevoie de re-prefetch (si fara sa salvam liste cu ore lipsa).
    """
    try:
        keys = []
        for it in items or []:
            ak = it.get('air_key') if isinstance(it, dict) else None
            if ak and AIR_TIME_TOKEN in str(it.get('label') or ''):
                keys.append((ak[0], ak[1], ak[2]))
        if not keys:
            return items
        at_map = get_episode_air_times_map(keys) or {}
        for it in items:
            lab = it.get('label') if isinstance(it, dict) else None
            if not lab or AIR_TIME_TOKEN not in lab:
                continue
            ak = it.get('air_key') or []
            try:
                at = at_map.get((str(ak[0]), int(ak[1]), int(ak[2])), '')
            except:
                at = ''
            it['label'] = apply_air_time(lab, at)
        return items
    except:
        return items

# Select action setting (which row types open Extended Info).
_SELECT_EXT_INFO_MAP = {
    '0': (),
    '1': ('movie',),
    '2': ('tv',),
    '3': ('episode',),
    '4': ('movie', 'tv'),
    '5': ('movie', 'episode'),
    '6': ('movie', 'tv', 'episode'),
}

def select_info_actions():
    """Tipurile de rand pentru care selectul deschide Extended Info (set gol = None)."""
    try:
        return _SELECT_EXT_INFO_MAP.get(str(ADDON.getSetting('select_ext_info') or '0'), ())
    except:
        return ()

def skip_ext_info_in_progress():
    """Skip In Progress: la ON, rindurile din In Progress (Movies / TV Shows / Episodes)
    isi pastreaza comportamentul normal (surse / browser serial), ignorind redirectul
    spre Extended Info din setarea select_ext_info (stil Redlight)."""
    try:
        return ADDON.getSetting('select_skip_inprogress') == 'true'
    except:
        return False

def skip_ext_info_upnext():
    """Skip Up Next: la ON, rindurile din Up Next deschid direct sursele,
    ignorind redirectul spre Extended Info."""
    try:
        return ADDON.getSetting('select_skip_upnext') == 'true'
    except:
        return False

def select_ext_info_params(content_type, tmdb_id, season=None, episode=None, tv_name='', title=''):
    """Params pentru mode=extended_info daca setarea cere pentru acest tip de rand,
    altfel None (randul isi pastreaza comportamentul normal).
    content_type: 'movie' | 'tv'/'show' | 'episode'.
    """
    try:
        if not tmdb_id:
            return None
        acts = select_info_actions()
        if not acts:
            return None
        if content_type == 'episode':
            if 'episode' not in acts and 'tv' not in acts:
                return None
            params = {'mode': 'extended_info', 'tmdb_id': str(tmdb_id), 'type': 'tv'}
            show_title = tv_name or title or ''
            if show_title:
                params['tv_name'] = show_title
            if 'episode' in acts and season is not None and episode is not None:
                # Pagina episodului (EpisodeInfo)
                params['season'] = str(season)
                params['episode'] = str(episode)
            # altfel: doar pagina serialului (stil POV)
            return params
        if content_type in ('tv', 'show', 'tvshow'):
            if 'tv' not in acts:
                return None
            return {'mode': 'extended_info', 'tmdb_id': str(tmdb_id), 'type': 'tv'}
        if content_type == 'movie':
            if 'movie' not in acts:
                return None
            return {'mode': 'extended_info', 'tmdb_id': str(tmdb_id), 'type': 'movie'}
        return None
    except:
        return None

# Calendar row click rules (shared by all providers); returns (params, is_folder).
def calendar_row_click_params(content_type, tmdb_id, diff, season=None, episode=None,
                              show_title='', sources_title=''):
    try:
        tmdb_id = str(tmdb_id)
        if content_type == 'movie':
            if diff <= 0:
                params = select_ext_info_params('movie', tmdb_id)
                if not params:
                    params = {'mode': 'sources', 'tmdb_id': tmdb_id, 'type': 'movie',
                              'title': sources_title or show_title}
                return params, False
            return {'mode': 'extended_info', 'tmdb_id': tmdb_id, 'type': 'movie'}, False
        # --- episod ---
        season = int(season or 0)
        episode = int(episode or 0)
        ep_label = 'S%02dE%02d' % (season, episode)
        if diff <= 0:
            params = select_ext_info_params('episode', tmdb_id, season, episode, show_title)
            if not params:
                params = {'mode': 'sources', 'tmdb_id': tmdb_id, 'type': 'tv',
                          'season': str(season), 'episode': str(episode),
                          'title': '%s %s' % (show_title, ep_label),
                          'tv_show_title': show_title}
            return params, False
        params = select_ext_info_params('episode', tmdb_id, season, episode, show_title)
        if not params:
            # Nelansat, selector off: mereu Extended Info direct pe EPISOD (ca la filme nelansate)
            params = {'mode': 'extended_info', 'tmdb_id': tmdb_id, 'type': 'tv',
                      'season': str(season), 'episode': str(episode), 'tv_name': show_title}
        return params, False
    except Exception:
        # Fallback defensiv: surse direct (comportament sigur)
        try:
            if content_type == 'movie':
                return {'mode': 'sources', 'tmdb_id': str(tmdb_id), 'type': 'movie',
                        'title': sources_title or show_title}, False
            return {'mode': 'sources', 'tmdb_id': str(tmdb_id), 'type': 'tv',
                    'season': str(int(season or 0)), 'episode': str(int(episode or 0)),
                    'title': sources_title or show_title,
                    'tv_show_title': show_title}, False
        except Exception:
            return None, False

def _cal_diff_int(item):
    try:
        return int(item[1].getProperty('cal_diff') or 999)
    except:
        return 999

def sort_calendar_items(items_to_add, today_top=True, sort_asc=True):
    """Sortare comuna calendarelor (TMDb / Trakt / MDBList / Simkl / PunchPlay):
    azi primele (optional), apoi dupa cal_diff crescator/descrescator.
    items_to_add: lista de tuple (url, li, is_folder). Returneaza lista sortata."""
    try:
        items = list(items_to_add or [])
        if today_top:
            today_items = [x for x in items if (x[1].getProperty('cal_diff') or '') == '0']
            other_items = [x for x in items if (x[1].getProperty('cal_diff') or '') != '0']
            other_items.sort(key=_cal_diff_int, reverse=not sort_asc)
            return today_items + other_items
        items.sort(key=_cal_diff_int, reverse=not sort_asc)
        return items
    except Exception:
        return list(items_to_add or [])

CAL_NOTE_COLOR = 'FFE238EC'
CAL_TILE_PAST_COLOR = 'FFCCCCFF'
CAL_TILE_FUTURE_COLOR = 'FFE238EC'


def set_calendar_props(li, diff, cal_date='', note='', note_color=CAL_NOTE_COLOR,
                       tag='', tag_color='', season=0, episode=0,
                       episode_title='', tile=True):
    """Scrie pe un ListItem proprietatile comune ale unui rind de calendar.

    Aceleasi reguli in toate calendarele (Trakt / MDBList / Simkl / PunchPlay):
    - cal_row mereu '1', cal_diff = diferenta in zile fata de azi;
    - cal_note (+ culoare) doar pentru zilele viitoare;
    - cal_tag (+ culoare) doar cind providerul are o categorie;
    - cal_date = data bruta a zilei din calendar, cind exista;
    - tile_label = 'SxxEyy Nume' (fallback 'Episode N'), argintiu la trecut/azi
      si magenta la viitor.
    """
    try:
        diff = int(diff or 0)
    except Exception:
        diff = 0
    try:
        li.setProperty('cal_row', '1')
        li.setProperty('cal_diff', str(diff))
        if note and diff > 0:
            li.setProperty('cal_note', str(note))
            li.setProperty('cal_note_color', note_color)
        if tag:
            li.setProperty('cal_tag', str(tag))
            li.setProperty('cal_tag_color', tag_color)
        if cal_date:
            li.setProperty('cal_date', str(cal_date))
        if tile:
            name = str(episode_title or '').strip()
            if not name and episode:
                name = 'Episode %d' % int(episode)
            label = '{0}x{1:02d}'.format(int(season or 0), int(episode or 0))
            if name:
                label += ' ' + name
            li.setProperty('tile_label', label)
            li.setProperty('tile_label_color',
                           CAL_TILE_FUTURE_COLOR if diff > 0 else CAL_TILE_PAST_COLOR)
    except Exception:
        pass


def format_calendar_date(raw_date, today=None):
    """Helper comun de data pentru calendare (Trakt / MDBList / etc.):
    returneaza (label_localizat, culoare, diff_zile).
    - diff <= -1 (trecut): verde FF00FA9A, 0 (azi): alb, viitor: galben;
    - label prin config.calendar_localized_label (RO/EN + format data);
    - raw_date gol -> ('', 'white', 999); data invalida -> data bruta, alb, 999."""
    try:
        import datetime as _dt
        from resources.lib.core.config import calendar_localized_label as _cal_label
        if not raw_date:
            return '', 'white', 999
        if today is None:
            today = _dt.date.today()
        parts = str(raw_date).split('T')[0].split('-')
        d = _dt.date(int(parts[0]), int(parts[1]), int(parts[2]))
        diff = (d - today).days
        ds = '%s-%s-%s' % (parts[0], parts[1], parts[2])
        if diff == -1 or diff <= -2:
            color = 'FF00FA9A'
        elif diff == 0:
            color = 'white'
        else:
            color = 'yellow'
        return _cal_label(diff, ds), color, diff
    except Exception:
        try:
            return str(raw_date)[:10], 'white', 999
        except Exception:
            return '', 'white', 999

def process_media_item(item, kind, return_data=True, skip_details=True):
    """Delegatie catre SINGURUL renderer de randuri film/serial (tmdb_api._process_movie_item
    / _process_tv_item), folosit de toti providerii (Trakt / MDBList / Simkl / PunchPlay).
    kind: 'movie'/'movies' (sau True) -> film; 'tv'/'tvshows'/'show'/'' (sau False) -> serial.
    Returneaza dict-ul procesat al renderer-ului (url/li/is_folder/...) sau None."""
    try:
        from resources.lib.api import tmdb_api
        if isinstance(kind, bool):
            is_movie = kind
        else:
            is_movie = str(kind).strip().lower() in ('movie', 'movies', 'film')
        if is_movie:
            return tmdb_api._process_movie_item(item, return_data=return_data, skip_details=skip_details)
        return tmdb_api._process_tv_item(item, return_data=return_data, skip_details=skip_details)
    except Exception:
        return None

# Plugin URL constant lives in core/config.py (re-exported here).
PLUGIN_URL = _PLUGIN_URL


def plugin_url(params=None):
    """URL absolut al pluginului.

    Accepta un dict (encodat aici) sau un string deja encodat.
    NU folosim argv[0]: in service argv[0] este gol, deci in thread-urile
    de fundal (pre-randarea Up Next) se construiesc URL-uri relative ("?mode=...")
    pe care Kodi nu le rezolva -> "Playback failed" la click.
    """
    if not params:
        return PLUGIN_URL
    if isinstance(params, str):
        return PLUGIN_URL + '?' + params
    return PLUGIN_URL + '?' + urlencode(params)


_TIME_SLOT_RE = re.compile(
    r'^\s*\d{1,2}\s*[:.]\s*\d{2}\s*(?:[ap]m)?\s*'
    r'(?:(?:[-\u2013\u2014]|to)\s*|\s+)'
    r'\d{1,2}\s*[:.]\s*\d{2}\s*(?:[ap]m)?\s*$'
    r'|^\s*\d{1,2}\s*[:.]\s*\d{2}\s*(?:[ap]m)?\s*$', re.I)
_ONE_TIME_RE = re.compile(r'(\d{1,2})\s*[:.]\s*(\d{2})\s*(am|pm)?', re.I)


def clean_episode_name(name):
    """Unele surse (PunchPlay) trimit slotul de difuzare pe post de titlu de
    episod ('5:00am - 6:00am'). Nu e un nume: il golim, ca sa nu ajunga in
    eticheta si sa para ora de lansare."""
    text = str(name or '').strip()
    if not text:
        return ''
    if _TIME_SLOT_RE.match(text):
        return ''
    return text


def air_time_ahead(text):
    """True doar daca ora de start dintr-un text de tip '7:00am - 8:30am' nu a
    trecut inca. Folosita ca ora de difuzare sa apara doar la ce nu s-a difuzat."""
    match = _ONE_TIME_RE.search(str(text or ''))
    if not match:
        return False
    try:
        hour = int(match.group(1))
        minute = int(match.group(2))
        ampm = (match.group(3) or '').lower()
    except Exception:
        return False
    if ampm == 'pm' and hour < 12:
        hour += 12
    elif ampm == 'am' and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return False
    now = time.localtime()
    return (hour, minute) > (now.tm_hour, now.tm_min)


def episode_nav_items(tmdb_id, show_title, season, episode, base_url=None, clear_sources=True):
    """(label, url, kind) for the entries every episode row carries: Browse Show,
    Browse Season and Clear sources cache. kind = 'browse' (a directory) or
    'run' (RunPlugin). Same labels/URLs as the classic lists, so the TV
    interface can reuse them without inventing its own wording."""
    items = []
    try:
        base_url = base_url or PLUGIN_URL
        tid = str(tmdb_id)
        title = show_title or ''
        season = int(season or 0)
        episode = int(episode or 0)
        show_url = '%s?%s' % (base_url, urlencode(
            {'mode': 'details', 'tmdb_id': tid, 'type': 'tv', 'title': title}))
        season_url = '%s?%s' % (base_url, urlencode(
            {'mode': 'episodes', 'tmdb_id': tid, 'season': str(season),
             'tv_show_title': title}))
        items.append(('[B][COLOR cyan]Browse Show[/COLOR][/B]', show_url, 'browse'))
        items.append(('[B][COLOR cyan]Browse Season[/COLOR][/B]', season_url, 'browse'))
        if clear_sources:
            clear_url = '%s?%s' % (base_url, urlencode(
                {'mode': 'clear_sources_context', 'tmdb_id': tid, 'type': 'tv',
                 'season': str(season), 'episode': str(episode),
                 'title': '%s S%02dE%02d' % (title, season, episode)}))
            items.append(('[B][COLOR orange]Clear sources cache[/COLOR][/B]',
                          clear_url, 'run'))
    except Exception:
        pass
    return items


def calendar_context_menu(base_cm, content_type, tmdb_id, show_title, season=None, episode=None,
                          base_url=None, browse_cmd=None, urlencode_fn=None, clear_sources=True):
    """Meniul contextual comun al unui rand de calendar: Browse Show / Browse Season
    (+ Clear sources cache) pe randurile de EPISOD. Returneaza o lista noua cu
    cm-ul de baza + intrarile comune. base_url = PLUGIN_URL sau _BASE_URL al modulului."""
    try:
        cm = list(base_cm or [])
        if content_type != 'episode':
            return cm
        enc = urlencode_fn or urlencode
        bcmd = browse_cmd or (lambda url: 'Container.Update(%s)' % url)
        if not base_url:
            base_url = PLUGIN_URL
        season = int(season or 0)
        episode = int(episode or 0)
        tid = str(tmdb_id)
        b_show_params = enc({'mode': 'details', 'tmdb_id': tid, 'type': 'tv', 'title': show_title})
        cm.append(('[B][COLOR cyan]Browse Show[/COLOR][/B]', bcmd(f"{base_url}?{b_show_params}")))
        b_season_params = enc({'mode': 'episodes', 'tmdb_id': tid, 'season': str(season), 'tv_show_title': show_title})
        cm.append(('[B][COLOR cyan]Browse Season[/COLOR][/B]', bcmd(f"{base_url}?{b_season_params}")))
        if clear_sources:
            clear_p_params = enc({'mode': 'clear_sources_context', 'tmdb_id': tid, 'type': 'tv',
                                  'season': str(season), 'episode': str(episode),
                                  'title': f"{show_title} S{season:02d}E{episode:02d}"})
            cm.append(('[B][COLOR orange]Clear sources cache[/COLOR][/B]', f"RunPlugin({base_url}?{clear_p_params})"))
        return cm
    except Exception:
        return list(base_cm or [])

def extract_details(raw_title, raw_name):
    from resources.lib.core.utils import clean_text
    import re
    clean_t = clean_text(str(raw_title) or "")
    clean_n = clean_text(str(raw_name) or "")
    full_text = (clean_n + " " + clean_t).lower()

    # --- 1. Extract Size ---
    size_match = re.search(r'(\d+(\.\d+)?\s?(gb|gib|mb|mib))', full_text, re.IGNORECASE)
    size = size_match.group(1).upper() if size_match else "N/A"
    
    # --- 2. Determine Provider ---
    provider = "Unknown"
    if 'fsl' in full_text or 'flash' in full_text: provider = "Flash"
    elif 'pix' in full_text or 'pixeldrain' in full_text: provider = "PixelDrain"
    elif 'gdrive' in full_text or 'google' in full_text: provider = "GDrive"
    elif 'fichier' in full_text: provider = "1Fichier"
    elif 'hubcloud' in full_text: provider = "HubCloud"
    elif 'vidzee' in full_text or 'vflix' in full_text: provider = "Vidzee"
    elif 'flixhq' in full_text: provider = "FlixHQ"
    elif 'webstream' in full_text: provider = "WebStream"
    elif 'hdhub' in full_text: provider = "HDHub"
    elif 'sooti' in full_text or 'hs+' in full_text: provider = "Sooti"
    elif 'vega' in full_text: provider = "Vega"
    elif 'streamvix' in full_text: provider = "StreamVix"
    else:
        parts = clean_n.split(' ')
        if parts and parts[0]: provider = parts[0][:15]

    # --- 3. Determine Resolution (Strict) ---
    res = "SD"
    if re.search(r'\b(2160p|4k\s|4k$|uhd)\b', full_text): res = "4K"
    elif re.search(r'\b(1080p|1080i|fhd)\b', full_text): res = "1080p"
    elif re.search(r'\b(720p|720i|hd)\b', full_text): res = "720p"
    elif re.search(r'\b(480p|360p|sd)\b', full_text): res = "SD"
    
    if res == "SD" and "4k" in full_text:
        if "4khdhub" not in full_text and "4kmovies" not in full_text:
             res = "4K"

    return size, provider, res

def get_genres_string(genre_ids):
    """Convert list of genre IDs to string."""
    if not genre_ids:
        return ''
    
    # Use GENRE_MAP from config (imported above)
    names = [GENRE_MAP.get(g_id, '') for g_id in genre_ids]
    return ', '.join(filter(None, names))

def get_color_for_quality(quality):
    quality = str(quality).lower()
    if '4k' in quality or '2160' in quality: return "FFFF00FF"
    elif '1080' in quality: return "FF7CFC00"
    elif '720' in quality: return "FFBA55D3"
    else: return "FF1E90FF"

def clear_cache():
    from resources.lib.core.config import ADDON_DATA_DIR
    from resources.lib.providers import trakt_sync
    from resources.lib.core import database
    import os
    import xbmcvfs
    import sqlite3
    from resources.lib.core.utils import log
    import xbmcgui

    deleted = False
    try:
        trakt_sync.get_connection().close()
        database.connect().close()
    except: pass

    # <<-- BEGIN MODIFICATION: Don't delete DB files anymore, only cache content -->>
    
    # 1. Define cache tables that can be safely emptied
    CACHE_TABLES_MAIN = ['maincache', 'sources_cache']
    CACHE_TABLES_SYNC = ['meta_cache_items', 'meta_cache_seasons', 'discovery_cache', 'tmdb_discovery', 
                         'trakt_lists', 'user_lists', 'user_list_items', 'tmdb_custom_lists', 
                         'tmdb_custom_list_items', 'tmdb_account_lists', 'tmdb_recommendations']

    def _clear_tables(conn, tables):
        c = conn.cursor()
        wiped = False
        for table in tables:
            for _a in range(20):
                try:
                    c.execute(f"DELETE FROM {table}")
                    if c.rowcount > 0: wiped = True
                    break
                except Exception as _e:
                    if 'database is locked' in str(_e) and _a < 19:
                        time.sleep(0.4 + 0.15 * _a)
                        continue
                    break
        return wiped

    try:
        conn_main = database.connect()
        try:
            if _clear_tables(conn_main, CACHE_TABLES_MAIN):
                deleted = True
            for _a in range(20):
                try:
                    conn_main.commit()
                    break
                except Exception as _e:
                    if 'database is locked' in str(_e) and _a < 19:
                        time.sleep(0.4 + 0.15 * _a)
                        continue
                    raise
            try:
                conn_main.execute("VACUUM")
            except Exception as _e:
                log(f"[CACHE] Main VACUUM skipped: {_e}", xbmc.LOGWARNING)
        finally:
            try: conn_main.close()
            except: pass
        log("[CACHE] Main cache tables cleared.")
    except Exception as e:
        log(f"[CACHE] Error clearing main tables: {e}", xbmc.LOGERROR)

    try:
        conn_sync = trakt_sync.get_connection()
        try:
            if _clear_tables(conn_sync, CACHE_TABLES_SYNC):
                deleted = True
            for _a in range(20):
                try:
                    conn_sync.commit()
                    break
                except Exception as _e:
                    if 'database is locked' in str(_e) and _a < 19:
                        time.sleep(0.4 + 0.15 * _a)
                        continue
                    raise
            try:
                conn_sync.execute("VACUUM")
            except Exception as _e:
                log(f"[CACHE] Sync VACUUM skipped: {_e}", xbmc.LOGWARNING)
        finally:
            try: conn_sync.close()
            except: pass
        log("[CACHE] Sync cache tables cleared.")
    except Exception as e:
        log(f"[CACHE] Error clearing DB tables: {e}", xbmc.LOGERROR)

    # <<-- END MODIFICATION -->>

    # --- Keep your original logic for JSON files and window properties ---
    json_files = ['sources_cache.json', 'tmdb_lists_cache.json', 'trakt_lists_cache.json', 'trakt_history.json', 'last_sync.json']
    try:
        from resources.lib.usenet import indexer as _usenet_indexer
        if _usenet_indexer.clear_cache():
            deleted = True
    except Exception:
        pass

    for jf in json_files:
        path = os.path.join(ADDON_DATA_DIR, jf)
        if xbmcvfs.exists(path):
            try:
                xbmcvfs.delete(path)
                deleted = True # Set 'deleted' to True to maintain logic
            except: pass

    try:
        trakt_sync.init_database() 
        database.check_database()  
        log("[CACHE] Databases re-initialized (structure only).")
    except Exception as e:
        log(f"[CACHE] Error re-initializing: {e}", xbmc.LOGERROR)

    try:
        window = xbmcgui.Window(10000)
        props = [
            'tmdbmovies.src_id', 'tmdbmovies.src_data', 'tmdbmovies.need_fast_return',
            'tmdb.list.id', 'tmdb.list.data', 'tmdb.list.use_cache',
            'tmdb.seasons.id', 'tmdb.seasons.data', 'tmdb.seasons.use_cache',
            'tmdb.episodes.id', 'tmdb.episodes.data', 'tmdb.episodes.use_cache',
            'tmdbmovies.title', 'tmdbmovies.poster', 'tmdbmovies.plot', 'tmdbmovies.fanart', 'tmdbmovies.clearlogo',
            'tmdbmovies.total_results', 'tmdbmovies.icon', 'tmdbmovies.flag_ro', 'tmdbmovies.torrent.name',
            'tmdbmovies.count_4k', 'tmdbmovies.count_1080p', 'tmdbmovies.count_720p', 'tmdbmovies.count_sd',
            'tmdbmovies.has_ro_sub', 'tmdbmovies.sub_text_label',
            'tmdbmovies_fast_cache_version'
        ]
        for p in props:
            window.clearProperty(p)
        # Kodi's Window has no getPropertyNames(): bump the cache versions so
        # every RAM list/meta entry is ignored (including those stored with '').
        try:
            from resources.lib.core.cache import clear_all_fast_cache
            clear_all_fast_cache(force=True)
        except Exception:
            pass
        # On-disk Up Next copies must not survive a full cache clear/update.
        try:
            from resources.lib.core.cache import clear_upnext_disk_cache
            clear_upnext_disk_cache()
        except Exception:
            pass
        # Clear global RAM meta pool
        try:
            from resources.lib.core.cache import ram_pool_clear
            ram_pool_clear()
        except: pass
    except: pass

    return deleted # Changed from 'True' to 'deleted' to reflect if something was deleted

def clear_all_caches_with_notification():
    # Tell the TV window to drop its rows too.
    try:
        from resources.lib.core.config import bump_tv_settings
        bump_tv_settings()
    except Exception:
        pass
    success = clear_cache()
    if success:
        xbmcgui.Dialog().notification(
            "[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", "Cache cleared!",
            TMDbmovies_ICON, 3000, False)
    else:
        xbmcgui.Dialog().notification(
            "[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]",
            "Cache was already empty.",
            TMDbmovies_ICON, 3000, False)
    return success


def _widget_listing():
    """True daca listingul nu se construieste pentru fereastra de liste video (10025).

    Orice alt context (Home, hub AF3, fereastra de setari in timpul unui refresh
    de widgeturi) e tratat ca widget: fara resume point pe tag, ca Kodi sa nu
    deschida dialogul lui de resume.
    """
    try:
        return int(xbmcgui.getCurrentWindowId()) != 10025
    except Exception:
        return False


def set_resume_point(li, resume_seconds, total_seconds):
    """Cercul de resume: tag pe liste, doar proprietate pe widgeturi.

    Pe widgeturi tagul declanseaza dialogul NATIV al Kodi, care la pluginuri
    pierde itemul (PlayMedia(path,resume) il recreeaza din path) si cheama
    pluginul cu resume:false - deci alegerea "Resume" nu ajunge la noi.
    Fara tag, dialogul nativ nu mai apare si ramane un singur meniu, al nostru;
    AF3 deseneaza cercul din proprietatea WatchedProgress.
    """
    widget = _widget_listing()
    try:
        info_tag = li.getVideoInfoTag()
        try:
            if resume_seconds > 0 and total_seconds > 0:
                if not widget:
                    info_tag.setResumePoint(float(resume_seconds), float(total_seconds))
            elif not widget:
                info_tag.setResumePoint(0.0, 0.0)
        except Exception:
            pass
        if resume_seconds > 0 and total_seconds > 0:
            percent = int((float(resume_seconds) / float(total_seconds)) * 100)
            if 0 < percent < 100:
                li.setProperty('WatchedProgress', str(percent))
    except AttributeError:
        try:
            li.setProperty('resumetime', '0')
            li.setProperty('totaltime', '0')
        except Exception:
            pass
    except Exception:
        pass


# Downloads browser & manager.

def build_downloads_list(params):
    try:
        handle = int(sys.argv[1])
    except:
        handle = -1

    base_path = get_downloads_root()

    current_folder = params.get('folder')

    _split = get_download_split_roots()
    if _split and not current_folder:
        listing = []
        for _name, _root in (('Movies', _split[0]), ('TV Shows', _split[1])):
            _li = xbmcgui.ListItem(label=f"[COLOR yellow]{_name}[/COLOR]")
            _li.setArt({'icon': 'DefaultFolder.png'})
            try:
                _li.getVideoInfoTag().setTitle(_name)
            except:
                pass
            _url = f"{PLUGIN_URL}?mode=downloads_menu&folder={quote(_root)}"
            listing.append((_url, _li, True))
        xbmcplugin.addDirectoryItems(handle, listing, len(listing))
        xbmcplugin.setContent(handle, 'files')
        xbmcplugin.endOfDirectory(handle)
        try:
            from resources.lib.core import views
            views.apply_view('main', 'files')
        except:
            pass
        return

    path_to_list = unquote(current_folder) if current_folder else base_path

    if not path_to_list.endswith('/'):
        path_to_list += '/'

    if not xbmcvfs.exists(path_to_list):
        xbmcvfs.mkdirs(path_to_list)

    listing = []
    dirs, files = xbmcvfs.listdir(path_to_list)
    dirs.sort()
    files.sort()

    # --- FOLDERS (Keep Rename and Delete from you) ---
    for d in dirs:
        full_path = path_to_list + d + "/"
        li = xbmcgui.ListItem(label=f"[COLOR yellow]{d}[/COLOR]")
        li.setArt({'icon': 'DefaultFolder.png'})
        try:
            li.getVideoInfoTag().setTitle(d)
        except:
            pass
        
        # Meniu contextual personalizat DOAR pentru foldere
        cm = []
        del_url = f"RunPlugin({PLUGIN_URL}?mode=delete_download&path={quote(full_path)})"
        cm.append(('Delete Folder', del_url))
        
        ren_url = f"RunPlugin({PLUGIN_URL}?mode=rename_download&path={quote(full_path)})"
        cm.append(('Rename Folder', ren_url))
        
        li.addContextMenuItems(cm)
        
        url = f"{PLUGIN_URL}?mode=downloads_menu&folder={quote(full_path)}"
        listing.append((url, li, True))

    # --- FILES (Let Kodi handle context menu) ---
    for f in files:
        if f.lower().endswith(('.mkv', '.mp4', '.avi', '.ts', '.strm', '.mov')):
            full_path = path_to_list + f
            
            li = xbmcgui.ListItem(label=f"[COLOR cyan]{f}[/COLOR]")
            # Important: setInfo helps Kodi activate Resume options
            try:
                li.getVideoInfoTag().setTitle(f)
            except:
                pass
            li.setArt({'icon': 'DefaultVideo.png'})
            li.setProperty('IsPlayable', 'true')
            li.setPath(full_path)
            
            # No custom context menu: Kodi shows its standard one.
            
            listing.append((full_path, li, False))

    xbmcplugin.addDirectoryItems(handle, listing, len(listing))
    xbmcplugin.setContent(handle, 'files')
    xbmcplugin.endOfDirectory(handle)
    try:
        from resources.lib.core import views
        views.apply_view('main', 'files')
    except:
        pass
    

def delete_download_folder(params):
    path = unquote(params.get('path'))
    
    dialog = xbmcgui.Dialog()
    if not dialog.yesno("Delete Folder", f"Are you sure you want to delete the folder?\n[COLOR yellow]{path}[/COLOR]"):
        return

    try:
        # Empty the folder first (Kodi doesn't delete non-empty folders)
        dirs, files = xbmcvfs.listdir(path)
        for f in files:
            xbmcvfs.delete(path + f)
            
        if dirs:
            xbmcgui.Dialog().notification("Error", "The folder contains other folders.", xbmcgui.NOTIFICATION_ERROR)
            return

        if xbmcvfs.rmdir(path):
            xbmcgui.Dialog().notification("Success", "Folder deleted.", TMDbmovies_ICON, 3000, False)
            xbmc.executebuiltin("Container.Refresh")
        else:
            xbmcgui.Dialog().notification("Error", "Could not delete.", xbmcgui.NOTIFICATION_ERROR)
    except Exception as e:
        log(f"[DOWNLOADS] Delete Error: {e}", xbmc.LOGERROR)


def rename_download_folder(params):
    path = unquote(params.get('path'))
    
    clean_path = path.rstrip('/') 
    old_name = clean_path.split('/')[-1]
    parent_dir = clean_path.rsplit('/', 1)[0] + '/'
    
    dialog = xbmcgui.Dialog()
    new_name = dialog.input("Rename", defaultt=old_name)
    
    if not new_name or new_name == old_name:
        return

    new_path = parent_dir + new_name + "/"
    
    try:
        # Try the rename
        success = False
        if xbmcvfs.rename(clean_path, new_path[:-1]): success = True
        elif xbmcvfs.rename(path, new_path): success = True
        
        if success:
            xbmcgui.Dialog().notification("Success", "Renamed.", TMDbmovies_ICON, 3000, False)
            xbmc.executebuiltin("Container.Refresh")
        else:
            xbmcgui.Dialog().notification("Error", "Could not rename.", xbmcgui.NOTIFICATION_ERROR)
    except Exception as e:
        log(f"[DOWNLOADS] Rename Error: {e}", xbmc.LOGERROR)


# Auto-maintenance (clean settings on update).

def clean_settings():
    import xml.etree.ElementTree as ET
    from resources.lib.core.config import ADDON, ADDON_DATA_DIR
    
    addon_path = xbmcvfs.translatePath(ADDON.getAddonInfo('path'))
    default_xml = os.path.join(addon_path, 'resources', 'settings.xml')
    profile_xml = os.path.join(ADDON_DATA_DIR, 'settings.xml')
    
    if not os.path.exists(default_xml) or not os.path.exists(profile_xml):
        return False
        
    try:
        # 1. Read current official settings from addon
        tree_default = ET.parse(default_xml)
        root_default = tree_default.getroot()
        # Collect all valid IDs
        active_settings = [item.get('id') for item in root_default.iter('setting') if item.get('id')]
        
        # 2. Read settings from user profile
        tree_profile = ET.parse(profile_xml)
        root_profile = tree_profile.getroot()
        
        _PRESERVE_PREFIXES = ('trakt_', 'torrserver_')
        removed_count = 0
        # 3. Search for orphan/old settings and delete them
        for item in root_profile.findall('setting'):
            _id = item.get('id') or ''
            if _id in active_settings or _id == 'installed_version':
                continue
            if any(_id.startswith(p) for p in _PRESERVE_PREFIXES):
                continue
            root_profile.remove(item)
            removed_count += 1
                
        # 4. If we deleted something, save the clean file
        if removed_count > 0:
            tree_profile.write(profile_xml, encoding='utf-8', xml_declaration=True)
            log(f"[MAINTENANCE] Clean successful! Deleted {removed_count} old/invalid settings.")
            return True
            
    except Exception as e:
        log(f"[MAINTENANCE] Error cleaning settings: {e}", xbmc.LOGERROR)
        
    return False


def _parse_version_tuple(v):
    try:
        _parts = []
        for _x in str(v or '').strip().split('.'):
            _num = ''
            for _ch in _x:
                if _ch.isdigit():
                    _num += _ch
                else:
                    break
            _parts.append(int(_num) if _num else 0)
        return tuple(_parts) if _parts else None
    except Exception:
        return None


def check_addon_update():
    """
    Checks if the addon has been updated. If so, runs maintenance.
    Called automatically on Kodi startup (from service.py).
    """
    from resources.lib.core.config import ADDON

    current_version = ADDON.getAddonInfo('version')
    saved_version = ADDON.getSetting('installed_version')

    if saved_version == current_version:
        return False

    _saved_t = _parse_version_tuple(saved_version)
    _cur_t = _parse_version_tuple(current_version)
    if saved_version and _saved_t is not None and _cur_t is not None and _saved_t > _cur_t:
        log(f"[MAINTENANCE] Downgrade detected: from v{saved_version} to v{current_version}. Saving version without cache wipe.")
        ADDON.setSetting('installed_version', current_version)
        try:
            from resources.lib.core.cache import clear_all_fast_cache
            clear_all_fast_cache()
        except Exception:
            pass
        return False

    log(f"[MAINTENANCE] Update detected: from v{saved_version} to v{current_version}. Running auto-cleanup...")

    clean_settings()

    from resources.lib.core.utils import clear_cache
    clear_cache()

    ADDON.setSetting('installed_version', current_version)
    log("[MAINTENANCE] Update and cleanup process completed successfully!")
    return True
    return False


# Support & troubleshooting.

LOG_PASTE_URL = 'https://paste.kodi.tv/'
LOG_QR_BASE = 'kodi_log_qr'


def _clean_log_qr_files(keep=None):
    """Keeps a single QR picture for the log upload: every older one is deleted,
    so the addon data folder does not fill up with pictures over time."""
    removed = 0
    try:
        ensure_addon_dir()
        stale = glob.glob(os.path.join(ADDON_DATA_DIR, LOG_QR_BASE + '_*.png'))
        stale += glob.glob(os.path.join(ADDON_DATA_DIR, LOG_QR_BASE + '.png'))
        keep_norm = os.path.normcase(keep) if keep else None
        for old in stale:
            if keep_norm and os.path.normcase(old) == keep_norm:
                continue
            try:
                if xbmcvfs.delete(old):
                    removed += 1
            except Exception:
                pass
        if removed:
            log(f"[UTILS] Log QR cleanup: removed {removed} old picture(s).")
    except Exception as e:
        log(f"[UTILS] Log QR cleanup error: {e}", xbmc.LOGWARNING)
    return removed


def _show_log_upload_result(link, log_filename, trimmed=False, code=''):
    """Shows the paste link together with a scannable QR code."""
    qr_path = make_qr(link, LOG_QR_BASE + '.png')
    # Un singur QR ramane pe disc: cel curent; restul se sterg.
    _clean_log_qr_files(keep=qr_path)

    lines = [
        '[B][COLOR FF6AFB92]%s uploaded[/COLOR][/B]' % log_filename,
        '',
        'Link:',
        '[B][COLOR FFFFD700]%s[/COLOR][/B]' % link,
    ]
    if trimmed:
        lines += ['', '[COLOR 99FFFFFF](last ~350KB kept, paste limit)[/COLOR]']
    content = '\n'.join(lines)

    try:
        from resources.lib.core.auth_dialog import QRProgressDialog, run_modal_main_thread
        pdialog = QRProgressDialog(
            'log_upload_qr.xml', ADDON_PATH, 'Default', '1080i',
            heading='[B][COLOR FF6AFB92]Upload Successful[/COLOR][/B]',
            qr_image=qr_path or '',
            icon='',
            addon_icon=TMDbmovies_ICON,
            content=content,
            code=code,
            percent=0,
        )
        run_modal_main_thread(pdialog)
    except Exception as e:
        log(f"[UTILS] Log QR window error: {e}", xbmc.LOGERROR)
        xbmcgui.Dialog().ok("Upload Successful", content)


def upload_logfile():
    """Uploads kodi.log to paste.kodi.tv and shows the link with a QR code."""
    import requests
    dialog = xbmcgui.Dialog()

    log_idx = dialog.select("Select log file", ["[B][COLOR FF6AFB92]kodi.log[/COLOR][/B] - active log", "[B][COLOR FFFF4444]kodi.old.log[/COLOR][/B] - old log"])
    if log_idx is None or log_idx < 0:
        return

    log_filename = 'kodi.log' if log_idx == 0 else 'kodi.old.log'
    log_file = xbmcvfs.translatePath(f'special://logpath/{log_filename}')
    url = LOG_PASTE_URL

    if not xbmcvfs.exists(log_file):
        dialog.ok("Error", f"File {log_filename} not found.")
        return

    # Redus la 2 randuri
    if not dialog.yesno("Upload Kodi Log", f"Do you want to upload {log_filename} to paste.kodi.tv?\nUseful for error reporting."):
        return

    xbmc.executebuiltin('ActivateWindow(busydialognocancel)')
    try:
        f = xbmcvfs.File(log_file, 'r')
        text = f.read()
        f.close()
        
        if isinstance(text, str):
            text = text.encode('utf-8', errors='ignore')

        trimmed = False
        if len(text) > 350000:
            cut = text[-350000:].find(b'\n')
            text = text[-350000 + cut + 1:] if cut > 0 else text[-350000:]
            trimmed = True

        response = requests.post(f"{url}documents", data=text, timeout=20.0)
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')

        if response.status_code != 200:
            body = (response.text or '')[:200]
            dialog.ok("Error", f"Upload failed: server returned HTTP {response.status_code}.\n{body}")
            return

        try:
            data = response.json()
        except Exception:
            body = (response.text or '')[:200]
            dialog.ok("Error", f"Upload failed: server response was not JSON.\n{body}")
            return

        if 'key' in data:
            _show_log_upload_result(f"{url}{data['key']}", log_filename, trimmed, code=data['key'])
        else:
            dialog.ok("Error", "Upload failed. Check the Kodi log.")
            
    except Exception as e:
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')
        log(f"[UTILS] Upload Log Error: {e}", xbmc.LOGERROR)
        dialog.ok("Error", f"Load error: {str(e)}")


_LOG_ERROR_RE = re.compile(r' (ERROR|error)(?: <[^>]*>)?: ')
_LOG_WARNING_RE = re.compile(r' (WARNING|warning)(?: <[^>]*>): ')

def _style_kodi_log(text):
    out = []
    for line in text.splitlines():
        stripped = line.lstrip(' ')
        if stripped is not line and len(stripped) != len(line):
            stripped = '\u00a0' * (len(line) - len(stripped)) + stripped
        if _LOG_ERROR_RE.search(stripped):
            stripped = _LOG_ERROR_RE.sub(lambda m: '[COLOR red]%s[/COLOR]' % m.group(0), stripped)
        elif _LOG_WARNING_RE.search(stripped):
            stripped = _LOG_WARNING_RE.sub(lambda m: '[COLOR gold]%s[/COLOR]' % m.group(0), stripped)
        out.append(stripped)
    return '\n'.join(out)

def view_kodi_log():
    
    dialog = xbmcgui.Dialog()
    
    # 1. Alegerea fisierului de log
    log_idx = dialog.select("Select log file", ["[B][COLOR FF6AFB92]kodi.log[/COLOR][/B] - active log", "[B][COLOR FFFF4444]kodi.old.log[/COLOR][/B] - old log"])
    if log_idx is None or log_idx < 0:
        return # Utilizatorul a anulat

    # Stabilim numele fisierului pe baza selectiei
    log_filename = 'kodi.log' if log_idx == 0 else 'kodi.old.log'
    log_file = xbmcvfs.translatePath(f'special://logpath/{log_filename}')
    
    if not xbmcvfs.exists(log_file):
        dialog.ok("Error", f"File {log_filename} not found.")
        return

    # 2. Alegerea ordinii de afisare
    order_idx = dialog.select(f"Display order ({log_filename})", ["[B][COLOR FF87CEEB]Ascending[/COLOR][/B] - oldest first", "[B][COLOR FFFFD700]Descending[/COLOR][/B] - newest first"])
    if order_idx is None or order_idx < 0:
        return # Utilizatorul a anulat

    err_idx = dialog.select("Show errors only?", ["[B][COLOR FFFF4444]Yes[/COLOR][/B] - errors only", "[B][COLOR FF6AFB92]No[/COLOR][/B] - full log"])
    if err_idx is None or err_idx < 0:
        return
    errors_only = (err_idx == 0)
    last_200 = False
    if not errors_only:
        scope_idx = dialog.select("How much of the log to show?", ["[B][COLOR FF87CEEB]Full log[/COLOR][/B] - entire file", "[B][COLOR FFFFD700]Last 200 lines[/COLOR][/B] - newest entries"])
        if scope_idx is None or scope_idx < 0:
            return
        last_200 = (scope_idx == 1)
    try:
        f = xbmcvfs.File(log_file, 'r')
        raw = f.read()
        f.close()
    except Exception as e:
        xbmc.log(f"[UTILS] View Log Error: {e}", xbmc.LOGERROR)
        dialog.ok("Error", f"Could not read {log_filename}.")
        return

    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='ignore')

    lines = raw.splitlines()
    if errors_only:
        lines = [l for l in lines if _LOG_ERROR_RE.search(l)]
        if not lines:
            dialog.ok(log_filename, "No errors found.")
            return
    elif last_200 and len(lines) > 200:
        lines = lines[-200:]
    file_color = 'FF6AFB92' if log_idx == 0 else 'FFFF4444'
    heading = f"[B][COLOR {file_color}]{log_filename}[/COLOR][/B] - {'newest first' if order_idx == 1 else 'oldest first'}"
    if errors_only:
        heading += " - errors only"
    elif last_200:
        heading += " - last 200 lines"
    if order_idx == 1:
        lines.reverse()

    dialog.textviewer(heading, _style_kodi_log('\n'.join(lines)))


INVOKER_SETTING = 'reuse_language_invoker'
INVOKER_ADDONS = ('plugin.video.tmdbmovies', 'tmdbm.trailers')
INVOKER_SHORT = {'plugin.video.tmdbmovies': 'Movies', 'tmdbm.trailers': 'Trailers'}

def _invoker_xml_path(addon_id):
    return xbmcvfs.translatePath('special://home/addons/%s/addon.xml' % addon_id)

def get_invoker_setting():
    try:
        return (ADDON.getSetting(INVOKER_SETTING) or 'true').strip().lower()
    except:
        return 'true'

def read_invoker_xml(addon_id):
    try:
        import xml.etree.ElementTree as ET
        path = _invoker_xml_path(addon_id)
        if not xbmcvfs.exists(path):
            return None
        tree = ET.parse(path)
        item = next(tree.getroot().iter('reuselanguageinvoker'), None)
        if item is not None and item.text:
            return item.text.strip()
        return None
    except Exception as e:
        xbmc.log(f"[UTILS] Invoker XML read error ({addon_id}): {e}", xbmc.LOGERROR)
        return None

def apply_invoker_to_xml(addon_id, value):
    try:
        import xml.etree.ElementTree as ET
        path = _invoker_xml_path(addon_id)
        if not xbmcvfs.exists(path):
            return None
        tree = ET.parse(path)
        item = next(tree.getroot().iter('reuselanguageinvoker'), None)
        if item is None:
            return False
        item.text = value
        tree.write(path, encoding='utf-8', xml_declaration=True)
        return True
    except Exception as e:
        xbmc.log(f"[UTILS] Invoker XML write error ({addon_id}): {e}", xbmc.LOGERROR)
        return False

def check_language_invoker_mismatch():
    """Rescrie addon.xml dupa update, fara sa intrebe nimic.

    Kodi inlocuieste addon.xml la fiecare update, deci valoarea aleasa de
    utilizator (reuse_language_invoker din settings.xml) se pierde din fisier.
    O rescriem aici silentios, ca setarea sa nu mai trebuiasca pusa din nou
    dupa fiecare update. Sesiunea curenta ruleaza cu ce a incarcat Kodi la
    pornire; valoarea din settings.xml se aplica la urmatorul start Kodi.
    """
    try:
        setting = get_invoker_setting()
        fixed = []
        for addon_id in INVOKER_ADDONS:
            current = read_invoker_xml(addon_id)
            if current is None or current == setting:
                continue
            if apply_invoker_to_xml(addon_id, setting):
                fixed.append('%s %s->%s' % (addon_id, current, setting))
        if fixed:
            xbmc.log('[UTILS] Invoker addon.xml rewritten from settings (%s). No prompt; applies at next Kodi start.'
                     % ', '.join(fixed), xbmc.LOGINFO)
    except:
        pass

def toggle_language_invoker():
    try:
        xbmc.executebuiltin('Dialog.Close(all,true)')
        xbmc.sleep(500)
    except: pass
    dialog = xbmcgui.Dialog()
    try:
        current = get_invoker_setting()
        new_value = 'false' if current == 'true' else 'true'
        if not dialog.yesno("Reuse Language Invoker", "Current: " + ('[B][COLOR FF6AFB92]TRUE[/COLOR][/B]' if current == 'true' else '[B][COLOR FFF535AA]FALSE[/COLOR][/B]') + ". Switch to " + ('[B][COLOR FF6AFB92]TRUE[/COLOR][/B]' if new_value == 'true' else '[B][COLOR FFF535AA]FALSE[/COLOR][/B]') + "?"):
            return
        ADDON.setSetting(INVOKER_SETTING, new_value)
        applied = []
        missing = []
        for addon_id in INVOKER_ADDONS:
            if not xbmcvfs.exists(_invoker_xml_path(addon_id)):
                if addon_id != 'plugin.video.tmdbmovies':
                    missing.append(INVOKER_SHORT.get(addon_id, addon_id))
                continue
            if apply_invoker_to_xml(addon_id, new_value):
                applied.append(INVOKER_SHORT.get(addon_id, addon_id))
        if 'Movies' not in applied:
            dialog.ok("Error", "Could not write addon.xml.")
            return
        _inv_colored = '[B][COLOR FF6AFB92]TRUE[/COLOR][/B]' if new_value == 'true' else '[B][COLOR FFF535AA]FALSE[/COLOR][/B]'
        _movies_colored = '[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/COLOR][/B]'
        _trailers_colored = '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/COLOR][/B]'
        if 'Trailers' in applied:
            _scope = _movies_colored + ' + ' + _trailers_colored
        else:
            _scope = _movies_colored + ' only'
            if missing:
                _scope += ' (' + ', '.join(missing) + ' not installed)'
        dialog.ok("Reuse Language Invoker", "Set to " + _inv_colored + " (" + _scope + ")" + chr(10) + "Reload profile to apply.")
        try:
            xbmc.executebuiltin('LoadProfile(%s)' % xbmc.getInfoLabel('System.ProfileName'))
        except: pass
    except Exception as e:
        xbmc.log(f"[UTILS] Invoker toggle error: {e}", xbmc.LOGERROR)
    

DONATE_URL = 'https://ko-fi.com/angelitto'


def show_donate_link():
    qr_path = os.path.join(ADDON_PATH, 'resources', 'media', 'donate_qr.png')
    if not xbmcvfs.exists(qr_path):
        # Comprimat la exact 3 randuri - GARANTAT fara scroll!
        text = (
            "Enjoying the addon?\n"
            "Support its development and buy me a coffee!\n"
            f"Link: [B][COLOR FF6AFB92]{DONATE_URL}[/COLOR][/B]\n"
            "Thank you for your support!"
        )
        xbmcgui.Dialog().ok("Support the Project", text)
        return

    from resources.lib.core.auth_dialog import QRProgressDialog, run_modal_main_thread
    msg = (
        "Enjoying the addon?\n"
        "Support its development\n"
        "and buy me a coffee!\n"
        f"Link: [B][COLOR FF6AFB92]{DONATE_URL}[/COLOR][/B]\n"
        "Thank you for your support!"
    )
    pdialog = QRProgressDialog(
        'auth_qr.xml', ADDON_PATH, 'Default', '1080i',
        heading='[B][COLOR FF6AFB92]Support the Project[/COLOR][/B]',
        qr_image=qr_path,
        icon=os.path.join(ADDON_PATH, 'resources', 'media', 'favorites.png'),
        addon_icon=TMDbmovies_ICON,
        content=msg,
    )
    run_modal_main_thread(pdialog)


def perform_trakt_backup(manual=False):
    """Saves Trakt history (Movies + Episodes) from SQL to a local JSON file."""
    import time
    import datetime
    from resources.lib.core.utils import write_json, read_json, log
    from resources.lib.providers import trakt_sync

    try:
        # Check settings if running in automatic mode (background)
        if not manual:
            try: auto_enabled = ADDON.getSetting('trakt_auto_backup') == 'true'
            except: auto_enabled = False
            
            if not auto_enabled:
                return

            try: freq = ADDON.getSetting('trakt_backup_frequency') # 0=Weekly, 1=Monthly
            except: freq = '0'
            
            last_backup_file = os.path.join(ADDON_DATA_DIR, 'last_backup_time.json')
            last_time_data = read_json(last_backup_file) or {}
            last_run_raw = last_time_data.get('last_run', 0)
            # Parse string (DD-MM-YYYY HH:MM) or float (old format) to timestamp
            if isinstance(last_run_raw, str):
                try:
                    last_backup = time.mktime(time.strptime(last_run_raw, '%d-%m-%Y %H:%M'))
                except Exception:
                    last_backup = 0
            else:
                last_backup = float(last_run_raw)
            
            days_passed = (time.time() - last_backup) / 86400
            
            if freq == '0' and days_passed < 7:
                return # Hasn't been a week
            elif freq == '1' and days_passed < 30:
                return # Hasn't been a month

        # 1. Create folder if it doesn't exist
        backup_dir = os.path.join(ADDON_DATA_DIR, 'Trakt_History')
        if not xbmcvfs.exists(backup_dir):
            xbmcvfs.mkdirs(backup_dir)

        # 2. Extract data from local SQLite database
        backup_data = {'movies': [], 'episodes': []}
        conn = trakt_sync.get_connection()
        c = conn.cursor()

        try:
            c.execute("SELECT tmdb_id, title, year, last_watched_at FROM trakt_watched_movies")
            for row in c.fetchall():
                backup_data['movies'].append(dict(row))
        except: pass

        try:
            c.execute("SELECT tmdb_id, title, season, episode, last_watched_at FROM trakt_watched_episodes")
            for row in c.fetchall():
                backup_data['episodes'].append(dict(row))
        except: pass
        
        conn.close()

        if not backup_data['movies'] and not backup_data['episodes']:
            if manual:
                xbmcgui.Dialog().notification("[B][COLOR pink]Backup[/COLOR][/B]", "No history to save!", xbmcgui.NOTIFICATION_WARNING)
            return

        # 3. Generate file name based on current date
        date_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M")
        filename = f"Trakt_History_{date_str}.json"
        filepath = os.path.join(backup_dir, filename)

        # 4. Save file
        if write_json(filepath, backup_data):
            log(f"[BACKUP] Complete save in: {filepath}")
            
            # Update last backup time
            if not manual:
                last_backup_file = os.path.join(ADDON_DATA_DIR, 'last_backup_time.json')
                write_json(last_backup_file, {'last_run': time.strftime('%d-%m-%Y %H:%M')})

            if manual:
                msg = f"History saved successfully!\nSaved [B][COLOR FF00FA9A]{len(backup_data['movies'])} movies[/COLOR][/B] and [B][COLOR FF00FA9A]{len(backup_data['episodes'])} episodes[/COLOR][/B] at:\n[B][COLOR yellow]Trakt_History/{filename}[/COLOR][/B]"
                xbmcgui.Dialog().ok("Backup Trakt Complet", msg)

    except Exception as e:
        log(f"[BACKUP] Error saving history: {e}", xbmc.LOGERROR)
        if manual:
            xbmcgui.Dialog().notification("Error", "Error creating backup.", xbmcgui.NOTIFICATION_ERROR)


def perform_mdblist_backup(manual=False):
    """Saves MDBList history (Movies + Episodes) from SQL to a local JSON file."""
    import time
    import datetime
    from resources.lib.core.utils import write_json, read_json, log
    from resources.lib.providers import mdblist_sync

    try:
        # Check settings if running in automatic mode (background)
        if not manual:
            try: auto_enabled = ADDON.getSetting('mdblist_auto_backup') == 'true'
            except: auto_enabled = False
            
            if not auto_enabled:
                return

            try: freq = ADDON.getSetting('mdblist_backup_frequency') # 0=Weekly, 1=Monthly
            except: freq = '0'
            
            last_backup_file = os.path.join(ADDON_DATA_DIR, 'last_mdblist_backup_time.json')
            last_time_data = read_json(last_backup_file) or {}
            last_run_raw = last_time_data.get('last_run', 0)
            # Parse string (DD-MM-YYYY HH:MM) or float (old format) to timestamp
            if isinstance(last_run_raw, str):
                try:
                    last_backup = time.mktime(time.strptime(last_run_raw, '%d-%m-%Y %H:%M'))
                except Exception:
                    last_backup = 0
            else:
                last_backup = float(last_run_raw)
            
            days_passed = (time.time() - last_backup) / 86400
            
            if freq == '0' and days_passed < 7:
                return # Hasn't been a week
            elif freq == '1' and days_passed < 30:
                return # Hasn't been a month

        # 1. Create folder if it doesn't exist
        backup_dir = os.path.join(ADDON_DATA_DIR, 'MDBList_History')
        if not xbmcvfs.exists(backup_dir):
            xbmcvfs.mkdirs(backup_dir)

        # 2. Extract data from local SQLite database
        backup_data = {'movies': [], 'episodes': []}
        conn = mdblist_sync.get_connection()
        c = conn.cursor()

        try:
            c.execute("SELECT tmdb_id, title, year, last_watched_at FROM mdblist_watched_movies")
            for row in c.fetchall():
                backup_data['movies'].append(dict(row))
        except: pass

        try:
            c.execute("SELECT tmdb_id, title, season, episode, last_watched_at FROM mdblist_watched_episodes")
            for row in c.fetchall():
                backup_data['episodes'].append(dict(row))
        except: pass
        
        conn.close()

        if not backup_data['movies'] and not backup_data['episodes']:
            if manual:
                xbmcgui.Dialog().notification("[B][COLOR lightskyblue]Backup[/COLOR][/B]", "No history to save!", xbmcgui.NOTIFICATION_WARNING)
            return

        # 3. Generate file name based on current date
        date_str = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M")
        filename = f"MDBList_History_{date_str}.json"
        filepath = os.path.join(backup_dir, filename)

        # 4. Save file
        if write_json(filepath, backup_data):
            log(f"[BACKUP] Complete save in: {filepath}")
            
            # Update last backup time
            if not manual:
                last_backup_file = os.path.join(ADDON_DATA_DIR, 'last_mdblist_backup_time.json')
                write_json(last_backup_file, {'last_run': time.strftime('%d-%m-%Y %H:%M')})

            if manual:
                msg = f"History saved successfully!\nSaved [B][COLOR FF00FA9A]{len(backup_data['movies'])} movies[/COLOR][/B] and [B][COLOR FF00FA9A]{len(backup_data['episodes'])} episodes[/COLOR][/B] at:\n[B][COLOR yellow]MDBList_History/{filename}[/COLOR][/B]"
                xbmcgui.Dialog().ok("Backup MDBList Complet", msg)

    except Exception as e:
        log(f"[BACKUP] Error saving MDBList history: {e}", xbmc.LOGERROR)
        if manual:
            xbmcgui.Dialog().notification("Error", "Error creating backup.", xbmcgui.NOTIFICATION_ERROR)


def sleep_abortable(seconds):
    """Asteapta in felii de 1s, oprindu-se imediat daca Kodi se inchide.
    plafon 60s; intoarce False daca s-a cerut shutdown."""
    try:
        left = max(0.0, min(float(seconds or 0), 60.0))
    except Exception:
        return False
    from resources.lib.core import config as _cfg
    while left > 0:
        try:
            if _cfg.kodi_abort_requested():
                return False
        except Exception:
            pass
        step = min(1.0, left)
        time.sleep(step)
        left -= step
    try:
        return not _cfg.kodi_abort_requested()
    except Exception:
        return True


def make_qr(url, filename='auth_qr.png'):
    if not url:
        return None
    try:
        from resources.lib.externals import segno
        ensure_addon_dir()
        base, dot, ext = filename.rpartition('.')
        if not dot:
            ext, base = 'png', filename
        unique = f'{base}_{int(time.time() * 1000)}.{ext}'
        dest = os.path.join(ADDON_DATA_DIR, unique)
        # Curatam fisierele QR vechi (acelasi base) ca sa nu se acumuleze
        for old in glob.glob(os.path.join(ADDON_DATA_DIR, f'{base}_[0-9]*.{ext}')):
            try: xbmcvfs.delete(old)
            except: pass
        qrcode = segno.make(url, micro=False)
        qrcode.save(dest, scale=20)
        return dest
    except Exception as e:
        log(f"[UTILS] make_qr error: {e}", xbmc.LOGERROR)
        return None


NEXT_PAGE_ICON_PATH = os.path.join(ADDON_PATH, 'resources', 'media', 'item_next.png')


def next_page_art():
    return {'icon': NEXT_PAGE_ICON_PATH, 'thumb': NEXT_PAGE_ICON_PATH, 'poster': NEXT_PAGE_ICON_PATH}


def next_page_plot(page=None):
    try:
        return f"[B][COLOR orange]Next Page ({int(page)}) >>[/COLOR][/B]"
    except Exception:
        return "[B][COLOR orange]Next Page >>[/COLOR][/B]"


def next_page_label(page=None):
    return next_page_plot(page)


def style_page_nav_item(li, page=None):
    try:
        li.setArt(next_page_art())
    except Exception:
        pass
    try:
        tag = li.getVideoInfoTag()
        tag.setMediaType('video')
        tag.setPlot(next_page_plot(page))
    except Exception:
        pass
    return li


