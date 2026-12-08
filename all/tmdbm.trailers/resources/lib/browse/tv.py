"""YouTube TV pages: the guide, the shelves, the Shorts feed and their pages.

YouTube does not show one flat list here: Home, Subscriptions, Library and
every topic page are made of shelves (Recommended, Trending, Highlights,
Sports leagues, ...). They are kept as shelves and opened as folders, so the
add-on follows the TV app instead of flattening the page.

The pages are read with the TVHTML5 client, anonymously for topic pages and
with the account token for Home, Subscriptions and Library. Shelves that
YouTube personalizes (Home, Music, ...) therefore arrive personalized by
themselves when an account is connected; nothing is made up here.
"""
import re
import time
from urllib.parse import unquote

import config
import store
from account import youtube_sync as ys

from . import localization
from .constants import cache_duration, cache_function

_API = 'https://www.youtube.com/youtubei/v1/'
_GUIDE_URL = 'guide'
_BROWSE_URL = 'browse'
_SHORTS_PARAMS = 'CA8='
# A page holds only the first few shelves; YouTube keeps the rest behind a
# section continuation. Reading a batch of pages is what makes Music, Home and
# the topics show the same long list of categories as the TV app.
_SHELF_PAGES = 10
# Bumping this keeps shelf pages cached by the old layout out of the way.
_SHELF_PAGE_VERSION = 10


def _public_headers(version, visitor):
    headers = {'Referer': ys._TV_HOME_URL,
               'X-Youtube-Client-Name': ys._TV_CLIENT_NAME_ID,
               'X-Youtube-Client-Version': version}
    if visitor:
        headers['X-Goog-Visitor-Id'] = visitor
    return headers


def _post(endpoint, body, version, visitor):
    status, payload = ys._request(
        _API + endpoint + '?prettyPrint=false', json_body=body,
        headers=_public_headers(version, visitor))
    if status < 200 or status >= 300:
        raise ys.AccountError(
            'YouTube TV {0} returned HTTP {1}'.format(endpoint, status))
    return payload


def _context(browse_id='', params='', extra=None):
    return ys._browse_context(
        browse_id, params, extra,
        lang=localization.content_language(),
        country=localization.content_country())


def _hide_shorts():
    try:
        return bool(config.get_bool('hide_shorts', False))
    except Exception:
        return False


def _content_text(node):
    """Text of a node that may use simpleText, runs or the newer content."""
    if isinstance(node, dict):
        content = node.get('content')
        if isinstance(content, str) and content:
            return content
        return ys._text(node)
    return str(node or '')


def _thumbnail_sources(node):
    if not isinstance(node, dict):
        return []
    urls = []
    for source in node.get('sources') or []:
        url = (source or {}).get('url')
        if url:
            urls.append(url)
    return urls


def _best_image(node):
    """Largest URL from a thumbnails/sources image node."""
    if not isinstance(node, dict):
        return ''
    best_url = ''
    best_area = -1
    for source in list(node.get('thumbnails') or []) + list(
            node.get('sources') or []):
        if not isinstance(source, dict) or not source.get('url'):
            continue
        try:
            area = (int(source.get('width') or 0) *
                    int(source.get('height') or 0))
        except (TypeError, ValueError):
            area = 0
        if area >= best_area:
            best_area = area
            best_url = str(source['url'])
    return best_url


def _command_target(command):
    queue = [command]
    for _ in range(8):
        if not queue:
            break
        node = queue.pop(0)
        if not isinstance(node, dict):
            continue
        watch = node.get('watchEndpoint') or {}
        if watch.get('videoId'):
            return ('video', str(watch['videoId']),
                    str(watch.get('playlistId') or ''), '')
        reel = node.get('reelWatchEndpoint') or {}
        if reel.get('videoId'):
            return ('video', str(reel['videoId']), '',
                    unquote(str(reel.get('params') or '')))
        browse = node.get('browseEndpoint') or {}
        if browse.get('browseId'):
            return ('browse', str(browse['browseId']), '',
                    unquote(str(browse.get('params') or '')))
        search = node.get('searchEndpoint') or {}
        if search.get('query'):
            return ('search', str(search['query']), '',
                    unquote(str(search.get('params') or '')))
        for sub in ((node.get('commandExecutorCommand') or {})
                    .get('commands') or []):
            queue.append(sub)
        if isinstance(node.get('innertubeCommand'), dict):
            queue.append(node['innertubeCommand'])
    return None


def _tree_target(node):
    """First watch/browse endpoint anywhere inside a command tree."""
    for item in ys._walk(node):
        if not isinstance(item, dict):
            continue
        watch = item.get('watchEndpoint') or {}
        if watch.get('videoId'):
            return ('video', str(watch['videoId']),
                    str(watch.get('playlistId') or ''), '')
        reel = item.get('reelWatchEndpoint') or {}
        if reel.get('videoId'):
            return ('video', str(reel['videoId']), '',
                    unquote(str(reel.get('params') or '')))
        browse = item.get('browseEndpoint') or {}
        if browse.get('browseId'):
            return ('browse', str(browse['browseId']), '',
                    unquote(str(browse.get('params') or '')))
    return None


def _tile_target(tile):
    target = _command_target(tile.get('onSelectCommand')
                             or tile.get('onSelect') or {})
    if target and target[0] != 'search':
        return target
    # TV pages sometimes put only a purchase flow on select; the real video
    # (or the page behind the tile) is in the long-press menu.
    for key in ('onLongPressCommand', 'onLongPress'):
        found = _tree_target(tile.get(key) or {})
        if found:
            return found
    return target


def _lockup_target(lockup):
    tap = (((lockup.get('rendererContext') or {}).get('commandContext') or {})
           .get('onTap') or {})
    return _command_target(tap.get('innertubeCommand') or tap)


def _lockup_meta(lockup):
    meta = ((lockup.get('metadata') or {}).get('lockupMetadataViewModel') or {})
    title = _content_text(meta.get('title'))
    rows = (((meta.get('metadata') or {}).get('contentMetadataViewModel') or {})
            .get('metadataRows') or [])
    lines = []
    for row in rows:
        for part in (row or {}).get('metadataParts') or []:
            text = _content_text((part or {}).get('text'))
            if text:
                lines.append(text)
    return title, lines


def _lockup_image(lockup):
    image = lockup.get('contentImage') or {}
    sources = _thumbnail_sources(
        ((image.get('thumbnailViewModel') or {}).get('image') or {}))
    collection = ((image.get('collectionThumbnailViewModel') or {})
                  .get('primaryThumbnail') or {})
    sources += _thumbnail_sources(
        ((collection.get('thumbnailViewModel') or {}).get('image') or {}))
    return sources[-1] if sources else ''


def _lockup_duration(lockup):
    video = ((lockup.get('contentImage') or {}).get('thumbnailViewModel') or {})
    for overlay in video.get('overlays') or []:
        bottom = (overlay or {}).get('thumbnailBottomOverlayViewModel') or {}
        for badge in bottom.get('badges') or []:
            text = ((badge or {}).get('thumbnailBadgeViewModel') or {}).get('text') or ''
            if ':' in text:
                return ys._duration(text)
    return 0


def _tile_duration(tile):
    header = tile.get('header', {}).get('tileHeaderRenderer', {})
    for overlay in header.get('thumbnailOverlays') or []:
        status = (overlay or {}).get('thumbnailOverlayTimeStatusRenderer') or {}
        if ':' in _content_text(status.get('text')):
            return ys._duration(_content_text(status.get('text')))
    return 0


def _metadata_lines(meta):
    lines = []
    for line in meta.get('lines') or []:
        parts = []
        for item in ((line or {}).get('lineRenderer') or {}).get('items') or []:
            text = _content_text(((item or {}).get('lineItemRenderer') or {})
                                 .get('text'))
            if text:
                parts.append(text)
        if parts:
            lines.append(' • '.join(parts))
    return lines


def _looks_like_plot(text):
    text = str(text or '').strip()
    if len(text) < 40:
        return False
    if re.match(r'(?i)^\s*S\d+\s*E\d+', text):
        return False
    low = text.casefold()
    if any(word in low for word in ('cumpără', 'cumpara', 'pay to watch',
                                    'subtitr', 'subtitles')):
        return False
    return not re.search(
        r'(?i)(\bviews?\b|vizion|watching|subscribers?|abona[tț]i|'
        r'urm[aă]ritor|acum\s+\d+|\b\d+\s+(s[aă]pt|zile|ore|minute|ani|luni))',
        text)


def _plot_from_lines(lines):
    for line in lines or []:
        if _looks_like_plot(line):
            return line
    return ''


def _tile_snippet(tile, lines=None):
    meta = tile.get('metadata', {}).get('tileMetadataRenderer', {})
    return _plot_from_lines(lines if lines is not None
                            else _metadata_lines(meta))


_VIEWS_RE = re.compile(r'(?i)(\bviews?\b|vizion|watching|subscribers?|'
                       r'abona[tț]i)')
_DATE_RE = re.compile(
    r'(?i)(\bago\b|\bacum\b|\bs[aă]pt\w*|\bzile\b|\bore\b|\bminute\b|'
    r'\bani\b|\bluni\b|\bweek\w*|\bday\w*|\bhour\w*|\bmonth\w*|\byear\w*|'
    r'\bstreamed\b|\btransmis\b)')


def _meta_fields(lines):
    """Channel, views and date from metadata lines, each part by its content.

    The lines' order changes between YouTube layouts: a channel's own videos
    repeat the channel name where another one shows the view count, so the
    position says nothing about what a line holds.
    """
    channel = ''
    views = ''
    vdate = ''
    for line in lines or []:
        for part in re.split(r'\s*[\u2022\u00b7]\s*', str(line)):
            part = part.strip()
            if not part:
                continue
            low = part.casefold()
            if _VIEWS_RE.search(low):
                views = views or part
            elif _DATE_RE.search(low):
                vdate = vdate or part
            elif not channel:
                channel = part
    return channel, views, vdate


def _tile_stats(lines):
    """Channel, views and date from a tile's metadata lines."""
    return _meta_fields(lines)


def _title_is_id(value, entry=None):
    """True when a label is really an id copied into the title field."""
    text = str(value or '')
    if not text:
        return False
    entry = entry or {}
    for key in ('video_id', 'playlist_id', 'content_id',
                'youtube_subscription_id'):
        if text == str(entry.get(key) or ''):
            return True
    url = str(entry.get('url') or '')
    if url and text == url.rstrip('/').rsplit('/', 1)[-1]:
        return True
    return bool(
        re.fullmatch(r'UC[A-Za-z0-9_-]{22}', text)
        or re.fullmatch(r'SC[A-Za-z0-9_-]{20,}', text)
        or re.fullmatch(r'(?:PL|RD|OL|UU|FL|LL)[A-Za-z0-9_-]{10,}', text))


_PAID_WORDS = ('pay to watch', 'plătește pentru a viziona',
               'plateste pentru a viziona', 'buy', 'cumpără', 'cumpara',
               'rent', 'închiriază', 'inchiriaza')

_AD_CHANNELS = frozenset(('\u2022', '\u00b7', '•', '·'))


def _is_ad(entry):
    """YouTube's promoted clips carry a bullet instead of a channel name."""
    return str(entry.get('channel') or '').strip() in _AD_CHANNELS


def _is_paid(node):
    """True when YouTube marks the item as buy/rent only."""
    for item in ys._walk(node):
        if not isinstance(item, dict):
            continue
        if 'ypcOffersEndpoint' in item:
            return True
        badge = item.get('metadataBadgeRenderer') or {}
        label = (_content_text(badge.get('label')) or '').casefold()
        if any(word in label for word in _PAID_WORDS):
            return True
        badge = item.get('badgeViewModel') or {}
        label = str(badge.get('badgeText') or '').casefold()
        if any(word in label for word in _PAID_WORDS):
            return True
    return False


def _episode_title(lines):
    for line in lines or []:
        found = re.search(r'(?i)\bS\d+\s*E\d+\s*[•:|-]\s*(.+)', line)
        if found:
            return found.group(1).strip()
    return ''


def _lockup_snippet(lockup, lines):
    meta = ((lockup.get('metadata') or {}).get('lockupMetadataViewModel') or {})
    for key in ('description', 'summary'):
        text = _content_text(meta.get(key))
        if text:
            return text
    return _plot_from_lines(lines)


def _lockup_entries(payload):
    """Videos, playlists, channels and show/movie pages sent as lockups."""
    videos, playlists, channels, tiles = [], [], [], []
    seen_videos, seen_playlists, seen_channels, seen_tiles = set(), set(), set(), set()
    for node in ys._walk(payload):
        lockup = node.get('lockupViewModel') if isinstance(node, dict) else None
        if not isinstance(lockup, dict):
            continue
        target = _lockup_target(lockup)
        content_type = str(lockup.get('contentType') or '').upper()
        content_id = str(lockup.get('contentId') or '')
        title, lines = _lockup_meta(lockup)
        image = _lockup_image(lockup)
        kind, value, playlist_id, params = target or ('', '', '', '')
        is_show = content_id.startswith('SC') or value.startswith('SC')
        paid = _is_paid(lockup)
        is_short = ('SHORT' in content_type
                    or any('shorts' in line.casefold() for line in lines))
        is_live = ('LIVE' in content_type
                   or any('watching' in line.casefold() for line in lines))
        if 'SHOW' in content_type:
            browse_id = value if value.startswith(('SC', 'VL')) else ''
            if not browse_id and content_id.startswith('SC'):
                browse_id = content_id
            key = 'b:' + browse_id
            if browse_id and title and key not in seen_tiles:
                seen_tiles.add(key)
                tiles.append({
                    'kind': 'show',
                    'title': title,
                    'image': image,
                    'browse_id': browse_id,
                    'browse_params': params,
                    'content_id': content_id,
                    'is_paid': paid,
                })
            continue
        if 'EPISODE' in content_type:
            video_id = value if kind == 'video' else ''
            if not video_id and content_id and not content_id.startswith(
                    ('SC', 'UC', 'PL', 'OL', 'RD', 'UU', 'FL', 'LL')):
                video_id = content_id
            label = _episode_title(lines) or title
            if not video_id or not label or video_id in seen_videos:
                continue
            if _title_is_id(label, {'video_id': video_id}):
                continue
            seen_videos.add(video_id)
            channel, views, vdate = _meta_fields(lines)
            videos.append({
                'kind': 'video',
                'video_id': video_id,
                'playlist_id': playlist_id,
                'title': label,
                'image': image,
                'duration': _lockup_duration(lockup),
                'is_live': is_live,
                'is_shorts': is_short,
                'is_paid': paid,
                'channel': channel,
                'channel_id': '',
                'views': views,
                'vdate': vdate,
                'snippet': _lockup_snippet(lockup, lines),
            })
            continue
        if ('PLAYLIST' in content_type or 'PODCAST' in content_type
                or 'ALBUM' in content_type
                or (kind == 'browse' and value.startswith('VL'))):
            playlist = playlist_id or (value[2:] if value.startswith('VL') else '')
            if not playlist and content_id.startswith(
                    ('PL', 'OL', 'RD', 'UU', 'FL', 'LL')):
                playlist = content_id
            if playlist and playlist not in seen_playlists:
                seen_playlists.add(playlist)
                playlists.append({
                    'kind': 'playlist',
                    'playlist_id': playlist,
                    'title': title or playlist,
                    'image': image,
                    'count': lines[1] if len(lines) > 1 else '',
                    'channel': lines[0] if lines else '',
                })
            continue
        if 'CHANNEL' in content_type or (kind == 'browse'
                                         and value.startswith('UC')):
            channel_id = value if value.startswith('UC') else (
                content_id if content_id.startswith('UC') else '')
            if not title or not channel_id:
                continue
            if channel_id not in seen_channels:
                seen_channels.add(channel_id)
                channels.append({
                    'kind': 'channel',
                    'title': title,
                    'url': 'https://www.youtube.com/channel/' + channel_id,
                    'image': image,
                    'youtube_subscription_id': channel_id,
                })
            continue
        if is_show:
            browse_id = value if value.startswith('SC') else content_id
            key = 'b:' + browse_id
            if browse_id and title and key not in seen_tiles:
                seen_tiles.add(key)
                tiles.append({
                    'kind': 'tile',
                    'title': title,
                    'image': image,
                    'browse_id': browse_id,
                    'browse_params': params,
                    'content_id': content_id,
                    'is_paid': paid,
                })
            continue
        if kind == 'browse':
            key = 'b:' + value
            if value and title and key not in seen_tiles:
                seen_tiles.add(key)
                tiles.append({
                    'kind': 'tile',
                    'title': title,
                    'image': image,
                    'browse_id': value,
                    'browse_params': params,
                    'content_id': content_id,
                    'is_paid': paid,
                })
            continue
        video_id = value if kind == 'video' else ''
        if not video_id and content_id and not content_id.startswith(
                ('SC', 'UC', 'PL', 'OL', 'RD', 'UU', 'FL', 'LL')):
            video_id = content_id
        if not video_id or video_id in seen_videos:
            continue
        if not title or _title_is_id(title, {'video_id': video_id,
                                            'content_id': content_id}):
            continue
        seen_videos.add(video_id)
        channel, views, vdate = _meta_fields(lines)
        videos.append({
            'kind': 'video',
            'video_id': video_id,
            'playlist_id': playlist_id,
            'title': title,
            'image': image,
            'duration': _lockup_duration(lockup),
            'is_live': is_live,
            'is_shorts': is_short,
            'is_paid': paid,
            'channel': channel,
            'channel_id': '',
            'views': views,
            'vdate': vdate,
            'snippet': _lockup_snippet(lockup, lines),
        })
    return videos, playlists, channels, tiles


def _tile_title(tile):
    meta = tile.get('metadata', {}).get('tileMetadataRenderer', {})
    title = _content_text(meta.get('title'))
    if not title:
        header = tile.get('header', {}).get('tileHeaderRenderer', {})
        for overlay in header.get('thumbnailOverlays') or []:
            title = _content_text((overlay.get('tileMetadataRenderer') or {})
                                  .get('title'))
            if title:
                break
    if not title:
        menu = (tile.get('onLongPressCommand') or {}).get(
            'showMenuCommand', {})
        title = _content_text(menu.get('title'))
    return title.strip()


def _tile_entries(payload):
    """Videos, playlists, channels and page tiles sent as tileRenderer."""
    entries = []
    seen = set()
    for node in ys._walk(payload):
        tile = node.get('tileRenderer') if isinstance(node, dict) else None
        if not isinstance(tile, dict):
            continue
        target = _tile_target(tile)
        title = _tile_title(tile)
        if not title:
            continue
        kind, value, playlist_id, params = target or ('', '', '', '')
        header = tile.get('header', {}).get('tileHeaderRenderer', {})
        image = ys._thumbnail(header)
        content_id = str(tile.get('contentId') or '')
        content_type = str(tile.get('contentType') or '').upper()
        meta = tile.get('metadata', {}).get('tileMetadataRenderer', {})
        lines = _metadata_lines(meta)
        paid = _is_paid(tile)
        is_reel = any('reelWatchEndpoint' in item
                      for item in ys._walk(tile) if isinstance(item, dict))
        is_playlist = any(word in content_type for word in
                          ('PLAYLIST', 'PODCAST', 'ALBUM'))
        if is_playlist:
            playlist = playlist_id or (
                value[2:] if value.startswith('VL') else value)
            if not playlist and content_id.startswith(
                    ('PL', 'OL', 'RD', 'UU', 'FL', 'LL')):
                playlist = content_id
            if playlist and playlist.startswith('VL'):
                playlist = playlist[2:]
            if playlist:
                key = 'p:' + playlist
                if key not in seen:
                    seen.add(key)
                    entries.append({
                        'kind': 'playlist',
                        'playlist_id': playlist,
                        'title': title,
                        'image': image,
                        'count': '',
                        'channel': '',
                    })
            continue
        if kind == 'video':
            if content_id.startswith('SC'):
                # A show's channel tile can carry a play command for its
                # latest episode; it is still a show page, not that video.
                key = 'b:' + content_id
                if key not in seen:
                    seen.add(key)
                    entries.append({
                        'kind': 'tile',
                        'title': title,
                        'image': image,
                        'browse_id': content_id,
                        'browse_params': params,
                        'content_id': content_id,
                    })
                continue
            key = 'v:' + value
            if key in seen:
                continue
            seen.add(key)
            channel, views, vdate = _tile_stats(lines)
            entries.append({
                'kind': 'video',
                'video_id': value,
                'playlist_id': playlist_id,
                'title': title,
                'image': image,
                'duration': _tile_duration(tile),
                'is_live': False,
                'is_shorts': is_reel,
                'is_paid': paid,
                'channel': channel,
                'channel_id': '',
                'views': views,
                'vdate': vdate,
                'snippet': _tile_snippet(tile, lines),
            })
        elif kind == 'browse' and value.startswith('VL'):
            playlist = value[2:]
            key = 'p:' + playlist
            if key in seen:
                continue
            seen.add(key)
            entries.append({
                'kind': 'playlist',
                'playlist_id': playlist,
                'title': title,
                'image': image,
                'count': '',
                'channel': '',
            })
        elif kind == 'browse' and value.startswith('UC'):
            key = 'c:' + value
            if key in seen:
                continue
            seen.add(key)
            entries.append({
                'kind': 'channel',
                'title': title,
                'url': 'https://www.youtube.com/channel/' + value,
                'image': image,
            })
        elif kind == 'browse':
            key = 'b:' + value
            if key in seen:
                continue
            seen.add(key)
            entries.append({
                'kind': 'tile',
                'title': title,
                'image': image,
                'browse_id': value,
                'browse_params': params,
                'content_id': content_id,
            })
        elif kind == 'search':
            key = 's:' + value
            if key in seen:
                continue
            seen.add(key)
            entries.append({
                'kind': 'tile',
                'title': title,
                'image': image,
                'query': value,
                'content_id': content_id,
            })
        elif content_id:
            # A tile with no command still names the thing it shows.
            if content_id.startswith(('SC', 'FE')):
                key = 'b:' + content_id
                if key in seen:
                    continue
                seen.add(key)
                entries.append({
                    'kind': 'tile',
                    'title': title,
                    'image': image,
                    'browse_id': content_id,
                    'browse_params': params,
                    'content_id': content_id,
                })
            elif content_id.startswith(('PL', 'OL', 'RD', 'UU', 'FL', 'LL')):
                key = 'p:' + content_id
                if key in seen:
                    continue
                seen.add(key)
                entries.append({
                    'kind': 'playlist',
                    'playlist_id': content_id,
                    'title': title,
                    'image': image,
                    'count': '',
                    'channel': '',
                })
            elif content_id.startswith('UC'):
                key = 'c:' + content_id
                if key in seen:
                    continue
                seen.add(key)
                _channel, channel_views, _date = _tile_stats(lines)
                entries.append({
                    'kind': 'channel',
                    'title': title,
                    'url': 'https://www.youtube.com/channel/' + content_id,
                    'image': image,
                    'views': channel_views,
                    'subs': lines[0] if lines else '',
                })
            elif len(content_id) == 11 and not _title_is_id(
                    title, {'content_id': content_id}):
                key = 'v:' + content_id
                if key in seen:
                    continue
                seen.add(key)
                entries.append({
                    'kind': 'video',
                    'video_id': content_id,
                    'playlist_id': playlist_id,
                    'title': title,
                    'image': image,
                    'duration': _tile_duration(tile),
                    'is_live': False,
                    'is_shorts': is_reel,
                    'is_paid': paid,
                    'channel': '',
                    'channel_id': '',
                    'views': '',
                    'vdate': '',
                    'snippet': _tile_snippet(tile, lines),
                })
    return entries


def _entry_key(entry):
    kind = entry.get('kind')
    if kind == 'video' and entry.get('video_id'):
        return 'v:' + str(entry['video_id'])
    if kind == 'playlist' and entry.get('playlist_id'):
        return 'p:' + str(entry['playlist_id'])
    if kind == 'channel' and entry.get('url'):
        return 'c:' + str(entry['url'])
    if kind in ('tile', 'show'):
        return 'b:' + str(entry.get('browse_id') or entry.get('content_id')
                            or entry.get('title') or '')
    return 'k:' + str(entry.get('title') or '')


def _merge_entries(entries):
    """One row per video/playlist/channel/page, with empty fields filled in."""
    out = []
    known = {}
    for entry in entries:
        key = _entry_key(entry)
        existing = known.get(key)
        if existing is None:
            row = dict(entry)
            out.append(row)
            known[key] = row
            continue
        for field, value in entry.items():
            if not value:
                continue
            current = existing.get(field)
            if not current:
                existing[field] = value
            elif field == 'title' and _title_is_id(current, existing) \
                    and not _title_is_id(value, entry):
                existing[field] = value
            elif field == 'snippet' and len(str(value)) > len(str(current)):
                existing[field] = value
    return out


_CHANNEL_KEYS = ('gridChannelRenderer', 'pivotChannelRenderer',
                 'compactChannelRenderer', 'channelRenderer')


def _channel_cards(payload):
    """Channel cards only, not the channel links owned by videos and shows."""
    out = []
    seen = set()
    for node in ys._walk(payload):
        if not isinstance(node, dict):
            continue
        for key in _CHANNEL_KEYS:
            renderer = node.get(key)
            if not isinstance(renderer, dict):
                continue
            channel_id = str(renderer.get('channelId') or '')
            if not channel_id.startswith('UC'):
                browse = (renderer.get('navigationEndpoint') or {}).get(
                    'browseEndpoint') or {}
                channel_id = str(browse.get('browseId') or '')
            if not channel_id.startswith('UC') or channel_id in seen:
                continue
            title = (ys._text(renderer.get('title'))
                     or ys._text(renderer.get('formattedTitle'))
                     or ys._text(renderer.get('displayName'))
                     or channel_id)
            if not title or _title_is_id(title, {'url': (
                    'https://www.youtube.com/channel/' + channel_id)}):
                continue
            seen.add(channel_id)
            out.append({
                'kind': 'channel',
                'title': title,
                'url': 'https://www.youtube.com/channel/' + channel_id,
                'image': ys._thumbnail(renderer),
                'youtube_subscription_id': channel_id,
            })
    return out


def _entries(payload):
    """The rows of a shelf or page: videos, playlists, channels and tiles."""
    videos = []
    for raw in ys._videos(payload) or []:
        video_id = raw.get('video_id')
        if not video_id:
            continue
        title = str(raw.get('title') or '')
        # A tile whose title could not be read falls back to its id. The
        # tileRenderer pass below reads the long-press title instead.
        if not title or _title_is_id(title, raw):
            continue
        entry = dict(raw)
        entry['kind'] = 'video'
        entry['snippet'] = (raw.get('snippet') or raw.get('description')
                            or '')
        videos.append(entry)
    lockup_videos, lockup_playlists, lockup_channels, lockup_tiles = \
        _lockup_entries(payload)
    videos += lockup_videos
    playlists = []
    for raw in ys._playlists(payload) or []:
        if raw.get('playlist_id'):
            entry = dict(raw)
            entry['kind'] = 'playlist'
            playlists.append(entry)
    playlists += lockup_playlists
    channels = []
    for raw in _channel_cards(payload):
        entry = dict(raw)
        entry['kind'] = 'channel'
        channels.append(entry)
    channels += lockup_channels
    rows = _merge_entries(videos + playlists + channels + lockup_tiles
                          + _tile_entries(payload))
    if _hide_shorts():
        rows = [entry for entry in rows if not entry.get('is_shorts')]
    rows = [entry for entry in rows if not _is_ad(entry)]
    return rows


def _shelf_title(shelf):
    header = shelf.get('headerRenderer') or {}
    header = header.get('shelfHeaderRenderer') or header
    title = _content_text(shelf.get('title'))
    if not title:
        title = _content_text(header.get('title'))
    if not title:
        avatar = header.get('avatarLockup') or {}
        renderer = (avatar.get('avatarLockupRenderer')
                    or header.get('avatarLockupRenderer') or {})
        title = _content_text(renderer.get('title'))
    return title.strip()


def _continuation(node):
    for item in ys._walk(node):
        if not isinstance(item, dict):
            continue
        continuations = item.get('continuations')
        if isinstance(continuations, list):
            for entry in continuations:
                data = (entry or {}).get('nextContinuationData') or {}
                if data.get('continuation'):
                    return data['continuation']
        renderer = item.get('continuationItemRenderer')
        if isinstance(renderer, dict):
            command = ((renderer.get('continuationEndpoint') or {})
                       .get('continuationCommand') or {})
            if command.get('token'):
                return command['token']
    return ''


def _token_from(continuations):
    for entry in continuations or []:
        if not isinstance(entry, dict):
            continue
        for key in ('nextContinuationData', 'reloadContinuationData'):
            token = (entry.get(key) or {}).get('continuation')
            if token:
                return token
    return ''


_SECTION_SKIP = frozenset((
    'shelfRenderer', 'reelShelfRenderer', 'gridRenderer',
    'horizontalListRenderer', 'lockupViewModel', 'videoRenderer',
    'playlistRenderer', 'channelRenderer', 'reelItemRenderer',
))


def _page_continuation(payload):
    """The token for the next page of shelves, never a shelf's item token."""
    section = ((payload.get('continuationContents') or {})
               .get('sectionListContinuation'))
    if isinstance(section, dict):
        token = _token_from(section.get('continuations'))
        if token:
            return token

    def search(node):
        if isinstance(node, dict):
            token = _token_from(node.get('continuations'))
            if token:
                return token
            renderer = node.get('continuationItemRenderer')
            if isinstance(renderer, dict):
                token = ((renderer.get('continuationEndpoint') or {})
                         .get('continuationCommand') or {}).get('token')
                if token:
                    return token
            for key, value in node.items():
                if key in _SECTION_SKIP:
                    continue
                found = search(value)
                if found:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = search(value)
                if found:
                    return found
        return ''

    return search(payload)


def _shelf_entries(shelf):
    return _entries(shelf)


def _channels_shelf(payload, existing):
    channels = []
    for raw in ys._channels(payload) or []:
        url = raw.get('url')
        if not url or url in existing:
            continue
        existing.add(url)
        entry = dict(raw)
        entry['kind'] = 'channel'
        channels.append(entry)
    if not channels:
        return None
    return {
        'title': config.T(32547) or 'Channels',
        'items': channels,
        'continuation': '',
        'image': next((entry.get('image') for entry in channels
                       if entry.get('image')), ''),
        'untitled': False,
    }


def _parse_shelves(payload, include_channels=False):
    shelves = []
    seen_titles = set()
    untitled = 0
    channel_urls = set()
    for node in ys._walk(payload):
        shelf = node.get('shelfRenderer') if isinstance(node, dict) else None
        if not isinstance(shelf, dict):
            continue
        items = _shelf_entries(shelf)
        if not items:
            continue
        title = _shelf_title(shelf)
        if _hide_shorts() and 'short' in title.casefold():
            continue
        channel_urls.update(entry.get('url') for entry in items
                            if entry.get('kind') == 'channel')
        label = title
        if title:
            key = title.casefold()
            if key in seen_titles:
                continue
            seen_titles.add(key)
        else:
            untitled += 1
            label = config.T(32549) or 'Featured'
            if untitled > 1:
                label = '{0} {1}'.format(label, untitled)
        shelves.append({
            'title': label,
            'items': items,
            'continuation': _continuation(shelf),
            'image': next((entry.get('image') for entry in items
                           if entry.get('image')), ''),
            'untitled': not title,
        })
    has_videos = any(entry.get('kind') == 'video'
                     for shelf in shelves for entry in shelf.get('items') or [])
    if include_channels and not has_videos:
        videos = [entry for entry in _entries(payload)
                  if entry.get('kind') == 'video']
        if videos:
            shelves.append({
                'title': config.T(32548) or 'Latest',
                'items': videos,
                'continuation': _continuation(payload),
                'image': next((entry.get('image') for entry in videos
                               if entry.get('image')), ''),
                'untitled': False,
            })
    if include_channels:
        channels = _channels_shelf(payload, channel_urls)
        if channels:
            shelves.append(channels)
    if not shelves:
        items = _entries(payload)
        if items:
            shelves.append({
                'title': '',
                'items': items,
                'continuation': _continuation(payload),
                'image': next((entry.get('image') for entry in items
                               if entry.get('image')), ''),
                'untitled': True,
            })
    return shelves


def _reload_token(node):
    for item in ys._walk(node):
        if not isinstance(item, dict):
            continue
        command = item.get('loadReloadContinuationCommand') or {}
        if command.get('continuation'):
            return str(command['continuation'])
        command = item.get('continuationCommand') or {}
        if command.get('token'):
            return str(command['token'])
    return ''


def _show_parts(payload):
    """Seasons and episodes from a show page's twoColumnRenderer."""
    two = None
    for node in ys._walk(payload):
        if isinstance(node, dict) and 'twoColumnRenderer' in node:
            two = node['twoColumnRenderer']
            break
    if not isinstance(two, dict):
        return None
    left = two.get('leftColumn') or {}
    meta = (left.get('entityMetadataRenderer')
            or left.get('playlistHeaderRenderer') or {})
    title = _content_text(meta.get('title'))
    description = _content_text(meta.get('description'))
    lines = []
    for byline in meta.get('bylines') or []:
        text = _content_text(byline)
        if text:
            lines.append(text)
    if not description:
        description = _plot_from_lines(lines)
    seasons = []
    for button in meta.get('buttons') or []:
        renderer = (button.get('compactLinkRenderer')
                    or button.get('buttonRenderer') or {})
        label = _content_text(renderer.get('title')
                              or renderer.get('text'))
        token = _reload_token(button)
        if not label or not token:
            continue
        if not re.search(r'(?i)(season|sezon|saison|temporada|staffel)',
                         label):
            continue
        seasons.append({'title': label, 'token': token})
    right = two.get('rightColumn') or {}
    all_episodes = []
    token = ''
    vlist = right.get('playlistVideoListRenderer') or {}
    if isinstance(vlist, dict) and vlist:
        all_episodes = [entry for entry in _entries(vlist)
                        if entry.get('kind') == 'video']
        token = _continuation(vlist)
    paid = sum(1 for entry in all_episodes if entry.get('is_paid'))
    episodes = [entry for entry in all_episodes if not entry.get('is_paid')]
    image = ys._thumbnail(meta)
    if not image:
        image = next((entry.get('image') for entry in all_episodes
                      if entry.get('image')), '')
    if not description:
        description = next((entry.get('snippet') for entry in episodes
                            if entry.get('snippet')), '')
    if not description:
        description = next((entry.get('snippet') for entry in all_episodes
                            if entry.get('snippet')), '')
    return {'title': title, 'description': description,
            'seasons': seasons, 'episodes': episodes, 'token': token,
            'image': image, 'paid': paid}


def _header_page_target(payload):
    """The page a show header's button opens (Episodes / buy seasons)."""
    fallback = ('', '')
    for node in ys._walk(payload):
        if not isinstance(node, dict):
            continue
        header = node.get('channelHeaderRenderer')
        if not isinstance(header, dict):
            continue
        for button in header.get('buttons') or []:
            renderer = (button.get('buttonRenderer')
                        or button.get('compactLinkRenderer') or {})
            endpoint = (renderer.get('navigationEndpoint')
                        or renderer.get('serviceEndpoint') or {})
            browse = endpoint.get('browseEndpoint') or {}
            target_id = str(browse.get('browseId') or '')
            params = unquote(str(browse.get('params') or ''))
            if target_id.startswith('SC'):
                return target_id, params
            if target_id.startswith('VL') and not fallback[0]:
                fallback = (target_id, params)
    return fallback


@cache_function(cache_duration(30), stale=True)
def _show_page(browse_id, params, account_key, locale, version):
    payload = _fetch_page('topic', browse_id, params=params, auth=True)
    parts = _show_parts(payload)
    if not parts:
        target_id, target_params = _header_page_target(payload)
        if target_id and (target_id, target_params) != (browse_id, params):
            payload = _fetch_page('topic', target_id, params=target_params,
                                  auth=True)
            parts = _show_parts(payload)
    if not parts:
        raise ys.AccountError('YouTube TV show page had no two-column content')
    return parts


def show_page(browse_id, params=''):
    """A show/film page: its seasons and the episodes of the selected season."""
    try:
        return _show_page(str(browse_id or ''), str(params or ''),
                          _account_key(), localization.cache_key(),
                          _SHELF_PAGE_VERSION)
    except Exception as exc:
        config.log('tv show {0} failed: {1}'.format(
            browse_id, str(exc)[:140]))
        return {}


@cache_function(cache_duration(30), stale=True)
def _season_page(token, account_key, locale, version):
    payload = _fetch_page('topic', '', continuation=token, auth=True)
    rows = [entry for entry in _entries(payload)
            if entry.get('kind') == 'video']
    paid = sum(1 for entry in rows if entry.get('is_paid'))
    rows = [entry for entry in rows if not entry.get('is_paid')]
    next_token = _continuation(payload)
    if next_token == token:
        next_token = ''
    return rows, next_token, paid


def season_page(token):
    """The episodes behind one season button."""
    try:
        return _season_page(str(token or ''), _account_key(),
                            localization.cache_key(), _SHELF_PAGE_VERSION)
    except Exception as exc:
        config.log('tv season failed: {}'.format(str(exc)[:140]))
        return [], '', 0


@cache_function(cache_duration(10), stale=True)
def _mix_page(playlist_id, token, locale, version):
    payload = None
    if _connected():
        try:
            extra = ({'continuation': token} if token
                     else {'playlistId': playlist_id})
            payload = ys._tv_request(
                ys.access_token(), _API + 'next?prettyPrint=false', '',
                '', extra=extra, page_id=_account_key(),
                lang=localization.content_language(),
                country=localization.content_country())
        except Exception as exc:
            config.log('tv mix auth failed, anonymous fallback: {}'.format(
                str(exc)[:120]))
    if payload is None:
        version, visitor, body = _context()
        if token:
            body['continuation'] = token
        else:
            body['playlistId'] = playlist_id
        payload = _post('next', body, version, visitor)
    found = _tile_entries(payload)
    rows = [entry for entry in found
            if entry.get('kind') == 'video'
            and entry.get('playlist_id') == playlist_id]
    if not rows:
        rows = [entry for entry in found if entry.get('kind') == 'video']
    if not rows:
        rows = [entry for entry in _entries(payload)
                if entry.get('kind') == 'video'
                and entry.get('playlist_id') == playlist_id]
    return rows, _continuation(payload)


def mix_page(playlist_id, token=''):
    """A Mix (RD...) listing from the watch-next panel; VL<RD> is rejected."""
    try:
        return _mix_page(str(playlist_id or ''), str(token or ''),
                         localization.cache_key(), _SHELF_PAGE_VERSION)
    except Exception as exc:
        config.log('tv mix {0} failed: {1}'.format(
            playlist_id, str(exc)[:140]))
        return [], ''


@cache_function(cache_duration(60), stale=True)
def _playlist_entries(playlist_id, limit, locale, version):
    browse_id = (playlist_id if playlist_id.startswith('VL')
                 else 'VL' + playlist_id)
    entries = []
    seen = set()
    token = ''

    def _rows(payload):
        return [entry for entry in _entries(payload)
                if entry.get('kind') == 'video' and entry.get('video_id')]

    for _ in range(8):
        payload = None
        rows = []
        try:
            payload = _fetch_page('topic', browse_id, token, auth=False)
            rows = _rows(payload)
        except Exception as exc:
            config.log('tv playlist anonymous failed: {}'.format(
                str(exc)[:120]))
        if not rows and _connected():
            try:
                payload = _auth_page(browse_id, token)
                rows = _rows(payload)
            except Exception as exc:
                config.log('tv playlist auth failed: {}'.format(
                    str(exc)[:120]))
        if not rows:
            break
        for entry in rows:
            video_id = entry.get('video_id')
            if not video_id or video_id in seen:
                continue
            seen.add(video_id)
            entries.append(entry)
            if limit and len(entries) >= limit:
                return entries
        next_token = _continuation(payload) if payload else ''
        if not next_token or next_token == token:
            break
        token = next_token
    return entries


def playlist_entries(playlist_id, limit=250):
    """A public playlist read through the YouTube TV browse client."""
    try:
        return _playlist_entries(str(playlist_id or ''), int(limit or 0),
                                 localization.cache_key(),
                                 _SHELF_PAGE_VERSION)
    except Exception as exc:
        config.log('tv playlist {0} failed: {1}'.format(
            playlist_id, str(exc)[:140]))
        return []


@cache_function(cache_duration(60), stale=True)
def _guide(locale):
    version, visitor, body = _context()
    payload = _post(_GUIDE_URL, body, version, visitor)
    entries = []
    seen = set()
    for node in ys._walk(payload):
        if not isinstance(node, dict):
            continue
        guide = node.get('guideEntryRenderer')
        if not isinstance(guide, dict):
            continue
        endpoint = guide.get('navigationEndpoint') or {}
        browse_id = (endpoint.get('browseEndpoint') or {}).get('browseId') or ''
        if not browse_id or browse_id in seen:
            continue
        seen.add(browse_id)
        title = (ys._text(guide.get('formattedTitle'))
                 or ys._text(guide.get('title')) or browse_id)
        entries.append({
            'title': title,
            'browse_id': browse_id,
            'icon': ((guide.get('icon') or {}).get('iconType') or ''),
            'image': ys._thumbnail(guide),
        })
    return entries


def guide():
    """Guide entries that lead to a browse page, in YouTube's own order."""
    try:
        return _guide(localization.cache_key())
    except Exception as exc:
        config.log('tv guide failed: {}'.format(str(exc)[:140]))
        return []


def _account_key():
    try:
        return str((store.get_oauth_token() or {}).get('page_id') or '')
    except Exception:
        return ''


def _connected():
    try:
        return bool(ys.status().get('connected'))
    except Exception:
        return False


def _source_browse_id(source, browse_id=''):
    if source == 'topic':
        return str(browse_id or '')
    if source == 'subscriptions':
        return 'FEsubscriptions'
    if source == 'library':
        return 'FElibrary'
    if source == 'home':
        for entry in guide():
            icon = str(entry.get('icon') or '').upper()
            if 'WHAT_TO_WATCH' in icon or icon == 'HOME':
                return entry.get('browse_id') or 'FEtopics'
        return 'FEtopics'
    return ''


def _auth_page(browse_id, continuation='', params=''):
    token = ys.access_token()
    extra = {'continuation': continuation} if continuation else None
    return ys._tv_request(
        token, ys._TV_BROWSE_URL, '' if continuation else browse_id,
        '' if continuation else params, extra=extra,
        page_id=_account_key(),
        lang=localization.content_language(),
        country=localization.content_country())


def _fetch_page(source, browse_id, continuation='', params='', auth=True):
    if source == 'topic':
        if auth and _connected():
            try:
                return _auth_page(browse_id, continuation, params)
            except Exception as exc:
                config.log('tv topic auth failed, anonymous fallback: {}'.format(
                    str(exc)[:120]))
        version, visitor, body = _context()
        if continuation:
            body['continuation'] = continuation
        else:
            body['browseId'] = browse_id
            if params:
                body['params'] = params
        return _post(_BROWSE_URL, body, version, visitor)
    return _auth_page(browse_id, continuation, params)


@cache_function(cache_duration(10), stale=True)
def _shelf_page(source, browse_id, account_key, locale, include_channels,
                auth, continuation, version):
    payload = _fetch_page(source, browse_id, continuation, auth=auth)
    return (_parse_shelves(payload, include_channels=include_channels),
            _page_continuation(payload))


def _all_shelves(source, browse_id, auth):
    include_channels = source in ('subscriptions', 'library')
    shelves = []
    seen_titles = set()
    untitled = 0
    token = ''
    for page in range(_SHELF_PAGES):
        try:
            rows, next_token = _shelf_page(
                source, browse_id, _account_key(),
                localization.cache_key(), include_channels and page == 0,
                auth, token, _SHELF_PAGE_VERSION)
        except Exception as exc:
            config.log('tv shelves {0} page {1} failed: {2}'.format(
                source, page + 1, str(exc)[:140]))
            break
        if not rows and not next_token:
            break
        flat_page = (page == 0 and len(rows) == 1
                     and rows[0].get('untitled'))
        for shelf in rows:
            shelf = dict(shelf)
            if shelf.get('untitled'):
                untitled += 1
                title = config.T(32549) or 'Featured'
                if untitled > 1:
                    title = '{} {}'.format(title, untitled)
                shelf['title'] = title
            else:
                key = str(shelf.get('title') or '').casefold()
                if key and key in seen_titles:
                    continue
                if key:
                    seen_titles.add(key)
            shelves.append(shelf)
        if flat_page or not next_token or next_token == token:
            break
        token = next_token
    return shelves


@cache_function(cache_duration(10), stale=True)
def _subscription_page(account_key, locale, version, token):
    payload = _fetch_page('subscriptions', 'FEsubscriptions', token, auth=True)
    rows = _parse_shelves(payload, include_channels=False)
    if not rows:
        if token:
            return [], ''
        raise ys.AccountError('YouTube TV returned no subscriptions')
    return rows, _page_continuation(payload)


def subscription_page(token=''):
    """One YouTube Subscriptions feed page, plus the token for the next."""
    try:
        return _subscription_page(_account_key(), localization.cache_key(),
                                  _SHELF_PAGE_VERSION, str(token or ''))
    except Exception as exc:
        config.log('tv subscriptions failed: {}'.format(str(exc)[:140]))
        return [], ''


def _shelf_tries(source, connected):
    if source == 'topic' and connected:
        return [True, False]
    return [source != 'topic']


def first_shelves_page(source, browse_id=''):
    """First shelf page rows plus the auth and token that continue it."""
    if source not in ('home', 'subscriptions', 'library', 'topic'):
        return [], '', True, ''
    connected = _connected()
    if source in ('home', 'subscriptions', 'library') and not connected:
        return [], '', True, ''
    resolved = _source_browse_id(source, browse_id)
    if not resolved:
        return [], '', True, ''
    include_channels = source in ('subscriptions', 'library')
    tries = _shelf_tries(source, connected)
    for auth in tries:
        try:
            rows, token = _shelf_page(
                source, resolved, _account_key(), localization.cache_key(),
                include_channels, auth, '', _SHELF_PAGE_VERSION)
        except Exception as exc:
            config.log('tv first shelves {0} auth={1} failed: {2}'.format(
                source, auth, str(exc)[:140]))
            continue
        if rows:
            return rows, token, auth, resolved
    return [], '', tries[-1], resolved


def first_shelves(source, browse_id=''):
    return first_shelves_page(source, browse_id)[0]


def shelf_continuation_pages(source, resolved, auth, token):
    """Yield each page after the first, so rows can be added as they arrive."""
    pages = 1
    while token and pages < _SHELF_PAGES:
        try:
            rows, next_token = _shelf_page(
                source, resolved, _account_key(), localization.cache_key(),
                False, auth, token, _SHELF_PAGE_VERSION)
        except Exception as exc:
            config.log('tv shelves continuation failed: {}'.format(
                str(exc)[:140]))
            return
        if not rows and not next_token:
            return
        yield rows
        if not next_token or next_token == token:
            return
        token = next_token
        pages += 1


@cache_function(cache_duration(30), stale=True)
def _cached_subscription_shelves(account_key, locale, version):
    payload = _fetch_page('subscriptions', 'FEsubscriptions', auth=True)
    rows = _parse_shelves(payload, include_channels=True)
    if not rows:
        raise ys.AccountError('YouTube TV returned no subscriptions')
    return rows


def subscription_shelves():
    """Channels plus the first page of videos, for the TV Subscriptions page.

    The generic shelves() walks up to ten continuation pages, which makes
    opening Subscriptions feel stalled. The TV layout only shows the channels
    row and one videos row, and both are on the first page.
    """
    if not _connected():
        return []
    try:
        return _cached_subscription_shelves(
            _account_key(), localization.cache_key(), _SHELF_PAGE_VERSION)
    except Exception as exc:
        config.log('tv subscription shelves failed: {}'.format(
            str(exc)[:140]))
        return []


_CHANNEL_ART_VERSION = 1
_CHANNEL_ART_MEMO = {}
_CHANNEL_ART_RETRY = 120


def _channel_header_art(payload):
    for node in ys._walk(payload):
        header = node.get('channelHeaderRenderer')
        if isinstance(header, dict):
            art = _best_image(header.get('backgroundImage'))
            if art:
                return art
    return ''


@cache_function(cache_duration(7 * 24 * 60), stale=True)
def _cached_channel_art(channel_id, locale, version):
    client_version, visitor, body = _context(channel_id)
    art = _channel_header_art(_post(_BROWSE_URL, body, client_version, visitor))
    if not art:
        raise ys.AccountError('YouTube TV returned no channel art')
    return art


def channel_art(channel_id):
    """Wide channel artwork from the TV channel page, cached for a week."""
    channel_id = str(channel_id or '')
    if not channel_id.startswith('UC'):
        return ''
    now = time.time()
    cached = _CHANNEL_ART_MEMO.get(channel_id)
    if cached and (cached[0] or now - cached[1] < _CHANNEL_ART_RETRY):
        return cached[0]
    art = ''
    try:
        art = _cached_channel_art(
            channel_id, localization.cache_key(), _CHANNEL_ART_VERSION)
    except Exception as exc:
        config.log('tv channel art failed: {}'.format(str(exc)[:120]))
    _CHANNEL_ART_MEMO[channel_id] = (art, now)
    return art


@cache_function(cache_duration(30), stale=True)
def _cached_shelves(source, resolved, auth, account_key, locale, version):
    rows = _all_shelves(source, resolved, auth)
    if not rows:
        raise ys.AccountError('YouTube TV returned no shelves')
    return rows


def shelves(source, browse_id=''):
    """Shelves of a TV page; [] when signed out or nothing came back."""
    if source not in ('home', 'subscriptions', 'library', 'topic'):
        return []
    connected = _connected()
    if source in ('home', 'subscriptions', 'library') and not connected:
        return []
    resolved = _source_browse_id(source, browse_id)
    if not resolved:
        return []
    rows = []
    try:
        rows = _cached_shelves(
            source, resolved, source != 'topic' or connected,
            _account_key(), localization.cache_key(), _SHELF_PAGE_VERSION)
    except Exception as exc:
        config.log('tv shelves {0} failed: {1}'.format(
            source, str(exc)[:140]))
    if not rows and source == 'topic' and connected:
        try:
            rows = _cached_shelves(
                source, resolved, False, _account_key(),
                localization.cache_key(), _SHELF_PAGE_VERSION)
        except Exception as exc:
            config.log('tv shelves anonymous {0} failed: {1}'.format(
                source, str(exc)[:140]))
    return rows


def select_shelf(source, browse_id, index, title=''):
    shelves_list = shelves(source, browse_id)
    try:
        index = int(index)
    except (TypeError, ValueError):
        index = -1
    if 0 <= index < len(shelves_list):
        shelf = shelves_list[index]
        if (not title or shelf.get('title') == title
                or shelf.get('untitled')):
            return shelf
    if title:
        for shelf in shelves_list:
            if shelf.get('title') == title:
                return shelf
    return None


@cache_function(cache_duration(30), stale=True)
def _cached_more_shelf(source, browse_id, continuation, account_key, locale,
                       version):
    resolved = _source_browse_id(source, browse_id)
    tries = [True, False] if source == 'topic' and _connected() else [
        source != 'topic']
    last_error = None
    for auth in tries:
        try:
            payload = _fetch_page(source, resolved, continuation,
                                  auth=auth)
        except Exception as exc:
            last_error = exc
            config.log('tv shelf more auth={0} failed: {1}'.format(
                auth, str(exc)[:120]))
            continue
        entries = _entries(payload)
        next_token = _continuation(payload)
        if next_token == continuation:
            next_token = ''
        if entries:
            return entries, next_token
    if last_error is not None:
        raise last_error
    return [], ''


def more_shelf(source, browse_id, continuation):
    """The next items of a shelf, and the token after them."""
    try:
        return _cached_more_shelf(
            source, browse_id, continuation, _account_key(),
            localization.cache_key(), _SHELF_PAGE_VERSION)
    except Exception as exc:
        config.log('tv shelf more failed: {}'.format(str(exc)[:140]))
        return [], ''


@cache_function(cache_duration(15), stale=True)
def _topic_entries(browse_id, account_key, locale, auth):
    return _entries(_fetch_page('topic', browse_id, auth=auth))


def topic_entries(browse_id):
    """Flat fallback for a topic page that came back without shelves."""
    try:
        connected = _connected()
        rows = _topic_entries(str(browse_id or ''), _account_key(),
                              localization.cache_key(), connected)
        if not rows and connected:
            rows = _topic_entries(str(browse_id or ''), _account_key(),
                                  localization.cache_key(), False)
        return rows
    except Exception as exc:
        config.log('tv topic {0} failed: {1}'.format(
            browse_id, str(exc)[:140]))
        return []


def _reel_entry(endpoint, number):
    if not isinstance(endpoint, dict):
        return None
    video_id = str(endpoint.get('videoId') or '')
    if not video_id:
        return None
    image = (ys._thumbnail(endpoint)
             or 'https://i.ytimg.com/vi/{0}/oar2.jpg'.format(video_id))
    return {
        'kind': 'video',
        'video_id': video_id,
        'title': 'Shorts {0}'.format(number),
        'image': image,
        'duration': 0,
        'is_live': False,
        'is_shorts': True,
        'channel': '',
        'channel_id': '',
        'views': '',
        'vdate': '',
        'snippet': '',
    }


@cache_function(cache_duration(10), stale=True)
def _shorts(limit, locale):
    limit = max(1, min(int(limit or 30), 60))
    version, visitor, body = _context()
    body.update({'params': _SHORTS_PARAMS,
                 'inputType': 'REEL_WATCH_INPUT_TYPE_SEEDLESS'})
    payload = _post('reel/reel_item_watch', body, version, visitor)
    entries = []
    first = _reel_entry(((payload.get('replacementEndpoint') or {})
                         .get('reelWatchEndpoint') or {}), 1)
    if first:
        entries.append(first)
    known = {entry['video_id'] for entry in entries}
    token = payload.get('sequenceContinuation')
    if token and len(entries) < limit:
        sequence = _post('reel/reel_watch_sequence',
                         {'context': body['context'],
                          'sequenceParams': token},
                         version, visitor)
        for raw in sequence.get('entries') or []:
            endpoint = ((raw or {}).get('command') or {}).get('reelWatchEndpoint') or {}
            video_id = str(endpoint.get('videoId') or '')
            if not video_id or video_id in known:
                continue
            known.add(video_id)
            entry = _reel_entry(endpoint, len(entries) + 1)
            if entry:
                entries.append(entry)
            if len(entries) >= limit:
                break
    return entries


def shorts(limit=30):
    try:
        return _shorts(int(limit or 30), localization.cache_key())
    except Exception as exc:
        config.log('tv shorts failed: {}'.format(str(exc)[:140]))
        return []