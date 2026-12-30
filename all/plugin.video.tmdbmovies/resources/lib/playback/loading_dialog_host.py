# -*- coding: utf-8 -*-
"""Resolver dialog (loading screen + scan progress) shown by the service.

Kodi's invoker waits at the end of a script for every Python thread of its
interpreter. A dialog kept open by a plugin invocation (doModal on a helper
thread) can leave that invocation alive forever, and then Kodi hangs at exit
("script didn't stop in 5 seconds - let's kill it").

Both uses of resolver_window.xml now run here, in the service (which lives as
long as Kodi), shown non-modally without any modal thread. Plugin invocations
only publish their state through Window(10000) properties:

Loading screen (play invocation, player.py):
  tmdbmovies.loading_open     token while the loading screen should be up
  tmdbmovies.loading_lines    textbox content (lines joined with [CR])
  tmdbmovies.loading_percent  progress percent (0-100)
  tmdbmovies.fanart / poster / clearlogo / dialog_header / torrserver_flag

Scan dialog (list_sources invocation, player.py):
  tmdbmovies.scan_open        token while the scan dialog should be up
  tmdbmovies.scan_text        textbox content
  tmdbmovies.scan_percent     progress percent (0-100)
  tmdbmovies.scan_cancelled   token written here when the viewer presses BACK

When the viewer cancels with BACK/STOP the loop clears the open property itself
(and sets scan_cancelled for the scan dialog).
"""
import threading
import time

import xbmc
import xbmcgui

from resources.lib.core.config import ADDON

OPEN_PROP = 'tmdbmovies.loading_open'
LINES_PROP = 'tmdbmovies.loading_lines'
PERCENT_PROP = 'tmdbmovies.loading_percent'
SCAN_OPEN_PROP = 'tmdbmovies.scan_open'
SCAN_TEXT_PROP = 'tmdbmovies.scan_text'
SCAN_PERCENT_PROP = 'tmdbmovies.scan_percent'
SCAN_CANCELLED_PROP = 'tmdbmovies.scan_cancelled'
SCANNING_MODE_PROP = 'tmdbmovies.scanning_mode'
SKIP_OPEN_PROP = 'tmdbmovies.skip_open'
SKIP_TITLE_PROP = 'tmdbmovies.skip_title'
SKIP_POSTER_PROP = 'tmdbmovies.skip_poster'
SKIP_ACTION_PROP = 'tmdbmovies.skip_action'
SKIP_RESULT_PROP = 'tmdbmovies.skip_result'
DIALOG_OPEN_PROP = 'tmdbmovies.loading_dialog_open'
FLAG_PROP = 'tmdbmovies.torrserver_flag'
POLL_MS = 100

_monitor = None
_state = {'kind': '', 'token': '', 'dlg': None, 'lines': None, 'percent': -1,
          'deadline': 0.0, 'skip_secs': None}


def _log(message, level=xbmc.LOGINFO):
    try:
        xbmc.log('[TMDb Movies] [LOADING-HOST] %s' % message, level)
    except Exception:
        pass


class _HostDialog(xbmcgui.WindowXMLDialog):
    def __init__(self, *args, **kwargs):
        self.kind = 'loading'
        self.token = ''
        self.is_canceled = False

    def onInit(self):
        pass

    def update(self, content, percent):
        try:
            self.getControl(2000).setText(content or '')
        except Exception:
            pass
        try:
            self.getControl(5000).setPercent(int(percent or 0))
        except Exception:
            pass

    def onAction(self, action):
        if action in (xbmcgui.ACTION_PARENT_DIR, xbmcgui.ACTION_PREVIOUS_MENU,
                      xbmcgui.ACTION_STOP, xbmcgui.ACTION_NAV_BACK):
            token = self.token
            try:
                win = xbmcgui.Window(10000)
            except Exception:
                win = None
            if self.kind == 'loading':
                # Over a presenting film, STOP/BACK stops the player.
                try:
                    if (xbmc.getCondVisibility('Player.HasVideo')
                            and xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)')):
                        xbmc.Player().stop()
                except Exception:
                    pass
                if win is not None:
                    try:
                        if (win.getProperty(OPEN_PROP) or '') == token:
                            win.clearProperty(OPEN_PROP)
                        win.clearProperty(FLAG_PROP)
                    except Exception:
                        pass
            else:
                if win is not None:
                    try:
                        if (win.getProperty(SCAN_OPEN_PROP) or '') == token:
                            win.clearProperty(SCAN_OPEN_PROP)
                            win.setProperty(SCAN_CANCELLED_PROP, token)
                        win.clearProperty(SCANNING_MODE_PROP)
                        win.clearProperty(FLAG_PROP)
                    except Exception:
                        pass
            self.is_canceled = True
            try:
                self.close()
            except Exception:
                pass


class _SkipDialog(xbmcgui.WindowXMLDialog):
    """Skip Recap/Intro/Outro/Credits overlay (top-right, skip_intro.xml)."""
    COUNTDOWN_SEC = 15

    def __init__(self, *args, **kwargs):
        self.token = ''
        self.is_canceled = False

    def onInit(self):
        try:
            self.setFocusId(3011)
        except Exception:
            pass

    def onClick(self, controlId):
        _finish_skip(self, controlId == 3011)
        self.is_canceled = True

    def onAction(self, action):
        try:
            if action.getId() in (9, 10, 13, 92, 110):  # Back/Stop/Escape etc.
                _finish_skip(self, False)
                self.is_canceled = True
        except Exception:
            pass


def _finish_skip(dlg, skip):
    """Publish the viewer's answer and close the skip dialog."""
    token = getattr(dlg, 'token', '')
    try:
        win = xbmcgui.Window(10000)
        if token and (win.getProperty(SKIP_OPEN_PROP) or '') == token:
            win.setProperty(SKIP_RESULT_PROP, 'skip' if skip else 'no')
            win.clearProperty(SKIP_OPEN_PROP)
    except Exception:
        pass
    try:
        dlg.close()
    except Exception:
        pass


def start():
    """Start the dialog loop in the service (idempotent)."""
    global _monitor
    if _monitor is not None:
        return False
    try:
        _monitor = xbmc.Monitor()
        threading.Thread(target=_loop, daemon=True,
                         name='tmdbmovies-loading-host').start()
        _log('loop started in service')
        return True
    except Exception as error:
        _monitor = None
        _log('loop failed to start: %s' % error, xbmc.LOGERROR)
        return False


def _loop():
    try:
        while _monitor is not None and not _monitor.abortRequested():
            try:
                _tick()
            except Exception as error:
                _log('loop error: %s' % error, xbmc.LOGERROR)
            # xbmc.sleep pumps pending calls, so the dialog's onAction callback
            # runs on this thread (the dialog is shown non-modally).
            xbmc.sleep(POLL_MS)
    finally:
        _close('service stopping')


def _tick():
    win = xbmcgui.Window(10000)
    loading_token = (win.getProperty(OPEN_PROP) or '').strip()
    skip_token = (win.getProperty(SKIP_OPEN_PROP) or '').strip()
    scan_token = (win.getProperty(SCAN_OPEN_PROP) or '').strip()
    dlg = _state.get('dlg')
    if dlg is not None and getattr(dlg, 'is_canceled', False):
        _forget()
        dlg = None
    if dlg is not None:
        kind = _state.get('kind')
        current = _state.get('token')
        if kind == 'loading':
            if not loading_token:
                _close('request cleared')
                return
            if loading_token != current:
                _close('superseded')
                _open(win, 'loading', loading_token)
                return
            _sync(win, dlg, 'loading')
            return
        if kind == 'skip':
            if not skip_token or skip_token != current:
                _close('request cleared' if not skip_token else 'superseded')
                return
            _tick_skip(dlg)
            return
        if kind == 'scan':
            if not scan_token:
                _close('request cleared')
                return
            if loading_token or skip_token or scan_token != current:
                _close('superseded')
                return
            _sync(win, dlg, 'scan')
            return
        _close('unknown kind')
        return
    # Priority: loading screen > skip overlay > scan dialog.
    if loading_token:
        _open(win, 'loading', loading_token)
    elif skip_token:
        _open(win, 'skip', skip_token)
    elif scan_token:
        _open(win, 'scan', scan_token)


def _tick_skip(dlg):
    remaining = max(0.0, float(_state.get('deadline') or 0.0) - time.time())
    secs = int(remaining + 0.999)
    if secs != _state.get('skip_secs'):
        _state['skip_secs'] = secs
        try:
            dlg.setProperty('tmdbmovies.si_countdown', str(secs))
        except Exception:
            pass
        try:
            dlg.getControl(5000).setPercent(
                int(round(secs * 100.0 / _SkipDialog.COUNTDOWN_SEC)))
        except Exception:
            pass
    if remaining <= 0:
        _finish_skip(dlg, False)
        _forget()


def _open(win, kind, token):
    if kind == 'skip':
        try:
            dlg = _SkipDialog('skip_intro.xml', ADDON.getAddonInfo('path'),
                              'Default', '1080i')
        except Exception as error:
            _log('skip dialog create failed: %s' % error, xbmc.LOGERROR)
            return
        dlg.token = token
        _state.update({'kind': 'skip', 'token': token, 'dlg': dlg,
                       'lines': None, 'percent': -1, 'skip_secs': None,
                       'deadline': time.time() + _SkipDialog.COUNTDOWN_SEC})
        try:
            win.setProperty(DIALOG_OPEN_PROP, 'skip:' + token)
            dlg.setProperty('tmdbmovies.si_title', win.getProperty(SKIP_TITLE_PROP) or '')
            dlg.setProperty('tmdbmovies.si_poster', win.getProperty(SKIP_POSTER_PROP) or '')
            dlg.setProperty('tmdbmovies.si_action', win.getProperty(SKIP_ACTION_PROP) or 'Skip')
            dlg.setProperty('tmdbmovies.si_countdown', str(_SkipDialog.COUNTDOWN_SEC))
            dlg.show()
        except Exception as error:
            _log('skip dialog show failed: %s' % error, xbmc.LOGERROR)
            _forget()
            return
        _log('dialog opened (skip %s)' % token)
        _tick_skip(dlg)
        return
    try:
        dlg = _HostDialog('resolver_window.xml', ADDON.getAddonInfo('path'),
                          'Default', '1080i')
    except Exception as error:
        _log('dialog create failed: %s' % error, xbmc.LOGERROR)
        return
    dlg.kind = kind
    dlg.token = token
    _state.update({'kind': kind, 'token': token, 'dlg': dlg, 'lines': None,
                   'percent': -1, 'deadline': 0.0, 'skip_secs': None})
    try:
        win.setProperty(DIALOG_OPEN_PROP, kind + ':' + token)
        dlg.show()
    except Exception as error:
        _log('dialog show failed: %s' % error, xbmc.LOGERROR)
        _forget()
        return
    _log('dialog opened (%s %s)' % (kind, token))
    _sync(win, dlg, kind, force=True)


def _sync(win, dlg, kind, force=False):
    if kind == 'scan':
        # Same heartbeat the old ScanProgressDialog kept alive (onIdle/update).
        try:
            win.setProperty('tmdbmovies.searching_until', str(time.time() + 6.0))
        except Exception:
            pass
        lines = win.getProperty(SCAN_TEXT_PROP) or ''
        percent_prop = SCAN_PERCENT_PROP
    else:
        lines = win.getProperty(LINES_PROP) or ''
        percent_prop = PERCENT_PROP
    try:
        percent = int(float(win.getProperty(percent_prop) or 0))
    except Exception:
        percent = 0
    if not force and lines == _state.get('lines') and percent == _state.get('percent'):
        return
    _state['lines'] = lines
    _state['percent'] = percent
    try:
        dlg.update(lines, percent)
    except Exception:
        pass


def _forget():
    _state.update({'kind': '', 'token': '', 'dlg': None, 'lines': None,
                   'percent': -1, 'deadline': 0.0, 'skip_secs': None})
    try:
        xbmcgui.Window(10000).clearProperty(DIALOG_OPEN_PROP)
    except Exception:
        pass


def _close(reason=''):
    dlg = _state.get('dlg')
    kind = _state.get('kind') or ''
    _forget()
    if dlg is not None:
        _log('dialog closed (%s)' % (reason or 'close'))
        try:
            dlg.close()
        except Exception:
            pass
