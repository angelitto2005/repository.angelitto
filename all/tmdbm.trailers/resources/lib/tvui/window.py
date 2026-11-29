"""The add-on's own TV-style window."""
import threading
import traceback
from urllib.parse import urlencode

import xbmc
import xbmcgui

import config
import lists
import router
import store

from . import model, tiles

RAIL = 100
ROWS = (200, 201)
LOOKAHEAD = 2
MORE_AT = 2

ACTION_BACK = (9, 10, 92)
ACTION_LEFT, ACTION_RIGHT, ACTION_UP, ACTION_DOWN = 1, 2, 3, 4
ACTION_CONTEXT = (11, 117)
ACTION_RESUME_PLAYER = (79, 229)


class TVWindow(xbmcgui.WindowXML):
    def __init__(self, *args, **kwargs):
        self.tv_only = bool(kwargs.pop('tv_only', False))
        super().__init__(*args, **kwargs)
        self.leave_target = None
        self.entries = []
        self.stack = []
        self.top = 0
        self.current_entry = None
        self.playing_id = ''
        self.watched = {}
        self._described = set()

    def onInit(self):  # noqa: N802
        try:
            self._init()
        except Exception:
            config.log('TV UI failed to open: ' + traceback.format_exc(),
                       xbmc.LOGERROR)
            raise

    def _first_entry(self):
        first = next((entry for entry in self.entries
                      if entry['id'] == 'home'), None)
        if not first:
            first = next((entry for entry in self.entries
                          if entry['target'].get('type') not in (
                              'search', 'settings')), None)
        return first

    def _init(self):
        if self.stack:
            for screen in self.stack:
                for row in screen.rows:
                    row.listitems = None
            self._fill_rail()
            self._show_rows()
            if not self.screen.rows:
                self.setFocusId(RAIL)
            return
        self._guarded(self._load_rail)
        first = self._first_entry()
        if first:
            self._guarded(self._open_entry, first)
        else:
            self.setFocusId(RAIL)

    def onAction(self, action):  # noqa: N802
        action_id = action.getId()
        focus = self.getFocusId()
        if action_id in ACTION_RESUME_PLAYER and self._playing():
            self._resume_player()
            return
        if action_id in ACTION_BACK and len(self.stack) <= 1 and \
                self._playing():
            self._resume_player()
            return
        if action_id in ACTION_BACK:
            self._back(focus)
        elif focus == ROWS[0] and action_id == ACTION_DOWN:
            self._move(1)
        elif focus == ROWS[0] and action_id == ACTION_UP:
            self._move(-1)
        elif focus == ROWS[0] and action_id == ACTION_RIGHT:
            self._more_items()
        elif focus == ROWS[0] and action_id in ACTION_CONTEXT:
            self._context_menu()

    def onClick(self, control_id):  # noqa: N802
        if control_id == RAIL:
            position = self.getControl(RAIL).getSelectedPosition()
            if 0 <= position < len(self.entries):
                self._guarded(self._open_entry, self.entries[position])
        elif control_id == ROWS[0]:
            row = self._row(0)
            position = self.getControl(ROWS[0]).getSelectedPosition()
            if row and 0 <= position < len(row.items):
                row.pos = position
                self._guarded(self._activate, row.items[position])

    def _load_rail(self):
        self.entries = model.rail_entries()
        self._fill_rail()

    def _fill_rail(self):
        control = self.getControl(RAIL)
        control.reset()
        current = 0
        for index, entry in enumerate(self.entries):
            item = tiles.rail_item(entry)
            if self.current_entry and entry['id'] == self.current_entry:
                item.setProperty('current', '1')
                current = index
            control.addItem(item)
        control.selectItem(current)

    def _screen_for_entry(self, entry):
        target = entry.get('target') or {}
        kind = target.get('type')
        if kind == 'search':
            return model.SearchScreen()
        if kind == 'shorts':
            return model.ShortsScreen()
        if kind == 'account':
            return model.AccountScreen()
        if kind == 'source':
            return model.screen_for_source(
                target.get('source') or 'topic', entry['title'])
        if kind == 'library':
            return model.LibraryScreen()
        if kind == 'local_playlists':
            return model.LocalPlaylistsScreen()
        if kind == 'trending':
            return model.TrendingScreen()
        if kind == 'random_music':
            return model.RandomMusicScreen()
        if kind == 'trailers':
            return model.TrailersScreen()
        if kind == 'charts':
            return model.ChartsScreen()
        if kind == 'browse':
            return model.screen_for_browse(
                target.get('browse_id'), target.get('params') or '',
                entry['title'])
        return None

    def _open_entry(self, entry):
        target = entry.get('target') or {}
        if target.get('type') == 'settings':
            was_tv_only = self.tv_only
            config.ADDON.openSettings()
            now_tv_only = config.start_in_tv_enabled()
            if was_tv_only and not now_tv_only:
                self._switch_to_classic()
                return
            if now_tv_only:
                self.tv_only = True
            self._reload_current()
            return
        screen = self._screen_for_entry(entry)
        if screen is not None:
            self._push(screen, replace=True, entry=entry['id'])

    def _push(self, screen, replace=False, entry=None):
        self._busy(True)
        try:
            screen.open()
        except Exception as exc:
            config.log('TV UI page failed: {}'.format(exc), xbmc.LOGERROR)
            self._notify('{}'.format(str(exc)[:120]))
            screen.rows = []
            screen.message = config.T(32545) or 'No videos found'
        finally:
            self._busy(False)
        if self.stack:
            self.stack[-1].top = self.top
            row = self._row(0)
            if row:
                row.pos = self.getControl(ROWS[0]).getSelectedPosition()
        if replace:
            self.stack = []
            self.current_entry = entry
            self._fill_rail()
        self.stack.append(screen)
        self.top = 0
        self._show_rows()
        self._start_loading(screen)
        self.setFocusId(ROWS[0] if screen.rows else RAIL)

    def _start_loading(self, screen):
        load = getattr(screen, 'load_rest', None)
        if not load or not screen.can_grow():
            return
        threading.Thread(target=load, name='tmdbm-tv-shelves',
                         daemon=True).start()

    def _reload_current(self):
        self._load_rail()
        screen = self.screen
        if not screen:
            return
        try:
            screen.refresh()
        except Exception as exc:
            config.log('TV UI refresh failed: {}'.format(exc), xbmc.LOGERROR)
        self.top = min(self.top, max(len(screen.rows) - 1, 0))
        self._show_rows()
        self._start_loading(screen)

    def _back(self, focus):
        if focus == RAIL or not self.entries:
            self._leave_root()
        elif len(self.stack) > 1:
            self.stack.pop()
            screen = self.stack[-1]
            # Keep the rows a shelf page already loaded behind it.
            if hasattr(screen, 'refresh') and not isinstance(
                    screen, model.ShelfScreen):
                try:
                    screen.refresh()
                except Exception:
                    pass
            self.top = min(getattr(screen, 'top', 0),
                           max(len(screen.rows) - 1, 0))
            self._show_rows()
            self._start_loading(screen)
            self.setFocusId(ROWS[0] if screen.rows else RAIL)
        else:
            self.setFocusId(RAIL)

    def _leave_root(self):
        if self.tv_only:
            target = ('home' if config.start_in_tv_enabled() else 'classic')
            self.leave_target = target
            if target == 'home':
                config.mark_tv_exit()
        self.close()

    def _switch_to_classic(self):
        self.leave_target = 'classic'
        self.close()

    @property
    def screen(self):
        return self.stack[-1] if self.stack else None

    def _row(self, slot):
        screen = self.screen
        if not screen or self.top + slot >= len(screen.rows):
            return None
        return screen.rows[self.top + slot]

    def _show_rows(self):
        screen = self.screen
        self.setProperty('screen.title', screen.title if screen else '')
        self.setProperty('message', '' if not screen or screen.rows
                         else (screen.message or config.T(32545) or
                               'No videos found'))
        for slot, control_id in enumerate(ROWS):
            control = self.getControl(control_id)
            control.reset()
            row = self._row(slot)
            self.setProperty('row%d.title' % slot, row.title if row else '')
            if not row:
                continue
            if row.listitems is None:
                row.listitems = [tiles.tile(item, avatar=row.avatars)
                                 for item in row.items]
            control.addItems(row.listitems)
            control.selectItem(row.pos if slot == 0 else 0)
        self._describe_soon()

    def _move(self, step):
        screen = self.screen
        if not screen:
            return
        index = self.top + step
        if index < 0:
            return
        if index + LOOKAHEAD >= len(screen.rows) and screen.can_grow():
            self._guarded(screen.ensure, index)
        if index >= len(screen.rows):
            return
        row = self._row(0)
        if row:
            row.pos = self.getControl(ROWS[0]).getSelectedPosition()
        self.top = index
        self._show_rows()

    def _more_items(self):
        row = self._row(0)
        control = self.getControl(ROWS[0])
        if not row or not row.token:
            return
        if control.getSelectedPosition() < len(row.items) - MORE_AT:
            return
        fresh = self._guarded(self.screen.more_items, row) or []
        if not fresh:
            return
        new = [tiles.tile(item) for item in fresh]
        if row.listitems is None:
            row.listitems = []
        row.listitems.extend(new)
        position = control.getSelectedPosition()
        control.addItems(new)
        control.selectItem(position)
        self._describe_soon()

    def _activate(self, item):
        target = item.get('target') or {}
        kind = item.get('kind')
        if kind == 'action':
            self._action(item)
        elif kind == 'query':
            self._search(item['title'])
        elif kind == 'video':
            self._play(item)
        elif kind == 'playlist':
            self._push(model.PlaylistScreen(
                item['title'], target.get('playlist_id') or ''))
        elif kind == 'local_playlist':
            self._push(model.LocalPlaylistScreen(
                item['title'], target.get('playlist_id') or ''))
        elif kind == 'channel':
            self._push(model.ShelfScreen(
                item['title'], 'topic', target.get('channel_id') or ''))
        elif kind == 'browse':
            browse_id = target.get('browse_id') or ''
            screen = model.screen_for_browse(
                browse_id, target.get('params') or '', item['title'])
            self._push(screen)

    def _action(self, item):
        action = item.get('action')
        if action == 'new_search':
            self._search('')
        elif action == 'clear_searches':
            if xbmcgui.Dialog().yesno(
                    config.T(32116) or 'Delete all search history',
                    config.T(32116) or 'Delete all search history'):
                store.clear_searches()
                self._reload_current()
        elif action == 'sync':
            xbmc.executebuiltin(
                'RunPlugin({}?mode=sync_now)'.format(router.BASE_URL))
        elif action == 'account_page':
            self._push(model.AccountScreen())
        elif action == 'blocked':
            self._push(model.BlockedArtistsScreen())
        elif action == 'unblock_artist':
            payload = item.get('payload') or {}
            label = payload.get('label') or item.get('title') or ''
            if xbmcgui.Dialog().yesno(
                    label, config.T(32515) or 'Unblock this artist or channel'):
                store.remove_blocked_name(payload.get('name') or label,
                                          payload.get('kind'))
                lists.clear_menu_memo()
                self._reload_current()
        elif action == 'new_local_playlist':
            name = xbmcgui.Dialog().input(
                config.T(32135) or 'Playlist name')
            name = str(name or '').strip()
            if name:
                store.create_local_playlist(name)
                self._reload_current()
        elif action in ('connect', 'disconnect'):
            mode = {'connect': 'login', 'disconnect': 'logout'}[action]
            self.close()
            xbmc.executebuiltin(
                'RunPlugin({}?mode={})'.format(router.BASE_URL, mode))

    def _search(self, query):
        if not query:
            query = xbmcgui.Dialog().input(
                config.T(32112) or 'Search YouTube')
        query = str(query or '').strip()
        if not query:
            return
        store.add_search(query)
        self._push(model.SearchResultsScreen(query))

    def _playing(self):
        # isPlaying, not isPlayingVideo: an audio-only stream is still the
        # player the viewer expects Back to bring back in front.
        try:
            player = xbmc.Player()
            if not player.isPlaying():
                return False
            path = player.getPlayingFile()
            return ('special://temp/yt_' in path or
                    'plugin://tmdbm.trailers' in path or
                    (self.playing_id and self.playing_id in path))
        except RuntimeError:
            return False

    def _resume_player(self):
        xbmc.executebuiltin('ActivateWindow(FullscreenVideo)')

    def _play(self, item):
        payload = dict(item.get('payload') or {})
        video_id = str(payload.get('video_id') or
                       (item.get('target') or {}).get('video_id') or '')
        if not video_id:
            return
        payload['video_id'] = video_id
        self.playing_id = video_id
        videos = self._screen_videos()
        if videos:
            lists.set_context(videos)
            lists.set_listing('tvui', {
                'title': self.screen.title if self.screen else ''}, 1)
        xbmc.executebuiltin('PlayMedia({})'.format(
            lists.play_url(payload, 'play')))
        if not payload.get('is_live'):
            threading.Thread(
                target=self._follow_playback, args=(video_id,),
                name='tmdbm-tv-progress').start()

    def _screen_videos(self):
        videos = []
        seen = set()
        screen = self.screen
        if not screen:
            return videos
        for row in screen.rows:
            for item in row.items:
                if item.get('kind') != 'video':
                    continue
                payload = dict(item.get('payload') or {})
                video_id = str(payload.get('video_id') or '')
                if not video_id or video_id in seen:
                    continue
                seen.add(video_id)
                videos.append(payload)
        return videos

    def _follow_playback(self, video_id):
        player = xbmc.Player()
        monitor = xbmc.Monitor()
        for _ in range(120):
            if monitor.waitForAbort(0.5):
                return
            try:
                if not player.isPlaying():
                    continue
                path = xbmc.getInfoLabel('Player.FilenameAndPath')
                if video_id in path or '/mpd/' not in path:
                    break
            except RuntimeError:
                continue
        else:
            return
        position = total = 0
        while True:
            if monitor.waitForAbort(2):
                return
            try:
                if not player.isPlaying():
                    break
                position = player.getTime()
                total = player.getTotalTime()
            except RuntimeError:
                break
        if total <= 0 or position <= 0:
            return
        if total - position <= min(10, total * 0.05):
            percent = 100
        else:
            percent = max(1, min(100, int(position * 100 / total)))
        self.watched[video_id] = percent
        for screen in self.stack:
            for row in screen.rows:
                for index, item in enumerate(row.items):
                    if item.get('target', {}).get('video_id') != video_id:
                        continue
                    item['watched_pct'] = percent
                    if row.listitems and index < len(row.listitems):
                        try:
                            row.listitems[index].setProperty(
                                'progress', str(percent))
                        except Exception:
                            pass

    def _describe_soon(self):
        rows = [row for row in (self._row(0), self._row(1))
                if row and row.listitems]
        wanted = []
        for row in rows:
            for item, li in zip(row.items, row.listitems):
                if item.get('kind') != 'video':
                    continue
                payload = item.get('payload') or {}
                video_id = str(payload.get('video_id') or '')
                if not video_id or video_id in self._described:
                    continue
                if payload.get('channel') and payload.get('snippet') and \
                        payload.get('vdate'):
                    continue
                self._described.add(video_id)
                wanted.append((video_id, item, li))
        if wanted:
            threading.Thread(target=self._describe, args=(wanted,),
                             name='tmdbm-tv-describe').start()

    def _describe(self, wanted):
        try:
            known = lists.fill_missing_meta(
                [item['payload'] for _, item, _ in wanted],
                timeout=8.0, workers=8)
        except Exception as exc:
            config.log('TV UI descriptions failed: {}'.format(exc))
            return
        by_id = {str(entry.get('video_id') or ''): entry
                 for entry in known}
        for video_id, item, li in wanted:
            found = by_id.get(video_id)
            if not found:
                self._described.discard(video_id)
                continue
            item['payload'].update(found)
            model.refresh_item(item)
            try:
                li.setProperty('plot', item.get('plot') or '')
                li.setLabel2(item.get('meta') or '')
            except Exception:
                pass

    def _context_menu(self):
        row = self._row(0)
        position = self.getControl(ROWS[0]).getSelectedPosition()
        if not row or not 0 <= position < len(row.items):
            return
        item = row.items[position]
        if item.get('kind') == 'query':
            choice = xbmcgui.Dialog().contextmenu([
                config.T(32115) or 'Delete',
                config.T(32116) or 'Delete all search history'])
            if choice == 0:
                store.remove_search(item['title'])
                self._reload_current()
            elif choice == 1:
                store.clear_searches()
                self._reload_current()
            return
        if item.get('kind') != 'video':
            return
        payload = item.get('payload') or {}
        video_id = str(payload.get('video_id') or '')
        choices = [(config.T(32159) or 'Play', lambda: self._play(item))]
        channel_id = item.get('channel_id') or ''
        if channel_id:
            choices.append((config.T(32152) or 'Go to Channel',
                            lambda: self._push(model.ShelfScreen(
                                item.get('channel') or item['title'],
                                'topic', channel_id))))
        choices.append((config.T(32155) or 'Add to Watch Later',
                        lambda: self._watch_later(payload)))
        choice = xbmcgui.Dialog().contextmenu(
            [label for label, _ in choices])
        if choice >= 0:
            self._guarded(choices[choice][1])

    def _watch_later(self, payload):
        params = lists.entry_params(payload)
        params['mode'] = 'watch_later_add'
        xbmc.executebuiltin('RunPlugin({}?{})'.format(
            router.BASE_URL, urlencode(params)))

    def _busy(self, on):
        try:
            self.setProperty('busy', '...' if on else '')
        except Exception:
            pass

    def _notify(self, message):
        xbmcgui.Dialog().notification(
            config.ADDON.getAddonInfo('name'), message,
            xbmcgui.NOTIFICATION_ERROR, 4000)

    def _guarded(self, function, *args):
        self._busy(True)
        try:
            return function(*args)
        except Exception as exc:
            config.log('TV UI: {}'.format(exc), xbmc.LOGERROR)
            self._notify(str(exc)[:160])
        finally:
            self._busy(False)
        return None