import time
import traceback

import xbmc
import xbmcaddon
import xbmcgui


def alive(max_age=3.0):
    try:
        beat = float(xbmcgui.Window(10000).getProperty('tmdbmovies_tv_beat') or 0)
    except Exception:
        return False
    return beat > 0 and (time.time() - beat) < max_age


def open_window(tv_only=False, close_busy=False):
    from resources.lib.tvui import skin
    from resources.lib.tvui.window import (
        BEAT_PROP, CLOSE_PROP, CLOSED_PROP, TVWindow)

    props = xbmcgui.Window(10000)

    # Closing must not reopen the TV UI when Kodi re-runs open_tv_ui.
    try:
        closed = float(props.getProperty(CLOSED_PROP) or 0)
    except Exception:
        closed = 0.0
    try:
        folder = xbmc.getInfoLabel('Container.FolderPath') or ''
    except Exception:
        folder = ''
    if (closed and time.time() - closed < 3.0
            and (not folder or 'open_tv_ui' in folder)):
        xbmc.log('[TMDb Movies TV] directory restore after close ignored',
                 xbmc.LOGINFO)
        return 'closed'

    def _beat():
        try:
            return float(props.getProperty(BEAT_PROP) or 0)
        except Exception:
            return 0.0

    if time.time() - _beat() < 2.5:
        xbmc.log('[TMDb Movies TV] duplicate launch, closing the open window',
                 xbmc.LOGINFO)
        try:
            props.setProperty(CLOSE_PROP, '1')
        except Exception:
            pass
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if xbmc.Monitor().waitForAbort(0.2):
                return None
            if time.time() - _beat() >= 2.5:
                break
        else:
            xbmc.log('[TMDb Movies TV] already open, duplicate launch ignored',
                     xbmc.LOGINFO)
            return 'busy'
    try:
        props.clearProperty(CLOSE_PROP)
        props.clearProperty(CLOSED_PROP)
        props.setProperty(BEAT_PROP, str(time.time()))
    except Exception:
        pass
    try:
        root = skin.prepare()
        window = TVWindow(skin.XML_NAME, root, 'Default', '1080i',
                          tv_only=bool(tv_only))
        if close_busy:
            xbmc.executebuiltin('Dialog.Close(busydialog,true)', True)
            xbmc.executebuiltin(
                'Dialog.Close(busydialognocancel,true)', True)
        window.doModal()
        target = window.leave_target
        del window
        return target
    except Exception:
        try:
            props.clearProperty(BEAT_PROP)
        except Exception:
            pass
        xbmc.log('[TMDb Movies TV] open failed: ' + traceback.format_exc(),
                 xbmc.LOGERROR)
        try:
            xbmcgui.Dialog().notification(
                xbmcaddon.Addon('plugin.video.tmdbmovies').getAddonInfo('name'),
                'Could not open TV interface',
                xbmcgui.NOTIFICATION_ERROR, 4000)
        except Exception:
            pass
        return None
