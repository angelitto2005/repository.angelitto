"""Classic context menu items (same as the classic lists) for TV interface tiles."""
from urllib.parse import parse_qsl, urlencode, urlsplit

import xbmc
import xbmcgui

from resources.lib.core.config import ADDON

PLUGIN = 'plugin://plugin.video.tmdbmovies/'

STATE_MODES = {
    'mark_watched', 'mark_unwatched', 'remove_progress',
    'add_favorite', 'remove_favorite',
    'tmdb_add_watchlist', 'tmdb_remove_watchlist',
    'tmdb_add_favorites', 'tmdb_remove_favorites',
    'tmdb_add_to_list', 'tmdb_remove_from_list',
    'clear_sources_context',
}

LABEL_INFO = '[B][COLOR FF6AFB92]TMDb INFO[/COLOR][/B]'
LABEL_EXTENDED = '[B][COLOR FF33CCFF]TMDb Extended INFO[/COLOR][/B]'
LABEL_TRAILER = '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]'
LABEL_LIBRARY = '[B][COLOR yellow]Add to Library[/COLOR][/B]'
EXTRAS_MODES = {'add_to_library', 'global_info', 'extended_info',
                'play_trailer'}


def _run_plugin(params):
    return 'RunPlugin({}?{})'.format(PLUGIN, urlencode(params))


def _int(value):
    try:
        return int(str(value).strip())
    except Exception:
        return None


def _unique(tag, name):
    try:
        return str(tag.getUniqueID(name) or '')
    except Exception:
        return ''


def action_mode(action):
    try:
        query = dict(parse_qsl(urlsplit(action).query))
        if not query and '(' in action:
            inner = action[action.find('(') + 1:action.rfind(')')]
            query = dict(parse_qsl(urlsplit(inner).query))
        return query.get('mode', '')
    except Exception:
        return ''


def build(entry, tab_url=''):
    if not entry:
        return []
    li = entry.get('li')
    params = dict(parse_qsl(urlsplit(entry.get('url') or '').query))
    tag = None
    if li is not None:
        try:
            tag = li.getVideoInfoTag()
        except Exception:
            tag = None

    def tget(name, default=''):
        if tag is None:
            return default
        try:
            value = getattr(tag, name)()
            return default if value is None else value
        except Exception:
            return default

    tmdb_id = str(params.get('tmdb_id') or
                  (li.getProperty('tmdb_id') if li is not None else '') or
                  _unique(tag, 'tmdb') or '')
    imdb_id = str(params.get('imdb_id') or _unique(tag, 'imdb') or '')
    kind = str(tget('getMediaType', '') or params.get('type', '')).lower()

    season = _int(params.get('season'))
    if season is None:
        value = tget('getSeason', -1)
        season = value if isinstance(value, int) and value > 0 else None
    episode = _int(params.get('episode'))
    if episode is None:
        value = tget('getEpisode', -1)
        episode = value if isinstance(value, int) and value > 0 else None

    item_title = str(params.get('title') or tget('getTitle', '') or '')
    show_title = str(params.get('tv_show_title') or tget('getTVShowTitle', '') or '')
    year = str(params.get('year') or tget('getYear', '') or '')
    if year in ('0', 'None'):
        year = ''
    premiered = str(tget('getFirstAiredAsW3C', '')
                    or tget('getPremieredAsW3C', '') or '')[:10]
    # Kodi's zero date for an unset field; never pass it on as a date.
    if premiered[:4].isdigit() and (int(premiered[:4]) < 1900
                                    or premiered == '2009-04-22'):
        premiered = ''

    if kind == 'movie' or (params.get('type') == 'movie' and season is None):
        content_type, title = 'movie', item_title
        season = episode = None
        ep_name = ''
    elif season is not None and episode is not None:
        content_type, title = 'episode', show_title or item_title
        ep_name = item_title
    elif kind == 'season' or season is not None:
        content_type, title = 'season', show_title or item_title
        ep_name = ''
    elif kind in ('tvshow', 'tv', 'show') or params.get('type') == 'tv':
        content_type, title = 'tv', item_title or show_title
        season = episode = None
        ep_name = ''
    else:
        return []

    if not tmdb_id.isdigit():
        if not title:
            return []
        tmdb_id = ''

    from resources.lib.api.tmdb_api import (
        _get_full_context_menu, extra_context_items)
    favorites_view = 'favorit' in (tab_url or '').lower()
    # Classic menu entries from _get_full_context_menu; the library/INFO/
    # trailers entries are added here for the TV interface only.
    cm = list(_get_full_context_menu(
        tmdb_id, content_type, title, favorites_view, year=year,
        season=season, episode=episode, imdb_id=imdb_id,
        ep_name=ep_name, premiered=premiered) or [])
    cm.extend(extra_context_items(
        tmdb_id, content_type, title, year=year,
        season=season, episode=episode, imdb_id=imdb_id))

    items = [{'label': label, 'action': action} for label, action in cm]
    if content_type == 'episode' and season and episode and tmdb_id.isdigit():
        # Browse entries first, library/INFO/trailers last (classic order).
        from resources.lib.core.utils import episode_nav_items
        extras = []
        base = []
        for item in items:
            if action_mode(item.get('action') or '') in EXTRAS_MODES:
                extras.append(item)
            else:
                base.append(item)
        items = base
        for label, url, kind in episode_nav_items(
                tmdb_id, title, season, episode):
            if kind == 'browse':
                items.append({'label': label, 'special': 'browse', 'url': url})
            else:
                items.append({'label': label,
                              'action': 'RunPlugin({})'.format(url)})
        items.extend(extras)
    return items


def add_to_library(payload):
    try:
        from resources.lib.lists.library import (
            ADDON_ICON, add_to_library as add, is_in_library)
        kind = payload.get('media_type') or 'movie'
        if is_in_library(payload.get('tmdb_id'), kind):
            xbmcgui.Dialog().notification(
                '[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies Library[/COLOR][/B]',
                '[B][COLOR yellow]{0}[/COLOR][/B] already in library'.format(
                    payload.get('title') or ''),
                ADDON_ICON)
            return
        add(tmdb_id=payload.get('tmdb_id'), media_type=kind,
            title=payload.get('title') or '', year=payload.get('year') or '',
            season=payload.get('season'), episode=payload.get('episode'))
    except Exception:
        xbmc.log('[TMDb Movies TV] library add failed: ' + str(
            __import__('traceback').format_exc()), xbmc.LOGERROR)
