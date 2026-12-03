"""List items used by the TV window."""
import os

import xbmcgui

import config
import lists
from browse.constants import show_fanart

ICONS = os.path.join(config.ADDON_PATH, 'resources', 'tv', 'media')
LIVE_COLOR = 'FFD6304A'
BADGE_COLOR = 'E6000000'


def icon(name):
    return os.path.join(ICONS, 'icon_{}.png'.format(name))


def _art(li, thumb='', fanart=''):
    thumb = thumb or ''
    fanart = (fanart or thumb) if show_fanart() else thumb
    li.setArt({'icon': thumb, 'thumb': thumb, 'poster': thumb,
               'landscape': thumb, 'fanart': fanart})


def video_tile(item):
    li = xbmcgui.ListItem(item['title'])
    li.setLabel2(item.get('meta') or '')
    _art(li, item.get('thumb'), item.get('fanart'))
    li.setProperty('plot', item.get('plot') or '')
    if item.get('live'):
        li.setProperty('badge', config.T(32103) or 'Live')
        li.setProperty('badge_color', LIVE_COLOR)
    elif item.get('duration'):
        li.setProperty('badge', lists.duration_label(item['duration']))
        li.setProperty('badge_color', BADGE_COLOR)
    if item.get('watched_pct'):
        li.setProperty('progress', str(min(100, int(item['watched_pct']))))
    return li


def folder_tile(item, avatar=False):
    li = xbmcgui.ListItem(item['title'])
    li.setLabel2(item.get('meta') or '')
    _art(li, item.get('thumb') or icon('topic'), item.get('fanart'))
    li.setProperty('plot', item.get('plot') or '')
    target = item.get('target') or {}
    if avatar or item.get('kind') == 'channel' or str(
            target.get('browse_id') or '').startswith('UC'):
        li.setProperty('round', '1')
    elif item.get('kind') in ('playlist', 'local_playlist'):
        li.setProperty('badge', config.T(32194) or 'Playlist')
        li.setProperty('badge_color', BADGE_COLOR)
    return li


def action_tile(item):
    li = xbmcgui.ListItem(item['title'])
    li.setArt({'icon': icon(item.get('icon') or 'topic')})
    li.setProperty('icon_tile', '1')
    li.setProperty('plot', item.get('plot') or '')
    return li


def query_tile(item):
    li = xbmcgui.ListItem(item['title'])
    li.setProperty('text_tile', '1')
    li.setProperty('plot', item.get('plot') or '')
    return li


def season_tile(item):
    li = xbmcgui.ListItem(item['title'])
    li.setProperty('text_tile', '1')
    li.setProperty('plot', item.get('plot') or '')
    return li


def rail_item(entry):
    li = xbmcgui.ListItem(entry['title'])
    if entry.get('avatar'):
        _art(li, entry.get('thumb') or icon('account'))
        li.setProperty('round', '1')
    else:
        _art(li, entry.get('icon') or icon('topic'))
    li.setProperty('tint', 'FFFFFFFF')
    return li


def tile(item, avatar=False):
    kind = item.get('kind')
    if kind == 'video':
        return video_tile(item)
    if kind in ('action', 'settings', 'account'):
        return action_tile(item)
    if kind == 'query':
        return query_tile(item)
    if kind == 'season':
        return season_tile(item)
    return folder_tile(item, avatar=avatar or item.get('avatar', False))