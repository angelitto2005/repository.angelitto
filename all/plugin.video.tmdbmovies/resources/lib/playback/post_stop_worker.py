"""Post-stop pipeline, executed by the service instead of the play invocation.

Why it lives here
-----------------
Kodi's reusable Python invoker (``reuselanguageinvoker=true`` in addon.xml)
runs every plugin invocation on ONE interpreter thread. At the end of a script
``CPythonInvoker::execute`` waits for EVERY Python thread of that interpreter
(daemon or not, no timeout). When the post-stop work (mark chain, safety-pass
refresh, library update, widget refresh) ran inside the play invocation, the
invoker stayed busy for seconds - tens of seconds when Trakt was slow - and the
next plugin call, the directory re-list that Kodi does when the media window
comes back after stop, queued behind it: blank window, BusyDialog, and a Back
press cancelled the listing (``CGUIMediaWindow::GetDirectory(...) failed`` ->
Kodi fell back to the empty root = black page).

So the play invocation now only writes the stop state as JSON and returns; the
service (its own interpreter, alive as long as Kodi runs) runs the pipeline.
Same arrangement as post_stop_prompt.py for the binge/rating dialogs.
"""
import json
import os
import threading
import time

import xbmc
import xbmcgui

from resources.lib.core.config import ADDON_DATA_DIR
from resources.lib.core.log_safe import clean as _log_clean

try:
    import xbmcvfs
except Exception:
    xbmcvfs = None

POST_STOP_FILE = 'post_stop.json'
NUDGE_PROP = 'tmdbmovies.post_stop'      # play invocation -> service
MAX_AGE = 120.0                          # older request: ignore (service was away)
POLL_SECONDS = 0.2

_monitor = None
_pending = []
_pending_lock = threading.Lock()
_runner_on = {'flag': False}

# Fields of the player object read by player.run_post_stop().
_PI_FIELDS = (
    'tmdb_id', 'content_type', 'season', 'episode', 'title', 'year',
    'watched_marked', 'should_prompt_rating', 'next_ep_info',
    'prev_quality', 'prev_group', 'prev_is_sdr', 'prev_debrid',
    'prev_provider', 'prev_codec', 'prev_source', 'prev_ctx',
)


def _log(message):
    try:
        xbmc.log('[TMDb Movies] [POST-STOP] %s' % _log_clean(str(message)), xbmc.LOGINFO)
    except Exception:
        pass


def _path():
    try:
        if xbmcvfs and not xbmcvfs.exists(ADDON_DATA_DIR):
            xbmcvfs.mkdirs(ADDON_DATA_DIR)
    except Exception:
        pass
    return os.path.join(ADDON_DATA_DIR, POST_STOP_FILE)


def build_payload(player_instance, stopped_at=0.0, progress=0.0, position=0.0,
                  total=0.0, watched_duration=0.0):
    """Snapshot of everything the post-stop code needs from the play invocation."""
    pi = {}
    for field in _PI_FIELDS:
        try:
            pi[field] = getattr(player_instance, field)
        except Exception:
            pi[field] = None
    pi['watched_marked'] = bool(pi.get('watched_marked'))
    pi['should_prompt_rating'] = bool(pi.get('should_prompt_rating'))
    return {
        'at': time.time(),
        'stopped_at': float(stopped_at or 0.0),
        'last_known_progress': float(progress or 0.0),
        'last_known_position': float(position or 0.0),
        'last_known_total': float(total or 0.0),
        'watched_duration': float(watched_duration or 0.0),
        'pi': pi,
    }


def submit(payload):
    """Write the request for the service. Called from the play invocation at stop."""
    if not payload:
        return False
    path = _path()
    try:
        temp = path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, default=str)
        os.replace(temp, path)          # atomic: service never reads half a file
        xbmcgui.Window(10000).setProperty(NUDGE_PROP, str(payload.get('at') or time.time()))
        return True
    except Exception as error:
        _log('cerere esuata: %s' % type(error).__name__)
        try:
            os.remove(path)
        except Exception:
            pass
        return False


def _read_and_remove(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except Exception:
        return None
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


def start():
    """Starts the service loop. Idempotent."""
    global _monitor
    if _monitor is not None:
        return False
    try:
        _monitor = xbmc.Monitor()
        threading.Thread(target=_loop, daemon=True, name='tmdbmovies-post-stop-loop').start()
        _log('bucla pornita in service')
        return True
    except Exception as error:
        _log('bucla nu a pornit: %s' % type(error).__name__)
        return False


def _loop():
    while not _monitor.abortRequested():
        try:
            _tick()
        except Exception as error:
            _log('eroare in bucla: %s' % type(error).__name__)
        if _monitor.waitForAbort(POLL_SECONDS):
            break


def _tick():
    window = xbmcgui.Window(10000)
    if not window.getProperty(NUDGE_PROP):
        return
    # Signal cleared before reading (single consumer, no stuck flag).
    window.clearProperty(NUDGE_PROP)
    payload = _read_and_remove(_path())
    if not payload:
        _log('cerere lipsa')
        return
    try:
        age = time.time() - float(payload.get('at') or 0)
    except Exception:
        age = MAX_AGE + 1
    if age > MAX_AGE:
        _log('cerere veche (%.0fs) - ignorata' % age)
        return
    with _pending_lock:
        _pending.append(payload)
    if not _runner_on['flag']:
        _runner_on['flag'] = True
        threading.Thread(target=_runner, daemon=True,
                         name='tmdbmovies-post-stop').start()


def _runner():
    while True:
        with _pending_lock:
            payload = _pending.pop(0) if _pending else None
            if payload is None:
                _runner_on['flag'] = False
                return
        _run(payload)


def _run(payload):
    pi = payload.get('pi') or {}
    _log('pipeline pornit (tmdb_id=%s, tip=%s, progres=%.1f%%)' % (
        pi.get('tmdb_id'), pi.get('content_type'),
        float(payload.get('last_known_progress') or 0.0)))
    try:
        from resources.lib.playback.player import run_post_stop
        run_post_stop(payload)
    except Exception as error:
        _log('pipeline esuat: %s: %s' % (type(error).__name__, error))
