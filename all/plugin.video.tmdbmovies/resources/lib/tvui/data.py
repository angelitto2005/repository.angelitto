"""Data adapters for the TV window: reuse the add-on's own directory builders."""
import json
import os
import re
import sys
import threading
import time
import traceback
from urllib.parse import parse_qsl, urlencode, urlsplit

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

PLUGIN = 'plugin://plugin.video.tmdbmovies/'
_LOCK = threading.RLock()
_CACHE = {}
_TTL = 600
# Cached rows are dicts for unused tabs, not ListItems (keeps RAM low).
_CACHE_MAX = 24


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[TMDb Movies TV] ' + str(message), level)


def _addon_path():
    return xbmcvfs.translatePath(
        xbmcaddon.Addon('plugin.video.tmdbmovies').getAddonInfo('path'))


def _media_path():
    root = _addon_path().replace('\\', '/')
    if not root.endswith('/'):
        root += '/'
    return root + 'resources/media/'


def _tv_media(name):
    root = _addon_path().replace('\\', '/')
    if not root.endswith('/'):
        root += '/'
    return root + 'resources/tv/media/' + name


class _Capture:
    def __init__(self):
        self.items = []

    def add(self, url, li, folder):
        if url and li is not None:
            self.items.append({'url': url, 'li': li,
                               'folder': bool(folder)})


class _capture:
    """Collect addDirectoryItem calls instead of writing to a container."""

    def __enter__(self):
        self.capture = _Capture()
        self.original = (
            xbmcplugin.addDirectoryItem,
            xbmcplugin.addDirectoryItems,
            xbmcplugin.endOfDirectory,
            xbmcplugin.setContent,
            xbmcplugin.setResolvedUrl,
        )
        capture = self.capture

        def one(handle, url, listitem, isFolder=False, totalItems=0):
            capture.add(url, listitem, isFolder)

        def many(handle, items, totalItems=0):
            for item in items or []:
                try:
                    url = item[0]
                    listitem = item[1] if len(item) > 1 else None
                    isFolder = item[2] if len(item) > 2 else False
                except (TypeError, IndexError):
                    continue
                capture.add(url, listitem, isFolder)

        def nothing(*args, **kwargs):
            return None

        xbmcplugin.addDirectoryItem = one
        xbmcplugin.addDirectoryItems = many
        xbmcplugin.endOfDirectory = nothing
        xbmcplugin.setContent = nothing
        xbmcplugin.setResolvedUrl = nothing
        self.views = None
        try:
            from resources.lib.core import views
            self.views = (views.apply_view, views.apply_for_content)
            views.apply_view = nothing
            views.apply_for_content = nothing
        except Exception:
            self.views = None
        return capture

    def __exit__(self, exc_type, exc, tb):
        (xbmcplugin.addDirectoryItem,
         xbmcplugin.addDirectoryItems,
         xbmcplugin.endOfDirectory,
         xbmcplugin.setContent,
         xbmcplugin.setResolvedUrl) = self.original
        if self.views:
            try:
                from resources.lib.core import views
                views.apply_view, views.apply_for_content = self.views
            except Exception:
                pass
        return False


def _is_page_item(url):
    try:
        query = dict(parse_qsl(urlsplit(url).query))
    except Exception:
        return False
    for key in ('new_page', 'page', 'offset'):
        try:
            if int(query.get(key) or 0) > 1:
                return True
        except (TypeError, ValueError):
            pass
    return False


# Row properties kept in snapshots (Kodi cannot list them).
_SNAP_PROPS = (
    'tmdb_id', 'dbtype', 'mpaa', 'poster_row',
    'cal_row', 'cal_diff', 'cal_note', 'cal_note_color',
    'cal_tag', 'cal_tag_color', 'cal_date',
    'tile_label', 'tile_label_color', 'tile_kind', 'tile_meta',
    'tile_color', 'tile_art', 'tv_meta', 'icon_tile',
    'episode_type', 'episode_badge', 'episode_badge_color',
    'WatchedProgress', 'TotalEpisodes', 'WatchedEpisodes',
    'UnWatchedEpisodes', 'PercentPlayed', 'watched', 'badge',
    'resume_time', 'total_time',
)


# Art keys Kodi cannot list; ask for each the skin knows.
_SNAP_ART = (
    'poster', 'thumb', 'icon', 'fanart', 'landscape', 'banner', 'clearlogo',
    'logo', 'clearart', 'discart', 'keyart',
    'tvshow.poster', 'tvshow.fanart', 'tvshow.landscape', 'tvshow.banner',
    'tvshow.clearlogo', 'tvshow.logo', 'tvshow.clearart', 'tvshow.thumb',
    'season.poster', 'season.fanart', 'season.thumb', 'season.banner',
    'set.poster', 'set.fanart', 'set.clearlogo', 'set.clearart',
)


def _snapshot_art(li):
    art = {}
    try:
        full = li.getArt()
        if isinstance(full, dict):
            art.update({k: v for k, v in full.items() if v})
    except Exception:
        pass
    for name in _SNAP_ART:
        if art.get(name):
            continue
        try:
            value = li.getArt(name)
        except Exception:
            value = ''
        if value:
            art[name] = value
    return art


def _tag_get(tag, name, default=''):
    if tag is None:
        return default
    try:
        value = getattr(tag, name)()
        return default if value is None else value
    except Exception:
        return default


def _w3c_date(*values):
    import datetime
    for value in values:
        text = str(value or '')[:10]
        match = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})', text)
        if not match:
            continue
        try:
            day = datetime.date(*(int(part) for part in match.groups()))
        except ValueError:
            continue
        if day.year >= 1900 and (day.year, day.month, day.day) != (2009, 4, 22):
            return text
    return ''


def _votes(tag):
    if tag is None:
        return 0
    try:
        if hasattr(tag, 'getVotesAsInt'):
            return tag.getVotesAsInt()
    except Exception:
        pass
    return _tag_get(tag, 'getVotes', 0)


def _snapshot(li):
    """Everything needed to rebuild this ListItem without calling the add-on."""
    art = _snapshot_art(li)
    props = {}
    for key in _SNAP_PROPS:
        try:
            value = li.getProperty(key)
        except Exception:
            value = ''
        if value:
            props[key] = value
    tag = None
    try:
        tag = li.getVideoInfoTag()
    except Exception:
        tag = None
    ratings = {}
    try:
        ratings = dict(tag.getRatings() or {}) if tag is not None else {}
    except Exception:
        ratings = {}
    info = {
        'mediatype': _tag_get(tag, 'getMediaType', ''),
        'title': _tag_get(tag, 'getTitle', ''),
        'tvshowtitle': _tag_get(tag, 'getTvShowTitle', ''),
        'plot': _tag_get(tag, 'getPlot', ''),
        'season': _tag_get(tag, 'getSeason', -1),
        'episode': _tag_get(tag, 'getEpisode', -1),
        'year': _tag_get(tag, 'getYear', 0),
        'rating': _tag_get(tag, 'getRating', 0.0),
        'votes': _votes(tag),
        'duration': _tag_get(tag, 'getDuration', 0),
        'premiered': _w3c_date(_tag_get(tag, 'getPremieredAsW3C', ''),
                               _tag_get(tag, 'getFirstAiredAsW3C', '')),
        'firstaired': _w3c_date(_tag_get(tag, 'getFirstAiredAsW3C', '')),
        'mpaa': _tag_get(tag, 'getMpaa', ''),
        'genres': list(_tag_get(tag, 'getGenres', []) or []),
        'studios': list(_tag_get(tag, 'getStudios', []) or []),
        'playcount': _tag_get(tag, 'getPlayCount', 0),
        'resume': _tag_get(tag, 'getResumeTime', 0.0),
        'total': _tag_get(tag, 'getResumeTimeTotal', 0.0),
        'tagline': _tag_get(tag, 'getTagLine', ''),
        'originaltitle': _tag_get(tag, 'getOriginalTitle', ''),
        'directors': list(_tag_get(tag, 'getDirectors', []) or []),
        'writers': list(_tag_get(tag, 'getWriters', []) or []),
        'ratings': ratings,
    }
    try:
        info['tmdb'] = str(tag.getUniqueID('tmdb') or '') if tag is not None else ''
        info['imdb'] = str(tag.getUniqueID('imdb') or '') if tag is not None else ''
    except Exception:
        info['tmdb'] = info.get('tmdb') or ''
        info['imdb'] = ''
    try:
        label = li.getLabel() or ''
    except Exception:
        label = ''
    return {'label': label, 'art': art, 'props': props, 'info': info}


def _rebuild(snap):
    info = snap.get('info') or {}
    li = xbmcgui.ListItem(snap.get('label') or '')
    art = snap.get('art') or {}
    if art:
        try:
            li.setArt(art)
        except Exception:
            pass
    try:
        tag = li.getVideoInfoTag()
    except Exception:
        tag = None
    if tag is not None:
        def _set(name, value):
            if value in (None, '', -1, 0, 0.0, [], {}):
                if name != 'setPlaycount':
                    return
            try:
                getattr(tag, name)(value)
            except Exception:
                pass

        _set('setMediaType', info.get('mediatype') or 'video')
        _set('setTitle', info.get('title') or '')
        _set('setTvShowTitle', info.get('tvshowtitle') or '')
        _set('setPlot', info.get('plot') or '')
        if info.get('season', -1) > 0:
            _set('setSeason', int(info['season']))
        if info.get('episode', -1) > 0:
            _set('setEpisode', int(info['episode']))
        if info.get('year'):
            _set('setYear', int(info['year']))
        if info.get('rating'):
            _set('setRating', float(info['rating']))
        if info.get('votes'):
            _set('setVotes', int(info['votes']))
        if info.get('duration'):
            _set('setDuration', int(info['duration']))
        if info.get('premiered'):
            # W3C only: Kodi re-parses localized strings as DD-MM-YYYY.
            _set('setPremiered', _w3c_date(info['premiered']))
        _set('setMpaa', info.get('mpaa') or '')
        if info.get('genres'):
            _set('setGenres', list(info['genres']))
        if info.get('studios'):
            _set('setStudios', list(info['studios']))
        _set('setPlaycount', int(info.get('playcount') or 0))
        if info.get('tagline'):
            _set('setTagLine', str(info['tagline']))
        if info.get('originaltitle'):
            _set('setOriginalTitle', str(info['originaltitle']))
        if info.get('directors'):
            _set('setDirectors', list(info['directors']))
        if info.get('writers'):
            _set('setWriters', list(info['writers']))
        ids = {key: info[key] for key in ('tmdb', 'imdb') if info.get(key)}
        if ids:
            try:
                tag.setUniqueIDs(ids, 'imdb' if 'imdb' in ids else 'tmdb')
            except Exception:
                pass
        for key, value in (info.get('ratings') or {}).items():
            if key == 'rating' or not value:
                continue
            try:
                tag.setRating(key, float(value))
            except Exception:
                pass
        resume, total = info.get('resume') or 0.0, info.get('total') or 0.0
        if resume > 0 and total > 0:
            try:
                tag.setResumePoint(float(resume), float(total))
            except Exception:
                pass
    for key, value in (snap.get('props') or {}).items():
        try:
            li.setProperty(key, str(value))
        except Exception:
            pass
    return li


def freeze_entries(entries):
    """Drop the ListItem objects of a row nobody is looking at.

    The row keeps everything needed to rebuild the tiles (label, art, info
    tag, the properties the TV skin reads), so returning to the tab needs no
    add-on run and no network, but the Python/Kodi ListItem graph is freed.
    """
    for entry in entries or []:
        if not isinstance(entry, dict) or entry.get('snap') is not None:
            continue
        li = entry.get('li')
        if li is None:
            continue
        try:
            entry['snap'] = _snapshot(li)
            entry['li'] = None
        except Exception:
            continue


def thaw_entries(entries):
    """Rebuild the ListItems of a frozen row (cheap, no plugin call)."""
    for entry in entries or []:
        if not isinstance(entry, dict) or entry.get('li') is not None:
            continue
        snap = entry.get('snap')
        if not snap:
            continue
        try:
            entry['li'] = _rebuild(snap)
        except Exception:
            log('row thaw failed: ' + traceback.format_exc(), xbmc.LOGERROR)
            entry['snap'] = None


_HOME_CACHE_FILE = [None]


def _home_cache_file():
    if _HOME_CACHE_FILE[0] is None:
        folder = xbmcvfs.translatePath(
            'special://profile/addon_data/plugin.video.tmdbmovies/')
        _HOME_CACHE_FILE[0] = os.path.join(folder, 'tvui_home_cache.json')
    return _HOME_CACHE_FILE[0]


def collect_home_cache(tabs):
    collected = {'v': 1, 'tabs': {}}
    for url, pos, entries in tabs:
        if not url or not entries:
            continue
        saved = []
        for entry in entries:
            snap = entry.get('snap')
            if snap is None:
                li = entry.get('li')
                if li is None:
                    continue
                snap = _snapshot(li)
            saved.append({'url': entry.get('url') or '',
                          'folder': bool(entry.get('folder')),
                          'poster_row': bool(entry.get('poster_row')),
                          'video_row': bool(entry.get('video_row')),
                          'snap': snap})
        if saved:
            collected['tabs'][url] = {'pos': int(pos or 0), 'entries': saved}
    return collected


def write_home_cache(collected):
    if not collected.get('tabs'):
        return
    try:
        path = _home_cache_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(collected, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        log('home cache save failed: ' + traceback.format_exc(), xbmc.LOGERROR)


def load_home_cache():
    try:
        with open(_home_cache_file(), encoding='utf-8') as fh:
            collected = json.load(fh)
        if collected.get('v') != 1:
            return {}
        return collected.get('tabs') or {}
    except Exception:
        return {}


def _clean(items):
    out = []
    for entry in items:
        url = entry.get('url') or ''
        if _is_page_item(url):
            continue
        if url.rstrip() in (PLUGIN, PLUGIN.rstrip('/') + '/?', PLUGIN + '?'):
            continue
        out.append(entry)
    return out


_PAGES = {}


def _abs_target(url):
    url = url or ''
    if url.startswith('?'):
        return PLUGIN + url
    if url.startswith('/'):
        return PLUGIN.rstrip('/') + url
    return url


def _page_links(url, items):
    """Extract prev/next page urls from the directory's paging items."""
    targets = []
    for entry in items:
        target = _abs_target(entry.get('url') or '')
        try:
            query = dict(parse_qsl(urlsplit(target).query))
        except Exception:
            continue
        targets.append((target, query))
    if not targets:
        return {}
    available = set()
    for target, query in targets:
        for key in ('page', 'new_page', 'offset'):
            if key in query:
                available.add(key)
    if not available:
        return {}
    try:
        own = dict(parse_qsl(urlsplit(url).query))
    except Exception:
        own = {}
    key = ''
    for candidate in ('page', 'new_page', 'offset'):
        if candidate in own:
            key = candidate
            break
    if not key:
        for candidate in ('page', 'new_page', 'offset'):
            if candidate in available:
                key = candidate
                break
    if not key:
        return {}
    try:
        current = int(own.get(key) or (0 if key == 'offset' else 1))
    except (TypeError, ValueError):
        current = 0 if key == 'offset' else 1
    values = {}
    for target, query in targets:
        if key not in query:
            continue
        try:
            value = int(query.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value != current:
            values[value] = target
    higher = sorted(value for value in values if value > current)
    lower = sorted((value for value in values if value < current),
                   reverse=True)
    out = {}
    if higher:
        out['next'] = values[higher[0]]
    if lower:
        out['prev'] = values[lower[0]]
    return out


def page_links(url):
    return dict(_PAGES.get(url) or {})


def _run_capture(url):
    from resources.lib import entry
    parts = urlsplit(url)
    old_argv = sys.argv
    old_handle = getattr(entry, '_handle', None)
    items = []
    try:
        sys.argv = [url, '1', parts.query]
        entry._handle = None
        with _capture() as capture:
            entry.run_plugin()
        items = capture.items
        _PAGES[url] = _page_links(url, items)
    except Exception:
        log('capture failed for {}: {}'.format(url, traceback.format_exc()),
            xbmc.LOGERROR)
    finally:
        sys.argv = old_argv
        entry._handle = old_handle
    return _clean(items)


def load_url(url, use_cache=True):
    with _LOCK:
        if use_cache:
            hit = _CACHE.get(url)
            if hit and time.time() - hit[0] < _TTL:
                thaw_entries(hit[1])
                return hit[1]
        entries = _run_capture(url)
        if _mode_of(url) in _UPNEXT_MODES:
            for entry in entries:
                entry['poster_row'] = True
        if _mode_of(url) in _VIDEO_MODES:
            for entry in entries:
                if not entry.get('folder'):
                    entry['video_row'] = True
        _CACHE[url] = (time.time(), entries)
        if len(_CACHE) > _CACHE_MAX:
            for stale in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:len(_CACHE) - _CACHE_MAX]:
                _CACHE.pop(stale, None)
        return entries


def has_cache(url):
    hit = _CACHE.get(url)
    return bool(hit and time.time() - hit[0] < _TTL)


def clear_cache():
    with _LOCK:
        _CACHE.clear()


def clear_menu_cache():
    with _LOCK:
        _MENU_CACHE.clear()
        try:
            path = _menu_file()
            if path and os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def provider():
    try:
        from resources.lib.providers.watched_provider import _get_provider_raw
        return _get_provider_raw()
    except Exception:
        return 'local'


_UPNEXT_MODES = {
    'next_episodes', 'tmdb_up_next', 'mdblist_upnext',
    'simkl_upnext', 'punchplay_upnext',
}

# YouTube results are 16:9: use the landscape card, not the poster mask.
_VIDEO_MODES = {'youtube_results'}


def _tab(title, url):
    return {
        'title': title,
        'url': url,
        'loader': lambda: load_url(url),
    }


def _mode_of(url):
    try:
        query = dict(parse_qsl(urlsplit(url).query))
    except Exception:
        return ''
    return query.get('mode') or ''


_LEAF_MODES = {
    'build_movie_list', 'build_tvshow_list', 'build_actors_list',
    'in_progress_movies', 'in_progress_tvshows', 'in_progress_episodes',
    'next_episodes', 'tmdb_up_next', 'tmdb_list_items', 'tmdb_watchlist',
    'tmdb_favorites', 'tmdb_account_recommendations',
    'trakt_favorites_list', 'trakt_list_items', 'trakt_discovery_list',
    'trakt_calendar', 'trakt_public_lists', 'trakt_liked_lists',
    'trakt_dropped_shows',
    'mdblist_upnext', 'mdblist_popular', 'mdblist_liked', 'mdblist_dropped',
    'mdblist_calendar', 'mdblist_view_list',
    'simkl_calendar', 'simkl_upnext', 'simkl_status_items',
    'simkl_history_items',
    'punchplay_upnext', 'punchplay_public_lists', 'punchplay_collection',
    'punchplay_dropped', 'punchplay_calendar',
    'list_favorites', 'downloads_menu',
    'list_highest_revenue', 'list_most_voted', 'list_recommendations',
    'list_by_genre', 'list_by_year', 'list_by_provider',
    'list_by_language', 'list_by_network',
}
_HUB_EXTRA = {
    'trakt_my_lists', 'tmdb_my_lists', 'mdblist_my',
    'punchplay_watchlist', 'punchplay_favourites', 'punchplay_my_lists',
}
_HUB_BLOCK = ('search', 'dialog', 'auth', 'sync', 'settings', 'views', 'rating')


def _is_leaf_mode(mode):
    return mode in _LEAF_MODES or mode.endswith('_items')


def _is_hub_mode(mode):
    if mode not in _HUB_EXTRA and not mode.endswith('_menu'):
        return False
    return not any(key in mode for key in _HUB_BLOCK)


def _raw_menu_label(entry):
    li = entry.get('li')
    label = _strip(li.getLabel()) if li is not None else ''
    label = re.sub(r'\s*\(\d+\)\s*$', '', label).strip()
    if not label:
        label = _strip(_mode_of(entry.get('url') or ''))
    return label


def _menu_label(entry):
    label = _raw_menu_label(entry)
    label = re.sub(r'^(Simkl|MDBList|PunchPlay|Trakt|TMDb)\s+', '',
                   label, flags=re.I)
    if not label:
        label = _strip(_mode_of(entry.get('url') or ''))
    return label


_MENU_TTL = 43200
_MENU_VERSION = 6
_MENU_CACHE = {}
_MENU_FILE = [None]
_MENU_LOADED = [False]


def _menu_file():
    if _MENU_FILE[0] is None:
        try:
            base = xbmcvfs.translatePath(
                'special://profile/addon_data/plugin.video.tmdbmovies/')
            _MENU_FILE[0] = os.path.join(base, 'tvui_menus.json')
        except Exception:
            _MENU_FILE[0] = ''
    return _MENU_FILE[0]


def _load_menu_disk():
    path = _menu_file()
    if not path or not os.path.isfile(path):
        return
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    now = time.time()
    for url, item in data.items():
        try:
            if int(item.get('v') or 0) != _MENU_VERSION:
                continue
            ts = float(item.get('ts') or 0)
            tabs = item.get('tabs')
        except (AttributeError, TypeError, ValueError):
            continue
        if tabs and now - ts < _MENU_TTL:
            _MENU_CACHE[url] = (ts, tabs)


def _save_menu_disk():
    path = _menu_file()
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {}
        for url, (ts, tabs) in list(_MENU_CACHE.items())[-40:]:
            payload[url] = {'ts': ts, 'tabs': tabs,
                            'v': _MENU_VERSION}
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle)
    except (OSError, ValueError, TypeError):
        pass


def menu_tabs(url, max_tabs=24, max_hubs=8):
    """Build category tabs from a provider menu, expanding hub sub-menus."""
    if not _MENU_LOADED[0]:
        _MENU_LOADED[0] = True
        _load_menu_disk()
    hit = _MENU_CACHE.get(url)
    if hit and time.time() - hit[0] < _MENU_TTL:
        return hit[1]
    tabs = []
    hubs = [0]

    def walk(menu_url, parent, depth):
        if depth > 4 or len(tabs) >= max_tabs or hubs[0] >= max_hubs:
            return
        for entry in load_url(menu_url):
            if not entry.get('folder'):
                continue
            target = entry.get('url') or ''
            mode = _mode_of(target)
            if not mode:
                continue
            title = _menu_label(entry)
            raw_title = _raw_menu_label(entry)
            if not title:
                continue
            if _is_leaf_mode(mode):
                tabs.append({'title': title, 'raw_title': raw_title,
                             'url': target, 'parent': parent})
            elif _is_hub_mode(mode):
                if hubs[0] >= max_hubs:
                    continue
                hubs[0] += 1
                walk(target, parent or title, depth + 1)
            if len(tabs) >= max_tabs:
                return

    walk(url, '', 0)
    counts = {}
    for tab in tabs:
        counts[tab['title']] = counts.get(tab['title'], 0) + 1
    out = []
    for tab in tabs:
        title = tab['title']
        if counts[title] > 1:
            if tab.get('parent'):
                title = '{} \u00b7 {}'.format(tab['parent'], title)
            elif tab.get('raw_title') and tab['raw_title'] != title:
                title = tab['raw_title']
        out.append({'title': title, 'url': tab['url']})
    if out:
        _MENU_CACHE[url] = (time.time(), out)
        _save_menu_disk()
    return out


def _plugin_url(item):
    params = {'mode': item.get('mode')}
    for key, value in item.items():
        if key not in ('name', 'iconImage', 'mode', 'cm', 'info'):
            params[key] = value
    return PLUGIN + '?' + urlencode(params)


def _icon(name):
    name = name or ''
    if name.startswith(('http://', 'https://', 'special://', 'Default')):
        return name
    return _media_path() + name


def _strip(text):
    return re.sub(r'\[/?[^\]]+\]', '', str(text or '')).strip()


def rail_entries():
    from resources.lib.lists import menus
    entries = [{
        'id': 'home',
        'title': 'Home',
        'kind': 'home',
        'icon': _tv_media('icon_home.png'),
    }]
    for item in menus.root_menu():
        mode = item.get('mode') or ''
        if not mode or mode == 'open_tv_ui':
            continue
        title = _strip(item.get('name') or mode)
        if mode == 'movies_menu':
            title = 'TMDb Movies'
        elif mode == 'tv_menu':
            title = 'TMDb TV Shows'
        entries.append({
            'id': mode,
            'title': title,
            'kind': 'url',
            'url': _plugin_url(item),
            'icon': _icon(item.get('iconImage')),
        })
    return entries


_PROVIDER_PREFIXES = ('trakt', 'mdblist', 'simkl', 'punchplay')
# Lists built by whichever watched provider is active (no provider prefix).
_ACTIVE_PROVIDER_MODES = {
    'next_episodes', 'in_progress_movies',
    'in_progress_tvshows', 'in_progress_episodes',
}


def source_of(url):
    """Which service a row's list comes from, as a PROVIDER_ICONS key.

    The URL already says it: provider-prefixed modes (trakt_*, mdblist_*, ...)
    and the always-TMDb builders (tmdb_*, build_*, list_*) are exact. Modes
    without a prefix (next_episodes, in_progress_*) belong to the active
    provider, which is exactly what built them.
    """
    mode = _mode_of(url)
    if not mode:
        return provider()
    if (mode.startswith('tmdb') or mode.startswith('list_')
            or mode.startswith('build_')):
        return 'tmdb'
    for prov in _PROVIDER_PREFIXES:
        if mode.startswith(prov):
            return prov
    return provider()


def source_icon(url):
    """Media path of the icon for a row's source (empty when unknown)."""
    try:
        from resources.lib.core.config import PROVIDER_ICONS
        path = PROVIDER_ICONS.get(source_of(url), '')
        return path.replace('\\', '/') if path else ''
    except Exception:
        return ''


def source_known(url):
    """True when the URL itself names a list source (TMDb or a provider).

    Provider-agnostic modes (Up Next, In Progress) are built by the active
    provider, so their icon is known too. Seasons/episodes/search listings
    name no service, so the badge keeps only the item count for them instead
    of guessing the active provider's icon.
    """
    mode = _mode_of(url)
    if not mode:
        return False
    if (mode.startswith('tmdb') or mode.startswith('list_')
            or mode.startswith('build_')):
        return True
    if mode in _ACTIVE_PROVIDER_MODES:
        return True
    return any(mode.startswith(prov) for prov in _PROVIDER_PREFIXES)


def _row_source(key):
    """'tmdb' when the TV UI setting asks TMDb for this Home row.

    TMDb watchlist / Up Next / calendar are free, while the provider lists
    can be capped (Trakt watchlist stops at 500 items without Premium).
    """
    try:
        value = xbmcaddon.Addon('plugin.video.tmdbmovies').getSetting(key)
    except Exception:
        value = '0'
    return 'tmdb' if (value or '0') == '1' else 'provider'


def _watchlist_url(media):
    if _row_source('tvui_watchlist_source') == 'tmdb':
        return PLUGIN + '?mode=tmdb_watchlist&type=' + (
            'movie' if media == 'movie' else 'tv')
    prov = provider()
    if prov == 'trakt':
        return PLUGIN + '?mode=trakt_list_items&list_type=watchlist&new_page=1&media_filter=' + (
            'movies' if media == 'movie' else 'shows')
    if prov == 'mdblist':
        return PLUGIN + '?mode=mdblist_watchlist_items&mediatype=' + (
            'movie' if media == 'movie' else 'show') + '&page=1'
    if prov == 'punchplay':
        return PLUGIN + '?mode=punchplay_watchlist_items&mediatype=' + (
            'movie' if media == 'movie' else 'tv')
    return PLUGIN + '?mode=tmdb_watchlist&type=' + (
        'movie' if media == 'movie' else 'tv')


def _calendar_url():
    if _row_source('tvui_calendar_source') == 'tmdb':
        # TMDb My Calendar: movies + episodes from the TMDb watchlist dates.
        return PLUGIN + '?mode=tmdb_calendar_my'
    prov = provider()
    if prov == 'trakt':
        return PLUGIN + '?mode=trakt_calendar&calendar_type=my_combined'
    if prov == 'mdblist':
        return PLUGIN + '?mode=mdblist_calendar'
    if prov == 'punchplay':
        return PLUGIN + '?mode=punchplay_calendar'
    if prov == 'simkl':
        return PLUGIN + '?mode=simkl_calendar'
    return None


def _history_urls():
    prov = provider()
    if prov == 'trakt':
        return [
            ('History Movies',
             PLUGIN + '?mode=trakt_list_items&list_type=history&media_filter=movies'),
            ('History TV',
             PLUGIN + '?mode=trakt_list_items&list_type=history&media_filter=shows'),
        ]
    if prov == 'mdblist':
        return [
            ('History Movies', PLUGIN + '?mode=mdblist_history_items&mediatype=movie&offset=0'),
            ('History TV', PLUGIN + '?mode=mdblist_history_items&mediatype=show&offset=0'),
        ]
    if prov == 'punchplay':
        return [
            ('History Movies', PLUGIN + '?mode=punchplay_history_items&mediatype=movie'),
            ('History TV', PLUGIN + '?mode=punchplay_history_items&mediatype=tv'),
        ]
    if prov == 'simkl':
        return [
            ('History Movies', PLUGIN + '?mode=simkl_history_items&mediatype=movie&offset=0'),
            ('History TV', PLUGIN + '?mode=simkl_history_items&mediatype=show&offset=0'),
        ]
    return []


def _upnext_tab():
    # TV UP NEXT excludes unstarted shows even if the setting allows them.
    if _row_source('tvui_upnext_source') == 'tmdb':
        url = PLUGIN + '?mode=tmdb_up_next&tvui_upnext=1'
    else:
        url = PLUGIN + '?mode=next_episodes&tvui_upnext=1'

    def load():
        entries = load_url(url)
        for entry in entries:
            entry['poster_row'] = True
        return entries

    return {'title': 'UP NEXT', 'url': url, 'loader': load}


def home_tabs():
    tabs = [
        _upnext_tab(),
        _tab('Trending Movies',
             PLUGIN + '?mode=build_movie_list&action=tmdb_movies_trending_day'),
        _tab('Trending TV',
             PLUGIN + '?mode=build_tvshow_list&action=tmdb_tv_trending_day'),
        _tab('In Progress TV', PLUGIN + '?mode=in_progress_tvshows'),
        _tab('In Progress Movies', PLUGIN + '?mode=in_progress_movies'),
        _tab('Watchlist Movies', _watchlist_url('movie')),
        _tab('Watchlist TV', _watchlist_url('tv')),
    ]
    calendar = _calendar_url()
    if calendar:
        tabs.append(_tab('Calendar', calendar))
    for title, url in _history_urls():
        tabs.append(_tab(title, url))
    return tabs
