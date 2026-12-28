# -*- coding: utf-8 -*-


import re
import threading
import xbmc
import xbmcgui
import requests

from resources.lib.core.config import ADDON
from resources.lib.core.utils import log

_HTTP_TIMEOUT = (3.05, 6.05)
_SKIP_COUNTDOWN_SEC = 15
_EPISODE_KINDS = ('recap', 'intro', 'outro')
_MOVIE_KINDS = ('credits',)
_SEGMENT_KINDS = ('recap', 'intro', 'outro', 'credits')
_KIND_SETTINGS = {
    'recap': 'skip_recap.mode',
    'intro': 'skip_intro.mode',
    'outro': 'skip_outro.mode',
    'credits': 'skip_credits.mode',
}
# Valorile enum-ului din settings.xml: 0 = Off, 1 = Auto, 2 = Manual (implicit).
_MODE_OFF = '0'
_MODE_AUTO = '1'
_MODE_MANUAL = '2'
_SEGMENT_LABELS = {
    'recap': 'Skip Recap',
    'intro': 'Skip Intro',
    'outro': 'Skip Outro',
    'credits': 'Skip Credits',
}


def _app_user_agent():
    try:
        version = ADDON.getAddonInfo('version')
    except Exception:
        version = ''
    return f'TMDbMovies/{version}' if version else 'TMDbMovies'


def _parse_introdb_segment(seg):
    """(start, end) in secunde din formatul introdb ({start_sec, end_sec})."""
    if not isinstance(seg, dict):
        return None
    start = seg.get('start_sec')
    end = seg.get('end_sec')
    try:
        if start is None and seg.get('start_ms') is not None:
            start = float(seg.get('start_ms')) / 1000.0
        if end is None and seg.get('end_ms') is not None:
            end = float(seg.get('end_ms')) / 1000.0
        if start is None or end is None:
            return None
        start_i, end_i = int(float(start)), int(float(end))
    except (TypeError, ValueError):
        return None
    if start_i < 0 or end_i <= start_i:
        return None
    return start_i, end_i


def _parse_theintrodb_list(seg_list, allow_open_end=False):
    """(start, end) din lista theintrodb v4; end None = pana la finalul fisierului."""
    if not isinstance(seg_list, list):
        return None
    for seg in seg_list:
        if not isinstance(seg, dict):
            continue
        seg_start = seg.get('start_ms')
        seg_end = seg.get('end_ms')
        if seg_start is None:
            seg_start = 0
        try:
            start = int(float(seg_start) / 1000)
        except (TypeError, ValueError):
            continue
        if seg_end is None:
            if allow_open_end and start > 0:
                return start, None
            continue
        try:
            end = int(float(seg_end) / 1000)
        except (TypeError, ValueError):
            continue
        if end > start:
            return start, end
    return None


# Segment scraper (introdb + theintrodb).
# Episoade: recap / intro / outro (creditele de final).
# Filme: credits (outro in introdb) + post_credits (scena de dupa credite, doar introdb).
class SegmentScraper:
    def __init__(self, imdb_id, season=None, episode=None, is_movie=None):
        if is_movie is None:
            is_movie = season is None or episode is None
        self.is_movie = bool(is_movie)
        if self.is_movie:
            self.introdb_params = {'imdb_id': imdb_id, 'is_movie': 'true'}
            self.theintrodb_params = {'imdb_id': imdb_id}
        else:
            self.introdb_params = {'imdb_id': imdb_id, 'season': season, 'episode': episode}
            self.theintrodb_params = {'imdb_id': imdb_id, 'season': season, 'episode': episode}
        self.providers = (self.fetch_introdb, self.fetch_theintrodb)

    def fetch_introdb(self):
        result = {'recap': None, 'intro': None, 'outro': None, 'credits': None, 'post_credits': None}
        try:
            response = requests.get('https://api.introdb.app/segments', params=self.introdb_params, timeout=_HTTP_TIMEOUT)
            rjson = response.json()
            if self.is_movie:
                result['credits'] = _parse_introdb_segment(rjson.get('outro'))
                result['post_credits'] = _parse_introdb_segment(rjson.get('post_credits'))
            else:
                for kind in _EPISODE_KINDS:
                    result[kind] = _parse_introdb_segment(rjson.get(kind))
        except Exception as e:
            log(f"[SKIP-INTRO] introdb fetch error: {e}", xbmc.LOGWARNING)
        return result

    def fetch_theintrodb(self):
        result = {'recap': None, 'intro': None, 'outro': None, 'credits': None, 'post_credits': None}
        try:
            response = requests.get('https://api.theintrodb.org/v4/media', params=self.theintrodb_params,
                                    headers={'User-Agent': _app_user_agent()}, timeout=_HTTP_TIMEOUT)
            rjson = response.json()
            if self.is_movie:
                result['credits'] = _parse_theintrodb_list(rjson.get('credits'), allow_open_end=True)
            else:
                result['intro'] = _parse_theintrodb_list(rjson.get('intro'))
                result['recap'] = _parse_theintrodb_list(rjson.get('recap'))
                # theintrodb numeste creditele de final "credits"; end_ms poate lipsi (pana la final)
                result['outro'] = _parse_theintrodb_list(rjson.get('credits'), allow_open_end=True)
        except Exception as e:
            log(f"[SKIP-INTRO] theintrodb fetch error: {e}", xbmc.LOGWARNING)
        return result

    def run(self, wanted=_SEGMENT_KINDS):
        """Segmentele cerute, sub forma {kind: (start, end)}.

        Fiecare segment vine de la primul provider care il are; providerul
        urmator e intrebat doar daca mai lipseste vreun segment.
        end poate fi None pentru outro/credits (credite pana la finalul fisierului).
        post_credits e auxiliar pentru credits (nu se cere explicit in wanted).
        """
        final = {'recap': None, 'intro': None, 'outro': None, 'credits': None, 'post_credits': None}
        pending = set(wanted)
        for fetch_api in self.providers:
            data = fetch_api()
            if final.get('post_credits') is None and data.get('post_credits') is not None:
                final['post_credits'] = data['post_credits']
            for kind in _SEGMENT_KINDS:
                if kind in pending and final.get(kind) is None and data.get(kind) is not None:
                    final[kind] = data[kind]
                    pending.discard(kind)
            if not pending:
                break
        return final


# Skip window (top-right, transparent). Acelasi layout pentru toate segmentele.
class SkipIntroWindow(xbmcgui.WindowXMLDialog):
    def __init__(self, *args, **kwargs):
        self.title = kwargs.get('title', '')
        self.poster = kwargs.get('poster', '')
        self.action = kwargs.get('action', 'Skip Intro')
        self.timer = int(kwargs.get('timer', _SKIP_COUNTDOWN_SEC))
        self.result = False
        self.is_closed = False
        self._ready = False
        self._close_lock = threading.Lock()
        self._close_sent = False

    def onInit(self):
        self._ready = True
        try:
            self.setProperty('tmdbmovies.si_title', self.title)
            self.setProperty('tmdbmovies.si_poster', self.poster)
            self.setProperty('tmdbmovies.si_action', self.action)
            self.setProperty('tmdbmovies.si_countdown', str(self.timer))
            self.setFocusId(3011)
        except: pass
        threading.Thread(target=self._countdown, daemon=True).start()

    def _countdown(self):
        while self.timer > 0 and not self.is_closed:
            try:
                self.setProperty('tmdbmovies.si_countdown', str(self.timer))
                self.getControl(5000).setPercent(int((self.timer / float(_SKIP_COUNTDOWN_SEC)) * 100))
            except: pass
            xbmc.sleep(1000)
            self.timer -= 1
        if not self.is_closed and self.timer <= 0:
            self.result = False
            self.close()

    def onClick(self, controlId):
        if controlId == 3011:
            self.result = True
        self.is_closed = True
        self.close()

    def onAction(self, action):
        try:
            if action.getId() in (9, 10, 13, 92, 110):  # Back/Stop/Escape etc.
                self.is_closed = True
                self.result = False
                self.close()
        except: pass

    def close(self):
        with self._close_lock:
            if self._close_sent:
                return
            self._close_sent = True
        self.is_closed = True
        try:
            xbmcgui.WindowXMLDialog.close(self)
        except: pass


def _show_modal(dialog):
    """doModal care se inchide automat la shutdown Kodi."""
    mon = xbmc.Monitor()
    _done = {'flag': False}

    def _watch():
        while not mon.abortRequested() and not _done['flag']:
            threading.Event().wait(0.5)
        if mon.abortRequested():
            try:
                dialog.close()
            except: pass

    threading.Thread(target=_watch, daemon=True).start()
    dialog.doModal()
    _done['flag'] = True


def _player_is_movie(player):
    return getattr(player, 'content_type', '') == 'movie'


def _segment_mode(kind):
    """'off' | 'auto' | 'manual' pentru un tip de segment (implicit 'manual')."""
    try:
        raw = str(ADDON.getSetting(_KIND_SETTINGS[kind]) or '').strip().lower()
    except Exception:
        return 'manual'
    if raw in (_MODE_OFF, 'off', 'false'):
        return 'off'
    if raw in (_MODE_AUTO, 'auto'):
        return 'auto'
    # '2' / 'manual' / 'true' (valoare veche de bool) / gol -> dialog
    return 'manual'


def _enabled_kinds(player=None):
    """Tipurile de segmente active (Off exclus), pentru tipul de continut curent."""
    content_type = getattr(player, 'content_type', None) if player is not None else None
    if content_type == 'movie':
        candidates = _MOVIE_KINDS
    elif content_type in ('tv', 'episode'):
        candidates = _EPISODE_KINDS
    elif content_type is None:
        candidates = _SEGMENT_KINDS
    else:
        return []
    return [kind for kind in candidates if _segment_mode(kind) != 'off']


def _chapters_enabled():
    try:
        return ADDON.getSetting('skip_chapters.enable') != 'false'
    except Exception:
        return False


def _build_due_segments(api_segments, content_type, total):
    """Ferestrele de sarit din segmentele API: {start, end, kind, target} (secunde intregi).

    end = pana cand oferta mai are sens (dupa aceea e expirata);
    target = pozitia in care sare playerul.
    Pentru filme, daca exista o scena post-credits valida, target = inceputul ei.
    """
    due = []
    total = int(total or 0)
    if content_type == 'movie':
        seg = api_segments.get('credits')
        if not seg:
            return due
        start, end = seg[0], seg[1]
        target = None
        post = api_segments.get('post_credits')
        if post:
            post_start, post_end = post[0], post[1]
            # scena trebuie sa fie dupa inceputul creditelor si inainte de finalul filmului
            if post_start > start and post_end > post_start and (total <= 0 or post_start < total):
                target = post_start
        if target is None:
            if end is not None and end > start:
                target = end
            elif total > 0:
                target = total
        if target is None:
            return due
        if total > 0:
            if target > total:
                target = total
            if start >= total:
                return due
        if target <= start:
            return due
        due.append({'start': int(start), 'end': int(target), 'kind': 'credits', 'target': int(target)})
        return due

    for kind in _EPISODE_KINDS:
        seg = api_segments.get(kind)
        if not seg:
            continue
        start, end = seg[0], seg[1]
        if start is None or start < 0:
            continue
        target = None
        if end is not None and end > start:
            target = end
        elif kind == 'outro' and total > 0:
            target = total
        if target is None:
            continue
        if total > 0:
            if target > total:
                target = total
            if start >= total:
                continue
        if target <= start:
            continue
        due.append({'start': int(start), 'end': int(target), 'kind': kind, 'target': int(target)})
    due.sort(key=lambda item: item['start'])
    return due


# Capitole Kodi (fallback cand IntroDB nu are segmentul).
# Player.ChapterName da doar numele capitolului curent; Player.Chapters da perechile
# de procente (start_capitol, start_urmatorul_capitol), fara pereche pentru ultimul
# capitol (care se termina la 100%).
_SONG_SUFFIX = r'(?:(?:\s*[|:("\u2013\u2014]|\s+-).*)?'


def _segment_chapter_pattern(short, long_):
    label = r'(?:%s(?:\s*(?:credits|theme))?|%s\s*(?:credits|theme)|%s(?=\s*\d))' % (short, long_, long_)
    return re.compile(r'^\s*(?:%s\s*\d*%s|%s)\s*$' % (label, _SONG_SUFFIX, long_), re.IGNORECASE)


_CHAPTER_OPENING_RE = _segment_chapter_pattern('op', 'opening')
_CHAPTER_ENDING_RE = _segment_chapter_pattern('ed', 'ending')
_CHAPTER_CREDITS_RE = re.compile(r'^\s*(end|closing)?\s*credits\s*$', re.IGNORECASE)
_CHAPTER_RECAP_RE = re.compile(r'^\s*(recap|previously(\s+on.*)?)\s*$', re.IGNORECASE)
_CHAPTER_INTRO_RE = re.compile(r'^\s*intro\s*$', re.IGNORECASE)
_CHAPTER_POST_CREDITS_RE = re.compile(r'(post|mid|after)[\s-]*credits', re.IGNORECASE)
_CHAPTER_MIN_SEC = 5.0
_CHAPTER_MAX_SEC = 240.0
_CHAPTER_CREDITS_MAX_SEC = 900.0


def classify_chapter_name(name, content_type):
    """Tipul de segment pentru numele unui capitol Kodi, sau None."""
    if not name:
        return None
    title = name.strip()
    if not title:
        return None
    if _CHAPTER_POST_CREDITS_RE.search(title):
        return None  # scenele de dupa credite nu se sar niciodata
    if content_type == 'movie':
        if _CHAPTER_CREDITS_RE.match(title) or _CHAPTER_ENDING_RE.match(title):
            return 'credits'
        return None
    if _CHAPTER_OPENING_RE.match(title):
        return 'intro'
    if _CHAPTER_ENDING_RE.match(title) or _CHAPTER_CREDITS_RE.match(title):
        return 'outro'
    if _CHAPTER_RECAP_RE.match(title):
        return 'recap'
    if _CHAPTER_INTRO_RE.match(title):
        return 'intro'
    return None


def _chapter_segment_allowed(kind, start, end, total):
    duration = end - start
    if duration < _CHAPTER_MIN_SEC:
        return False
    if kind == 'credits':
        if duration > _CHAPTER_CREDITS_MAX_SEC:
            return False
        # creditele lungi conteaza doar in a doua jumatate a filmului, nu ca secventa de titlu
        if duration > _CHAPTER_MAX_SEC and total > 0 and start < total / 2.0:
            return False
        return True
    if duration > _CHAPTER_MAX_SEC:
        return False
    return True


def _chapter_state_from_labels():
    """(numar, total, ranges, nume) pentru capitolul curent, din info label-urile Kodi."""
    try:
        raw_count = xbmc.getInfoLabel('Player.ChapterCount') or ''
        raw_no = xbmc.getInfoLabel('Player.Chapter') or ''
        try:
            count = int(float(raw_count or 0))
            number = int(float(raw_no or 0))
        except (TypeError, ValueError):
            return None
        if count < 2 or number < 1 or number > count:
            return None
        name = (xbmc.getInfoLabel('Player.ChapterName') or '').strip()
        if not name:
            return None
        raw_ranges = xbmc.getInfoLabel('Player.Chapters') or ''
        parts = [p.strip() for p in raw_ranges.replace(';', ',').split(',') if p.strip()]
        try:
            nums = [float(p) for p in parts]
        except (TypeError, ValueError):
            nums = []
        ranges = []
        for i in range(0, len(nums) - 1, 2):
            a, b = nums[i], nums[i + 1]
            if 0.0 <= a <= 100.0 and 0.0 <= b <= 100.0 and b >= a:
                ranges.append((a, b))
        return number, count, ranges, name
    except Exception:
        return None


def _chapter_bounds(total, current_time, number, count, ranges):
    """(start, end) in secunde pentru capitolul curent, din procentele Player.Chapters.

    Cazul normal: N capitole => N-1 perechi (capitolul k = perechea k-1, ultimul
    capitol incepe unde se termina ultima pereche si tine pana la 100%).
    Daca primul capitol nu incepe la 0%, Kodi emite N perechi (prima e golul de
    dinaintea capitolului 1); atunci alegem perechea care contine pozitia curenta.
    """
    if total <= 0:
        return None
    pct_now = max(0.0, min(100.0, current_time * 100.0 / total))
    start_pct = None
    end_pct = None
    if ranges:
        if number >= count:
            start_pct, end_pct = ranges[-1][1], 100.0
        elif len(ranges) == count - 1:
            start_pct, end_pct = ranges[number - 1]
        else:
            match = None
            for a, b in ranges:
                if a - 0.05 <= pct_now <= b + 0.05:
                    match = (a, b)  # ultima pereche care se potriveste (la granita, capitolul urmator)
            if match is None:
                if len(ranges) == count:
                    # N perechi: fie primul capitol incepe dupa 0, fie ultima pereche se termina la 100%
                    idx = number - 1 if ranges[-1][1] >= 99.999 else number
                else:
                    idx = min(number - 1, len(ranges) - 1)
                match = ranges[idx]
            start_pct, end_pct = match
    if start_pct is None or end_pct is None:
        return None
    start = start_pct * total / 100.0
    end = end_pct * total / 100.0
    if end > total:
        end = float(total)
    if end <= start:
        return None
    return start, end


def _poll_chapter_segment(chapter_kinds, content_type, total, current_time, state):
    """Un segment dedus din capitolele Kodi, daca numele capitolului curent se potriveste."""
    info = _chapter_state_from_labels()
    if not info:
        return None
    number, count, ranges, name = info
    key = (number, name)
    if key == state.get('last'):
        return None
    kind = classify_chapter_name(name, content_type)
    if kind and kind in chapter_kinds:
        seen_key = (number, name, kind)
        if seen_key not in state['seen']:
            bounds = _chapter_bounds(total, current_time, number, count, ranges)
            if not bounds:
                return None  # poate Player.Chapters nu e disponibil inca; reincercam
            state['seen'].add(seen_key)
            start, end = bounds
            if current_time < end - 1.5:
                if _chapter_segment_allowed(kind, start, end, total):
                    state['last'] = key
                    start_i, end_i = int(round(start)), int(round(end))
                    log(f"[SKIP-INTRO] Chapter {number}/{count} '{name}' -> {kind} window: {start_i}s - {end_i}s")
                    return {'start': start_i, 'end': end_i, 'kind': kind, 'target': end_i, 'source': 'chapters'}
                log(f"[SKIP-INTRO] Chapter {number}/{count} '{name}' ({kind}) ignored: duration {end - start:.0f}s")
    state['last'] = key
    return None


# Main worker.
def execute_skip_segments(player):
    try:
        wanted = _enabled_kinds(player)
        if not wanted:
            return
        is_movie = _player_is_movie(player)
        if not is_movie and (not getattr(player, 'season', None) or not getattr(player, 'episode', None)):
            return

        while player.isPlaying():
            try:
                if xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
                    break
            except Exception:
                break
            xbmc.sleep(500)

        if not player.isPlaying():
            return

        try:
            _total = 0
            for _ in range(10):
                try:
                    _total = int(player.getTotalTime() or 0)
                except Exception:
                    _total = 0
                if _total > 0:
                    break
                xbmc.sleep(500)
            if 0 < _total < 180:
                log(f"[SKIP-INTRO] Video scurt ({_total}s, dummy?) - sarim dialogul")
                return
        except Exception:
            pass

        imdb_id = getattr(player, 'imdb_id', '') or ''
        if not imdb_id:
            try:
                from resources.lib.playback.scraper import get_external_ids
                ext = get_external_ids('movie' if is_movie else 'tv', player.tmdb_id) or {}
                imdb_id = ext.get('imdb_id', '')
            except Exception as e:
                log(f"[SKIP-INTRO] get_external_ids error: {e}", xbmc.LOGWARNING)
        if not imdb_id:
            log("[SKIP-INTRO] No imdb_id available, skipping")
            return

        content_kind = 'movie' if is_movie else 'tv'
        if is_movie:
            log(f"[SKIP-INTRO] Fetching segments ({'/'.join(wanted)}) for movie {imdb_id}")
            segments = SegmentScraper(imdb_id, is_movie=True).run(tuple(wanted))
        else:
            log(f"[SKIP-INTRO] Fetching segments ({'/'.join(wanted)}) for {imdb_id} S{player.season}E{player.episode}")
            segments = SegmentScraper(imdb_id, player.season, player.episode, is_movie=False).run(tuple(wanted))

        due = _build_due_segments(segments, content_kind, _total)
        due = [seg for seg in due if seg['kind'] in wanted]
        api_kinds = set(seg['kind'] for seg in due)
        # Capitolele completeaza doar tipurile pe care API-ul nu le-a acoperit.
        chapter_kinds = (set(wanted) - api_kinds) if _chapters_enabled() else set()
        for seg in due:
            log(f"[SKIP-INTRO] {seg['kind']} window: {seg['start']}s - {seg['end']}s (target {seg['target']}s)")
        if not due and not chapter_kinds:
            log("[SKIP-INTRO] No segments found")
            return

        modes = {kind: _segment_mode(kind) for kind in wanted}
        info_box = {}
        pending = list(due)
        chapter_state = {'last': None, 'seen': set()}
        while player.isPlaying() and (pending or chapter_kinds):
            try:
                current_time = player.getTime()
            except Exception:
                break
            pending = [seg for seg in pending if current_time <= seg['end']]
            seg = None
            from_api = False
            for item in pending:
                if current_time >= item['start']:
                    seg = item
                    from_api = True
                    break
            if seg is None and chapter_kinds:
                seg = _poll_chapter_segment(chapter_kinds, content_kind, _total, current_time, chapter_state)
            if seg is not None:
                if from_api:
                    pending.remove(seg)
                _handle_segment(player, seg, modes.get(seg['kind'], 'manual'), info_box)
                continue
            xbmc.sleep(500)
    except Exception as e:
        log(f"[SKIP-INTRO] Worker error: {e}", xbmc.LOGERROR)


def _handle_segment(player, seg, mode, info_box):
    kind, target = seg['kind'], seg['target']
    if mode == 'auto':
        action = _SEGMENT_LABELS.get(kind, 'Skip')
        log(f"[SKIP-INTRO] Auto {action} -> seeking to {target}s")
        _seek_to_segment(player, target, kind)
        return
    if info_box.get('info') is None:
        info_box['info'] = _prompt_info(player)
    title, poster = info_box['info']
    _prompt_and_maybe_skip(player, target, kind, title, poster)


def _seek_to_segment(player, target, kind):
    """Sare la target; daca target e la/dupa finalul video-ului, sare cu 1s inainte de final."""
    seek_to = float(target)
    try:
        total = int(player.getTotalTime() or 0)
    except Exception:
        total = 0
    if total > 0 and seek_to >= total:
        seek_to = max(0.0, float(total) - 1.0)
    try:
        player.seekTime(seek_to)
    except Exception as e:
        log(f"[SKIP-INTRO] Seek failed for {kind} (stream not seekable?): {e}", xbmc.LOGWARNING)


def _prompt_info(player):
    """Titlul complet si posterul, luate o singura data pentru toate dialogurile."""
    if _player_is_movie(player):
        title = (getattr(player, 'title', '') or '').strip()
        year = str(getattr(player, 'year', '') or '').strip()
        if title and year and year not in title:
            title = f"{title} ({year})"
        poster = _fetch_poster(player)
        return title, poster
    show_title = getattr(player, 'tvshowtitle', '') or getattr(player, 'title', '')
    ep_name = _fetch_episode_name(player)
    title = f"{show_title} - S{int(player.season):02d}E{int(player.episode):02d} - {ep_name}" if ep_name else f"{show_title} - S{int(player.season):02d}E{int(player.episode):02d}"
    poster = _fetch_poster(player)
    return title, poster


def _prompt_and_maybe_skip(player, target, kind, title, poster):
    try:
        action = _SEGMENT_LABELS.get(kind, 'Skip')
        win = SkipIntroWindow(
            'skip_intro.xml', ADDON.getAddonInfo('path'), 'Default', '1080i',
            title=title, poster=poster, timer=_SKIP_COUNTDOWN_SEC, action=action
        )
        _show_modal(win)
        do_skip = win.result
        try:
            win.close()
        except: pass
        if not do_skip:
            return
        log(f"[SKIP-INTRO] User chose {action.upper()} -> skipping to {target}s")
        _seek_to_segment(player, target, kind)
    except Exception as e:
        log(f"[SKIP-INTRO] Prompt error: {e}", xbmc.LOGERROR)


def _fetch_episode_name(player):
    """Numele episodului curent din TMDb (pentru titlul complet)."""
    try:
        from resources.lib.api.tmdb_api import get_smart_season_details
        season_data = get_smart_season_details(player.tmdb_id, player.season)
        if not season_data:
            return ''
        for ep in season_data.get('episodes', []):
            try:
                if int(ep.get('episode_number', 0)) == int(player.episode):
                    return ep.get('name', '') or ''
            except: continue
        return ''
    except Exception as e:
        log(f"[SKIP-INTRO] Episode name fetch error: {e}", xbmc.LOGWARNING)
        return ''


def _fetch_poster(player):
    """Posterul filmului/serialului din TMDb pentru afisare in dialog."""
    try:
        from resources.lib.api.tmdb_api import get_tmdb_item_details
        from resources.lib.core.config import IMG_BASE
        item_type = 'movie' if _player_is_movie(player) else 'tv'
        details = get_tmdb_item_details(player.tmdb_id, item_type, lightweight=True) or {}
        if details.get('poster_path'):
            return f"{IMG_BASE}{details['poster_path']}"
        return ''
    except Exception as e:
        log(f"[SKIP-INTRO] Poster fetch error: {e}", xbmc.LOGWARNING)
        return ''
