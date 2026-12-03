import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlencode, urlparse

import xbmc
import xbmcgui
import xbmcplugin

_LIB = os.path.dirname(os.path.abspath(__file__))
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

import config

ADDON_ID = config.ADDON_ID
BASE_URL = 'plugin://{}/'.format(ADDON_ID)

_ROUTES = {}
_ROOT_ITEMS = []
_SLOW_LISTING = 1.5      # seconds before a listing is worth a log line


def route(name):
    def decorator(func):
        _ROUTES[name] = func
        return func
    return decorator


def add_root(label, mode, image='', folder=True, params=None):
    _ROOT_ITEMS.append((label, mode, image, folder, dict(params or {})))


def build(handle, items, content='videos', cache=False):
    """Listings are not kept in Kodi's on-disk directory cache.

    A context menu is baked into the ListItem when the row is built, so a
    cached directory keeps showing "Subscribe" for a channel you just joined
    (or "Unblock" for a video you just unblocked) until Kodi drops the cache
    by itself. The data itself is already cached here - browse.yt keeps every
    listing in a pickle cache for 10-15 min - so re-running the plugin only
    costs the render, and every menu then matches the current state.
    """
    if handle <= 0:
        return
    if content:
        xbmcplugin.setContent(handle, content)
    if items:
        xbmcplugin.addDirectoryItems(handle, items, len(items))
    xbmcplugin.endOfDirectory(handle, succeeded=True, cacheToDisc=cache)


def finish(handle, update=False, succeeded=True, cache=True):
    if handle <= 0:
        return
    xbmcplugin.endOfDirectory(handle, succeeded=succeeded,
                              updateListing=update, cacheToDisc=cache)


def cancel(handle):
    if handle <= 0:
        return
    xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())


def dispatch(handle, mode, params):
    handler = _ROUTES.get(mode)
    if not handler:
        config.log('Unknown route: {}'.format(mode), xbmc.LOGWARNING)
        finish(handle)
        return
    import time as _time
    _started = _time.time()
    try:
        handler(handle, params)
    except Exception as exc:
        import traceback
        config.log('Route {} failed: {}'.format(mode, exc), xbmc.LOGERROR)
        config.log(traceback.format_exc(), xbmc.LOGERROR)
        finish(handle)
    finally:
        # Only the slow ones, and always written: a listing that took seconds
        # was a cache miss or a slow answer from YouTube, and that is exactly
        # what is invisible with detailed logging off.
        _spent = _time.time() - _started
        if _spent >= _SLOW_LISTING:
            config.log('{} took {:.1f}s (cache expired or slow network)'.format(
                mode, _spent), always=True)


def _page(params):
    try:
        return max(1, int(params.get('page') or 1))
    except (TypeError, ValueError):
        return 1


def _merge_remote(local_entries, remote_entries):
    merged = []
    seen = set()
    for entry in list(local_entries or []) + list(remote_entries or []):
        vid = (entry or {}).get('video_id') or (entry or {}).get('url') or ''
        if vid and vid not in seen:
            seen.add(vid)
            merged.append(entry)
    return merged


# --------------------------------------------------------------------------- root
@route('root')
def root(handle, params):
    import lists
    _build_roots()
    items = []
    for label, mode, image, folder, params in _ROOT_ITEMS:
        url, li, is_folder = lists.folder_item(label, mode, image,
                                               params=params, folder=folder)
        items.append((url, li, is_folder))
    build(handle, items, content=None, cache=False)


def _activate_tv_result(target):
    if not target:
        return
    config.log('TV UI leaving to {}'.format(target), always=True)
    _activate_tv_target(target)


def _activate_tv_target(target):
    # A different query makes the classic root a new directory for Kodi.
    # ActivateWindow/ReplaceWindow with the exact path already open can be a
    # no-op, which left the empty listing on screen after the switch off.
    if target == 'home':
        xbmc.executebuiltin('ReplaceWindow(Home)')
    elif target == 'classic':
        url = BASE_URL + '?mode=root&from=tv'
        xbmc.executebuiltin('ReplaceWindow(Videos,{})'.format(url))


def _tv_busy_active():
    return (xbmc.getCondVisibility('Window.IsActive(busydialog)') or
            xbmc.getCondVisibility('Window.IsActive(busydialognocancel)'))


def _wait_tv_busy(probe=0.4, timeout=5.0):
    """Wait for the directory reload Kodi starts after the TV window closes.

    Returns True when a reload was seen (so it will build Home or the classic
    root by itself) and False when Kodi kept the old empty listing. Only in
    the second case may the caller activate a window, otherwise it would start
    a second plugin invocation in parallel and duplicate every window change.
    """
    ticks = int(probe * 1000)
    while ticks > 0 and not _tv_busy_active():
        xbmc.sleep(25)
        ticks -= 25
    if not _tv_busy_active():
        return False
    remaining = int(timeout * 1000)
    while remaining > 0 and _tv_busy_active():
        xbmc.sleep(50)
        remaining -= 50
    return True


@route('open_settings')
def open_settings(handle, params):
    config.ADDON.openSettings()
    if config.start_in_tv_enabled():
        xbmc.executebuiltin('ReplaceWindow(Home)', True)
        from tvui import open_window
        _activate_tv_result(open_window(tv_only=True))


@route('warm_tv')
def warm_tv(handle, params):
    """Initialize the plugin interpreter early; no UI is opened here."""
    try:
        from tvui import skin
        from tvui import model as _model
        from tvui import window as _window

        skin.prepare()
    except Exception as exc:
        config.log('TV warm route failed: {}'.format(exc))
    finish(handle)


@route('open_tv_ui')
def open_tv_ui(handle, params):
    from tvui import open_window

    target = open_window(close_busy=handle > 0)
    if target:
        config.log('TV UI leaving to {}'.format(target), always=True)
    if handle > 0:
        finish(handle, cache=False)
        _wait_tv_busy()
        if target:
            _activate_tv_target(target)
            config.clear_tv_exit()
        elif config.start_in_tv_enabled():
            config.mark_tv_exit()
            _activate_tv_target('home')
        return
    _activate_tv_result(target)


# --------------------------------------------------------------- YouTube TV
_EXPLORE = (
    ('sports', 32539, 'sport', ('SPORT', 'TROPHY'), 'FEtopics_sports'),
    ('music', 32540, 'music', ('MUSIC',), 'FEtopics_music'),
    ('podcasts', 32541, 'podcast', ('PODCAST', 'BROADCAST'),
     'FEtopics_podcasts'),
    ('news', 32542, 'news', ('NEWS',), 'FEtopics_news'),
    ('gaming', 32543, 'games', ('GAME',), 'FEtopics_gaming'),
    ('live', 32103, 'live', ('LIVE',), 'FEtopics_live'),
)


def _tile_folder(entry):
    """A TV tile, opened through the route that fits it."""
    import lists
    title = (lists.clean_title(entry.get('title') or '')
             or entry.get('title') or '')
    browse_id = entry.get('browse_id') or ''
    content_id = entry.get('content_id') or ''
    browse_params = entry.get('browse_params') or ''
    if entry.get('kind') == 'show':
        mode, params = 'tv_show', {
            'browse_id': browse_id or content_id,
            'params': browse_params, 'title': title}
    elif browse_id == 'FEhistory':
        mode, params = 'history', {}
    elif (browse_id == 'FEmy_youtube'
          or content_id == 'FEmy_youtube'):
        mode, params = 'watch_later', {}
    elif browse_id == 'FEplaylist_aggregation':
        mode, params = 'saved_playlists', {}
    elif browse_id.startswith('VL'):
        playlist_id = browse_id[2:]
        if playlist_id.startswith('RD'):
            mode, params = 'tv_mix', {'playlist_id': playlist_id}
        else:
            mode, params = 'playlist', {'url': playlist_id}
    elif entry.get('query'):
        mode, params = 'search_results', {'q': entry['query']}
    elif browse_id or content_id.startswith('SC'):
        mode, params = 'tv_show', {
            'browse_id': browse_id or content_id,
            'params': browse_params, 'title': title}
    else:
        return None
    return lists.folder_item(title, mode, entry.get('image'), params,
                             folder_icon=True)


_MORE_TILE_TITLES = frozenset((
    'mai multe', 'more', 'show more', 'see more', 'vezi mai multe',
    'arată mai multe', 'arata mai multe'))


def _is_more_tile(entry):
    if entry.get('kind') != 'tile':
        return False
    title = str(entry.get('title') or '').strip().casefold()
    return title in _MORE_TILE_TITLES


def _tv_items(entries):
    """A TV page's rows as list items, with the videos kept for autoplay."""
    import lists
    entries = [entry for entry in lists.filter_blocked(entries or [])
               if not _is_more_tile(entry)]
    # The YouTube plugin reads the watch pages of the listed videos before it
    # draws them, so every info panel has the description. Do the same here;
    # the answers are cached, so this only costs on the first visit.
    missing = [entry for entry in entries
               if entry.get('kind') == 'video' and entry.get('video_id')
               and not entry.get('is_paid') and not entry.get('is_shorts')
               and not entry.get('snippet')]
    if missing:
        filled = lists.fill_missing_meta(missing, timeout=8.0, workers=16)
        by_id = {entry.get('video_id'): entry for entry in filled}
        entries = [by_id.get(entry.get('video_id'), entry)
                   if entry.get('kind') == 'video' else entry
                   for entry in entries]
    items = []
    videos = []
    for entry in entries:
        kind = entry.get('kind')
        if kind == 'video':
            if not entry.get('video_id') or entry.get('is_paid'):
                continue
            videos.append(entry)
            items.append(lists.video_item(entry, 'play'))
        elif kind == 'playlist' and entry.get('playlist_id'):
            title = (lists.clean_title(entry.get('title') or '')
                     or entry.get('title') or entry['playlist_id'])
            playlist_id = entry['playlist_id']
            if playlist_id.startswith('RD'):
                # Mixes are generated on the fly and have no VL page; they
                # are listed from the watch-next panel instead.
                mode, params = 'tv_mix', {'playlist_id': playlist_id}
            else:
                mode, params = 'playlist', {'url': playlist_id}
            items.append(lists.folder_item(
                title, mode, entry.get('image'), params,
                description=str(entry.get('count') or ''),
                folder_icon=True))
        elif kind == 'channel' and entry.get('url'):
            title = (lists.clean_title(entry.get('title') or '')
                     or entry.get('title') or entry['url'])
            channel_id = (entry.get('channel_id') or entry['url'].rstrip('/')
                          .rsplit('/', 1)[-1])
            if str(channel_id).startswith('UC'):
                items.append(lists.folder_item(
                    title, 'tv_channel', entry.get('image'),
                    {'browse_id': channel_id, 'url': entry['url'],
                     'title': title},
                    description=(entry.get('views') or entry.get('subs') or ''),
                    folder_icon=True))
            else:
                items.append(lists.folder_item(
                    title, 'channel', entry.get('image'),
                    {'url': entry['url'], 'title': entry.get('title') or ''},
                    description=(entry.get('views') or entry.get('subs') or ''),
                    folder_icon=True))
        elif kind in ('tile', 'show'):
            item = _tile_folder(entry)
            if item:
                items.append(item)
    if videos:
        lists.set_context(videos)
    return items


_TV_ROWS_PER_PAGE = 12
_TV_SHELF_ITEMS_PER_PAGE = 10


def _shelf_folders(shelves, source, browse_id, offset=0, indices=None,
                   labels=None):
    """One folder per YouTube shelf, with a short preview as its plot."""
    import lists
    items = []
    for position, shelf in enumerate(shelves or []):
        index = offset + position if indices is None else indices[position]
        raw_title = shelf.get('title') or config.T(32549) or 'Featured'
        title = ((labels or {}).get(index)
                 or lists.clean_title(raw_title) or raw_title)
        preview = []
        for entry in (shelf.get('items') or [])[:8]:
            name = lists.clean_title(entry.get('title') or '')
            if name:
                preview.append('[B]{}[/B]'.format(name))
        items.append(lists.folder_item(
            title, 'tv_shelf', shelf.get('image') or config.icon('videos'),
            {'source': source, 'browse_id': browse_id or '',
             'index': str(index), 'title': raw_title},
            description='\n'.join(preview), folder_icon=True))
    return items


def _looks_like_library_playlists(title):
    title = str(title or '').casefold()
    return any(word in title for word in (
        'playlist', 'liste', 'redare', 'lista', 'wiedergabeliste'))


def _looks_like_library_history(title):
    title = str(title or '').casefold()
    return any(word in title for word in (
        'history', 'istoric', 'histor', 'historial', 'verlauf',
        'cronologia'))


def _looks_like_watch_later(title):
    title = str(title or '').casefold()
    return any(word in title for word in (
        'watch later', 'later', 'mai tarziu', 'mai târziu', 'ulterior',
        'mas tarde', 'a plus tard', 'spater', 'guarda piu tardi',
        'vizioneaza', 'vizionează', 'tarziu', 'târziu'))


def _looks_like_liked(title):
    title = str(title or '').casefold()
    return any(word in title for word in (
        'liked', 'apreciate', 'appreciated', 'me gusta', 'gefällt',
        'mi piace', 'positively'))


def _show_tv_shelves(handle, shelves, source, browse_id, listing_mode, page=1,
                     page_params=None):
    """List the shelves as folders; a single untitled shelf is shown flat."""
    import lists
    if not shelves:
        return False
    if page == 1 and len(shelves) == 1 and shelves[0].get('untitled'):
        entries = shelves[0].get('items') or []
        items = _tv_items(entries)
        if not items:
            return False
        lists.set_listing(listing_mode,
                          {'browse_id': browse_id} if browse_id else {}, 1)
        token = shelves[0].get('continuation') or ''
        if token:
            items.append(lists.folder_item(
                '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                    config.T(32160).format(2)),
                'tv_shelf', config.icon('nextpage'),
                {'source': source, 'browse_id': browse_id or '',
                 'index': '0', 'title': shelves[0].get('title') or '',
                 'token': token, 'page': 2}, folder_icon=True))
        build(handle, items, content='videos')
        return True
    start = (page - 1) * _TV_ROWS_PER_PAGE
    visible = shelves[start:start + _TV_ROWS_PER_PAGE]
    if not visible:
        finish(handle)
        return True
    items = _shelf_folders(visible, source, browse_id, offset=start)
    if len(shelves) > start + _TV_ROWS_PER_PAGE:
        next_params = dict(page_params or {})
        next_params['page'] = page + 1
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            listing_mode, config.icon('nextpage'), next_params,
            folder_icon=True))
    build(handle, items, content='videos')
    return True


@route('home')
def home(handle, params):
    """Personalized YouTube TV home, or a local/public fallback signed out."""
    import lists
    from browse import tv as ytv
    if _show_tv_shelves(handle, ytv.shelves('home'), 'home', '', 'home',
                        page=_page(params)):
        return
    items = []
    for mode, label_id, image in (
            ('feed', 32534, 'feed'),
            ('explore', 32538, 'charts')):
        if config.menu_enabled(mode):
            items.append(lists.folder_item(
                config.T(label_id), mode, config.icon(image)))
    try:
        from account import youtube_sync
        if not youtube_sync.status().get('connected'):
            items.append(lists.action_item(
                '[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32128)),
                'login', config.icon('subscribe'),
                description=config.T(32195), folder=False))
    except Exception:
        pass
    build(handle, items, content=None)


@route('shorts')
def shorts(handle, params):
    import lists
    from browse import tv as ytv
    entries = ytv.shorts(limit=30)
    items = _tv_items(entries)
    if not items:
        _notify(config.T(32545))
        finish(handle)
        return
    lists.set_listing('shorts', {}, 1)
    build(handle, items, content='videos')


@route('explore')
def explore(handle, params):
    """The topic folders from YouTube's own guide, with local fallbacks."""
    import lists
    from browse import tv as ytv
    entries = ytv.guide()
    items = []
    for key, label_id, image, icon_words, fallback_id in _EXPLORE:
        if not config.menu_enabled(key):
            continue
        entry = {}
        for candidate in entries:
            icon = str(candidate.get('icon') or '').upper()
            if candidate.get('browse_id') == fallback_id or any(
                    word in icon for word in icon_words):
                entry = candidate
                break
        title = entry.get('title') or config.T(label_id)
        browse_id = entry.get('browse_id') or fallback_id
        if not browse_id:
            continue
        title = lists.clean_title(title) or title
        items.append(lists.folder_item(
            title, 'tv_topic', config.icon(image),
            {'browse_id': browse_id, 'title': title}))
    for mode, label_id, image in (
            ('trending', 32101, 'trending'),
            ('charts', 32105, 'charts'),
            ('random_music', 32102, 'random')):
        if config.menu_enabled(mode):
            items.append(lists.folder_item(
                config.T(label_id), mode, config.icon(image)))
    build(handle, items, content=None)


@route('tv_topic')
def tv_topic(handle, params):
    import lists
    from browse import tv as ytv
    browse_id = params.get('browse_id') or ''
    title = params.get('title') or ''
    if browse_id and _show_tv_shelves(
            handle, ytv.shelves('topic', browse_id), 'topic', browse_id,
            'tv_topic', page=_page(params),
            page_params={'browse_id': browse_id, 'title': title}):
        return
    entries = ytv.topic_entries(browse_id) if browse_id else []
    items = _tv_items(entries)
    if not items:
        _notify(config.T(32545))
        finish(handle)
        return
    lists.set_listing('tv_topic', {'browse_id': browse_id, 'title': title}, 1)
    build(handle, items, content='videos' if any(
        entry.get('kind') == 'video' for entry in entries) else None)


@route('tv_channel')
def tv_channel(handle, params):
    """A channel as YouTube TV shows it: its own shelves, not the classic tabs."""
    import lists
    from browse import tv as ytv
    browse_id = params.get('browse_id') or ''
    title = params.get('title') or ''
    url = params.get('url') or ''
    if browse_id and _show_tv_shelves(
            handle, ytv.shelves('topic', browse_id), 'topic', browse_id,
            'tv_channel', page=_page(params),
            page_params={'browse_id': browse_id, 'url': url, 'title': title}):
        return
    channel(handle, {'url': url or (
        'https://www.youtube.com/channel/' + browse_id if browse_id else ''),
        'title': title})


@route('tv_show')
def tv_show(handle, params):
    """A show or film page: season folders, or its episodes when it has none."""
    import lists
    from browse import tv as ytv
    browse_id = params.get('browse_id') or ''
    browse_params = params.get('params') or ''
    title = params.get('title') or ''
    page = _page(params)
    if not browse_id:
        _notify(config.T(32545))
        finish(handle)
        return
    show = ytv.show_page(browse_id, browse_params)
    seasons = (show or {}).get('seasons') or []
    if seasons:
        image = (show or {}).get('image') or config.icon('videos')
        items = []
        for season in seasons:
            label = (lists.clean_title(season.get('title') or '')
                     or season.get('title') or '')
            if not label or not season.get('token'):
                continue
            items.append(lists.folder_item(
                label, 'tv_season', image,
                {'token': season['token'], 'browse_id': browse_id,
                 'title': label},
                description=(show or {}).get('description') or '',
                folder_icon=True))
        if items:
            lists.set_listing('tv_show', {'browse_id': browse_id,
                                          'title': title}, 1)
            build(handle, items, content='videos')
            return
    entries = (show or {}).get('episodes') or []
    paid = (show or {}).get('paid') or 0
    if entries:
        items = _tv_items(entries)
        if items:
            lists.set_listing('tv_show', {'browse_id': browse_id,
                                          'title': title}, 1)
            token = (show or {}).get('token') or ''
            if token:
                items.append(lists.folder_item(
                    '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                        config.T(32160).format(page + 1)),
                    'tv_season', config.icon('nextpage'),
                    {'token': token, 'browse_id': browse_id, 'title': title},
                    folder_icon=True))
            build(handle, items, content='videos')
            return
    if paid:
        _notify(config.T(32550))
        finish(handle)
        return
    if _show_tv_shelves(handle, ytv.shelves('topic', browse_id), 'topic',
                        browse_id, 'tv_topic', page=page,
                        page_params={'browse_id': browse_id,
                                     'title': title}):
        return
    entries = ytv.topic_entries(browse_id) if browse_id else []
    items = _tv_items(entries)
    if not items:
        _notify(config.T(32545))
        finish(handle)
        return
    lists.set_listing('tv_topic', {'browse_id': browse_id, 'title': title}, 1)
    build(handle, items, content='videos' if any(
        entry.get('kind') == 'video' for entry in entries) else None)


@route('tv_season')
def tv_season(handle, params):
    """The episodes behind one season button."""
    import lists
    from browse import tv as ytv
    token = params.get('token') or ''
    title = params.get('title') or ''
    page = _page(params)
    if not token:
        _notify(config.T(32545))
        finish(handle)
        return
    entries, next_token, paid = ytv.season_page(token)
    items = _tv_items(entries)
    if not items and not next_token:
        _notify(config.T(32550) if paid else config.T(32545))
        finish(handle)
        return
    lists.set_listing('tv_season', {'token': token, 'title': title}, page)
    if next_token:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            'tv_season', config.icon('nextpage'),
            {'token': next_token, 'title': title, 'page': page + 1},
            folder_icon=True))
    build(handle, items, content='videos')


@route('tv_mix')
def tv_mix(handle, params):
    """A Mix (RD...) listing, read from YouTube's watch-next panel."""
    import lists
    from browse import tv as ytv
    playlist_id = params.get('playlist_id') or ''
    token = params.get('token') or ''
    page = _page(params)
    if not playlist_id:
        _notify(config.T(32545))
        finish(handle)
        return
    entries, next_token = ytv.mix_page(playlist_id, token)
    items = _tv_items(entries)
    if not items and not next_token:
        _notify(config.T(32545))
        finish(handle)
        return
    lists.set_listing('tv_mix', {'playlist_id': playlist_id}, page)
    if next_token:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            'tv_mix', config.icon('nextpage'),
            {'playlist_id': playlist_id, 'token': next_token,
             'page': page + 1}, folder_icon=True))
    build(handle, items, content='videos')


def _collect_shelf_page(ytv, source, browse_id, index, title, token):
    """One shelf page of ten clips, following its continuation when needed."""
    if token:
        shelf = {'title': title, 'items': [], 'continuation': token}
    else:
        shelf = ytv.select_shelf(source, browse_id, index, title) or {}
    entries = []
    seen = set()

    def add(rows):
        for entry in rows or []:
            key = (entry.get('video_id') or entry.get('playlist_id')
                   or entry.get('url'))
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            entries.append(entry)

    add(shelf.get('items'))
    next_token = shelf.get('continuation') or ''
    while next_token and len(entries) < _TV_SHELF_ITEMS_PER_PAGE:
        rows, after = ytv.more_shelf(source, browse_id, next_token)
        if not rows:
            next_token = ''
            break
        before = len(entries)
        add(rows)
        next_token = after if after and after != next_token else ''
        if len(entries) == before:
            next_token = ''
    return entries, next_token


@route('tv_shelf')
def tv_shelf(handle, params):
    """One shelf: a ten clip page, and the next page inside the same shelf."""
    import lists
    from browse import tv as ytv
    source = params.get('source') or 'topic'
    browse_id = params.get('browse_id') or ''
    title = params.get('title') or ''
    index = params.get('index') or ''
    token = params.get('token') or ''
    page = _page(params)
    entries, next_token = _collect_shelf_page(
        ytv, source, browse_id, index, title, token)
    items = _tv_items(entries)
    if not items and not next_token:
        _notify(config.T(32545))
        finish(handle)
        return
    lists.set_listing('tv_shelf', {
        'source': source, 'browse_id': browse_id, 'index': str(index),
        'title': title}, page)
    if next_token:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            'tv_shelf', config.icon('nextpage'),
            {'source': source, 'browse_id': browse_id, 'index': str(index),
             'title': title, 'token': next_token,
             'page': page + 1}, folder_icon=True))
    build(handle, items, content='videos')


@route('library')
def library(handle, params):
    """The account library, with the YouTube shelves and the local extras."""
    import lists
    import store
    connected = False
    try:
        from account import youtube_sync
        connected = bool(youtube_sync.status().get('connected'))
    except Exception:
        connected = False
    if connected:
        from browse import tv as ytv
        shelves = ytv.shelves('library')
        liked = watch = history = other = None
        for index, shelf in enumerate(shelves):
            # The untitled Featured shelf is only a shortcut grid; its useful
            # entries are listed explicitly below, so it is not shown as is.
            if shelf.get('untitled'):
                continue
            title = shelf.get('title') or ''
            if _looks_like_library_playlists(title):
                continue
            if _looks_like_watch_later(title):
                watch = (index, shelf)
            elif _looks_like_library_history(title):
                history = (index, shelf)
            elif _looks_like_liked(title):
                liked = (index, shelf)
            elif other is None:
                other = (index, shelf)
        if liked is None:
            liked = other
        def preview_description(entries):
            lines = []
            for entry in entries:
                name = lists.clean_title(entry.get('title') or '')
                line = '[B]{}[/B]'.format(name) if name else ''
                if line and line not in lines:
                    lines.append(line)
                if len(lines) >= 8:
                    break
            return '\n'.join(lines)

        history_image = ''
        history_preview = []
        try:
            for entry in store.get_history():
                if not history_image:
                    history_image = (
                        entry.get('image')
                        or lists.thumbnail(entry.get('video_id') or ''))
                history_preview.append(entry)
                if history_image and len(history_preview) >= 8:
                    break
        except Exception:
            pass
        your_image = ''
        your_preview = []
        try:
            for shelf in ytv.shelves('topic', 'FEmy_videos'):
                for entry in shelf.get('items') or []:
                    if entry.get('kind') != 'video':
                        continue
                    if not your_image:
                        your_image = (
                            entry.get('image')
                            or lists.thumbnail(entry.get('video_id') or ''))
                    your_preview.append(entry)
                if your_image and len(your_preview) >= 8:
                    break
        except Exception:
            pass
        items = [lists.folder_item(
            config.T(32554), 'saved_playlists',
            config.icon('playlists'), folder_icon=True)]
        if liked:
            index, shelf = liked
            items.extend(_shelf_folders(
                [shelf], 'library', '', indices=[index]))
        if watch:
            index, shelf = watch
            items.extend(_shelf_folders(
                [shelf], 'library', '', indices=[index]))
        else:
            items.append(lists.folder_item(
                config.T(32108), 'watch_later',
                config.icon('watchlater'), folder_icon=True))
        items.append(lists.folder_item(
            config.T(32553), 'tv_topic',
            your_image or config.icon('videos'),
            {'browse_id': 'FEmy_videos', 'title': config.T(32553)},
            description=preview_description(your_preview),
            folder_icon=True))
        items.append(lists.folder_item(
            config.T(32552), 'history',
            history_image or config.icon('history'),
            {'local': '1'},
            description=preview_description(history_preview),
            folder_icon=True))
        if history:
            index, shelf = history
            items.extend(_shelf_folders(
                [shelf], 'library', '', indices=[index],
                labels={index: config.T(32551)}))
        else:
            items.append(lists.folder_item(
                config.T(32551), 'tv_topic', config.icon('history'),
                {'browse_id': 'FEhistory', 'title': config.T(32551)},
                folder_icon=True))
        items.append(lists.folder_item(
            config.T(32555), 'my_youtube',
            config.icon('settings_white'), folder_icon=True))
        build(handle, items, content='videos')
        return
    items = [
        lists.folder_item(config.T(32108), 'watch_later',
                          config.icon('watchlater')),
        lists.folder_item(config.T(32109), 'history',
                          config.icon('history'), folder_icon=True),
        lists.action_item(
            '[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32128)),
            'login', config.icon('subscribe'),
            description=config.T(32195), folder=False),
    ]
    build(handle, items, content='videos')


# ----------------------------------------------------------------- diagnostics
@route('netcheck')
def netcheck(handle, params):
    """Network/TLS identity report for this device (resources/lib/netcheck.py).

    Logs every line and shows the report in a text viewer, so the same report
    can be collected from a Windows PC and from an Android box and diffed - the
    "not a bot" gate is per egress IP, and two devices in one house rarely share
    one. Run it on a headless box from a PC (webserver enabled):

    Files.GetDirectory on
    plugin://plugin.video.tmdbm.trailers/?mode=netcheck  (add &video=<id>
    to also send one player API request and see the playabilityStatus).
    """
    import netcheck as _netcheck
    report = _netcheck.run(api_video=params.get('video') or params.get('api'))
    try:
        xbmcgui.Dialog().textviewer('TMDbM Trailers - netcheck', report)
    except Exception:
        pass
    finish(handle)


# ------------------------------------------------------------------------ search
@route('search')
def search(handle, params):
    import lists
    import store
    prefill = str(params.get('q') or '').strip()
    items = []
    if prefill:
        items.append(lists.action_item(
            config.T(32113), 'search_input', config.icon('search'),
            {'q': prefill},
            config.T(32181).format(prefill), folder=False))
        items.append(lists.action_item(
            config.T(32114), 'search_input', config.icon('search'), {},
            folder=False))
    else:
        items.append(lists.action_item(
            config.T(32112), 'search_input', config.icon('search'), {},
            folder=False))
    for query in store.get_searches():
        items.append(lists.folder_item(
            query, 'search_types',
            config.icon('trailers') or config.addon_icon() or config.icon('search'),
            {'q': query},
            cm=[('[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32115)),
                 lists.run_plugin('forget_search', {'q': query}))][0:3]))
    if store.get_searches():
        items.append(lists.action_item(
            '[COLOR FFFF5555]{}[/COLOR]'.format(config.T(32116)), 'clear_searches',
            config.icon('history')))
    build(handle, items, content=None)


@route('search_input')
def search_input(handle, params):
    import store
    default = str(params.get('q') or '')
    query = xbmcgui.Dialog().input(config.T(32112), default,
                                    type=xbmcgui.INPUT_ALPHANUM)
    if not query:
        return
    store.add_search(query)
    target = BASE_URL + '?' + urlencode({'mode': 'search_types', 'q': query})
    xbmc.executebuiltin('Container.Update({})'.format(target))


@route('forget_search')
def forget_search(handle, params):
    import store
    store.remove_search(params.get('q'))
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('clear_searches')
def clear_searches(handle, params):
    import store
    store.clear_searches()
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('search_types')
def search_types(handle, params):
    import lists
    query = params.get('q') or ''
    items = [
        lists.folder_item(config.T(32117), 'search_results',
                          config.icon('videos'), {'q': query, 'kind': 'video'}),
        lists.folder_item(config.T(32118), 'search_results',
                          config.icon('subscribedch'),
                          {'q': query, 'kind': 'channel'}),
        lists.folder_item(config.T(32119), 'search_results',
                          config.icon('playlists'),
                          {'q': query, 'kind': 'playlist'}),
        lists.folder_item(config.T(32104), 'search_results',
                          config.icon('trailers'),
                          {'q': query, 'kind': 'trailer'}),
    ]
    build(handle, [item[0:3] for item in items], content=None)


@route('search_results')
def search_results(handle, params):
    import lists
    from browse import constants, localization, yt
    from music import detect
    query = str(params.get('q') or '').strip()
    kind = params.get('kind') or 'video'
    page = _page(params)
    per_page = constants.results_per_page()

    if kind == 'channel':
        def fetch(limit):
            return yt.search_channels(query, limit=limit)
        items, content = lists.paged(
            fetch, lambda entry: lists.folder_item(
                entry['title'] or entry['channel_id'], 'channel',
                entry['image'], {'url': 'https://www.youtube.com/channel/' +
                                 entry['channel_id'],
                                 'title': entry.get('title') or '',
                                 'image': entry.get('image') or ''},
                description=' '.join(x for x in (entry['subs'], entry['count']) if x)),
            'search_results', {'q': query, 'kind': 'channel'}, page=page)
    elif kind == 'playlist':
        def fetch(limit):
            return yt.search_playlists(query, limit=limit)

        def _pl_builder(entry):
            entry = entry or {}
            if not entry.get('playlist_id'):
                return None
            _title = (lists.clean_title(entry.get('title') or '')
                      or entry.get('title') or '')
            return lists.folder_item(
                _title, 'playlist', entry['image'],
                {'url': entry['playlist_id']},
                description=' '.join(x for x in (entry['channel'], entry['count']) if x),
                cm=[('[B][COLOR FF00CED1]Import playlist[/COLOR][/B]',
                     lists.run_plugin('local_playlist_import',
                                      {'pid': entry['playlist_id'],
                                       'title': _title}))])

        items, content = lists.paged(
            fetch, _pl_builder,
            'search_results', {'q': query, 'kind': 'playlist'}, page=page)
    elif kind == 'trailer':
        search_query = '{} {}'.format(query, localization.trailer_query()).strip()
        def fetch(limit):
            return yt.trailer_videos(search_query, limit=limit)
        items, content = lists.paged(
            fetch, lambda entry: lists.video_item(entry, 'play'),
            'search_results', {'q': query, 'kind': 'trailer'}, page=page)
    else:
        requested = page * per_page + 1
        try:
            entries = yt.search_videos(query, limit=requested)
        except Exception as exc:
            config.log('search_results page {} failed: {}'.format(page, exc))
            entries = []
        _save_music_pool(entries, query)

        def fetch(limit):
            return entries
        def builder(entry):
            mode = 'music_play' if detect.looks_like_music(entry, query) else 'play'
            return lists.video_item(entry, mode)
        items, content = lists.paged(fetch, builder, 'search_results',
                                     {'q': query, 'kind': 'video'}, page=page)
    build(handle, items, content=content)


def _save_music_pool(entries, hint=''):
    from music import detect, queue
    from browse import constants, yt
    if not constants.autoplay_next():
        return
    candidates = [entry for entry in entries if detect.looks_like_music(entry, hint)]
    if len(candidates) < 10 and hint:
        try:
            extra = yt.search_videos('{} official video'.format(hint), limit=40)
        except Exception as exc:
            config.log('music top-up search failed: {}'.format(str(exc)[:100]),
                       xbmc.LOGWARNING)
            extra = []
        candidates.extend(entry for entry in extra
                          if detect.looks_like_music(entry, 'official video'))
    if len(candidates) >= 2:
        queue.save_pool(queue.pool() + candidates)


# ----------------------------------------------------------------------- browsing
def _trending_query():
    from browse import constants, localization
    return localization.trending_query(constants.trending_category())


def _live_query():
    from browse import constants, localization
    return localization.category_query(constants.live_category(), live=True)


def _trailer_query():
    from browse import localization
    return localization.trailer_query()


def _music_query():
    from browse import localization
    return localization.category_query('music')


# Random music always asks for a deep page (the route shuffles whatever comes
# back), so its cache key never matches the plain Trending one.
_RANDOM_MUSIC_FLOOR = 60


def _abort_exc(exc):
    """True when the failure is only Kodi closing under a background worker."""
    try:
        import guard
        return guard.is_abort(exc)
    except Exception:
        return False


def warm_first_pages():
    """Fetch the first page of the heavy listings up front.

    The arguments are the ones the routes build for page 1 (see lists.paged:
    limit = per_page + 1), so opening those lists later is a cache hit instead
    of a request. Random music is included because it only shuffles what the
    cache returns, so warming changes nothing about what it shows. Opt-in
    through the prefetch setting, because a request the user never needed is
    exactly what we do not want to spend.
    """
    from browse import constants, yt
    import lists
    import time
    per_page = constants.results_per_page()
    # The amounts come from the very helpers the routes use, so warming a
    # listing and opening it can never ask for different numbers. With block
    # rules active that difference is real: Trending asks for forty nine rows
    # while warming thirty one, and the cache keys on the amount, so the warmed
    # copy was never the one the route asked for.
    trending_one = lists.rows_to_fetch(per_page)
    random_one = max(lists.rows_to_fetch(per_page), _RANDOM_MUSIC_FLOOR)
    blocked_one = lists.page_fetch_amount(1, blocked=True)
    # One entry per warmed listing: (log name, root mode, query, fetcher,
    # amount). A folder switched off in Settings > Menu is dropped here too, so
    # the start-up burst only spends requests on listings that can be opened.
    targets = [target for target in (
        ('trending', 'trending', _trending_query(),
         yt.trending_videos, trending_one),
        ('trailers', 'trailers', _trailer_query(),
         yt.trailer_videos, blocked_one),
        ('random music', 'random_music', _music_query(),
         yt.trending_videos, random_one),
    ) if config.menu_enabled(target[1])]
    if not targets:
        config.log('prefetch: all warmed listings are off in Settings > Menu',
                   always=True)
        return
    # Side by side, not one after another: Live alone takes about ten seconds
    # on a cold cache, and doing them in turn left Trailers and Random Music
    # unwarmed for ten seconds after start. Four threads, four requests, one
    # burst instead of a queue - the same shape the feed warming already uses.
    started = time.time()

    def _warm(target):
        name, _mode, query, fetch, limit = target
        mark = time.time()
        try:
            import guard
            guard.check()
            fetch(query, limit=limit)
            config.log('prefetch: {} warmed ({} items) in {:.1f}s'.format(
                name, limit, time.time() - mark), always=True)
        except Exception as exc:
            if _abort_exc(exc):
                return
            config.log('prefetch {} failed: {}'.format(name, str(exc)[:120]),
                       xbmc.LOGWARNING, always=True)

    with ThreadPoolExecutor(max_workers=len(targets)) as pool:
        list(pool.submit(_warm, target) for target in targets)
    config.log('prefetch: all warm after {:.1f}s'.format(time.time() - started),
               always=True)


@route('trending')
def trending(handle, params):
    import lists
    from browse import constants, yt
    from music import detect, queue
    category_id = constants.trending_category()
    music_folder = category_id == 'music'
    page = _page(params)
    entries = yt.trending_videos(_trending_query(),
                             limit=lists.rows_to_fetch(
                                 page * constants.results_per_page()))
    if music_folder:
        queue.save_pool([entry for entry in entries if detect.looks_like_music(entry)])

    def builder(entry):
        mode = 'music_play' if (music_folder and detect.looks_like_music(entry)) else 'play'
        return lists.video_item(entry, mode)
    items, content = lists.paged(lambda limit: entries, builder, 'trending',
                                 {}, page=page, blocked=True, fill=True,
                                 fill_timeout=2.0)
    build(handle, items, content=content)
    # The rest of the metadata continues behind the listing; the next open
    # reads it from the store instead of waiting on the network again.
    _fill_dates_bg(entries)


@route('live')
def live(handle, params):
    import lists
    from browse import yt
    page = _page(params)
    items, content = lists.paged(
        lambda limit: yt.live_videos(_live_query(), limit=limit),
        lambda entry: lists.video_item(entry, 'play'),
        'live', {}, page=page, blocked=True)
    build(handle, items, content=content)


@route('trailers')
def trailers(handle, params):
    import lists
    from browse import yt
    page = _page(params)
    items, content = lists.paged(
        lambda limit: yt.trailer_videos(_trailer_query(), limit=limit),
        lambda entry: lists.video_item(entry, 'play'),
        'trailers', {}, page=page, blocked=True, fill=True)
    build(handle, items, content=content)


@route('charts')
def charts(handle, params):
    import lists
    from browse import yt
    sections = yt.chart_sections()
    items = [lists.folder_item(
        config.T(32120), 'chart_artists', config.icon('topartists'), {})]
    for entry in sections:
        if not entry.get('playlist_id'):
            continue
        _title = (lists.clean_title(entry.get('title') or '')
                  or entry.get('title') or '')
        items.append(lists.folder_item(
            _title, 'chart_videos',
            entry.get('image') or config.icon('charts'),
            {'url': entry.get('playlist_id'), 'title': _title},
            cm=[('[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32142)),
                 lists.run_plugin('local_playlist_import',
                                  {'pid': entry.get('playlist_id'),
                                   'title': _title}))]))
    build(handle, [item[0:3] for item in items], content=None)


_FILL_DATES = {'busy': False}


def _fill_dates_bg(entries, refresh=False):
    """Finish the metadata fill the directory timeout had to cut off.

    Music charts carry no date at all, so the first visit only fills what fits
    in the listing deadline. This runs the rest in the background and the next
    visit shows them.

    The lists that are read from local files (History, Watch Later, a local
    playlist) paint straight away and pass refresh=True, because their rows
    only miss the channel, views, date and plot - so there is something to show
    immediately.

    The automatic repaint was removed: a `Container.Refresh` from this thread
    landed ~1s after a Stop, right on top of the media window re-initialising
    and a Back navigation - and Kodi crashed (Android log 03:02:45.4 stop ->
    03:02:46.4 refresh, the last line before the crash). The data is already in
    the store, so the next render shows it; the price is a list without the
    dates until then.
    """
    import threading as _threading
    entries = [dict(entry or {}) for entry in entries or []]
    if not entries or _FILL_DATES['busy']:
        return

    def _run():
        try:
            import guard
            guard.check()
            import lists
            done, healed = lists.fill_missing_meta(entries, timeout=60.0,
                                                   return_healed=True)
            dated = sum(1 for entry in done if lists.entry_date(entry))
            config.log('background meta fill: {}/{} with a date'.format(
                dated, len(done)), always=True)
            # No Container.Refresh from here (see docstring): a background
            # refresh over a Stop / Back navigation crashed Kodi.
            if refresh and healed:
                config.log('background meta fill: dates will show on the next '
                           'open of the list')
        except Exception as exc:
            if _abort_exc(exc):
                return
            config.log('background meta fill failed: {}'.format(exc))
        finally:
            _FILL_DATES['busy'] = False

    _FILL_DATES['busy'] = True
    try:
        import guard
        guard.worker(_run, name='meta-fill')
    except Exception:
        _threading.Thread(target=_run, daemon=True).start()


def _video_playing():
    try:
        return bool(xbmc.Player().isPlayingVideo())
    except Exception:
        return False


def _modal_open():
    try:
        return bool(xbmc.getCondVisibility('System.HasModalDialog'))
    except Exception:
        return False


def _bg_refresh_ok(folder_hint=''):
    """May a background thread repaint the list right now?

    A `Container.Refresh` from a worker is queued on the UI thread, so it can
    land on whatever is in front: a Stop that just closed the media window, a
    Back that is already navigating, or a modal dialog. That is the pattern
    that crashed Kodi (Android log: Stop 03:02:45.4, background refresh
    03:02:46.4, no shutdown lines after). Only repaint while the list the
    worker filled is still on screen, nothing is playing and no dialog is up;
    otherwise the data waits in the store for the next open of the list.
    """
    try:
        if _modal_open() or _video_playing():
            return False
        if folder_hint:
            folder = xbmc.getInfoLabel('Container.FolderPath') or ''
            if folder_hint not in folder:
                config.log('background refresh skipped (other list)')
                return False
        return True
    except Exception:
        return False


_CHART_FULL_FETCH = 250   # the longest YouTube Music chart is 100
# YouTube's own pseudo playlists: they are not real ids and cannot be read
_PLAYLIST_PSEUDO_IDS = ('LL', 'WL')


def _playlist_counter(declared, page, per_page):
    """The running count that rides on the Next page row, e.g. 60/240.

    It says where the reader is and how long the playlist is without spending a
    row of its own on the sentence.
    """
    if not declared:
        return ''
    shown = min(page * per_page, declared)
    return '  [B][COLOR FFFFA500]{}/{}[/COLOR][/B]'.format(shown, declared)


def _declared_playlist_count(playlist_id):
    """How many tracks YouTube says this playlist holds.

    Two sources: the length seen while the playlist was last read, and the
    saved playlists list. The first one also covers a playlist that was only
    ever opened from a link, which never sits in the library at all.
    """
    key = str(playlist_id or '')
    try:
        import store
        seen = store.get_state('playlist_counts')
        if isinstance(seen, dict) and int(seen.get(key) or 0) > 0:
            return int(seen.get(key) or 0)
    except Exception:
        pass
    try:
        import store
        block = store.get_library('saved_playlists')
        entries = (block.get('items') or block.get('entries') or []) \
            if isinstance(block, dict) else (block or [])
        for entry in entries:
            if str(entry.get('playlist_id') or '') == str(playlist_id or ''):
                try:
                    return int(entry.get('count') or 0)
                except (TypeError, ValueError):
                    return 0
    except Exception:
        pass
    return 0
_CHART_RANK_RE = re.compile(r'^\s*(\d{1,3})\s*[.)]\s*')


def _split_chart_rank(text):
    """Split YouTube's own chart position off a chart title.

    The number is the real place in the chart, so it is worth keeping, but it
    comes with gaps once rows are blocked and the list then reads 3, 4, 5 with
    nothing before them."""
    value = str(text or '')
    match = _CHART_RANK_RE.match(value)
    if not match:
        return '', value
    return match.group(1), value[match.end():]


_CHART_DATE_RE = re.compile(
    r'(?i)(ago|acum|s[aă]pt|zile|ore|minute|ani|luni|week|day|hour|month|'
    r'year|premier|streamed|transmis)')


def _split_chart_stats(views, vdate):
    """Keep the date out of the yellow view count of a chart row."""
    views = str(views or '').strip()
    vdate = str(vdate or '').strip()
    if views and vdate and vdate in views:
        views = views.replace(vdate, '').strip(' \u2022\u00b7-|')
    if not vdate:
        parts = [part.strip() for part in
                 re.split(r'\s*[\u2022\u00b7]\s*', views) if part.strip()]
        if len(parts) > 1 and _CHART_DATE_RE.search(parts[-1]):
            vdate = parts[-1]
            views = ' '.join(parts[:-1]).strip(' \u2022\u00b7-|')
        elif views and _CHART_DATE_RE.search(views) and not re.search(
                r'(?i)(view|vizion|watching)', views):
            vdate, views = views, ''
    return views, vdate


@route('chart_artists')
def chart_artists(handle, params):
    import lists
    from browse import yt
    page = _page(params)
    entries = [entry for entry in yt.chart_artists() if entry.get('url')]
    total = len(entries)
    entries = lists.filter_blocked(entries, name_key='title')

    def fetch(limit):
        return entries

    def builder(entry):
        return lists.folder_item(
            entry['title'], 'channel',
            entry.get('image') or config.icon('topartists'),
            {'url': entry.get('url'), 'title': entry.get('title')},
            description=entry.get('subs', ''))

    items, content = lists.paged(fetch, builder, 'chart_artists', {}, page=page,
                                 total=total)
    build(handle, items, content=content)


@route('chart_videos')
def chart_videos(handle, params):
    import lists
    from browse import constants, tv as ytv, yt
    from music import detect
    url = params.get('url') or ''
    title = params.get('title') or ''
    page = _page(params)
    per_page = constants.results_per_page()
    # Charts are short and fixed, so the whole one is fetched once and every
    # page is cut out of it. The YouTube TV client supplies channel, views,
    # date and length for every row; the music chart page only had the title.
    try:
        source = ytv.playlist_entries(url, limit=_CHART_FULL_FETCH)
        if not source:
            source = yt.chart_tracks(url, limit=_CHART_FULL_FETCH)
    except Exception as exc:
        config.log('chart_videos page {} failed: {}'.format(page, exc))
        source = []
    total = len(source)
    _start = (page - 1) * per_page
    _kept = lists.filter_blocked(source)
    undated = [entry for entry in source[_start:_start + per_page]
               if not lists.entry_date(entry)]
    # the visible position, counted across pages and skipping hidden rows, so
    # the list reads 1, 2, 3 even when a blocked artist took the first two
    _number = [len(_kept[:_start])]

    def fetch(limit):
        return source

    def builder(entry):
        _number[0] += 1
        real_rank, plain = _split_chart_rank(entry.get('title'))
        row = dict(entry)
        row['title'] = '%d. %s' % (_number[0], plain)
        row['views'], row['vdate'] = _split_chart_stats(
            row.get('views'), row.get('vdate') or row.get('published'))
        if row['vdate']:
            row['published'] = row['vdate']
        if real_rank and real_rank != str(_number[0]):
            row['snippet'] = config.T(32520).format(real_rank,
                                                    title or '')
        mode = 'music_play' if detect.looks_like_music(row) else 'play'
        return lists.video_item(row, mode)
    items, content = lists.paged(fetch, builder, 'chart_videos',
                                 {'url': url, 'title': title}, page=page,
                                 blocked=True, total=total, fill=True)
    build(handle, items, content=content)
    if undated:
        _fill_dates_bg(undated)


@route('random_music')
def random_music(handle, params):
    import lists
    from browse import constants, yt
    from music import queue
    page = _page(params)
    entries = yt.trending_videos(_music_query(),
                                 limit=max(lists.rows_to_fetch(
                                     page * constants.results_per_page()),
                                     _RANDOM_MUSIC_FLOOR))
    import random as _random
    _random.SystemRandom().shuffle(entries)
    queue.save_pool(entries)
    items, content = lists.paged(
        lambda limit: entries,
        lambda entry: lists.video_item(entry, 'music_play'),
        'random_music', {}, page=page, blocked=True)
    build(handle, items, content=content, cache=False)


@route('go_channel')
def go_channel(handle, params):
    import lists
    channel_url = params.get('channel_url') or ''
    title = params.get('title') or ''
    if not channel_url:
        from browse import meta
        video_id = lists.video_id(params.get('video_id'))
        info = meta.video_meta(video_id) if video_id else {}
        channel_id = (info or {}).get('channel_id') or ''
        if not channel_id:
            _notify(config.T(32184))
            return
        channel_url = 'https://www.youtube.com/channel/' + channel_id
        title = title or (info or {}).get('channel') or ''
    lists.open_channel_window(channel_url, title)


@route('channel_back')
def channel_back(handle, params):
    """Show the folder a channel was opened from.

    Kodi lands here because the parent of /channel?mode=channel... is /channel
    itself (URIUtils::GetParentPath drops the query of a plugin URL), so Back
    out of a channel page that was activated from the playlist window would
    otherwise rebuild the add-on root. The page is rebuilt in place instead of
    navigating again: the folder is up instantly and the click that only wanted
    its list back does not cost a second directory load.
    """
    import lists
    origin = lists.take_channel_origin()
    values = {k: v[0] for k, v in parse_qs(urlparse(origin).query).items()}
    mode = values.pop('mode', None) or 'root'
    if mode in ('root', 'channel_back') or mode not in _ROUTES:
        mode, values = 'root', {}
    config.log('channel back to {}'.format(mode))
    dispatch(handle, mode, values)


@route('sub_channel')
def sub_channel(handle, params):
    """Subscribe or unsubscribe from a video whose channel is not known yet.

    The context menu cannot know the channel at build time (see
    lists._menu_channel_id), so this decides here: pressing it again on a
    channel you already joined unsubscribes instead of silently re-joining.
    """
    import lists
    import store
    from browse import meta
    video_id = lists.video_id(params.get('video_id'))
    info = meta.video_meta(video_id) if video_id else {}
    channel_id = (info or {}).get('channel_id') or ''
    if not channel_id:
        _notify(config.T(32184))
        return
    title = (info or {}).get('channel') or ''
    _curl = 'https://www.youtube.com/channel/' + channel_id
    if store.is_subscribed(_curl):
        marked = _unsubscribe_label(_curl, title)
        named = _unsubscribe_label(_curl, title, allow_id=False)
        if not xbmcgui.Dialog().yesno(config.T(32154),
                                      config.T(32311).format(marked)):
            return
        store.unsubscribe(_curl)
        lists.clear_menu_memo()
        named = _unsubscribe_label(_curl, title, allow_id=False)
        _notify(config.T(32310).format(named) if named else config.T(32185))
    else:
        store.subscribe(title, _curl)
        try:
            import guard
            guard.worker(_backfill_sub_thumbs, ([_curl],), name='sub-thumbs')
        except Exception:
            import threading as _threading
            _threading.Thread(target=_backfill_sub_thumbs, args=([_curl],),
                              daemon=True).start()
        lists.clear_menu_memo()
        _marked = _channel_markup(title)
        _notify(config.T(32164).format(_marked) if _marked else config.T(32308))
    xbmc.executebuiltin('Container.Refresh')


@route('channel')
def channel(handle, params):
    import lists
    import store
    url = params.get('url') or ''
    title = params.get('title') or ''
    known = next((item for item in store.get_subscriptions()
                  if item.get('url') == url), None)
    # Only a real name travels down: with an unnamed channel the url used to
    # become the channel name in the notification, in the subscriptions file
    # and on every video row of the page.
    real_name = title if not store.is_url_title(title, url) \
        else ((known or {}).get('title') or '')
    toggle = ('unsubscribe', '[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32154))) if known \
        else ('subscribe', '[B][COLOR FF00FF7F]{}[/COLOR][/B]'.format(config.T(32153)))
    items = [
        lists.folder_item(config.T(32117), 'channel_videos', config.icon('videos'),
                          {'url': url, 'tab': 'videos', 'title': real_name}),
        lists.folder_item(config.T(32180), 'channel_videos', config.icon('shorts'),
                          {'url': url, 'tab': 'shorts', 'title': real_name}),
        lists.folder_item(config.T(32103), 'channel_videos', config.icon('live'),
                          {'url': url, 'tab': 'streams', 'title': real_name}),
        lists.folder_item(config.T(32119), 'channel_playlists',
                          config.icon('playlists'),
                          {'url': url, 'title': real_name}),
        lists.action_item(toggle[1], toggle[0],
                          config.icon('unsubscribe' if known else 'subscribe'),
                          {'url': url, 'title': real_name,
                           'image': params.get('image') or (known or {}).get('image', '')},
                          folder=False),
    ]
    build(handle, [item[0:3] for item in items], content=None)


@route('channel_videos')
def channel_videos(handle, params):
    import lists
    from browse import constants, yt
    from music import detect
    url = params.get('url') or ''
    tab = params.get('tab') or 'videos'
    page = _page(params)
    requested = page * constants.results_per_page() + 1
    try:
        source = yt.channel_videos(url, tab=tab, limit=requested)
    except Exception as exc:
        config.log('channel_videos page {} failed: {}'.format(page, exc))
        source = []
    if not source and tab == 'videos':
        try:
            from browse import rich
            albums = rich.channel_albums(url, limit=requested)
        except Exception as exc:
            config.log('channel_albums failed: {}'.format(str(exc)[:100]))
            albums = []
        if albums:
            start = (page - 1) * constants.results_per_page()
            items = [lists.folder_item(
                entry['title'], 'chart_videos', config.icon('albums'),
                {'url': entry['playlist_id'], 'title': entry['title']})
                for entry in albums[start:start + constants.results_per_page()]
                if entry.get('playlist_id')]
            build(handle, [item[0:3] for item in items], content=None)
            return
    source = lists.fill_missing_meta(source)

    def fetch(limit):
        return source

    def builder(entry):
        entry = dict(entry or {})
        if not entry.get('channel'):
            entry['channel'] = params.get('title') or ''
        mode = 'music_play' if detect.looks_like_music(entry) else 'play'
        return lists.video_item(entry, mode)
    items, content = lists.paged(fetch, builder, 'channel_videos',
                                 {'url': url, 'tab': tab}, page=page)
    build(handle, items, content=content)


def _playlist_id(value):
    """Accept a bare playlist id or any URL carrying ?list=; else ''."""
    value = (value or '').strip()
    if not value:
        return ''
    if value.startswith(('PL', 'OL', 'RD', 'UU', 'FL', 'LL')) and '://' not in value:
        return value
    try:
        from urllib.parse import urlparse, parse_qs
        query = parse_qs(urlparse(value).query)
        listed = (query.get('list') or [''])[0].strip()
        if listed:
            return listed
    except Exception:
        pass
    return ''


@route('channel_playlists')
def channel_playlists(handle, params):
    import lists
    from browse import yt
    url = params.get('url') or ''
    page = _page(params)

    def builder(entry):
        entry = entry or {}
        if not entry.get('playlist_id'):
            return None
        title = (lists.clean_title(entry.get('title') or '')
                 or entry.get('title') or entry['playlist_id'])
        return lists.folder_item(title, 'playlist', entry.get('image'),
                                 {'url': entry['playlist_id']},
                                 description=entry.get('count', ''),
                                 cm=[('[B][COLOR FF00CED1]Import playlist[/COLOR][/B]',
                                      lists.run_plugin('local_playlist_import',
                                                       {'pid': entry['playlist_id'],
                                                        'title': title}))])

    items, content = lists.paged(
        lambda limit: yt.channel_playlists(url, limit=limit),
        builder, 'channel_playlists', {'url': url}, page=page)
    build(handle, items, content=content, cache=False)


@route('playlist')
def playlist(handle, params):
    import lists
    from browse.constants import results_per_page
    from browse import yt
    url = params.get('url') or ''
    pid = _playlist_id(url)
    page = _page(params)
    if not pid or pid in _PLAYLIST_PSEUDO_IDS:
        build(handle, [lists.folder_item(
            config.T(32522), 'playlist', config.icon('playlists'), {'url': url},
            folder=False)[0:3]], content='videos')
        return
    # One page at a time, like every other listing here. Asking for a whole
    # long playlist in one go meant page one walked every continuation YouTube
    # had, which measured at 30 to 42 seconds on real playlists. This asks for
    # the page plus one row, the one extra row being what says there is more.
    declared = _declared_playlist_count(pid)

    def fetch(limit):
        rows = list(yt.playlist_videos(pid, limit=limit) or [])
        # the playlist parser gives title, channel, views and date, but no
        # description and no duration, so the rows are completed here or the
        # listing shows an empty plot and no length
        return lists.fill_missing_meta(rows)

    def builder(entry):
        return lists.video_item(entry, 'play')

    items, content = lists.paged(
        fetch, builder, 'playlist', {'url': url}, page=page, content='videos',
        total=lambda: _declared_playlist_count(pid),
        next_extra=lambda: _playlist_counter(
            _declared_playlist_count(pid), page, results_per_page()))
    build(handle, items, content=content)


# ----------------------------------------------------------------------- playback
@route('play')
def play(handle, params):
    import playback
    from browse import constants
    from music import queue
    video_id = params.get('video_id') or ''
    if video_id and constants.autoplay_next() and video_id not in queue.blocked():
        playback.start_queue(handle, params)
        return
    playback.resolve_play(handle, params)


@route('play_as')
def play_as(handle, params):
    import playback
    playback.resolve_play(handle, params, arm=False)


@route('play_quality')
def play_quality(handle, params):
    import playback
    import player
    import lists
    video_id = lists.video_id(params.get('video_id'))
    options = []
    if video_id:
        try:
            _data, options = player.quality_options(video_id)
        except Exception as exc:
            config.log('quality options failed: {}'.format(exc), xbmc.LOGWARNING)
    if not options:
        playback.resolve_play(handle, params, arm=False)
        return
    labels = [config.T(32079) or 'Auto'] + [opt['label'] for opt in options]
    choice = xbmcgui.Dialog().select(
        config.T(32589) or 'Choose quality', labels)
    if choice < 0:
        cancel(handle)
        return
    if choice == 0:
        playback.resolve_play(handle, params, arm=False)
        return
    playback.resolve_play(handle, params, arm=False,
                          extra={'quality': options[choice - 1]['quality']})


@route('music_play')
def music_play(handle, params):
    import playback
    from browse import constants
    from music import queue
    video_id = params.get('video_id') or ''
    if video_id and constants.autoplay_next() and video_id not in queue.blocked():
        playback.start_queue(handle, params)
        return
    playback.resolve_play(handle, params)


@route('related_play')
def related_play(handle, params):
    import playback
    playback.start_queue(handle, params)


@route('queue_play')
def queue_play(handle, params):
    import playback
    playback.resolve_play(handle, params, arm=False)


@route('no_autoplay')
def no_autoplay(handle, params):
    from music import queue
    video_id = params.get('video_id') or ''
    if video_id:
        queue.block(video_id)
    import lists
    lists.clear_menu_memo()
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        config.T(32162), config.addon_icon(), time=2500, sound=False)
    cancel(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('unblock')
def unblock(handle, params):
    from music import queue
    queue.unblock(params.get('video_id') or '')
    import lists
    lists.clear_menu_memo()
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        config.T(32163), config.addon_icon(), time=2500, sound=False)
    cancel(handle)
    xbmc.executebuiltin('Container.Refresh')


# ----------------------------------------------------------------------- library
def _resolve_sub_info(url):
    thumb = ''
    owner = ''
    try:
        from browse import yt as _ytav
        avatar, title = _ytav.channel_header(url) or ('', '')
        if avatar.startswith('http'):
            thumb = avatar
        owner = title or ''
    except Exception as exc:
        config.log('sub avatar {} failed: {}'.format(url, str(exc)[:90]))
    if not thumb or not owner:
        try:
            from browse import yt
            videos = yt.channel_videos(url, limit=1) or []
            if videos:
                if not thumb and videos[0].get('image'):
                    thumb = videos[0]['image']
                if not owner:
                    owner = videos[0].get('channel') or ''
        except Exception as exc:
            config.log('sub thumb {} failed: {}'.format(url, str(exc)[:90]))
    return thumb, owner


def _channel_handle(url):
    """Last path segment of a channel url: the UC id or the @handle.

    Used as a placeholder label while the real name is still being resolved,
    which reads far better in a list than the whole youtube link.
    """
    tail = str(url or '').rstrip('/').rsplit('/', 1)[-1]
    return tail or str(url or '')


def _resolve_sub_image(url, image=''):
    import store
    image = str(image or '')
    if image and not store.needs_avatar(image):
        return image
    thumb, _owner = _resolve_sub_info(url)
    return thumb or image


def _backfill_sub_thumbs(urls):
    changed = False
    try:
        import store as _store
        for url in urls or []:
            try:
                thumb, owner = _resolve_sub_info(url or '')
            except Exception:
                continue
            if (thumb or owner) and _store.update_subscription(
                    url or '', image=thumb or None, title=owner or None):
                changed = True
    except Exception as exc:
        config.log('sub thumb backfill failed: {}'.format(str(exc)[:90]))
        return
    if changed:
        # No Container.Refresh from a thread (same reason as _fill_dates_bg): it
        # can land on a window transition and crash Kodi. The avatar is stored,
        # so the list shows it on its next open.
        config.log('subscription avatars refreshed; the list shows them on '
                   'its next open')


@route('subscribe')
def subscribe(handle, params):
    import store
    import threading
    title = params.get('title') or ''
    url = params.get('url') or ''
    image = params.get('image') or ''
    # A channel reached without its name (search > Channels) arrives with the
    # url in the title; the store already drops that, and the notification must
    # not show a link either.
    if store.is_url_title(title, url):
        title = ''
    store.subscribe(title, url, image)
    if store.needs_avatar(image) or not title:
        try:
            import guard
            guard.worker(_backfill_sub_thumbs, ([url],), name='sub-thumbs')
        except Exception:
            threading.Thread(target=_backfill_sub_thumbs, args=([url],),
                             daemon=True).start()
    import lists
    lists.clear_menu_memo()
    _marked = _channel_markup(title)
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        config.T(32164).format(_marked) if _marked else config.T(32308),
        config.addon_icon(), time=2500, sound=False)
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('unsubscribe')
def unsubscribe(handle, params):
    import store
    url = params.get('url') or ''
    title = params.get('title') or ''
    # Both names are resolved before the record is dropped, otherwise the
    # stored fallback is already gone by the time the notification needs it.
    marked = _unsubscribe_label(url, title)
    named = _unsubscribe_label(url, title, allow_id=False)
    if not xbmcgui.Dialog().yesno(config.T(32154),
                                  config.T(32311).format(marked)):
        finish(handle)
        return
    store.unsubscribe(url)
    import lists
    lists.clear_menu_memo()
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        config.T(32310).format(named) if named else config.T(32185),
        config.addon_icon(), time=2500, sound=False)
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('watch_later_add')
def watch_later_add(handle, params):
    import lists
    import store
    store.add_watch_later(lists.history_entry(params))
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        config.T(32183), config.addon_icon(), time=2500, sound=False)
    cancel(handle)


@route('watch_later')
def watch_later(handle, params):
    import lists
    import store
    from browse import constants
    entries = _merge_remote(store.get_watch_later(),
                            store.get_library('watch_later_remote'))
    entries = lists.filter_unplayable(entries)
    _fill_dates_bg(entries, refresh=True)
    page = _page(params)
    per_page = constants.results_per_page()
    start = (page - 1) * per_page
    end = start + per_page
    lists.set_listing('watch_later', {}, page)
    lists.set_context(entries)
    items = [lists.video_item(entry, 'play', in_watch_later=True, cm=[
        ('[B][COLOR FFFF5555]Remove from Watch Later[/COLOR][/B]',
         lists.run_plugin('watch_later_remove',
                          {'video_id': entry.get('video_id')}))]
        ) for entry in entries[start:end]]
    if len(entries) > end:
        items.append(lists.folder_item('[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(config.T(32160).format(page + 1)),
                                       'watch_later', config.icon('nextpage'),
                                       {'page': page + 1}))
    build(handle, items, content='videos', cache=False)


@route('watch_later_remove')
def watch_later_remove(handle, params):
    import store
    store.remove_watch_later(params.get('video_id') or '')
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


# ----------------------------------------------------------------------- local playlists
@route('local_playlists')
def local_playlists(handle, params):
    import lists
    import store
    items = []
    for entry, tracks in store.get_local_playlists_with_tracks():
        count = len(tracks)
        items.append(lists.folder_item(
            '{} [B][COLOR FFFFA500]({})[/COLOR][/B]'.format(
                entry.get('name') or config.T(32194), count),
            'local_playlist', config.icon('playlists'),
            {'pid': entry.get('id'), 'title': entry.get('name') or ''},
            cm=[('[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32159)),
                 lists.run_plugin('local_playlist_play',
                                  {'pid': entry.get('id')})),
                ('[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32138)),
                 lists.run_plugin('local_playlist_rename',
                                  {'pid': entry.get('id'),
                                   'title': entry.get('name') or ''})),
                ('[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32139)),
                 lists.run_plugin('local_playlist_delete',
                                  {'pid': entry.get('id'),
                                   'title': entry.get('name') or ''}))]))
    items.append(lists.action_item(
        '[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32134)), 'local_playlist_create',
        config.icon('playlists'), {}, folder=False))
    build(handle, [item[0:3] for item in items], content=None)


@route('local_playlist')
def local_playlist(handle, params):
    import lists
    import store
    pid = params.get('pid') or ''
    entries = store.get_local_playlist_tracks(pid)
    entries = lists.filter_unplayable(entries)
    _fill_dates_bg(entries, refresh=True)
    lists.set_listing('local_playlist', {'pid': pid}, 1)
    lists.set_context(entries)

    def builder(entry):
        return lists.video_item(entry, 'music_play', cm=[
            ('[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32141)),
             lists.run_plugin('local_playlist_remove',
                              {'pid': pid,
                               'video_id': entry.get('video_id')}))])

    items = []
    for entry in entries:
        built = builder(entry)
        if built:
            items.append(built)
    build(handle, [item[0:3] if len(item) > 3 else item for item in items],
          content='videos')


@route('local_playlist_play')
def local_playlist_play(handle, params):
    import lists
    import playback
    import store
    pid = params.get('pid') or ''
    entries = store.get_local_playlist_tracks(pid)
    if not entries:
        cancel(handle)
        return
    lists.set_listing('local_playlist', {'pid': pid}, 1)
    lists.set_context(entries)
    playback.start_queue(handle, lists.entry_params(entries[0]))


@route('local_playlist_create')
def local_playlist_create(handle, params):
    import store
    name = xbmcgui.Dialog().input(config.T(32135)) or ''
    name = name.strip()
    if name:
        store.create_local_playlist(name)
        xbmcgui.Dialog().notification(
            '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
            config.T(32148).format(
                '[B][COLOR FFFFA500]{}[/COLOR][/B]'.format(name)),
            config.addon_icon(), time=2500, sound=False)
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('local_playlist_add')
def local_playlist_add(handle, params):
    import lists
    import store
    track = lists.history_entry(params)
    if not track.get('video_id'):
        cancel(handle)
        return
    video_id = track.get('video_id')
    bundle = store.get_local_playlists_with_tracks()
    all_playlists = [entry for entry, _tracks in bundle]
    options = []
    member_of = []
    for entry, tracks in bundle:
        name = entry.get('name') or config.T(32194)
        member = any(track.get('video_id') == video_id for track in tracks)
        member_of.append(member)
        count = '[B][COLOR FFFFA500]({})[/COLOR][/B]'.format(len(tracks))
        if member:
            options.append('[B][COLOR FFFF5555]- {}[/COLOR][/B] {}'.format(name, count))
        else:
            options.append('[B][COLOR FF00FF7F]+ {}[/COLOR][/B] {}'.format(name, count))
    choice = xbmcgui.Dialog().select(
        config.T(32136), options + [config.T(32137)])
    if choice is None or choice < 0:
        cancel(handle)
        return
    if choice == len(options):
        name = xbmcgui.Dialog().input(config.T(32135)) or ''
        name = name.strip()
        if not name:
            cancel(handle)
            return
        pid = store.create_local_playlist(name)
        picked = name
        result = store.add_to_local_playlist(pid, track)
    else:
        pid = all_playlists[choice].get('id')
        picked = all_playlists[choice].get('name') or config.T(32194)
        if member_of[choice]:
            store.remove_from_local_playlist(pid, video_id)
            result = 'removed'
        else:
            result = store.add_to_local_playlist(pid, track)
    shown = '[B][COLOR FFFFA500]{}[/COLOR][/B]'.format(picked)
    if result == 'added':
        message = config.T(32143).format(shown)
    elif result == 'removed':
        message = config.T(32147).format(shown)
    elif result == 'duplicate':
        message = config.T(32144).format(shown)
    elif result == 'full':
        message = config.T(32145).format(shown)
    else:
        message = config.T(32146)
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        message, config.addon_icon(), time=2500, sound=False)
    cancel(handle)


@route('yt_playlist_add')
def yt_playlist_add(handle, params):
    from account import youtube_sync
    video_id = str(params.get('video_id') or '')
    if not video_id:
        cancel(handle)
        return
    if not youtube_sync.status().get('connected'):
        _notify(config.T(32177) or 'No YouTube account connected')
        finish(handle)
        return
    try:
        playlists = youtube_sync.playlist_options(video_id)
    except Exception as exc:
        config.log('YouTube playlist options failed: {}'.format(
            str(exc)[:160]))
        _notify(config.T(32597) or 'Could not update YouTube playlists')
        finish(handle)
        return
    can_create = bool(getattr(playlists, 'can_create', False))
    new_index = len(playlists) if can_create else -1
    labels = [item['title'] for item in playlists]
    if can_create:
        labels.append(config.T(32137) or '+ New playlist')
    preselect = [index for index, item in enumerate(playlists)
                 if item.get('contains')]
    try:
        chosen = xbmcgui.Dialog().multiselect(
            config.T(32593) or 'YouTube playlists', labels,
            preselect=preselect)
        fallback = False
    except (AttributeError, TypeError, RuntimeError):
        choice = xbmcgui.Dialog().select(
            config.T(32593) or 'YouTube playlists', labels)
        chosen = None if choice is None or choice < 0 else [choice]
        fallback = True
    if chosen is None:
        finish(handle)
        return
    picked = set(chosen)
    adds = [item['id'] for index, item in enumerate(playlists)
            if index in picked and not item.get('contains')]
    removes = [] if fallback else [
        item['id'] for index, item in enumerate(playlists)
        if index not in picked and item.get('contains')]
    if can_create and new_index in picked:
        name = xbmcgui.Dialog().input(
            config.T(32135) or 'Playlist name') or ''
        name = name.strip()
        if name:
            try:
                adds.append(youtube_sync.create_playlist(name))
            except Exception as exc:
                config.log('YouTube playlist create failed: {}'.format(
                    str(exc)[:160]))
                _notify(config.T(32597) or
                        'Could not update YouTube playlists')
                finish(handle)
                return
    if not adds and not removes:
        finish(handle)
        return
    try:
        result = youtube_sync.edit_video_playlists(video_id, adds, removes)
    except Exception as exc:
        config.log('YouTube playlist update failed: {}'.format(
            str(exc)[:160]))
        _notify(config.T(32597) or 'Could not update YouTube playlists')
        finish(handle)
        return
    if result.get('added') and result.get('removed'):
        message = config.T(32598) or 'YouTube playlists updated'
    elif result.get('added'):
        message = config.T(32594) or 'Added to playlist'
    else:
        message = config.T(32595) or 'Removed from playlist'
    _notify(message)
    finish(handle)


@route('local_playlist_remove')
def local_playlist_remove(handle, params):
    import store
    store.remove_from_local_playlist(params.get('pid') or '',
                                     params.get('video_id') or '')
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('local_playlist_rename')
def local_playlist_rename(handle, params):
    import store
    pid = params.get('pid') or ''
    name = xbmcgui.Dialog().input(
        config.T(32135), params.get('title') or '') or ''
    name = name.strip()
    if name:
        store.rename_local_playlist(pid, name)
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('local_playlist_delete')
def local_playlist_delete(handle, params):
    import store
    name = params.get('title') or 'playlist'
    if xbmcgui.Dialog().yesno(
            config.T(32139), config.T(32140).format(
                '[B][COLOR FFFFA500]{}[/COLOR][/B]'.format(name))):
        store.delete_local_playlist(params.get('pid') or '')
        xbmcgui.Dialog().notification(
            '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
            config.T(32149).format(
                '[B][COLOR FFFFA500]{}[/COLOR][/B]'.format(name)),
            config.addon_icon(), time=2500, sound=False)
    finish(handle)
    xbmc.executebuiltin('Container.Update({}?mode=local_playlists,replace)'.format(
        BASE_URL))


@route('local_playlist_import')
def local_playlist_import(handle, params):
    import lists
    import store
    from browse import yt
    pid = _playlist_id(params.get('pid') or params.get('url') or '')
    title = params.get('title') or config.T(32194)
    if not pid:
        cancel(handle)
        return
    try:
        videos = yt.playlist_videos(pid, limit=200)
    except Exception as exc:
        config.log('playlist import failed: {}'.format(exc), xbmc.LOGERROR)
        videos = []
    videos = [entry for entry in (videos or []) if (entry or {}).get('video_id')]
    if not videos:
        xbmcgui.Dialog().notification(
            '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
            config.T(32151), config.addon_icon(), time=2500, sound=False)
        cancel(handle)
        return
    new_id = store.create_local_playlist(title)
    added = 0
    for entry in videos:
        if store.add_to_local_playlist(new_id, dict(entry)) == 'added':
            added += 1
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        config.T(32150).format(
            added, '[B][COLOR FFFFA500]{}[/COLOR][/B]'.format(title)),
        config.addon_icon(), time=2500, sound=False)
    cancel(handle)


@route('history')
def history(handle, params):
    import lists
    import store
    from browse import constants
    entries = store.get_history()
    local = bool(params.get('local'))
    if not local:
        entries = _merge_remote(entries, store.get_library('remote_history'))
    entries = lists.filter_unplayable(entries)
    _fill_dates_bg(entries, refresh=True)
    page = _page(params)
    per_page = constants.results_per_page()
    start = (page - 1) * per_page
    end = start + per_page
    lists.set_listing('history', {'local': '1'} if local else {}, page)
    lists.set_context(entries)
    items = [lists.video_item(entry, 'play', cm=[
        ('[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32186)),
         lists.run_plugin('remove_history',
                          {'video_id': entry.get('video_id')}))])
        for entry in entries[start:end]]
    if len(entries) > end:
        page_params = {'page': page + 1}
        if local:
            page_params['local'] = '1'
        items.append(lists.folder_item('[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(config.T(32160).format(page + 1)),
                                       'history', config.icon('nextpage'),
                                       page_params))
    build(handle, items, content='videos', cache=False)


@route('remove_history')
def remove_history(handle, params):
    import store
    store.remove_history(params.get('video_id') or '')
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('clear_history')
def clear_history(handle, params):
    import store
    store.clear_history()
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


# --------------------------------------------------------------------- account
def _unsubscribe_label(url, title='', allow_id=True):
    """Channel name for the confirmation and the notification.

    Read before the record is dropped, and the menu sometimes carries only the
    url - the stored title is the fallback. The confirmation falls back to the
    channel id as well, so the dialog never asks about an unnamed blank; the
    notification keeps the plain wording instead of naming an id.
    """
    import store
    name = title if title and not store.is_url_title(title, url) else ''
    if not name:
        name = (store.subscription(url) or {}).get('title') or ''
    if not name and allow_id:
        return _channel_markup(_channel_handle(url))
    return _channel_markup(name)


def _channel_markup(name):
    """Channel name for a notification: always bold and in the addon colour.

    The name reaches us straight from YouTube, so any markup it carries is
    dropped first, otherwise the wrapping tags could end up unbalanced.
    """
    import re as _re
    try:
        import lists as _lists
        text = _lists.clean_title(str(name or ''), single_line=True)
    except Exception:
        text = str(name or '').strip()
    text = _re.sub(r'\[/?(?:B|I)\]|\[COLOR[^\]]*\]|\[/COLOR\]', '',
                   text).strip()
    if not text:
        return ''
    return '[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(text)


def _notify(message, time_ms=4000):
    xbmcgui.Dialog().notification(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        message, config.addon_icon(), time=time_ms, sound=False)


def _blocked_markup(name, kind=None):
    """A blocked name in a notification: bold, and in the colour its kind
    wears in the blocked list."""
    import store
    colours = {store.KIND_CHANNEL: 'FF00CED1', store.KIND_ARTIST: 'FFCCCCFF'}
    return '[B][COLOR %s]%s[/COLOR][/B]' % (
        colours.get(kind, 'FFCCCCFF'), name)


def _row_block_entry(params):
    """The row the menu was opened on, as the filter sees it."""
    import lists
    import store
    vid = params.get('video_id') or ''
    channel = str(params.get('channel') or '').strip()
    if not channel:
        try:
            channel = str((store.get_yt_meta(vid) or {}).get('channel')
                          or '').strip()
        except Exception:
            channel = ''
    return {'video_id': vid, 'channel': channel,
            'title': params.get('title') or '',
            'artist': lists.artist_from_title(params.get('title'))}


def _add_block_rule(handle, params, kind):
    import lists
    import store
    entry = _row_block_entry(params)
    name = entry.get('artist') if kind == store.KIND_ARTIST else entry.get('channel')
    if not name:
        _notify(config.T(32508))
        cancel(handle)
        return
    store.add_blocked_name(name, kind)
    lists.clear_menu_memo()
    _notify(config.T(32510).format(_blocked_markup(name, kind)))
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('block_channel')
def block_channel(handle, params):
    """Hide every row of this row's channel."""
    import store
    _add_block_rule(handle, params, store.KIND_CHANNEL)


@route('block_artist')
def block_artist(handle, params):
    """Hide only the rows that name this artist, so a channel that posts
    several of them keeps the rest."""
    import store
    _add_block_rule(handle, params, store.KIND_ARTIST)


@route('unblock_artist')
def unblock_artist(handle, params):
    """Take back whichever rule hides this row: the channel one, the artist one,
    or both when the row is hidden by both."""
    import lists
    import store
    entry = _row_block_entry(params)
    hits = store.blocked_matches(entry, entry.get('artist'))
    for kind, label in hits:
        store.remove_blocked_name(label, kind)
    if hits:
        lists.clear_menu_memo()
        _notify(config.T(32511).format(
            ', '.join('%s (%s)' % (_blocked_markup(label, kind), kind)
                      for kind, label in hits)))
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('remove_rule')
def remove_rule(handle, params):
    """Drop one rule from the blocked list page."""
    import lists
    import store
    label = params.get('name') or ''
    kind = params.get('kind') or ''
    if label and store.remove_blocked_name(label, kind):
        lists.clear_menu_memo()
        _notify(config.T(32512).format(_blocked_markup(label, kind)))
    finish(handle)
    xbmc.executebuiltin('Container.Refresh')


@route('blocked_artists')
def blocked_artists(handle, params):
    """A plain listing, one row per rule, unblocked from its own context menu.

    The two kinds carry different colours so they can be told apart at a
    glance: turquoise for a channel rule, soft white for an artist one.
    """
    import lists
    import store
    colours = {store.KIND_CHANNEL: 'FF00CED1', store.KIND_ARTIST: 'FFCCCCFF'}
    entries = store.get_blocked_names()
    items = []
    for entry in entries.values():
        kind = entry.get('kind') or store.KIND_CHANNEL
        label = entry.get('label') or ''
        marker = config.T(32518 if kind == store.KIND_ARTIST else 32519)
        remove = 'RunPlugin({}?mode=remove_rule&{})'.format(
            BASE_URL, urlencode({'name': label, 'kind': kind}))
        items.append(lists.folder_item(
            '[B][COLOR %s]%s[/COLOR][/B]  [COLOR FF888888]%s[/COLOR]'
            % (colours.get(kind, 'FFCCCCFF'), label, marker),
            'blocked_artists', config.icon('unsubscribe'),
            description=marker,
            cm=[('[B][COLOR FF00FF7F]{}[/COLOR][/B]'.format(config.T(32515)),
                 remove)]))
    if not items:
        items.append(lists.folder_item(config.T(32506), 'blocked_artists',
                                      config.icon('unsubscribe'), folder=False))
    xbmcplugin.addDirectoryItems(handle, items, len(items))
    finish(handle)


@route('my_youtube')
def my_youtube(handle, params):
    import lists
    from account import youtube_sync
    account = youtube_sync.status()
    items = []
    if account.get('connected'):
        items.append(lists.action_item(
            '[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32513)),
            'blocked_artists', config.icon('unsubscribe')))
        items.append(lists.action_item(
            '[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32125)), 'sync_now',
            config.icon('sync'), folder=False))
        items.append(lists.action_item(
            '[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32599)),
            'switch_account', config.icon('account'), folder=False))
        items.append(lists.action_item(
            '[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32126)), 'logout',
            config.icon('disconnect'), folder=False))
    elif account.get('pending'):
        items.append(lists.folder_item(
            '[B][COLOR FFFF4500]{}[/COLOR][/B]'.format(config.T(32127)), 'login',
            config.icon('subscribe')))
    else:
        items.append(lists.action_item(
            '[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(config.T(32128)),
            'login', config.icon('subscribe'),
            description=config.T(32195)))
    build(handle, [item[0:3] for item in items], content=None)


@route('subscription_feed')
def subscription_feed(handle, params):
    import lists
    import store
    from browse.constants import results_per_page
    entries = store.get_library('subscription_feed')
    if not entries:
        return feed(handle, params)
    try:
        _local_only = [sub for sub in store.get_subscriptions()
                       if isinstance(sub, dict)
                       and sub.get('source') == 'local' and sub.get('url')]
    except Exception:
        _local_only = []
    if _local_only:
        from browse import constants as _constants, yt as _yt
        try:
            _per_channel = int(_constants.feed_per_channel())
        except Exception:
            _per_channel = 3
        _urls = {sub.get('url') for sub in _local_only if sub.get('url')}
        _seen = {entry.get('video_id') for entry in entries}
        _fresh = [entry for entry in store.get_feed_cache()
                  if isinstance(entry, dict)
                  and entry.get('_feed_sub') in _urls
                  and entry.get('video_id') not in _seen]
        for entry in _fresh:
            _seen.add(entry.get('video_id'))
        if not _fresh:
            _fresh = []
            _added = 0
            for sub in _local_only:
                if _added >= 30:
                    break
                url = sub.get('url') or ''
                name = sub.get('title') or url
                if url not in _urls:
                    continue
                try:
                    videos = _yt.channel_videos(url, limit=_per_channel)[:_per_channel]
                except Exception as exc:
                    config.log('mixed feed {} failed: {}'.format(url, str(exc)[:90]))
                    continue
                for entry in videos:
                    item = dict(entry or {})
                    if not item.get('video_id') or item.get('video_id') in _seen:
                        continue
                    _seen.add(item.get('video_id'))
                    item['title'] = '{} - {}'.format(name, item.get('title') or item['video_id'])
                    item['channel'] = item.get('channel') or name
                    item['_local_only'] = True
                    item['_feed_sub'] = url
                    _fresh.append(item)
                    _added += 1
            store.set_feed_cache(_fresh)
        _mirror_ids = {entry.get('video_id') for entry in entries}
        entries = entries + [entry for entry in _fresh
                             if entry.get('video_id') not in _mirror_ids]
    original = list(entries)
    entries = lists.fill_missing_meta(entries)
    lists.persist_filled('subscription_feed', original, entries)
    try:
        _hide_shorts = bool(config.get_bool('hide_shorts', False))
    except Exception:
        _hide_shorts = False
    if _hide_shorts:
        entries = [entry for entry in entries if not entry.get('is_shorts')]
    entries = sorted(entries,
                     key=lambda entry: (not (entry.get('channel') or ''),
                                        (entry.get('channel') or '').lower()))
    page = _page(params)
    per_page = results_per_page()
    entries = lists.filter_blocked(entries)
    start = (page - 1) * per_page
    end = start + per_page
    lists.set_listing('subscription_feed', {}, page)
    lists.set_context(entries)
    items = [lists.video_item(entry, 'play') for entry in entries[start:end]]
    if len(entries) > end:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            'subscription_feed', config.icon('nextpage'), {'page': page + 1}))
    build(handle, items, content='videos', cache=False)


# The feed is the only listing that fans out over the subscribed channels, so
# it is the only one whose entry time grows with the account size. Requests run
# in small waves instead of one after another: the same calls to YouTube, but a
# wave costs the slowest channel instead of the sum of all of them. Results are
# still consumed in subscription order, so the listing stays stable.
_FEED_WORKERS = 6
_feed_refresh_lock = threading.Lock()


def _feed_channel_videos(url, per_channel):
    from browse import yt
    try:
        return yt.channel_videos(url, limit=per_channel)[:per_channel]
    except Exception as exc:
        config.log('feed {} failed: {}'.format(url, str(exc)[:100]))
        return []


def _iter_feed_channels(subs, per_channel, need):
    import guard
    pool = ThreadPoolExecutor(max_workers=_FEED_WORKERS)
    fetched = 0
    try:
        for start in range(0, len(subs), _FEED_WORKERS):
            guard.check()
            wave = [sub for sub in subs[start:start + _FEED_WORKERS]
                    if (sub or {}).get('url')]
            if not wave:
                continue
            futures = [(sub, pool.submit(_feed_channel_videos,
                                         sub.get('url') or '', per_channel))
                       for sub in wave]
            for sub, future in futures:
                videos = future.result()
                fetched += len(videos)
                yield sub, videos
                if fetched >= need:
                    return
    finally:
        pool.shutdown(wait=False)


def _collect_feed(need, per_channel):
    import store
    subs = sorted(store.get_subscriptions(),
                  key=lambda sub: -((sub or {}).get('added') or 0))
    collected = []
    for sub, videos in _iter_feed_channels(subs, per_channel, need):
        name = sub.get('title') or sub.get('url') or ''
        for entry in videos:
            item = dict(entry or {})
            if not item.get('video_id'):
                continue
            item['title'] = '{} - {}'.format(name, item.get('title') or item['video_id'])
            item['channel'] = item.get('channel') or name
            if sub.get('source') == 'local':
                item['_local_only'] = True
            collected.append(item)
    exhausted = len(collected) < need
    store.set_feed_full_cache(collected, need, exhausted)
    return collected, exhausted


def _refresh_feed_in_background(need, per_channel):
    if not _feed_refresh_lock.acquire(False):
        return

    def _run():
        try:
            import guard
            guard.check()
            collected, _exhausted = _collect_feed(need, per_channel)
            if collected and _bg_refresh_ok('subscription_feed'):
                xbmc.executeBuiltin('Container.Refresh')
        except Exception as exc:
            if _abort_exc(exc):
                return
            config.log('feed background refresh failed: {}'.format(str(exc)[:120]))
        finally:
            _feed_refresh_lock.release()

    try:
        import guard
        guard.worker(_run, name='feed-refresh')
        return
    except Exception:
        pass
    thread = threading.Thread(target=_run, name='feed-refresh')
    thread.daemon = True
    thread.start()


def _channels_folder():
    import lists
    import store
    try:
        channels = [entry for entry in store.get_subscriptions()
                    if isinstance(entry, dict) and entry.get('url')]
    except Exception:
        return None
    if not channels:
        return None
    return lists.folder_item(
        '{} ({})'.format(config.T(32547), len(channels)),
        'subscribed_channels', config.icon('subscribedch'),
        folder_icon=True)


def _subscription_page(handle, videos, page, next_token=''):
    import lists
    items = []
    if page == 1:
        folder = _channels_folder()
        if folder:
            items.append(folder)
    items.extend(_tv_items(videos))
    if next_token:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            'feed', config.icon('nextpage'),
            {'page': page + 1, 'token': next_token}, folder_icon=True))
    build(handle, items, content='videos', cache=False)


@route('feed')
def feed(handle, params):
    import lists
    page = _page(params)
    token = params.get('token') or ''
    videos = []
    next_token = ''
    try:
        from account import youtube_sync
        if youtube_sync.status().get('connected'):
            from browse import tv as ytv
            shelves, next_token = ytv.subscription_page(token)
            seen = set()
            for shelf in shelves:
                for entry in shelf.get('items') or []:
                    if entry.get('kind') != 'video':
                        continue
                    video_id = entry.get('video_id')
                    if not video_id or video_id in seen:
                        continue
                    seen.add(video_id)
                    videos.append(entry)
            videos = lists.filter_blocked(videos)
    except Exception as exc:
        config.log('tv subscriptions failed: {}'.format(str(exc)[:140]))
    if videos:
        _subscription_page(handle, videos, page, next_token)
        return
    if page > 1 or token:
        finish(handle)
        return
    _local_feed(handle, params)


def _local_feed(handle, params):
    import lists
    import store
    from browse import constants
    from music import detect
    page = _page(params)
    per_page = constants.results_per_page()
    per_channel = constants.feed_per_channel()
    need = (page + 1) * per_page + 1
    collected = []
    exhausted = True
    _full = store.get_feed_full_cache()
    if _full and len(_full.get('entries') or []) >= need:
        collected = _full.get('entries') or []
        exhausted = _full.get('exhausted', True)
    else:
        _stale = store.get_feed_full_cache(allow_stale=True)
        if _stale and (_stale.get('entries') or []):
            # Show the expired copy straight away and refill it behind the
            # listing. The wait is what people notice, not the staleness, and
            # this costs no extra request: the refresh is the one the user
            # would have triggered anyway by opening the feed.
            collected = _stale.get('entries') or []
            exhausted = _stale.get('exhausted', True)
            _refresh_feed_in_background(need, per_channel)
        else:
            collected, exhausted = _collect_feed(need, per_channel)
    collected = lists.fill_missing_meta(collected)
    try:
        _hide_all = bool(config.get_bool('hide_shorts', False))
    except Exception:
        _hide_all = False
    if _hide_all:
        collected = [item for item in collected if not item.get('is_shorts')]
    collected = lists.filter_blocked(collected)
    lists.set_context(collected)
    start = (page - 1) * per_page
    end = start + per_page
    items = []
    if page == 1:
        folder = _channels_folder()
        if folder:
            items.append(folder)
    items.extend(lists.video_item(
        entry, 'music_play' if detect.looks_like_music(entry) else 'play')
        for entry in collected[start:end])
    if not exhausted or len(collected) > end:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            'feed', config.icon('nextpage'), {'page': page + 1},
            folder_icon=True))
    build(handle, items, content='videos', cache=False)


@route('subscribed_channels')
def subscribed_channels(handle, params):
    import lists
    from browse.constants import results_per_page
    import store
    entries = [entry for entry in store.get_subscriptions()
               if isinstance(entry, dict) and entry.get('url')]
    entries.sort(key=lambda entry: -(entry.get('added') or 0))
    # Names first: an unnamed channel used to be listed as its whole url until
    # the resolver caught up, which is the first thing you see after a quick
    # Subscribe. Avatars are cosmetic, so they only get the leftover budget.
    _unnamed = [entry.get('url') for entry in entries
                if store.is_url_title(entry.get('title'), entry.get('url'))][:10]
    _missing = list(_unnamed)
    for entry in entries:
        if len(_missing) >= 13:
            break
        if store.needs_avatar(entry.get('image')) and entry.get('url') \
                not in _missing:
            _missing.append(entry['url'])
    if _missing:
        try:
            import guard
            guard.worker(_backfill_sub_thumbs, (_missing,), name='sub-thumbs')
        except Exception:
            import threading as _threading
            _threading.Thread(target=_backfill_sub_thumbs, args=(_missing,),
                              daemon=True).start()
    page = _page(params)
    per_page = results_per_page()
    start = (page - 1) * per_page
    end = start + per_page
    items = []
    for entry in entries[start:end]:
        _title = entry.get('title') or ''
        _label = _title if not store.is_url_title(_title, entry.get('url')) \
            else _channel_handle(entry.get('url'))
        if entry.get('source') == 'local':
            _label = '{} [COLOR FF00FF7F][LOCAL][/COLOR]'.format(_label)
        items.append(lists.folder_item(_label, 'channel',
                                       entry.get('image'),
                                       {'url': entry.get('url'),
                                        'title': _title},
                                       folder_icon=True))
    if len(entries) > end:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(config.T(32160).format(page + 1)),
            'subscribed_channels', config.icon('nextpage'), {'page': page + 1}))
    build(handle, items, content='videos')


@route('saved_playlists')
def saved_playlists(handle, params):
    import lists
    import store
    from browse import yt
    from browse.constants import results_per_page
    entries = store.get_library('saved_playlists')
    # Watch Later has its own Library folder; the aggregation also lists it.
    entries = [entry for entry in entries
               if str(entry.get('playlist_id') or '').upper() != 'WL']
    page = _page(params)
    per_page = results_per_page()
    start = (page - 1) * per_page
    end = start + per_page

    def _label(entry):
        # the skin fonts have no glyph for emoji, and a name made of nothing
        # but emoji would come out as a row of empty boxes
        title = lists.clean_title(entry.get('title') or '') or config.T(32194)
        try:
            count = int(entry.get('count') or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            title += ' [B][COLOR FFFFA500]({})[/COLOR][/B]'.format(count)
        if yt.is_private_playlist(entry.get('playlist_id')):
            title += ' [B][COLOR FFFF5555](Privat)[/COLOR][/B]'
        return title

    items = [lists.folder_item(_label(entry), 'playlist',
                               entry.get('image'),
                               {'url': entry.get('playlist_id')},
                               folder_icon=True)
             for entry in entries[start:end]]
    if len(entries) > end:
        items.append(lists.folder_item(
            '[B]{}  [COLOR FFFF4500]>>>[/COLOR][/B]'.format(
                config.T(32160).format(page + 1)),
            'saved_playlists', config.icon('nextpage'), {'page': page + 1}))
    build(handle, items, content='videos')


def _acquire_login_lock():
    import time
    path = os.path.join(config.ensure_dir(config.ADDON_PROFILE),
                        'login.lock')
    try:
        if time.time() - os.path.getmtime(path) > 120:
            os.remove(path)
    except OSError:
        pass
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(handle)
        return path
    except OSError:
        return ''


def _choose_youtube_account():
    """Let the viewer pick between the personal and brand channels."""
    from account import youtube_sync
    try:
        accounts = youtube_sync.accounts()
    except Exception as exc:
        config.log('account list failed: {}'.format(exc))
        return False
    if not accounts:
        return False
    if len(accounts) == 1:
        youtube_sync.select_account(accounts[0]['page_id'],
                                    accounts[0]['name'])
        return False
    labels = []
    preselect = 0
    for index, item in enumerate(accounts):
        label = item.get('name') or ''
        handle = item.get('handle') or ''
        if handle and handle != label:
            label = '{} ({})'.format(label, handle)
        labels.append(label)
        if item.get('selected'):
            preselect = index
    heading = config.T(32600) or 'Choose account'
    try:
        choice = xbmcgui.Dialog().select(
            heading, labels, preselect=preselect)
    except TypeError:
        choice = xbmcgui.Dialog().select(heading, labels)
    if choice is None or choice < 0:
        return False
    chosen = accounts[choice]
    key = (chosen.get('page_id') or '', chosen.get('name') or '')
    current = (youtube_sync.status().get('page_id') or '',
               youtube_sync.status().get('name') or '')
    youtube_sync.select_account(chosen['page_id'], chosen['name'])
    return key != current


@route('login')
def login(handle, params):
    lock = _acquire_login_lock()
    if not lock:
        config.log('login ignored: a sign-in window is already open',
                   xbmc.LOGINFO, always=True)
        finish(handle)
        return
    try:
        _login_flow(handle, params, lock)
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass


def _login_flow(handle, params, lock):
    import threading
    import time
    import xbmc
    from account import qr_login, youtube_sync
    from auth_dialog import QRProgressDialog, run_modal_main_thread
    account = youtube_sync.status()
    if account.get('connected'):
        import store
        try:
            n_subs = len(store.get_subscriptions())
        except Exception:
            n_subs = 0
        try:
            n_feed = len(store.get_library('subscription_feed'))
        except Exception:
            n_feed = 0
        xbmcgui.Dialog().ok(
            config.T(32093),
            '{}\n{}'.format(config.T(32094),
                            config.T(32095).format(n_subs, n_feed)))
        _back_to_account(handle)
        return
    pending = youtube_sync.pending_device_link()
    if not pending:
        try:
            pending = youtube_sync.start_device_link()
        except Exception as exc:
            xbmcgui.Dialog().ok(config.T(32167),
                                config.T(32187).format(exc))
            finish(handle)
            return
    try:
        qr_path = qr_login.create(pending.get('qr_url', ''))
    except Exception as exc:
        config.log('QR render failed: {}'.format(exc))
        qr_path = ''
    content = config.T(32188).format(
        pending.get('verification_url', ''),
        '[B][COLOR FF00FF7F]{}[/COLOR][/B]'.format(pending.get('user_code', '')))
    dialog = QRProgressDialog(
        'auth_qr.xml', config.ADDON_PATH, 'Default', '1080i',
        heading='[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(
            config.T(32167)),
        qr_image=qr_path or '',
        icon=config.icon('myyoutube'),
        addon_icon=config.addon_icon(),
        content=content)
    try:
        xbmcgui.Window(10000).setProperty('tmdbm.auth_modal_open', '1')
    except Exception:
        pass
    _result = {}
    _mon = xbmc.Monitor()
    _span = max(1, int(pending.get('expires_at', 0) or 0) - int(time.time()))

    def _poll():
        while not dialog.iscanceled() and not _mon.abortRequested():
            try:
                cur = youtube_sync.pending_device_link()
            except Exception:
                cur = {}
            if not cur:
                dialog.close()
                return
            try:
                res = youtube_sync.poll_pending_once()
            except Exception as exc:
                config.log('login poll failed: {}'.format(exc),
                           xbmc.LOGWARNING, always=True)
                res = {'state': 'waiting'}
            state = res.get('state')
            if state == 'authorized':
                _result['ok'] = True
                dialog.close()
                return
            if state == 'expired':
                _result['expired'] = True
                dialog.close()
                return
            if state == 'failed':
                _result['message'] = res.get('message', '')
                dialog.close()
                return
            if state == 'idle':
                dialog.close()
                return
            try:
                left = int(cur.get('expires_at', 0) or 0) - int(time.time())
            except Exception:
                left = 0
            dialog.update(max(0, int(left * 100 / _span)), content)
            try:
                os.utime(lock, None)
            except OSError:
                pass
            # Abort-aware pause: a plain sleep would hold this thread (and the
            # invocation) for the rest of it after Kodi was asked to stop.
            _mon.waitForAbort(2)

    try:
        import guard
        guard.worker(_poll, name='login-poll')
    except Exception:
        threading.Thread(target=_poll, daemon=True).start()
    run_modal_main_thread(dialog)
    dialog.close()
    try:
        xbmcgui.Window(10000).clearProperty('tmdbm.auth_modal_open')
    except Exception:
        pass
    if _result.get('ok'):
        try:
            _choose_youtube_account()
        except Exception:
            pass
        _notify(config.T(32179))
        _back_to_account(handle)
        try:
            import guard
            guard.worker(_sync_after_login, name='login-sync')
        except Exception:
            threading.Thread(target=_sync_after_login, daemon=True).start()
        return
    if _result.get('expired'):
        _notify(config.T(32169))
    elif 'message' in _result:
        _notify(config.T(32174).format(_result.get('message', '')))
    else:
        import store
        store.clear_oauth_pending()
    _back_to_account(handle)


@route('switch_account')
def switch_account(handle, params):
    from account import youtube_sync
    if not youtube_sync.status().get('connected'):
        _notify(config.T(32177) or 'No YouTube account connected')
        finish(handle)
        return
    changed = _choose_youtube_account()
    if changed:
        _notify(config.T(32601) or 'YouTube account switched')
        try:
            import guard
            guard.worker(_sync_after_login, name='account-switch-sync')
        except Exception:
            threading.Thread(target=_sync_after_login,
                             daemon=True).start()
    finish(handle)


def _safe_bg_refresh(folder_hint=''):
    """Repaint from a worker thread only when it cannot land on a transition.

    Same guard as `_bg_refresh_ok`, plus a small pause: the login flow ends
    with `Container.Update(...my_youtube)`, and a refresh queued right behind
    that navigation is what makes Kodi crash on a 32 bit box.
    """
    try:
        xbmc.sleep(800)
    except Exception:
        pass
    if not _bg_refresh_ok(folder_hint):
        return False
    try:
        xbmc.executebuiltin('Container.Refresh')
        return True
    except Exception:
        return False


def _back_to_account(handle):
    finish(handle)
    xbmc.sleep(500)
    xbmc.executebuiltin('Container.Update({}?mode=my_youtube,replace)'.format(
        BASE_URL))


def _sync_after_login():
    try:
        from account import youtube_sync as _ys
        summary = _ys.sync_library()
    except Exception as exc:
        _notify(config.T(32174).format(str(exc)[:120]))
        return
    _notify(config.T(32191).format(
        summary.get('channels', 0), summary.get('videos', 0)), 6000)
    # From a thread: repaint only if the user is still on the account list.
    _safe_bg_refresh('my_youtube')


@route('sync_now')
def sync_now(handle, params):
    from account import youtube_sync
    _notify(config.T(32173))
    pending = youtube_sync.pending_device_link()
    result = youtube_sync.poll_pending_once() if pending else {'state': 'idle'}
    if result.get('state') == 'expired':
        _notify(config.T(32169))
        xbmc.executebuiltin('Container.Update({}?mode=login,replace)'.format(
            BASE_URL))
        return
    if result.get('state') == 'failed':
        _notify(config.T(32174).format(result.get('message', '')))
        xbmc.executebuiltin('Container.Update({}?mode=my_youtube,replace)'.format(
            BASE_URL))
        return
    if result.get('state') == 'waiting':
        _notify(config.T(32172))
        xbmc.executebuiltin('Container.Update({}?mode=login,replace)'.format(
            BASE_URL))
        return
    try:
        summary = youtube_sync.sync_library()
    except Exception as exc:
        _notify(config.T(32174).format(str(exc)[:120]))
        xbmc.executebuiltin('Container.Update({}?mode=my_youtube,replace)'.format(
            BASE_URL))
        return
    _notify(config.T(32191).format(
        summary.get('channels', 0), summary.get('videos', 0)), 6000)
    xbmc.executebuiltin('Container.Update({}?mode=my_youtube,replace)'.format(
        BASE_URL))


@route('donate')
def donate(handle, params):
    from auth_dialog import QRProgressDialog, run_modal_main_thread
    from account import qr_login
    import os
    url = qr_login.DONATE_URL
    qr_path = os.path.join(config.MEDIA_DIR, 'donate_qr.png')
    if not os.path.isfile(qr_path):
        try:
            qr_path = qr_login.create(url)
        except Exception as exc:
            config.log('donate QR failed: {}'.format(exc))
            qr_path = ''
    msg = ('Enjoying the addon?\nSupport its development\n'
           'and buy me a coffee!\n'
           'Link: [B][COLOR FF6AFB92]' + url + '[/COLOR][/B]\n'
           'Thank you for your support!')
    dialog = QRProgressDialog(
        'auth_qr.xml', config.ADDON_PATH, 'Default', '1080i',
        heading='[B][COLOR FF6AFB92]Support the Project[/COLOR][/B]',
        qr_image=qr_path or '',
        icon=config.icon('trailers'),
        addon_icon=config.addon_icon(),
        content=msg)
    run_modal_main_thread(dialog)
    dialog.close()
    finish(handle)


@route('upload_log')
def upload_log(handle, params):
    import requests
    import xbmcvfs
    dialog = xbmcgui.Dialog()
    choice = dialog.select(
        'Select log file',
        ['[B][COLOR FF6AFB92]kodi.log[/COLOR][/B] - active log',
         '[B][COLOR FFFF4444]kodi.old.log[/COLOR][/B] - old log'])
    if choice is None or choice < 0:
        cancel(handle)
        return
    filename = 'kodi.log' if choice == 0 else 'kodi.old.log'
    path = xbmcvfs.translatePath('special://logpath/{}'.format(filename))
    if not xbmcvfs.exists(path):
        dialog.ok('Error', 'File {} not found.'.format(filename))
        cancel(handle)
        return
    if not dialog.yesno(
            'Upload Kodi Log',
            'Do you want to upload {} to paste.kodi.tv?\n'
            'Useful for error reporting.'.format(filename)):
        cancel(handle)
        return
    url = 'https://paste.kodi.tv/'
    xbmc.executebuiltin('ActivateWindow(busydialognocancel)')
    try:
        log_file = xbmcvfs.File(path, 'r')
        text = log_file.read()
        log_file.close()
        if isinstance(text, str):
            text = text.encode('utf-8', errors='ignore')
        trimmed = False
        if len(text) > 350000:
            cut = text[-350000:].find(b'\n')
            text = text[-350000 + cut + 1:] if cut > 0 else text[-350000:]
            trimmed = True
        response = requests.post('{}documents'.format(url), data=text,
                                 timeout=20.0)
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')
        if response.status_code != 200:
            body = (response.text or '')[:200]
            dialog.ok('Error',
                      'Upload failed: server returned HTTP {}.\n{}'.format(
                          response.status_code, body))
            cancel(handle)
            return
        try:
            data = response.json()
        except Exception:
            body = (response.text or '')[:200]
            dialog.ok('Error',
                      'Upload failed: server response was not '
                      'JSON.\n{}'.format(body))
            cancel(handle)
            return
        if 'key' in data:
            link = '{}{}'.format(url, data['key'])
            extra = '\n(Log trimmed to last ~350KB, paste limit.)' \
                if trimmed else ''
            dialog.ok('Upload Successful',
                      'The log was uploaded successfully!{}'
                      '\n\nLink: [B][COLOR FF6AFB92]{}[/COLOR][/B]'.format(
                          extra, link))
        else:
            dialog.ok('Error', 'Upload failed. Check the Kodi log.')
    except Exception as exc:
        xbmc.executebuiltin('Dialog.Close(busydialognocancel)')
        config.log('upload log failed: {}'.format(exc), xbmc.LOGERROR)
        dialog.ok('Error', 'Load error: {}'.format(exc))
    cancel(handle)


@route('clear_cache')
def clear_cache(handle, params):
    import store
    from browse import constants
    from music import queue
    what = str(params.get('what') or 'all').strip().lower()
    ok = True
    if what in ('all', 'lists'):
        try:
            ok = bool(constants.reset_cache()) and ok
        except Exception as exc:
            config.log('cache reset failed: {}'.format(exc))
            ok = False
    if what in ('all', 'video'):
        try:
            from player import _clear_extract_cache
            ok = bool(_clear_extract_cache()) and ok
        except Exception as exc:
            config.log('extract cache reset failed: {}'.format(exc))
            ok = False
    if what in ('all', 'meta'):
        try:
            store.clear_yt_meta_cache()
        except Exception as exc:
            config.log('meta cache reset failed: {}'.format(exc))
            ok = False
    if what == 'search':
        try:
            store.clear_searches()
        except Exception as exc:
            config.log('search history reset failed: {}'.format(exc))
            ok = False
    if what == 'all':
        try:
            store_clear_queue(queue)
        except Exception as exc:
            config.log('queue reset failed: {}'.format(exc))
    xbmcgui.Dialog().ok(
        '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]',
        config.T(32192) if ok else config.T(32193))
    xbmc.executebuiltin('Container.Refresh')


def store_clear_queue(queue):
    import store
    store.set_library('music_pool', [])
    store.set_library('subscription_feed', [])
    store.set_library('subscribed_channels', [])
    store.clear_feed_cache()
    store.clear_yt_meta_cache()
    queue.clear()
    return True


@route('logout')
def logout(handle, params):
    from account import youtube_sync
    account = youtube_sync.status()
    if not account.get('connected') and not account.get('pending'):
        _notify(config.T(32177))
        return
    if xbmcgui.Dialog().yesno(config.T(32168),
                               config.T(32182),
                               nolabel=config.T(32133), yeslabel=config.T(32126)):
        youtube_sync.disconnect()
        _notify(config.T(32178))
    xbmc.executebuiltin('Container.Refresh')


def _build_roots():
    del _ROOT_ITEMS[:]
    # Search and Settings are always there. Home is followed by the add-on's
    # own trending, random music and trailer listings, then the YouTube
    # folders and topics. Local playlists live here now, not inside Library.
    add_root(config.T(32100), 'search', config.icon('search'))
    if config.menu_enabled('home'):
        add_root(config.T(32535), 'home', config.icon('home'))
    for mode, label_id, image in (
            ('trending', 32101, 'trending'),
            ('random_music', 32102, 'random'),
            ('trailers', 32104, 'trailers')):
        if config.menu_enabled(mode):
            add_root(config.T(label_id), mode, config.icon(image))
    for mode, label_id, image in (
            ('shorts', 32536, 'shorts'),
            ('feed', 32534, 'subscribedch'),
            ('library', 32537, 'library')):
        if config.menu_enabled(mode):
            add_root(config.T(label_id), mode, config.icon(image))
    add_root(config.T(32110), 'local_playlists', config.icon('playlists'))
    charts_added = False
    if config.menu_enabled('explore'):
        music = next((row for row in _EXPLORE if row[0] == 'music'), None)
        if music and config.menu_enabled('music'):
            _key, label_id, image, _icon_words, browse_id = music
            label = config.T(label_id)
            add_root(label, 'tv_topic', config.icon(image),
                     params={'browse_id': browse_id, 'title': label})
        if config.menu_enabled('charts'):
            add_root(config.T(32105), 'charts', config.icon('charts'))
            charts_added = True
        for key, label_id, image, _icon_words, browse_id in _EXPLORE:
            if key == 'music':
                continue
            if not config.menu_enabled(key):
                continue
            label = config.T(label_id)
            add_root(label, 'tv_topic', config.icon(image),
                     params={'browse_id': browse_id, 'title': label})
    if not charts_added and config.menu_enabled('charts'):
        add_root(config.T(32105), 'charts', config.icon('charts'))
    add_root(config.T(32556), 'open_tv_ui', config.icon('videos'),
             folder=False)
    add_root(config.T(32111), 'open_settings', config.icon('settings'),
             folder=False)


_build_roots()