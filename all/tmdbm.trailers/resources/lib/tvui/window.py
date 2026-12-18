"""The add-on's own TV-style window."""
import threading
import time
import traceback

import xbmc
import xbmcgui

import config
import lists
import router
import store

from browse import tv as ytv
from browse.constants import show_fanart

from . import model, skin, tiles

RAIL = 100
RAIL_OPEN = 101
ROWS = (200, 201)
LOOKAHEAD = 2
MORE_AT = 2

ACTION_BACK = (9, 10, 92)
ACTION_LEFT, ACTION_RIGHT, ACTION_UP, ACTION_DOWN = 1, 2, 3, 4
ACTION_CONTEXT = (11, 117)
ACTION_RESUME_PLAYER = (79, 229)

PLOT_SCROLL = 'plot.scroll'  # set while the description may scroll
PLOT_SETTLE = 0.3           # seconds the scroll condition stays off after a move

# Rail entries whose first page can be warmed on the cache without opening a
# window; moving the highlight over one of them fetches it before the click.
_PREFETCH_TYPES = ('source', 'trending', 'random_music', 'trailers', 'charts',
                   'browse', 'shorts')


def _channel_of(item):
    target = item.get('target') or {}
    payload = item.get('payload') or {}
    for value in (item.get('channel_id'), payload.get('channel_id'),
                  target.get('channel_id'), target.get('browse_id')):
        value = str(value or '')
        if value.startswith('UC'):
            return value
    return ''


class PlayerWatcher(xbmc.Player):
    """Tells the window when playback starts or stops, so the rail's Now playing entry follows it."""

    def __init__(self, changed):
        xbmc.Player.__init__(self)
        self.changed = changed

    def onAVStarted(self):  # noqa: N802 (Kodi API)
        self.changed()

    def onPlayBackStopped(self):  # noqa: N802
        self.changed()

    def onPlayBackEnded(self):  # noqa: N802
        self.changed()

    def onPlayBackError(self):  # noqa: N802
        self.changed()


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
        self._hero_gen = 0
        self._hero_stop = threading.Event()
        self._play_gen = 0
        self._alive = False
        self._focus_key = None
        self._plot_timer = None
        self._owners = set()
        self.now_playing = False
        self._rail_ids = []
        self._prefetch_seen = None
        self._prefetch_seen_ticks = 0
        self._prefetching = set()
        self._watching = False
        self.watcher = PlayerWatcher(self._show_now_playing)

    def onInit(self):  # noqa: N802
        self._alive = True
        try:
            self._init()
        except Exception:
            config.log('TV UI failed to open: ' + traceback.format_exc(),
                       xbmc.LOGERROR)
            raise
        if not self._watching:
            self._watching = True
            threading.Thread(target=self._watch_hero,
                             name='tmdbm-tv-hero-watch', daemon=True).start()

    def close(self):
        # Threads still in flight (metadata, hero, progress) must not touch
        # controls after Kodi freed them: that is a hard crash, not a
        # RuntimeError, so they are stopped before the window goes away.
        self._alive = False
        self._hero_stop.set()
        self._play_gen += 1
        if self._plot_timer:
            self._plot_timer.cancel()
            self._plot_timer = None
        try:
            super().close()
        except Exception:
            pass

    def _watch_hero(self):
        mon = xbmc.Monitor()
        last = None
        ticks = 0
        while not self._hero_stop.is_set() and not mon.abortRequested():
            try:
                item = self._focused_item()
                key = (item.get('target'), item.get('thumb')) if item else None
            except Exception:
                key = None
            if key != last:
                last = key
                self._hero_soon(0)
            ticks += 1
            self._sync_rail()
            self._prefetch_rail_tick()
            if ticks % 4 == 0:
                # Focus colour changed in Settings while this window is open
                # applies without closing it (cheap: the file is mtime-cached).
                self._apply_focus_color()
            if self._hero_stop.wait(0.3):
                break

    def _first_entry(self):
        first = next((entry for entry in self.entries
                      if entry['id'] == 'home'), None)
        if not first:
            first = next((entry for entry in self.entries
                          if entry['target'].get('type') not in (
                              'search', 'settings')), None)
        return first

    def _init(self):
        self._apply_focus_color()
        self._show_now_playing()
        if self.stack:
            try:
                focus = self.getFocusId()
            except Exception:
                focus = 0
            for screen in self.stack:
                for row in screen.rows:
                    row.listitems = None
            self._fill_rail(force=True)
            self._show_rows()
            if not self.screen.rows:
                self.setFocusId(RAIL)
            elif focus in (RAIL, RAIL_OPEN):
                self.setFocusId(RAIL)
            elif focus in (0, ROWS[0], ROWS[1]):
                self.setFocusId(ROWS[0])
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
        if focus in (RAIL, RAIL_OPEN):
            # The visible open rail (101) mirrors the focused one (100); Kodi
            # moves the selection only after this callback, so copy it a moment
            # later instead of waiting for the 300 ms watcher tick. That tick
            # made the rail lag behind and skip entries on held keys.
            timer = threading.Timer(0.015, self._sync_rail)
            timer.daemon = True
            timer.start()
        if action_id in ACTION_RESUME_PLAYER and self._playing():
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
            self._hero_soon()
        elif focus == ROWS[0] and action_id == ACTION_LEFT:
            self._hero_soon()
        elif focus == ROWS[0] and action_id in ACTION_CONTEXT:
            self._context_menu()

    def onClick(self, control_id):  # noqa: N802
        if control_id in (RAIL, RAIL_OPEN):
            position = self.getControl(control_id).getSelectedPosition()
            entries = self._rail_entries()
            if 0 <= position < len(entries):
                self._guarded(self._open_entry, entries[position])
        elif control_id == ROWS[0]:
            row = self._row(0)
            position = self.getControl(ROWS[0]).getSelectedPosition()
            if row and 0 <= position < len(row.items):
                row.pos = position
                self._guarded(self._activate, row.items[position])

    def _load_rail(self):
        self.entries = model.rail_entries()
        self._fill_rail(force=True)

    def _fill_rail(self, force=False):
        entries = self._rail_entries()
        ids = [entry['id'] for entry in entries]
        # Both rail lists are only rebuilt when their contents change (first
        # paint, a Settings change, Now playing appearing). A category switch
        # just moves the open marker through a window property: resetting and
        # refilling 30+ ListItems on every click made the rail stutter.
        rebuild = force or ids != self._rail_ids
        keep = None
        try:
            focus = self.getFocusId()
        except Exception:
            focus = 0
        if self._rail_ids and focus in (RAIL, RAIL_OPEN):
            try:
                pos = self.getControl(focus).getSelectedPosition()
            except Exception:
                pos = -1
            if 0 <= pos < len(self._rail_ids):
                keep = self._rail_ids[pos]
        current = 0
        for index, entry in enumerate(entries):
            if keep is not None:
                if entry['id'] == keep:
                    current = index
            elif self.current_entry and entry['id'] == self.current_entry:
                current = index
                break
        for control_id in (RAIL, RAIL_OPEN):
            control = self.getControl(control_id)
            if rebuild:
                control.reset()
                for entry in entries:
                    control.addItem(tiles.rail_item(entry))
                if 0 <= current < len(entries):
                    control.selectItem(current)
            else:
                try:
                    if control.getSelectedPosition() != current:
                        control.selectItem(current)
                except Exception:
                    control.selectItem(current)
        if rebuild:
            self._rail_ids = ids
        self.setProperty('rail.current', str(self.current_entry or ''))

    def _prefetch_rail_tick(self):
        """Warm the category under the highlight after it stays there a tick.

        Runs on the existing watcher thread and only fills the listing cache
        (no Kodi controls are touched): a click on an already seen category
        then opens from disk instead of waiting for YouTube.
        """
        try:
            focus = self.getFocusId()
            if focus not in (RAIL, RAIL_OPEN):
                self._prefetch_seen = None
                self._prefetch_seen_ticks = 0
                return
            pos = self.getControl(focus).getSelectedPosition()
            entries = self._rail_entries()
            if not 0 <= pos < len(entries):
                return
            entry = entries[pos]
        except Exception:
            return
        entry_id = entry.get('id') or ''
        target = entry.get('target') or {}
        if entry_id == self.current_entry or \
                target.get('type') not in _PREFETCH_TYPES:
            self._prefetch_seen = None
            self._prefetch_seen_ticks = 0
            return
        if entry_id != self._prefetch_seen:
            self._prefetch_seen = entry_id
            self._prefetch_seen_ticks = 1
            return
        self._prefetch_seen_ticks += 1
        if self._prefetch_seen_ticks != 2:
            return
        if entry_id in self._prefetching:
            return
        try:
            from browse import constants
            if not constants.cache_duration(1):
                return  # Debug logging bypasses the cache on purpose.
        except Exception:
            return
        self._prefetching.add(entry_id)
        threading.Thread(target=self._prefetch_entry, args=(entry,),
                         name='tmdbm-tv-prefetch', daemon=True).start()

    def _prefetch_entry(self, entry):
        entry_id = entry.get('id') or ''
        try:
            try:
                import guard
                guard.check()
                if xbmc.Player().isPlaying():
                    return
            except Exception:
                pass
            screen = self._screen_for_entry(entry)
            if screen is not None:
                screen.open()
        except Exception as exc:
            try:
                import guard
                if guard.is_abort(exc):
                    return
            except Exception:
                pass
            config.log('TV UI prefetch {} failed: {}'.format(
                entry_id, str(exc)[:120]))
        finally:
            self._prefetching.discard(entry_id)

    def _sync_rail(self):
        """Keep the two rail lists on the same entry: they are one menu."""
        try:
            focus = self.getFocusId()
            if focus not in (RAIL, RAIL_OPEN):
                return
            other = RAIL_OPEN if focus == RAIL else RAIL
            position = self.getControl(focus).getSelectedPosition()
            if self.getControl(other).getSelectedPosition() != position:
                self.getControl(other).selectItem(position)
        except Exception:
            pass

    def _apply_focus_color(self):
        # The tile frame is drawn once per colour and the matching one is
        # shown through this property, so the setting applies without a
        # re-render of the TV window XML. The same colour also tints the
        # Now playing bars through focus.hex.
        try:
            key = skin.focus_color_key()
        except Exception:
            key = 'white'
        try:
            self.setProperty('focus.hex',
                             skin.FOCUS_COLORS.get(key, 'FFFFFFFF'))
        except Exception:
            pass
        if key == self._focus_key:
            return
        self._focus_key = key
        try:
            self.setProperty('focus.color', key)
        except Exception:
            pass

    def _restart_plot_scroll(self):
        # Kodi counts the description's pause from when its scroll condition
        # turns true, not from when the text changes: the condition goes off
        # for a moment after each move, so every description gets the pause.
        if self._plot_timer:
            self._plot_timer.cancel()
        self.clearProperty(PLOT_SCROLL)
        self._plot_timer = threading.Timer(
            PLOT_SETTLE, self.setProperty, (PLOT_SCROLL, '1'))
        self._plot_timer.daemon = True
        self._plot_timer.start()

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
        if target.get('type') == 'now_playing':
            self._resume_player()
            return
        if target.get('type') == 'settings':
            was_tv_only = self.tv_only
            config.ADDON.openSettings()
            now_tv_only = config.start_in_tv_enabled()
            if was_tv_only and not now_tv_only:
                self._switch_to_classic()
                return
            if now_tv_only:
                self.tv_only = True
            self._apply_focus_color()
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
        if focus in (RAIL, RAIL_OPEN) or not self.entries:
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
        self.setProperty('screen.title',
                         lists.clean_title(screen.title) if screen else '')
        self.setProperty('message', '' if not screen or screen.rows
                         else (screen.message or config.T(32545) or
                               'No videos found'))
        for slot, control_id in enumerate(ROWS):
            control = self.getControl(control_id)
            control.reset()
            row = self._row(slot)
            self.setProperty('row%d.title' % slot,
                             lists.clean_title(row.title) if row else '')
            if not row:
                continue
            if row.listitems is None:
                row.listitems = [tiles.tile(item, avatar=row.avatars)
                                 for item in row.items]
            control.addItems(row.listitems)
            control.selectItem(row.pos if slot == 0 else 0)
        item = self._focused_item()
        self.setProperty('hero.image', (item or {}).get('thumb') or '')
        self._hero_soon(0)
        self._describe_soon()

    def _focused_item(self):
        row = self._row(0)
        if not row or not row.items:
            return None
        try:
            position = self.getControl(ROWS[0]).getSelectedPosition()
        except Exception:
            return None
        if 0 <= position < len(row.items):
            return row.items[position]
        return None

    def _hero_soon(self, delay=0.12):
        self._restart_plot_scroll()
        # Retry descriptions that a previous lookup left incomplete.
        self._describe_soon()
        self._hero_gen += 1
        gen = self._hero_gen

        def run():
            if delay:
                time.sleep(delay)
            self._update_hero(gen)

        threading.Thread(target=run, name='tmdbm-tv-hero',
                         daemon=True).start()

    def _update_hero(self, gen):
        try:
            if not self._alive or gen != self._hero_gen:
                return
            item = self._focused_item()
            if not item:
                self.setProperty('hero.image', '')
                return
            thumb = item.get('thumb') or ''
            self.setProperty('hero.image', thumb)
            self._owner_soon(item, gen)
            if not show_fanart():
                return
            channel_id = _channel_of(item)
            if not channel_id:
                return
            art = ytv.channel_art(channel_id)
            if art:
                art = lists.image_url(art)
            if not art or gen != self._hero_gen or not self._alive:
                return
            current = self._focused_item()
            if current and _channel_of(current) == channel_id:
                self.setProperty('hero.image', art)
        except Exception as exc:
            config.log('TV UI hero failed: {}'.format(exc))

    def _owner_soon(self, item, gen):
        """A mix or playlist tile carries no channel: read its videos' ones."""
        payload = item.get('payload') or {}
        if item.get('kind') != 'playlist' or payload.get('channel_id'):
            return
        playlist_id = str((item.get('target') or {}).get('playlist_id') or '')
        if not playlist_id or playlist_id in self._owners:
            return
        self._owners.add(playlist_id)

        def run():
            names = model.playlist_channels(
                playlist_id, video_id=model.thumb_video_id(payload))
            if not names:
                self._owners.discard(playlist_id)
                return
            if not self._alive:
                return
            label = ', '.join(names[:2])
            if len(names) > 2 or playlist_id.startswith('RD'):
                label += ', ' + (config.T(32651) or 'and more')
            line = '[COLOR FF00CED1]{}[/COLOR]'.format(label)
            payload['channel'] = names[0]
            item['channel'] = names[0]
            model.rebuild_meta(item)
            item['meta_line'] = line
            try:
                row = self._row(0)
                position = self.getControl(ROWS[0]).getSelectedPosition()
                if (row and row.listitems and 0 <= position < len(row.listitems)
                        and position < len(row.items)
                        and row.items[position] is item):
                    li = row.listitems[position]
                    li.setProperty('meta_line', line)
                    li.setProperty('meta_color', item.get('meta_color') or '')
                    li.setLabel2(item.get('meta') or '')
            except Exception:
                pass

        threading.Thread(target=run, name='tmdbm-tv-owner',
                         daemon=True).start()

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
        elif kind == 'comment':
            screen = self.screen
            comment = item.get('payload') or {}
            if (isinstance(screen, model.CommentsScreen)
                    and not item.get('heading')
                    and comment.get('replies_token')):
                self._push(model.CommentsScreen(
                    model.replies_label(comment.get('replies') or 0),
                    screen.video_id, thumb=screen.thumb,
                    token=comment['replies_token'],
                    parent_id=comment.get('id') or ''))
            else:
                self._comment_dialog(item)
        elif kind == 'sort':
            screen = self.screen
            if isinstance(screen, model.CommentsScreen):
                screen.set_order(item.get('order') or 'top')
                self._show_rows()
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

    def _comment_dialog(self, item):
        """Open a comment in its own window; the arrows move between them."""
        from .comment_dialog import CommentDialog
        comments_list = []
        screen = self.screen
        if isinstance(screen, model.CommentsScreen):
            for row in screen.rows:
                for entry in row.items:
                    if entry.get('kind') == 'comment':
                        comments_list.append(entry)
        index = next((position for position, entry
                      in enumerate(comments_list) if entry is item), 0)
        dialog = CommentDialog(
            'comment_dialog.xml', config.ADDON_PATH, 'Default', '1080i',
            comments=comments_list, index=index)
        try:
            dialog.doModal()
        finally:
            del dialog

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
        elif action == 'switch_account':
            self._switch_account()

    def _switch_account(self):
        from account import youtube_sync
        try:
            accounts = youtube_sync.accounts()
        except Exception as exc:
            self._notify(str(exc)[:140])
            return
        if not accounts:
            return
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
        if len(accounts) > 1:
            heading = config.T(32600) or 'Choose account'
            try:
                choice = xbmcgui.Dialog().select(
                    heading, labels, preselect=preselect)
            except TypeError:
                choice = xbmcgui.Dialog().select(heading, labels)
            if choice is None or choice < 0:
                return
        else:
            choice = 0
        chosen = accounts[choice]
        youtube_sync.select_account(chosen['page_id'], chosen['name'])
        self._notify(config.T(32601) or 'YouTube account switched')
        self._reload_current()
        try:
            import guard
            guard.worker(self._sync_account, name='tmdbm-tv-account-sync')
        except Exception:
            threading.Thread(target=self._sync_account, daemon=True).start()

    def _sync_account(self):
        try:
            from account import youtube_sync
            youtube_sync.sync_library()
        except Exception:
            pass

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
            # Autoplay moves to the next clip from the service, so
            # self.playing_id still names the previous one: the manifest URL
            # is what identifies the stream then. /mpd/ is this add-on's
            # manifest; without it Back treated a running queue as "nothing
            # playing" and left the TV UI for home.
            return ('/mpd/' in path or
                    'special://temp/yt_' in path or
                    'plugin://tmdbm.trailers' in path or
                    (self.playing_id and self.playing_id in path))
        except RuntimeError:
            return False

    def _rail_entries(self):
        return ([model.now_playing_entry()] if self.now_playing
                else []) + self.entries

    def _show_now_playing(self):
        """Put Now playing first in the rail while one of the add-on's clips
        plays, in the background too, and take it off when playback stops."""
        try:
            playing = self._playing()
        except Exception:
            playing = False
        if playing == self.now_playing:
            return
        self.now_playing = playing
        if self.entries and self._alive:
            try:
                self._fill_rail()
            except RuntimeError:
                pass

    def _resume_player(self):
        try:
            if self._playing():
                xbmc.executebuiltin('ActivateWindow(fullscreenvideo)')
        except Exception:
            pass

    def _play(self, item, audio_only=None, choose=False):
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
        mode, extra = 'play', None
        if choose:
            mode = 'play_quality'
        elif audio_only is not None:
            mode = 'play_as'
            extra = {'audio_only': '1' if audio_only else '0'}
        resume = self._resume_at(item)
        if resume and not choose:
            # Same choice the YouTube TV client offers on a partly played
            # clip; cancelling the menu leaves the row alone.
            choice = xbmcgui.Dialog().contextmenu([
                (config.T(32639) or 'Resume from {}').format(
                    lists.duration_label(resume)),
                config.T(32640) or 'Play from start'])
            if choice < 0:
                return
            if choice == 0:
                extra = dict(extra or {})
                extra['start'] = str(resume)
        before = self._playing_file()
        self._play_gen += 1
        gen = self._play_gen
        xbmc.executebuiltin('PlayMedia({})'.format(
            lists.play_url(payload, mode, extra=extra)))
        if not choose:
            # Audio only keeps running behind the list the viewer browses;
            # a video play is an explicit "show me this one" and comes to
            # the front once its stream is up.
            _audio = (config.get_bool('audio_only', False)
                      if audio_only is None else bool(audio_only))
            self._play_watch(gen, video_id, before, not _audio)
        if not payload.get('is_live'):
            threading.Thread(
                target=self._follow_playback, args=(video_id, gen),
                name='tmdbm-tv-progress', daemon=True).start()

    def _playing_file(self):
        try:
            player = xbmc.Player()
            return player.getPlayingFile() if player.isPlaying() else ''
        except RuntimeError:
            return ''

    def _resume_at(self, item):
        """Seconds to resume from, when this clip was left part way in."""
        try:
            pct = int(item.get('watched_pct') or 0)
            duration = int(item.get('duration') or 0)
        except (TypeError, ValueError):
            return 0
        if pct < 1 or pct >= 95 or duration <= 0:
            return 0
        return max(1, duration * pct // 100)

    def _kodi_busy(self):
        """Kodi's own busy dialog is open for this resolve.

        On Android PlayMedia keeps it up while the plugin extracts, so the
        skin pill on top would be a second spinner (and Kodi aborts when two
        busy dialogs overlap). The pill only fills the gap where Kodi shows
        nothing, which is the Windows timing.
        """
        try:
            return bool(
                xbmc.getCondVisibility('Window.IsActive(busydialognocancel)') or
                xbmc.getCondVisibility('Window.IsActive(busydialog)'))
        except Exception:
            return False

    def _requested_playing(self, video_id, before):
        """Whether the clip just asked for is the one now playing.

        The pill used to check the generic "is anything playing", which a
        song already running satisfied: switching tracks never showed it.
        The requested clip is identified by its id in the manifest URL, or -
        for the progressive fallback, whose URL has no id - by the stream
        having changed.
        """
        path = self._playing_file()
        if not path:
            return False
        if video_id and video_id in path:
            return True
        return not before or path != before

    def _play_watch(self, gen, video_id, before, bring_front):
        """Show the top-right pill only when the start actually takes a while.

        A cached clip opens in under a second, so the pill appears late and
        never flashes; a fresh extraction (or a blocked IP retry) gives the
        viewer the same indicator the listings use while the resolve runs.
        The chooser is skipped: its own dialog is the feedback.
        """
        threading.Thread(target=self._play_loading,
                         args=(gen, video_id, before, bring_front),
                         name='tmdbm-tv-play-busy', daemon=True).start()

    def _close_kodi_busy(self):
        """Dismiss Kodi's own resolve spinner: the TV pill is the indicator."""
        try:
            if xbmc.getCondVisibility('Window.IsActive(busydialognocancel)'):
                xbmc.executebuiltin(
                    'Dialog.Close(busydialognocancel,true)', True)
            if xbmc.getCondVisibility('Window.IsActive(busydialog)'):
                xbmc.executebuiltin('Dialog.Close(busydialog,true)', True)
        except Exception:
            pass

    def _play_loading(self, gen, video_id, before, bring_front):
        mon = xbmc.Monitor()

        def started():
            return gen == self._play_gen and \
                self._requested_playing(video_id, before)

        started_at = time.time()
        shown = False
        saw_busy = False
        try:
            while not mon.waitForAbort(0.05):
                if gen != self._play_gen:
                    return
                if started():
                    if bring_front:
                        self._to_front()
                    return
                if self._kodi_busy():
                    saw_busy = True
                    self._close_kodi_busy()
                if not shown and (saw_busy
                                  or time.time() - started_at >= 0.7):
                    self._busy(True)
                    shown = True
                if time.time() - started_at > 12.0:
                    return
        finally:
            if gen == self._play_gen:
                self._busy(False)

    def _to_front(self):
        try:
            # Kodi opens its own busy dialog for the resolve; activating a
            # window on top of it is the "busy refusal", so give it a moment
            # to close first.
            mon = xbmc.Monitor()
            for _ in range(20):
                if not self._kodi_busy():
                    break
                if mon.waitForAbort(0.1):
                    return
            if xbmc.getCondVisibility('Window.IsActive(13000)'):
                xbmc.executebuiltin('ActivateWindow(FullscreenVideo)')
        except Exception:
            pass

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

    def _follow_playback(self, video_id, gen):
        player = xbmc.Player()
        monitor = xbmc.Monitor()
        for _ in range(120):
            if gen != self._play_gen or self._hero_stop.is_set() \
                    or monitor.waitForAbort(0.5):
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
            if gen != self._play_gen or self._hero_stop.is_set() \
                    or monitor.waitForAbort(2):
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
        if not self._alive:
            return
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
                        payload.get('vdate') and not lists._date_is_channel(
                            payload):
                    continue
                self._described.add(video_id)
                wanted.append((video_id, item, li))
        if wanted:
            threading.Thread(target=self._describe, args=(wanted,),
                             name='tmdbm-tv-describe', daemon=True).start()

    def _describe(self, wanted):
        try:
            known = lists.fill_missing_meta(
                [item['payload'] for _, item, _ in wanted],
                timeout=20.0, workers=16)
        except Exception as exc:
            config.log('TV UI descriptions failed: {}'.format(exc))
            for video_id, _item, _li in wanted:
                self._described.discard(video_id)
            return
        if not self._alive:
            # The window closed while the lookups ran; its controls are gone.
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
            payload = item.get('payload') or {}
            if not payload.get('vdate') or not payload.get('snippet'):
                # The lookup came back without the missing fields (a failure
                # parked for an hour, or a clip that has none): let a later
                # pass try again instead of hiding it for this whole session.
                self._described.discard(video_id)
            try:
                li.setProperty('plot', item.get('plot') or '')
                li.setProperty('meta_line', item.get('meta_line') or '')
                li.setProperty('meta_color', item.get('meta_color') or '')
                li.setLabel2(item.get('meta') or '')
            except Exception:
                pass

    def _context_menu(self):
        screen = self.screen
        if isinstance(screen, model.CommentsScreen):
            if screen.is_replies:
                return
            choice = xbmcgui.Dialog().contextmenu([
                config.T(32647) or 'Top comments',
                config.T(32648) or 'Newest first'])
            if choice >= 0:
                screen.set_order('top' if choice == 0 else 'newest')
                self._show_rows()
            return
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
        if not payload.get('is_live'):
            choices.append((
                config.T(32588) or 'Play (choose quality)',
                lambda: self._play(item, choose=True)))
            _audio_on = config.get_bool('audio_only', False)
            choices.append((
                (config.T(32591) or 'Play (with video)') if _audio_on
                else (config.T(32590) or 'Play (audio only)'),
                lambda: self._play(item, audio_only=not _audio_on)))
        channel_id = item.get('channel_id') or ''
        if not channel_id:
            channel_id = lists._menu_channel_id(payload, video_id)
        if channel_id:
            title = (item.get('channel') or item.get('title') or
                     config.T(32152) or '')
            choices.append((config.T(32152) or 'Go to Channel',
                            lambda: self._push(model.ShelfScreen(
                                title, 'topic', channel_id))))
        choices.append((config.T(32650) or 'Rate',
                        lambda: self._rate_menu(video_id)))
        choices.append((config.T(32644) or 'Comments',
                        lambda: self._push(model.CommentsScreen(
                            config.T(32644) or 'Comments', video_id,
                            thumb=item.get('thumb') or ''))))
        for label, command in lists._song_menus(
                payload, video_id, channel_actions=False,
                play_actions=False):
            choices.append((label,
                            lambda command=command:
                            self._run_context(command)))
        choice = xbmcgui.Dialog().contextmenu(
            [label for label, _ in choices])
        if choice >= 0:
            self._guarded(choices[choice][1])

    def _run_context(self, command):
        reload_after = any(token in command for token in (
            'mode=no_autoplay', 'mode=unblock', 'mode=block_channel',
            'mode=block_artist'))
        xbmc.executebuiltin(command, True)
        if reload_after:
            self._reload_current()

    def _rate_menu(self, video_id):
        """Rate opens a small menu of its own, like the resume one."""
        choice = xbmcgui.Dialog().contextmenu([
            '[B][COLOR FF00FF7F]{}[/COLOR][/B]'.format(config.T(32641) or 'Like'),
            '[B][COLOR FFFF5555]{}[/COLOR][/B]'.format(config.T(32642) or 'Dislike')])
        if choice < 0:
            return
        self._rate(video_id, 'like' if choice == 0 else 'dislike')

    def _rate(self, video_id, status):
        """Like or dislike on the connected account, off the UI thread."""
        def run():
            try:
                from account import youtube_sync
                saved = youtube_sync.rate_video(video_id, status)
            except Exception as exc:
                self._notify(str(exc)[:140])
                return
            if saved:
                self._notify(config.T(32643) or 'Rating saved')

        threading.Thread(target=run, name='tmdbm-tv-rate',
                         daemon=True).start()

    def _busy(self, on):
        if not self._alive:
            return
        try:
            self.setProperty('busy', 'loading' if on else '')
        except Exception:
            pass

    def _notify(self, message):
        try:
            xbmcgui.Dialog().notification(
                config.ADDON.getAddonInfo('name'), message,
                config.addon_icon(), 4000, sound=False)
        except Exception:
            pass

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