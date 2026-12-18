"""Screens and rows shown by the TV window, built from the add-on's TV pages.

The list model is deliberately free of Kodi widgets: the window asks a screen
for rows, and only the window turns the rows into ListItems.
"""
import random
import re
import threading
import time

import config
import lists
import store
from account import youtube_sync
from browse import comments, constants, localization
from browse import meta as ymeta
from browse import tv as ytv
from browse import yt

from .tiles import icon

GRID_COLUMNS = 4
_RANDOM_MUSIC_FLOOR = 60
MORE_TITLES = frozenset((
    'mai multe', 'more', 'show more', 'see more', 'vezi mai multe',
    'arată mai multe', 'arata mai multe'))
_AD_CHANNELS = frozenset(('\u2022', '\u00b7', '•', '·'))
_PRIVACY_LABELS = frozenset((
    'public', 'privat', 'private', 'nelistat', 'unlisted', 'publică',
    'publica', 'listat'))
TOPIC_ROWS = (
    ('sports', 32539, 'sports', 'FEtopics_sports'),
    ('music', 32540, 'music', 'FEtopics_music'),
    ('podcasts', 32541, 'podcasts', 'FEtopics_podcasts'),
    ('news', 32542, 'news', 'FEtopics_news'),
    ('gaming', 32543, 'gaming', 'FEtopics_gaming'),
    ('live', 32103, 'live', 'FEtopics_live'),
)


def _connected():
    try:
        return bool(youtube_sync.status().get('connected'))
    except Exception:
        return False


def _channel_id(url):
    url = str(url or '').rstrip('/')
    tail = url.rsplit('/', 1)[-1]
    return tail if tail.startswith('UC') else ''


def _more_tile(entry):
    return (entry.get('kind') == 'tile' and
            str(entry.get('title') or '').strip().casefold() in MORE_TITLES)


def _is_ad(entry):
    return str(entry.get('channel') or '').strip() in _AD_CHANNELS


def _thumb_video_id(entry):
    match = re.search(r'/vi/([A-Za-z0-9_-]{11})/',
                      str(entry.get('image') or ''))
    return match.group(1) if match else ''


def _playlist_owner_index(shelf_entries, extra_entries):
    """Owner data for playlist tiles, including YouTube's video-like copy."""
    names = {}
    owners = {}
    title_owners = {}
    for entry in list(shelf_entries or []) + list(extra_entries or []):
        if not isinstance(entry, dict):
            continue
        channel_id = str(entry.get('channel_id') or '')
        channel = lists.clean_title(entry.get('channel') or '')
        if channel_id and channel and channel.casefold() not in _PRIVACY_LABELS:
            names.setdefault(channel_id, channel)
        title = lists.clean_title(entry.get('title') or '').casefold()
        if not title or not (channel_id or channel):
            continue
        owner = (channel_id, channel)
        video_id = _thumb_video_id(entry)
        if video_id:
            owners[(title, video_id)] = owner
        title_owners.setdefault(title, set()).add(owner)
    for title, found in title_owners.items():
        if len(found) == 1:
            owners[(title, '')] = next(iter(found))
    return owners, names


def _enrich_playlists(entries, shelves, extra_entries=()):
    shelf_entries = []
    for shelf in shelves or []:
        shelf_entries.extend(shelf.get('items') or [])
    owners, names = _playlist_owner_index(shelf_entries, extra_entries)
    if not owners:
        return entries
    enriched = []
    for entry in entries or []:
        item = dict(entry)
        title = lists.clean_title(item.get('title') or '').casefold()
        owner = (owners.get((title, _thumb_video_id(item)))
                 or owners.get((title, '')))
        if owner:
            channel_id, channel = owner
            label = '' if channel.casefold() in _PRIVACY_LABELS else channel
            if not label:
                label = names.get(channel_id, '')
            if label:
                item['channel'] = label
            if channel_id:
                item['channel_id'] = channel_id
        enriched.append(item)
    return enriched


def _is_channel(item):
    target = (item or {}).get('target') or {}
    return (item or {}).get('kind') == 'channel' or str(
        target.get('browse_id') or '').startswith('UC')


def _hidden_watched_ids():
    """Video ids to leave out of listings (Hide watched). Read fresh: the
    switch is flipped while the TV UI runs."""
    try:
        raw = str(config.file_setting('hide_watched', 'false') or '').strip().lower()
        if raw not in ('true', '1'):
            return frozenset()
        threshold = config.file_setting('hide_watched_threshold', '90')
        return store.watched_ids(threshold)
    except Exception:
        return frozenset()


def _is_hidden_watched(item, hidden):
    if not hidden or not item or item.get('kind') != 'video':
        return False
    vid = str((item.get('target') or {}).get('video_id') or '')
    return bool(vid) and vid in hidden


def _adapt_items(entries, hide_watched=True):
    items = []
    seen = set()
    unplayable = store.unplayable_ids()
    hidden = _hidden_watched_ids() if hide_watched else frozenset()
    for entry in entries or []:
        if entry.get('is_paid') or _is_ad(entry):
            continue
        if str(entry.get('video_id') or '') in unplayable:
            continue
        item = adapt(entry)
        if not item:
            continue
        if _is_hidden_watched(item, hidden):
            continue
        key = _item_key(item)
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    return items


def _preview(entries, limit=8):
    lines = []
    for entry in entries or []:
        name = lists.clean_title(entry.get('title') or '')
        line = '[B]{}[/B]'.format(name) if name else ''
        if line and line not in lines:
            lines.append(line)
        if len(lines) >= limit:
            break
    return '\n'.join(lines)


def _library_shelf_kind(title):
    title = str(title or '').casefold()
    if any(word in title for word in (
            'watch later', 'later', 'mai tarziu', 'mai târziu', 'ulterior',
            'mas tarde', 'a plus tard', 'vizioneaza', 'vizionează',
            'tarziu', 'târziu')):
        return 'watch'
    if any(word in title for word in (
            'history', 'istoric', 'histor', 'historial', 'verlauf',
            'cronologia')):
        return 'history'
    if any(word in title for word in (
            'liked', 'apreciate', 'appreciated', 'me gusta', 'gefällt',
            'mi piace', 'positively')):
        return 'liked'
    return ''


def _topic_items(browse_id, limit=40):
    entries = []
    for shelf in ytv.first_shelves('topic', browse_id):
        entries.extend(shelf.get('items') or [])
        if len(entries) >= limit:
            break
    if not entries:
        entries = ytv.topic_entries(browse_id)
    return entries[:limit]


def _duration(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _channel_name(entry):
    return lists.clean_title(
        entry.get('channel') or entry.get('owner') or
        entry.get('channel_name') or '')


def _meta_parts(entry, kind):
    channel = _channel_name(entry)
    if kind == 'video':
        date = ('' if lists._date_is_channel(entry)
                else config.relative_date(lists.entry_date(entry)))
        return [(channel, 'FF00CED1'), (date, 'FFFF69B4')]
    return [(channel, 'FF00CED1'),
            (str(entry.get('count') or ''), 'FFFFD700')]


def _meta(entry, kind):
    return ' • '.join(text for text, _color in _meta_parts(entry, kind) if text)


def _meta_color(entry, kind):
    """The same line with the channel and date coloured like the classic UI."""
    parts = ['[B][COLOR {}]{}[/COLOR][/B]'.format(color, text)
             for text, color in _meta_parts(entry, kind) if text]
    return ' • '.join(parts) if parts else _meta(entry, kind)


def _info(entry, kind):
    """The hero's one-line details, coloured like the classic list rows."""
    channel = _channel_name(entry)
    views = entry.get('views') or ''
    date = ('' if lists._date_is_channel(entry)
            else config.relative_date(lists.entry_date(entry)))
    if date and date in views:
        date = ''
    parts = []
    if channel:
        parts.append('[B][COLOR FF00CED1]{}[/COLOR][/B]'.format(channel))
    if views:
        parts.append('[B][COLOR FFFFD700]{}[/COLOR][/B]'.format(views))
    if date:
        parts.append('[B][COLOR FFFF69B4]{}[/COLOR][/B]'.format(date))
    if kind == 'video' and entry.get('duration'):
        label = lists.duration_label(entry.get('duration'))
        if label:
            parts.append('[B][COLOR FF87CEEB]{}[/COLOR][/B]'.format(label))
    if kind != 'video' and entry.get('count'):
        parts.append('[B][COLOR FFFFD700]{}[/COLOR][/B]'.format(entry['count']))
    return ' • '.join(parts)


def _plot(entry, kind):
    return lists.clean_title(entry.get('snippet') or '',
                             single_line=False)


def rebuild_meta(item):
    """Recompute a tile's lines after its payload gained fields."""
    payload = item.get('payload') or {}
    kind = item.get('kind') or 'video'
    item['meta'] = _meta(payload, kind)
    item['meta_color'] = _meta_color(payload, kind)
    item['meta_line'] = _info(payload, kind)
    return item


def _cached_meta(entry, video_id):
    """Merge what the metadata store already knows, without a network call.

    Rows are drawn before the background fill finishes, so a clip whose
    details were fetched earlier would otherwise show them empty until the
    next visit.
    """
    merged = dict(entry)
    try:
        known = store.get_yt_meta(video_id) or {}
    except Exception:
        known = {}
    if known:
        merged['channel'] = merged.get('channel') or known.get('channel') or ''
        merged['channel_id'] = (merged.get('channel_id')
                                or known.get('channel_id') or '')
        merged['views'] = merged.get('views') or known.get('views') or ''
        if not merged.get('vdate') or lists._date_is_channel(merged):
            # A date that is really the channel name is no date: take the
            # stored one instead.
            merged['vdate'] = known.get('published') or ''
        if not merged.get('duration'):
            merged['duration'] = known.get('duration') or 0
        merged['snippet'] = (merged.get('snippet')
                             or known.get('description') or '')
    if not merged.get('watched_pct'):
        try:
            watched = (store.get_watched() or {}).get(video_id) or {}
            merged['watched_pct'] = int(watched.get('pct') or 0)
        except Exception:
            pass
    return merged


def _video(entry):
    video_id = str(entry.get('video_id') or '')
    if not video_id:
        return None
    title = lists.clean_title(entry.get('title') or '') or video_id
    if title == video_id:
        return None
    entry = _cached_meta(entry, video_id)
    return {
        'kind': 'video',
        'title': title,
        'thumb': lists.image_url(entry.get('image'), video_id),
        'fanart': lists.image_url(entry.get('image'), video_id),
        'meta': _meta(entry, 'video'),
        'meta_color': _meta_color(entry, 'video'),
        'meta_line': _info(entry, 'video'),
        'plot': _plot(entry, 'video'),
        'duration': _duration(entry.get('duration')),
        'live': bool(entry.get('is_live')),
        'shorts': bool(entry.get('is_shorts')),
        'channel': entry.get('channel') or '',
        'channel_id': entry.get('channel_id') or '',
        'views': entry.get('views') or '',
        'published': entry.get('vdate') or '',
        'watched_pct': _duration(entry.get('watched_pct')),
        'target': {'type': 'video', 'video_id': video_id},
        'payload': dict(entry),
    }


def _playlist_plot(entry):
    return lists.clean_title(entry.get('snippet') or '',
                             single_line=False)


def _known_channel(entry):
    """The owner of a playlist, from its fields or the store of a video it shows."""
    channel = _channel_name(entry)
    channel_id = str(entry.get('channel_id') or '')
    if channel and channel_id:
        return channel, channel_id
    video_id = _thumb_video_id(entry)
    if video_id:
        known = {}
        try:
            known = store.get_yt_meta(video_id) or {}
        except Exception:
            known = {}
        channel = channel or str(known.get('channel') or '')
        channel_id = channel_id or str(known.get('channel_id') or '')
    return channel, channel_id


def _playlist(entry):
    playlist_id = str(entry.get('playlist_id') or '')
    if not playlist_id:
        return None
    title = lists.clean_title(entry.get('title') or '') or playlist_id
    channel, channel_id = _known_channel(entry)
    entry = dict(entry)
    if channel:
        entry['channel'] = channel
    if channel_id:
        entry['channel_id'] = channel_id
    return {
        'kind': 'playlist',
        'title': title,
        'thumb': lists.image_url(entry.get('image')),
        'fanart': lists.image_url(entry.get('image')),
        'meta': _meta(entry, 'playlist'),
        'meta_color': _meta_color(entry, 'playlist'),
        'meta_line': _info(entry, 'playlist'),
        'plot': _playlist_plot(entry),
        'target': {'type': 'playlist', 'playlist_id': playlist_id},
        'payload': dict(entry),
    }


def _channel(entry):
    channel_id = str(entry.get('channel_id') or '')
    if not channel_id:
        channel_id = _channel_id(entry.get('url'))
    if not channel_id:
        return None
    title = lists.clean_title(entry.get('title') or '') or channel_id
    return {
        'kind': 'channel',
        'title': title,
        'thumb': lists.image_url(entry.get('image')),
        'fanart': lists.image_url(entry.get('image')),
        'meta': _meta(entry, 'channel'),
        'meta_color': _meta_color(entry, 'channel'),
        'meta_line': _info(entry, 'channel'),
        'plot': _plot(entry, 'channel'),
        'avatar': True,
        'target': {'type': 'channel', 'channel_id': channel_id},
        'payload': dict(entry),
    }


def _browse(entry):
    browse_id = str(entry.get('browse_id') or entry.get('content_id') or '')
    if not browse_id:
        return None
    title = lists.clean_title(entry.get('title') or '') or browse_id
    return {
        'kind': 'browse',
        'title': title,
        'thumb': lists.image_url(entry.get('image')),
        'fanart': lists.image_url(entry.get('image')),
        'meta': _meta(entry, 'browse'),
        'meta_color': _meta_color(entry, 'browse'),
        'meta_line': _info(entry, 'browse'),
        'plot': _plot(entry, 'browse'),
        'avatar': browse_id.startswith('UC'),
        'target': {'type': 'browse', 'browse_id': browse_id,
                   'params': entry.get('browse_params') or ''},
        'payload': dict(entry),
    }


def adapt(entry):
    entry = entry or {}
    if _more_tile(entry):
        return None
    kind = entry.get('kind')
    if kind == 'video':
        return _video(entry)
    if kind == 'playlist':
        return _playlist(entry)
    if kind == 'channel':
        return _channel(entry)
    if kind == 'tile':
        if entry.get('query'):
            title = lists.clean_title(entry.get('title') or '') or entry['query']
            return {
                'kind': 'query',
                'title': title,
                'target': {'type': 'query', 'query': entry['query']},
                'payload': dict(entry),
            }
        return _browse(entry)
    if kind == 'show':
        return _browse(entry)
    if entry.get('video_id'):
        return _video(entry)
    if entry.get('playlist_id'):
        return _playlist(entry)
    if entry.get('url') and '/channel/' in str(entry['url']):
        return _channel(entry)
    if entry.get('browse_id'):
        return _browse(entry)
    return None


def _item_key(item):
    target = (item or {}).get('target') or {}
    return (target.get('type'), target.get('video_id') or
            target.get('playlist_id') or target.get('channel_id') or
            target.get('browse_id') or target.get('query'))


def refresh_item(item):
    payload = item.get('payload') or {}
    if item.get('kind') != 'video' or not payload.get('video_id'):
        return item
    item['title'] = lists.clean_title(payload.get('title') or '') or \
        payload['video_id']
    item['thumb'] = lists.image_url(payload.get('image'), payload['video_id'])
    item['fanart'] = item['thumb']
    item['meta'] = _meta(payload, 'video')
    item['meta_color'] = _meta_color(payload, 'video')
    item['meta_line'] = _info(payload, 'video')
    item['plot'] = _plot(payload, 'video')
    item['duration'] = _duration(payload.get('duration'))
    item['channel'] = payload.get('channel') or ''
    item['channel_id'] = payload.get('channel_id') or ''
    item['views'] = payload.get('views') or ''
    item['published'] = payload.get('vdate') or ''
    return item


def grid_rows(title, items):
    rows = []
    for offset in range(0, len(items), GRID_COLUMNS):
        rows.append(Row(title if offset == 0 else '',
                        items[offset:offset + GRID_COLUMNS], grid=True))
    return rows


class Row:
    def __init__(self, title, items, token='', source='', browse_id='',
                 grid=False, avatars=False):
        self.title = title
        self.items = list(items or [])
        self.token = token or ''
        self.source = source
        self.browse_id = browse_id
        self.grid = grid
        self.avatars = avatars
        self.pos = 0
        self.listitems = None


class Screen:
    def __init__(self, title):
        self.title = title
        self.rows = []
        self.message = ''

    def open(self):
        return self

    def refresh(self):
        self.rows = []
        self.message = ''
        return self.open()

    def can_grow(self):
        return False

    def ensure(self, index):
        return None

    def more_items(self, row):
        return []


class ShelfScreen(Screen):
    def __init__(self, title, source='topic', browse_id=''):
        super().__init__(title)
        self.source = source
        self.browse_id = browse_id
        self._lock = threading.Condition()
        self._gen = 0
        self._token = ''
        self._auth = True
        self._resolved = ''
        self._seen = set()
        self._untitled = 0
        self._done = threading.Event()
        self._done.set()
        self._worker_gen = None

    def open(self):
        self._gen += 1
        gen = self._gen
        shelves, token, auth, resolved = ytv.first_shelves_page(
            self.source, self.browse_id)
        with self._lock:
            if gen != self._gen:
                return self
            self.rows = []
            self.message = ''
            self._seen = set()
            self._untitled = 0
            self._token = token
            self._auth = auth
            self._resolved = resolved
            if token:
                self._done.clear()
            else:
                self._done.set()
            self._append_shelves(shelves)
            if not self.rows:
                self._token = ''
                self._done.set()
                flat = ytv.topic_entries(self.browse_id)
                items = [adapt(entry) for entry in flat]
                items = [item for item in items
                         if item and not item.get('payload', {}).get('is_paid')]
                self.rows = grid_rows(self.title, items)
            if not self.rows:
                needs_account = (self.source in
                                 ('home', 'subscriptions', 'library')
                                 or self.browse_id in (
                                     'FEhistory', 'FEmy_youtube',
                                     'FEplaylist_aggregation'))
                if needs_account and not _connected():
                    self.message = (config.T(32177) or
                                    'No YouTube account connected')
                else:
                    self.message = config.T(32545) or 'No videos found'
            self._lock.notify_all()
        return self

    def _append_shelves(self, shelves):
        for shelf in shelves:
            if self.source == 'library' and shelf.get('untitled'):
                continue
            if shelf.get('untitled'):
                self._untitled += 1
                title = config.T(32549) or 'Featured'
                if self._untitled > 1:
                    title = '{} {}'.format(title, self._untitled)
            else:
                title = str(shelf.get('title') or '')
                key = title.casefold()
                if key and key in self._seen:
                    continue
                if key:
                    self._seen.add(key)
            items = []
            seen = set()
            for entry in shelf.get('items') or []:
                if entry.get('is_paid'):
                    continue
                item = adapt(entry)
                key = _item_key(item) if item else None
                if not item or key in seen:
                    continue
                seen.add(key)
                items.append(item)
            if not items:
                continue
            title = lists.clean_title(title) or (config.T(32549) or 'Featured')
            self.rows.append(Row(
                title, items, token=shelf.get('continuation') or '',
                source=self.source, browse_id=self.browse_id,
                avatars=all(_is_channel(item) for item in items)))

    def load_rest(self):
        gen = self._gen
        with self._lock:
            if self._worker_gen == gen:
                return
            self._worker_gen = gen
        try:
            for shelves in ytv.shelf_continuation_pages(
                    self.source, self._resolved, self._auth, self._token):
                with self._lock:
                    if gen != self._gen:
                        return
                    self._append_shelves(shelves)
                    self._lock.notify_all()
        except Exception as exc:
            config.log('TV UI shelves rest failed: {}'.format(exc))
        finally:
            with self._lock:
                if self._worker_gen == gen:
                    self._worker_gen = None
                if gen == self._gen:
                    self._token = ''
                    self._done.set()
                    self._lock.notify_all()

    def can_grow(self):
        return not self._done.is_set()

    def ensure(self, index):
        deadline = time.time() + 3.0
        with self._lock:
            while len(self.rows) <= index and not self._done.is_set():
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._lock.wait(remaining)

    def more_items(self, row):
        if not row.token:
            return []
        found, token = ytv.more_shelf(
            row.source, row.browse_id, row.token)
        row.token = token if token != row.token else ''
        seen = {_item_key(item) for item in row.items}
        fresh = []
        for entry in found:
            if entry.get('is_paid'):
                continue
            item = adapt(entry)
            if item and _item_key(item) not in seen:
                seen.add(_item_key(item))
                fresh.append(item)
        row.items.extend(fresh)
        return fresh


class SubscriptionsScreen(Screen):
    def __init__(self, title):
        super().__init__(title or config.T(32534) or 'Subscriptions')

    def open(self):
        self.rows = []
        channels = []
        videos = []
        channel_keys = set()
        video_keys = set()
        hidden = _hidden_watched_ids()
        try:
            shelves = ytv.subscription_shelves()
        except Exception as exc:
            config.log('TV UI subscriptions failed: {}'.format(exc))
            shelves = []
        for shelf in shelves:
            for entry in shelf.get('items') or []:
                if entry.get('is_paid'):
                    continue
                item = adapt(entry)
                if not item:
                    continue
                if _is_hidden_watched(item, hidden):
                    continue
                key = _item_key(item)
                if _is_channel(item):
                    if key in channel_keys:
                        continue
                    channel_keys.add(key)
                    channels.append(item)
                elif item.get('kind') == 'video':
                    if key in video_keys:
                        continue
                    video_keys.add(key)
                    videos.append(item)
        if channels:
            self.rows.append(Row(config.T(32547) or 'Channels', channels,
                                 avatars=True))
        if videos:
            self.rows.append(Row(config.T(32548) or 'Latest', videos))
        if not self.rows:
            if not _connected():
                self.message = config.T(32177) or 'No YouTube account connected'
            else:
                self.message = config.T(32545) or 'No videos found'
        return self


class SearchScreen(Screen):
    def __init__(self):
        super().__init__(config.T(32100) or 'Search')

    def open(self):
        actions = [{
            'kind': 'action',
            'title': config.T(32112) or 'Search YouTube',
            'icon': 'search',
            'plot': config.T(32112) or '',
            'action': 'new_search',
        }]
        past = store.get_searches()
        if past:
            actions.append({
                'kind': 'action',
                'title': config.T(32116) or 'Delete all search history',
                'icon': 'history',
                'plot': '',
                'action': 'clear_searches',
            })
        self.rows = [Row(config.T(32100) or 'Search', actions)]
        if past:
            self.rows.append(Row(config.T(32109) or 'History', [{
                'kind': 'query',
                'title': query,
                'target': {'type': 'query', 'query': query},
            } for query in past]))
        return self


class SearchResultsScreen(Screen):
    def __init__(self, query):
        super().__init__(query)
        self.query = query

    def open(self):
        rows = yt.search_videos(self.query, limit=30)
        items = []
        seen = set()
        for entry in rows:
            entry = dict(entry or {})
            entry['kind'] = 'video'
            item = adapt(entry)
            if item and item['target']['video_id'] not in seen:
                seen.add(item['target']['video_id'])
                items.append(item)
        self.rows = grid_rows(config.T(32117) or 'Videos', items)
        if not self.rows:
            self.message = config.T(32545) or 'No videos found'
        return self


class PlaylistScreen(Screen):
    def __init__(self, title, playlist_id):
        super().__init__(title)
        self.playlist_id = playlist_id

    def open(self):
        entries = []
        if self.playlist_id.startswith('RD'):
            entries, _ = ytv.mix_page(self.playlist_id)
        if not entries:
            entries = ytv.playlist_entries(self.playlist_id, limit=120)
        hidden = _hidden_watched_ids()
        items = []
        seen = set()
        for entry in entries:
            if entry.get('is_paid'):
                continue
            item = adapt(entry)
            if (item and not _is_hidden_watched(item, hidden)
                    and item['target'].get('video_id') not in seen):
                seen.add(item['target']['video_id'])
                items.append(item)
        self.rows = grid_rows(config.T(32554) or 'Playlists', items)
        if not self.rows:
            self.message = config.T(32522) or 'This playlist cannot be read'
        return self


class ShowScreen(Screen):
    def __init__(self, title, browse_id, params=''):
        super().__init__(title)
        self.browse_id = browse_id
        self.params = params

    def open(self):
        show = ytv.show_page(self.browse_id, self.params)
        episodes = show.get('episodes') or []
        hidden = _hidden_watched_ids()
        items = []
        seen = set()
        for entry in episodes:
            if entry.get('is_paid'):
                continue
            item = adapt(entry)
            if (item and not _is_hidden_watched(item, hidden)
                    and item['target'].get('video_id') not in seen):
                seen.add(item['target']['video_id'])
                items.append(item)
        title = lists.clean_title(show.get('title') or '') or self.title
        self.rows = grid_rows(title, items)
        if not self.rows:
            self.message = (config.T(32550) if show.get('paid')
                            else config.T(32545)) or 'No videos found'
        return self


class ShortsScreen(Screen):
    def __init__(self):
        super().__init__(config.T(32536) or 'Shorts')

    def open(self):
        entries = ytv.shorts(30)
        hidden = _hidden_watched_ids()
        items = []
        seen = set()
        for entry in entries:
            item = adapt(entry)
            if (item and not _is_hidden_watched(item, hidden)
                    and item['target'].get('video_id') not in seen):
                seen.add(item['target']['video_id'])
                items.append(item)
        self.rows = grid_rows(self.title, items)
        if not self.rows:
            self.message = config.T(32545) or 'No videos found'
        return self


class AccountScreen(Screen):
    def __init__(self):
        super().__init__(config.T(32106) or 'My YouTube')

    def open(self):
        try:
            account = youtube_sync.status()
        except Exception:
            account = {}
        actions = []
        if account.get('connected'):
            actions = [
                {'kind': 'action', 'title': config.T(32599) or 'Switch YouTube account',
                 'icon': 'account', 'action': 'switch_account',
                 'plot': account.get('name') or ''},
                {'kind': 'action', 'title': config.T(32125) or 'Sync now',
                 'icon': 'account', 'action': 'sync', 'plot': ''},
                {'kind': 'action', 'title': config.T(32513) or 'Blocked artists',
                 'icon': 'settings', 'action': 'blocked'},
                {'kind': 'action', 'title': config.T(32126) or 'Disconnect',
                 'icon': 'account', 'action': 'disconnect'},
            ]
        else:
            actions = [
                {'kind': 'action',
                 'title': config.T(32128) or 'Connect YouTube account',
                 'icon': 'account', 'action': 'connect',
                 'plot': config.T(32195) or ''},
            ]
        self.rows = [Row(self.title, actions)]
        return self


class BlockedArtistsScreen(Screen):
    def __init__(self):
        super().__init__(config.T(32513) or 'Blocked artists')

    def open(self):
        items = []
        for entry in store.get_blocked_names().values():
            label = entry.get('label') or ''
            kind = entry.get('kind') or store.KIND_CHANNEL
            marker = config.T(32518 if kind == store.KIND_ARTIST else 32519)
            items.append({
                'kind': 'action',
                'title': label,
                'icon': 'settings',
                'plot': marker or '',
                'action': 'unblock_artist',
                'payload': {'name': label, 'label': label, 'kind': kind},
            })
        if items:
            self.rows = [Row(self.title, items)]
        else:
            self.rows = []
            self.message = config.T(32506) or 'Nothing blocked yet'
        return self


class VideoListScreen(Screen):
    REST_PAGES = 10

    def __init__(self, title):
        super().__init__(title)
        self._seen = set()
        self._lock = threading.Condition()
        self._gen = 0
        self._done = threading.Event()
        self._done.set()
        self._worker_gen = None

    def fetch(self, page=1):
        return []

    def open(self):
        with self._lock:
            self._gen += 1
            gen = self._gen
            self._seen = set()
            self._done.clear()
            self._worker_gen = None
        try:
            entries = self.fetch(1)
        except Exception as exc:
            config.log('TV UI {} failed: {}'.format(self.title, exc))
            entries = []
        items = _adapt_items(entries)
        self._seen.update(_item_key(item) for item in items)
        self.rows = grid_rows(self.title, items)
        if not self.rows:
            self.message = config.T(32545) or 'No videos found'
        return self

    def load_rest(self):
        with self._lock:
            gen = self._gen
            if self._worker_gen == gen:
                return
            self._worker_gen = gen
        try:
            entries = self.fetch(self.REST_PAGES)
            fresh = []
            with self._lock:
                if gen != self._gen:
                    return
                for item in _adapt_items(entries):
                    key = _item_key(item)
                    if key in self._seen:
                        continue
                    self._seen.add(key)
                    fresh.append(item)
                if fresh:
                    self.rows.extend(grid_rows('', fresh))
                    self._lock.notify_all()
        except Exception as exc:
            config.log('TV UI {} rest failed: {}'.format(self.title, exc))
        finally:
            with self._lock:
                if gen == self._gen:
                    self._done.set()
                    self._lock.notify_all()
                if self._worker_gen == gen:
                    self._worker_gen = None

    def can_grow(self):
        return not self._done.is_set()

    def ensure(self, index):
        deadline = time.time() + 3.0
        with self._lock:
            while len(self.rows) <= index and not self._done.is_set():
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._lock.wait(remaining)


class TrendingScreen(VideoListScreen):
    def __init__(self):
        super().__init__(config.T(32101) or 'Trending')

    def fetch(self, page=1):
        query = localization.trending_query(constants.trending_category())
        # Same amount as the prefetch, so the warmed cache key is reused.
        return yt.trending_videos(
            query,
            limit=lists.rows_to_fetch(page * constants.results_per_page()))


class RandomMusicScreen(VideoListScreen):
    def __init__(self):
        super().__init__(config.T(32102) or 'Random music')

    def fetch(self, page=1):
        entries = list(yt.trending_videos(
            localization.category_query('music'),
            limit=max(lists.rows_to_fetch(
                          page * constants.results_per_page()),
                      _RANDOM_MUSIC_FLOOR)))
        random.SystemRandom().shuffle(entries)
        return entries[:max(40, page * constants.results_per_page())]


class TrailersScreen(VideoListScreen):
    def __init__(self):
        super().__init__(config.T(32104) or 'Trailers')

    def fetch(self, page=1):
        return yt.trailer_videos(
            localization.trailer_query(),
            limit=lists.rows_to_fetch(page * constants.results_per_page()))


class ChartsScreen(Screen):
    def __init__(self):
        super().__init__(config.T(32105) or 'Charts')

    def open(self):
        from concurrent.futures import ThreadPoolExecutor
        rows = []
        # Sections, artists and each chart are independent requests.
        with ThreadPoolExecutor(max_workers=2) as pool:
            artist_job = pool.submit(yt.chart_artists)
            section_job = pool.submit(yt.chart_sections)
            try:
                artists = _adapt_items([
                    dict(entry, kind='channel',
                         count=entry.get('subs') or '',
                         channel_id=_channel_id(entry.get('url')))
                    for entry in artist_job.result()])
            except Exception as exc:
                config.log('TV UI chart artists failed: {}'.format(exc))
                artists = []
            try:
                sections = list(section_job.result())[:3]
            except Exception as exc:
                config.log('TV UI chart sections failed: {}'.format(exc))
                sections = []
        if artists:
            rows.append(Row(config.T(32120) or 'Top Artists', artists,
                            avatars=True))

        jobs = []
        for section in sections:
            playlist_id = str(section.get('playlist_id') or '')
            if not playlist_id:
                continue
            title = (lists.clean_title(section.get('title') or '')
                     or section.get('title') or config.T(32105) or 'Charts')
            jobs.append((title, playlist_id))
        if jobs:
            with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
                pending = [(title, pool.submit(yt.chart_tracks, playlist_id,
                                               limit=50))
                           for title, playlist_id in jobs]
                for title, job in pending:
                    try:
                        entries = job.result()
                    except Exception as exc:
                        config.log('TV UI chart {} failed: {}'.format(title,
                                                                      exc))
                        continue
                    items = _adapt_items(entries)
                    if items:
                        rows.append(Row(title, items))
        self.rows = rows
        if not rows:
            self.message = config.T(32545) or 'No videos found'
        return self


class LocalPlaylistsScreen(Screen):
    def __init__(self):
        super().__init__(config.T(32110) or 'Local Playlists')

    def open(self):
        self.rows = []
        for entry, tracks in store.get_local_playlists_with_tracks():
            pid = str(entry.get('id') or '')
            title = entry.get('name') or config.T(32194) or 'Playlist'
            items = _adapt_items([dict(track, kind='video')
                                  for track in tracks])
            if not items:
                image = next((track.get('image') or
                              lists.thumbnail(track.get('video_id') or '')
                              for track in tracks if track.get('image') or
                              track.get('video_id')), '')
                items = [{
                    'kind': 'local_playlist',
                    'title': title,
                    'thumb': image or icon('playlists'),
                    'fanart': image,
                    'meta': '0 {}'.format(config.T(32117) or 'Videos'),
                    'plot': '{} • 0 {}'.format(
                        config.T(32194) or 'Playlist',
                        config.T(32117) or 'Videos'),
                    'target': {'type': 'local_playlist',
                               'playlist_id': pid},
                    'payload': dict(entry),
                }]
            self.rows.append(Row(title, items))
        self.rows.append(Row(self.title, [{
            'kind': 'action',
            'title': config.T(32134) or 'New playlist',
            'icon': 'playlists',
            'plot': config.T(32135) or '',
            'action': 'new_local_playlist',
        }]))
        return self


class LocalPlaylistScreen(Screen):
    def __init__(self, title, playlist_id):
        super().__init__(title)
        self.playlist_id = playlist_id

    def open(self):
        entries = store.get_local_playlist_tracks(self.playlist_id)
        items = _adapt_items([dict(entry, kind='video')
                              for entry in entries])
        self.rows = grid_rows(self.title, items)
        if not self.rows:
            self.message = config.T(32545) or 'No videos found'
        return self


class LibraryScreen(Screen):
    def __init__(self):
        super().__init__(config.T(32537) or 'Library')

    def open(self):
        rows = []
        connected = _connected()
        shelves = []
        if connected:
            try:
                shelves = ytv.first_shelves('library')
            except Exception as exc:
                config.log('TV UI library shelves failed: {}'.format(exc))

        playlists = [dict(entry, kind='playlist')
                     for entry in store.get_library('saved_playlists')
                     if entry.get('playlist_id') and
                     str(entry.get('playlist_id')).upper() != 'WL']
        yours_entries = _topic_items('FEmy_videos') if connected else []
        extra = (yours_entries + list(store.get_history() or []) +
                 list(store.get_watch_later() or []))
        playlists = _enrich_playlists(playlists, shelves, extra)
        playlist_items = _adapt_items(playlists)

        liked = watch = history = None
        for shelf in shelves:
            if shelf.get('untitled'):
                continue
            kind = _library_shelf_kind(shelf.get('title'))
            if kind == 'liked' and liked is None:
                liked = shelf
            elif kind == 'watch' and watch is None:
                watch = shelf
            elif kind == 'history' and history is None:
                history = shelf

        if liked:
            items = _adapt_items(liked.get('items') or [])
            if items:
                title = (lists.clean_title(liked.get('title') or '')
                         or 'Liked videos')
                rows.append(Row(title, items))

        watch_entries = (watch.get('items') if watch else
                         store.get_watch_later())
        items = _adapt_items(watch_entries or [], hide_watched=False)
        if items:
            title = (lists.clean_title((watch or {}).get('title') or '')
                     or config.T(32108) or 'Watch Later')
            rows.append(Row(title, items))

        if playlist_items:
            rows.append(Row(config.T(32554) or 'Playlists', playlist_items))

        if connected:
            yours = _adapt_items(yours_entries)
            if yours:
                rows.append(Row(config.T(32553) or 'Your videos', yours))

        local_history = _adapt_items(store.get_history(), hide_watched=False)
        if local_history:
            rows.append(Row(config.T(32552) or 'Local history',
                            local_history))

        remote_history = []
        if history:
            remote_history = _adapt_items(history.get('items') or [],
                                          hide_watched=False)
        elif connected:
            remote_history = _adapt_items(_topic_items('FEhistory'),
                                          hide_watched=False)
        if remote_history:
            rows.append(Row(config.T(32551) or 'YouTube history',
                            remote_history))

        rows.append(Row(config.T(32111) or 'Settings', [{
            'kind': 'action',
            'title': config.T(32555) or 'YouTube settings',
            'icon': 'settings',
            'plot': config.T(32555) or '',
            'action': 'account_page',
        }]))
        self.rows = rows
        if len(rows) == 1 and not connected:
            self.message = config.T(32177) or 'No YouTube account connected'
        return self


def screen_for_source(source, title=''):
    if source == 'subscriptions':
        return SubscriptionsScreen(title)
    return ShelfScreen(title, source or 'topic')


def _comments_order():
    try:
        value = str(config.file_setting('comments_sort', '0') or '0')
    except Exception:
        value = '0'
    return comments.NEWEST if value.strip() == '1' else comments.TOP


def replies_label(count):
    """'1 reply' or '5 replies', as the YouTube add-on says."""
    try:
        count = max(0, int(count or 0))
    except (TypeError, ValueError):
        count = 0
    if count == 1:
        return config.T(32657) or '1 reply'
    return (config.T(32656) or '%d replies') % count


def comment_details(comment):
    """'149 likes • 3 days ago (edited) • 5 replies', leaving out
    what a comment has not got, like the YouTube add-on."""
    likes = str(comment.get('likes') or '').strip()
    published = str(comment.get('published') or '').strip()
    try:
        replies = int(comment.get('replies') or 0)
    except (TypeError, ValueError):
        replies = 0
    sep = '[COLOR FF8C97AD] • [/COLOR]'
    parts = []
    if likes:
        parts.append('[COLOR FFFFD700]{}[/COLOR]'.format(
            (config.T(32655) or '%s likes') % likes))
    if published:
        parts.append('[COLOR FF7ED6FF]{}[/COLOR]'.format(published))
    if replies:
        parts.append('[COLOR FF00CED1]{}[/COLOR]'.format(
            replies_label(replies)))
    return sep.join(parts)


def _comment_item(comment, thumb=''):
    author = lists.clean_title(comment.get('author') or '')
    text = lists.clean_title(comment.get('text') or '', single_line=False)
    details = comment_details(comment)
    head = ' • '.join(part for part in (author, details) if part)
    return {
        'kind': 'comment',
        'title': author,
        'thumb': thumb,
        'meta': details,
        'meta_color': details,
        'plot': text,
        'comment_author': author,
        'comment_meta': details,
        'comment_head': head,
        'comment_text': text,
        'comment_thumb': comment.get('thumb') or '',
        'payload': dict(comment),
        'target': {},
    }


def _sort_item(order, active, thumb=''):
    label = ((config.T(32647) or 'Top comments') if order == 'top'
             else (config.T(32648) or 'Newest first'))
    return {
        'kind': 'sort',
        'title': '[COLOR {}]{}[/COLOR]'.format(
            'FF00CED1' if order == active else 'FF8C97AD', label),
        'thumb': thumb,
        'order': order,
        'target': {},
    }


class CommentsScreen(Screen):
    """A video's comments (or one comment's replies), four to a row, the
    next page loading near the end. A replies page starts with the comment
    replied to on a row of its own."""

    def __init__(self, title, video_id, thumb='', token=None, parent_id=''):
        super().__init__(title)
        self.video_id = video_id
        self.thumb = thumb
        self.order = _comments_order()
        self._root_token = token
        self.parent_id = parent_id
        self._token = None
        self._more = True

    @property
    def is_replies(self):
        return bool(self._root_token)

    def set_order(self, order):
        """Switch Top / Newest from the buttons, and keep it for next time."""
        self.order = (comments.NEWEST if order == comments.NEWEST
                      else comments.TOP)
        try:
            config.ADDON.setSetting(
                'comments_sort', '1' if self.order == comments.NEWEST else '0')
        except Exception:
            pass
        self.open()

    def refresh(self):
        """Coming back from a comment's replies keeps the loaded comments."""
        return self

    def _heading_item(self, found):
        if not self.is_replies or not found:
            return None
        if self.parent_id and found[0].get('id') != self.parent_id:
            return None
        parent = _comment_item(found.pop(0), self.thumb)
        parent['heading'] = True
        return parent

    def open(self):
        self.rows = []
        self.message = ''
        self._token = None
        self._more = True
        try:
            if self.is_replies:
                found, token = comments.comments_page(
                    self.video_id, token=self._root_token)
            else:
                found, token = comments.comments_page(
                    self.video_id, self.order)
        except Exception as exc:
            config.log('TV UI comments failed: {}'.format(exc))
            found, token = [], None
        self._token = token
        self._more = bool(token)
        heading = self._heading_item(found)
        items = [_comment_item(comment, self.thumb) for comment in found]
        if self.is_replies:
            rows = []
            if heading:
                rows.append(Row('', [heading]))
            if items:
                rows.extend(grid_rows('', items))
            self.rows = rows
            if not items and not heading:
                self.message = config.T(32659) or 'No replies'
            return self
        if items:
            first = Row('', [_sort_item('top', self.order, self.thumb),
                             _sort_item('newest', self.order, self.thumb)])
            self.rows = [first] + grid_rows(
                config.T(32644) or 'Comments', items)
        if not items:
            self.message = config.T(32645) or 'No comments'
        return self

    def can_grow(self):
        return self._more

    def ensure(self, index):
        if index + 2 < len(self.rows) or not self._more or not self._token:
            return
        try:
            found, token = comments.comments_page(
                self.video_id, token=self._token)
        except Exception as exc:
            config.log('TV UI comments failed: {}'.format(exc))
            self._more = False
            return
        self._token = token
        self._more = bool(token)
        if self.is_replies and self.parent_id:
            found = [comment for comment in found
                     if comment.get('id') != self.parent_id]
        items = [_comment_item(comment, self.thumb) for comment in found]
        if items:
            self.rows.extend(grid_rows('', items))


def thumb_video_id(entry):
    """The video id inside a thumbnail URL, '' when it has none."""
    return _thumb_video_id(entry)


def playlist_channels(playlist_id, video_id='', limit=8):
    """Channel names of a playlist's first videos, unique, in order.

    A mix tile carries no channel of its own; its videos do.
    """
    names = []
    try:
        entries = ytv.playlist_videos(playlist_id, limit=limit) or []
    except Exception as exc:
        config.log('TV UI playlist owner failed: {}'.format(exc))
        entries = []
    for entry in entries:
        name = _channel_name(entry)
        if name and name not in names:
            names.append(name)
    if not names:
        candidates = [video_id]
        candidates += [entry.get('video_id') for entry in entries]
        for candidate in candidates:
            if not candidate:
                continue
            try:
                known = store.get_yt_meta(candidate) or {}
                if not known.get('channel'):
                    known = ymeta.full_entry_meta(candidate) or {}
            except Exception:
                known = {}
            if known.get('channel'):
                names.append(str(known['channel']))
                break
    config.log('TV UI playlist owner {}: {}'.format(playlist_id, names),
               always=not names)
    return names


def screen_for_browse(browse_id, params='', title=''):
    browse_id = str(browse_id or '')
    if browse_id.startswith('SC'):
        return ShowScreen(title, browse_id, params)
    if browse_id.startswith('VL'):
        return PlaylistScreen(title, browse_id[2:])
    if browse_id.startswith('UC'):
        return ShelfScreen(title, 'topic', browse_id)
    if browse_id == 'FEsubscriptions':
        return SubscriptionsScreen(title)
    if browse_id == 'FElibrary':
        return LibraryScreen()
    if browse_id == 'FEmy_youtube':
        return AccountScreen()
    if browse_id == 'FEwhat_to_watch':
        return ShelfScreen(title, 'home', '')
    if browse_id.startswith('PL') or browse_id.startswith('RD'):
        return PlaylistScreen(title, browse_id)
    return ShelfScreen(title, 'topic', browse_id)


def _enabled(name):
    try:
        return config.menu_enabled(name)
    except Exception:
        return True


def now_playing_entry():
    return {
        'id': 'now_playing',
        'title': config.T(32654) or 'Now playing',
        'icon': icon('live'),
        'now_playing': True,
        'target': {'type': 'now_playing'},
    }


def rail_entries():
    entries = []

    def add(entry_id, title, icon_name, target):
        entries.append({
            'id': entry_id,
            'title': title,
            'icon': icon(icon_name),
            'target': target,
        })

    add('search', config.T(32100) or 'Search', 'search',
        {'type': 'search'})
    if _enabled('home'):
        add('home', config.T(32535) or 'Home', 'home',
            {'type': 'source', 'source': 'home'})
    if _enabled('shorts') and not config.get_bool('hide_shorts', False):
        add('shorts', config.T(32536) or 'Shorts', 'shorts',
            {'type': 'shorts'})
    if _enabled('feed'):
        add('feed', config.T(32534) or 'Subscriptions', 'subscriptions',
            {'type': 'source', 'source': 'subscriptions'})
    if _enabled('library'):
        add('library', config.T(32537) or 'Library', 'library',
            {'type': 'library'})
    add('local_playlists', config.T(32110) or 'Local Playlists',
        'playlists', {'type': 'local_playlists'})
    if _enabled('trending'):
        add('trending', config.T(32101) or 'Trending', 'topic',
            {'type': 'trending'})
    if _enabled('random_music'):
        add('random_music', config.T(32102) or 'Random music', 'random',
            {'type': 'random_music'})
    if _enabled('trailers'):
        add('trailers', config.T(32104) or 'Trailers', 'tv',
            {'type': 'trailers'})
    if _enabled('explore') and _enabled('music'):
        add('music', config.T(32540) or 'Music', 'music',
            {'type': 'browse', 'browse_id': 'FEtopics_music'})
    if _enabled('charts'):
        add('charts', config.T(32105) or 'Charts', 'charts',
            {'type': 'charts'})
    if _enabled('explore'):
        for key, label_id, icon_name, browse_id in TOPIC_ROWS:
            if key == 'music':
                continue
            if not _enabled(key):
                continue
            add(browse_id, config.T(label_id) or browse_id, icon_name,
                {'type': 'browse', 'browse_id': browse_id})
    add('settings', config.T(32111) or 'Settings', 'settings',
        {'type': 'settings'})
    return entries