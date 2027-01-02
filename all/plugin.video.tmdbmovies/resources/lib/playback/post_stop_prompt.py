"""Dialogurile de dupa stop (binge + rating), aratate de service, nu de invocarea de play.

Invocarea de play este singura pe care Kodi o asteapta la finalul scriptului
("CPythonInvoker ... waiting on thread"). Un dialog lasat deschis acolo tinea
invocarea atita cit statea omul in el - si, la inchiderea Kodi cu dialogul pe
ecran, aparea si "script didn't stop in 5 seconds". De aceea invocarea nu mai
deschide niciun dialog: scrie o cerere (fisier JSON + o proprietate ca semnal)
si pleaca. Dialogul il arata service-ul, care traieste oricum cit ruleaza Kodi -
acelasi aranjament ca monitorul din Lucent, doar ca acolo playerul ruleaza chiar
in service, deci nu are nevoie de cerere.

Reguli:
  * un singur prompt o data (`post_stop_prompt_open` e luat inainte de dialog);
  * o cerere mai veche de MAX_AGE secunde e ignorata - daca service-ul a lipsit
    la stop, nu are rost sa sara un dialog peste 10 minute;
  * pe TV interface dialogul se deschide imediat (nu exista lista de plugin
    de reimprospatat); in interfata clasica promptul detine refreshul de lista
    (`prompt_owns_refresh`), deci dialogul se deschide primul, iar safety
    pass-ul din invocare face Container.Refresh dupa ce dialogul se inchide;
  * `binge_open` (citit de watched_provider ca garda de randare) e stins de aici
    la final, nu de invocare.
"""
import json
import os
import threading
import time

import xbmc
import xbmcgui

from resources.lib.core.config import ADDON, ADDON_DATA_DIR
from resources.lib.core.log_safe import clean as _log_clean

try:
    import xbmcvfs
except Exception:
    xbmcvfs = None

PROMPT_FILE = 'post_stop_prompt.json'
NUDGE_PROP = 'tmdbmovies.post_stop_prompt'       # invocarea -> service
OPEN_PROP = 'tmdbmovies.post_stop_prompt_open'   # un dialog e pe ecran (valoare = momentul)
REFRESH_PROP = 'tmdbmovies.stop_refresh_pending'  # safety pass-ul din invocare
BINGE_PROP = 'tmdbmovies.binge_open'             # garda citita de watched_provider

MAX_AGE = 30.0        # cerere mai veche = ignorata
REFRESH_WAIT = 8.0    # cit asteptam refreshul de lista inainte de dialog
OPEN_STALE = 300.0    # un "dialog deschis" mai vechi de atit e o proprietate ramasa
POLL_SECONDS = 0.25
PREP_WAIT_SECONDS = 12.0   # cat asteptam prep-ul episodului urmator inainte de scrape nou

_monitor = None
_running = {'flag': False}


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
    return os.path.join(ADDON_DATA_DIR, PROMPT_FILE)


def submit(binge=None, rating=None):
    """Scrie cererea pentru service. Apelat din invocarea de play, dupa stop."""
    if not binge and not rating:
        return False
    path = _path()
    try:
        payload = {'at': time.time(), 'binge': binge, 'rating': rating}
        temp = path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle)
        os.replace(temp, path)          # atomic: service-ul nu citeste un fisier pe jumatate
        xbmcgui.Window(10000).setProperty(NUDGE_PROP, str(payload['at']))
        _log('cerere scrisa (binge=%s rating=%s)' % (bool(binge), bool(rating)))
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
    """Porneste bucla de service. Idempotent."""
    global _monitor
    if _monitor is not None:
        return False
    try:
        _monitor = xbmc.Monitor()
        threading.Thread(target=_loop, daemon=True).start()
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
        try:
            _tick_stop()
        except Exception as error:
            _log('eroare pipeline in bucla: %s' % type(error).__name__)
        try:
            _tick_upnext()
        except Exception as error:
            _log('eroare upnext in bucla: %s' % type(error).__name__)
        try:
            _tick_next_ep()
        except Exception as error:
            _log('eroare next-ep in bucla: %s' % type(error).__name__)
        if _monitor.waitForAbort(POLL_SECONDS):
            break


def _tick():
    window = xbmcgui.Window(10000)
    if not window.getProperty(NUDGE_PROP):
        return
    # Signal cleared before reading (single consumer, no stuck flag).
    window.clearProperty(NUDGE_PROP)
    payload = _read_and_remove(_path())
    reason = None
    try:
        open_since = float(window.getProperty(OPEN_PROP) or 0)
    except Exception:
        open_since = 0.0
    if _running['flag'] or (open_since and time.time() - open_since < OPEN_STALE):
        reason = 'un dialog e deja pe ecran'
    elif not payload:
        reason = 'cerere lipsa'
    else:
        try:
            age = time.time() - float(payload.get('at') or 0)
        except Exception:
            age = MAX_AGE + 1
        if age > MAX_AGE:
            reason = 'cerere veche (%.0fs)' % age
        elif not (payload.get('binge') or payload.get('rating')):
            reason = 'cerere goala'
    if reason:
        _log('prompt sarit (%s)' % reason)
        # If the request dies here, clear the guard ourselves.
        try:
            window.clearProperty(BINGE_PROP)
        except Exception:
            pass
        return
    _running['flag'] = True
    try:
        window.setProperty(OPEN_PROP, str(time.time()))
    except Exception:
        pass
    threading.Thread(target=_run, args=(payload,), daemon=True).start()


def _run(payload):
    try:
        if payload.get('binge') and _run_binge(payload['binge']):
            return          # a ales episodul urmator: rating-ul nu se mai pune
        if payload.get('rating'):
            _run_rating(payload['rating'])
    except Exception as error:
        _log('prompt esuat: %s' % type(error).__name__)
    finally:
        _running['flag'] = False
        try:
            window = xbmcgui.Window(10000)
            window.clearProperty(OPEN_PROP)
            window.clearProperty(BINGE_PROP)
        except Exception:
            pass


def _wait_for_refresh():
    """Safety pass-ul din invocare isi face refreshul de lista primul.

    El isi ia singur bugetul POST_STOP de la stop. Cit timp `stop_refresh_pending`
    e sus, un dialog de-al nostru ar fi vazut ca modal si pass-ul ar amina
    refreshul - adica lista ar ramine veche dupa ce se inchide dialogul.
    """
    try:
        from resources.lib.tvui import alive as _tv_alive
        if _tv_alive():
            return
    except Exception:
        pass
    # Classic with a post-stop prompt: the dialog opens first and the safety
    # pass refreshes the list only after the dialog closes.
    try:
        if xbmcgui.Window(10000).getProperty('tmdbmovies.prompt_owns_refresh') == '1':
            return
    except Exception:
        pass
    deadline = time.time() + REFRESH_WAIT
    while time.time() < deadline:
        try:
            if not xbmcgui.Window(10000).getProperty(REFRESH_PROP):
                return
        except Exception:
            return
        if _monitor is None or _monitor.abortRequested():
            return
        xbmc.sleep(200)


def _run_binge(info):
    """Arata dialogul de episod urmator; True daca a pornit ceva."""
    n_info = info.get('n_info') or {}
    if not n_info:
        return False
    # Heavy imports paid once here (service warm-import usually has them).
    from resources.lib.playback.player import (AutoPlayWindow, _clear_next_prep,
                                               _show_modal_abortable, load_next_prep,
                                               start_prepared_playback)
    from resources.lib.core.utils import plugin_url

    _wait_for_refresh()
    # Never open over a re-initializing media window (capped 2s loop).
    for _ in range(20):
        try:
            if not xbmc.getCondVisibility('System.HasModalDialog') \
                    and not xbmc.getCondVisibility('Container.IsUpdating'):
                break
        except Exception:
            break
        if _monitor is None or _monitor.abortRequested():
            return False
        xbmc.sleep(100)

    window = AutoPlayWindow('autoplay_dialog.xml', ADDON.getAddonInfo('path'),
                            'Default', '1080i', n_info=n_info)
    _show_modal_abortable(window)
    result = window.action_result
    try:
        del window
    except Exception:
        pass
    _log('binge: buton %s' % result)
    if result not in (1, 2):
        # Not Now / timeout: the prepared next episode is no longer wanted.
        try:
            _clear_next_prep()
        except Exception:
            pass
        return False
    # Tell the safety pass an episode was chosen: it skips the list refresh.
    try:
        xbmcgui.Window(10000).setProperty('tmdbmovies.binge_choice',
                                          'play' if result == 1 else 'choose')
    except Exception:
        pass

    params = {
        'mode': 'sources', 'tmdb_id': info.get('tmdb_id'), 'type': 'tv',
        'season': str(n_info.get('season')), 'episode': str(n_info.get('episode')),
        'title': n_info.get('title'), 'tv_show_title': n_info.get('show_title'),
    }
    if result == 1:
        prev = info.get('prev') or {}
        params.update({
            'auto_play_next': 'true',
            'prev_quality': prev.get('quality', ''),
            'prev_group': prev.get('group', ''),
            'prev_is_sdr': 'true' if prev.get('is_sdr', True) else 'false',
            'prev_debrid': prev.get('debrid', ''),
            'prev_provider': prev.get('provider', ''),
            'prev_codec': prev.get('codec', ''),
            'prev_source': prev.get('source', ''),
            'prev_ctx': json.dumps(prev.get('ctx') or {}),
        })
    else:
        # Choose Source needs no_auto (autoplay would ignore the pick).
        params['no_auto'] = '1'
    url = plugin_url(params)
    _prep = None
    if result == 1:
        try:
            _prep = load_next_prep(info.get('tmdb_id'), n_info.get('season'), n_info.get('episode'))
        except Exception:
            _prep = None
        if not _prep:
            # Skip Outro jumps to the end of the episode: the prep started at
            # 80% in the service may still be finishing. Wait a little before
            # falling back to a fresh scrape (which shows the buffering spinner).
            _prep_end = time.time() + PREP_WAIT_SECONDS
            while time.time() < _prep_end:
                if _monitor is None or _monitor.abortRequested():
                    break
                try:
                    _prep = load_next_prep(info.get('tmdb_id'), n_info.get('season'), n_info.get('episode'))
                except Exception:
                    _prep = None
                if _prep:
                    break
                xbmc.sleep(300)
    else:
        # Choose Source: drop the autoplay prep, the user picks by hand.
        try:
            _clear_next_prep()
        except Exception:
            pass
    try:
        if xbmc.Player().isPlaying():
            xbmc.Player().stop()
            xbmc.sleep(500)
    except Exception:
        pass
    if _prep and start_prepared_playback(_prep, fallback_url=url):
        _log('binge: pornesc S%sE%s (pregatit din timp, %s, prepared=%s)'
             % (params['season'], params['episode'], _prep.get('kind') or 'source',
                _prep.get('prepared')))
        return True
    xbmc.executebuiltin('RunPlugin(%s)' % url)
    _log('binge: pornesc S%sE%s' % (params['season'], params['episode']))
    return True


def _run_rating(info):
    from resources.lib.api import tmdb_api

    _wait_for_refresh()
    tmdb_api.prompt_postwatch_rating(
        info.get('tmdb_id'), info.get('content_type'),
        info.get('season'), info.get('episode'), info.get('title') or '')


# ── Post-stop pipeline (mark, safety refresh, library update) ──────────────
# Kodi's reusable Python invoker (reuselanguageinvoker=true) runs every plugin
# call on ONE interpreter thread and waits at script end for EVERY Python
# thread of that interpreter (daemon or not, no timeout). When the post-stop
# work ran inside the play invocation, the invoker stayed busy for seconds
# (tens of seconds when Trakt was slow) and the directory re-list that Kodi
# does when the media window comes back after stop queued behind it: blank
# window, BusyDialog, and a Back press cancelled the listing
# ("CGUIMediaWindow::GetDirectory(...) failed" -> Kodi fell back to the empty
# root = black page). So the play invocation writes the stop state as JSON and
# returns; this loop (service, own interpreter) runs player.run_post_stop().

STOP_FILE = 'post_stop.json'
STOP_NUDGE_PROP = 'tmdbmovies.post_stop'   # play invocation -> service
STOP_MAX_AGE = 120.0                       # older request: service was away, ignore

# Fields of the player object read by player.run_post_stop().
_STOP_PI_FIELDS = (
    'tmdb_id', 'content_type', 'season', 'episode', 'title', 'year',
    'watched_marked', 'should_prompt_rating', 'next_ep_info',
    'prev_quality', 'prev_group', 'prev_is_sdr', 'prev_debrid',
    'prev_provider', 'prev_codec', 'prev_source', 'prev_ctx',
)

_stop_pending = []
_stop_lock = threading.Lock()
_stop_runner_on = {'flag': False}


def _stop_path():
    try:
        if xbmcvfs and not xbmcvfs.exists(ADDON_DATA_DIR):
            xbmcvfs.mkdirs(ADDON_DATA_DIR)
    except Exception:
        pass
    return os.path.join(ADDON_DATA_DIR, STOP_FILE)


def build_stop_payload(player_instance, stopped_at=0.0, progress=0.0, position=0.0,
                       total=0.0, watched_duration=0.0):
    """Snapshot of everything the post-stop code needs from the play invocation."""
    pi = {}
    for field in _STOP_PI_FIELDS:
        try:
            pi[field] = getattr(player_instance, field)
        except Exception:
            pi[field] = None
    pi['watched_marked'] = bool(pi.get('watched_marked'))
    pi['should_prompt_rating'] = bool(pi.get('should_prompt_rating'))
    if not pi.get('next_ep_info'):
        # The ghost scrape runs in the service and publishes the next episode
        # info through a window property (the play invocation's player object
        # never sees it).
        try:
            raw = xbmcgui.Window(10000).getProperty('tmdbmovies.next_ep_info') or ''
            if raw:
                info = json.loads(raw)
                if isinstance(info, dict) and info:
                    pi['next_ep_info'] = info
        except Exception:
            pass
    return {
        'at': time.time(),
        'stopped_at': float(stopped_at or 0.0),
        'last_known_progress': float(progress or 0.0),
        'last_known_position': float(position or 0.0),
        'last_known_total': float(total or 0.0),
        'watched_duration': float(watched_duration or 0.0),
        'pi': pi,
    }


def submit_stop(payload):
    """Write the request for the service. Called from the play invocation at stop."""
    if not payload:
        return False
    path = _stop_path()
    try:
        temp = path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, default=str)
        os.replace(temp, path)          # atomic: service never reads half a file
        xbmcgui.Window(10000).setProperty(STOP_NUDGE_PROP,
                                          str(payload.get('at') or time.time()))
        return True
    except Exception as error:
        _log('cerere pipeline esuata: %s' % type(error).__name__)
        try:
            os.remove(path)
        except Exception:
            pass
        return False


def _read_and_remove_stop(path):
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


def _tick_stop():
    window = xbmcgui.Window(10000)
    if not window.getProperty(STOP_NUDGE_PROP):
        return
    # Signal cleared before reading (single consumer, no stuck flag).
    window.clearProperty(STOP_NUDGE_PROP)
    payload = _read_and_remove_stop(_stop_path())
    if not payload:
        _log('pipeline: cerere lipsa')
        return
    try:
        age = time.time() - float(payload.get('at') or 0)
    except Exception:
        age = STOP_MAX_AGE + 1
    if age > STOP_MAX_AGE:
        _log('pipeline: cerere veche (%.0fs) - ignorata' % age)
        return
    with _stop_lock:
        _stop_pending.append(payload)
    if not _stop_runner_on['flag']:
        _stop_runner_on['flag'] = True
        threading.Thread(target=_stop_runner, daemon=True,
                         name='tmdbmovies-post-stop').start()


def _stop_runner():
    while True:
        with _stop_lock:
            payload = _stop_pending.pop(0) if _stop_pending else None
            if payload is None:
                _stop_runner_on['flag'] = False
                return
        _run_stop(payload)


def _run_stop(payload):
    pi = payload.get('pi') or {}
    _log('pipeline pornit (tmdb_id=%s, tip=%s, progres=%.1f%%)' % (
        pi.get('tmdb_id'), pi.get('content_type'),
        float(payload.get('last_known_progress') or 0.0)))
    try:
        from resources.lib.playback.player import run_post_stop
        run_post_stop(payload)
    except Exception as error:
        _log('pipeline esuat: %s: %s' % (type(error).__name__, error))


# ── Up Next background jobs (prebuild + visible refresh) ───────────────────
# After a watched mark/unmark the list cache is rebuilt in the background and
# a watcher refreshes the Up Next container when it becomes visible again
# (Kodi restores the container from memory on Back, without re-calling the
# plugin). Both used to be threads of the mark invocation - and Kodi waits at
# the end of a plugin invocation for EVERY thread of its interpreter, so the
# mark invocation stayed alive for the whole prebuild plus up to 45 s of
# watching, blocking the reusable invoker and queueing every following listing
# behind it. They now run here, in the service.

UPNEXT_NUDGE_PROP = 'tmdbmovies.upnext_jobs'   # invocation -> service
_upnext_pending = []
_upnext_lock = threading.Lock()
_upnext_runner_on = {'flag': False}
_upnext_watch_on = {'flag': False}


def submit_upnext_job(min_ts=0.0, watch=True):
    """Ask the service to rebuild Up Next (and optionally watch for its list)."""
    try:
        payload = json.dumps({'min_ts': float(min_ts or 0.0), 'watch': bool(watch)})
        xbmcgui.Window(10000).setProperty(UPNEXT_NUDGE_PROP, payload)
        return True
    except Exception:
        return False


def _tick_upnext():
    window = xbmcgui.Window(10000)
    raw = window.getProperty(UPNEXT_NUDGE_PROP)
    if not raw:
        return
    # Signal cleared before reading (single consumer, no stuck flag).
    window.clearProperty(UPNEXT_NUDGE_PROP)
    try:
        job = json.loads(raw)
    except Exception:
        job = {}
    try:
        min_ts = float(job.get('min_ts') or 0.0)
    except Exception:
        min_ts = 0.0
    watch = bool(job.get('watch', True))
    with _upnext_lock:
        _upnext_pending.append((min_ts, watch))
    if not _upnext_runner_on['flag']:
        _upnext_runner_on['flag'] = True
        threading.Thread(target=_upnext_runner, daemon=True,
                         name='tmdbmovies-upnext-job').start()


def _upnext_runner():
    while True:
        with _upnext_lock:
            job = _upnext_pending.pop(0) if _upnext_pending else None
            if job is None:
                _upnext_runner_on['flag'] = False
                return
        min_ts, watch = job
        try:
            from resources.lib.core.list_render import _prebuild_both_variants
            _prebuild_both_variants(min_ts)
        except Exception as error:
            _log('upnext prebuild esuat: %s' % type(error).__name__)
        if watch and not _upnext_watch_on['flag']:
            _upnext_watch_on['flag'] = True
            threading.Thread(target=_upnext_watch, daemon=True,
                             name='tmdbmovies-upnext-watch').start()


def _upnext_watch():
    try:
        from resources.lib.providers.watched_provider import _watch_upnext_visible
        _watch_upnext_visible()
    except Exception as error:
        _log('upnext watch esuat: %s' % type(error).__name__)
    finally:
        _upnext_watch_on['flag'] = False


# ── Next-episode jobs (ghost scrape + prep + season warm) ──────────────────
# At 80% of an episode the play invocation asks the service to (1) find the
# next episode and scrape its sources in the background and (2) prepare the
# next source (VFS plan built with activate=False) so the post-stop binge
# prompt can start it at once. Running here keeps the play invocation free of
# long-lived threads (Kodi waits for all of them at script end) and lets the
# prep finish after the player stopped - Skip Outro jumps straight to the end
# of the episode, so there is no time left after 90%.

_NEXT_EP_PROPS = {
    'scrape': 'tmdbmovies.next_ep_scrape',
    'prep': 'tmdbmovies.next_ep_prep',
    'season': 'tmdbmovies.next_ep_season',
}


def submit_next_episode_job(kind, payload):
    """Write a next-episode job request for the service."""
    prop = _NEXT_EP_PROPS.get(kind)
    if not prop or not payload:
        return False
    try:
        xbmcgui.Window(10000).setProperty(prop, json.dumps(payload, default=str))
        return True
    except Exception:
        return False


def _tick_next_ep():
    window = xbmcgui.Window(10000)
    for kind, prop in _NEXT_EP_PROPS.items():
        raw = window.getProperty(prop)
        if not raw:
            continue
        # Signal cleared before reading (single consumer, no stuck flag).
        window.clearProperty(prop)
        try:
            payload = json.loads(raw)
        except Exception:
            continue
        threading.Thread(target=_run_next_ep_job, args=(kind, payload), daemon=True,
                         name='tmdbmovies-next-ep-%s' % kind).start()


def _run_next_ep_job(kind, payload):
    try:
        from resources.lib.playback import player as _pl
        stub = _pl.make_next_episode_stub(payload)
        if kind == 'scrape':
            _pl._silent_scrape_next_episode(stub)
        elif kind == 'prep':
            _pl._preprepare_next_episode(stub)
        elif kind == 'season':
            _pl._warmup_next_season(stub)
    except Exception as error:
        _log('next-ep %s esuat: %s: %s' % (kind, type(error).__name__, error))
