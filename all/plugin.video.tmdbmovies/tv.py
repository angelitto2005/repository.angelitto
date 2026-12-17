import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

if __name__ == '__main__':
    import xbmc

    from resources.lib.tvui import open_window

    target = open_window(tv_only=False)
    if target == 'home':
        xbmc.executebuiltin('ActivateWindow(Home)')
