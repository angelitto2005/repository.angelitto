# -*- coding: utf-8 -*-
"""Subs.ro subtitle module - thin launcher.

All the code lives in resources/lib/subsro_service.py. Kodi runs this file as
the main script and Python never writes bytecode for the main script, while
imported modules do get __pycache__. With the thin launcher every search after
the first one loads the cached bytecode of subsro_service instead of parsing
and compiling the whole module again.
"""
import os
import sys

import xbmcaddon
import xbmcvfs

_addon = xbmcaddon.Addon()
_cwd = xbmcvfs.translatePath(_addon.getAddonInfo('path'))
_lib = os.path.join(_cwd, 'resources', 'lib')
if _lib not in sys.path:
    sys.path.insert(0, _lib)

import subsro_service  # noqa: E402,F401  (runs the addon dispatch at import)
