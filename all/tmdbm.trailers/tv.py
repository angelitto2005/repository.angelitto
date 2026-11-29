import os
import sys

_ROOT = os.path.dirname(os.path.abspath(__file__))
_LIB = os.path.join(_ROOT, 'resources', 'lib')
for path in (_LIB, _ROOT):
    if path not in sys.path:
        sys.path.insert(0, path)

if __name__ == '__main__':
    import xbmc

    import router
    from tvui import open_window

    target = open_window()
    if target == 'home':
        xbmc.executebuiltin('ActivateWindow(Home)')
    elif target == 'classic':
        xbmc.executebuiltin(
            'ActivateWindow(Videos,{})'.format(router.BASE_URL))