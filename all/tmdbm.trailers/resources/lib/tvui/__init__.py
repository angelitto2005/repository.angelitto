import traceback

import xbmc
import xbmcgui

import config


def open_window(tv_only=None, close_busy=False):
    try:
        from . import skin
        from .window import TVWindow

        if tv_only is None:
            tv_only = config.start_in_tv_enabled()
        window = TVWindow(skin.XML_NAME, skin.prepare(), 'Default', '1080i',
                          tv_only=bool(tv_only))
        if close_busy:
            # Kodi's directory busy dialog blocks opening another modal window,
            # so it has to be dismissed before doModal. The rail and first
            # screen were loaded above while it was still visible.
            xbmc.executebuiltin('Dialog.Close(busydialog,true)', True)
            xbmc.executebuiltin(
                'Dialog.Close(busydialognocancel,true)', True)
        window.doModal()
        target = window.leave_target
        del window
        return target
    except Exception:
        config.log('TV UI failed: ' + traceback.format_exc(), xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            config.ADDON.getAddonInfo('name'),
            config.T(32545) or 'Could not open TV interface',
            xbmcgui.NOTIFICATION_ERROR, 4000)
        return None