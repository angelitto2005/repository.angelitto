"""Sub menus that use the TV interface panel instead of Kodi's plain select.

The provider menus opened from the context menu (My Trakt, My TMDb, My Plays,
...) used ``Dialog().contextmenu``. They now share the rounded panel of the TV
interface so the addon looks the same everywhere.
"""
import xbmc
import xbmcgui


def show(options, heading=''):
    """Return the chosen index, or -1 when the menu is dismissed."""
    options = list(options or [])
    if not options:
        return -1
    try:
        from resources.lib.tvui.menu import show as pretty
        return pretty(options, heading)
    except Exception:
        xbmc.log('[TMDb Movies] menu fallback: ' + heading, xbmc.LOGWARNING)
        return xbmcgui.Dialog().select(heading or 'Options', options)
