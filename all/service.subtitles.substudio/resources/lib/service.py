# -*- coding: utf-8 -*-
import os, sys, re, json, time, unicodedata, hashlib, xbmc, xbmcaddon, xbmcgui, xbmcplugin, xbmcvfs, requests, threading
from urllib.parse import unquote, urlencode, parse_qsl

__addon__ = xbmcaddon.Addon()
__id__    = __addon__.getAddonInfo('id')

# ── FUNCTIONS FOR LOG CONTROL FROM SETTINGS ────────────────
RACE_STATE = {"finished": False}

_SECRET_URL_RE = re.compile(r'//[^/\s]+@')
_SECRET_QUERY_RE = re.compile(
    r'(?i)([?&](?:token|key|api[_-]?key|password|pass|sig|signature|auth|expires|hdnts)=)[^&\s]+')


def _mask_secrets(msg):
    text = msg.decode('utf-8', 'ignore') if isinstance(msg, bytes) else str(msg)
    text = _SECRET_URL_RE.sub('//***:***@', text)
    return _SECRET_QUERY_RE.sub(r'\1***', text)

def _log_debug(msg):
    if RACE_STATE["finished"]: return
    try:
        if __addon__.getSettingBool('debug_logging'):
            xbmc.log(f"SUBSTUDIO: {_mask_secrets(msg)}", xbmc.LOGINFO)
    except Exception:
        pass

def _log_warn(msg):
    if RACE_STATE["finished"]: return
    try:
        if __addon__.getSettingBool('debug_logging'):
            xbmc.log(f"SUBSTUDIO: {_mask_secrets(msg)}", xbmc.LOGWARNING)
    except Exception:
        pass

def _log_error(msg):
    if RACE_STATE["finished"]: return
    try:
        xbmc.log(f"SUBSTUDIO ERROR: {_mask_secrets(msg)}", xbmc.LOGERROR)
    except Exception:
        pass
# ─────────────────────────────────────────────────────────────────

ADDON_NAME = '[B][COLOR FFB048B5]Sub[/COLOR][COLOR FF00BFFF]Studio[/COLOR][/B]'
ADDON_ICON = os.path.join(__addon__.getAddonInfo('path'), 'icon.png')

# Live embedded subtitle: the active SRT is rewritten and setSubtitles() is
# called at most this often (first time immediately, then every few seconds or
# when enough new cues arrived; the final file is always published when the
# worker ends). Kodi recreates the subtitle renderer on every reload, and
# reloading every second for a whole film grew the Kodi process by GBs.
LIVE_SUBTITLE_RELOAD_SECONDS = 8.0
LIVE_SUBTITLE_RELOAD_MIN_SECONDS = 2.0
LIVE_SUBTITLE_RELOAD_BLOCKS = 60
# A cue that is about to be shown is published right away (when it is within
# this many ms of the playback position and at least DUE_MIN_SECONDS passed
# since the last reload), so the batching never delays lines on screen.
LIVE_SUBTITLE_DUE_MIN_SECONDS = 1.5
LIVE_SUBTITLE_DUE_AHEAD_MS = 1500.0


def _live_next_unpublished_start(follower, published_keys):
    """Earliest start (ms) of a read cue that is not in the active SRT yet."""
    table = (getattr(follower, 'blocks', None) or {}).get(getattr(follower, 'track_num', None)) or {}
    next_start = None
    for key, item in table.items():
        if key in published_keys:
            continue
        start = item.get('start') if isinstance(item, dict) else None
        if start is None:
            continue
        if next_start is None or start < next_start:
            next_start = start
    return next_start

lib_path = xbmcvfs.translatePath(
    os.path.join(__addon__.getAddonInfo('path'), 'resources', 'lib'))
if lib_path not in sys.path:
    sys.path.insert(0, lib_path)

gemini = None; google_free = None; loader = None
try: import gemini
except Exception: pass
try: import google_free
except Exception: pass
try: import loader
except Exception: pass

try: import utils
except Exception: pass

mkv_remote = None
try: import mkv_remote
except Exception: pass

mkv_live = None
try: import mkv_live
except Exception: pass

subtitle_sync = None
try: import subtitle_sync
except Exception: pass

sdh_filter = None
try: import sdh_filter
except Exception: pass

try:
    from utils import repair_mojibake
except Exception:
    def repair_mojibake(text):
        return text.lstrip('\ufeff') if isinstance(text, str) else text

# ── HANDLE — protected against RunScript ───────────────────────────
try:
    HANDLE = int(sys.argv[1]) if len(sys.argv) > 1 else 0
except (ValueError, IndexError):
    HANDLE = 0

LANGS =["ro","en","es","fr","de","it","hu","pt","ru","tr",
         "bg","el","pl","cs","nl","id","ar"]

LANG_MAP = {
    'ro':'Romanian','en':'English','es':'Spanish','fr':'French',
    'de':'German','it':'Italian','hu':'Hungarian','pt':'Portuguese',
    'ru':'Russian','tr':'Turkish','bg':'Bulgarian','el':'Greek',
    'pl':'Polish','cs':'Czech','nl':'Dutch','ar':'Arabic',
    'zh':'Chinese','ja':'Japanese','ko':'Korean','sv':'Swedish',
    'da':'Danish','fi':'Finnish','no':'Norwegian','hr':'Croatian',
    'sr':'Serbian','sk':'Slovak','sl':'Slovenian','uk':'Ukrainian',
    'he':'Hebrew','th':'Thai','vi':'Vietnamese','id':'Indonesian',
    'ms':'Malay','hi':'Hindi','fa':'Persian','ca':'Catalan',
    'eu':'Basque','gl':'Galician','et':'Estonian','lv':'Latvian',
    'lt':'Lithuanian','mk':'Macedonian','sq':'Albanian',
    'bs':'Bosnian','is':'Icelandic','mt':'Maltese','cy':'Welsh',
    'ga':'Irish','ka':'Georgian','af':'Afrikaans','sw':'Swahili',
    'ta':'Tamil','te':'Telugu','ur':'Urdu','bn':'Bengali',
    'ml':'Malayalam','kn':'Kannada','si':'Sinhala','my':'Burmese',
    'km':'Khmer','lo':'Lao','mn':'Mongolian','ne':'Nepali',
    'am':'Amharic','zu':'Zulu','tl':'Filipino',
    'rum':'Romanian','eng':'English','spa':'Spanish','fre':'French',
    'ger':'German','ita':'Italian','hun':'Hungarian','por':'Portuguese',
    'rus':'Russian','tur':'Turkish','bul':'Bulgarian','gre':'Greek',
    'pol':'Polish','cze':'Czech','dut':'Dutch','ara':'Arabic',
    'chi':'Chinese','jpn':'Japanese','kor':'Korean','swe':'Swedish',
    'dan':'Danish','fin':'Finnish','nor':'Norwegian','hrv':'Croatian',
    'srp':'Serbian','slv':'Slovenian','slo':'Slovak','ukr':'Ukrainian',
    'heb':'Hebrew','tha':'Thai','vie':'Vietnamese','per':'Persian',
    'cat':'Catalan','baq':'Basque','glg':'Galician','est':'Estonian',
    'lav':'Latvian','lit':'Lithuanian','mac':'Macedonian',
    'alb':'Albanian','bos':'Bosnian','ice':'Icelandic',
    'ind':'Indonesian','may':'Malay','hin':'Hindi',
    'pb':'Portuguese-BR','pob':'Portuguese-BR',
    'spa_la':'Spanish-LatAm','zht':'Chinese-Trad',
    'zhe':'Chinese-Simp',
}

NORM = {
    'eng':'en','spa':'es','fre':'fr','fra':'fr','ger':'de','ita':'it',
    'dut':'nl','rum':'ro','ron':'ro','ro':'ro',
    'gre':'el','ell':'el','cze':'cs','pol':'pl',
    'hun':'hu','tur':'tr','bul':'bg','rus':'ru','por':'pt',
    'spa_la':'es','pb':'pt','pob':'pt','cat':'ca',
    'hrv':'hr','srp':'sr','slv':'sl','slo':'sk','ukr':'uk',
    'ara':'ar','heb':'he','tha':'th','vie':'vi',
    'jpn':'ja','kor':'ko','chi':'zh','swe':'sv',
    'dan':'da','fin':'fi','nor':'no','ind':'id',
    'may':'ms','hin':'hi','per':'fa','alb':'sq',
    'bos':'bs','ice':'is','mac':'mk','baq':'eu',
    'glg':'gl','est':'et','lav':'lv','lit':'lt',
}

# ── Special OS REST mapping ────────────────────────────────────────
ISO_MAP_OS = {
    "ro": "rum", "en": "eng", "es": "spa", "fr": "fre", "de": "ger",
    "it": "ita", "hu": "hun", "pt": "por", "ru": "rus", "tr": "tur",
    "bg": "bul", "el": "ell", "pl": "pol", "cs": "cze", "nl": "dut",
    "ar": "ara", "zh": "chi", "ja": "jpn", "ko": "kor", "sv": "swe",
    "da": "dan", "fi": "fin", "no": "nor", "hr": "hrv", "sr": "srp",
    "sk": "slo", "sl": "slv", "uk": "ukr", "he": "heb", "th": "tha",
    "vi": "vie", "id": "ind", "ms": "may", "hi": "hin", "fa": "per",
    "ca": "cat", "eu": "baq", "gl": "glg", "et": "est", "lv": "lav",
    "lt": "lit", "mk": "mac", "sq": "alb", "bs": "bos", "is": "ice"
}

# ════════════════════════════════════════════════════════════════════
#  OPENSUBTITLES & TMDB CONFIGURATIONS
# ════════════════════════════════════════════════════════════════════
TMDB_API_KEY = "8ad3c21a92a64da832c559d58cc63ab4"
BASE_URL_TMDB = "https://api.themoviedb.org/3"

HEADERS = {
    'User-Agent': 'Dalvik/2.1.0 (Linux; U; Android 10; SM-G975F Build/QP1A.190711.020)',
    'Accept': 'application/json, text/plain, */*',
    'Connection': 'keep-alive'
}

RACE_TIMEOUT = 10.0

def get_imdb_id_from_title(title, is_tv=False, kodi_year=None):
    try:
        clean_name = re.sub(r'\s+S\d+E\d+.*|\s+Season.*', '', title, flags=re.IGNORECASE).strip()
        year_match = re.search(r'[\(\.\s](\d{4})[\)\.\s]?', clean_name)
        extracted_year = year_match.group(1) if year_match else None

        if extracted_year:
            clean_name = clean_name[:year_match.start()].strip(' .-_()')

        year = kodi_year if (kodi_year and str(kodi_year).isdigit() and int(kodi_year) > 1900) else extracted_year

        country_hint = None
        country_match = re.search(r'\b(AU|UK|US)\b', title, re.IGNORECASE)
        if country_match:
            country_hint = country_match.group(1).upper()
            clean_name = re.sub(r'\s+(AU|UK|US)$', '', clean_name, flags=re.IGNORECASE).strip()

        if not clean_name:
            return None

        media_type = "tv" if is_tv else "movie"
        search_url = f"{BASE_URL_TMDB}/search/{media_type}"

        def perform_tmdb_search(search_year):
            params = {"api_key": TMDB_API_KEY, "query": clean_name}
            if search_year:
                if is_tv: params["first_air_date_year"] = search_year
                else: params["primary_release_year"] = search_year
            try:
                r = requests.get(search_url, params=params, timeout=RACE_TIMEOUT).json()
                return r.get('results', [])
            except:
                return []

        results = perform_tmdb_search(year)

        if not results and year:
            _log_debug(f"Did not find with year {year}, trying with {int(year) - 1}")
            results = perform_tmdb_search(str(int(year) - 1))

        if not results and year:
            _log_debug("Did not find with year, doing full fallback search without year.")
            results = perform_tmdb_search(None)

        if results:
            best_result = results[0]

            if is_tv and country_hint:
                for res in results:
                    if country_hint in res.get('origin_country', []):
                        best_result = res
                        break

            tmdb_id = best_result['id']
            ext_url = f"{BASE_URL_TMDB}/{media_type}/{tmdb_id}/external_ids"
            ext_r = requests.get(ext_url, params={"api_key": TMDB_API_KEY}, timeout=RACE_TIMEOUT).json()
            imdb_id = ext_r.get('imdb_id')

            _log_debug(f"Converted '{clean_name}' (Year: {year}) -> TMDB: {tmdb_id} -> IMDB: {imdb_id}")
            return imdb_id

    except Exception as e:
        if not RACE_STATE["finished"]: _log_error(f"TMDB Search Error: {str(e)}")
    return None

def _get_lang_name(code):
    if not code:
        return 'Unknown'
    return LANG_MAP.get(code, LANG_MAP.get(code.lower(), code.upper()))

def _safe_filename(name):
    name = re.sub(r'[<>:"|?*]', '', name)
    name = re.sub(r'\s+', ' ', name).strip()
    return name

_ST_SUB_EXT_RE = re.compile(r'\.(srt|ass|ssa|sub|vtt|txt|xml)$', re.IGNORECASE)
_ST_BADGE_CACHE = {}

def _short_provider_tag(name):
    words = re.findall(r'[A-Za-z]+|\d+', str(name or ''))
    parts = []
    for word in words:
        if word.isdigit():
            parts.append(word)
            continue
        chunks = re.findall(r'[A-Z]?[a-z]+|[A-Z]+(?![a-z])', word)
        if not chunks:
            parts.append(word[:1].upper())
        elif len(chunks) == 1 and word.islower() and len(word) > 2:
            parts.append(word[:1].upper())
        else:
            parts.append(''.join(c[:1] for c in chunks))
    return ''.join(parts).strip()[:8]

def _stremio_badge(manifest_url):
    url = (manifest_url or '').strip()
    if not url:
        return 'ST'
    if url in _ST_BADGE_CACHE:
        return _ST_BADGE_CACHE[url]

    cache_file = os.path.join(
        xbmcvfs.translatePath(__addon__.getAddonInfo('profile')), 'stremio_manifest.json')
    cache = {}
    tag = ''
    try:
        with open(cache_file, 'r', encoding='utf-8') as fh:
            cache = json.load(fh) or {}
        entry = cache.get(url) or {}
        if entry.get('tag') and (time.time() - float(entry.get('ts') or 0)) < 604800:
            tag = entry['tag']
    except Exception:
        cache = {}

    if not tag:
        try:
            r = requests.get(url, headers=HEADERS, timeout=min(5.0, RACE_TIMEOUT))
            if r.ok:
                tag = _short_provider_tag((r.json() or {}).get('name'))
        except Exception as ex:
            _log_debug(f"[STREMIO] Manifest name unavailable: {ex}")

    if not tag:
        tag = 'ST'
    else:
        try:
            cache[url] = {'tag': tag, 'ts': time.time()}
            os.makedirs(os.path.dirname(cache_file), exist_ok=True)
            with open(cache_file, 'w', encoding='utf-8') as fh:
                json.dump(cache, fh)
        except Exception:
            pass

    _ST_BADGE_CACHE[url] = tag
    return tag

def _stremio_release_name(raw, video_title='', year=None, season=None, episode=None):
    name = re.split(r'<br\s*/?>|\r|\n', str(raw or ''), flags=re.IGNORECASE)[0]
    name = re.sub(r'[\\/*?:"<>|]', '', name).strip()
    name = _ST_SUB_EXT_RE.sub('', name).strip()
    if not name:
        name = str(video_title or '').strip()
        if name and year and str(year) not in name:
            name = f"{name} ({year})"
        try:
            if name and season and episode and int(season) > 0:
                name = f"{name} S{int(season):02d}E{int(episode):02d}"
        except Exception:
            pass
    name = re.sub(r'\s+', ' ', name).strip(' .-_')
    return f"{name or 'Subtitle'}.srt"

def _normalize(s):
    s = unicodedata.normalize('NFD', s)
    s = ''.join(c for c in s if unicodedata.category(c) != 'Mn')
    s = re.sub(r'[^a-z0-9\s]', '', s.lower())
    s = re.sub(r'\s+', ' ', s).strip()
    return s

# ════════════════════════════════════════════════════════════════════
#  TRANSLATION GUARD — only ONE translation at a time
#  Each subtitle-module invocation runs in a SEPARATE Python interpreter,
#  so the guard works through a FILE: translation_state.json with a
#  heartbeat (mtime touched every ~3s while the translation thread lives).
#  A running translation stops NATURALLY when the video stops (existing
#  robot behavior) -> its wrapper then removes the state file.
# ════════════════════════════════════════════════════════════════════
def _glog(msg):
    """Always-visible guard log."""
    try: xbmc.log(f"SUBSTUDIO GUARD: {_mask_secrets(msg)}", xbmc.LOGINFO)
    except Exception: pass

def _trans_state_path():
    profile = xbmcvfs.translatePath(f'special://profile/addon_data/{__id__}/')
    return os.path.join(profile, 'translation_state.json')

def _read_trans_state(fresh_only=True):
    """Returns the state dict if a translation looks alive, else None."""
    p = _trans_state_path()
    try:
        if not os.path.exists(p): return None
        if fresh_only and (time.time() - os.path.getmtime(p)) > 12:
            return None
        with open(p, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return None

def _write_trans_state(name, stamp):
    try:
        with open(_trans_state_path(), 'w', encoding='utf-8') as f:
            json.dump({'name': str(name), 'stamp': str(stamp)}, f)
    except Exception: pass

def _cleanup_trans_files(stamp=None):
    """Removes the state file. Owner (stamp) removal is verified then retried;
    stale/corrupt leftovers are always removed. Retries absorb transient
    Windows sharing violations against the heartbeat's os.utime."""
    p = _trans_state_path()
    for _attempt in range(6):
        try:
            if not os.path.exists(p): return
            raw = _read_trans_state(fresh_only=False)
            if raw is None or not isinstance(raw, dict):
                try: os.remove(p)                 # corrupt leftover
                except OSError: time.sleep(0.2); continue
                return
            if stamp is None:
                if _read_trans_state() is None:   # stale leftover sweep
                    try: os.remove(p)
                    except OSError: time.sleep(0.2); continue
                return
            if str(raw.get('stamp')) == str(stamp):
                try:
                    os.remove(p)                  # our own finished session
                    return
                except OSError:
                    time.sleep(0.2); continue
            return                                # someone else's live file
        except Exception:
            time.sleep(0.2)

def is_translation_busy():
    """Returns (True, name_of_running_translation) or (False, '')."""
    st = _read_trans_state()
    if st is not None:
        return True, str(st.get('name') or 'unknown file')
    return False, ""

def _spawn_translation_thread(target_fn, kwargs, display_name):
    """Starts the translation thread and keeps the state-file heartbeat
    alive while it runs. The state file is removed automatically on exit."""
    stamp = str(time.time_ns())
    def _runner(**kw):
        me = threading.current_thread()
        try:
            target_fn(**kw)
        finally:
            _cleanup_trans_files(stamp)
    t = threading.Thread(target=_runner, kwargs=kwargs, daemon=True)
    _cleanup_trans_files()          # remove stale leftovers from crashed sessions
    _write_trans_state(display_name, stamp)
    # NOTE: t must be STARTED before the heartbeat checks is_alive(),
    # otherwise an un-started thread reports False and the loop dies instantly.
    t.start()

    def _hb():
        while True:
            try:
                if not t.is_alive(): break
                if not os.path.exists(_trans_state_path()):
                    _write_trans_state(display_name, stamp)
                else:
                    try: os.utime(_trans_state_path(), None)
                    except Exception: _write_trans_state(display_name, stamp)
            except Exception:
                break
            try: xbmc.sleep(3000)
            except Exception: break
    threading.Thread(target=_hb, daemon=True).start()
    return t

def _spawn_robot_translation(robot_idx, safe_name, activate_done, chosen_lang, progressive=False, result_info=None):
    """Show the start note and launch the robot chosen in settings."""
    xbmcgui.Dialog().notification(ADDON_NAME, f'Translation [B][COLOR orange]{_get_lang_name(chosen_lang)}[/COLOR][/B] started...', ADDON_ICON, 3000)
    if isinstance(result_info, dict):
        result_info.setdefault('complete', False)
        result_info.setdefault('output_path', '')
        result_info.setdefault('output_name', '')
        result_info.setdefault('active_path', '')

    # IMPORTANT: Calls to robots strictly in XML order!
    if robot_idx in [1, 2] and gemini is not None: # Gemini Fast (Lite / Lite 3.5)
        return _spawn_translation_thread(
            gemini.run_translation,
            {'sub_addon_id': __id__, 'mode': 'fast', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
            safe_name
        )
    elif robot_idx in [3, 4, 5, 6, 7] and gemini is not None: # Gemini Slow (Flash 3.0 / 3.5 / 3.6 / 3.7 / Helium)
        return _spawn_translation_thread(
            gemini.run_translation,
            {'sub_addon_id': __id__, 'mode': 'slow', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
            safe_name
        )
    elif robot_idx == 8 and gemini is not None: # OpenRouter (Claude, ChatGPT, Gemini, DeepSeek via one key)
        return _spawn_translation_thread(
            gemini.run_translation,
            {'sub_addon_id': __id__, 'mode': 'fast', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
            safe_name
        )
    elif robot_idx == 9 and gemini is not None: # SubMaker (ElfHosted API, user's session token)
        return _spawn_translation_thread(
            gemini.run_translation,
            {'sub_addon_id': __id__, 'mode': 'fast', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
            safe_name
        )
    elif robot_idx == 10 and gemini is not None: # Groq (OpenAI-compatible API, GPT-OSS 120B)
        return _spawn_translation_thread(
            gemini.run_translation,
            {'sub_addon_id': __id__, 'mode': 'fast', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
            safe_name
        )
    elif robot_idx == 11 and gemini is not None: # OpenAI direct (GPT-6 Luna / Terra)
        return _spawn_translation_thread(
            gemini.run_translation,
            {'sub_addon_id': __id__, 'mode': 'fast', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
            safe_name
        )
    elif robot_idx == 12 and gemini is not None: # Claude direct (Anthropic)
        return _spawn_translation_thread(
            gemini.run_translation,
            {'sub_addon_id': __id__, 'mode': 'fast', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
            safe_name
        )
    elif robot_idx == 0: # Google Translate (Free, No API)
        if google_free is not None:
            return _spawn_translation_thread(
                google_free.run_translation,
                {'sub_addon_id': __id__, 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
                safe_name
            )
        else:
            xbmcgui.Dialog().notification(ADDON_NAME, 'Google Translate module is unavailable!', ADDON_ICON, 5000)
    else:
        # Safety fallback to Gemini
        if gemini is not None:
            return _spawn_translation_thread(
                gemini.run_translation,
                {'sub_addon_id': __id__, 'mode': 'fast', 'source_activate_event': activate_done, 'progressive': progressive, 'result_info': result_info},
                safe_name
            )
    return None

# ════════════════════════════════════════════════════════════════════
#  SAVED SUBTITLES FOLDER
# ════════════════════════════════════════════════════════════════════
def _get_saved_folder():
    profile = xbmcvfs.translatePath(__addon__.getAddonInfo('profile'))
    saved_dir = os.path.join(profile, 'Translated Subtitles')
    if not xbmcvfs.exists(saved_dir + os.sep):
        xbmcvfs.mkdirs(saved_dir + os.sep)
    return saved_dir

def _clean_saved_folder():
    saved_dir = _get_saved_folder()
    try:
        _, files = xbmcvfs.listdir(saved_dir)
        count = 0
        for f in files:
            try:
                xbmcvfs.delete(os.path.join(saved_dir, f))
                count += 1
            except Exception:
                pass

        if count > 0:
            xbmcgui.Dialog().notification(ADDON_NAME, f'[B][COLOR lime]{count}[/COLOR][/B] files deleted!', ADDON_ICON, 4000)
        else:
            xbmcgui.Dialog().notification(ADDON_NAME, 'The folder was already empty.', ADDON_ICON, 3000)
        _log_debug(f"Deleted {count} files (including index).")
    except Exception as e:
        _log_error(f"Delete error: {e}")

# ════════════════════════════════════════════════════════════════════
#  MOVIE MATCHING
# ════════════════════════════════════════════════════════════════════
def _extract_title_key(filename):
    name = os.path.splitext(filename)[0]
    for lang in LANGS:
        if name.lower().endswith(f'.{lang}'):
            name = name[:-len(lang)-1]
            break

    name = re.sub(r'[._\-]', ' ', name)
    stop_words =['1080p','720p','2160p','4k','web','webrip','webdl',
                  'web-dl','bluray','brrip','hdrip','dvdrip','hdtv',
                  'x264','x265','h264','h265','hevc','aac','dts',
                  'ddp','dd5','atmos','amzn','nf','hulu','dsnp',
                  'hmax','atvp','pcok','mp4','mkv','avi']

    words = name.split()
    title_words =[]
    for w in words:
        if w.lower() in stop_words:
            break
        title_words.append(w)

    key = ' '.join(title_words).strip().lower()
    return key if key else filename.lower()

def _find_saved_subtitle(imdb_id, tmdb_id, video_title, season, episode):
    saved_dir = _get_saved_folder()
    try: _, files = xbmcvfs.listdir(saved_dir)
    except Exception: return []

    srt_files = [f for f in files if f.lower().endswith('.srt')]
    if not srt_files: return []

    matches = []
    matched_filenames = set()
    index_path = os.path.join(saved_dir, 'index.json')
    index = {}

    if xbmcvfs.exists(index_path):
        try:
            fh = xbmcvfs.File(index_path)
            raw = fh.read()
            fh.close()
            if raw:
                if isinstance(raw, bytes): raw = raw.decode('utf-8', errors='replace')
                index = json.loads(raw)
        except Exception as e:
            _log_error(f"Index read error: {e}")

    if index:
        _log_debug(f"Index: {len(index)} entries.")
        for filename, info in index.items():
            if not info.get('complete', False):
                incomplete_path = os.path.join(saved_dir, filename)
                if xbmcvfs.exists(incomplete_path): xbmcvfs.delete(incomplete_path)
                continue

            full_path = os.path.join(saved_dir, filename)
            if not xbmcvfs.exists(full_path): continue

            is_match = False
            if imdb_id and info.get('imdb') and imdb_id.lower().strip() == info['imdb'].lower().strip():
                is_match = True
            elif tmdb_id and info.get('tmdb') and str(tmdb_id).strip() == str(info['tmdb']).strip():
                is_match = True
            elif video_title and info.get('title'):
                n_idx = _normalize(info['title'])
                n_vid = _normalize(video_title)
                if n_idx and n_vid and (n_idx == n_vid or n_idx.startswith(n_vid) or n_vid.startswith(n_idx)):
                    is_match = True

            if is_match:
                if season and episode and str(season) != '0':
                    info_s = str(info.get('season', ''))
                    info_e = str(info.get('episode', ''))
                    if info_s and info_e:
                        if str(season) != info_s or str(episode) != info_e: is_match = False

            if is_match:
                matches.append((full_path, filename))
                matched_filenames.add(filename)

    current_key = _normalize(video_title) if video_title else ""

    for f in srt_files:
        if f in matched_filenames: continue
        saved_key = _normalize(_extract_title_key(f)) if current_key else ""
        is_match = False

        if imdb_id and imdb_id.lower() in f.lower(): is_match = True
        elif current_key and saved_key:
            ck_words = current_key.split()[:3]
            sk_words = saved_key.split()[:3]
            if len(ck_words) >= 1 and ck_words == sk_words: is_match = True
            elif len(current_key) >= 3 and (current_key in saved_key or saved_key in current_key): is_match = True

        if is_match and season and episode and str(season) != '0':
            ep_pattern1 = f"s{int(season):02d}e{int(episode):02d}"
            ep_pattern2 = f"{int(season)}x{int(episode):02d}"
            if ep_pattern1 not in f.lower() and ep_pattern2 not in f.lower(): is_match = False

        if is_match:
            matches.append((os.path.join(saved_dir, f), f))
            matched_filenames.add(f)

    _log_debug(f"{len(matches)} local matches.")
    return matches

# ════════════════════════════════════════════════════════════════════
#  EMBEDDED SUBTITLES IN THE VIDEO
#  Debrid (http/https): HTTP Range + MKV Cues (mkv_remote).
#  Usenet (tmdbm://): a permanent VFS side reader follows the player's
#  read-ahead window and collects the track as the film plays (mkv_live).
# ════════════════════════════════════════════════════════════════════
_EMBED_LOCK = threading.Lock()
_EMBED_EVENT = threading.Event()
_EMBED_STATE = {'started': False, 'tracks': []}
_EMBED_PLACEHOLDER_SRT = "1\n00:00:00,000 --> 00:00:00,001\n \n"

def _embedded_log(msg):
    """Log for embedded subtitles even after the search race is finished."""
    try:
        if __addon__.getSettingBool('debug_logging'):
            xbmc.log(f"SUBSTUDIO: {_mask_secrets(msg)}", xbmc.LOGINFO)
    except Exception:
        pass

def _embedded_enabled():
    try:
        return bool(__addon__.getSettingBool('embedded_http')) and (mkv_remote is not None or mkv_live is not None)
    except Exception:
        return False

def _embedded_reading_hidden():
    try:
        return bool(__addon__.getSettingBool('embedded_hide_reading_notifications'))
    except Exception:
        return False

def _embedded_http_link(raw_link):
    link = str(raw_link or '')
    if link.lower().startswith(('http://', 'https://')):
        return link
    return ''

def _embedded_http_is_p2p(link):
    """True for P2P streams served by TorrServer (local or custom address)."""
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

def _embedded_vfs_link(raw_link):
    """tmdbm:// link when the video plays through the TMDb Movies Usenet VFS add-on."""
    if mkv_live is None:
        return ''
    try:
        return mkv_live.vfs_link(raw_link)
    except Exception:
        return ''

def _mkv_lang_code(raw):
    code = str(raw or '').strip().lower()
    if not code or code in ('und', 'unknown', 'zxx', 'mis'):
        return ''
    code = code.split('-')[0]
    return NORM.get(code, code if len(code) == 2 else '')


_NATIVE_LANG_NAMES = (
    ('english', 'en'), ('engleza', 'en'), ('roman', 'ro'), ('romana', 'ro'), ('român', 'ro'),
    ('french', 'fr'), ('franc', 'fr'), ('dutch', 'nl'), ('nederland', 'nl'),
    ('german', 'de'), ('deutsch', 'de'), ('spanish', 'es'), ('español', 'es'), ('espanol', 'es'),
    ('italian', 'it'), ('italiano', 'it'), ('portug', 'pt'), ('russian', 'ru'), ('русск', 'ru'),
    ('polish', 'pl'), ('polski', 'pl'), ('czech', 'cs'), ('češt', 'cs'), ('cest', 'cs'),
    ('hungarian', 'hu'), ('magyar', 'hu'), ('turkish', 'tr'), ('türk', 'tr'), ('turk', 'tr'),
    ('arabic', 'ar'), ('العربية', 'ar'), ('hebrew', 'he'), ('עברית', 'he'),
    ('greek', 'el'), ('ελλην', 'el'), ('bulgarian', 'bg'), ('българ', 'bg'),
    ('ukrain', 'uk'), ('україн', 'uk'), ('croat', 'hr'), ('hrvat', 'hr'),
    ('serbian', 'sr'), ('srpski', 'sr'), ('slovak', 'sk'), ('sloven', 'sl'),
    ('swedish', 'sv'), ('svenska', 'sv'), ('danish', 'da'), ('dansk', 'da'),
    ('finnish', 'fi'), ('suomi', 'fi'), ('norwegian', 'no'), ('norsk', 'no'),
    ('indonesian', 'id'), ('bahasa indonesia', 'id'), ('malay', 'ms'), ('bahasa melayu', 'ms'),
    ('hindi', 'hi'), ('persian', 'fa'), ('farsi', 'fa'), ('catalan', 'ca'), ('català', 'ca'),
    ('japanese', 'ja'), ('日本語', 'ja'), ('korean', 'ko'), ('한국어', 'ko'),
    ('chinese', 'zh'), ('中文', 'zh'), ('thai', 'th'), ('ไทย', 'th'), ('vietnamese', 'vi'), ('tiếng việt', 'vi'),
)


def _embedded_track_lang(trk):
    """Two-letter language of an embedded track: tag first, then the track name."""
    raw = str(trk.get('lang') or '').strip().lower()
    code = _mkv_lang_code(raw) if raw else ''
    if code:
        return code
    name = str(trk.get('name') or '').strip().lower()
    if not name:
        return ''
    for token, key in _NATIVE_LANG_NAMES:
        if token in name:
            return key
    for key, label in LANG_MAP.items():
        if name == label.lower() or name.startswith(label.lower() + ' '):
            return key
    return ''


def _build_embedded_rows(embedded_tracks, title_base, target_norm, show_all):
    """Rows for the SRT tracks inside the video, filtered like the online results."""
    wanted = (target_norm, 'en')
    embedded_rows = []
    other_rows = []
    for trk in embedded_tracks:
        lang = _embedded_track_lang(trk)
        lang_name = _get_lang_name(lang) if lang else 'Unknown'
        tname = str(trk.get('name') or '').lower()
        marks = []
        if 'forced' in tname: marks.append('Forced')
        if 'sdh' in tname: marks.append('SDH')
        label = lang_name + (f" ({', '.join(marks)})" if marks else '')
        lang_tag = lang or 'und'
        line_count = trk.get('lines') or trk.get('cues') or 0
        count_txt = f"({line_count} lines)" if line_count else "(live)"
        row = {
            'language_name': label,
            'filename': f"{title_base}.{lang_tag}.srt [B][COLOR lime][FROM MKV][/COLOR][/B] [COLOR gray]{count_txt}[/COLOR]",
            'url': '',
            'l_code': lang_tag,
            'l_code_norm': lang or 'und',
            'api_filename': f"{title_base}.{lang_tag}.srt",
            'is_local': False,
            'is_sdh': 'sdh' in tname,
            'is_embedded': True,
            'track_num': trk['num'],
            'is_chosen': bool(lang) and lang == target_norm,
            'rating': 10.0,
        }
        if lang in wanted:
            embedded_rows.append(row)
        else:
            other_rows.append(row)
    if show_all or not embedded_rows:
        # all languages requested, or no target/English track: show the rest too
        embedded_rows.extend(other_rows)
    return embedded_rows

def _embedded_probe_worker(raw_link):
    tracks = []
    try:
        mkv = mkv_remote.RemoteMkv(raw_link).load()
        for t in mkv.text_tracks():
            tracks.append({
                'num': t['num'],
                'lang': _mkv_lang_code(t.get('lang')),
                'raw_lang': t.get('lang') or '',
                'name': t.get('name') or '',
                'codec': t.get('codec') or '',
                'cues': t.get('cue_count', 0),
            })
        _embedded_log(f"[EMBEDDED] probe: {len(tracks)} readable text track(s), requests={mkv.reader.request_count}, bytes={mkv.reader.byte_count}")
    except Exception as exc:
        _embedded_log(f"[EMBEDDED] probe failed: {exc}")
    with _EMBED_LOCK:
        _EMBED_STATE['tracks'] = tracks
    _EMBED_EVENT.set()

def _embedded_vfs_probe_worker(raw_link):
    tracks = []
    try:
        res = mkv_live.probe(raw_link)
        tracks = res.get('tracks') or []
        _embedded_log(f"[EMBEDDED] VFS probe: {len(tracks)} readable text track(s), requests={res.get('requests')}, bytes={res.get('bytes')}")
    except Exception as exc:
        _embedded_log(f"[EMBEDDED] VFS probe failed: {exc}")
    with _EMBED_LOCK:
        _EMBED_STATE['tracks'] = tracks
    _EMBED_EVENT.set()

def _embedded_start_probe(raw_link):
    _EMBED_STATE['tracks'] = []
    _EMBED_STATE['started'] = False
    _EMBED_EVENT.clear()
    if not _embedded_enabled():
        return
    link = _embedded_http_link(raw_link)
    if link:
        _EMBED_STATE['started'] = True
        threading.Thread(target=_embedded_probe_worker, args=(link,), daemon=True).start()
        return
    vlink = _embedded_vfs_link(raw_link)
    if vlink:
        _EMBED_STATE['started'] = True
        threading.Thread(target=_embedded_vfs_probe_worker, args=(vlink,), daemon=True).start()

def _embedded_collect(timeout=8.0):
    if not _EMBED_STATE.get('started'):
        return []
    _EMBED_EVENT.wait(timeout=timeout)
    with _EMBED_LOCK:
        return list(_EMBED_STATE.get('tracks') or [])

def _write_text_file(path, text):
    data = text.encode('utf-8')
    try:
        fh = xbmcvfs.File(path, 'wb')
        fh.write(data)
        fh.close()
    except Exception:
        with open(path, 'wb') as f:
            f.write(data)


def _strip_sdh_enabled():
    try:
        return bool(__addon__.getSettingBool('strip_sdh'))
    except Exception:
        return False


def _strip_sdh_text(text, label='subtitle', quiet=False):
    if not text or not _strip_sdh_enabled() or sdh_filter is None:
        return text
    if '-->' not in text:
        return text
    try:
        filtered, removed, changed = sdh_filter.filter_sdh_srt(text)
        if (removed or changed) and not quiet:
            _log_debug(f"[SDH] {label}: removed {removed} cue(s), cleaned {changed} cue(s)")
        return filtered
    except Exception as exc:
        _log_warn(f"[SDH] filter failed: {exc}")
        return text

def _embedded_cache_path(raw_link, track_num):
    base = str(raw_link or '').split('|', 1)[0].split('?', 1)[0]
    key = 'v2_' + hashlib.sha1(base.encode('utf-8', 'ignore')).hexdigest()[:20]
    profile = xbmcvfs.translatePath(__addon__.getAddonInfo('profile'))
    folder = os.path.join(profile, 'embedded_cache')
    return folder, os.path.join(folder, f"{key}_t{track_num}.srt")

def _clean_release_name(raw_name):
    """Return a torrent/release file name without extension, or '' if it is not usable."""
    base = str(raw_name or '').strip().split('\n')[0].strip()
    base = re.sub(r'\.(mkv|mp4|avi|webm|m4v|mov|ts|m2ts|wmv|flv)$', '', base, flags=re.IGNORECASE)
    if len(base) < 8 or 'token=' in base.lower():
        return ''
    if re.fullmatch(r'[0-9a-fA-F\-]{16,}', base):
        return ''
    if not re.search(r'[._\- ]', base):
        return ''
    return base

def _embedded_release_name(raw_link):
    """Torrent/release file name from the playing link, or '' if the link has none."""
    link = str(raw_link or '').split('|', 1)[0].split('?', 1)[0]
    try:
        base = unquote(os.path.basename(link))
    except Exception:
        return ''
    return _clean_release_name(base)

def _embedded_release_prop():
    """Torrent name that TMDb Movies stores while it plays a stream."""
    try:
        return _clean_release_name(xbmc.getInfoLabel("Window(10000).Property(tmdbmovies.release_name)"))
    except Exception:
        return ''

def _embedded_title(video_title, year, season, episode, fallback=''):
    """Clean video name for the embedded subtitle row and for the saved file."""
    name = str(video_title or '').strip()
    if (not name or 'token=' in name.lower()
            or re.fullmatch(r'[0-9a-fA-F\-]{20,}', name)):
        name = str(fallback or '').strip()
        name = re.sub(r'[0-9a-fA-F]{8}-[0-9a-fA-F\-]{20,}', ' ', name)
        name = re.sub(r'(?i)token=.*$', '', name).strip(' .-_')
    name = re.sub(r'\.(mkv|mp4|avi|webm|m4v|mov|ts|m2ts|wmv|flv)$', '', name, flags=re.IGNORECASE)
    if not name:
        name = 'Video'
    name = re.sub(r'\s+', ' ', name).strip()
    try:
        if year and str(year) not in name:
            name = f"{name} ({year})"
        if season and episode and str(season) not in ('', '0') and int(season) > 0:
            name = f"{name} S{int(season):02d}E{int(episode):02d}"
    except Exception:
        pass
    return name

def _embedded_download_worker(track_num, playing_link, dest_path, temp_path, safe_name,
                              robot_on, robot_idx, normalized_lcode, chosen_lang, activate_done):
    """Read, activate and translate an in-video subtitle in the background."""
    if _embedded_vfs_link(playing_link):
        _embedded_vfs_live_worker(track_num, playing_link, dest_path, temp_path, safe_name,
                                  robot_on, robot_idx, normalized_lcode, chosen_lang, activate_done)
        return
    http_link = _embedded_http_link(playing_link)
    if mkv_live is not None and http_link and _embedded_http_is_p2p(http_link):
        # TorrServer (P2P): read only around the playback position, never ahead over the swarm.
        _embedded_http_live_worker(track_num, playing_link, dest_path, temp_path, safe_name,
                                   robot_on, robot_idx, normalized_lcode, chosen_lang, activate_done)
        return
    try:
        text = _extract_embedded_text(track_num, playing_link,
                                      notify_fail=not (mkv_live is not None and http_link))
        if not text:
            if mkv_live is not None and http_link:
                _embedded_log(f"[EMBEDDED] track {track_num}: HTTP ahead read failed, following live while the film plays")
                _embedded_http_live_worker(track_num, playing_link, dest_path, temp_path, safe_name,
                                           robot_on, robot_idx, normalized_lcode, chosen_lang, activate_done)
            return
        text = repair_mojibake(text).lstrip('\ufeff')
        text = _strip_sdh_text(text, f'embedded track {track_num}')
        try:
            activate_done.wait(2.0)
        except Exception:
            pass
        _write_text_file(dest_path, text)
        try:
            _write_text_file(temp_path, text)
        except Exception:
            pass
        source_ready = threading.Event()
        try:
            xbmc.Player().setSubtitles(temp_path)
        except Exception:
            pass
        finally:
            source_ready.set()

        if normalized_lcode != chosen_lang:
            if robot_on:
                _spawn_robot_translation(robot_idx, safe_name, source_ready, chosen_lang)
            else:
                xbmcgui.Dialog().notification(ADDON_NAME, f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated. Robot stopped!', ADDON_ICON, 4000)
                _log_debug(f"Embedded subtitle language is OK ({normalized_lcode}), but robot setting is off, so no translation.")
        else:
            _log_debug(f"Embedded subtitle language is already OK ({normalized_lcode}), no translation needed.")
    except Exception as exc:
        _log_error(f"[EMBEDDED] background download failed: {exc}")

def _embedded_vfs_cache_file(raw_link, track_num):
    folder, _ = _embedded_cache_path(raw_link, track_num)
    try:
        token = mkv_live.link_token(mkv_live.vfs_link(raw_link))
    except Exception:
        token = ''
    if not token:
        base = str(raw_link or '').split('|', 1)[0].split('?', 1)[0]
        token = hashlib.sha1(base.encode('utf-8', 'ignore')).hexdigest()[:20]
    return os.path.join(folder, f"vfs_{token}_t{track_num}.json")

def _embedded_vfs_ahead_enabled():
    try:
        return bool(__addon__.getSettingBool('embedded_vfs_ahead'))
    except Exception:
        return True

def _embedded_vfs_ahead_worker(track_num, link, dest_path, temp_path, safe_name,
                               robot_on, robot_idx, normalized_lcode, chosen_lang,
                               activate_done, plan_points, robot_needed):
    """Read the whole indexed subtitle track ahead (like HTTP), then translate in full batches."""
    try:
        activate_done.wait(2.0)
    except Exception:
        pass
    total = len(plan_points.get('points') or [])
    hide_reading = _embedded_reading_hidden()
    if not hide_reading:
        try:
            xbmcgui.Dialog().notification(ADDON_NAME, f'Reading subtitle from the video... ({total} lines)', ADDON_ICON, 3500)
        except Exception:
            pass
    progress = None
    if not hide_reading:
        try:
            progress = xbmcgui.DialogProgressBG()
            progress.create(ADDON_NAME, f'Reading subtitle from the video... 0/{total}')
        except Exception:
            progress = None
    last_note = {'ts': 0.0}

    def on_progress(done, all_lines):
        try:
            pct = int(done * 100 / all_lines) if all_lines else 0
            if progress is not None:
                progress.update(pct, heading=ADDON_NAME, message=f'Reading subtitle from the video... {done}/{all_lines}')
            now = time.time()
            if not hide_reading and done < all_lines and now - last_note['ts'] >= 5.0:
                last_note['ts'] = now
                xbmcgui.Dialog().notification(ADDON_NAME, f'Reading subtitle from the video... {pct}%', ADDON_ICON, 2500)
        except Exception:
            pass

    text = ''
    stats = {}
    try:
        _embedded_log(f"[EMBEDDED] VFS track {track_num}: reading {total} cue(s) ahead (parallel reads: {mkv_live.default_workers()})...")
        text, stats = mkv_live.extract_ahead(link, track_num, progress=on_progress, plan=plan_points)
        _embedded_log(f"[EMBEDDED] VFS track {track_num} read ahead: chars={len(text)}, stats={stats}")
    except Exception as exc:
        _log_error(f"[EMBEDDED] VFS ahead extraction failed: {exc}")
        text = ''
    finally:
        try:
            if progress is not None:
                progress.close()
        except Exception:
            pass

    if not text or '-->' not in text:
        _embedded_log(f"[EMBEDDED] VFS ahead returned nothing; falling back to live reading")
        if not hide_reading:
            try:
                xbmcgui.Dialog().notification(ADDON_NAME, 'Reading live while the film plays...', ADDON_ICON, 3500)
            except Exception:
                pass
        _embedded_vfs_live_worker(track_num, link, dest_path, temp_path, safe_name,
                                  robot_on, robot_idx, normalized_lcode, chosen_lang,
                                  activate_done, allow_ahead=False)
        return

    text = repair_mojibake(text).lstrip('\ufeff')
    text = _strip_sdh_text(text, f'VFS track {track_num}')
    _write_text_file(dest_path, text)
    try:
        _write_text_file(temp_path, text)
    except Exception:
        pass
    source_ready = threading.Event()
    try:
        if xbmc.getCondVisibility('Player.HasVideo'):
            xbmc.Player().setSubtitles(temp_path)
    except Exception:
        pass
    finally:
        source_ready.set()
    if robot_needed:
        _spawn_robot_translation(robot_idx, safe_name, source_ready, chosen_lang)
    else:
        xbmcgui.Dialog().notification(ADDON_NAME, f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated from the video.', ADDON_ICON, 4000)

def _embedded_vfs_live_worker(track_num, playing_link, dest_path, temp_path, safe_name,
                              robot_on, robot_idx, normalized_lcode, chosen_lang, activate_done,
                              allow_ahead=True):
    """Follow a Usenet VFS stream behind the player and publish the subtitle as it grows."""
    try:
        activate_done.wait(2.0)
    except Exception:
        pass
    link = _embedded_vfs_link(playing_link)
    if not link or mkv_live is None:
        xbmcgui.Dialog().notification(ADDON_NAME, 'The playing link is not a Usenet VFS stream.', xbmcgui.NOTIFICATION_ERROR, 5000)
        return
    robot_needed = bool(robot_on and normalized_lcode != chosen_lang)
    if allow_ahead and _embedded_vfs_ahead_enabled():
        plan_points = None
        try:
            plan_points = mkv_live.ahead_points(link, track_num)
        except Exception as exc:
            _embedded_log(f"[EMBEDDED] VFS ahead check failed: {exc}")
        if plan_points:
            _embedded_vfs_ahead_worker(track_num, link, dest_path, temp_path, safe_name,
                                       robot_on, robot_idx, normalized_lcode, chosen_lang,
                                       activate_done, plan_points, robot_needed)
            return
        _embedded_log(f"[EMBEDDED] VFS track {track_num}: no subtitle Cues index, reading live while the film plays")
        if not _embedded_reading_hidden():
            try:
                xbmcgui.Dialog().notification(ADDON_NAME, 'No subtitle index in this release: reading live while the film plays.', ADDON_ICON, 4000)
            except Exception:
                pass
    player = xbmc.Player()
    token = ''
    try: token = mkv_live.link_token(link)
    except Exception: token = ''
    plan = mkv_live.plan_info(token)
    pos_state = {'last': None}

    def _still_playing():
        try:
            cur_file = ''
            try:
                cur_file = str(player.getPlayingFile() or '')
            except Exception:
                cur_file = ''
            if token and cur_file:
                # Same VFS link is playing (even if isPlaying() blips during a
                # subtitle switch): alive.
                return token in cur_file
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
        try: return float(player.getTime() or 0)
        except Exception: return 0.0

    def total_time_fn():
        try: return float(player.getTotalTime() or 0)
        except Exception: return 0.0

    cache_file = _embedded_vfs_cache_file(link, track_num)
    if not _still_playing():
        # Playback already stopped: do not open the side reader at all.
        return 'aborted'
    follower = mkv_live.Follower(link, track_num, plan=plan, limit_fn=limit_fn,
                                 player_time_fn=player_time_fn, total_time_fn=total_time_fn,
                                 cache_file=cache_file)
    done_marker = dest_path + '.done'
    try:
        if os.path.exists(done_marker): os.remove(done_marker)
    except Exception:
        pass
    try:
        now_play = player_time_fn()
        total = total_time_fn()
        length = plan.get('length') or 0
        cache_bytes = plan.get('cache') or (128 * 1024 * 1024)
        bytes_per_sec = (length / total) if (total > 1 and length > 0) else (0.9 * 1024 * 1024)
        # Stay well inside the VFS article cache: behind the player's read
        # position the engine only keeps the last 'cache' bytes of articles.
        lookback_bytes = max(0.0, min(cache_bytes * 0.3, 32 * 1024 * 1024) - 16 * 1024 * 1024)
        lookback_sec = lookback_bytes / max(1.0, bytes_per_sec)
        start_sec = max(0.0, now_play - lookback_sec)
    except Exception:
        now_play = 0.0
        start_sec = 0.0
    # Fresh playback from the beginning must not inherit blocks cached by an
    # earlier (possibly interrupted) viewing; resume/seek can still reuse them.
    if now_play > 15.0:
        seeded = follower.load_cache()
    else:
        seeded = 0
        _embedded_log(f"[EMBEDDED] VFS track {track_num}: fresh start, ignoring previous block cache")
    if seeded:
        follower.changed = True
    started_at = time.time()
    translation_started = False
    robot_ready = threading.Event()
    robot_ready.set()
    last_publish = 0.0
    last_save = time.time()
    published_sig = None
    published_keys = set()
    completed = False
    try:
        follower.open(start_sec)
        _embedded_log(f"[EMBEDDED] VFS track {track_num}: following from {start_sec:.0f}s (cached blocks={seeded}, prefetch={int((plan.get('prefetch') or 0) / 1048576)}MB)")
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
                    _embedded_log(f"[EMBEDDED] HTTP track {track_num}: read problem, retrying ({exc})")
                time.sleep(0.3)
                continue
            if not _still_playing():
                break
            now = time.time()
            reload_due = False
            if follower.changed:
                table = (follower.blocks or {}).get(follower.track_num) or {}
                new_blocks = len(table) - len(published_keys)
                elapsed = now - last_publish
                reload_due = (published_sig is None or
                              elapsed >= LIVE_SUBTITLE_RELOAD_SECONDS or
                              (elapsed >= LIVE_SUBTITLE_RELOAD_MIN_SECONDS and
                               new_blocks >= LIVE_SUBTITLE_RELOAD_BLOCKS))
                if not reload_due and elapsed >= LIVE_SUBTITLE_DUE_MIN_SECONDS:
                    next_start = _live_next_unpublished_start(follower, published_keys)
                    if (next_start is not None and
                            next_start <= play_t * 1000.0 + LIVE_SUBTITLE_DUE_AHEAD_MS):
                        reload_due = True
            if follower.changed and reload_due:
                srt = follower.srt()
                if srt:
                    srt = _strip_sdh_text(srt, 'live embedded subtitle', quiet=True)
                    _write_text_file(dest_path, srt)
                    if not robot_needed:
                        _write_text_file(temp_path, srt)
                        try:
                            if xbmc.getCondVisibility('Player.HasVideo'):
                                player.setSubtitles(temp_path)
                        except Exception:
                            pass
                    if robot_needed and not translation_started:
                        _spawn_robot_translation(robot_idx, safe_name, robot_ready, chosen_lang, progressive=True)
                        translation_started = True
                    follower.changed = False
                    last_publish = now
                    published_sig = follower.block_count()
                    published_keys = set(((follower.blocks or {}).get(follower.track_num) or {}).keys())
            if follower.done:
                completed = True
                break
            if follower.new_blocks and now - last_save >= 10.0:
                follower.save_cache()
                last_save = now
            time.sleep(0.25)
    except Exception as exc:
        _log_error(f"[EMBEDDED] VFS live worker failed: {exc}")
    finally:
        try:
            follower.save_cache()
        except Exception:
            pass
        try:
            follower.close()
        except Exception:
            pass
        try:
            srt = follower.srt()
            if srt:
                srt = _strip_sdh_text(srt, 'live embedded subtitle', quiet=True)
                _write_text_file(dest_path, srt)
                if not robot_needed:
                    _write_text_file(temp_path, srt)
                    try:
                        if xbmc.getCondVisibility('Player.HasVideo'):
                            player.setSubtitles(temp_path)
                    except Exception:
                        pass
            _write_text_file(done_marker, 'done\n' if completed else 'stopped\n')
        except Exception:
            pass
        count = follower.block_count()
        _embedded_log(f"[EMBEDDED] VFS track {track_num} stopped: blocks={count}, completed={completed}, elapsed={round(time.time() - started_at, 1)}s")
        if not robot_needed:
            if count:
                xbmcgui.Dialog().notification(ADDON_NAME, f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated from the video.', ADDON_ICON, 4000)
            elif not _embedded_reading_hidden():
                xbmcgui.Dialog().notification(ADDON_NAME, 'Could not read the subtitle from the video.', xbmcgui.NOTIFICATION_ERROR, 5000)

def _embedded_http_live_worker(track_num, playing_link, dest_path, temp_path, safe_name,
                               robot_on, robot_idx, normalized_lcode, chosen_lang, activate_done):
    """Follow an HTTP stream (TorrServer P2P) behind the player and publish the subtitle as it grows."""
    try:
        activate_done.wait(2.0)
    except Exception:
        pass
    link = _embedded_http_link(playing_link)
    if not link or mkv_live is None:
        xbmcgui.Dialog().notification(ADDON_NAME, 'The playing link is not a direct HTTP stream.', xbmcgui.NOTIFICATION_ERROR, 5000)
        return
    robot_needed = bool(robot_on and normalized_lcode != chosen_lang)
    player = xbmc.Player()

    def player_time_fn():
        try: return float(player.getTime() or 0)
        except Exception: return 0.0

    def total_time_fn():
        try: return float(player.getTotalTime() or 0)
        except Exception: return 0.0

    margin_sec = 4.0

    cache_file = _embedded_vfs_cache_file(link, track_num)
    # Cue-driven: one ~4 KB window per subtitle line, read when the player nears it.
    # The window lies in the cluster the player is fetching, so P2P traffic does not grow.
    follower = mkv_live.HttpCueFollower(link, track_num,
                                        player_time_fn=player_time_fn, total_time_fn=total_time_fn,
                                        cache_file=cache_file, ahead_seconds=3.0)
    done_marker = dest_path + '.done'
    try:
        if os.path.exists(done_marker): os.remove(done_marker)
    except Exception:
        pass
    try:
        now_play = player_time_fn()
    except Exception:
        now_play = 0.0
    # Fresh playback from the beginning must not inherit blocks cached by an
    # earlier (possibly interrupted) viewing; resume/seek can still reuse them.
    if now_play > 15.0:
        seeded = follower.load_cache()
    else:
        seeded = 0
        _embedded_log(f"[EMBEDDED] HTTP track {track_num}: fresh start, ignoring previous block cache")
    if seeded:
        follower.changed = True
    started_at = time.time()
    start_sec = max(0.0, now_play - 2.0)
    base_link = str(playing_link).split('|', 1)[0].split('?', 1)[0]

    def _still_playing():
        try:
            cur_base = ''
            try:
                cur_base = str(player.getPlayingFile() or '').split('|', 1)[0].split('?', 1)[0]
            except Exception:
                cur_base = ''
            if cur_base:
                # Same file is playing (even if isPlaying() blips during a
                # subtitle switch): alive.
                return cur_base == base_link
            return bool(player.isPlaying())
        except Exception:
            return False

    translation_started = False
    robot_ready = threading.Event()
    robot_ready.set()
    last_publish = 0.0
    last_save = time.time()
    published_sig = None
    published_keys = set()
    completed = False
    step_error_logged = False
    try:
        follower.open(start_sec)
        _embedded_log(f"[EMBEDDED] HTTP track {track_num}: following from {start_sec:.0f}s (cached blocks={seeded}, {len(follower.points)} cue windows)")
        while True:
            try:
                if not player.isPlaying():
                    break
                cur_base = str(player.getPlayingFile() or '').split('|', 1)[0].split('?', 1)[0]
                if cur_base != base_link:
                    break
            except Exception:
                break
            play_t = player_time_fn()
            try:
                follower.check_seek(play_t, margin_sec)
            except Exception:
                pass
            try:
                follower.step()
            except Exception as exc:
                if not step_error_logged:
                    step_error_logged = True
                    _embedded_log(f"[EMBEDDED] HTTP track {track_num}: read problem, retrying ({exc})")
                time.sleep(0.3)
                continue
            if not _still_playing():
                break
            now = time.time()
            reload_due = False
            if follower.changed:
                table = (follower.blocks or {}).get(follower.track_num) or {}
                new_blocks = len(table) - len(published_keys)
                elapsed = now - last_publish
                reload_due = (published_sig is None or
                              elapsed >= LIVE_SUBTITLE_RELOAD_SECONDS or
                              (elapsed >= LIVE_SUBTITLE_RELOAD_MIN_SECONDS and
                               new_blocks >= LIVE_SUBTITLE_RELOAD_BLOCKS))
                if not reload_due and elapsed >= LIVE_SUBTITLE_DUE_MIN_SECONDS:
                    next_start = _live_next_unpublished_start(follower, published_keys)
                    if (next_start is not None and
                            next_start <= play_t * 1000.0 + LIVE_SUBTITLE_DUE_AHEAD_MS):
                        reload_due = True
            if follower.changed and reload_due:
                srt = follower.srt()
                if srt:
                    srt = _strip_sdh_text(srt, 'live embedded subtitle', quiet=True)
                    _write_text_file(dest_path, srt)
                    if not robot_needed:
                        _write_text_file(temp_path, srt)
                        try:
                            if xbmc.getCondVisibility('Player.HasVideo'):
                                player.setSubtitles(temp_path)
                        except Exception:
                            pass
                    if robot_needed and not translation_started:
                        _spawn_robot_translation(robot_idx, safe_name, robot_ready, chosen_lang, progressive=True)
                        translation_started = True
                    follower.changed = False
                    last_publish = now
                    published_sig = follower.block_count()
                    published_keys = set(((follower.blocks or {}).get(follower.track_num) or {}).keys())
            if follower.done:
                completed = True
                break
            if follower.new_blocks and now - last_save >= 10.0:
                follower.save_cache()
                last_save = now
            time.sleep(0.25)
    except Exception as exc:
        _log_error(f"[EMBEDDED] HTTP live worker failed: {exc}")
    finally:
        try:
            follower.save_cache()
        except Exception:
            pass
        try:
            follower.close()
        except Exception:
            pass
        try:
            srt = follower.srt()
            if srt:
                srt = _strip_sdh_text(srt, 'live embedded subtitle', quiet=True)
                _write_text_file(dest_path, srt)
                if not robot_needed:
                    _write_text_file(temp_path, srt)
                    try:
                        if xbmc.getCondVisibility('Player.HasVideo'):
                            player.setSubtitles(temp_path)
                    except Exception:
                        pass
            _write_text_file(done_marker, 'done\n' if completed else 'stopped\n')
        except Exception:
            pass
        count = follower.block_count()
        _embedded_log(f"[EMBEDDED] HTTP track {track_num} stopped: blocks={count}, completed={completed}, elapsed={round(time.time() - started_at, 1)}s")
        if not robot_needed:
            if count:
                xbmcgui.Dialog().notification(ADDON_NAME, f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated from the video.', ADDON_ICON, 4000)
            elif not _embedded_reading_hidden():
                xbmcgui.Dialog().notification(ADDON_NAME, 'Could not read the subtitle from the video.', xbmcgui.NOTIFICATION_ERROR, 5000)


def _extract_embedded_text(track_num, raw_link, notify_fail=True, quiet=False):
    """Read one embedded SRT track from the playing HTTP link. Returns SRT text or ''."""
    try:
        track_num = int(str(track_num))
    except Exception:
        _log_error("Embedded subtitle: bad track number")
        return ''
    link = _embedded_http_link(raw_link)
    if not link:
        if _embedded_vfs_link(raw_link):
            if not quiet:
                xbmcgui.Dialog().notification(ADDON_NAME, 'Usenet subtitles are read live while the video plays.', ADDON_ICON, 4000)
            return ''
        if not quiet:
            xbmcgui.Dialog().notification(ADDON_NAME, 'The playing link is not a direct HTTP stream.', xbmcgui.NOTIFICATION_ERROR, 5000)
        return ''
    folder, cache_path = _embedded_cache_path(link, track_num)
    try:
        if xbmcvfs.exists(cache_path):
            fh = xbmcvfs.File(cache_path)
            raw = fh.read()
            fh.close()
            cached = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
            if cached and '-->' in cached:
                _embedded_log(f"[EMBEDDED] cache hit for track {track_num}")
                return cached
    except Exception:
        pass

    hide_reading = _embedded_reading_hidden()
    if not quiet and not hide_reading:
        try:
            xbmcgui.Dialog().notification(ADDON_NAME, f'Reading subtitle from the video... (track {track_num})', ADDON_ICON, 3500)
        except Exception:
            pass
    progress = None
    if not quiet and not hide_reading:
        try:
            progress = xbmcgui.DialogProgressBG()
            progress.create(ADDON_NAME, f'Reading subtitle from the video (track {track_num})...')
        except Exception:
            progress = None
    last_note = {'ts': 0.0}

    def on_progress(done, total):
        if quiet or hide_reading:
            return
        try:
            pct = int(done * 100 / total) if total else 0
            if progress is not None:
                progress.update(pct, heading=ADDON_NAME, message=f'Reading subtitle from the video... {done}/{total}')
            now = time.time()
            if done < total and now - last_note['ts'] >= 5.0:
                last_note['ts'] = now
                xbmcgui.Dialog().notification(ADDON_NAME, f'Reading subtitle from the video... {pct}%', ADDON_ICON, 2500)
        except Exception:
            pass

    text = ''
    try:
        _embedded_log(f"[EMBEDDED] track {track_num}: reading from the video...")
        mkv = mkv_remote.RemoteMkv(link)
        mkv.wait_rate_limit = True
        mkv.load()
        text = mkv.extract_track(track_num, progress=on_progress)
        _embedded_log(f"[EMBEDDED] track {track_num} read: chars={len(text)}, stats={mkv.last_stats}")
    except Exception as exc:
        _log_error(f"[EMBEDDED] extraction failed: {exc}")
        text = ''
    finally:
        try:
            if progress is not None:
                progress.close()
        except Exception:
            pass

    if text and '-->' in text:
        try:
            if not xbmcvfs.exists(folder + os.sep):
                xbmcvfs.mkdirs(folder + os.sep)
            _write_text_file(cache_path, text)
        except Exception:
            pass
        return text
    if notify_fail and not quiet and not hide_reading:
        xbmcgui.Dialog().notification(ADDON_NAME, 'Could not read the subtitle from the video.', xbmcgui.NOTIFICATION_ERROR, 5000)
    return ''


# ════════════════════════════════════════════════════════════════════
#  AUTO SYNC (match a downloaded subtitle to the embedded subtitle)
# ════════════════════════════════════════════════════════════════════
_AUTO_SYNC_TOLERANCE_OPTIONS = (0, 100, 200, 300, 400, 500)


def _auto_sync_enabled():
    if subtitle_sync is None:
        return False
    try:
        return bool(__addon__.getSettingBool('auto_sync_enabled'))
    except Exception:
        return False


def _auto_sync_notify(message, duration=3500):
    try:
        if bool(__addon__.getSettingBool('auto_sync_hide_notifications')):
            return
    except Exception:
        pass
    try:
        xbmcgui.Dialog().notification(ADDON_NAME, message, ADDON_ICON, duration)
    except Exception:
        pass


def _auto_sync_notify_playing(message, duration=3500):
    """End-of-sync toast only while the film is still playing.

    The background sync can finish after the player was stopped; a toast about
    a sync for a video that is no longer on screen is just noise.
    """
    try:
        if not xbmc.Player().isPlaying():
            return
    except Exception:
        return
    _auto_sync_notify(message, duration)


_auto_alive_miss = {'at': 0.0}
AUTO_ALIVE_GRACE_SECONDS = 0.6


def _auto_sync_mask_link(link):
    text = str(link or '')
    if '@' in text.split('|', 1)[0]:
        head, tail = text.split('@', 1)
        scheme = head.split('://', 1)[0] + '://' if '://' in head else ''
        text = scheme + '***@' + tail
    return text[:120]


def _auto_sync_playback_alive(raw_link, grace=False):
    """True while the player is still on the same file (auto sync runs for it).

    Kodi can report "not playing" or an unexpected playing file for a few ms
    while it switches the subtitle stream (setSubtitles) - exactly when the
    sync starts right after the subtitle is applied. So a negative answer is
    only trusted when it persists for AUTO_ALIVE_GRACE_SECONDS (grace=True, the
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
                try:
                    token = mkv_live.link_token(raw_link) if mkv_live is not None else ''
                except Exception:
                    token = ''
                alive = bool(token and token in cur)
        elif not base:
            alive = playing
        else:
            alive = playing
        if alive:
            _auto_alive_miss['at'] = 0.0
            return True
        if not grace:
            return False
        now = time.time()
        if not _auto_alive_miss['at']:
            _auto_alive_miss['at'] = now
            return True
        if now - _auto_alive_miss['at'] < AUTO_ALIVE_GRACE_SECONDS:
            return True
        try:
            xbmc.log('### [service.subtitles.substudio] - [AUTO_SYNC] playback gone: playing=%s cur=%s want=%s'
                     % (playing, _auto_sync_mask_link(cur), _auto_sync_mask_link(raw_link)), xbmc.LOGINFO)
        except Exception:
            pass
        return False
    except Exception:
        return False


def _auto_sync_tolerance_ms():
    try:
        index = __addon__.getSettingInt('auto_sync_tolerance')
    except Exception:
        index = 3
    if 0 <= index < len(_AUTO_SYNC_TOLERANCE_OPTIONS):
        return _AUTO_SYNC_TOLERANCE_OPTIONS[index]
    return 300


_AUTO_SYNC_ALT_LANG_OPTIONS = ('auto', 'off')
_AUTO_SYNC_ALT_LANGS = ('en', 'fr', 'es', 'de', 'it', 'pt', 'ru')
_AUTO_SYNC_ALT_PRIORITY = {'en': 70, 'fr': 65, 'es': 60, 'de': 55, 'it': 50, 'pt': 45, 'ru': 40}


def _auto_sync_alt_lang_mode():
    try:
        index = __addon__.getSettingInt('auto_sync_alt_lang')
    except Exception:
        index = 0
    # Auto uses the built-in language priority. Legacy forced-language
    # values now behave as Auto; old Off (index 8) stays Off.
    return 'off' if index in (1, 8) else 'auto'


def _auto_sync_read_text(path):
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
    return repair_mojibake(text).lstrip('\ufeff')


def _auto_sync_read_cache(path):
    try:
        if not xbmcvfs.exists(path):
            return ''
        handle = xbmcvfs.File(path)
        raw = handle.read()
        handle.close()
        text = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else (raw or '')
        return text if '-->' in text else ''
    except Exception:
        return ''


def _auto_sync_write_cache(path, text):
    try:
        folder = os.path.dirname(path)
        if not xbmcvfs.exists(folder + os.sep):
            xbmcvfs.mkdirs(folder + os.sep)
        _write_text_file(path, text)
    except Exception:
        pass


def _auto_sync_vfs_cache_path(link, track_num):
    token = ''
    try:
        if mkv_live is not None:
            token = mkv_live.link_token(link)
    except Exception:
        token = ''
    if not token:
        base = str(link or '').split('|', 1)[0].split('?', 1)[0]
        token = hashlib.sha1(base.encode('utf-8', 'ignore')).hexdigest()[:20]
    folder = os.path.join(
        xbmcvfs.translatePath(__addon__.getAddonInfo('profile')), 'embedded_cache')
    return os.path.join(folder, f"sync_vfs_{token}_t{track_num}.srt")


# An auto-sync offset needs a sample of cues, not the whole subtitle track:
# reading every cue pulled gigabytes of articles through side connections on a
# 4K remux while the film was playing. The cost is capped by BYTES (a release
# with 4 MB articles costs 4 MB per cue, not 700 KB), and the window starts
# near the playback position where the player's own articles are already warm.
_AUTO_SYNC_BYTE_BUDGET = 250 * 1024 * 1024
_AUTO_SYNC_MAX_CUES = 600
_AUTO_SYNC_MIN_CUES = 60
_AUTO_SYNC_MAX_WORKERS = 6


def _auto_sync_vfs_workers():
    try:
        base = int(mkv_live.default_workers())
    except Exception:
        base = _AUTO_SYNC_MAX_WORKERS
    return max(2, min(_AUTO_SYNC_MAX_WORKERS, base))


def _auto_sync_vfs_window(link, plan, near_playback=True):
    """(start_cue, max_cues) for one side read, capped at _AUTO_SYNC_BYTE_BUDGET bytes."""
    size = 0
    try:
        size = mkv_live.article_size(mkv_live.link_token(link))
    except Exception:
        size = 0
    if size <= 0:
        size = 1024 * 1024
    # ~1.3 articles are fetched per cue (a window can cross an article edge).
    cues = int(_AUTO_SYNC_BYTE_BUDGET // max(1, int(size * 1.3)))
    cues = max(_AUTO_SYNC_MIN_CUES, min(_AUTO_SYNC_MAX_CUES, cues))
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


def _auto_sync_cache_near_playback(text, margin_s=300.0):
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


def _auto_sync_extract_vfs(link, track_num, plan=None, start_cue=None, max_cues=None,
                           near_playback=True, use_cache=True):
    cache_path = _auto_sync_vfs_cache_path(link, track_num)
    if use_cache:
        cached = _auto_sync_read_cache(cache_path)
        if cached:
            if _auto_sync_cache_near_playback(cached):
                _embedded_log(f"[AUTO_SYNC] VFS cache hit for track {track_num}")
                return cached
            _embedded_log(f"[AUTO_SYNC] VFS cache ignored for track {track_num} (window from another playback position)")
    if mkv_live is None:
        return ''
    try:
        if plan is None:
            plan = mkv_live.ahead_points(link, track_num)
        if not plan:
            return ''
        if max_cues is None:
            start_cue, max_cues = _auto_sync_vfs_window(link, plan, near_playback=near_playback)
        text, stats = mkv_live.extract_ahead(link, track_num, plan=plan,
                                             workers=_auto_sync_vfs_workers(),
                                             max_cues=max_cues, start_cue=start_cue)
        _embedded_log(f"[AUTO_SYNC] VFS track {track_num} read: chars={len(text or '')}, stats={stats}")
        if text and '-->' in text:
            # Only the near-playback window is cached: the middle window used to
            # overwrite it, so the next run hit a mid-film cache and failed.
            if use_cache:
                try:
                    _auto_sync_write_cache(cache_path, text)
                except Exception:
                    pass
            return text
    except Exception as exc:
        _embedded_log(f"[AUTO_SYNC] VFS extraction failed: {exc}")
    return ''


def _auto_sync_is_sdh_name(name):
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


def _auto_sync_track_score(track):
    name = str(track.get('name') or '').lower()
    if 'forced' in name or 'commentary' in name:
        return -1
    try:
        cues = int(track.get('cues') or track.get('lines') or 0)
    except Exception:
        cues = 0
    if cues and cues < 8:
        return -1
    score = 100000 if not _auto_sync_is_sdh_name(name) else 0
    score += min(cues, 10000)
    return score


def _auto_sync_pick_tracks(tracks, require_index=False, limit=2):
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
        score = _auto_sync_track_score(track)
        if score < 0:
            continue
        seen.add(number)
        ranked.append((score, number))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [number for _score, number in ranked[:limit]]


def _auto_sync_summary(result, color=False):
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


def _auto_sync_variable_log(result):
    if not result.get('variable'):
        return ''
    segments = result.get('segments') or []
    try:
        low = float(result.get('shift_min_ms') or 0.0)
        high = float(result.get('shift_max_ms') or 0.0)
    except Exception:
        low = high = 0.0
    return ' variable=%dsegments shifts=%+.0f..%+.0fms' % (len(segments), low, high)


def _auto_sync_best_log(result):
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


def _auto_sync_p2p_playback_ms():
    try:
        return int(max(0.0, float(xbmc.Player().getTime() or 0.0)) * 1000.0)
    except Exception:
        return 0


def _auto_sync_embedded_p2p(path, raw_link, abort_fn=None):
    link_http = _embedded_http_link(raw_link)
    if not link_http:
        return 'p2p_no_embedded'
    target_text = _auto_sync_read_text(path)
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
        _embedded_log(f"[AUTO_SYNC] P2P probe failed: {exc}")
        return 'p2p_no_embedded'
    candidates = _auto_sync_pick_tracks(tracks, require_index=False, limit=3)
    if not candidates:
        _embedded_log('[AUTO_SYNC] P2P: no readable embedded SRT track')
        return 'p2p_no_embedded'
    by_num = {}
    for t in tracks:
        try:
            by_num[int(t.get('num') or 0)] = t
        except Exception:
            pass
    _embedded_log('[AUTO_SYNC] P2P track order: %s' % ', '.join(
        '%s "%s" (%s cues%s)' % (
            n, (by_num.get(n) or {}).get('name') or '?',
            (by_num.get(n) or {}).get('cues') or '?',
            ', sdh' if _auto_sync_is_sdh_name((by_num.get(n) or {}).get('name')) else '')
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
        now_ms = _auto_sync_p2p_playback_ms()
        window = (max(0, now_ms - back_ms), now_ms + ahead_ms)
        suffix = f' ({tag})' if tag else ''
        _auto_sync_notify_playing('Auto Sync: reading subtitle from video...', 2500)
        _embedded_log(
            f"[AUTO_SYNC] P2P track {track_num}: window read {window[0]:.0f}..{window[1]:.0f} ms "
            f"(max {max_cues} cues){suffix}"
        )
        try:
            reference_text = mkv.extract_track(track_num, time_window=window,
                                               max_cues=max_cues)
            _embedded_log(f"[AUTO_SYNC] P2P track {track_num} read: chars={len(reference_text or '')}, stats={mkv.last_stats}")
        except Exception as exc:
            _embedded_log(f"[AUTO_SYNC] P2P track {track_num} window read failed: {exc}")
            continue
        if abort_fn is not None and abort_fn():
            return 'aborted'
        if not reference_text or '-->' not in reference_text:
            continue
        try:
            result = subtitle_sync.sync_srt(target_text, reference_text,
                                            tolerance_ms=_auto_sync_tolerance_ms(),
                                            abort_fn=abort_fn)
        except Exception as exc:
            _embedded_log(f"[AUTO_SYNC] P2P align failed on track {track_num}: {exc}")
            continue
        _embedded_log(
            f"[AUTO_SYNC] P2P track={track_num} status={result.get('status')} "
            f"scale={float(result.get('scale', 1.0)):.6f} "
            f"shift={float(result.get('shift_ms', 0.0)):.0f}ms "
            f"score={float(result.get('score', 0.0)):.3f} cues={result.get('cues', 0)}"
            f"{_auto_sync_variable_log(result)}{_auto_sync_best_log(result)}"
        )
        if result.get('status') in ('synced', 'not_needed', 'aborted'):
            break
    if result is None:
        # every attempt failed before reaching the aligner (read errors)
        return 'p2p_no_embedded'
    if result.get('status') == 'aborted':
        return 'aborted'
    if result.get('status') == 'synced':
        try:
            _write_text_file(path, result.get('srt') or target_text)
        except Exception as exc:
            _log_error(f"[AUTO_SYNC] could not write synced subtitle: {exc}")
            return 'write_failed'
        detail = _auto_sync_summary(result)
        detail_color = _auto_sync_summary(result, color=True)
        message = 'Auto Sync: synced' + (f' ({detail_color})' if detail_color else '')
        _auto_sync_notify_playing(message, 3500)
        return 'synced'
    if result.get('status') == 'not_needed':
        _auto_sync_notify_playing('Auto Sync: timing already matches', 2500)
        return 'not_needed'
    return 'p2p_no_fit'


# Contiguous reference block for the auto-sync on full-file HTTP servers
# (EasyNews direct, AIO, debrid): wide window around the playback position.
# The sync fit needs CONSECUTIVE cues (the aligner pairs adjacent timing
# patterns; evenly spaced samples scored below the threshold), and these
# servers answer range reads freely, so the block can be wide. The manual
# embedded download (_extract_embedded_text) still reads the FULL track via
# its own cache file, so the two never mix.
AUTO_SYNC_HTTP_BACK_MS = 2 * 60 * 1000
AUTO_SYNC_HTTP_AHEAD_MS = 10 * 60 * 1000
AUTO_SYNC_HTTP_MAX_CUES = 250


def _auto_sync_extract_http_ref(link_http, track_num):
    """Contiguous embedded-track reference for Auto Sync on direct HTTP links."""
    folder, cache_path = _embedded_cache_path(link_http, track_num)
    # .ref2 = contiguous-window reference (v2): .ref files from the
    # even-sampled era must never be served (they break the sync fit).
    ref_cache = cache_path + '.ref2'
    try:
        if xbmcvfs.exists(ref_cache):
            fh = xbmcvfs.File(ref_cache)
            raw = fh.read()
            fh.close()
            cached = raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
            if cached and '-->' in cached:
                if _auto_sync_cache_near_playback(cached, margin_s=600.0):
                    _embedded_log(f"[AUTO_SYNC] reference cache hit for track {track_num}")
                    return cached
                _embedded_log(f"[AUTO_SYNC] reference cache ignored for track {track_num} (window from another position)")
    except Exception:
        pass
    try:
        now_ms = _auto_sync_p2p_playback_ms()
        window = (max(0, now_ms - AUTO_SYNC_HTTP_BACK_MS), now_ms + AUTO_SYNC_HTTP_AHEAD_MS)
        _embedded_log(f"[AUTO_SYNC] track {track_num}: reading {window[0] / 1000.0:.0f}..{window[1] / 1000.0:.0f} s (max {AUTO_SYNC_HTTP_MAX_CUES} cues)")
        mkv = mkv_remote.RemoteMkv(link_http)
        mkv.wait_rate_limit = True
        mkv.load()
        text = mkv.extract_track(track_num, time_window=window,
                                 max_cues=AUTO_SYNC_HTTP_MAX_CUES)
        _embedded_log(f"[AUTO_SYNC] track {track_num} reference read: chars={len(text or '')}, stats={mkv.last_stats}")
        if text and '-->' in text:
            try:
                xbmcvfs.mkdirs(folder)
                fh = xbmcvfs.File(ref_cache, 'w')
                fh.write(text.encode('utf-8') if isinstance(text, str) else text)
                fh.close()
            except Exception:
                pass
            return text
    except Exception as exc:
        _embedded_log(f"[AUTO_SYNC] reference read failed on track {track_num}: {exc}")
    return ''


def _auto_sync_embedded_file(path, raw_link, abort_fn=None):
    """Align the SRT at [path] to a readable embedded subtitle. Returns a status string."""
    if not _auto_sync_enabled():
        return 'disabled'
    if not path or not xbmcvfs.exists(path):
        return 'invalid'
    if abort_fn is not None and abort_fn():
        return 'aborted'
    if not _embedded_enabled():
        return 'disabled'
    link_http = _embedded_http_link(raw_link)
    vfs_link = '' if link_http else _embedded_vfs_link(raw_link)
    if not link_http and not vfs_link:
        _embedded_log('[AUTO_SYNC] no HTTP or Usenet VFS playing link; skipped')
        return 'no_video_link'
    if link_http and _embedded_http_is_p2p(link_http):
        return _auto_sync_embedded_p2p(path, raw_link, abort_fn=abort_fn)
    target_text = _auto_sync_read_text(path)
    if not target_text or '-->' not in target_text:
        return 'invalid'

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
            candidates = _auto_sync_pick_tracks(tracks, require_index=False)
        except Exception as exc:
            _embedded_log(f"[AUTO_SYNC] embedded probe failed: {exc}")
            return 'no_embedded'
        track_source = 'http'
    else:
        if mkv_live is None:
            return 'unavailable'
        try:
            info = mkv_live.probe(vfs_link)
            raw_tracks = info.get('tracks') or []
            ahead_ok = _embedded_vfs_ahead_enabled()
            # One track only: ahead extraction reads extra Usenet traffic per track.
            candidates = (_auto_sync_pick_tracks(raw_tracks, require_index=True, limit=1)
                          if ahead_ok else [])
            live_candidates = _auto_sync_pick_tracks(raw_tracks, require_index=False, limit=1)
            if not candidates:
                details = '; '.join(
                    '#%s %s cues=%s lines=%s' % (
                        t.get('num'), t.get('name') or '', t.get('cues'), t.get('lines'))
                    for t in raw_tracks
                )
                _embedded_log(f"[AUTO_SYNC] no indexed dialogue track; embedded tracks: {details or 'none'}")
                if live_candidates:
                    if not ahead_ok:
                        _embedded_log('[AUTO_SYNC] Usenet ahead read disabled; using live sync')
                    else:
                        _embedded_log(f"[AUTO_SYNC] VFS track {live_candidates[0]}: no index, using live sync")
                    return 'live_vfs:%d' % live_candidates[0]
                return 'no_embedded'
        except Exception as exc:
            _embedded_log(f"[AUTO_SYNC] VFS probe failed: {exc}")
            return 'no_embedded'
        track_source = 'vfs'

    if not candidates:
        _embedded_log('[AUTO_SYNC] no readable embedded dialogue subtitle track')
        return 'no_embedded'

    told_reading = False
    for track_num in candidates:
        if abort_fn is not None and abort_fn():
            return 'aborted'
        if not told_reading:
            told_reading = True
            _auto_sync_notify_playing('Auto Sync: reading subtitle from video...', 2500)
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
                _embedded_log(f"[AUTO_SYNC] VFS plan failed: {exc}")
                plan = None
            if plan:
                start_cue, max_cues = _auto_sync_vfs_window(vfs_link, plan, near_playback=True)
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
                _embedded_log('[AUTO_SYNC] sync window not confident; following the playback live')
                return 'live_vfs:%d' % track_num
            if label == 'http':
                link_http = _embedded_http_link(raw_link)
                reference_text = _auto_sync_extract_http_ref(link_http, track_num) \
                    if link_http else ''
                if not reference_text:
                    # Fallback to the (full-track) shared extractor.
                    reference_text = _extract_embedded_text(
                        track_num, raw_link, notify_fail=False, quiet=True)
            else:
                plan_i, start_i, cues_i = info
                reference_text = _auto_sync_extract_vfs(vfs_link, track_num, plan=plan_i,
                                                        start_cue=start_i, max_cues=cues_i,
                                                        use_cache=(label == 'near'))
            if abort_fn is not None and abort_fn():
                return 'aborted'
            if not reference_text or '-->' not in reference_text:
                continue
            try:
                result = subtitle_sync.sync_srt(
                    target_text, reference_text, tolerance_ms=_auto_sync_tolerance_ms(),
                    abort_fn=abort_fn)
            except Exception as exc:
                _embedded_log(f"[AUTO_SYNC] align failed on track {track_num}: {exc}")
                continue
            _embedded_log(
                f"[AUTO_SYNC] track={track_num} status={result.get('status')} "
                f"scale={float(result.get('scale', 1.0)):.6f} "
                f"shift={float(result.get('shift_ms', 0.0)):.0f}ms "
                f"score={float(result.get('score', 0.0)):.3f} cues={result.get('cues', 0)}"
                f"{_auto_sync_variable_log(result)}{_auto_sync_best_log(result)}"
            )
            if result.get('status') == 'aborted':
                return 'aborted'
            if result.get('status') == 'synced':
                try:
                    _write_text_file(path, result.get('srt') or target_text)
                except Exception as exc:
                    _log_error(f"[AUTO_SYNC] could not write synced subtitle: {exc}")
                    return 'write_failed'
                detail = _auto_sync_summary(result)
                detail_color = _auto_sync_summary(result, color=True)
                message = 'Auto Sync: synced' + (f' ({detail_color})' if detail_color else '')
                _auto_sync_notify_playing(message, 3500)
                return 'synced'
            if result.get('status') == 'not_needed':
                _auto_sync_notify_playing('Auto Sync: timing already matches', 2500)
                return 'not_needed'
            if track_source == 'vfs' and label == 'near' and len(passes) > 1:
                _embedded_log(f"[AUTO_SYNC] no confident match near playback; next step: {passes[1][0]}")
        if track_source == 'vfs':
            break

    if abort_fn is not None and abort_fn():
        return 'aborted'
    _auto_sync_notify_playing('Auto Sync: no confident match. Original timing kept.', 3500)
    return 'no_fit'


def _auto_sync_identity():
    """Video identity for finding another-language SRT on OpenSubtitles."""
    def info_label(name):
        try:
            return str(xbmc.getInfoLabel(name) or '').strip()
        except Exception:
            return ''

    junk = ('None', '', '0', 'VideoPlayer.TVShow.TMDbId', 'VideoPlayer.TMDbId', 'VideoPlayer.IMDBNumber')
    imdb_id = info_label('VideoPlayer.IMDBNumber') or info_label('ListItem.Property(imdb_id)')
    tmdb_id = info_label('VideoPlayer.TMDbId') or info_label('ListItem.Property(tmdb_id)')
    try:
        home = xbmcgui.Window(10000)
        if not imdb_id or str(imdb_id) in junk:
            imdb_id = home.getProperty('IMDb') or home.getProperty('imdb_id') or ''
        if not tmdb_id or str(tmdb_id) in junk:
            tmdb_id = home.getProperty('TMDb') or home.getProperty('tmdb_id') or ''
    except Exception:
        pass
    if str(imdb_id) in junk:
        imdb_id = ''
    if str(tmdb_id) in junk:
        tmdb_id = ''
    title = (info_label('VideoPlayer.TVShowTitle') or info_label('VideoPlayer.OriginalTitle')
             or info_label('VideoPlayer.Title'))
    season = info_label('VideoPlayer.Season')
    episode = info_label('VideoPlayer.Episode')
    year = info_label('VideoPlayer.Year') or info_label('ListItem.Year')
    match = re.search(r'(\d{4})', year or '')
    year = match.group(1) if match else ''
    is_tv = bool(season and season != '0')
    if not imdb_id and not tmdb_id and title:
        try:
            imdb_id = get_imdb_id_from_title(title, is_tv=is_tv, kodi_year=year) or ''
        except Exception:
            imdb_id = ''
    if imdb_id and not str(imdb_id).startswith('tt') and str(imdb_id).isdigit():
        imdb_id = 'tt%s' % imdb_id
    return {
        'imdb': imdb_id, 'tmdb': tmdb_id, 'title': title,
        'season': season, 'episode': episode, 'year': year,
    }


def _auto_sync_release_tokens(text):
    return set(re.findall(r'[a-z0-9]+', str(text or '').lower()))


def _auto_sync_os_candidates(identity, exclude_lang, mode, raw_link='', target_url=''):
    """Other-language SRT candidates from OpenSubtitles, best release match first."""
    if mode == 'off' or not identity:
        return []
    imdb_id = str(identity.get('imdb') or '')
    if not imdb_id:
        return []
    allowed = list(_AUTO_SYNC_ALT_LANGS) if mode == 'auto' else []
    imdb_clean = imdb_id.replace('tt', '')
    season = str(identity.get('season') or '')
    episode = str(identity.get('episode') or '')
    if season and episode and season != '0':
        query_path = f"episode-{episode}/imdbid-{imdb_clean}/season-{season}"
    else:
        query_path = f"imdbid-{imdb_clean}"
    os_url = f"https://rest.opensubtitles.org/search/{query_path}"
    try:
        response = requests.get(os_url, headers={'User-Agent': 'HotSubtitlesV1'}, timeout=min(12.0, RACE_TIMEOUT))
        data = response.json() if response.ok else []
    except Exception as exc:
        _embedded_log(f"[AUTO_SYNC] alternative SRT search failed: {exc}")
        return []
    if not isinstance(data, list):
        return []

    video_name = _embedded_release_prop() or _embedded_release_name(raw_link) or str(identity.get('title') or '')
    video_tokens = _auto_sync_release_tokens(video_name)
    target_tail = ''
    if target_url:
        try:
            target_tail = str(target_url).rstrip('/').rsplit('/', 1)[-1]
        except Exception:
            target_tail = ''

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
        if lang not in allowed or lang == exclude_lang:
            continue
        file_name = str(item.get('SubFileName') or '').strip()
        fmt = str(item.get('SubFormat') or '').strip().lower()
        low_name = file_name.lower()
        if low_name.endswith(('.sub', '.idx', '.ass', '.ssa', '.vtt', '.sup')):
            continue
        if fmt and 'srt' not in fmt and not low_name.endswith('.srt'):
            continue
        url = f"https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/{file_id}"
        if url in seen or url == target_url:
            continue
        if target_tail and str(file_id) == target_tail:
            continue
        seen.add(url)

        release_text = '%s %s' % (item.get('MovieReleaseName') or '', file_name)
        release_tokens = _auto_sync_release_tokens(release_text)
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
            'url': url, 'lang': lang, 'file_name': file_name,
            'score': score, 'release_match': release_score,
        })
    candidates.sort(key=lambda item: (-item['score'], item['lang'], item['file_name']))
    return candidates[:6]


def _auto_sync_download_ref(url):
    try:
        response = requests.get(url, timeout=12, headers=HEADERS)
        if not response.ok:
            return ''
        content = response.content or b''
        if not content or len(content) > 4 * 1024 * 1024 or b'<html' in content[:2048].lower():
            return ''
        text = None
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
        return repair_mojibake(text).lstrip('\ufeff')
    except Exception:
        return ''


def _auto_sync_cross_srt_file(path, raw_link, exclude_lang='', target_url='', abort_fn=None):
    """Align the downloaded SRT to another-language SRT from OpenSubtitles."""
    if not _auto_sync_enabled():
        return 'disabled'
    mode = _auto_sync_alt_lang_mode()
    if mode == 'off':
        return 'alt_off'
    if abort_fn is not None and abort_fn():
        return 'aborted'
    if not path or not xbmcvfs.exists(path):
        return 'invalid'
    target_text = _auto_sync_read_text(path)
    if not target_text or '-->' not in target_text:
        return 'invalid'
    identity = _auto_sync_identity()
    if not identity.get('imdb'):
        _embedded_log('[AUTO_SYNC] alternative SRT: no IMDb/TMDb id for this video')
        return 'no_identity'

    candidates = _auto_sync_os_candidates(identity, exclude_lang, mode, raw_link, target_url)
    if not candidates:
        _embedded_log('[AUTO_SYNC] alternative SRT: no matching candidate found')
        return 'no_alt_srt'
    _embedded_log(f"[AUTO_SYNC] alternative SRT: {len(candidates)} candidate(s), mode={mode}")
    told_trying = False
    for candidate in candidates[:4]:
        if abort_fn is not None and abort_fn():
            return 'aborted'
        if not told_trying:
            told_trying = True
            _auto_sync_notify_playing('Auto Sync: no embedded SRT. Trying another SRT...', 3500)
        ref_text = _auto_sync_download_ref(candidate['url'])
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
                target_text, ref_text, tolerance_ms=_auto_sync_tolerance_ms(), strict=True,
                abort_fn=abort_fn)
        except Exception as exc:
            _embedded_log(f"[AUTO_SYNC] alternative SRT align error: {exc}")
            continue
        _embedded_log(
            f"[AUTO_SYNC] alt lang={candidate['lang']} cues={len(ref_cues)} "
            f"status={result.get('status')} scale={float(result.get('scale', 1.0)):.6f} "
            f"shift={float(result.get('shift_ms', 0.0)):.0f}ms score={float(result.get('score', 0.0)):.3f}"
            f"{_auto_sync_variable_log(result)}{_auto_sync_best_log(result)}"
        )
        if result.get('status') == 'aborted':
            return 'aborted'
        if result.get('status') == 'synced':
            try:
                _write_text_file(path, result.get('srt') or target_text)
            except Exception as exc:
                _log_error(f"[AUTO_SYNC] could not write alternative-synced subtitle: {exc}")
                return 'write_failed'
            detail_color = _auto_sync_summary(result, color=True)
            message = ('Auto Sync: synced from [B][COLOR orange]%s[/COLOR][/B] SRT'
                       % _get_lang_name(candidate['lang']))
            if detail_color:
                message += f' ({detail_color})'
            _auto_sync_notify_playing(message, 3500)
            return 'synced_from_srt'
        if result.get('status') == 'not_needed':
            _auto_sync_notify_playing(
                'Auto Sync: timing matches [B][COLOR orange]%s[/COLOR][/B] SRT'
                % _get_lang_name(candidate['lang']), 2500)
            return 'not_needed_from_srt'

    if abort_fn is not None and abort_fn():
        return 'aborted'
    _auto_sync_notify_playing('Auto Sync: no confident match. Original timing kept.', 3500)
    return 'no_fit'


def _auto_sync_live_vfs_worker(track_num, playing_link, dest_path, temp_path, safe_name,
                               robot_on, robot_idx, normalized_lcode, chosen_lang,
                               needs_translation, is_local):
    """Live sync for an unindexed Usenet subtitle: collect cues and retime in steps."""
    if subtitle_sync is None or mkv_live is None:
        return 'live_unavailable'
    link = _embedded_vfs_link(playing_link)
    if not link:
        return 'live_unavailable'
    target_text = _auto_sync_read_text(dest_path)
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
            cur_file = ''
            try:
                cur_file = str(player.getPlayingFile() or '')
            except Exception:
                cur_file = ''
            if token and cur_file:
                # Same VFS link is playing (even if isPlaying() blips during a
                # subtitle switch): alive.
                return token in cur_file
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

    cache_file = _embedded_vfs_cache_file(link, track_num)
    if not _still_playing():
        # Playback already stopped: do not open the side reader at all.
        return 'aborted'
    follower = mkv_live.Follower(link, track_num, plan=plan, limit_fn=limit_fn,
                                 player_time_fn=player_time_fn, total_time_fn=total_time_fn,
                                 cache_file=cache_file)
    done_marker = dest_path + '.done'
    try:
        if os.path.exists(done_marker):
            os.remove(done_marker)
    except Exception:
        pass
    seeded = follower.load_cache()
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

    translate = bool(needs_translation and robot_on)
    robot_off_notice = bool(needs_translation and not robot_on and not is_local)
    source_ready = threading.Event()
    published_srt = ''
    published_any = False
    applied_result = None
    status = 'live_no_fit'
    frozen = False
    translation_started = False
    robot_notice_shown = False
    local_notice_shown = False
    first_fit_toast = False
    fallback_deadline = None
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

    def notify(message, duration=3500):
        try:
            xbmcgui.Dialog().notification(ADDON_NAME, message, ADDON_ICON, duration)
        except Exception:
            pass

    def write_active(text, activate=True):
        _write_text_file(dest_path, text)
        try:
            _write_text_file(temp_path, text)
        except Exception:
            pass
        if activate:
            try:
                if xbmc.getCondVisibility('Player.HasVideo'):
                    player.setSubtitles(temp_path)
            except Exception:
                pass

    def start_translation():
        nonlocal translation_started, frozen
        if translation_started or not translate:
            return
        translation_started = True
        frozen = True
        try:
            _write_text_file(done_marker, 'done\n')
        except Exception:
            pass
        source_ready.set()
        # The source is already a complete downloaded SRT, not a live-growing
        # subtitle from the video, so translate it in normal full batches.
        _spawn_robot_translation(robot_idx, safe_name, source_ready, chosen_lang, progressive=False)

    def publish(text, activate=True, start_translate=True):
        nonlocal published_any, published_srt, robot_notice_shown, local_notice_shown
        if published_srt == text and published_any:
            return
        write_active(text, activate=activate)
        published_any = True
        published_srt = text
        if robot_off_notice and not robot_notice_shown:
            robot_notice_shown = True
            notify(f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated. Robot stopped!', 4000)
        if start_translate and translate and not translation_started:
            start_translation()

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
            # Do not reload the active subtitle for small refinements that are
            # inside the chosen tolerance; keep the first good correction.
            threshold = max(150.0, float(_auto_sync_tolerance_ms()))
            return max(start_diff, end_diff) >= threshold
        except Exception:
            return True

    def apply_result(result, ref_cues, ref_span, final=False):
        nonlocal applied_result, status, fallback_deadline, first_fit_toast
        state = result.get('status')
        _embedded_log(
            f"[AUTO_SYNC] live track={track_num} ref_cues={ref_cues} "
            f"ref_span={int(ref_span / 1000)}s status={state} "
            f"scale={float(result.get('scale', 1.0)):.6f} "
            f"shift={float(result.get('shift_ms', 0.0)):.0f}ms "
            f"score={float(result.get('score', 0.0)):.3f} "
            f"margin={float(result.get('margin', 0.0)):.3f} "
            f"part_ref={result.get('partial_reference')}"
            f"{_auto_sync_variable_log(result)}{_auto_sync_best_log(result)}"
        )
        if state == 'synced':
            if not should_update(result):
                return
            applied_result = result
            status = 'live_synced'
            fallback_deadline = None
            synced_srt = result.get('srt') or target_text
            publish(synced_srt, activate=not final, start_translate=not final)
            detail = _auto_sync_summary(result)
            detail_color = _auto_sync_summary(result, color=True)
            if not first_fit_toast and not final:
                first_fit_toast = True
                _auto_sync_notify(
                    'Auto Sync: live synced' + (f' ({detail_color})' if detail_color else ''), 3500)
            _embedded_log(f"[AUTO_SYNC] live applied track={track_num} detail={detail} final={final}")
        elif state == 'not_needed':
            if not published_any:
                publish(target_text, activate=not final, start_translate=not final)
                status = 'live_not_needed'
                if not final:
                    _auto_sync_notify('Auto Sync: live timing already matches', 2500)
        else:
            if not published_any:
                if translate:
                    if fallback_deadline is None:
                        fallback_deadline = time.time() + 20.0
                else:
                    publish(target_text, activate=not final, start_translate=False)
                    fallback_deadline = None
            elif translate and not translation_started and fallback_deadline is None:
                start_translation()

    completed = False
    try:
        follower.open(start_sec)
        _embedded_log(f"[AUTO_SYNC] live track {track_num}: following from {start_sec:.0f}s "
                      f"(cached blocks={seeded}, prefetch={int((plan.get('prefetch') or 0) / 1048576)}MB)")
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
                    _embedded_log(f"[AUTO_SYNC] live track {track_num}: read problem, retrying ({exc})")
                time.sleep(0.3)
                continue
            if not _still_playing():
                break
            now = time.time()
            if fallback_deadline is not None and now >= fallback_deadline and not published_any:
                publish(target_text, activate=True, start_translate=True)
                fallback_deadline = None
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
                ready = (not frozen and ref_srt and ref_cues >= subtitle_sync.PARTIAL_REF_MIN_CUES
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
                            target_text, ref_srt, tolerance_ms=_auto_sync_tolerance_ms(),
                            abort_fn=_sync_abort)
                    except Exception as exc:
                        _embedded_log(f"[AUTO_SYNC] live align error: {exc}")
                        result = None
                    if result is not None:
                        apply_result(result, ref_cues, ref_span, final=False)
                    follower.changed = False
                elif frozen:
                    follower.changed = False
            if follower.done:
                completed = True
                break
            if follower.new_blocks and now - last_save >= 10.0:
                follower.save_cache()
                last_save = now
            time.sleep(0.25)
    except Exception as exc:
        _log_error(f"[AUTO_SYNC] live worker failed: {exc}")
    finally:
        if not frozen:
            try:
                ref_srt = follower.srt()
                if ref_srt:
                    ref_parsed = subtitle_sync.parse_srt(ref_srt)
                    ref_cues = len(ref_parsed)
                    ref_span = (ref_parsed[-1]['end'] - ref_parsed[0]['start']) if ref_parsed else 0
                    if (ref_cues >= subtitle_sync.PARTIAL_REF_MIN_CUES and
                            ref_span >= subtitle_sync.PARTIAL_REF_MIN_SPAN_MS and
                            (last_attempt == 0.0 or ref_cues > last_attempt_cues)):
                        # Same reference as the last attempt: nothing new to
                        # align, skip the expensive full sync (it ran after stop
                        # and held the stream open for another minute).
                        result = subtitle_sync.sync_srt(
                            target_text, ref_srt, tolerance_ms=_auto_sync_tolerance_ms(),
                            abort_fn=_sync_abort)
                        apply_result(result, ref_cues, ref_span, final=True)
            except Exception as exc:
                _embedded_log(f"[AUTO_SYNC] live final align error: {exc}")
        if not published_any:
            publish(target_text, activate=False, start_translate=False)
        if is_local and not local_notice_shown and status not in ('live_synced', 'live_not_needed'):
            local_notice_shown = True
            notify(f'Local subtitle [B][COLOR orange]{_get_lang_name(chosen_lang)}[/COLOR][/B] activated!', 3000)
        if robot_off_notice and not robot_notice_shown:
            robot_notice_shown = True
            notify(f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated. Robot stopped!', 4000)
        try:
            follower.save_cache()
        except Exception:
            pass
        try:
            follower.close()
        except Exception:
            pass
        try:
            _write_text_file(done_marker, 'done\n')
        except Exception:
            pass
        count = follower.block_count()
        _embedded_log(f"[AUTO_SYNC] live track {track_num} stopped: status={status} "
                      f"blocks={count}, completed={completed}, "
                      f"elapsed={round(time.time() - started_at, 1)}s")
    return status


def _auto_sync_download_worker(dest_path, temp_path, raw_link, safe_name, robot_on, robot_idx,
                               normalized_lcode, chosen_lang, activate_done, needs_translation,
                               is_local=False, target_url=''):
    """Run auto sync in the background, then publish, activate and translate."""
    try:
        activate_done.wait(2.0)
    except Exception:
        pass
    status = 'error'

    def _alive():
        # grace: a brief "not playing" blip (subtitle stream switch) must not
        # abort an alignment that is already running.
        return _auto_sync_playback_alive(raw_link, grace=True)

    def _abort():
        # abort_fn contract (embedded/cross/sync): True = give up now.
        return not _alive()

    try:
        if not _auto_sync_playback_alive(raw_link):
            # Player was stopped before the sync began: no download, no sync,
            # no toast/activation for a video that is not on screen.
            _embedded_log('[AUTO_SYNC] playback already stopped; auto sync skipped')
            status = 'stopped'
        else:
            status = _auto_sync_embedded_file(dest_path, raw_link, abort_fn=_abort)
            if status == 'aborted' or (status not in ('synced', 'not_needed') and _abort()):
                status = 'aborted'
            elif status.startswith('live_vfs:'):
                try:
                    track_num = int(status.split(':', 1)[1])
                except Exception:
                    track_num = 0
                status = _auto_sync_live_vfs_worker(
                    track_num, raw_link, dest_path, temp_path, safe_name,
                    robot_on, robot_idx, normalized_lcode, chosen_lang,
                    needs_translation, is_local)
            elif status in ('no_embedded', 'no_video_link', 'p2p_skipped',
                            'p2p_no_embedded', 'p2p_no_fit', 'disabled_vfs',
                            'no_fit'):
                if _auto_sync_alt_lang_mode() != 'off':
                    status = _auto_sync_cross_srt_file(
                        dest_path, raw_link, exclude_lang=normalized_lcode,
                        target_url=target_url, abort_fn=_abort)
    except Exception as exc:
        _log_error(f"[AUTO_SYNC] background error: {exc}")
    _embedded_log(f"[AUTO_SYNC] background result={status}")
    if status in ('live_synced', 'live_not_needed', 'live_no_fit'):
        # The live worker already publishes updates in place, starts translation
        # when needed, and shows its own notices.
        return
    if status in ('aborted', 'stopped') or not _alive():
        # Playback ended meanwhile: never publish/activate/translate for a
        # video that is no longer playing.
        return
    try:
        published = _auto_sync_read_text(dest_path)
        if published:
            _write_text_file(temp_path, published)
        else:
            xbmcvfs.copy(dest_path, temp_path)
    except Exception:
        try:
            xbmcvfs.copy(dest_path, temp_path)
        except Exception as exc:
            _log_error(f"[AUTO_SYNC] could not publish subtitle: {exc}")
    source_ready = threading.Event()
    try:
        player = xbmc.Player()
        same = True
        try:
            now_playing = player.getPlayingFile()
            if now_playing and raw_link and now_playing != raw_link:
                same = False
        except Exception:
            pass
        if same:
            player.setSubtitles(temp_path)
    except Exception:
        pass
    finally:
        source_ready.set()
    if is_local:
        if status not in ('synced', 'not_needed', 'no_fit', 'embedded_unindexed'):
            try:
                xbmcgui.Dialog().notification(
                    ADDON_NAME,
                    f'Local subtitle [B][COLOR orange]{_get_lang_name(chosen_lang)}[/COLOR][/B] activated!',
                    ADDON_ICON, 3000)
            except Exception:
                pass
        return
    if needs_translation:
        if robot_on:
            _spawn_robot_translation(robot_idx, safe_name, source_ready, chosen_lang)
        else:
            try:
                xbmcgui.Dialog().notification(
                    ADDON_NAME,
                    f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated. Robot stopped!',
                    ADDON_ICON, 4000)
            except Exception:
                pass
            _log_debug(f"Language is OK ({normalized_lcode}), but robot setting is off, so no translation.")
    else:
        _log_debug(f"Language is already OK ({normalized_lcode}), no translation needed.")


# ════════════════════════════════════════════════════════════════════
#  SEARCH
# ════════════════════════════════════════════════════════════════════
def search():
    global RACE_STATE, RACE_TIMEOUT
    RACE_STATE["finished"] = False
    base_url = 'https://sub.wyzie.io/search'
    OSV3_MANIFEST = 'https://opensubtitles-v3.strem.io/manifest.json'

    try: source_opt = __addon__.getSettingInt('subtitle_source')
    except Exception: source_opt = 3

    if source_opt == 3: 
        RACE_TIMEOUT = 15.0
    else: 
        RACE_TIMEOUT = 25.0

    p = dict(parse_qsl(sys.argv[2].lstrip('?'))) if len(sys.argv) > 2 else {}

    junk_ids = ('None', '', '0', 'VideoPlayer.TVShow.TMDbId', 'VideoPlayer.TMDbId', 'VideoPlayer.IMDBNumber')

    # ── MANUAL SEARCH MODE (user types in Kodi's built-in search field) ──
    if p.get('searchstring'):
        dialog = xbmcgui.Dialog()
        search_query = p.get('searchstring').strip()
        if not search_query:
            xbmcplugin.endOfDirectory(HANDLE)
            return

        media_idx = dialog.select(f'Search "{search_query}" as:', ['Movie', 'TV Series'])
        if media_idx < 0:
            xbmcplugin.endOfDirectory(HANDLE)
            return
        is_tv = (media_idx == 1)

        s = None
        e = None
        if is_tv:
            s_inp = dialog.input('Season (default 1):', type=xbmcgui.INPUT_ALPHANUM)
            s = s_inp.strip() if (s_inp and s_inp.strip().isdigit()) else '1'
            e_inp = dialog.input('Episode (default 1):', type=xbmcgui.INPUT_ALPHANUM)
            e = e_inp.strip() if (e_inp and e_inp.strip().isdigit()) else '1'

        video_title = search_query
        kodi_year = None
        imdb_id = None
        tmdb_id = None

        tmdb_type = "tv" if is_tv else "movie"
        try:
            r = requests.get(f"{BASE_URL_TMDB}/search/{tmdb_type}", params={"api_key": TMDB_API_KEY, "query": search_query}, timeout=RACE_TIMEOUT)
            tmdb_results = r.json().get('results', [])
        except:
            tmdb_results = []

        if tmdb_results:
            choices = []
            for res in tmdb_results:
                name = res.get('title') or res.get('name', 'Unknown')
                year = (res.get('release_date') or res.get('first_air_date') or '')[:4]
                lang = res.get('original_language', '').upper()
                choices.append(f"{name} ({year}) [{lang}]")
            sel = dialog.select('Select the correct match:', choices)
            if sel >= 0:
                best = tmdb_results[sel]
                tmdb_id = best['id']
                video_title = best.get('title') or best.get('name', search_query)
                try:
                    ext_r = requests.get(f"{BASE_URL_TMDB}/{tmdb_type}/{tmdb_id}/external_ids", params={"api_key": TMDB_API_KEY}, timeout=RACE_TIMEOUT).json()
                    imdb_id = ext_r.get('imdb_id')
                except:
                    pass

        v_id = imdb_id or str(tmdb_id) if tmdb_id else None
        if not v_id:
            dialog.ok('No results', 'Could not find an ID for subtitle search.')
            xbmcplugin.endOfDirectory(HANDLE)
            return

    else:
        # ── Auto-detection from player ──
        tmdb_id = xbmc.getInfoLabel("ListItem.Property(tmdb_id)") or xbmc.getInfoLabel("VideoPlayer.TMDbId")
        imdb_id = xbmc.getInfoLabel("VideoPlayer.IMDBNumber") or xbmc.getInfoLabel("ListItem.Property(imdb_id)")

        home_window = xbmcgui.Window(10000)
        if not imdb_id or str(imdb_id) in junk_ids:
            imdb_id = home_window.getProperty("IMDb") or home_window.getProperty("imdb_id")
        if not tmdb_id or str(tmdb_id) in junk_ids:
            tmdb_id = home_window.getProperty("TMDb") or home_window.getProperty("tmdb_id")

        s = xbmc.getInfoLabel("VideoPlayer.Season")
        e = xbmc.getInfoLabel("VideoPlayer.Episode")
        video_title = xbmc.getInfoLabel("VideoPlayer.TVShowTitle") or xbmc.getInfoLabel("VideoPlayer.OriginalTitle") or xbmc.getInfoLabel("VideoPlayer.Title")

        kodi_year = xbmc.getInfoLabel("VideoPlayer.Year") or \
                    xbmc.getInfoLabel("ListItem.Year") or \
                    xbmc.getInfoLabel("ListItem.Premiered")

        if not kodi_year or len(str(kodi_year)) < 4: kodi_year = home_window.getProperty("ListItem.Year")
        if kodi_year and len(str(kodi_year)) >= 4: kodi_year = str(kodi_year)[:4]
        else: kodi_year = None

        try:
            raw_link = xbmc.Player().getPlayingFile()
            file_path = unquote(raw_link)
            _log_debug(f"Checking file link for clues: {raw_link}")
            _embedded_start_probe(raw_link)

            if not imdb_id or str(imdb_id) in junk_ids:
                match_imdb = re.search(r'(?:media_id|imdb|imdb_id|title)=([^&]+)', file_path, re.IGNORECASE)
                if match_imdb and match_imdb.group(1).startswith('tt'):
                    imdb_id = match_imdb.group(1)
                    _log_debug(f"IMDb ID extracted instantly directly from video link: {imdb_id}")

            if not kodi_year:
                match_y = re.search(r'[\(\.\s](\d{4})[\)\.\s]', file_path)
                if match_y:
                    kodi_year = match_y.group(1)
                    _log_debug(f"The year {kodi_year} was extracted from the filename.")

            if "au" in file_path.lower() and "au" not in video_title.lower():
                if re.search(r'[\.\s_]au[\.\s_]', file_path, re.IGNORECASE):
                    video_title += " AU"
                    _log_debug("Automatically added 'AU' suffix from the filename.")
        except Exception as ex:
            _log_debug(f"Filename processing error: {ex}")

        if str(tmdb_id) in junk_ids: tmdb_id = None
        if str(imdb_id) in junk_ids: imdb_id = None
        if imdb_id and not str(imdb_id).startswith('tt') and str(imdb_id).isdigit(): imdb_id = f"tt{imdb_id}"

        v_id = imdb_id or tmdb_id
        if not v_id and video_title:
            fetched = get_imdb_id_from_title(video_title, is_tv=bool(s and s != "0"), kodi_year=kodi_year)
            if fetched: v_id = imdb_id = fetched

        if not v_id and not video_title:
            xbmcplugin.endOfDirectory(HANDLE)
            return

    try: l_code = LANGS[__addon__.getSettingInt('subs_languages')]
    except Exception: l_code = "ro"

    robot_activat = __addon__.getSettingBool('robot_activat')
    show_all = __addon__.getSettingBool('show_all_langs')
    filter_sdh = __addon__.getSettingBool('filter_sdh')
    wyzie_api_key = __addon__.getSetting('wyzie_api_key').strip()

    if source_opt == 0 and not wyzie_api_key:
        xbmcgui.Dialog().notification(ADDON_NAME, 'Missing Wyzie key! Add it in settings.', xbmcgui.NOTIFICATION_ERROR, 5000)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return

    all_results = []
    saved_matches = _find_saved_subtitle(imdb_id, tmdb_id, video_title, s, e)
    local_seen = set()
    for saved_path, saved_name in saved_matches:
        if saved_path in local_seen: continue
        local_seen.add(saved_path)
        all_results.append({
            'language_name': f'[B][COLOR yellow]LOCAL[/COLOR][/B]',
            'filename': saved_name,
            'url': saved_path,
            'l_code': l_code,
            'api_filename': saved_name,
            'is_chosen': True,
            'is_local': True,
            'is_sdh': False
        })

    sdh_pattern = re.compile(r'(?:^|[^a-z0-9])(sdh|cc|hi|hearing[\s_]*impaired)(?:[^a-z0-9]|$)', re.IGNORECASE)

    def fetch_wyzie(search_params):
        results = []
        try:
            search_params['source'] = 'all'
            if 'language' in search_params: del search_params['language']
            
            _log_debug(f"[WYZIE] Single API call: {base_url}?{urlencode(search_params)}")
            r = requests.get(base_url, params=search_params, headers=HEADERS, timeout=RACE_TIMEOUT)
            
            if not r.ok: 
                _log_debug(f"[WYZIE] API returned error code: {r.status_code}")
                return results
            
            for sub in r.json():
                t_code = sub.get('language', 'en')
                t_code_norm = NORM.get(t_code.lower(), t_code.lower())
                
                url = sub.get('url', '')
                if not url: continue
                
                raw_fname = sub.get('release') or sub.get('fileName') or 'sub.srt'
                clean_release = re.split(r'<br\s*/?>|\n', raw_fname, flags=re.IGNORECASE)[0]
                clean_release = re.sub(r'[\\/*?:"<>|]', '', clean_release).strip()
                if not clean_release.lower().endswith('.srt'): clean_release += '.srt'
                
                source_dynamic = sub.get('source', 'api').upper()
                fname_display = f"{clean_release} [B][COLOR FFB048B5][WZ][/COLOR][/B] [B][COLOR FF00BFFF][{source_dynamic}][/COLOR][/B]"
                
                check_str = f"{raw_fname} {url} {sub.get('id','')}".lower()
                is_sdh = sub.get('isHearingImpaired', False) or sub.get('hearing_impaired', False) or bool(sdh_pattern.search(check_str))

                try: dl_count = int(sub.get('downloadCount') or 0)
                except: dl_count = 0
                    
                w_rating = 0.0
                if dl_count >= 50000: w_rating = 10.0
                elif dl_count >= 10000: w_rating = 8.0
                elif dl_count >= 2000: w_rating = 6.0
                elif dl_count >= 500: w_rating = 4.0
                elif dl_count >= 50: w_rating = 2.0
                
                results.append({
                    'language_name': _get_lang_name(t_code_norm),
                    'filename': fname_display,
                    'url': url,
                    'l_code': t_code,
                    'l_code_norm': t_code_norm,
                    'api_filename': clean_release,
                    'is_local': False,
                    'is_sdh': is_sdh,
                    'rating': w_rating
                })
        except Exception as e:
            _log_debug(f"[WYZIE] NETWORK OR JSON PARSE ERROR: {e}")
        return results

    def wyzie_worker():
        bp = {'key': wyzie_api_key}
        if v_id: bp['id'] = v_id
        elif video_title: bp['title'] = video_title
        if s and s != "0": bp['season'] = s; bp['episode'] = e

        raw_list = fetch_wyzie(bp)
        target_norm = NORM.get(l_code, l_code)
        
        final_results = []
        for r in raw_list:
            r_lang = r['l_code_norm']
            is_target = (r_lang == target_norm)
            is_fallback = (r_lang == 'en' and l_code != 'en')

            if show_all or is_target or is_fallback:
                r['is_chosen'] = is_target
                final_results.append(r)
                
        _log_debug(f"[WYZIE] Filtered {len(final_results)} local results out of {len(raw_list)} total.")
        return final_results

    def os_worker():
        nonlocal s, e, video_title, imdb_id, l_code, show_all
        results = []
        try:
            current_imdb_id = imdb_id
            if s and s != '0' and not current_imdb_id and video_title:
                current_imdb_id = get_imdb_id_from_title(video_title, is_tv=True)
            if not current_imdb_id: return results

            imdb_clean = current_imdb_id.replace('tt', '')
            if s and e and str(s) != '0':
                query_path = f"episode-{e}/imdbid-{imdb_clean}/season-{s}"
            else:
                query_path = f"imdbid-{imdb_clean}"

            seen_urls = set()
            os_headers = {'User-Agent': 'HotSubtitlesV1'}

            # --- A SINGLE DIRECT GLOBAL QUERY ---
            os_url = f"https://rest.opensubtitles.org/search/{query_path}"
            _log_debug(f"[OS REST] Single global API query: {os_url}")
            
            try:
                r = requests.get(os_url, headers=os_headers, timeout=RACE_TIMEOUT)
                if r.ok:
                    data = r.json()
                    if isinstance(data, list):
                        for item in data:
                            file_id = item.get('IDSubtitleFile')
                            if not file_id: continue
                            
                            url = f"https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/{file_id}"
                            if url in seen_urls: continue
                            seen_urls.add(url)

                            sub_lang_raw = item.get('ISO639', 'en')
                            sub_l_code = NORM.get(sub_lang_raw, sub_lang_raw)
                            
                            is_target = (sub_l_code == NORM.get(l_code, l_code))
                            is_fallback = (sub_l_code == 'en' and l_code != 'en')

                            # Instant filtering according to XML setting (Only target/EN or All)
                            if not (show_all or is_target or is_fallback): 
                                continue

                            raw_fname = item.get('SubFileName', 'subtitle.srt')
                            hi_flag = str(item.get('SubHearingImpaired', '0')) == '1'
                            rating = str(item.get('SubRating', '0.0'))
                            
                            nick = item.get('UserNickName') or ""
                            trans = item.get('SubTranslator') or ""
                            rank = item.get('UserRank') or ""
                            dl_count = item.get('SubDownloadsCnt', '0')

                            author_parts = []
                            if nick: author_parts.append(nick)
                            if trans: author_parts.append(trans)
                            uploader = " / ".join(author_parts) if author_parts else ""

                            fname_display = f"{raw_fname} [B][COLOR FFB048B5][OS][/COLOR][/B]"
                            is_sdh = hi_flag or bool(sdh_pattern.search(f"{raw_fname} {url} {file_id}".lower()))

                            if uploader:
                                rank_low = rank.lower()
                                r_color = "orange" if "trusted" in rank_low or "platinum" in rank_low else "lime" if "admin" in rank_low or "gold" in rank_low or "vip" in rank_low else "orange"
                                rank_str = f" [COLOR {r_color}]({rank})[/COLOR]" if rank else ""
                                fname_display += f" [COLOR gray] - by [B][COLOR FF00BFFF]{uploader}[/COLOR]{rank_str}[/B][/COLOR]"

                            if dl_count and dl_count != '0':
                                fname_display += f" [COLOR yellow]({dl_count} dls)[/COLOR]"

                            results.append({
                                'language_name': _get_lang_name(sub_l_code),
                                'filename': fname_display,
                                'url': url,
                                'l_code': sub_l_code,
                                'api_filename': raw_fname,
                                'is_chosen': is_target,
                                'is_local': False,
                                'is_sdh': is_sdh,
                                'rating': rating,
                                'dl_count': dl_count
                            })
            except Exception as ex:
                _log_debug(f"[OS REST] Single query parse error: {ex}")
            
            _log_debug(f"[OS REST] Finished with {len(results)} processed results (after filtering {'All languages' if show_all else 'only Target/EN'}).")
        except Exception as e:
            _log_error(f"[OS REST] General worker error: {e}")
            
        return results

    def stremio_worker(manifest_url=None, badge_label=''):
        nonlocal s, e, video_title, imdb_id
        results = []
        try:
            manifest_url = (manifest_url or __addon__.getSetting('custom_stremio_manifest')).strip()
            if not manifest_url:
                _log_debug("[STREMIO] No manifest URL configured, skipping.")
                return results

            current_imdb_id = imdb_id
            if s and s != '0' and not current_imdb_id and video_title:
                current_imdb_id = get_imdb_id_from_title(video_title, is_tv=True)
            if not current_imdb_id: return results

            v_type = "series" if (s and str(s) != "0") else "movie"
            v_id_sh = f"{current_imdb_id}:{s}:{e}" if v_type == "series" else current_imdb_id
            params = f"subtitles/{v_type}/{v_id_sh}"

            url = manifest_url.replace('manifest', params)
            _log_debug(f"[STREMIO] API call: {url}")

            try:
                r = requests.get(url, headers=HEADERS, timeout=RACE_TIMEOUT)
                if not r.ok:
                    _log_debug(f"[STREMIO] API returned {r.status_code}")
                    return results
                subs = r.json().get('subtitles', [])
            except Exception as req_e:
                _log_debug(f"[STREMIO] Network/JSON error: {req_e}")
                return results

            try: v_path = xbmc.Player().getPlayingFile().lower()
            except: v_path = ""

            badge = badge_label or (_stremio_badge(manifest_url) if subs else 'ST')
            seen = set()
            for sub in subs or []:
                sub_url = sub.get('url', '')
                if not sub_url or sub_url in seen: continue
                seen.add(sub_url)

                s_lang = sub.get('lang_code', sub.get('lang', 'eng')).lower()
                if '-' in s_lang: s_lang = s_lang.split('-')[0]
                short_lang = NORM.get(s_lang, s_lang[:2])

                is_target = (short_lang == NORM.get(l_code, l_code))
                is_fallback = (short_lang == 'en' and l_code != 'en')
                if not (show_all or is_target or is_fallback): continue

                raw_release = (sub.get('subtitleFileName') or sub.get('movieReleaseName')
                               or sub.get('title') or sub.get('release') or sub.get('description') or '')
                clean_release = _stremio_release_name(raw_release, video_title, kodi_year, s, e)

                sh_rating = 4.0
                rel_low = clean_release.lower()
                sync_tags = ['web-dl', 'webrip', 'bluray', 'brrip', 'x264', 'x265', 'hevc', '1080p', '720p', '2160p', 'hdtv']

                matches = sum(1 for tag in sync_tags if tag in rel_low and tag in v_path)
                if matches >= 3: sh_rating = 10.0
                elif matches >= 1: sh_rating = 8.0

                is_sdh = (sub.get('hearing_impaired', False)
                          or str(sub.get('releaseGroup', '')).strip().lower() == 'sdh'
                          or bool(sdh_pattern.search(f"{raw_release} {sub_url}".lower())))

                results.append({
                    'language_name': _get_lang_name(short_lang),
                    'filename': f"{clean_release} [B][COLOR FFB048B5][{badge}][/COLOR][/B]",
                    'url': sub_url,
                    'l_code': short_lang,
                    'api_filename': clean_release,
                    'is_chosen': is_target,
                    'is_local': False,
                    'is_sdh': is_sdh,
                    'rating': sh_rating
                })

            _log_debug(f"[STREMIO] Finished with {len(results)} processed results.")
        except Exception as e:
            _log_error(f"[STREMIO] General worker error: {e}")
        return results

    online_results = []
    if source_opt == 0: online_results = wyzie_worker()
    elif source_opt == 1: online_results = os_worker()
    elif source_opt == 2: online_results = stremio_worker()
    elif source_opt == 4: online_results = stremio_worker(OSV3_MANIFEST, 'OSv3')
    else:
        # ── RACING MODE ("FIRST TO FIND WINS") ──
        RACERS = 4
        fast_results = []
        fast_lock = threading.Lock()
        fast_event = threading.Event()
        finished_count = [0]
        
        def run_worker_thread(worker_func, name):
            try:
                res = worker_func()
                with fast_lock:
                    _log_debug(f"[RACING] {name} finished the race and brought {len(res) if res else 0} results.")
                    finished_count[0] += 1
                    
                    if res and not fast_event.is_set():
                        fast_results.extend(res)
                        _log_debug(f"[RACING] WINNER! {name} won the race! Stopping timer!")
                        fast_event.set()
                        
                    elif finished_count[0] == RACERS and not fast_event.is_set():
                        _log_debug("[RACING] Everyone finished and all have 0 results...")
                        fast_event.set()
                        
            except Exception as e:
                _log_debug(f"[RACING] Critical error in thread {name}: {e}")
                with fast_lock:
                    finished_count[0] += 1
                    if finished_count[0] == RACERS and not fast_event.is_set():
                        fast_event.set()

        t1 = threading.Thread(target=run_worker_thread, args=(wyzie_worker, "WYZIE"), daemon=True)
        t2 = threading.Thread(target=run_worker_thread, args=(os_worker, "OS"), daemon=True)
        t3 = threading.Thread(target=run_worker_thread, args=(lambda: stremio_worker(OSV3_MANIFEST, 'OSv3'), "OSV3"), daemon=True)
        t4 = threading.Thread(target=run_worker_thread, args=(stremio_worker, "STREMIO"), daemon=True)
        
        t1.start(); t2.start(); t3.start(); t4.start()
        fast_event.wait(timeout=15)
        
        with fast_lock:
            _log_debug(f"[RACING] Race finish. Fetched a total of {len(fast_results)} online results.")
            RACE_STATE["finished"] = True
            online_results = fast_results

    all_results.extend(online_results)

    embedded_tracks = _embedded_collect()
    if embedded_tracks:
        try:
            playing_raw = xbmc.Player().getPlayingFile()
            playing_url = unquote(playing_raw.split('|', 1)[0]).split('?', 1)[0]
            fallback_name = os.path.splitext(os.path.basename(playing_url))[0]
        except Exception:
            playing_raw, fallback_name = '', ''
        release_name = _embedded_release_prop() or _embedded_release_name(playing_raw)
        if release_name:
            title_base = _safe_filename(release_name)
        else:
            title_base = _embedded_title(video_title, kodi_year, s, e, fallback_name)
        target_norm = NORM.get(l_code, l_code)
        all_results.extend(_build_embedded_rows(embedded_tracks, title_base, target_norm, show_all))

    if filter_sdh:
        normal_subs = [r for r in all_results if not r.get('is_sdh', False)]
        if normal_subs:
            all_results = normal_subs

    try: video_path = xbmc.Player().getPlayingFile().lower()
    except: video_path = ""

    all_results.sort(key=lambda x: (not x.get('is_local', False), not x['is_chosen'], 0 if x.get('is_embedded') else 1, x['language_name']))

    for res in all_results:
        li = xbmcgui.ListItem(label=res['language_name'])
        li.setLabel2(res['filename'])
        
        try:
            val = float(res.get('rating', 0.0) or 0.0)
            if val <= 0.0: stars = "0"
            elif val <= 2.0: stars = "1"
            elif val <= 4.0: stars = "2"
            elif val <= 6.0: stars = "3"
            elif val <= 8.5: stars = "4"
            else: stars = "5"
        except:
            stars = "0"
            
        flag_code = l_code[:2] if res.get('is_local', False) else (res['l_code'][:2] if len(res['l_code']) >= 2 else res['l_code'])
        li.setArt({'thumb': flag_code, 'icon': stars})
        
        li.setProperty('rating', stars)
        li.setProperty('hearing_imp', "true" if res.get('is_sdh', False) else "false")
        
        sub_name_lower = res.get('api_filename', '').lower()
        sync_tags = ['amzn', 'web-dl', 'webrip', 'bluray', 'brrip', 'x264', 'x265', 'hevc', '1080p', '720p', '2160p']
        m_score = sum(1 for tag in sync_tags if tag in sub_name_lower and tag in video_path)
        li.setProperty('sync', "true" if (res.get('is_local', False) or res.get('is_embedded', False) or m_score > 0) else "false")

        d_params = {'action': 'download', 'url': res['url'], 'l_code': res['l_code'], 'api_filename': res['api_filename'], 'is_local': '1' if res.get('is_local', False) else '0'}
        if res.get('is_embedded', False):
            d_params['embedded'] = '1'
            d_params['track'] = str(res.get('track_num', ''))
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=f"{sys.argv[0]}?{urlencode(d_params)}", listitem=li)

    xbmcplugin.endOfDirectory(HANDLE)


# ════════════════════════════════════════════════════════════════════
#  DOWNLOAD
# ════════════════════════════════════════════════════════════════════
def download(params):
    import time
    import re
    try:
        url       = unquote(params.get('url', ''))
        l_code    = params.get('l_code', 'unknown')
        is_local  = params.get('is_local', '0') == '1'
        is_embedded = params.get('embedded', '0') == '1'

        try: chosen_lang = LANGS[__addon__.getSettingInt('subs_languages')]
        except Exception: chosen_lang = "ro"

        normalized_lcode = NORM.get(l_code, l_code)
        needs_translation = False if is_local else (normalized_lcode != chosen_lang)

        robot_on = False
        robot_idx = 0
        if gemini is not None:
            try: 
                robot_on = __addon__.getSettingBool('robot_activat')
                robot_idx = __addon__.getSettingInt('robot_selectat')
            except Exception: pass

        # ── GUARD: never run two translations at once ──
        if needs_translation and robot_on:
            busy, busy_name = is_translation_busy()
            if busy:
                xbmcgui.Dialog().notification(
                    ADDON_NAME,
                    'A translation is already running! Stop the video and play again to translate another subtitle.',
                    ADDON_ICON, 6000)
                _glog(f"busy ({busy_name}) -> new subtitle ignored, nothing loaded")
                try: xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                except Exception: pass
                return

        if needs_translation and robot_on:
            if robot_idx in [1, 2, 3, 4, 5, 6, 7]: 
                keys = [__addon__.getSetting(f'api_key_{i}').strip() for i in range(1, 6)]
                if not any(keys):
                    xbmcgui.Dialog().notification(ADDON_NAME, 'Missing Gemini keys! Add them in settings.', xbmcgui.NOTIFICATION_ERROR, 5000)
                    xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                    return
                
                # --- SPECIAL LOG ADDED AT YOUR REQUEST FOR GEMINI THINKING ---
                try:
                    t_idx = __addon__.getSettingInt('gemini_thinking_level')
                    t_map = {0: "Minimal", 1: "Low", 2: "Medium", 3: "High", 4: "XHigh"}
                    
                    b_idx = __addon__.getSettingInt('gemini_slow_batch')
                    b_map = {0: "300", 1: "400", 2: "500"}
                    
                    ROBOT_NAMES = {1: "Fast (Lite 3.1/2.5)", 2: "Fast (Lite 3.5)", 3: "Slow (Flash 3.0)", 4: "Slow (Flash 3.5)", 5: "Slow (Flash 3.6)", 6: "Slow (Flash 3.7)", 7: "Slow (Helium)"}
                    _log_debug(f"[TRANSLATION INFO] Translation with Gemini Robot starting: {ROBOT_NAMES.get(robot_idx, f'Index {robot_idx}')}.")
                    if robot_idx in [2, 3, 4, 5, 6, 7]: # Gemini Slow/Lite thinking models
                        _log_debug(f"[TRANSLATION INFO] Thinking Level: {t_map.get(t_idx, 'Unknown')} | Batches: {b_map.get(b_idx, 'Unknown')} lines")
                except Exception as ex_log:
                    _log_debug(f"[TRANSLATION INFO] Error displaying Gemini settings log: {ex_log}")
                # ------------------------------------------------------------------
            elif robot_idx == 8:
                openrouter_key = __addon__.getSetting('openrouter_api_key').strip()
                if not openrouter_key:
                    xbmcgui.Dialog().notification(ADDON_NAME, 'Missing OpenRouter API key! Add it in settings.', xbmcgui.NOTIFICATION_ERROR, 5000)
                    xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                    return
                try:
                    _log_debug("[TRANSLATION INFO] Translation with OpenRouter Robot starting.")
                except Exception:
                    pass
            elif robot_idx == 9:
                submaker_raw = __addon__.getSetting('submaker_token').strip()
                if not re.search(r'[a-fA-F0-9]{32}', submaker_raw):
                    xbmcgui.Dialog().notification(ADDON_NAME, 'Missing SubMaker token or Install URL! Add it in settings.', xbmcgui.NOTIFICATION_ERROR, 5000)
                    xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                    return
                try:
                    _log_debug("[TRANSLATION INFO] Translation with SubMaker Robot starting.")
                except Exception:
                    pass
            elif robot_idx == 10:
                groq_key = __addon__.getSetting('groq_api_key').strip()
                if not groq_key:
                    xbmcgui.Dialog().notification(ADDON_NAME, 'Missing Groq API key! Add it in settings.', xbmcgui.NOTIFICATION_ERROR, 5000)
                    xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                    return
                try:
                    _log_debug("[TRANSLATION INFO] Translation with Groq Robot starting.")
                except Exception:
                    pass
            elif robot_idx == 11:
                oa_key = __addon__.getSetting('openai_api_key').strip()
                if not oa_key:
                    xbmcgui.Dialog().notification(ADDON_NAME, 'Missing OpenAI API key! Add it in settings.', xbmcgui.NOTIFICATION_ERROR, 5000)
                    xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                    return
                try:
                    _log_debug("[TRANSLATION INFO] Translation with OpenAI Robot starting.")
                except Exception:
                    pass
            elif robot_idx == 12:
                cl_key = __addon__.getSetting('claude_api_key').strip()
                if not cl_key:
                    xbmcgui.Dialog().notification(ADDON_NAME, 'Missing Claude API key! Add it in settings.', xbmcgui.NOTIFICATION_ERROR, 5000)
                    xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                    return
                try:
                    _log_debug("[TRANSLATION INFO] Translation with Claude Robot starting.")
                except Exception:
                    pass

            # Index 0 = Google Translate (Free) -> Passes without verification

        api_filename = params.get('api_filename') or 'subtitle'
        if api_filename.lower().endswith('.srt'):
            api_filename = api_filename[:-4]
        
        api_filename = re.sub(r'\.[a-z]{2,3}$', '', api_filename, flags=re.IGNORECASE)
        safe_name = _safe_filename(f"{api_filename}.{normalized_lcode}.srt")

        dest_dir = xbmcvfs.translatePath(__addon__.getAddonInfo('profile'))
        if not xbmcvfs.exists(dest_dir):
            xbmcvfs.mkdirs(dest_dir)

        try:
            _, old_files = xbmcvfs.listdir(dest_dir)
            for f in old_files:
                if f.lower().endswith('.srt') or f.lower().endswith('.srt.done'):
                    try: xbmcvfs.delete(os.path.join(dest_dir, f))
                    except Exception: pass
        except Exception:
            pass

        base_temp = xbmcvfs.translatePath('special://temp/substudio_subs/')
        if not xbmcvfs.exists(base_temp):
            xbmcvfs.mkdirs(base_temp)

        try:
            dirs, files = xbmcvfs.listdir(base_temp)
            for d in dirs:
                folder_to_delete = os.path.join(base_temp, d)
                try:
                    _, subfiles = xbmcvfs.listdir(folder_to_delete)
                    for sf in subfiles: xbmcvfs.delete(os.path.join(folder_to_delete, sf))
                    xbmcvfs.rmdir(folder_to_delete)
                except Exception: pass
            for f in files:
                try: xbmcvfs.delete(os.path.join(base_temp, f))
                except Exception: pass
        except Exception:
            pass

        dest_path = os.path.join(dest_dir, safe_name)

        if is_local:
            xbmcvfs.copy(url, dest_path)
            if _strip_sdh_enabled():
                try:
                    local_text = _auto_sync_read_text(dest_path)
                    cleaned_local = _strip_sdh_text(local_text, 'local')
                    if cleaned_local != local_text:
                        _write_text_file(dest_path, cleaned_local)
                except Exception as exc:
                    _log_warn(f"[SDH] local filter error: {exc}")
        elif is_embedded:
            # Small placeholder so Kodi closes the subtitle window at once;
            # the real track is read in the background and replaces it.
            try: playing_link = xbmc.Player().getPlayingFile()
            except Exception: playing_link = ''
            _write_text_file(dest_path, _EMBED_PLACEHOLDER_SRT)
        else:
            r = requests.get(url, timeout=20, headers=HEADERS)
            if not r.ok or b'<html' in r.content.lower():
                _log_error("Invalid or HTML downloaded file")
                xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
                return

            try:
                text = subtitle_sync.decode_subtitle_bytes(r.content)
            except Exception:
                text = None
            if text is None:
                try: text = r.content.decode('utf-8')
                except UnicodeDecodeError:
                    try: text = r.content.decode('cp1250')
                    except UnicodeDecodeError:
                        try: text = r.content.decode('iso-8859-2')
                        except UnicodeDecodeError: text = r.content.decode('utf-8', errors='replace')

            text = repair_mojibake(text).lstrip('\ufeff')
            text = _strip_sdh_text(text, 'download')
            utf8_content = text.encode('utf-8')

            try:
                fh = xbmcvfs.File(dest_path, 'wb')
                fh.write(utf8_content)
                fh.close()
            except Exception:
                with open(dest_path, 'wb') as f:
                    f.write(utf8_content)

        auto_sync_playing = ''
        if not is_embedded and _auto_sync_enabled() and _embedded_enabled():
            try:
                auto_sync_playing = xbmc.Player().getPlayingFile()
            except Exception:
                auto_sync_playing = ''

        timestamp = int(time.time())
        unique_temp_folder = os.path.join(base_temp, f"sub_{timestamp}")
        xbmcvfs.mkdirs(unique_temp_folder)
        temp_path = os.path.join(unique_temp_folder, safe_name)

        if auto_sync_playing:
            # Keep the player window closed; the worker activates the real file after sync.
            try:
                _write_text_file(temp_path, _EMBED_PLACEHOLDER_SRT)
            except Exception:
                try: xbmcvfs.copy(dest_path, temp_path)
                except Exception: temp_path = dest_path
        else:
            try: xbmcvfs.copy(dest_path, temp_path)
            except Exception: temp_path = dest_path

        li = xbmcgui.ListItem(label=safe_name)
        xbmcplugin.addDirectoryItem(handle=HANDLE, url=temp_path, listitem=li, isFolder=False)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=True)

        activate_done = threading.Event()

        def force_activate(path):
            xbmc.sleep(800)
            try: xbmc.Player().setSubtitles(path)
            except Exception: pass
            finally: activate_done.set()

        threading.Thread(target=force_activate, args=(temp_path,), daemon=True).start()

        if is_embedded:
            threading.Thread(
                target=_embedded_download_worker,
                args=(params.get('track', ''), playing_link, dest_path, temp_path, safe_name,
                      robot_on, robot_idx, normalized_lcode, chosen_lang, activate_done),
                daemon=True
            ).start()
        elif auto_sync_playing:
            threading.Thread(
                target=_auto_sync_download_worker,
                args=(dest_path, temp_path, auto_sync_playing, safe_name, robot_on, robot_idx,
                      normalized_lcode, chosen_lang, activate_done, needs_translation, is_local,
                      url),
                daemon=True
            ).start()
        elif is_local:
            xbmcgui.Dialog().notification(ADDON_NAME, f'Local subtitle [B][COLOR orange]{_get_lang_name(chosen_lang)}[/COLOR][/B] activated!', ADDON_ICON, 3000)
        elif needs_translation:
            if robot_on:
                _spawn_robot_translation(robot_idx, safe_name, activate_done, chosen_lang)
            else:
                xbmcgui.Dialog().notification(ADDON_NAME, f'Subtitle [B][COLOR orange]{_get_lang_name(normalized_lcode)}[/COLOR][/B] activated. Robot stopped!', ADDON_ICON, 4000)
                _log_debug(f"Language is OK ({l_code}), but robot setting is off, so no translation.")
        else:
            _log_debug(f"Language is already OK ({l_code}), no translation needed.")
            
    except Exception as e:
        _log_error(f"Download processing error: {e}")
        try: xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        except Exception: pass

def _cleanup_orphaned_settings():
    import xml.etree.ElementTree as ET
    try:
        current_version = __addon__.getAddonInfo('version')
        last_version = __addon__.getSetting('last_run_version')
        
        # If the version is the same, stop execution (NOT an update)
        if current_version == last_version: 
            return 
            
        # ─── THIS IS WHERE THE UPDATE TASKS HAPPEN (runs only once) ───
        
        # 1. Migrate the old folder
        if utils is not None:
            utils.migrate_saved_folder()

        # Slot 8 is now OpenRouter (Google Translate moved to slot 0 in v1.0.47).

        # 3. Clean up orphaned settings (xml)
        addon_dir = xbmcvfs.translatePath(__addon__.getAddonInfo('path'))
        addon_settings_path = os.path.join(addon_dir, 'resources', 'settings.xml')
        if not xbmcvfs.exists(addon_settings_path):
            addon_settings_path = os.path.join(addon_dir, 'settings.xml')
            
        user_data_dir = xbmcvfs.translatePath(f"special://profile/addon_data/{__id__}/")
        user_settings_path = os.path.join(user_data_dir, 'settings.xml')
        
        if not xbmcvfs.exists(addon_settings_path) or not xbmcvfs.exists(user_settings_path):
            __addon__.setSetting('last_run_version', current_version)
            return
            
        valid_ids = set()
        tree_base = ET.parse(addon_settings_path)
        for elem in tree_base.iter('setting'):
            if 'id' in elem.attrib: valid_ids.add(elem.attrib['id'])
                
        tree_user = ET.parse(user_settings_path)
        root_user = tree_user.getroot()
        
        changed = False
        for elem in root_user.findall('setting'):
            s_id = elem.attrib.get('id')
            if s_id and s_id not in valid_ids:
                root_user.remove(elem)
                changed = True
                _log_debug(f"Old setting deleted (garbage): {s_id}")
                
        if changed: 
            tree_user.write(user_settings_path, encoding='utf-8', xml_declaration=True)
            _log_debug("Settings.xml in addon_data successfully cleaned of orphaned settings!")
            
        # Save the new version so it doesn't run again until the next update
        __addon__.setSetting('last_run_version', current_version)
        
    except Exception as e:
        _log_debug(f"Non-critical error on update tasks: {e}")


if __name__ == '__main__':
    # Update check (cleanup + migration)
    _cleanup_orphaned_settings()
    
    for arg in sys.argv:
        if 'clean_saved' in str(arg):
            _clean_saved_folder()
            sys.exit(0)
        elif 'upload_log' in str(arg):
            if utils is not None: utils.upload_logfile()
            sys.exit(0)
        elif 'show_donate' in str(arg):
            if utils is not None: utils.show_donate_link()
            sys.exit(0)

    p = dict(parse_qsl(sys.argv[2].lstrip('?'))) if len(sys.argv) > 2 else {}
    if p.get('action') == 'download': download(p)
    else: search()