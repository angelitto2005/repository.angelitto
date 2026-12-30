"""Full-screen TV interface for TMDb Movies (single poster row + category tabs)."""
import json
import os
import re
import threading
import time
import traceback
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import xbmc
import xbmcgui
import xbmcvfs

from resources.lib.core.config import ADDON
from resources.lib.tvui import contextmenu, data, menu, model, tiles

RAIL = 100
RAIL_OPEN = 101
PAGE_PREV = 130
PAGE_NEXT = 131
TABS = 210
ROW = 200
ROW_WIDE = 201
CALENDAR_MODES = {
    'trakt_calendar', 'tmdb_calendar_my', 'mdblist_calendar',
    'simkl_calendar', 'punchplay_calendar',
}
ACTION_BACK = (9, 10, 92)
# Trailer aspect, used to crop baked-in black bars.
TRAILER_ASPECTS = (0.0, 2.39, 2.35, 2.20, 2.00, 1.85)
LABEL_OPEN = '[B][COLOR FF6AFB92]Open[/COLOR][/B]'
LABEL_PLAY = '[B][COLOR FF6AFB92]Play[/COLOR][/B]'
LABEL_REFRESH = '[COLOR FF8899AA]Refresh[/COLOR]'
LABEL_SWITCH = ('[B][COLOR FF00CED1]Switch [/COLOR]'
                '[COLOR FFF70D1A]Trailer[/COLOR][/B]')
ACTION_CONTEXT = 117
BEAT_PROP = 'tmdbmovies_tv_beat'
CLOSE_PROP = 'tmdbmovies_tv_close'
CLOSED_PROP = 'tmdbmovies_tv_closed'
SETTINGS_PROP = 'tmdbmovies_tv_settings'
ROWS_PROP = 'tmdbmovies_tv_rows'


def _cal_diff(li):
    try:
        return int(li.getProperty('cal_diff') or 0)
    except Exception:
        return 0


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[TMDb Movies TV] ' + str(message), level)


class TVWindow(xbmcgui.WindowXML):
    def __init__(self, *args, **kwargs):
        self.tv_only = bool(kwargs.pop('tv_only', False))
        super().__init__(*args, **kwargs)
        self.leave_target = None
        self.entries = []
        self.stack = []
        self.home = None
        self.current_id = 'home'
        self._alive = False
        self._stop = threading.Event()
        self._beat_ts = 0.0
        self._ui_lock = threading.RLock()
        self._screens = {}
        self._row_version = None
        self._tab_rows = []
        self._last_hero = None
        self._busy_state = None
        self._last_action = 0.0
        self._hero_art = '0'
        self._art_quality_seen = None
        self._was_playing = False
        self._playing_mark = ''
        self._playing_since = 0.0
        self._prev_focus = None
        self._last_focus = 0
        self._tab_lock_until = 0.0
        self._row_settle_until = 0.0
        self._back_lock_until = 0.0
        self._back_ts = 0.0
        self._row_id = ROW
        self._focus_row_pending = False
        self._refresh_due = 0.0
        self._rows_refresh_due = 0.0
        self._play_refresh_due = 0.0
        self._motto_seen = None
        self._setting_check = 0.0
        self._provider_refresh_due = 0.0
        self._provider_seen = ''
        self._info_dim = None
        self._info_return_row = False
        self._return_to_row = False
        self._playing_now = False
        self._now_playing = False
        self._tv_play_own = False
        self._tv_play_pending = False
        self._tv_play_pending_until = 0.0
        self._trailer_play = False
        self._trailer_playing = False
        self._row_base = 0
        self._page_buttons = {}
        self._window_id = 0
        try:
            self._settings_seen = xbmcgui.Window(10000).getProperty(SETTINGS_PROP)
        except Exception:
            self._settings_seen = ''
        try:
            self._rows_seen = xbmcgui.Window(10000).getProperty(ROWS_PROP)
        except Exception:
            self._rows_seen = ''
        self._meta_requested = set()
        self._preview_key = None
        self._preview_params = None
        self._preview_due = 0.0
        self._preview_gen = 0
        self._preview_on = False
        self._preview_full = False
        self._preview_starting = 0.0
        # Only a mute we set ourselves; never undo the viewer's mute.
        self._mute_owned = False
        self._mute_checked = 0.0
        self._mute_until = 0.0
        self._preview_lost = 0.0
        # When the no-video (stalled) state started.
        self._preview_novideo = 0.0
        # Stall lines Kodi writes to its log are watched for in this file.
        self._log_path = ''
        self._log_pos = 0
        self._log_stalls = 0
        self._log_scan = 0.0
        self._preview_playing_url = ''
        # Abandoned preview URL; the watch loop stops it if it opens late.
        self._abandon_url = ''
        self._abandon_until = 0.0
        self._abandon_blank = 0.0
        # The janitor must not cut the viewer's own playback.
        self._user_play_until = 0.0
        # Loading pill state while the plugin prepares a source.
        self._resolving_since = 0.0
        self._preview_seek_to = -1
        self._preview_seek_until = 0.0
        self._preview_seek_last = 0.0
        self._preview_cache = {}
        self._preview_serial = threading.Lock()
        self._preview_quiet_until = 0.0
        self._preview_opts = None
        self._preview_keep = 0.0
        self._menu_open = False
        self._focus_key = None
        self._focus_checked = 0.0
        self._full_win = None
        self._full_open = 0.0
        self._full_closed = 0.0

    def _apply_focus_color(self):
        # One focus ring per colour; shown by this property (no re-render).
        try:
            from resources.lib.tvui import skin
            key = skin.focus_color_key()
        except Exception:
            return
        if key == self._focus_key:
            return
        self._focus_key = key
        try:
            self.setProperty('focus.color', key)
        except Exception:
            pass
        try:
            # The color itself, for controls that cannot be drawn once per
            # colour (the now playing bars' tint).
            self.setProperty('focus.colorhex',
                             skin.FOCUS_COLORS.get(key, 'FFFFFFFF'))
        except Exception:
            pass

    def onInit(self):  # noqa: N802
        try:
            self._window_id = xbmcgui.getCurrentWindowId()
        except Exception:
            self._window_id = 0
        self._apply_focus_color()
        if self._alive:
            # Re-shown after fullscreen: keep model, only repaint.
            log('oninit re-show, repaint')
            self._beat(True)
            try:
                self._show_now_playing()
                self._show_screen()
                if ((self._prev_focus in (ROW, ROW_WIDE)
                     or self._preview_on)
                        and time.time() - self._back_ts > 2.0):
                    self._focus_row_pending = True
                    self._return_to_row = True
                    if self._preview_on:
                        # Focus briefly parks on tabs after re-activation.
                        self._preview_keep = time.time() + 1.5
            except Exception:
                log('re-init repaint: ' + traceback.format_exc(),
                    xbmc.LOGERROR)
            return
        self._alive = True
        self._beat(True)
        try:
            self.setProperty('page.prev', '')
            self.setProperty('page.next', '')
            self.setProperty('row.kind', '')
            self.setProperty('hero.provider_icon', self._provider_icon())
            try:
                self._provider_seen = data.provider()
            except Exception:
                self._provider_seen = ''
            self._hero_art = ADDON.getSetting('tvui_hero_art') or '0'
            self.home = model.HomeScreen()
            self._restore_home_cache()
            self.stack = [self.home]
            self.entries = model.rail_entries()
            self._show_now_playing(refill=False)
            self._fill_rail()
            self._show_screen()
            self._prev_focus = TABS
        except Exception:
            log('open failed: ' + traceback.format_exc(), xbmc.LOGERROR)
            raise
        threading.Thread(target=self._watch, name='tmdbmovies-tv-watch',
                         daemon=True).start()
        threading.Thread(target=self._ensure_focus, name='tmdbmovies-tv-focus',
                         daemon=True).start()
        if (ADDON.getSetting('tvui_warm') or 'true') != 'false':
            threading.Thread(target=self._warm, name='tmdbmovies-tv-warm',
                             daemon=True).start()

    def _ensure_focus(self):
        for _ in range(30):
            if self._stop.wait(0.1) or not self._alive:
                return
            try:
                if self.getFocusId():
                    return
                self.setFocusId(TABS)
                self._prev_focus = TABS
            except Exception:
                pass

    def _restore_home_cache(self):
        try:
            cached = data.load_home_cache()
        except Exception:
            cached = {}
        if not self.home or not cached:
            return
        for tab in self.home.tabs:
            saved = cached.get(tab.url or '')
            if not saved:
                continue
            entries = []
            for item in saved.get('entries') or []:
                if not isinstance(item, dict) or 'snap' not in item:
                    continue
                entries.append({'url': item.get('url') or '',
                                'folder': bool(item.get('folder')),
                                'poster_row': bool(item.get('poster_row')),
                                'video_row': bool(item.get('video_row')),
                                'li': None, 'snap': item['snap']})
            if entries:
                tab.entries = entries
                tab.pos = int(saved.get('pos') or 0)
                tab.mark_stale()

    def _save_home_cache(self):
        try:
            if not self.home:
                return
            with self._ui_lock:
                tabs = [(t.url, t.pos, t.entries) for t in self.home.tabs]
                collected = data.collect_home_cache(tabs)
            data.write_home_cache(collected)
        except Exception:
            log('home cache save failed: ' + traceback.format_exc(),
                xbmc.LOGERROR)

    def close(self):
        self._save_home_cache()
        try:
            self._preview_stop()
        except Exception:
            pass
        if self._abandon_url:
            # Window closing: cut a swallowed stop unconditionally.
            try:
                xbmc.Player().stop()
            except Exception:
                pass
            self._abandon_url = ''
            self._abandon_until = 0.0
        self._tv_play_own = False
        self._tv_play_pending = False
        self._playing_mark = ''
        self._now_playing = False
        self._alive = False
        self._stop.set()

        try:
            props = xbmcgui.Window(10000)
            props.setProperty(CLOSED_PROP, str(time.time()))
            props.clearProperty(BEAT_PROP)
            props.clearProperty(CLOSE_PROP)
            props.clearProperty('tmdbmovies.from_tv')
            props.clearProperty('tmdbmovies.play_resolving')
        except Exception:
            pass
        with self._ui_lock:
            try:
                super().close()
            except Exception:
                pass

    def _beat(self, force=False):
        now = time.time()
        if force or now - self._beat_ts >= 1.0:
            self._beat_ts = now
            try:
                xbmcgui.Window(10000).setProperty(BEAT_PROP, str(now))
            except Exception:
                pass

    @property
    def screen(self):
        return self.stack[-1] if self.stack else None

    def _rail_entries(self):
        if not self._now_playing:
            return self.entries
        now = {
            'id': 'now_playing',
            'title': 'Now Playing',
            'icon': '',
            'kind': 'now_playing',
            'now_playing': True,
        }
        return [now] + list(self.entries)

    def _remember_playing_file(self):
        try:
            path = xbmc.Player().getPlayingFile() or ''
            if path:
                xbmcgui.Window(10000).setProperty(
                    'tmdbmovies.tv_playing_file', path)
        except Exception:
            pass

    def _own_playback_active(self, playing=None):
        try:
            if playing is None:
                playing = xbmc.Player().isPlaying()
        except Exception:
            playing = False
        if not playing:
            return False
        if self._tv_play_own:
            return True
        try:
            props = xbmcgui.Window(10000)
            path = xbmc.Player().getPlayingFile() or ''
            if path:
                for key in ('tmdbmovies.tv_playing_file',
                            'tmdbmovies.playing_file'):
                    if props.getProperty(key) == path:
                        return True
                return False
            return bool(props.getProperty('tmdbmovies.playing_token'))
        except Exception:
            return False

    def _show_now_playing(self, refill=True):
        playing = self._own_playback_active()
        try:
            self.setProperty('now.playing', '1' if playing else '')
        except Exception:
            pass
        if playing == self._now_playing:
            return
        self._now_playing = playing
        if refill and self._alive and self.entries:
            try:
                self._fill_rail()
            except Exception:
                log('now playing rail: ' + traceback.format_exc(),
                    xbmc.LOGERROR)

    def _fill_rail(self):
        entries = self._rail_entries()
        keep_id = ''
        try:
            focus = self.getFocusId()
        except Exception:
            focus = 0
        if focus in (RAIL, RAIL_OPEN):
            try:
                item = self.getControl(focus).getSelectedItem()
                if item is not None:
                    keep_id = item.getProperty('id') or ''
            except Exception:
                keep_id = ''
        wanted = self.current_id
        if keep_id and any(entry['id'] == keep_id for entry in entries):
            wanted = keep_id
        selected = 0
        for index, entry in enumerate(entries):
            if entry['id'] == wanted:
                selected = index
                break
        for control_id in (RAIL, RAIL_OPEN):
            control = self.getControl(control_id)
            control.reset()
            for entry in entries:
                control.addItem(tiles.rail_item(
                    entry['title'], entry.get('icon'),
                    entry['id'] == self.current_id,
                    bool(entry.get('now_playing')),
                    entry['id']))
            spacer = xbmcgui.ListItem('')
            spacer.setProperty('spacer', '1')
            control.addItem(spacer)
            control.selectItem(selected)

    def _sync_rail(self, focus):
        other = RAIL_OPEN if focus == RAIL else RAIL
        try:
            position = self.getControl(focus).getSelectedPosition()
            target = self.getControl(other)
            if target.getSelectedPosition() != position:
                target.selectItem(position)
        except Exception:
            pass

    def _sync_rail_soon(self):
        # Kodi moves the focused rail only after onAction returns; copy it a
        # moment later instead of waiting for the 200 ms tick, which made the
        # visible open rail lag and skip entries on held keys.
        def run():
            try:
                if not self._alive:
                    return
                focus = self.getFocusId()
                if focus in (RAIL, RAIL_OPEN):
                    self._sync_rail(focus)
            except Exception:
                pass

        timer = threading.Timer(0.015, run)
        timer.daemon = True
        timer.start()

    def _fill_tabs(self):
        screen = self.screen
        control = self.getControl(TABS)
        control.reset()
        self._tab_rows = []
        if not screen:
            return
        for index, tab in enumerate(screen.tabs):
            li = tiles.tab_item(tab.title, index == screen.active)
            self._tab_rows.append(li)
        control.addItems(self._tab_rows)
        control.selectItem(screen.active)
        # Position 0 is transient after addItems until selectItem applies.
        self._tab_lock_until = time.time() + 0.6

    def _reflect_tabs(self):
        screen = self.screen
        if not screen:
            return
        for index, li in enumerate(self._tab_rows):
            try:
                li.setProperty('active',
                               '1' if index == screen.active else '0')
            except Exception:
                pass
        try:
            self.getControl(TABS).selectItem(screen.active)
        except Exception:
            pass

    def _show_screen(self):
        with self._ui_lock:
            self._row_version = None
            self._last_hero = None
            screen = self.screen
            single = bool(screen and len(screen.tabs) == 1)
            self.setProperty('single_tab', '1' if single else '')
            self.setProperty('single_tab.title',
                             screen.tabs[0].title if single else '')
            self._fill_tabs()
            self._activate_current()
            self._freeze_inactive()

    def _activate_current(self):
        screen = self.screen
        tab = screen.tab() if screen else None
        if tab is None:
            self._clear_row('No categories')
            return
        if tab.entries is not None:
            self._fill_row(tab)
            self._row_version = (id(screen), screen.active, tab.version)
        else:
            self._clear_row('Loading...')
            self._start_tab(tab)

    def _start_tab(self, tab):
        if tab.entries is None and not tab.loading:
            threading.Thread(target=tab.load, name='tmdbmovies-tv-row',
                             daemon=True).start()

    def _freeze_inactive(self):
        """Keep only the visible row's ListItems, snapshots for the rest."""
        try:
            current = self.screen
            keep = current.tab() if current else None
            screens = [self.home]
            screens.extend(self._screens.values())
            for screen in screens:
                if screen is None:
                    continue
                for tab in screen.tabs:
                    if tab is keep or tab.loading:
                        continue
                    if tab.entries:
                        data.freeze_entries(tab.entries)
        except Exception:
            log('freeze rows: ' + traceback.format_exc(), xbmc.LOGERROR)

    def _clear_row(self, message):
        for control_id in (ROW, ROW_WIDE):
            try:
                self.getControl(control_id).reset()
            except Exception:
                pass
        self._row_id = ROW
        self.setProperty('row.kind', '')
        self.setProperty('message', message or '')
        self.setProperty('page.prev', '')
        self.setProperty('page.next', '')
        self.setProperty('row.count', '')
        self.setProperty('row.source_icon', '')
        self.setProperty('row.source', '')

    def _row_source(self, tab, count, known=False):
        """Bottom-left badge: where this row's list comes from + how many tiles.

        The icon is the TMDb one or the active provider's, so a row that can be
        served by either (watchlist, Up Next, calendar) says which one it used;
        screens whose URL names no source (a show's seasons, search results)
        show the count only. Everything is local (no add-on call, no network),
        so it costs nothing.
        """
        try:
            url = (tab.url if tab is not None else '') or ''
            source = data.source_of(url)
            self.setProperty('row.source', source)
            show_icon = bool(count) and (known or data.source_known(url))
            self.setProperty('row.source_icon',
                             data.source_icon(url) if show_icon else '')
            label = ''
            if count:
                label = '%d item%s' % (count, '' if count == 1 else 's')
                page = (len(tab.history) if tab is not None else 0) + 1
                if page > 1:
                    label += '  \u2022  page %d' % page
                self.setProperty('row.count', label)
            else:
                self.setProperty('row.count', '')
            log('row source {}: {}'.format(source, label or '0 items'),
                xbmc.LOGDEBUG)
        except Exception:
            log('row source failed: ' + traceback.format_exc(), xbmc.LOGERROR)
            self.setProperty('row.count', '')
            self.setProperty('row.source_icon', '')

    def _reflect_pages(self, tab):
        links = {}
        if tab is not None:
            try:
                links = data.page_links(tab.url)
            except Exception:
                links = {}
        has_prev = bool(links.get('prev')) or bool(
            tab.history if tab is not None else [])
        self.setProperty('page.prev', '1' if has_prev else '')
        self.setProperty('page.next', '1' if links.get('next') else '')

    def _page(self, step):
        with self._ui_lock:
            screen = self.screen
            tab = screen.tab() if screen else None
            if tab is None or tab.loading:
                return
            try:
                links = data.page_links(tab.url)
            except Exception:
                links = {}
            current = tab.url
            if step > 0:
                url = links.get('next') or ''
                if not url or not tab.goto(url):
                    return
                tab.history.append(current)
            else:
                if tab.history:
                    url = tab.history[-1]
                else:
                    url = links.get('prev') or ''
                if not url or not tab.goto(url):
                    return
                if tab.history:
                    tab.history.pop()
            self._row_version = None
            self._last_hero = None
            self._focus_row_pending = True
            self._clear_row('Loading...')
            self._start_tab(tab)

    def _fill_row(self, tab):
        entries = tab.entries or []
        # Background rows rebuild from snapshots locally (no network).
        data.thaw_entries(entries)
        items = []
        for entry in entries:
            try:
                li = tiles.prepare(entry)
            except Exception:
                log('tile prepare failed: ' + traceback.format_exc(),
                    xbmc.LOGERROR)
                li = None
            if li is not None:
                items.append(li)
        wide = bool(items) and all(
            li.getProperty('tile_kind') == 'episode' for li in items)
        if not wide and items:
            try:
                mode = data._mode_of(tab.url or '')
            except Exception:
                mode = ''
            if mode in CALENDAR_MODES and any(
                    li.getProperty('tile_kind') == 'episode' for li in items):
                wide = True
        control_id = ROW_WIDE if wide else ROW
        other_id = ROW if wide else ROW_WIDE
        try:
            self.getControl(other_id).reset()
        except Exception:
            pass
        self._row_id = control_id
        self.setProperty('row.kind', 'episode' if wide else '')
        self._row_base = len(items)
        # Home rows always have a source; others show the icon only if named.
        self._row_source(tab, self._row_base,
                         known=self.screen is self.home)
        self._page_buttons = {}
        try:
            links = data.page_links(tab.url or '') or {}
        except Exception:
            links = {}
        pages = []
        if tab.history or links.get('prev'):
            pages.append(('prev', 'Previous page', 'page_arrow_left.png'))
        if links.get('next'):
            pages.append(('next', 'Next page', 'page_arrow_right.png'))
        for kind, label, icon in pages:
            li = xbmcgui.ListItem(label)
            li.setProperty('tile_kind', 'page')
            li.setProperty('page_kind', kind)
            li.setProperty('tile_label', label)
            li.setArt({'icon': data._tv_media(icon),
                       'thumb': data._tv_media(icon)})
            self._page_buttons[len(items)] = kind
            items.append(li)
        control = self.getControl(control_id)
        control.reset()
        if items:
            control.addItems(items)
            position = min(max(tab.pos, 0), len(items) - 1)
            # Transient position 0 after addItems must not overwrite tab.pos.
            self._row_settle_until = time.time() + 0.6
            control.selectItem(position)
            self.setProperty('message', '')
            if self._focus_row_pending:
                try:
                    self.setFocusId(control_id)
                    if self.getFocusId() == control_id:
                        self._focus_row_pending = False
                        self._return_to_row = False
                        self._settle_selection(control_id, position)
                except Exception:
                    pass
        else:
            if tab.loading or tab.entries is None:
                self.setProperty('message', 'Loading...')
            elif tab.error:
                self.setProperty('message', 'Could not load this row')
            else:
                self.setProperty('message', 'No items')
        self._reflect_pages(tab)

    def _settle_selection(self, control_id, position):
        started = self._last_action

        def run():
            for delay in (0.05, 0.2, 0.45):
                if self._stop.wait(delay) or not self._alive:
                    return
                if self._last_action != started:
                    # Keep the viewer's newer selection, don't pull it back.
                    return
                try:
                    self.getControl(control_id).selectItem(position)
                except Exception:
                    return
        threading.Thread(target=run, name='tmdbmovies-tv-settle',
                         daemon=True).start()

    def _save_pos(self):
        screen = self.screen
        tab = screen.tab() if screen else None
        if not tab or not tab.entries:
            return
        try:
            position = self.getControl(self._row_id).getSelectedPosition()
            if 0 <= position < max(self._row_base, 1):
                tab.pos = position
        except Exception:
            pass

    def _resolving(self):
        try:
            return xbmcgui.Window(10000).getProperty(
                'tmdbmovies.play_resolving') == '1'
        except Exception:
            return False

    def _resolving_active(self):
        # Pill while the plugin prepares a source; 25s failsafe below.
        if not self._resolving():
            self._resolving_since = 0.0
            return False
        now = time.time()
        if not self._resolving_since:
            self._resolving_since = now
        try:
            if xbmc.getCondVisibility('Player.HasVideo'):
                # First frame: pill done even if the flag is still set.
                win = xbmcgui.Window(10000)
                win.clearProperty('tmdbmovies.play_resolving')
                win.clearProperty('tmdbmovies.from_tv')
                self._resolving_since = 0.0
                return False
        except Exception:
            pass
        if now - self._resolving_since > 25.0:
            try:
                if not xbmc.getCondVisibility('Player.HasVideo'):
                    win = xbmcgui.Window(10000)
                    win.clearProperty('tmdbmovies.play_resolving')
                    win.clearProperty('tmdbmovies.from_tv')
                    self._resolving_since = 0.0
                    return False
            except Exception:
                pass
        return True


    def _update_busy(self, tab):
        busy = bool(tab and tab.entries is None) or self._resolving_active()
        if busy and self._busy_state == '1':
            return
        if not busy and not self._busy_state:
            return
        self._busy_state = '1' if busy else None
        self.setProperty('busy', 'Loading' if busy else '')

    def _current_entry(self):
        screen = self.screen
        tab = screen.tab() if screen else None
        if not tab or not tab.entries:
            return None
        try:
            focus = self.getFocusId()
        except Exception:
            focus = 0
        if focus == self._row_id and time.time() >= self._row_settle_until:
            try:
                position = self.getControl(self._row_id).getSelectedPosition()
            except Exception:
                position = tab.pos
            if 0 <= position < len(tab.entries):
                tab.pos = position
                return tab.entries[position]
            if position >= self._row_base:
                return None
        position = min(max(tab.pos, 0), len(tab.entries) - 1)
        return tab.entries[position]

    def _provider_icon(self):
        try:
            prov = data.provider()
            if prov in ('trakt', 'mdblist', 'simkl', 'punchplay'):
                return (data._media_path() + prov + '.png').replace('\\', '/')
            root = data._addon_path().replace('\\', '/').rstrip('/')
            return root + '/icon.png'
        except Exception:
            return ''

    def _premiered_suspect(self, tag, media_type, parts):
        if media_type == 'episode' or not parts.get('premiered') or tag is None:
            return False
        try:
            year = int(tag.getYear() or 0)
        except Exception:
            year = 0
        if not year:
            return False
        for token in re.findall(r'\d+', tiles.clean(parts['premiered'])):
            if len(token) == 4:
                return abs(year - int(token)) > 2
        return False

    def _fill_meta_parts(self, entry, tag, media_type, parts, key=None):
        suspect = self._premiered_suspect(tag, media_type, parts)
        if (parts['premiered'] and parts['runtime'] and parts['rated']
                and not suspect):
            return
        params = {}
        try:
            params = dict(parse_qsl(urlsplit(entry.get('url') or '').query))
        except Exception:
            params = {}
        tmdb = ''
        try:
            tmdb = str(tag.getUniqueID('tmdb') or '') if tag is not None else ''
        except Exception:
            tmdb = ''
        if not tmdb:
            tmdb = str(params.get('tmdb_id') or params.get('tmdb') or '')
        if not tmdb or tmdb.lower() == 'none':
            return
        is_episode = media_type == 'episode'
        kind = 'movie' if media_type == 'movie' else 'tv'
        if suspect:
            parts['premiered'] = ''
        meta = None
        if (parts['rating'] <= 0 or not parts['rated'] or not parts['runtime']
                or (not is_episode and not parts['premiered'])):
            try:
                from resources.lib.api.tmdb_api import _get_cached_details
                meta = _get_cached_details(tmdb, kind) or None
            except Exception:
                meta = None
            if not meta:
                try:
                    from resources.lib.providers.trakt_sync import (
                        get_tmdb_item_details_from_db)
                    meta = get_tmdb_item_details_from_db(tmdb, kind)
                except Exception:
                    meta = None
        if meta:
            if not parts['premiered'] and not is_episode:
                date_val = (meta.get('release_date') or
                            meta.get('first_air_date') or '')
                if date_val:
                    parts['premiered'] = tiles.premiered_colored(
                        tiles.format_date(date_val))
            if not parts['runtime']:
                minutes = meta.get('runtime') or 0
                if not minutes and kind == 'tv':
                    runtimes = meta.get('episode_run_time') or []
                    if runtimes:
                        minutes = runtimes[0] or 0
                if minutes:
                    parts['runtime'] = tiles.runtime_text(int(minutes) * 60)
            if not parts['rated']:
                mpaa_val = str(meta.get('mpaa') or '').strip()
                if mpaa_val:
                    parts['rated'] = tiles.age_text(mpaa_val)
            if parts['rating'] <= 0:
                try:
                    vote = float(meta.get('vote_average') or 0)
                except (TypeError, ValueError):
                    vote = 0.0
                if vote > 0:
                    parts['rating'] = vote
                    parts['stars_level'] = max(0, min(10, int(vote + 0.5)))
        if is_episode and not parts['premiered']:
            try:
                season = int(tag.getSeason() or 0)
                epno = int(tag.getEpisode() or 0)
            except Exception:
                season = epno = 0
            if season and epno:
                try:
                    from resources.lib.providers.trakt_sync import (
                        get_tmdb_season_details_from_db)
                    show_id = str(params.get('tmdb_id') or tmdb)
                    data = get_tmdb_season_details_from_db(show_id, season)
                    for ep in (data or {}).get('episodes') or []:
                        try:
                            number = int(ep.get('episode_number') or 0)
                        except (TypeError, ValueError):
                            number = 0
                        if number == epno:
                            date_val = ep.get('air_date') or ''
                            if date_val:
                                parts['premiered'] = tiles.premiered_colored(
                                    tiles.format_date(date_val))
                            break
                except Exception:
                    pass
        missing = ((not parts['premiered'] and not is_episode)
                   or not parts['runtime'])
        if missing and tmdb not in self._meta_requested:
            self._meta_requested.add(tmdb)
            threading.Thread(target=self._warm_item_details,
                             args=(tmdb, kind, key),
                             name='tmdbmovies-tv-meta', daemon=True).start()

    def _warm_item_details(self, tmdb, kind, key):
        if self._stop.wait(0.8):
            return
        if self._last_hero != key:
            return
        try:
            from resources.lib.api.tmdb_api import get_tmdb_item_details
            get_tmdb_item_details(tmdb, kind, lightweight=True)
        except Exception:
            log('meta warm failed: ' + traceback.format_exc(), xbmc.LOGERROR)
        self._last_hero = None

    def _update_hero(self):
        entry = self._current_entry()
        if not entry:
            self._preview_clear()
            if self._last_hero != 'none':
                self._last_hero = 'none'
                for prop in ('hero.image', 'hero.card', 'hero.logo', 'hero.star_level',
                             'hero.rat_tmdb', 'hero.rat_imdb', 'hero.rat_trakt',
                             'hero.premiered', 'hero.rated', 'hero.runtime',
                             'hero.header', 'hero.ends', 'hero.plot',
                             'hero.body', 'hero.mode', 'hero.episode', 'hero.genre',
                             'hero.calendar', 'hero.calendar_caption',
                             'hero.calendar_caption_color'):
                    self.setProperty(prop, '')
                title = ''
                tab = self.screen.tab() if self.screen else None
                if tab is not None and tab.title:
                    title = tab.title
                elif self.screen:
                    title = self.screen.title
                self.setProperty('hero.title', title)
            return
        li = entry.get('li')
        if li is None:
            return
        key = (entry.get('url'), li.getLabel())
        if key == self._last_hero:
            return
        self._last_hero = key
        tag = None
        try:
            tag = li.getVideoInfoTag()
        except Exception:
            tag = None
        art = {}
        for name in ('thumb', 'poster', 'tvshow.poster', 'season.poster',
                     'fanart', 'landscape',
                     'clearlogo', 'logo', 'tvshow.clearlogo', 'tvshow.fanart',
                     'icon'):
            try:
                art[name] = li.getArt(name) or ''
            except Exception:
                art[name] = ''
        media_type = ''
        if tag is not None:
            try:
                media_type = tag.getMediaType() or ''
            except Exception:
                media_type = ''
        art_card = ''
        if (not entry.get('poster_row') and media_type != 'episode'
                and li.getProperty('icon_tile') != '1'):
            fan = art['fanart'] or art['landscape']
            if fan and fan not in (art['poster'], art['thumb']):
                art_card = fan
        if li.getProperty('icon_tile') == '1':
            image = ''
            poster_mode = False
        elif media_type == 'episode':
            # TV card always shows the episode still, then show fanart.
            still = art['thumb'] or art['landscape'] or ''
            if still and still in (art['tvshow.poster'], art['season.poster']):
                still = ''
            fanart = art['fanart'] or art['tvshow.fanart'] or ''
            # Same right-side card as movies and shows, never full-bleed.
            image = ''
            art_card = still or fanart
            poster_mode = False
        elif self._hero_art == '1':
            image = art['thumb'] or art['poster'] or art['fanart'] or ''
            poster_mode = bool(image) and media_type in (
                'movie', 'tvshow', 'tv', 'season')
        else:
            wide = art['fanart'] or art['landscape']
            if wide and wide in (art['poster'], art['thumb']):
                wide = ''
            image = wide
            poster_mode = False
        logo = (art['clearlogo'] or art['logo'] or art['tvshow.clearlogo'])
        if logo and not logo.startswith(
                ('http', 'image://', 'special://', 'file://')):
            # Broken logo path: fall back to the name.
            logo = ''
        title = ''
        if tag is not None:
            try:
                title = tag.getTitle() or ''
            except Exception:
                title = ''
        if media_type == 'episode':
            show = ''
            if tag is not None:
                for getter in ('getTVShowTitle', 'getTvShowTitle'):
                    try:
                        show = getattr(tag, getter)() or ''
                    except Exception:
                        show = ''
                    if show:
                        break
            if not show:
                label = tiles.clean(li.getLabel())
                marker = label.find(' - S')
                if marker > 0:
                    show = label[:marker]
            if show:
                title = show
        title = tiles.clean(title) or tiles.clean(li.getLabel())
        plot = tiles.hero_plot(tag)
        parts = tiles.hero_parts(tag)
        if not parts['rated']:
            try:
                mpaa_val = (li.getProperty('mpaa') or '').strip()
            except Exception:
                mpaa_val = ''
            if mpaa_val:
                parts['rated'] = tiles.age_text(mpaa_val)
        self._fill_meta_parts(entry, tag, media_type, parts, key)
        episode_line = tiles.hero_episode(tag)
        try:
            if (episode_line and li.getProperty('cal_row') == '1'
                    and '[COLOR' not in episode_line):
                # Calendar: episode name silver, magenta if not aired yet.
                episode_line = '[COLOR %s]%s[/COLOR]' % (
                    'FFE238EC' if _cal_diff(li) > 0 else 'FFCCCCFF',
                    episode_line)
        except Exception:
            pass
        header = tiles.hero_header(tag)
        try:
            show_motto = ADDON.getSetting('show_motto_genre') != 'false'
        except Exception:
            show_motto = True
        # Read per render so the Settings switch applies at once.
        motto = tiles.fit_line(tiles.hero_motto(tag)) if show_motto else ''
        genre = tiles.fit_line(tiles.hero_genres(tag)) if show_motto else ''
        self.setProperty('hero.genre', genre)
        ends = ''
        if tag is not None:
            resume = total = 0
            try:
                resume = tag.getResumeTime() or 0
                total = tag.getResumeTimeTotal() or 0
            except Exception:
                resume = total = 0
            remaining = 0
            percent = 0
            if total > 0 and 0 < resume < total:
                percent = int((float(resume) / float(total)) * 100)
                remaining = total - resume
            else:
                percent, remaining = tiles.watched_remaining(tag)
            if remaining <= 0:
                try:
                    duration = tag.getDuration() or 0
                except Exception:
                    duration = 0
                if duration > 0:
                    remaining = duration
                    if percent > 0:
                        remaining = duration * (100 - percent) / 100.0
            if remaining > 0:
                ends = 'Ends at ' + time.strftime(
                    '%H:%M', time.localtime(time.time() + remaining))
        image = self._hero_art_quality(image, poster_mode)
        art_card = self._hero_art_quality(art_card, False)
        self.setProperty('hero.image', image)
        self.setProperty('hero.card', art_card)
        self.setProperty('hero.mode', 'poster' if poster_mode else 'wide')
        self.setProperty('hero.logo', logo)
        self.setProperty('hero.title', title)
        self.setProperty('hero.star_level', str(parts['stars_level']))
        ratings = tiles.hero_ratings(tag)
        if not ratings['tmdb'] and parts.get('rating', 0) > 0:
            ratings['tmdb'] = '%.1f' % parts['rating']
        self.setProperty('hero.rat_tmdb', ratings['tmdb'])
        self.setProperty('hero.rat_imdb', ratings['imdb'])
        self.setProperty('hero.rat_trakt', ratings['trakt'])
        premiered = parts['premiered']
        try:
            cal_date = li.getProperty('cal_date') or ''
        except Exception:
            cal_date = ''
        if cal_date:
            # Calendar provider date wins over the TMDb premiered date.
            premiered = tiles.premiered_colored(
                tiles.format_date(str(cal_date)[:10]))
        self.setProperty('hero.premiered', premiered)
        self.setProperty('hero.rated', parts['rated'])
        self.setProperty('hero.runtime', parts['runtime'])
        cal_note = cal_tag = ''
        cal_tag_color = ''
        try:
            cal_note = li.getProperty('cal_note') or ''
            cal_tag = li.getProperty('cal_tag') or ''
            cal_tag_color = li.getProperty('cal_tag_color') or 'FFFCD34D'
        except Exception:
            cal_note = cal_tag = cal_tag_color = ''
        note_bit = ('[COLOR FFE238EC]%s[/COLOR]' % cal_note) if cal_note else ''
        tag_bit = ('[COLOR %s]%s[/COLOR]' % (cal_tag_color, cal_tag)) if cal_tag else ''
        is_cal = False
        cal_diff = 0
        try:
            is_cal = li.getProperty('cal_row') == '1'
            cal_diff = int(li.getProperty('cal_diff') or 0)
        except Exception:
            is_cal = False
            cal_diff = 0
        rel_bit = ''
        if is_cal:
            try:
                from resources.lib.core.config import calendar_relative_label
                rel = calendar_relative_label(cal_diff)
            except Exception:
                rel = ''
            if rel:
                rel_color = ('yellow' if cal_diff == 0 else
                             'FFE238EC' if cal_diff > 0 else 'FFCCCCFF')
                rel_bit = '[COLOR %s]%s[/COLOR]' % (rel_color, rel)
        caption = ''
        caption_color = 'FF97A2B5'
        if cal_tag and media_type == 'movie':
            # Film label is the section title itself (Digital/In Theaters).
            caption = cal_tag.upper()
            caption_color = cal_tag_color
            value = note_bit or rel_bit
        elif is_cal:
            # CALENDAR field: provider note/tag, else the relative day.
            caption = 'CALENDAR'
            value = note_bit or tag_bit or rel_bit
        else:
            value = '  ·  '.join(bit for bit in (note_bit, tag_bit) if bit)
            if value:
                caption = 'CALENDAR'
        self.setProperty('hero.calendar_caption', caption)
        self.setProperty('hero.calendar_caption_color', caption_color)
        self.setProperty('hero.calendar', value)
        self.setProperty('hero.header', header)
        self.setProperty('hero.ends', ends)
        self.setProperty('hero.episode', episode_line)
        self.setProperty('hero.plot', plot)
        # Motto is the first plot row; genres sit under the stars.
        self.setProperty('hero.body', self._hero_body(motto, plot))
        self._preview_offer(key, entry, tag, media_type, art_card, poster_mode)

    def _hero_body(self, motto, plot):
        motto = (motto or '').strip()
        body = ('[B][COLOR yellow]' + motto + '[/COLOR][/B]') if motto else ''
        plot = plot or ''
        if plot:
            body = body + '[CR]' + plot if body else plot
        return body

    def _preview_setting(self, key, default=''):
        try:
            value = ADDON.getSetting(key)
        except Exception:
            value = ''
        return value if value not in (None, '') else default

    def _upnext_trailer(self, entry, media_type):
        """Trailers on the UP NEXT row belong to the show behind the episode."""
        if media_type != 'episode' or not entry.get('poster_row'):
            return False
        return self._preview_setting('tvui_trailer_upnext', 'true') == 'true'

    def _show_params(self, entry, tag):
        # Episodes have no trailer: UP NEXT entries carry the show id.
        tmdb = ''
        try:
            tmdb = str(entry['li'].getProperty('tmdb_id') or '')
        except Exception:
            tmdb = ''
        try:
            query = dict(parse_qsl(urlsplit(entry.get('url') or '').query))
        except Exception:
            query = {}
        if not tmdb:
            tmdb = str(query.get('tmdb_id') or query.get('tmdb') or '')
        if tmdb.lower() == 'none':
            tmdb = ''
        title = year = ''
        if tag is not None:
            for getter in ('getTVShowTitle', 'getTvShowTitle'):
                try:
                    title = getattr(tag, getter)() or ''
                except Exception:
                    title = ''
                if title:
                    break
            try:
                year = tag.getYear() or ''
            except Exception:
                year = ''
        return {'tmdb_id': tmdb, 'imdb_id': '', 'title': title,
                'year': str(year or ''), 'dbtype': 'tvshow'}

    def _preview_params_for(self, entry, tag, media_type):
        if media_type == 'episode':
            return self._show_params(entry, tag)
        try:
            params = dict(parse_qsl(urlsplit(entry.get('url') or '').query))
        except Exception:
            params = {}
        tmdb = imdb = title = year = ''
        if tag is not None:
            try:
                tmdb = str(tag.getUniqueID('tmdb') or '')
            except Exception:
                tmdb = ''
            try:
                imdb = str(tag.getUniqueID('imdb') or '')
            except Exception:
                imdb = ''
            try:
                title = tag.getTitle() or ''
            except Exception:
                title = ''
            try:
                year = tag.getYear() or ''
            except Exception:
                year = ''
        if not tmdb:
            tmdb = str(params.get('tmdb_id') or params.get('tmdb') or '')
        if tmdb.lower() == 'none':
            tmdb = ''
        return {'tmdb_id': tmdb, 'imdb_id': imdb, 'title': title,
                'year': str(year or ''), 'dbtype': 'movie'
                if media_type == 'movie' else 'tvshow'}

    def _preview_offer(self, key, entry, tag, media_type, art_card,
                       poster_mode):
        if (media_type not in ('movie', 'tvshow', 'tv')
                and not self._upnext_trailer(entry, media_type)):
            self._preview_clear()
            return
        if poster_mode or not art_card:
            self._preview_clear()
            return
        if self._preview_setting('tvui_trailer', 'true') == 'false':
            self._preview_clear()
            return
        params = self._preview_params_for(entry, tag, media_type)
        if not params['tmdb_id'] and not params['imdb_id']:
            self._preview_clear()
            return
        if key == self._preview_key:
            return
        self._preview_clear()
        self._preview_key = key
        self._preview_params = params
        self._preview_due = time.time() + self._preview_delay()

    def _preview_delay(self):
        try:
            delay = int(self._preview_setting('tvui_trailer_delay', '5'))
        except (TypeError, ValueError):
            delay = 5
        return max(2, delay)

    def _coded_aspect(self):
        # Exact frame size gives the precise ratio; label is the fallback.
        value = 0.0
        try:
            width = float((xbmc.getInfoLabel(
                'Player.Process(videowidth)') or '0').replace(',', ''))
            height = float((xbmc.getInfoLabel(
                'Player.Process(videoheight)') or '0').replace(',', ''))
            value = width / height if height > 0 else 0.0
        except (TypeError, ValueError):
            value = 0.0
        if not 1.0 < value < 4.0:
            try:
                value = float(xbmc.getInfoLabel(
                    'Player.Process(videodar)') or 0)
            except (TypeError, ValueError):
                value = 0.0
        return value if 1.0 < value < 4.0 else 16.0 / 9.0

    def _preview_zoom(self):
        """Zoom that removes the bars baked into a letterboxed trailer.

        The trailers are 16:9 files with the film letterboxed inside, so
        Kodi's own zoom modes cannot crop them (the file looks 16:9). A
        custom view mode scales the picture past the card and the renderer
        keeps only the part that fits, which removes the bars. The card is
        1280x720, the picture spans the full frame width and the viewer
        picks the trailer aspect.
        """
        try:
            choice = int(self._preview_setting('tvui_trailer_bars', '0'))
        except (TypeError, ValueError):
            choice = 0
        if not 0 < choice < len(TRAILER_ASPECTS):
            return 1.0
        coded = self._coded_aspect()
        picture = TRAILER_ASPECTS[choice]
        frame = min(1280.0, 720.0 * coded)
        zoom = max(720.0 * picture, 1280.0) / frame
        if zoom <= 1.005:
            return 1.0
        # Trim 5% extra zoom for trailers with a thin dark edge.
        return min(zoom * 1.05, 2.0)

    def _preview_clear(self):
        self._preview_gen += 1
        self._preview_key = None
        self._preview_params = None
        self._preview_due = 0.0
        self._preview_stop()

    def _restore_mute(self):
        self._mute_until = 0.0
        if not self._mute_owned:
            return
        self._mute_owned = False
        try:
            xbmc.executeJSONRPC(
                '{"jsonrpc":"2.0","id":1,"method":"Application.SetMute",'
                '"params":{"mute":false}}')
        except Exception:
            pass

    def _preview_end(self):
        had = self._preview_on
        self._close_full()
        url = self._preview_playing_url
        self._preview_on = False
        self._preview_full = False
        self._preview_starting = 0.0
        self._preview_lost = 0.0
        self._preview_novideo = 0.0
        self._log_path = ''
        self._preview_playing_url = ''
        self._preview_seek_to = -1
        try:
            self.setProperty('hero.trailer', '')
        except Exception:
            pass
        if url:
            # Cut it and keep a janitor on it in case the stop is lost.
            try:
                xbmc.Player().stop()
            except Exception:
                pass
            self._abandon_url = url
            self._abandon_until = time.time() + 45.0
            threading.Thread(target=self._preview_janitor,
                             args=(url, 0),
                             name='tmdbmovies-tv-cancel', daemon=True
                             ).start()
        self._restore_mute()
        if had:
            xbmc.log('[TMDb Movies TV] preview trailer ended', xbmc.LOGDEBUG)

    def _preview_stop(self):
        had = self._preview_on
        self._close_full()
        url = self._preview_playing_url
        starting = bool(self._preview_starting) and had
        focus = 0
        if starting:
            # Still resolving: janitor kills it when Kodi opens it.
            try:
                focus = self.getFocusId()
            except Exception:
                focus = 0
        self._preview_on = False
        self._preview_full = False
        self._preview_starting = 0.0
        self._preview_lost = 0.0
        self._preview_novideo = 0.0
        self._log_path = ''
        self._preview_playing_url = ''
        self._preview_seek_to = -1
        self._preview_due = 0.0
        try:
            self.setProperty('hero.trailer', '')
        except Exception:
            pass
        if had:
            self._trailer_playing = True
            stopped = False
            try:
                player = xbmc.Player()
                if player.isPlaying():
                    player.stop()
                    stopped = True
            except Exception:
                pass
            if stopped:
                # Let Kodi release the MediaCodec surface before a new stream.
                self._preview_quiet_until = time.time() + 0.8
            if url and not stopped:
                threading.Thread(target=self._preview_janitor,
                                 args=(url, focus),
                                 name='tmdbmovies-tv-cancel', daemon=True
                                 ).start()
            if url and (not stopped or starting):
                # A stop issued while opening can be lost; watch and cut.
                self._abandon_url = url
                self._abandon_until = time.time() + 45.0
        if starting and url:
            # Stay muted until the janitor closes the late-opening stream.
            self._mute_until = time.time() + 45.0
        else:
            self._restore_mute()

    def _preview_takeover(self):
        # Picked movie owns the player; end preview without stopping it.
        self._close_full()
        self._preview_on = False
        self._preview_full = False
        self._preview_starting = 0.0
        self._preview_lost = 0.0
        self._preview_novideo = 0.0
        self._preview_playing_url = ''
        self._preview_seek_to = -1
        self._abandon_url = ''
        self._abandon_until = 0.0
        self._abandon_blank = 0.0
        self._trailer_playing = False
        self._trailer_play = False
        try:
            self.setProperty('hero.trailer', '')
        except Exception:
            pass
        self._restore_mute()
        log('preview takeover: user playback owns the player')

    def _preview_url_matches(self, url, current):
        # Proxy may hand the player an MPD address; video id is the link.
        if not url or not current:
            return False
        bare = url.replace('&preview=1', '')
        if (current == url or current.startswith(bare)
                or url.startswith(current)):
            return True
        try:
            vid = dict(parse_qsl(urlsplit(url).query)).get('video_id') or ''
        except Exception:
            vid = ''
        return bool(vid and vid in current)

    def _preview_janitor(self, url, focus):
        # Stops an abandoned preview the moment it opens.
        end = time.time() + 45
        start = time.time()
        idle = start
        blank = 0.0
        while time.time() < end:
            if self._preview_on or self._stop.is_set():
                return
            if time.time() < self._user_play_until:
                # Viewer's own playback: never stop an unidentified player.
                return
            try:
                playing = xbmc.Player().isPlaying()
            except Exception:
                return
            if not playing:
                # Opening/stalled stream may report not playing; keep watching.
                if time.time() - idle > 6:
                    try:
                        reply = xbmc.executeJSONRPC(
                            '{"jsonrpc":"2.0","id":1,'
                            ' "method":"Player.GetActivePlayers"}')
                        active = json.loads(reply).get('result') or []
                        if active:
                            pid = active[0].get('playerid')
                            reply = xbmc.executeJSONRPC(json.dumps({
                                'jsonrpc': '2.0', 'id': 2,
                                'method': 'Player.GetItem',
                                'params': {'playerid': pid,
                                           'properties': ['file']}}))
                            item = (json.loads(reply).get('result')
                                    or {}).get('item') or {}
                            current = item.get('file') or ''
                            if current and (current == url
                                            or current.startswith(bare)
                                            or url.startswith(current)):
                                xbmc.executeJSONRPC(json.dumps({
                                    'jsonrpc': '2.0', 'id': 3,
                                    'method': 'Player.Stop',
                                    'params': {'playerid': pid}}))
                                log('abandoned preview stopped (idle)')
                    except Exception:
                        pass
                    return
                time.sleep(0.2)
                continue
            idle = time.time()
            try:
                current = xbmc.Player().getPlayingFile() or ''
            except Exception:
                current = ''
            if not current:
                # No path yet: after a few seconds stop it blindly (serialized).
                now = time.time()
                if not blank:
                    blank = now
                elif now - blank > 6.0:
                    try:
                        xbmc.Player().stop()
                        self._preview_quiet_until = now + 0.8
                        log('abandoned preview stopped (unidentified)')
                    except Exception:
                        pass
                    return
                time.sleep(0.3)
                continue
            blank = 0.0
            ours = self._preview_url_matches(url, current)
            if not ours:
                return
            for _ in range(3):
                try:
                    xbmc.Player().stop()
                    self._preview_quiet_until = time.time() + 0.8
                    log('abandoned preview stopped (janitor)')
                except Exception:
                    pass
                time.sleep(0.5)
                try:
                    if not xbmc.Player().isPlaying():
                        break
                except Exception:
                    break
            try:
                xbmc.executebuiltin(
                    'ActivateWindow(%d)' % self._window_id)
            except Exception:
                pass
            with self._ui_lock:
                if self._alive and focus and not self._preview_on:
                    self._focus_row_pending = False
                    try:
                        self.setFocusId(focus)
                    except Exception:
                        pass
            return

    def _full_window_closed(self, window=None):
        # Full window closed with Back: stream keeps playing in the card.
        if window is not None and window is not self._full_win:
            return
        self._full_win = None
        self._full_open = 0.0
        self._full_closed = time.time()
        if self._preview_on and self.getProperty('hero.trailer') != '1':
            # No frame shown: end the preview instead of returning to it.
            self._preview_stop()
        self._preview_busy_off()

    def _close_full(self, returning=False):
        window = self._full_win
        self._full_win = None
        self._full_open = 0.0
        self._full_closed = time.time() if (returning and window) else 0.0
        if window is None:
            return
        try:
            window.close()
        except Exception:
            pass

    def _open_full(self):
        # Own window renders the running stream fullscreen without restart.
        if self._full_win is not None or not self._preview_on:
            return
        try:
            from resources.lib.tvui.skin import XML_TRAILER, prepare
            window = TrailerFullWindow(XML_TRAILER, prepare(), 'Default',
                                       '1080i', owner=self)
        except Exception:
            log('full trailer window failed: ' + traceback.format_exc(),
                xbmc.LOGERROR)
            self._preview_full = False
            return
        self._full_win = window
        self._full_open = time.time()
        self._full_closed = 0.0
        self._restore_mute()
        self._preview_busy_off()
        self._preview_fill(full=True)
        threading.Thread(target=self._run_full, args=(window,),
                         name='tmdbmovies-tv-fullwin', daemon=True).start()

    def _run_full(self, window):
        # Non-modal show() + poll loop instead of doModal() on a helper thread:
        # Kodi's invoker waits for every Python thread at script end, so a modal
        # loop stuck here would keep the TV UI invocation alive at shutdown.
        # xbmc.sleep pumps pending calls, so onAction/onInit still run here.
        mon = xbmc.Monitor()
        try:
            window.show()
            while not getattr(window, '_closed', False) and not mon.abortRequested():
                xbmc.sleep(100)
        except Exception:
            log('full trailer window error: ' + traceback.format_exc(),
                xbmc.LOGERROR)
        finally:
            try:
                if not getattr(window, '_closed', False):
                    window.close()
            except Exception:
                pass
            self._full_window_closed(window)

    def _muted_now(self):
        """Kodi's mute state, or None when it cannot be read."""
        # Resolved inside Kodi (no JSON-RPC round trip while polling).
        try:
            return bool(xbmc.getCondVisibility('Player.Muted'))
        except Exception:
            pass
        try:
            reply = xbmc.executeJSONRPC(json.dumps({
                'jsonrpc': '2.0', 'id': 1,
                'method': 'Application.GetProperties',
                'params': {'properties': ['muted']}}))
            return bool(json.loads(reply).get('result', {}).get('muted'))
        except Exception:
            return None

    def _preview_mute_on(self):
        if self._preview_setting('tvui_trailer_sound', 'false') == 'true':
            return
        muted = self._muted_now()
        self._mute_checked = time.time()
        if muted is None or muted:
            # Already silent: keep our mute ownership for the preview end.
            return
        try:
            xbmc.executeJSONRPC(json.dumps({
                'jsonrpc': '2.0', 'id': 1, 'method': 'Application.SetMute',
                'params': {'mute': True}}))
            self._mute_owned = True
            log('preview muted (card trailer is silent)')
        except Exception:
            log('preview mute failed: ' + traceback.format_exc(),
                xbmc.LOGWARNING)

    def _check_stray_mute(self):
        # Cancelled preview may still open: stay muted until it is gone.
        if not self._mute_until:
            return
        try:
            playing = xbmc.Player().isPlaying()
        except Exception:
            playing = False
        if playing and time.time() < self._mute_until:
            if self._muted_now() is not True:
                # Opening unmutes; the card preview must stay silent.
                self._preview_mute_on()
            return
        self._restore_mute()

    def _keep_muted(self):
        # Card trailer stays silent: re-check about once a second.
        if not self._preview_on or self._preview_full:
            return
        if self._preview_setting('tvui_trailer_sound', 'false') == 'true':
            return
        # Opening unmutes: check fast right after the start, then slower.
        now = time.time()
        fast = bool((self._playing_since and now - self._playing_since < 3.0)
                    or (self._preview_starting
                        and now - self._preview_starting < 3.0))
        if now - self._mute_checked < (0.15 if fast else 1.0):
            return
        self._mute_checked = time.time()
        if self._mute_owned and self._muted_now() is True:
            return
        self._preview_mute_on()

    def _switch_trailer(self):
        if not self._preview_on:
            # Same running stream fullscreen; cold start here gets no input.
            return
        # Fullscreen shows the card stream as-is (no restart, position kept).
        self._preview_full = True
        self._open_full()

    def _preview_seek(self):
        seek = self._preview_seek_to
        if seek <= 3:
            return
        now = time.time()
        if now > self._preview_seek_until:
            self._preview_seek_to = -1
            return
        try:
            cur = int(xbmc.Player().getTime())
        except Exception:
            return
        if abs(cur - seek) <= 5:
            self._preview_seek_to = -1
            return
        if now - self._preview_seek_last < 0.5:
            return
        self._preview_seek_last = now
        try:
            xbmc.Player().seekTime(seek)
        except Exception:
            pass

    def _hero_art_quality(self, url, poster=False):
        if not url or 'image.tmdb.org/t/p/' not in url:
            return url
        try:
            choice = int(ADDON.getSetting('tvui_art_quality') or '1')
        except (TypeError, ValueError):
            choice = 1
        if not 0 <= choice <= 2:
            choice = 1
        match = re.search(r'image\.tmdb\.org/t/p/([^/]+)/', url)
        if not match:
            return url
        if poster:
            sizes = ('w500', 'w500', 'original')
        else:
            sizes = ('w780', 'w1280', 'original')
        if match.group(1) == sizes[choice]:
            return url
        return url[:match.start(1)] + sizes[choice] + url[match.end(1):]

    def _preview_busy_off(self):
        # Close Kodi's "Working" spinner while the stream opens.
        for dialog in ('busydialognocancel', 'busydialog'):
            try:
                if xbmc.getCondVisibility('Window.IsActive(%s)' % dialog):
                    xbmc.executebuiltin('Dialog.Close(%s,true)' % dialog)
            except Exception:
                pass

    def _preview_tick(self):
        if self._menu_open:
            # No trailer under the context menu (it would take the screen).
            if self._preview_due:
                self._preview_due = time.time() + self._preview_delay()
            return
        try:
            _search_until = float(
                xbmcgui.Window(10000).getProperty(
                    'tmdbmovies.searching_until') or 0)
        except Exception:
            _search_until = 0.0
        if _search_until and time.time() < _search_until:
            # Searching: no trailer behind the search.
            if self._preview_due:
                self._preview_due = time.time() + self._preview_delay()
            return
        if not self._preview_due or time.time() < self._preview_due:
            return
        if self._preview_on or not self._preview_params:
            self._preview_due = 0.0
            return
        if not self._window_active():
            return
        try:
            focused = self.getFocusId()
        except Exception:
            focused = 0
        if focused not in (ROW, ROW_WIDE):
            # Preview only for the focused poster; push countdown otherwise.
            self._preview_due = time.time() + self._preview_delay()
            return
        try:
            if xbmc.Player().isPlaying():
                self._preview_due = 0.0
                return
        except Exception:
            self._preview_due = 0.0
            return
        self._preview_due = 0.0
        gen = self._preview_gen
        threading.Thread(target=self._preview_worker,
                         args=(gen, self._preview_key, self._preview_params),
                         name='tmdbmovies-tv-preview', daemon=True).start()

    def _preview_video_key(self, tmdb_id, kind):
        if not tmdb_id:
            return ''
        cache_key = (kind, tmdb_id)
        if cache_key in self._preview_cache:
            return self._preview_cache[cache_key]
        key = ''
        try:
            import requests
            from resources.lib.core.config import BASE_URL, API_KEY
            r = requests.get(
                '{}/{}/{}/videos'.format(BASE_URL, kind, tmdb_id),
                params={'api_key': API_KEY, 'language': 'en-US',
                        'include_video_language': 'en,null,xx'},
                timeout=4)
            if r.status_code == 200:
                videos = [v for v in (r.json().get('results') or [])
                          if v.get('site') == 'YouTube' and v.get('key')]
                for wanted in ('Trailer', 'Teaser'):
                    for video in videos:
                        if video.get('type') == wanted:
                            key = video['key']
                            break
                    if key:
                        break
                if not key and videos:
                    key = videos[0]['key']
        except Exception:
            key = ''
        self._preview_cache[cache_key] = key
        return key

    def _preview_url(self, params):
        try:
            from resources.lib.playback.trailer_player import (
                get_trailer_mode, get_trailer_url, imdb_trailer_url)
        except Exception:
            return ''
        tmdb_id = params.get('tmdb_id') or ''
        dbtype = params.get('dbtype') or 'movie'
        imdb_id = params.get('imdb_id') or ''
        title = params.get('title') or ''
        year = params.get('year') or ''
        mode = get_trailer_mode()
        if mode == 'imdb':
            url = imdb_trailer_url(tmdb_id=tmdb_id, dbtype=dbtype,
                                   imdb_id=imdb_id)
            if url:
                return url
        video = self._preview_video_key(
            tmdb_id, 'tv' if dbtype == 'tvshow' else 'movie')
        if not video:
            return ''
        url = get_trailer_url(video, tmdb_id=tmdb_id, dbtype=dbtype,
                              title=title, year=year, imdb_id=imdb_id)
        if url and url.startswith('plugin://tmdbm.trailers'):
            url += '&preview=1'
        return url or ''

    def _preview_player_settle(self):
        """Close a trailer that is still playing/opening before the next play.

        Kodi reuses one MediaCodec surface for the next stream: asking it to
        play while the previous trailer is still tearing down ends in
        "CDVDVideoCodecAndroidMediaCodec::Open - InstanceGuard locked", a
        refresh-rate switch and, on the Android box, a native crash. Returns
        False when a real video (not a trailer) is playing, so it is never
        stopped here.
        """
        deadline = time.time() + 6.0
        while time.time() < deadline:
            try:
                if not xbmc.Player().isPlaying():
                    break
                if not self._is_trailer_file():
                    return False
                xbmc.Player().stop()
            except Exception:
                break
            time.sleep(0.2)
        wait = self._preview_quiet_until - time.time()
        if wait > 0:
            time.sleep(min(wait, 2.0))
        return True

    def _preview_worker(self, gen, key, params):
        try:
            url = self._preview_url(params)
        except Exception:
            url = ''
        if not url:
            return
        # One player at a time: the next preview waits for open/close.
        with self._preview_serial:
            with self._ui_lock:
                if (not self._alive or gen != self._preview_gen
                        or key != self._preview_key or self._preview_on
                        or self._menu_open):
                    return
            if not self._preview_player_settle():
                return
            with self._ui_lock:
                # Selection moved on: drop this request.
                if (not self._alive or gen != self._preview_gen
                        or key != self._preview_key or self._preview_on
                        or self._menu_open):
                    return
                if not self._window_active():
                    return
                if not self._preview_full:
                    self._preview_mute_on()
                self._preview_on = True
                self._preview_starting = time.time()
                self._preview_novideo = 0.0
                self._log_stalls = 0
                self._log_scan = 0.0
                self._log_path = ''
                self._log_pos = 0
                try:
                    self._log_path = os.path.join(
                        xbmcvfs.translatePath('special://logpath'), 'kodi.log')
                    self._log_pos = os.path.getsize(self._log_path)
                except Exception:
                    self._log_path = ''
                    self._log_pos = 0
                self._trailer_playing = True
                self._abandon_url = ''
                self._abandon_until = 0.0
                # hero.trailer set when video renders; keep fanart until then.
            log('preview trailer started')
            threading.Thread(target=self._preview_front,
                             name='tmdbmovies-tv-front', daemon=True).start()
            self._preview_playing_url = url
            # Play outside the lock: resolving can take seconds.
            try:
                # windowed=True: no fullscreen flash / refresh-rate switch.
                xbmc.Player().play(url, windowed=True)
                # Starting can unmute again a moment later; re-apply.
                if not self._preview_full:
                    self._preview_mute_on()
                self._preview_busy_off()
            except Exception:
                with self._ui_lock:
                    if self._alive and gen == self._preview_gen:
                        self._preview_end()
            if gen != self._preview_gen or not self._preview_on:
                # Cancelled while resolving: cut it, give sound back.
                try:
                    # Never ask while nothing plays (Kodi logs it as error).
                    if xbmc.Player().isPlaying():
                        current = xbmc.Player().getPlayingFile() or ''
                        if self._preview_url_matches(url, current):
                            xbmc.Player().stop()
                            log('cancelled preview stopped')
                except Exception:
                    pass
                self._restore_mute()
            self._preview_quiet_until = time.time() + 0.8
        if self._preview_full and self._preview_on:
            self._open_full()

    def _preview_front(self):
        # Pull the TV window back whenever Kodi's fullscreen window appears.
        end = time.time() + 900
        # Tight busy-dialog polling while opening and around full switches.
        fast_until = time.time() + 10
        fails = 0
        zoomed = False
        fill_try = 0.0
        fill_n = 0
        # Kodi can drop the view mode after a new stream: re-apply briefly.
        fill_deadline = 0.0
        file_seen = ''
        full_seen = 0.0
        full_deadline = 0.0
        while time.time() < end:
            if not self._preview_on:
                return
            if self._resolving():
                self._preview_takeover()
                return
            self._preview_busy_off()
            self._keep_muted()
            try:
                playing = xbmc.Player().isPlaying()
            except Exception:
                return
            try:
                fs = xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)')
            except Exception:
                return
            if playing:
                try:
                    pfile = xbmc.Player().getPlayingFile() or ''
                except Exception:
                    pfile = ''
                if pfile and pfile != file_seen:
                    file_seen = pfile
                    zoomed = False
                    fill_n = 0
                    fill_deadline = 0.0
                if pfile and self._preview_playing_url and \
                        not self._preview_url_matches(
                            self._preview_playing_url, pfile):
                    # Another stream owns the player now: stand down.
                    self._preview_takeover()
                    return
                self._preview_seek()
            if self._preview_full:
                if self._full_open:
                    if fs:
                        # Kodi's fullscreen popped up; bring the card back front.
                        try:
                            xbmc.executebuiltin(
                                'ActivateWindow(%d)' % self._window_id)
                        except Exception:
                            pass
                    if self._full_open != full_seen:
                        # New full session: re-apply view mode briefly.
                        full_seen = self._full_open
                        full_deadline = time.time() + 3.0
                        fast_until = time.time() + 5.0
                    if playing and time.time() < full_deadline:
                        self._preview_fill(full=True)
                    time.sleep(0.05 if time.time() < fast_until else 0.2)
                    continue
                if self._full_closed:
                    # Back from full: stream never stopped; restore mode/mute/focus.
                    self._full_closed = 0.0
                    self._preview_full = False
                    zoomed = self._preview_fill()
                    fill_n = 1 if zoomed else 0
                    self._preview_mute_on()
                    fast_until = time.time() + 5.0
                    self._preview_keep = time.time() + 1.5
                    self._focus_row_pending = True
                    self._return_to_row = True
                    self._back_ts = 0.0
                time.sleep(0.15)
                continue
            if (not playing and not self._window_active()
                    and not self._menu_open):
                # Still opening: stay alive closing the busy dialog.
                if (self._preview_starting
                        and time.time() - self._preview_starting < 20):
                    time.sleep(0.05)
                    continue
                return
            if not fs:
                fails = 0
                now = time.time()
                if (playing and fill_n < 20 and self._window_active()
                        and now >= fill_try
                        and (not zoomed or now < fill_deadline)):
                    if not fill_deadline:
                        fill_deadline = now + 6.0
                    fill_try = now + 0.5
                    fill_n += 1
                    zoomed = self._preview_fill()
                time.sleep(0.03 if time.time() < fast_until else 0.25)
                continue
            fails += 1
            zoomed = False
            fill_n = 0
            fill_deadline = 0.0
            try:
                xbmc.executebuiltin('ActivateWindow(%d)' % self._window_id)
            except Exception:
                pass
            time.sleep(0.05)
            try:
                fs = xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)')
            except Exception:
                return
            if fs and fails >= 20:
                try:
                    xbmc.executeJSONRPC(
                        '{"jsonrpc":"2.0","id":1,"method":"Input.'
                        'ExecuteAction","params":{"action":"back"}}')
                except Exception:
                    pass
            time.sleep(0.1)

    def _preview_fill(self, full=False):
        # The crop setting touches only the card, never fullscreen.
        if full:
            return self._view_mode('normal')
        zoom = self._preview_zoom()
        return self._view_mode({'zoom': zoom} if zoom > 1.0 else 'normal')

    def _view_mode(self, viewmode):
        try:
            reply = xbmc.executeJSONRPC(json.dumps({
                'jsonrpc': '2.0', 'id': 1, 'method': 'Player.SetViewMode',
                'params': {'viewmode': viewmode}}))
            return '"result":"OK"' in reply
        except Exception:
            return False

    def _watch(self):
        monitor = xbmc.Monitor()
        while not self._stop.is_set():
            if monitor.abortRequested():
                try:
                    self.close()
                except Exception:
                    pass
                return
            try:
                window = xbmcgui.Window(10000)
                if window.getProperty(CLOSE_PROP) == '1':
                    self.close()
                    return
                sig = window.getProperty(SETTINGS_PROP)
                rows_sig = window.getProperty(ROWS_PROP)
            except Exception:
                sig = ''
                rows_sig = ''
            if sig and sig != self._settings_seen:
                self._refresh_due = time.time() + 0.8
                self._settings_seen = sig
            if rows_sig and rows_sig != self._rows_seen:
                self._rows_seen = rows_sig
                self._rows_refresh_due = time.time() + 0.6
            if time.time() - self._focus_checked > 0.7:
                self._focus_checked = time.time()
                self._apply_focus_color()
            if time.time() - self._setting_check > 1.0:
                # Changed switch re-renders the hero at once.
                self._setting_check = time.time()
                try:
                    motto = ADDON.getSetting('show_motto_genre')
                except Exception:
                    motto = None
                if (self._motto_seen is not None
                        and motto != self._motto_seen):
                    self._last_hero = None
                self._motto_seen = motto
                try:
                    hero_art = ADDON.getSetting('tvui_hero_art') or '0'
                except Exception:
                    hero_art = None
                if hero_art is not None and hero_art != self._hero_art:
                    # The artwork switch re-renders the hero already on screen.
                    self._hero_art = hero_art
                    self._last_hero = None
                try:
                    art_quality = ADDON.getSetting('tvui_art_quality')
                except Exception:
                    art_quality = None
                if art_quality is not None:
                    if (self._art_quality_seen is not None
                            and art_quality != self._art_quality_seen):
                        self._last_hero = None
                    self._art_quality_seen = art_quality
                # Switches apply to the running preview too.
                try:
                    opts = (ADDON.getSetting('tvui_trailer'),
                            ADDON.getSetting('tvui_trailer_sound'),
                            ADDON.getSetting('tvui_trailer_bars'),
                            ADDON.getSetting('tvui_trailer_delay'))
                except Exception:
                    opts = None
                if opts is not None:
                    if self._preview_opts is not None and opts != self._preview_opts:
                        self._preview_options_changed(opts)
                    self._preview_opts = opts
            if self._mute_until:
                self._check_stray_mute()
            if self._refresh_due and time.time() >= self._refresh_due:
                self._refresh_due = 0.0
                try:
                    self._refresh_ui()
                except Exception:
                    log('refresh failed: ' + traceback.format_exc(),
                        xbmc.LOGERROR)
                if self._preview_on and not self._preview_full:
                    # A changed trailer setting shows up straight away.
                    self._preview_fill()
            if (self._rows_refresh_due
                    and time.time() >= self._rows_refresh_due):
                if (self._menu_open
                        or xbmc.getCondVisibility('System.HasModalDialog')):
                    self._rows_refresh_due = time.time() + 0.5
                else:
                    self._rows_refresh_due = 0.0
                    try:
                        with self._ui_lock:
                            self._invalidate_rows()
                        log('context refresh (position kept)')
                    except Exception:
                        log('context refresh: ' + traceback.format_exc(),
                            xbmc.LOGERROR)
            if (self._provider_refresh_due
                    and time.time() >= self._provider_refresh_due):
                self._provider_refresh_due = 0.0
                try:
                    with self._ui_lock:
                        self._invalidate_rows()
                    log('provider sync refresh (up next reloaded)')
                except Exception:
                    log('provider sync refresh: '
                        + traceback.format_exc(), xbmc.LOGERROR)
            now = time.time()
            if self._play_refresh_due and now >= self._play_refresh_due:
                pending = False
                try:
                    pending = xbmcgui.Window(10000).getProperty(
                        'tmdbmovies.upnext_rerender_pending') == 'true'
                except Exception:
                    pending = False
                if pending and now < self._play_refresh_due + 10.0:
                    self._play_refresh_due = now + 0.7
                else:
                    self._play_refresh_due = 0.0
                    try:
                        with self._ui_lock:
                            self._invalidate_rows()
                        log('post-play refresh (watched marks applied)')
                    except Exception:
                        log('post-play refresh: ' + traceback.format_exc(),
                            xbmc.LOGERROR)
            try:
                self._beat()
            except Exception:
                pass
            try:
                info = xbmc.getCondVisibility(
                    'Window.IsActive(movieinformation)')
                if info != self._info_dim:
                    with self._ui_lock:
                        if not self._alive:
                            return
                        self._info_dim = info
                        self.setProperty('infodim', '1' if info else '')
                        if not info and self._info_return_row:
                            self._info_return_row = False
                            tab = self.screen.tab() if self.screen else None
                            if tab is not None and tab.entries:
                                self._focus_row_pending = True
                                try:
                                    self.setFocusId(self._row_id)
                                    self.getControl(self._row_id).selectItem(
                                        min(max(tab.pos, 0),
                                            len(tab.entries) - 1))
                                except Exception:
                                    pass
            except Exception:
                pass
            try:
                self._tick()
            except Exception:
                log('watch tick: ' + traceback.format_exc(), xbmc.LOGERROR)
            if self._stop.wait(0.2):
                break

    def _preview_options_changed(self, opts):
        """Apply a changed trailer setting to the preview already on screen."""
        trailer, sound, bars, delay = opts
        old = self._preview_opts or ('true', '', '', '')
        if not self._preview_on:
            # A new countdown length applies to the countdown already running.
            if old[3] != delay and self._preview_params:
                self._preview_due = time.time() + self._preview_delay()
            return
        if old[2] != bars and not self._preview_full:
            self._preview_fill()
        if trailer == 'false':
            # Autoplay switched off while a card trailer was playing.
            self._preview_clear()
            return
        if old[1] != sound and not self._preview_full:
            if sound == 'true':
                self._restore_mute()
            else:
                self._preview_mute_on()

    def _refresh_ui(self):
        try:
            from resources.lib.core.config import clear_settings_cache
            clear_settings_cache()
        except Exception:
            pass
        try:
            from resources.lib.providers.watched_provider import clear_cache
            clear_cache()
        except Exception:
            pass
        data.clear_cache()
        try:
            data.clear_menu_cache()
        except Exception:
            pass
        try:
            provider_now = data.provider()
        except Exception:
            provider_now = ''
        provider_changed = (bool(self._provider_seen)
                            and provider_now != self._provider_seen)
        self._provider_seen = provider_now
        try:
            # Hero artwork switch (fanart vs thumb) is read at open.
            self._hero_art = ADDON.getSetting('tvui_hero_art') or '0'
        except Exception:
            pass
        with self._ui_lock:
            for screen in list(self._screens.values()):
                for tab in screen.tabs:
                    tab.entries = None
                    tab.pos = 0
                    tab.version += 1
            self.home = model.HomeScreen()
            if self.stack:
                self.stack[0] = self.home
            self._row_version = None
            self._last_hero = None
            self._focus_row_pending = True
            try:
                # Provider switch must refresh the rail icon too.
                self.setProperty('hero.provider_icon', self._provider_icon())
            except Exception:
                pass
            # Menu switches also rebuild the left rail.
            try:
                self.entries = model.rail_entries()
                if not any(entry['id'] == self.current_id
                           for entry in self.entries):
                    self.current_id = 'home'
                self._fill_rail()
            except Exception:
                log('rail refresh failed: ' + traceback.format_exc(),
                    xbmc.LOGERROR)
            self._show_screen()
        if provider_changed:
            # Reload rows later so Up Next fills once the first sync lands.
            self._provider_refresh_due = time.time() + 25.0
        log('refreshed after settings change (provider {})'.format(
            data.provider()))

    def _window_active(self):
        try:
            return (bool(self._window_id)
                    and xbmcgui.getCurrentWindowId() == self._window_id)
        except Exception:
            return False

    def _tick(self):
        if not self._alive:
            return
        with self._ui_lock:
            if not self._alive or not self.stack:
                return
            try:
                focus = self.getFocusId()
                if focus:
                    self._last_focus = focus
                if focus in (RAIL, RAIL_OPEN):
                    self._sync_rail(focus)
                if not focus and self._window_active():
                    target = TABS
                    try:
                        if self.getControl(self._row_id).size() > 0:
                            target = self._row_id
                    except Exception:
                        pass
                    self.setFocusId(target)
            except Exception:
                pass
            self._tick_player()
            self._show_now_playing()
            screen = self.screen
            try:
                selected = self.getControl(TABS).getSelectedPosition()
            except Exception:
                selected = screen.active
            if selected != screen.active:
                if time.time() < self._tab_lock_until:
                    try:
                        self.getControl(TABS).selectItem(screen.active)
                    except Exception:
                        pass
                else:
                    self._save_pos()
                    # The row we are leaving goes back to its snapshot form.
                    previous = screen.tab()
                    if previous is not None and previous.entries:
                        data.freeze_entries(previous.entries)
                    screen.active = max(0, min(selected, len(screen.tabs) - 1))
                    self._reflect_tabs()
                    self._row_version = None
                    self._activate_current()
            tab = screen.tab()
            if tab is None:
                return
            version = (id(screen), screen.active, tab.version)
            if tab.entries is not None and self._row_version != version:
                self._fill_row(tab)
                self._row_version = version
            if tab.stale:
                self._reload_current()
            if (self._focus_row_pending
                    and (not self._playing_now or self._preview_on
                         or self._now_playing)
                    and self._window_active()):
                try:
                    if self.getControl(self._row_id).size() > 0:
                        self.setFocusId(self._row_id)
                        if self.getFocusId() == self._row_id:
                            self._focus_row_pending = False
                            self._return_to_row = False
                            # Restore current row position (tab.pos can lag).
                            try:
                                current = self.getControl(
                                    self._row_id).getSelectedPosition()
                            except Exception:
                                current = max(tab.pos, 0)
                            self._settle_selection(
                                self._row_id, max(current, 0))
                except Exception:
                    pass
            self._update_busy(tab)
            self._update_hero()
            self._preview_tick()
            if (self._preview_on and not self._preview_full
                    and time.time() > self._preview_keep
                    and self._window_active()):
                try:
                    focused = self.getFocusId()
                except Exception:
                    focused = 0
                if focused in (TABS, RAIL, RAIL_OPEN,
                               PAGE_PREV, PAGE_NEXT):
                    self._preview_stop()
                    if self._preview_params:
                        self._preview_due = (time.time()
                                             + self._preview_delay())

    def _warm(self):
        for _ in range(20):
            if self._stop.is_set():
                return
            if time.time() - self._last_action > 1.0:
                break
            self._stop.wait(0.2)
        started = time.time()
        done = 0
        for tab in list(self.home.tabs if self.home else []):
            if self._stop.is_set():
                return
            if tab.entries is None:
                try:
                    tab.load()
                except Exception:
                    pass
            if tab is not (self.screen.tab() if self.screen else None):
                data.freeze_entries(tab.entries)
            done += 1
            while time.time() - self._last_action < 0.6:
                if self._stop.wait(0.1):
                    return
        log('warmed {}/{} home rows in {:.1f}s'.format(
            done, len(self.home.tabs) if self.home else 0,
            time.time() - started))
        self._save_home_cache()

    def _tmdbm_proxy_port(self):
        try:
            path = xbmcvfs.translatePath(
                'special://profile/addon_data/tmdbm.trailers/proxy_port.txt')
            with open(path, 'r') as handle:
                return (handle.read() or '').strip()
        except Exception:
            return ''

    def _is_trailer_file(self, path=None):
        if path is None:
            try:
                path = xbmc.Player().getPlayingFile() or ''
            except Exception:
                return False
        path = path.lower()
        if any(mark in path for mark in (
                'imdb-video', 'youtube.com', 'youtu.be', 'googlevideo',
                'plugin.video.youtube', 'tmdbm.trailers',
                'mode=play_trailer', 'mode=youtube_play')):
            return True
        # tmdbm.trailers resolves YouTube DASH to its shared local proxy
        # (http://127.0.0.1:<port>/mpd/<id>.mpd), so the plugin/YouTube
        # markers are gone from the playing file Kodi reports.
        if '/mpd/' in path and path.startswith(
                ('http://127.0.0.1:', 'http://localhost:')):
            port = self._tmdbm_proxy_port()
            if not port:
                return True
            return (':{}/'.format(port)) in path
        return False

    def _preview_log_watch(self):
        # Count Kodi's stall log lines since the preview started.
        if not self._log_path:
            return 0
        now = time.time()
        if now - self._log_scan < 0.5:
            return self._log_stalls
        self._log_scan = now
        try:
            with open(self._log_path, 'rb') as handle:
                handle.seek(self._log_pos)
                data = handle.read(131072)
                self._log_pos = handle.tell()
        except Exception:
            # Unreadable or rotated log: stop watching, never break previews.
            self._log_path = ''
            return 0
        if data and not (self._preview_full or self._menu_open):
            # Only the card is judged for stalls (full window may seek).
            self._log_stalls += (data.count(b'stream stalled')
                                 + data.count(b'timeout waiting for buffer'))
        return self._log_stalls

    def _tick_player(self):
        try:
            playing = xbmc.Player().isPlaying()
        except Exception:
            playing = False
        self._playing_now = playing
        if playing and self._tv_play_pending:
            self._tv_play_pending = False
            self._tv_play_own = True
            self._remember_playing_file()
        if (self._tv_play_pending
                and time.time() > self._tv_play_pending_until):
            self._tv_play_pending = False
        if (playing and not self._preview_on and self._abandon_url
                and time.time() < self._abandon_until):
            # Late-opening abandoned preview: cut it here.
            try:
                current = xbmc.Player().getPlayingFile() or ''
            except Exception:
                current = ''
            if current:
                self._abandon_blank = 0.0
                mine = self._preview_url_matches(self._abandon_url, current)
            else:
                # No path reported: the live player is that stalled preview.
                now = time.time()
                if not self._abandon_blank:
                    self._abandon_blank = now
                mine = now - self._abandon_blank > 3.0
            if mine:
                try:
                    xbmc.Player().stop()
                    log('abandoned preview stopped')
                except Exception:
                    pass
                self._abandon_url = ''
                self._abandon_until = 0.0
                self._abandon_blank = 0.0
                # Treated as a trailer stop: no refresh, only the focus back.
                self._trailer_playing = True
                playing = False
                self._playing_now = False
        if self._abandon_url and time.time() >= self._abandon_until:
            self._abandon_url = ''
            self._abandon_until = 0.0
            self._abandon_blank = 0.0
        if self._preview_on and self._resolving():
            self._preview_takeover()
        if self._preview_on:
            self._preview_busy_off()
            if playing:
                self._preview_starting = 0.0
                self._preview_lost = 0.0
                if not self._preview_full:
                    # Keep the trailer silent here too (dialog may own screen).
                    self._keep_muted()
                try:
                    pfile = xbmc.Player().getPlayingFile() or ''
                except Exception:
                    pfile = ''
                if self.getProperty('hero.trailer') != '1' and pfile:
                    # HasVideo alone is not a shown frame; also need width.
                    try:
                        width = xbmc.getInfoLabel(
                            'Player.Process(videowidth)')
                    except Exception:
                        width = ''
                    if width and width != '0':
                        # First frame shown: hide fanart, show the video.
                        self.setProperty('hero.trailer', '1')
                if pfile:
                    self._preview_novideo = 0.0
                stall = False
                if not pfile and not self._menu_open:
                    # Unregistered item never renders: counted as stall below.
                    now = time.time()
                    if not self._preview_novideo:
                        self._preview_novideo = now
                    elif now - self._preview_novideo >= 12.0:
                        stall = True
                if not self._menu_open and self._preview_log_watch() >= 3:
                    # Repeated stalls: dead source, stop the preview.
                    stall = True
                if stall:
                    self._preview_novideo = 0.0
                    log('preview stalled without video, stopped')
                    self._preview_end()
                    self._trailer_playing = False
                    self._trailer_play = False
                    self._was_playing = False
                    return
            elif (self._preview_starting
                    and time.time() - self._preview_starting < 20):
                pass
            else:
                # Resolving a stream can briefly report "not playing".
                if not self._preview_lost:
                    self._preview_lost = time.time()
                if time.time() - self._preview_lost >= 3.0:
                    self._preview_lost = 0.0
                    self._preview_end()
                    self._trailer_playing = False
                    self._trailer_play = False
                    self._was_playing = False
                    return
        current_file = ''
        if playing:
            try:
                current_file = xbmc.Player().getPlayingFile() or ''
            except Exception:
                current_file = ''
        switched = bool(playing and current_file
                        and current_file != self._playing_mark)
        if playing and (not self._was_playing or switched):
            if not self._was_playing:
                self._playing_since = time.time()
            if self._preview_on:
                if self._preview_full:
                    # The full trailer always plays with sound.
                    if self._mute_owned:
                        self._restore_mute()
                elif not self._mute_owned:
                    self._preview_mute_on()
            is_trailer = self._is_trailer_file(current_file)
            # Trailers played from a dialog (Extended INFO, TMDb INFO) open
            # the player directly, without _play_start/PlayMedia; any
            # non-preview trailer file is the viewer's own playback.
            user_trailer = (is_trailer and not self._preview_on
                            and (self._tv_play_own
                                 or time.time() >= self._preview_quiet_until))
            started = self._trailer_play or user_trailer
            self._trailer_playing = self._preview_on or started
            if started and not self._preview_on and not self._tv_play_own:
                # Own it like a film, so the TV window keeps rendering its
                # frames and the Now Playing entry brings it back to fullscreen.
                self._tv_play_own = True
                self._remember_playing_file()
            self._trailer_play = False
        elif not playing and self._was_playing and not self._preview_on:
            if time.time() - self._playing_since > 3.0:
                self._tv_play_own = False
                try:
                    win = xbmcgui.Window(10000)
                    win.clearProperty('tmdbmovies.tv_playing_file')
                    win.clearProperty('tmdbmovies.playing_file')
                    win.clearProperty('tmdbmovies.playing_token')
                except Exception:
                    pass
                if self._trailer_playing:
                    # Trailer stop: keep rows, only restore focus.
                    if (self._return_to_row
                            or (self._prev_focus in (ROW, ROW_WIDE)
                                and time.time() - self._back_ts > 2.0)):
                        self._focus_row_pending = True
                    log('trailer stop: no list refresh')
                else:
                    self._invalidate_rows()
                    # Refresh again once watched marks land.
                    self._play_refresh_due = time.time() + 2.5
            self._trailer_play = False
            self._trailer_playing = False
        if playing:
            if current_file:
                self._playing_mark = current_file
        else:
            self._playing_mark = ''
        self._was_playing = playing

    def _invalidate_rows(self):
        try:
            focus = self.getFocusId()
        except Exception:
            focus = 0
        data.clear_cache()
        screens = [self.home]
        screens.extend(self._screens.values())
        for screen in screens:
            if screen is None:
                continue
            for tab in screen.tabs:
                tab.mark_stale()
        self._last_hero = None
        # Foreground playback can steal list focus; fall back to last control.
        if (focus in (ROW, ROW_WIDE)
                or self._prev_focus in (ROW, ROW_WIDE)
                or self._return_to_row):
            self._focus_row_pending = True
        tab = self.screen.tab() if self.screen else None
        if tab is not None and tab.entries is None:
            self._activate_current()
        else:
            self._reload_current()

    def _reload_current(self):
        tab = self.screen.tab() if self.screen else None
        if tab is None or not tab.stale or tab.loading:
            return
        threading.Thread(target=tab.reload, name='tmdbmovies-tv-reload',
                         daemon=True).start()

    def _load_sync(self, screen):
        tab = screen.tab() if screen else None
        if not tab or tab.entries is not None or tab.loading:
            return
        self.setProperty('busy', 'Loading')
        try:
            tab.load()
        finally:
            self.setProperty('busy', '')
            self._busy_state = None

    def _open_rail(self, index):
        entries = self._rail_entries()
        if not (0 <= index < len(entries)):
            return
        entry = entries[index]
        if entry.get('kind') == 'now_playing':
            self._resume_player()
            return
        with self._ui_lock:
            if entry.get('kind') == 'home':
                self.stack = [self.home]
                self.current_id = 'home'
            elif entry.get('id') == 'search_menu':
                self.current_id = 'search_menu'
                self._search(entry)
                return
            else:
                url = entry.get('url') or ''
                screen = self._screens.get(url)
                if screen is None:
                    self.setProperty('busy', 'Loading')
                    try:
                        items = data.menu_tabs(url)
                    finally:
                        self.setProperty('busy', '')
                        self._busy_state = None
                    if items:
                        screen = model.MenuScreen(entry['title'], items)
                    else:
                        screen = model.DirectoryScreen(entry['title'], url)
                        self._load_sync(screen)
                    self._screens[url] = screen
                screen.section_id = entry['id']
                self.stack = [self.home, screen]
                self.current_id = entry['id']
            self._fill_rail()
            want_row = bool(self.screen and len(self.screen.tabs) == 1)
            self._focus_row_pending = want_row
            self._show_screen()
            if not want_row:
                self.setFocusId(TABS)

    def _search(self, entry):
        dialog = xbmcgui.Dialog()
        choice = dialog.select('Search', ['Movies', 'TV Shows'])
        if choice < 0:
            self._fill_rail()
            self.setFocusId(TABS)
            return
        kind = 'movie' if choice == 0 else 'tv'
        query = dialog.input(
            'Search ' + ('Movies' if choice == 0 else 'TV Shows'))
        if not query:
            self._fill_rail()
            self.setFocusId(TABS)
            return
        url = (data.PLUGIN + '?mode=perform_search_query&query=' +
               quote(query) + '&type=' + kind)
        self._push_directory(url, 'Search: ' + query)

    def _push_search_directory(self, url):
        try:
            params = dict(parse_qsl(urlsplit(url).query))
        except Exception:
            params = {}
        titles = {
            'youtube_search': 'Search YouTube',
            'usenet_search': 'Search Usenet',
            'detonate_search': 'Search Detonate',
        }
        title = titles.get(params.get('mode') or '', 'Search')
        self._push_directory(url, title)

    def _search_input(self, params):
        """Keyboard for the search modes whose plugin handlers rely on a
        real container (they used Container.Update, which this window lacks)."""
        mode = params.get('mode') or ''
        if mode == 'youtube_search_title':
            default = ' '.join(part for part in (
                params.get('title') or '', params.get('year') or '')
                if part).strip()
            query = xbmcgui.Dialog().input(
                'Search Youtube', defaultt=default,
                type=xbmcgui.INPUT_ALPHANUM)
            if not query:
                return
            results = {'mode': 'youtube_results', 'query': query,
                       'tmdb_id': params.get('tmdb_id') or '',
                       'type': params.get('type') or '',
                       'title': params.get('title') or '',
                       'year': params.get('year') or ''}
            if params.get('season'):
                results['season'] = params['season']
            self._push_directory(
                'plugin://plugin.video.tmdbmovies/?' + urlencode(results),
                'YouTube: ' + query)
            return
        if mode == 'youtube_search_empty':
            query = xbmcgui.Dialog().input(
                'Search Youtube', defaultt='',
                type=xbmcgui.INPUT_ALPHANUM)
            if not query:
                return
            self._push_directory(
                'plugin://plugin.video.tmdbmovies/?' + urlencode(
                    {'mode': 'youtube_results', 'query': query}),
                'YouTube: ' + query)
            return
        if mode == 'usenet_search_input':
            query = xbmcgui.Dialog().input(
                'Search Usenet', defaultt='',
                type=xbmcgui.INPUT_ALPHANUM)
            if not query:
                return
            self._push_directory(
                'plugin://plugin.video.tmdbmovies/?' + urlencode(
                    {'mode': 'usenet_results', 'query': query.strip()}),
                'Usenet: ' + query.strip())

    def _browse_url(self, url):
        """Browse Show / Browse Season from the context menu: opens the plugin
        directory inside the TV interface instead of the classic list."""
        if not url:
            return
        try:
            params = dict(parse_qsl(urlsplit(url).query))
        except Exception:
            params = {}
        if params.get('mode') == 'episodes':
            title = 'Season ' + str(params.get('season') or '')
        else:
            title = params.get('title') or params.get('tv_show_title') or 'Browse'
        self._push_directory(url, title)

    def _push_directory(self, url, title):
        with self._ui_lock:
            screen = self._screens.get(url)
            if screen is None:
                screen = model.DirectoryScreen(tiles.clean(title), url)
                self._screens[url] = screen
                self._load_sync(screen)
            else:
                for tab in screen.tabs:
                    tab.pos = 0
            screen.section_id = self.current_id
            self.stack.append(screen)
            want_row = len(screen.tabs) == 1
            self._focus_row_pending = want_row
            self._show_screen()
            if not want_row:
                self.setFocusId(TABS)

    def _back(self):
        now = time.time()
        if now < self._back_lock_until:
            return
        self._back_lock_until = now + 0.25
        try:
            focus = self.getFocusId()
        except Exception:
            focus = 0
        if focus in (ROW, ROW_WIDE):
            screen = self.screen
            tab = screen.tab() if screen else None
            if tab is not None and tab.history:
                self._page(-1)
                return
            if len(self.stack) <= 1:
                # Root list: open the left rail menu first, as in tmdbm.trailers.
                self.setFocusId(RAIL)
                return
            if screen and len(screen.tabs) > 1:
                self.setFocusId(TABS)
                return
        with self._ui_lock:
            if len(self.stack) > 1:
                self.stack.pop()
                screen = self.stack[-1]
                if len(self.stack) > 1:
                    self.current_id = getattr(
                        screen, 'section_id', self.current_id)
                else:
                    self.current_id = 'home'
                self._fill_rail()
                self._focus_row_pending = True
                self._show_screen()
                return
        if focus not in (RAIL, RAIL_OPEN):
            # Anywhere else on the root screen: Back opens the rail next.
            self.setFocusId(RAIL)
            return
        self._leave()

    def _leave(self):
        # Close only: the classic root stays on screen behind the TV window.
        self.leave_target = None
        self.close()

    def _resume_player(self):
        try:
            if xbmc.Player().isPlaying():
                xbmc.executebuiltin('ActivateWindow(fullscreenvideo)')
        except Exception:
            pass

    def _play(self, url):
        # Clear any resolving preview so it cannot take over or mute this play.
        self._preview_clear()
        self._abandon_url = ''
        self._abandon_until = 0.0
        self._abandon_blank = 0.0
        self._mute_until = 0.0
        self._restore_mute()
        self._user_play_until = time.time() + 60.0
        try:
            # TV-launched mark; pill appears only at source pick.
            xbmcgui.Window(10000).setProperty('tmdbmovies.from_tv', '1')
            # _preview_tick trailer guard (see _mark_searching in player.py).
            xbmcgui.Window(10000).setProperty(
                'tmdbmovies.searching_until', str(time.time() + 15.0))
        except Exception:
            pass
        with self._ui_lock:
            # The preview stop must not be read as the end of this playback.
            self._trailer_playing = False
            self._was_playing = False
        # YouTube search results are trailers: no watched mark, no row refresh.
        self._trailer_play = 'mode=youtube_play' in url
        try:
            if self.getFocusId() in (ROW, ROW_WIDE):
                self._return_to_row = True
        except Exception:
            pass
        log('play: {}'.format(url.split('?')[0]), xbmc.LOGDEBUG)
        threading.Thread(target=self._play_start, args=(url,),
                         name='tmdbmovies-tv-play', daemon=True).start()

    def _play_start(self, url):
        mode = ''
        try:
            mode = dict(parse_qsl(urlsplit(url).query)).get('mode') or ''
        except Exception:
            mode = ''
        # Sources window only (RunPlugin dialog, nothing plays yet): do not
        # wait out a resolving trailer preview. The preview worker/gen check
        # stops it as soon as play() returns, so the dialog opens at once.
        _dialog_only = mode in ('sources', 'tmdb_resolve')
        locked = False
        if _dialog_only:
            locked = self._preview_serial.acquire(timeout=0.3)
        else:
            # Wait out a resolving preview so it cannot replace this playback.
            locked = self._preview_serial.acquire(timeout=4.0)
        try:
            if not _dialog_only:
                # Confirm the preview fully stopped before PlayMedia (cap 6s).
                _had_preview = self._preview_quiet_until > time.time() - 2.0
                try:
                    _was_playing = xbmc.Player().isPlaying()
                except Exception:
                    _was_playing = False
                if _had_preview or _was_playing:
                    _stop_deadline = time.time() + 6.0
                    _confirm_since = None
                    while time.time() < _stop_deadline:
                        try:
                            if xbmc.Player().isPlaying() or xbmc.getCondVisibility('Player.HasVideo'):
                                _confirm_since = None
                            elif _confirm_since is None:
                                _confirm_since = time.time()
                            elif time.time() - _confirm_since >= 0.5:
                                break
                        except Exception:
                            break
                        time.sleep(0.1)
                wait = self._preview_quiet_until - time.time()
                if wait > 0:
                    time.sleep(min(wait, 2.0))
            self._tv_play_own = False
            self._tv_play_pending = True
            self._tv_play_pending_until = time.time() + 60.0
            if _dialog_only:
                # RunPlugin opens the sources window directly, without Kodi's
                # PlayMedia busy spinner (the classic list does the same).
                xbmc.executebuiltin(
                    'RunPlugin("{}")'.format(url.replace('"', '%22')))
            else:
                xbmc.executebuiltin(
                    'PlayMedia("{}")'.format(url.replace('"', '%22')))
        finally:
            if locked:
                self._preview_serial.release()

    def _run(self, url):
        xbmc.executebuiltin(
            'RunPlugin("{}")'.format(url.replace('"', '%22')))

    def _activate(self, entry):
        url = entry.get('url') or ''
        if not url:
            return
        try:
            params = dict(parse_qsl(urlsplit(url).query))
        except Exception:
            params = {}
        mode = params.get('mode') or ''
        if mode in ('extended_info', 'actor_dialog'):
            self._run(url)
            return
        if mode in ('youtube_search_title', 'youtube_search_empty',
                    'usenet_search_input'):
            self._search_input(params)
            return
        if mode in ('youtube_play', 'detonate_play', 'usenet_custom_play'):
            self._play(url)
            return
        if entry.get('folder'):
            if not params:
                return
            if mode in ('sources', 'tmdb_resolve'):
                self._play(url)
                return
            li = entry.get('li')
            title = li.getLabel() if li is not None else ''
            self._push_directory(url, title)
            return
        if mode in ('sources', 'tmdb_resolve'):
            self._play(url)
            return
        if mode in ('noop', ''):
            return
        self._run(url)

    def _refresh_screen(self):
        with self._ui_lock:
            data.clear_cache()
            screen = self.screen
            if screen:
                for tab in screen.tabs:
                    tab.mark_stale()
            self._last_hero = None
            tab = screen.tab() if screen else None
            if tab is not None and tab.entries is None:
                self._activate_current()
            else:
                self._reload_current()

    def _context_menu(self):
        try:
            self._prev_focus = self.getFocusId() or self._prev_focus
        except Exception:
            pass
        # Menu claims the screen at once (no preview behind it).
        self._menu_open = True
        try:
            entry = self._current_entry()
            heading = ''
            if entry:
                li = entry.get('li')
                if li is not None:
                    try:
                        heading = li.getLabel() or ''
                    except Exception:
                        heading = ''
            items = []
            if entry:
                tab = self.screen.tab() if self.screen else None
                try:
                    items = contextmenu.build(entry, tab.url if tab else '')
                except Exception:
                    log('context menu build: ' + traceback.format_exc(),
                        xbmc.LOGERROR)
                    items = []
            options = []
            if entry and entry.get('url'):
                try:
                    params = dict(parse_qsl(urlsplit(entry['url']).query))
                except Exception:
                    params = {}
                if entry.get('folder') and params.get('mode') not in (
                        'sources', 'tmdb_resolve'):
                    options.append({'label': LABEL_OPEN})
                else:
                    options.append({'label': LABEL_PLAY})
            options.extend(items)
            options.append({'label': LABEL_REFRESH, 'special': 'refresh'})
            if self._preview_on:
                # Running preview opens fullscreen from here, never behind menu.
                options.insert(0, {'label': LABEL_SWITCH,
                                   'special': 'switch_trailer'})
            choice = menu.show([item['label'] for item in options], heading)
        finally:
            self._menu_open = False
        if choice < 0:
            if self._preview_params and not self._preview_on:
                self._preview_due = time.time() + self._preview_delay()
            return
        item = options[choice]
        special = item.get('special')
        if special == 'switch_trailer':
            self._switch_trailer()
            return
        self._preview_stop()
        if special == 'refresh':
            self._refresh_screen()
            return
        if special == 'browse':
            self._browse_url(item.get('url') or '')
            return
        if not item.get('action'):
            if special == 'library':
                threading.Thread(
                    target=contextmenu.add_to_library,
                    args=(item.get('data') or {},),
                    name='tmdbmovies-tv-library', daemon=True).start()
                # Reload in place (full refresh reset Home to UP NEXT).
                self._rows_refresh_due = time.time() + 1.6
            elif entry:
                self._activate(entry)
            return
        mode = contextmenu.action_mode(item['action'])
        if mode in ('global_info', 'play_trailer'):
            try:
                if self.getFocusId() in (ROW, ROW_WIDE) or self._prev_focus in (
                        ROW, ROW_WIDE):
                    self._return_to_row = True
            except Exception:
                pass
            if mode == 'global_info':
                self._info_return_row = True
            elif mode == 'play_trailer':
                self._trailer_play = True
                # Same ownership handshake as _play_start: trailers open the
                # player directly (RunPlugin -> Player().play), not PlayMedia.
                self._abandon_url = ''
                self._abandon_until = 0.0
                self._abandon_blank = 0.0
                self._user_play_until = time.time() + 60.0
                self._tv_play_own = False
                self._tv_play_pending = True
                self._tv_play_pending_until = time.time() + 60.0
        action = item['action'] or ''
        if action.startswith('Container.Update('):
            # No own container: open the listing as a TV screen instead.
            inner = action[len('Container.Update('):].rstrip()
            if inner.endswith(')'):
                inner = inner[:-1]
            inner = inner.strip().strip('"\'')
            if inner.startswith('plugin://plugin.video.tmdbmovies'):
                self._push_search_directory(inner)
            elif inner.startswith('plugin://') or inner.startswith('http'):
                xbmc.executebuiltin(
                    'ActivateWindow(Videos,"%s",return)'
                    % inner.replace('"', '%22'))
            return
        xbmc.executebuiltin(action)
        if mode in contextmenu.STATE_MODES:
            # Reload rows only, keeping tab/position/focus.
            self._rows_refresh_due = time.time() + 1.6

    def onAction(self, action):  # noqa: N802
        if not self._alive:
            return
        try:
            self._on_action(action)
        finally:
            if self._alive:
                try:
                    focus = self.getFocusId()
                    if focus:
                        self._prev_focus = focus
                except Exception:
                    pass

    def _on_action(self, action):
        self._last_action = time.time()
        try:
            focus = self.getFocusId()
        except Exception:
            focus = 0
        if focus in (RAIL, RAIL_OPEN):
            self._sync_rail_soon()
        if self._full_win is not None and action.getId() in ACTION_BACK:
            # Back closes the view only; the stream keeps running in the card.
            if self._preview_on and self.getProperty('hero.trailer') != '1':
                self._preview_stop()
            else:
                self._close_full(returning=True)
            return
        if action.getId() in (7, 11) + ACTION_BACK:
            self._preview_stop()
        if action.getId() in (5, 6):
            try:
                focus = self.getFocusId()
            except Exception:
                focus = 0
            if focus == TABS:
                # C++ already jumped the tab strip by a page; undo it.
                try:
                    self._tab_lock_until = time.time() + 0.8
                    self.getControl(TABS).selectItem(self.screen.active)
                except Exception:
                    pass
            if focus in (TABS, PAGE_PREV, PAGE_NEXT):
                self._page(1 if action.getId() == 6 else -1)
                return
        if action.getId() == 2:
            # Right from rail: hidden tab strip cannot take focus; use the row.
            try:
                focus = self.getFocusId()
            except Exception:
                focus = 0
            if focus in (RAIL, RAIL_OPEN):
                target = 0
                if self.screen and len(self.screen.tabs) > 1:
                    target = TABS
                else:
                    try:
                        if self.getControl(self._row_id).size() > 0:
                            target = self._row_id
                    except Exception:
                        target = 0
                if target:
                    try:
                        self.setFocusId(target)
                    except Exception:
                        pass
        if action.getId() == 4:
            # Down from tabs/arrows: land on the visible row.
            prev = self._prev_focus
            if prev in (0, TABS, PAGE_PREV, PAGE_NEXT):
                try:
                    if self.getControl(self._row_id).size() > 0:
                        self.setFocusId(self._row_id)
                except Exception:
                    pass
        if action.getId() == ACTION_CONTEXT:
            self._context_menu()
            return
        if action.getId() in ACTION_BACK:
            self._back_ts = time.time()
            self._back()

    def onClick(self, control_id):  # noqa: N802
        if not self._alive:
            return
        self._preview_stop()
        if control_id == PAGE_PREV:
            self._page(-1)
            return
        if control_id == PAGE_NEXT:
            self._page(1)
            return
        if control_id in (RAIL, RAIL_OPEN):
            position = self.getControl(control_id).getSelectedPosition()
            self._open_rail(position)
            return
        elif control_id == TABS:
            screen = self.screen
            if not screen:
                return
            index = self.getControl(TABS).getSelectedPosition()
            if index != screen.active:
                self._save_pos()
                screen.active = index
                self._show_screen()
            self.setFocusId(TABS)
        elif control_id in (ROW, ROW_WIDE):
            screen = self.screen
            tab = screen.tab() if screen else None
            if not tab or not tab.entries:
                return
            position = self.getControl(control_id).getSelectedPosition()
            if position >= self._row_base:
                kind = self._page_buttons.get(position)
                if kind == 'next':
                    self._page(1)
                elif kind == 'prev':
                    self._page(-1)
                return
            if 0 <= position < len(tab.entries):
                tab.pos = position
                self._activate(tab.entries[position])


class TrailerFullWindow(xbmcgui.WindowXMLDialog):
    """Full screen view of the trailer that is already playing.

    The window only renders the running player, so opening it and closing
    it never touches the stream: no restart, no resume, the position and
    the sound carry on.
    """

    def __init__(self, *args, **kwargs):
        self._owner = kwargs.pop('owner', None)
        self._closed = False
        self._osd_until = 0.0
        super().__init__(*args)
        threading.Thread(target=self._osd_watch, name='tmdbmovies-trailer-osd',
                         daemon=True).start()

    def _osd_watch(self):
        while not self._closed:
            time.sleep(0.5)
            try:
                if (self.getProperty('trailer.osd') == '1'
                        and time.time() > self._osd_until):
                    self.setProperty('trailer.osd', '')
            except Exception:
                return

    def _show_osd(self):
        try:
            self.setProperty('trailer.osd', '1')
        except Exception:
            pass
        self._osd_until = time.time() + 4.0

    def _hide_osd(self):
        self._osd_until = 0.0
        try:
            self.setProperty('trailer.osd', '')
        except Exception:
            pass

    def _seek(self, delta):
        player = xbmc.Player()
        try:
            cur = player.getTime() or 0.0
            total = player.getTotalTime() or 0.0
            target = max(0.0, cur + delta)
            if total > 1:
                target = min(target, total - 2.0)
            player.seekTime(target)
        except Exception:
            pass

    def onAction(self, action):  # noqa: N802
        action_id = action.getId()
        if action_id in ACTION_BACK:
            if self.getProperty('trailer.osd') == '1':
                self._hide_osd()
            else:
                self.close()
            return
        if action_id == 13:  # Stop
            try:
                xbmc.Player().stop()
            except Exception:
                pass
            self.close()
            return
        if action_id in (7, 12):  # Select / PlayPause
            try:
                if xbmc.Player().isPlaying():
                    xbmc.Player().pause()
            except Exception:
                pass
            self._show_osd()
            return
        if action_id in (1, 2):  # Left / Right: -/+ 15 s
            self._seek(-15 if action_id == 1 else 15)
            self._show_osd()
            return
        if action_id in (3, 4, 100, 101):  # Up / Down / mouse: show the bar
            self._show_osd()

    def close(self):
        if self._closed:
            return
        self._closed = True
        owner = self._owner
        self._owner = None
        try:
            self.setProperty('trailer.osd', '')
        except Exception:
            pass
        try:
            xbmcgui.WindowXMLDialog.close(self)
        except Exception:
            pass
        if owner is not None:
            try:
                owner._full_window_closed(self)
            except Exception:
                pass
