import os
import re
import sys
import threading
import time

import xbmc
import xbmcgui

_ADDON_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_LIB_PATH = os.path.join(_ADDON_ROOT, 'resources', 'lib')
if _ADDON_ROOT not in sys.path:
    sys.path.insert(0, _ADDON_ROOT)
if _LIB_PATH not in sys.path:
    sys.path.insert(0, _LIB_PATH)

import config

_HEADING = '[B][COLOR FF00CED1]TMDbM [COLOR FFF70D1A]Trailers[/COLOR][/B]'
_UP_NEXT_SECONDS = 15
_UP_NEXT_DURATION = 15000
_POLL_SECONDS = 0.5
_POLL_SECONDS_NEAR_END = 0.25
_PREFETCH_DONE = [False]


def _warm_tv_skin():
    def worker():
        if xbmc.Monitor().waitForAbort(1):
            return
        try:
            from tvui import skin
            skin.prepare()
            xbmc.executebuiltin(
                'RunPlugin(plugin://{}/?mode=warm_tv)'.format(config.ADDON_ID))
            config.log('TV plugin warmed', always=True)
        except Exception as exc:
            config.log('TV warm failed: {}'.format(exc), always=True)

    threading.Thread(target=worker, name='tmdbm-tv-skin',
                     daemon=True).start()


def notify(message, image='', time_ms=_UP_NEXT_DURATION):
    try:
        xbmcgui.Dialog().notification(_HEADING, message,
                                      image or config.addon_icon(), time_ms,
                                      sound=False)
    except Exception as exc:
        config.log('notification failed: {}'.format(exc))


_LAST_MEDIA = {'total': 0.0}


def _remaining_seconds(player):
    """Seconds left of the clip, or None when there is nothing to ask.

    The player is never queried while nothing plays: Kodi answers with an
    exception and logs it even when the caller catches it, which is what left
    "EXCEPTION: Kodi is not playing any media file" in the log at every stop."""
    try:
        if not player.isPlaying():
            return None
        total = float(player.getTotalTime())
        elapsed = float(player.getTime())
        if total > 0:
            _LAST_MEDIA['total'] = total
        if total > elapsed >= 0:
            return total - elapsed
    except Exception:
        pass
    try:
        value = xbmc.getInfoLabel('Player.TimeRemaining').strip().lstrip('-')
        parts = [int(part) for part in value.split(':')]
        if parts and all(part >= 0 for part in parts):
            seconds = 0
            for part in parts:
                seconds = seconds * 60 + part
            return float(seconds)
    except Exception:
        pass
    return None


def _kodi_busy():
    """Kodi's own busy dialog is open (plugin resolve, directory load).

    Kodi aborts the whole application when a second busy dialog is shown
    while one is running ("Logic error due to two concurrent busydialogs").
    Starting the native playlist or advancing the queue from the service
    while a PlayMedia resolve still shows its dialog is exactly that race -
    it only needs a slow device (Android) to lose it. Wait for the dialog
    to close instead; the pending queue stays intact for the next poll.
    """
    try:
        return bool(
            xbmc.getCondVisibility('Window.IsActive(busydialognocancel)') or
            xbmc.getCondVisibility('Window.IsActive(busydialog)'))
    except Exception:
        return False


def _own_playback():
    try:
        path = xbmc.getInfoLabel('Player.Filenameandpath') or ''
        # Resolved clips play from the local /mpd/<id>.mpd manifest (or the
        # live .m3u8 under special://temp/yt_); only some builds keep the
        # plugin URL in the label.
        return ('tmdbm.trailers' in path or
                '/mpd/' in path or
                'special://temp/yt_' in path)
    except Exception:
        return False


_VIDEO_ID_RE = re.compile(r'/mpd/([A-Za-z0-9_-]{6,})\.mpd')
_LIVE_ID_RE = re.compile(r'special://temp/yt_([A-Za-z0-9_-]+)\.')
_WATCH = {'id': '', 'pct': 0, 'last': 0.0}


def _playing_path():
    """Path of the playing item, read without asking the player object.

    xbmc.Player.getPlayingFile() raises once Kodi closed the player, and Kodi
    logs that raise as "EXCEPTION: Kodi is not playing any file" even when the
    caller catches it (the end-of-file callback runs after the player closed).
    The info label is empty at the same moment and never raises."""
    try:
        return xbmc.getInfoLabel('Player.Filenameandpath') or ''
    except Exception:
        return ''


def _playing_video_id(path):
    path = str(path or '')
    match = _VIDEO_ID_RE.search(path) or _LIVE_ID_RE.search(path)
    return match.group(1) if match else ''


def _flush_watch():
    vid = _WATCH['id']
    pct = _WATCH['pct']
    _WATCH.update(id='', pct=0, last=0.0)
    if not vid or not pct:
        return
    try:
        import store
        store.mark_watched(vid, pct)
    except Exception as exc:
        config.log('watch progress save failed: {}'.format(exc))


def _track_watch(player):
    """Remember how far the current clip was played, for Hide watched. The
    file is written at most every 20 seconds; the last sample covers a stop
    in between."""
    path = _playing_path()
    vid = _playing_video_id(path)
    if not vid:
        if _WATCH['id']:
            _flush_watch()
        return
    if vid != _WATCH['id']:
        _flush_watch()
        _WATCH['id'] = vid
    try:
        total = float(player.getTotalTime())
        elapsed = float(player.getTime())
    except Exception:
        return
    if total <= 0:
        return
    pct = int(100 * max(0.0, min(elapsed, total)) / total)
    if pct > _WATCH['pct']:
        _WATCH['pct'] = pct
    now = time.time()
    if _WATCH['pct'] and now - _WATCH['last'] >= 20:
        _WATCH['last'] = now
        try:
            import store
            store.mark_watched(vid, _WATCH['pct'])
        except Exception:
            pass


def _watch_finish(observer):
    vid = _playing_video_id(_playing_path()) or _WATCH['id']
    if vid:
        try:
            import store
            store.mark_watched(vid, 100)
        except Exception:
            pass
    _WATCH.update(id='', pct=0, last=0.0)


def _set_mute(mute):
    try:
        xbmc.executeJSONRPC(
            '{"jsonrpc":"2.0","method":"Application.SetMute",'
            '"params":{"mute":%s},"id":1}' % ('true' if mute else 'false'))
        return True
    except Exception:
        return False


def _sponsor_start(player):
    try:
        import sponsorblock
        if not sponsorblock.enabled():
            return
        path = _playing_path()
    except Exception:
        return
    vid = _playing_video_id(path)
    if not vid:
        return
    threading.Thread(target=_sponsor_watch, args=(player, vid, path),
                     name='tmdbm-sponsorblock', daemon=True).start()


def _sponsor_watch(player, video_id, path):
    try:
        import sponsorblock
        segments = sponsorblock.fetch(video_id)
        if not segments:
            return
        action = sponsorblock.action()
    except Exception as exc:
        config.log('SponsorBlock start failed: {}'.format(exc))
        return
    config.log('SponsorBlock: {} segment(s), action {}'.format(
        len(segments), action), always=True)
    was_muted = xbmc.getCondVisibility('Player.Muted')
    muted = False
    segments = list(segments)
    try:
        while segments or muted:
            try:
                if not player.isPlaying() or _playing_path() != path:
                    break
                now = float(player.getTime())
            except Exception:
                break
            if action == 'mute':
                inside = next((seg for seg in segments
                               if seg[0] <= now < seg[1]), None)
                if inside and not muted:
                    muted = _set_mute(True)
                elif not inside and muted:
                    if not was_muted:
                        _set_mute(False)
                    muted = False
            else:
                for seg in segments:
                    if seg[0] <= now < seg[1]:
                        segments.remove(seg)
                        try:
                            player.seekTime(seg[1] + 0.2)
                        except Exception:
                            pass
                        config.log('SponsorBlock: skipped {:.1f}s'.format(
                            seg[1] - seg[0]), always=True)
                        break
            xbmc.sleep(500)
    finally:
        if muted and not was_muted:
            _set_mute(False)


def _show_up_next(player, shown):
    from music import queue
    tracks = queue.active_tracks()
    if len(tracks) < 2:
        return shown, None
    if not _own_playback():
        return shown, None
    try:
        if not player.isPlaying():
            return shown, None
    except Exception:
        return shown, None
    index = queue.position()
    mode = _repeat_mode()
    if mode == 'one' and 0 <= index < len(tracks):
        upcoming = tracks[index]
    else:
        upcoming = queue.next_after(index)
        if not upcoming and tracks and mode == 'all':
            upcoming = tracks[0]
    if not upcoming:
        return shown, None
    key = '{}:{}'.format(index, upcoming.get('video_id'))
    if key == shown:
        return shown, None
    remaining = _remaining_seconds(player)
    if remaining is None or remaining <= 0 or remaining > _UP_NEXT_SECONDS:
        return shown, remaining
    import lists
    message = '[B][COLOR FF00CED1]{}[/COLOR][/B]: [COLOR yellow][B]{}[/B][/COLOR]'.format(
        config.T(32161), lists.clean_title(upcoming.get('title'))
        or upcoming.get('video_id') or '')
    notify(message, upcoming.get('image') or '')
    config.log('UP Next announced at {:.1f}s remaining: {}'.format(
        remaining, upcoming.get('video_id')))
    return key, remaining


def _refill_music_queue(player, position=None):
    try:
        _refill_tail(player, position)
    except Exception as exc:
        config.log('music tail refill check failed: {}'.format(exc))


_REFILL = {'busy': False}
_REFILL_WINDOW = _UP_NEXT_SECONDS + 5


def _refill_tail(player, position=None):
    from music import queue
    state = queue.active()
    tracks = state.get('tracks') or []
    if state.get('mode') != 'active':
        return
    if (state.get('kind') or 'music') != 'music':
        return
    if len(tracks) < 2 or _repeat_mode():
        return
    if not _own_playback():
        return
    try:
        if not player.isPlaying():
            return
    except Exception:
        return
    try:
        pos = int(queue.position() if position is None else position)
    except (TypeError, ValueError):
        return
    if pos < 0 or pos != len(tracks) - 1:
        return
    remaining = _remaining_seconds(player)
    if remaining is None or remaining <= 0 or remaining > _REFILL_WINDOW:
        return
    if _REFILL['busy']:
        return
    _REFILL['busy'] = True
    anchor = (tracks[-1] or {}).get('video_id')
    thread = threading.Thread(target=_refill_tail_bg,
                              args=(state.get('started'), anchor, pos))
    thread.daemon = True
    thread.start()


def _refill_tail_bg(started, anchor, pos):
    try:
        from music import queue
        fresh = queue.refetch_remaining('music')
        if not fresh:
            return
        state = queue.active()
        tracks = state.get('tracks') or []
        try:
            current = int(state.get('pos') or 0)
        except (TypeError, ValueError):
            current = -1
        if (state.get('mode') != 'active' or state.get('started') != started
                or current != pos or not tracks
                or tracks[-1].get('video_id') != anchor):
            return
        added = queue.append_remaining(fresh, started)
        if not added:
            return
        if _native_active():
            import lists
            playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
            for track in added:
                playlist.add(lists.queue_play_url(track),
                             lists.playlist_item(track))
        config.log('Music tail extended with {} tracks'.format(len(added)))
    except Exception as exc:
        config.log('music tail refill failed: {}'.format(exc))
    finally:
        _REFILL['busy'] = False


_SHARED_PROXY = {'done': False}


def _start_shared_proxy():
    """Publish the playback proxy from here, not from each plugin call.

    A plugin invocation cannot end while a thread of its interpreter is alive
    (Kodi waits on it in a 100 ms loop), and the proxy lives for the whole
    clip. Started here it belongs to the service, which lasts the session, so
    the plugin invocation finishes right after it resolved the stream.
    """
    if _SHARED_PROXY['done']:
        return
    _SHARED_PROXY['done'] = True
    try:
        import player as _player_module
        port = _player_module.start_shared_proxy()
        config.log('shared proxy on port {} (playback invocations can end '
                   'while it serves)'.format(port), always=True)
    except Exception as exc:
        config.log('shared proxy failed to start: {}'.format(exc))


def _bg_refresh_ok(folder_hint=''):
    """May this worker repaint the list? Same guard as router._bg_refresh_ok.

    The refresh is queued on the UI thread, so a blind one can land on a Stop
    that just closed the media window or on a Back that is already navigating -
    the crash seen on the Android box. Only repaint while the synced list is on
    screen and nothing is playing; the rows are in the store either way.
    """
    try:
        if xbmc.Player().isPlayingVideo():
            return False
    except Exception:
        pass
    try:
        if xbmc.getCondVisibility('System.HasModalDialog'):
            return False
    except Exception:
        pass
    if folder_hint:
        try:
            folder = xbmc.getInfoLabel('Container.FolderPath') or ''
            if folder_hint not in folder:
                config.log('sync refresh skipped (other list)')
                return False
        except Exception:
            return False
    return True


def _sync_library_bg():
    try:
        from account import youtube_sync
        summary = youtube_sync.sync_library()
    except Exception as exc:
        try:
            import guard
            if guard.is_abort(exc):
                return
        except Exception:
            pass
        notify(config.T(32174).format(str(exc)[:120]))
        return
    try:
        # The sync was cut by an exit: do not pop a notification or repaint
        # the list while Kodi is going away.
        import guard as _guard
        _guard.check()
    except Exception:
        return
    notify(config.T(32191).format(
        summary.get('channels', 0), summary.get('videos', 0)),
        time_ms=6000)
    if _bg_refresh_ok('my_youtube'):
        xbmc.executebuiltin('Container.Refresh')


def _sync_after_connect():
    thread = threading.Thread(target=_sync_library_bg, daemon=True)
    thread.start()


def _remote_library_empty():
    """True when the account mirror holds nothing at all. After a cache
    clear the sync stamp can say 'synced recently' while every folder is
    empty, so the stamp alone must not block the refresh."""
    try:
        import store
        return not (store.get_library('subscription_feed')
                    or store.get_library('subscribed_channels')
                    or store.get_library('saved_playlists'))
    except Exception:
        return False


def _maybe_periodic_sync(syncing, force=False):
    if syncing['busy']:
        return
    try:
        import time
        import store
        from account import youtube_sync
        if not youtube_sync.status().get('connected'):
            return
        try:
            last = int(store.get_state('last_yt_sync').get('ts') or 0)
        except (TypeError, ValueError):
            last = 0
        age = time.time() - last
        empty = _remote_library_empty()
        if not force and age < 24 * 3600 and not empty:
            config.log('periodic sync: last run {:.1f}h ago (next in '
                       '{:.1f}h)'.format(age / 3600.0,
                                         (24 * 3600 - age) / 3600.0))
            return
        if force and age < 1800 and not empty:
            config.log('update sync: already synced {:.1f}h ago'.format(
                age / 3600.0))
            return
        config.log('update sync: refreshing the account now' if force
                   else 'periodic sync: mirror empty, refreshing now')
        syncing['busy'] = True
        thread = threading.Thread(target=_periodic_sync_bg, args=(syncing,),
                                  daemon=True)
        thread.start()
    except Exception as exc:
        config.log('periodic sync start failed: {}'.format(exc))


def _periodic_sync_bg(syncing):
    try:
        from account import youtube_sync
        summary = youtube_sync.sync_library()
    except Exception as exc:
        syncing['busy'] = False
        try:
            import guard
            if guard.is_abort(exc):
                return
        except Exception:
            pass
        config.log('periodic sync failed: {}'.format(str(exc)[:120]))
        return
    syncing['busy'] = False
    config.log('periodic sync done: {0} channels, {1} videos'.format(
        summary.get('channels', 0), summary.get('videos', 0)))
    try:
        import guard as _guard
        _guard.check()
    except Exception:
        return
    if _bg_refresh_ok('my_youtube'):
        xbmc.executebuiltin('Container.Refresh')


def queue_active():
    try:
        from music import queue
        return queue.is_active()
    except Exception:
        return False


_last_recover = [0.0]


def _error_stop(observer=None):
    """An error dialog is the only reliable sign of a failed open here: the
    player is already closed at this point, so asking it for the duration would
    only raise (and Kodi logs that raise even when it is caught)."""
    try:
        return bool(xbmc.getCondVisibility('Window.IsActive(okdialog)'))
    except Exception:
        return False


_START_TOLERANCE = 2.0  # seconds: StartOffset already applied, do not seek again


def _start_at(player):
    """Seek to the start time the plugin asked for.

    Kodi ignores StartOffset on the item a plugin resolves when the item it
    was asked to play carried none (a favourite, Player.Open), so the plugin
    leaves the time in a window property and this seeks once it plays.
    """
    import json
    window = xbmcgui.Window(10000)
    raw = window.getProperty('tmdbm.start_at')
    if not raw:
        return
    try:
        wanted = json.loads(raw)
    except ValueError:
        window.clearProperty('tmdbm.start_at')
        return
    video_id = str(wanted.get('v') or '')
    try:
        seconds = float(wanted.get('t') or 0)
        stamp = float(wanted.get('ts') or 0)
    except (TypeError, ValueError):
        stamp = 0
        seconds = 0
    if seconds <= 0:
        return
    if stamp and time.time() - stamp > 120:
        # Waited too long for its video: a later replay must not seek to it.
        window.clearProperty('tmdbm.start_at')
        return
    try:
        path = player.getPlayingFile()
    except RuntimeError:
        return  # playback already ended
    if video_id and video_id not in path:
        return  # another item started first: keep it for the requested one
    window.clearProperty('tmdbm.start_at')
    try:
        if abs(player.getTime() - seconds) > _START_TOLERANCE:
            player.seekTime(seconds)
    except RuntimeError:
        pass


class _Observer(xbmc.Player):

    def __init__(self):
        xbmc.Player.__init__(self)
        self._advanced_at = 0.0
        self._ended_at = 0.0
        self._native_end_at = 0.0
        self.was_playing = False

    def onAVStarted(self):  # noqa: N802 (Kodi API)
        try:
            _start_at(self)
        except Exception as exc:
            config.log('Start-at hook failed: {}'.format(exc))
        try:
            _sponsor_start(self)
        except Exception as exc:
            config.log('SponsorBlock hook failed: {}'.format(exc))

    def onPlayBackEnded(self):
        _watch_finish(self)
        self._ended_at = time.time()
        try:
            from music import queue as _q
            if (_q.active() or {}).get('mode') == 'pending':
                return
        except Exception:
            pass
        if not queue_active():
            return
        if _native_active():
            # Kodi's own playlist advances this one, and it restores the list
            # window while the next item still resolves.
            self._native_end_at = self._ended_at
            _keep_player_in_front(_was_in_fullscreen())
            return
        if getattr(self, 'tmdb_owns', False):
            return
        if time.time() - self._advanced_at < 10:
            return
        _play_next(self, 'callback')

    def onPlayBackStopped(self):
        _flush_watch()
        # Kodi fires Stopped right after Ended when nothing is queued in the
        # Kodi playlist, so a stop that belongs to a natural end is not a Stop.
        ended = self._ended_at
        self._ended_at = 0.0
        if ended and time.time() - ended < 2:
            config.log('Stop ignored, the queue continues')
            return
        try:
            from music import queue
            if not queue.is_active():
                return
            state = queue.active() or {}
            if state.get('mode') == 'pending':
                config.log('Stop ignored, queue switching')
                return
            if time.time() - self._advanced_at < 5:
                config.log('Stop ignored, queue switching')
                return
            if _error_stop(self) and time.time() - _last_recover[0] > 30:
                _last_recover[0] = time.time()
                config.log('Stop looks like a failed open, skipping ahead')
                _play_next(self, 'error-skip')
                return
            queue.cancel()
            config.log('Queue cleared by Stop')
        except Exception as exc:
            config.log('stop handler failed: {}'.format(exc))


def _oauth_file():
    return os.path.join(config.ADDON_PROFILE, 'youtube_oauth.json')


def _repeat_mode():
    try:
        if xbmc.getCondVisibility('Playlist.IsRepeatOne'):
            return 'one'
        if xbmc.getCondVisibility('Playlist.IsRepeat'):
            return 'all'
    except Exception:
        pass
    return ''


_ADVANCE_LOCK = threading.Lock()
_ADVANCE = {'busy': False}
_LAST_PLAYMEDIA = [0.0]


def _fullscreen_now():
    try:
        return bool(xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'))
    except Exception:
        return False


_FULLSCREEN_SEEN = [0.0]


def _was_in_fullscreen():
    """True when the player is, or was a moment ago, in front.

    The end-of-file callback can arrive a fraction after Kodi restored the
    list window, so a freshly observed fullscreen counts as well."""
    if _fullscreen_now():
        _FULLSCREEN_SEEN[0] = time.time()
        return True
    return (time.time() - _FULLSCREEN_SEEN[0]) < 2.0


def _keep_player_in_front(was_fullscreen):
    """Kodi restores the list window while the next track still resolves.
    Put the player back once that track is really playing, never before."""
    if not was_fullscreen:
        return
    try:
        thread = threading.Thread(target=_restore_fullscreen)
        thread.daemon = True
        thread.start()
    except Exception as exc:
        config.log('fullscreen restore skipped: {}'.format(exc))


def _restore_fullscreen(timeout=12.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            # Up to twelve seconds of polling here would be one more thread the
            # invoker has to wait for after an exit was requested.
            if xbmc.Monitor().abortRequested():
                return
        except Exception:
            pass
        try:
            if not xbmc.Player().isPlaying():
                xbmc.sleep(200)
                continue
            if not queue_active():
                return
            if not _own_playback():
                return
            if xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
                return
            if xbmc.getCondVisibility('System.HasModalDialog'):
                return
            xbmc.executebuiltin('ActivateWindow(fullscreenvideo)')
            config.log('Player brought back in front after the track change',
                       always=True)
            return
        except Exception as exc:
            config.log('fullscreen restore failed: {}'.format(exc))
            return


def _play_next(observer, why):
    """Start the next track of the queue. Used by the callback and by the poll
    loop, so autoplay does not depend on the playback-ended event alone."""
    from music import queue
    if not queue.is_active():
        return False
    if _kodi_busy():
        config.log('Queue advance deferred ({}): Kodi busy dialog open'.format(why))
        return False
    with _ADVANCE_LOCK:
        now = time.time()
        if (_ADVANCE['busy'] or now - observer._advanced_at < 1
                or now - _LAST_PLAYMEDIA[0] < 2):
            config.log('Queue advance skipped ({}), already starting'.format(why))
            return False
        _ADVANCE['busy'] = True
        observer._advanced_at = now
    try:
        state = queue.active() or {}
        prev_tracks = list(state.get('tracks') or [])
        try:
            prev_pos = int(state.get('pos') or 0)
        except (TypeError, ValueError):
            prev_pos = 0
        upcoming = queue.advance()
        tag = ''
        if not upcoming and prev_tracks:
            mode = _repeat_mode()
            if mode == 'one' and 0 <= prev_pos < len(prev_tracks):
                queue.set_active(prev_tracks, kind=state.get('kind') or 'music',
                                 pos=prev_pos, listing=state.get('listing'))
                upcoming = prev_tracks[prev_pos]
                tag = ' (repeat one)'
            elif mode == 'all':
                queue.set_active(prev_tracks, kind=state.get('kind') or 'music',
                                 pos=0, listing=state.get('listing'))
                upcoming = prev_tracks[0]
                tag = ' (repeat all)'
        if not upcoming:
            config.log('Queue finished ({})'.format(why))
            return False
        try:
            import lists
            from urllib.parse import urlencode
            query = lists.entry_params(upcoming)
            query['mode'] = 'queue_play'
            fullscreen = _was_in_fullscreen()
            xbmc.executebuiltin('PlayMedia(plugin://tmdbm.trailers/?{})'.format(
                urlencode(query)))
            _LAST_PLAYMEDIA[0] = time.time()
            config.log('Queue advanced to {} ({}{})'.format(
                upcoming.get('video_id'), why, tag))
            _keep_player_in_front(fullscreen)
            _maybe_inject_related(upcoming)
            return True
        except Exception as exc:
            config.log('queue advance failed: {}'.format(exc))
            queue.clear()
            return False
    finally:
        with _ADVANCE_LOCK:
            _ADVANCE['busy'] = False


def _end_watch_advance(player, observer, remaining):
    from music import queue
    if _native_active():
        return
    if remaining is None or remaining <= 0 or remaining > 3:
        return
    try:
        if not player.isPlaying():
            return
    except Exception:
        return
    if not queue.is_active():
        return
    if queue.next_after(queue.position()) is None:
        return
    if time.time() - observer._advanced_at < 10:
        return
    _play_next(observer, 'end-watch')


def _watchdog_advance(player, observer, was_playing):
    """Fallback: the track reached its end but nothing started the next one.

    Only a natural end counts here - a manual Stop must never start the next
    track - and not when Kodi's own playlist was the one playing, because it
    advances by itself and a second play leaves the player behind the list.
    """
    if _native_active():
        return
    ended = observer._ended_at
    if not ended or time.time() - ended > 15:
        return
    if time.time() - observer._native_end_at < 15:
        return
    if not was_playing or not observer.was_playing:
        return
    try:
        if player.isPlaying():
            return
    except Exception:
        return
    total = _LAST_MEDIA.get('total') or 0.0
    if total <= 0:
        return
    if time.time() - observer._advanced_at < 2:
        return
    _play_next(observer, 'watchdog')


def _native_state():
    try:
        from music import queue
        state = queue.active()
        if not state.get('tracks') or state.get('mode') != 'active':
            return None
        if not _own_playback():
            return None
        if xbmc.PlayList(xbmc.PLAYLIST_VIDEO).size() <= 1:
            return None
        return state
    except Exception:
        return None


def _native_active():
    return _native_state() is not None


_PLAYLIST_INITIAL = 8


def _pending_ready(now=None):
    """A clicked clip is waiting for its native playlist to start."""
    try:
        from music import queue
        state = queue.active()
        if state.get('mode') != 'pending':
            return False
        try:
            due = float(state.get('launch_at', 0))
        except (TypeError, ValueError):
            due = 0.0
        return (time.time() if now is None else now) >= due
    except Exception:
        return False


def _start_pending_playlist():
    from music import queue
    if _kodi_busy():
        return False
    tracks = queue.consume_pending()
    if not tracks:
        return False
    try:
        pos = int(queue.position())
    except (TypeError, ValueError):
        pos = 0
    try:
        import lists
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        playlist.clear()
        # Only the first few rows are added before playback ('the queue is
        # filled in the background after the first frame): building hundreds
        # of ListItems here used to put seconds between the click and the
        # stream on a long listing.
        initial = min(len(tracks), max(_PLAYLIST_INITIAL, pos + 1))
        items = []
        for track in tracks[:initial]:
            li = lists.playlist_item(track)
            playlist.add(lists.queue_play_url(track), li)
            items.append(li)
        if 0 < pos < len(items):
            import json as _js
            opened = xbmc.executeJSONRPC(_js.dumps({
                'jsonrpc': '2.0', 'id': 1, 'method': 'Player.Open',
                'params': {'item': {'playlistid': 1, 'position': pos}}}))
            try:
                _ok = _js.loads(opened).get('result') == 'OK'
            except Exception:
                _ok = False
            if not _ok:
                xbmc.Player().play(playlist)
        else:
            xbmc.Player().play(playlist)
        config.log('Native playlist started: {} of {} tracks'.format(
            len(items), len(tracks)))
        started = queue.active().get('started')
        if queue.active().get('fill_context'):
            threading.Thread(target=_fill_context_queue,
                             args=(started, tracks[0]),
                             name='tmdbm-fill-context', daemon=True).start()
        else:
            threading.Thread(target=_hydrate_playlist_meta,
                             args=(started, initial),
                             name='tmdbm-playlist-meta', daemon=True).start()
        return True
    except Exception as exc:
        queue.clear()
        config.log('native playlist failed: {}'.format(exc))
        return False


def _fill_context_queue(started, current):
    """Build the clicked row's list context after playback already started.

    A list click launches the native playlist with just the clicked clip; here
    the rows that follow it are collected and appended to the running
    playlist, so the wait stays off the path to the first frame.
    """
    started_at = time.time()
    try:
        from music import queue
        import lists
        import store
        vid = str((current or {}).get('video_id') or '')
        if not vid:
            return
        tracks, found = queue.build_context_queue(vid)
        if not found:
            # The screen may still be storing its list context next to the
            # play click; give it one short beat before falling back to music.
            if xbmc.Monitor().waitForAbort(0.2):
                return
            tracks, found = queue.build_context_queue(vid)
        if not found:
            tracks = queue.build_music_queue(vid)
        kept = [track for track in tracks
                if str(track.get('video_id') or '') != vid]
        kind = 'next' if found else 'music'
        listing = store.get_state('list_route') if found else None
        if not queue.fill_active(vid, kept, started, kind=kind,
                                 listing=listing):
            return
        state = queue.active()
        all_tracks = state.get('tracks') or []
        if len(all_tracks) > 1:
            playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
            for track in all_tracks[1:]:
                playlist.add(lists.queue_play_url(track),
                             lists.playlist_item(track))
        spent = time.time() - started_at
        config.log('Queue context filled: {} tracks in {:.1f}s'.format(
            len(all_tracks) - 1, spent), always=spent >= 0.5)
    except Exception as exc:
        config.log('queue context fill failed: {}'.format(exc))


_PLAYLIST_HYDRATE = {'busy': False}


def _hydrate_playlist_meta(started, initial=0):
    """Complete the native playlist after the clip has started.

    Only the first few rows are added before playback so the stream opens at
    once. Here, once the player is up, the upcoming rows are described (the
    TV screen only described what it showed) and the rest of the queue is
    appended. The playlist ListItems are written once, which is why the rows
    added here carry the filled metadata directly.
    """
    if _PLAYLIST_HYDRATE['busy']:
        return
    _PLAYLIST_HYDRATE['busy'] = True
    try:
        from music import queue
        import lists
        mon = xbmc.Monitor()
        for _ in range(120):
            if mon.waitForAbort(0.5):
                return
            try:
                if xbmc.Player().isPlaying():
                    break
            except RuntimeError:
                pass
        if mon.waitForAbort(2.0):
            return
        state = queue.active()
        tracks = state.get('tracks') or []
        if state.get('started') != started or len(tracks) < 2:
            return
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        try:
            pos = int(playlist.getposition())
        except Exception:
            return
        if pos < 0 or pos >= len(tracks):
            return
        missing = [track for track in tracks[pos + 1:]
                   if track.get('video_id') and (
                       not track.get('views') or not track.get('vdate')
                       or not track.get('snippet'))]
        if missing:
            filled = lists.fill_missing_meta(missing[:24], timeout=20.0,
                                             workers=4)
            by_id = {str(entry.get('video_id') or ''): entry
                     for entry in filled if entry}
            if by_id:
                current = queue.active()
                if current.get('started') == started:
                    now_tracks = current.get('tracks') or []
                    merged = [by_id.get(str(track.get('video_id') or ''), track)
                              for track in now_tracks]
                    queue.update_tracks(merged, started)
                    state = queue.active()
                    tracks = state.get('tracks') or []
        if state.get('started') != started:
            return
        try:
            size = int(playlist.size())
        except Exception:
            size = initial
        if initial and size >= initial and initial < len(tracks):
            added = 0
            for track in tracks[initial:]:
                playlist.add(lists.queue_play_url(track),
                             lists.playlist_item(track))
                added += 1
            config.log('Playlist filled: {} rows added'.format(added))
            return
        # A short queue was added whole; replace the upcoming ListItems with
        # the rows that were just described.
        if pos >= len(tracks) - 1:
            return
        old_tail = tracks[pos + 1:]
        for track in reversed(old_tail):
            try:
                playlist.remove(lists.queue_play_url(track))
            except Exception:
                pass
        for track in old_tail:
            playlist.add(lists.queue_play_url(track),
                         lists.playlist_item(track))
        config.log('Playlist meta hydrated: {} upcoming rows refreshed'.format(
            len(old_tail)))
    except Exception as exc:
        config.log('playlist meta hydrate failed: {}'.format(exc))
    finally:
        _PLAYLIST_HYDRATE['busy'] = False


def _sync_native_position():
    state = _native_state()
    if not state:
        return
    try:
        pos = int(xbmc.PlayList(xbmc.PLAYLIST_VIDEO).getposition())
    except Exception:
        return
    if 0 <= pos < len(state.get('tracks') or []):
        from music import queue
        queue.set_position(pos)


_extend = {'busy': False}


def _maybe_extend_playlist():
    state = _native_state()
    if not state:
        return
    try:
        pos = int(xbmc.PlayList(xbmc.PLAYLIST_VIDEO).getposition())
    except Exception:
        return
    if pos < 0 or len(state.get('tracks') or []) - (pos + 1) > 2:
        return
    if not (state.get('listing') or {}).get('mode') or state.get('exhausted'):
        return
    if _extend['busy']:
        return
    _extend['busy'] = True
    thread = threading.Thread(target=_extend_playlist_bg,
                              args=(state.get('started'),))
    thread.daemon = True
    thread.start()


def _extend_playlist_bg(started):
    try:
        import lists
        from music import queue
        from browse import constants
        state = queue.active()
        fresh = lists.append_next_page(state.get('listing'), started,
                                       constants.results_per_page())
        if not fresh:
            return
        current = queue.active()
        if not current.get('tracks') or current.get('started') != started:
            return
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        for track in fresh:
            playlist.add(lists.queue_play_url(track), lists.playlist_item(track))
        config.log('Playlist extended with {} tracks'.format(len(fresh)))
    except Exception as exc:
        config.log('playlist extend failed: {}'.format(exc))
    finally:
        _extend['busy'] = False


def _locale_key():
    """Raw localisation settings, without importing the scraper stack."""
    return '{}|{}|{}|{}'.format(
        config.get_setting('content_country', '35', _use_snapshot=False),
        config.get_setting('content_language', '2', _use_snapshot=False),
        config.get_setting('content_country_custom', '', _use_snapshot=False),
        config.get_setting('content_language_custom', '', _use_snapshot=False))


def _watch_locale(previous):
    """Country or language changed: drop our own cache and refresh the screen."""
    current = _locale_key()
    if previous and current != previous:
        _reset_browse_state(current)
    return current


_LOCALE_SEEN = []
_UI_LANG_SEEN = []
_LAST_FLAGS = {}


def _settings_snapshot():
    try:
        from browse import constants
        return {'mode': constants.playback_mode(),
                'autoplay': bool(constants.autoplay_next())}
    except Exception:
        return {}


_LAST_LOCALE_RESET = [0.0]
_LAST_REFRESH = [0.0]
_IP_SETTING_SEEN = []


def _reset_browse_state(current):
    try:
        from browse import constants
        constants.reset_cache()
    except Exception as exc:
        config.log('locale cache reset failed: {}'.format(exc))
    try:
        from browse import charts as _charts
        _charts._visitor['value'] = ''
        _charts._visitor['ts'] = 0.0
    except Exception as exc:
        config.log('locale visitor reset failed: {}'.format(exc))
    try:
        import store
        from music import queue
        queue.save_pool([])
        store.set_state('list_context', {})
        store.set_state('list_route', {})
    except Exception as exc:
        config.log('locale state reset failed: {}'.format(exc))
    config.log('Localisation changed, cache reset and refresh ({})'.format(
        current))
    xbmc.executebuiltin('Container.Refresh')


def _publish_locale(current):
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty('tmdbm.trailers.locale', current)
    except Exception as exc:
        config.log('locale publish failed: {}'.format(exc))


def _publish_settings():
    try:
        import json as _js
        import xbmcgui
        data = {}
        for key in config.SNAPSHOT_KEYS:
            try:
                data[key] = str(config.get_setting(key, '', _use_snapshot=False))
            except Exception:
                data[key] = ''
        xbmcgui.Window(10000).setProperty(
            config.SNAPSHOT_PROP, _js.dumps(data, separators=(',', ':')))
    except Exception as exc:
        config.log('settings snapshot failed: {}'.format(exc))


def _reset_network_sessions():
    """New proxy settings must reach the sessions already opened."""
    try:
        import netproxy
        netproxy.reset()
    except Exception:
        pass
    for module, attrs in (('player', ('_ProxyHandler',)),
                          ('browse.meta', ('_META_SESSION',)),
                          ('browse.charts', ('_SESSION',))):
        try:
            mod = __import__(module, fromlist=['*'])
        except Exception:
            continue
        try:
            if module == 'player':
                handler = getattr(mod, '_ProxyHandler', None)
                for name in ('_session', '_direct_session'):
                    session = getattr(handler, name, None) if handler else None
                    if session is not None:
                        try:
                            session.close()
                        except Exception:
                            pass
                        setattr(handler, name, None)
                if hasattr(mod, '_SESSION_PROXY'):
                    mod._SESSION_PROXY[0] = None
            else:
                holder = getattr(mod, attrs[0], None)
                if holder is not None and holder[0] is not None:
                    try:
                        holder[0].close()
                    except Exception:
                        pass
                    holder[0] = None
        except Exception:
            pass


def _adopt_native_order():
    try:
        import json as _js
        res = xbmc.executeJSONRPC(_js.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'Playlist.GetItems',
            'params': {'playlistid': 1, 'properties': ['file']}}))
        items = (_js.loads(res).get('result') or {}).get('items') or []
    except Exception:
        return
    from urllib.parse import urlparse, parse_qs
    native_ids = []
    for item in items:
        try:
            query = parse_qs(urlparse(item.get('file') or '').query)
            native_ids.append((query.get('video_id') or [''])[0])
        except Exception:
            native_ids.append('')
    try:
        pos = int(xbmc.PlayList(xbmc.PLAYLIST_VIDEO).getposition())
    except Exception:
        return
    try:
        from music import queue
        if queue.adopt_order(native_ids, pos):
            config.log('adopted native playlist order')
    except Exception as exc:
        config.log('adopt native order failed: {}'.format(exc))


class _LocaleMonitor(xbmc.Monitor):

    def onNotification(self, sender, method, data):
        try:
            if method != 'Player.OnPropertyChanged':
                return
            import json as _js
            payload = _js.loads(data or '{}')
            props = payload.get('property') or {}
            if 'shuffled' not in props:
                return
            player = payload.get('player') or {}
            if 'playerid' in player and int(player['playerid']) != 1:
                return
        except Exception:
            return
        _adopt_native_order()

    def onSettingsChanged(self):
        current = _locale_key()
        _publish_locale(current)
        _publish_settings()
        _reset_network_sessions()
        try:
            ui_code = str(config.get_setting('ui_language', 'auto',
                                             _use_snapshot=False) or 'auto')
        except Exception:
            ui_code = 'auto'
        if not _UI_LANG_SEEN:
            _UI_LANG_SEEN.append(ui_code)
        elif ui_code != _UI_LANG_SEEN[0]:
            _UI_LANG_SEEN[0] = ui_code
            import time as _time4
            if _time4.time() - _LAST_REFRESH[0] >= 3:
                _LAST_REFRESH[0] = _time4.time()
                try:
                    from browse import constants as _constants
                    _constants.reset_cache()
                except Exception as exc:
                    config.log('ui language cache reset failed: {}'.format(exc))
                config.log('UI language changed to {}, refresh'.format(ui_code))
                xbmc.executebuiltin('Container.Refresh')
        try:
            # Network family applies to the whole process, so a change in
            # settings takes effect now instead of after a Kodi restart. A
            # manual choice also forgets what auto had learned earlier.
            chosen = config.ip_family_setting()
            if _IP_SETTING_SEEN and chosen != _IP_SETTING_SEEN[0]:
                config.forget_learned_ip_family()
            _IP_SETTING_SEEN[:] = [chosen]
            config.enforce_ip_family()
        except Exception:
            pass
        did_reset = False
        if not _LOCALE_SEEN:
            _LOCALE_SEEN.append(current)
        elif current != _LOCALE_SEEN[0]:
            _LOCALE_SEEN[0] = current
            import time as _time2
            if _time2.time() - _LAST_LOCALE_RESET[0] >= 3:
                _LAST_LOCALE_RESET[0] = _time2.time()
                _LAST_REFRESH[0] = _time2.time()
                _reset_browse_state(current)
                did_reset = True
        snap = _settings_snapshot()
        previous = _LAST_FLAGS.get('mode')
        _LAST_FLAGS.update(snap)
        if previous is not None and snap.get('mode') != previous:
            config.log('Playback mode changed to {}'.format(snap.get('mode')))
            _apply_mode_live(snap.get('mode'))
        if not did_reset:
            import time as _time3
            if _time3.time() - _LAST_REFRESH[0] >= 3:
                _LAST_REFRESH[0] = _time3.time()
                xbmc.executebuiltin('Container.Refresh')


def _apply_mode_live(mode):
    if mode == 'shuffle':
        _apply_shuffle_live(True)
    elif mode == 'off':
        _apply_shuffle_live(False)
    elif mode == 'related':
        _seed_related_live()


def _seed_related_live():
    from music import queue
    state = queue.active()
    tracks = state.get('tracks') or []
    if not tracks or (state.get('listing') or {}).get('mode') == 'local_playlist':
        return
    try:
        pos = int(state.get('pos') or 0)
    except (TypeError, ValueError):
        pos = 0
    current = tracks[pos] if 0 <= pos < len(tracks) else tracks[0]
    old_tail = tracks[pos + 1:]
    fresh = queue.replace_tail(current.get('video_id'), size=10)
    if not fresh:
        return
    try:
        import lists
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        for track in reversed(old_tail):
            try:
                playlist.remove(lists.queue_play_url(track))
            except Exception:
                pass
        for track in fresh:
            playlist.add(lists.queue_play_url(track), lists.playlist_item(track))
        config.log('Related live: {} tracks replace {}'.format(len(fresh), len(old_tail)))
    except Exception as exc:
        config.log('related live failed: {}'.format(exc))


def _maybe_inject_related(upcoming):
    try:
        from browse import constants
        if constants.playback_mode() != 'related':
            return
        import store
        from music import queue
        if (store.get_state('list_route') or {}).get('mode') == 'local_playlist':
            return
        state = queue.active() or {}
        if (state.get('listing') or {}).get('mode') == 'local_playlist':
            return
        fresh = queue.inject_related((upcoming or {}).get('video_id'))
        if not fresh:
            return
        import lists
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        for track in fresh:
            playlist.add(lists.queue_play_url(track), lists.playlist_item(track))
    except Exception as exc:
        config.log('related inject failed: {}'.format(exc))


def _apply_shuffle_live(shuffle_on):
    from music import queue
    state = _native_state()
    if not state:
        return
    try:
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        pos = int(playlist.getposition())
    except Exception:
        return
    tracks = state.get('tracks') or []
    if pos < 0 or pos >= len(tracks):
        return
    old_tail = tracks[pos + 1:]
    if not old_tail:
        return
    if shuffle_on:
        new_tail = queue.reshuffle_tail(state.get('started'))
    else:
        import store
        import lists
        context = store.get_state('list_context').get('entries') or []
        order = [lists.video_id(entry.get('video_id')) for entry in context]
        new_tail = queue.reorder_tail(state.get('started'), order)
    if not new_tail:
        config.log('Shuffle flip: upcoming already in order')
        return
    try:
        import lists
        if int(playlist.getposition()) != pos:
            config.log('Shuffle flip skipped: track changed meanwhile')
            return
        for track in reversed(old_tail):
            playlist.remove(lists.queue_play_url(track))
        for track in new_tail:
            playlist.add(lists.queue_play_url(track), lists.playlist_item(track))
        if playlist.size() != len(queue.active_tracks()):
            config.log('Shuffle flip applied with size mismatch', xbmc.LOGWARNING)
        else:
            config.log('Shuffle live {}: {} upcoming reordered'.format(
                'ON' if shuffle_on else 'OFF', len(new_tail)))
    except Exception as exc:
        config.log('live shuffle failed: {}'.format(exc))


def _warm_charts():
    """Fetch the charts page, then its artists and tracks in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    from browse import yt
    try:
        sections = list(yt.chart_sections())[:3]
    except Exception as exc:
        config.log('prefetch charts sections failed: {}'.format(str(exc)[:160]),
                   xbmc.LOGWARNING)
        sections = []
    playlists = [str(section.get('playlist_id') or '')
                 for section in sections if section.get('playlist_id')][:3]
    with ThreadPoolExecutor(max_workers=len(playlists) + 1) as pool:
        jobs = [pool.submit(yt.chart_artists)]
        jobs += [pool.submit(yt.chart_tracks, pid, limit=50)
                 for pid in playlists]
        for job in jobs:
            try:
                job.result()
            except Exception as exc:
                config.log('prefetch charts failed: {}'.format(str(exc)[:160]))
    config.log('prefetch: TV charts warmed', always=True)


def _prefetch_lists_bg(delay):
    """Warm the heavy listings shortly after start.

    Opt-in, because these are real requests: doing them at start instead of on
    open keeps the first entry instant, but if a listing is never opened its
    request was spent for nothing. We hold off a little so the start itself
    stays quick, and skip it entirely while something is playing so we never
    compete with playback for the connection.
    """
    if xbmc.Monitor().waitForAbort(delay):
        return
    try:
        player = xbmc.Player()
        if player.isPlaying():
            config.log('prefetch: skipped, something is playing')
            return
    except Exception:
        pass
    try:
        import guard
        guard.check()
    except Exception:
        return
    try:
        import router
        router.warm_first_pages()
    except Exception as exc:
        try:
            import guard as _guard
            if _guard.is_abort(exc):
                return
        except Exception:
            pass
        config.log('prefetch failed: {}'.format(str(exc)[:160]))
        return
    try:
        if xbmc.Player().isPlaying():
            config.log('prefetch: charts skipped, something is playing')
        elif config.menu_enabled('charts'):
            _warm_charts()
        else:
            config.log('prefetch: Charts is off in Settings > Menu, skipped')
    except Exception as exc:
        config.log('prefetch charts failed: {}'.format(str(exc)[:160]),
                   xbmc.LOGWARNING, always=True)
    try:
        # The Subscriptions listing now comes from YouTube's own TV page, so
        # warm that instead of fanning out one request per subscribed channel.
        if not config.menu_enabled('feed'):
            config.log('prefetch: Subscriptions is off in Settings > Menu, '
                       'skipped')
            return
        from browse import tv as ytv
        shelves = ytv.subscription_shelves()
        config.log('prefetch: TV subscriptions warmed ({} shelves)'.format(
            len(shelves)), always=True)
    except Exception as exc:
        config.log('prefetch subscriptions failed: {}'.format(str(exc)[:160]),
                   xbmc.LOGWARNING, always=True)


def _maybe_prefetch_lists():
    if _PREFETCH_DONE[0]:
        return
    try:
        if not config.get_bool('prefetch_lists', False):
            return
    except Exception:
        return
    _PREFETCH_DONE[0] = True
    thread = threading.Thread(target=_prefetch_lists_bg, args=(45,),
                              name='list-prefetch')
    thread.daemon = True
    thread.start()


def _subs_rpc(method, params):
    import json as _js
    request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
    try:
        reply = _js.loads(xbmc.executeJSONRPC(_js.dumps(request)) or '{}')
    except Exception:
        return None
    return reply.get('result')


_LANG_ALIASES = (
    ('ro', 'ron', 'rum', 'romanian'), ('en', 'eng', 'english'),
    ('fr', 'fre', 'fra', 'french'), ('de', 'ger', 'deu', 'german'),
    ('es', 'spa', 'spanish'), ('it', 'ita', 'italian'),
    ('pt', 'por', 'portuguese'), ('ru', 'rus', 'russian'),
    ('nl', 'dut', 'nld', 'dutch'), ('pl', 'pol', 'polish'),
    ('tr', 'tur', 'turkish'), ('ar', 'ara', 'arabic'),
    ('hi', 'hin', 'hindi'), ('ja', 'jpn', 'japanese'),
    ('ko', 'kor', 'korean'), ('zh', 'chi', 'zho', 'chinese'),
    ('uk', 'ukr', 'ukrainian'), ('hu', 'hun', 'hungarian'),
    ('cs', 'cze', 'ces', 'czech'), ('sv', 'swe', 'swedish'),
    ('da', 'dan', 'danish'), ('fi', 'fin', 'finnish'),
    ('no', 'nor', 'norwegian'), ('el', 'gre', 'ell', 'greek'),
    ('he', 'heb', 'hebrew'), ('th', 'tha', 'thai'),
    ('vi', 'vie', 'vietnamese'), ('id', 'ind', 'indonesian'),
    ('bg', 'bul', 'bulgarian'), ('hr', 'hrv', 'croatian'),
    ('sr', 'srp', 'serbian'), ('sk', 'slo', 'slk', 'slovak'),
)


def _lang_group(value):
    key = str(value or '').strip().lower()
    for group in _LANG_ALIASES:
        if key in group:
            return group
    return ()


def _lang_variants(value):
    """Aliases of a language code, so 'ro', 'ron', 'rum' and 'Romanian' match.

    xbmc.convertLanguage covers the general case, but it answers nothing for a
    code it does not know, so the common pairs are also kept here: the streams
    Kodi reports can carry either form depending on how the manifest names
    them. A region tag ('pt-BR') falls back to its base language."""
    raw = str(value or '').strip().lower()
    if not raw:
        return set()
    variants = {raw}
    variants.update(_lang_group(raw))
    base = raw.split('-')[0]
    if base and base != raw:
        variants.add(base)
        variants.update(_lang_group(base))
    for api in (xbmc.ISO_639_1, xbmc.ISO_639_2):
        try:
            code = xbmc.convertLanguage(raw, api)
            if code:
                variants.add(code.strip().lower())
        except Exception:
            pass
        try:
            name = xbmc.convertLanguage(raw, xbmc.ENGLISH_NAME)
            if name:
                variants.add(name.strip().lower())
        except Exception:
            pass
    return variants


def _match_subtitle(subtitles, candidates):
    for candidate in candidates:
        wanted = _lang_variants(candidate)
        if not wanted:
            continue
        for entry in subtitles:
            if _lang_variants(entry.get('language')) & wanted:
                return entry.get('index')
    return None


def _active_video_player_id():
    """JSON-RPC player id of the running video (1 on desktop, other builds
    or nested playback can expose a different id)."""
    try:
        import json as _js
        reply = _js.loads(xbmc.executeJSONRPC(_js.dumps({
            'jsonrpc': '2.0', 'id': 1,
            'method': 'Player.GetActivePlayers'})) or '{}')
        for entry in reply.get('result') or []:
            if entry.get('type') == 'video':
                return int(entry.get('playerid'))
    except Exception:
        pass
    return 1


_SUBS_STATE = {'key': '', 'until': 0.0, 'start': 0.0, 'off_sent': False,
               'miss_logged': False, 'pid': 1}
_SUBS_WINDOW = 8.0
_SUBS_HARD_CAP = 30.0


def _apply_subtitle_plan():
    """Kodi picks the visible subtitle from its own Subtitle language setting.
    Here the add-on's own choice wins for its own clips: off, the spoken
    language, or the preferred language with a fallback to the spoken one."""
    import json as _js
    player = xbmc.Player()
    if not player.isPlayingVideo():
        _SUBS_STATE['key'] = ''
        return
    path = xbmc.getInfoLabel('Player.FilenameAndPath') or ''
    # A resolved plugin item is played as its stream URL, not as the plugin
    # URL: DASH serves /mpd/<id>.mpd through the local proxy (older builds
    # kept special://temp/yt_<id>.mpd) and live serves
    # special://temp/yt_live_<id>.m3u8. The plugin URL only shows up on some
    # builds, so every form is accepted and the plan's video id is checked
    # against the path that is really playing.
    is_temp = ('/mpd/' in path or 'special://temp/yt_' in path
               or '/yt_subs/' in path)
    is_plugin = 'plugin://tmdbm.trailers' in path
    if not (is_temp or is_plugin):
        return
    raw = xbmcgui.Window(10000).getProperty('tmdbm.trailers.subs_plan')
    if not raw:
        return
    try:
        plan = _js.loads(raw)
    except Exception:
        return
    vid = str(plan.get('video_id') or '')
    if vid and vid not in path:
        return
    key = path
    mode = int(plan.get('mode') or 0)
    if key != _SUBS_STATE['key']:
        _SUBS_STATE['key'] = key
        _SUBS_STATE['pid'] = _active_video_player_id()
        _SUBS_STATE['start'] = time.time()
        _SUBS_STATE['until'] = _SUBS_STATE['start'] + _SUBS_WINDOW
        _SUBS_STATE['off_sent'] = False
        _SUBS_STATE['miss_logged'] = False
        _SUBS_STATE['active_logged'] = False
        config.log('Subtitle plan: mode={} preferred={} video={} form={}'.format(
            mode, plan.get('preferred') or '', vid,
            'temp' if is_temp else 'plugin'))
    pid = _SUBS_STATE.get('pid') or 1
    if time.time() > _SUBS_STATE['until']:
        return
    if mode == 0:
        if not _SUBS_STATE.get('off_sent'):
            _subs_rpc('Player.SetSubtitle', {'playerid': pid, 'subtitle': 'off'})
            _SUBS_STATE['off_sent'] = True
            config.log('Subtitle override: mode=0 -> off')
        else:
            info = _subs_rpc('Player.GetProperties',
                             {'playerid': pid,
                              'properties': ['subtitleenabled']}) or {}
            if info.get('subtitleenabled'):
                _subs_rpc('Player.SetSubtitle',
                          {'playerid': pid, 'subtitle': 'off'})
        return
    props = _subs_rpc('Player.GetProperties',
                      {'playerid': pid,
                       'properties': ['subtitles', 'currentsubtitle',
                                      'subtitleenabled',
                                      'currentaudiostream']}) or {}
    subtitles = props.get('subtitles') or []
    enabled = bool(props.get('subtitleenabled'))
    current = (props.get('currentsubtitle') or {}).get('index')
    if not subtitles:
        # Streams are not reported yet (cold start): keep the window open a
        # little longer instead of giving up before the first list arrives.
        # The extension is capped, otherwise a clip that never has a subtitle
        # track (live channels, clips without captions) would keep polling for
        # as long as it plays.
        now = time.time()
        start = _SUBS_STATE.get('start') or now
        _SUBS_STATE['until'] = min(max(_SUBS_STATE['until'], now + 1.0),
                                   start + _SUBS_HARD_CAP)
        return
    audio = ((props.get('currentaudiostream') or {}).get('language') or '')
    langs = [str(item) for item in (plan.get('langs') or []) if item]
    if mode == 1:
        candidates = [audio] + langs
    else:
        candidates = [plan.get('preferred') or '', audio] + langs
    index = _match_subtitle(subtitles, candidates)
    if index is None and len(subtitles) == 1:
        index = subtitles[0].get('index')
    if index is None:
        if not _SUBS_STATE.get('miss_logged'):
            _SUBS_STATE['miss_logged'] = True
            config.log('Subtitle override: mode={} found no match (audio={} '
                       'wanted={} streams={})'.format(
                           mode, audio, candidates,
                           [item.get('language') for item in subtitles]),
                       always=True)
        return
    if enabled and current == index:
        if not _SUBS_STATE.get('active_logged'):
            _SUBS_STATE['active_logged'] = True
            config.log('Subtitle override: mode={} stream {} already active'
                       .format(mode, index))
        return
    _subs_rpc('Player.SetSubtitle',
              {'playerid': pid, 'subtitle': index, 'enable': True})
    config.log('Subtitle override: mode={} lang={} -> stream {} '
               '(audio={} streams={})'.format(
                   mode, candidates[0] if candidates else '', index, audio,
                   [item.get('language') for item in subtitles]),
               always=True)


def _subs_watch_loop(monitor):
    while not monitor.waitForAbort(_POLL_SECONDS):
        try:
            _apply_subtitle_plan()
        except Exception as exc:
            config.log('subtitle override failed: {}'.format(exc))


def run():
    monitor = _LocaleMonitor()
    player = xbmc.Player()
    observer = _Observer()
    observer.was_playing = False
    shown = ''
    config.log('Service started')
    # The service talks to YouTube (update check, library sync, feed), so it
    # validates the pinned family here; importing config only applies it.
    try:
        config.enforce_ip_family()
    except Exception:
        pass
    _publish_locale(_locale_key())
    _publish_settings()
    _warm_tv_skin()
    _start_shared_proxy()
    try:
        threading.Thread(target=_subs_watch_loop, args=(monitor,),
                         daemon=True).start()
    except Exception as exc:
        config.log('subtitle watcher start failed: {}'.format(exc))
    updated = None
    try:
        import maintenance
        updated = maintenance.check_addon_update()
    except Exception as exc:
        config.log('update check failed: {}'.format(exc))
    try:
        import threading as _th

        def _netcheck_report():
            """Egress IP (v4 and v6), DNS family and the real JA3 of this
            device, in one block in kodi.log. Only with debug enabled, so a
            normal start stays quiet: this is the report to compare when one
            device gets the YouTube anti-bot gate and another does not."""
            try:
                if not config.get_bool('debug', False):
                    return
                import netcheck as _nc
                _nc.run()
            except Exception:
                pass

        _th.Thread(target=_netcheck_report, daemon=True).start()
    except Exception:
        pass
    try:
        from music import queue
        if not player.isPlaying():
            queue.cancel()
    except Exception:
        pass
    _maybe_prefetch_lists()
    watching = os.path.exists(_oauth_file())
    last_poll = 0.0
    last_periodic = 0.0
    syncing = {'busy': False}
    locale_key = _locale_key()
    del _LOCALE_SEEN[:]
    _LOCALE_SEEN.append(locale_key)
    _LAST_FLAGS.update(_settings_snapshot())
    try:
        # Seed the network family so the first change after a restart is still
        # detected as a change (and clears what auto had learned).
        _IP_SETTING_SEEN[:] = [config.ip_family_setting()]
    except Exception:
        pass
    try:
        import time
        import store
        _last_ts = int(store.get_state('last_yt_sync').get('ts') or 0)
        _age_h = (time.time() - _last_ts) / 3600 if _last_ts else -1
        config.log('periodic sync: last run {} (next in {})'.format(
            '{:.1f}h ago'.format(_age_h) if _age_h >= 0 else 'never',
            '{:.1f}h'.format(max(0.0, 24 - _age_h)) if _age_h >= 0 else 'now'),
            always=True)
        if updated == 'upgrade':
            config.log('addon upgraded: refreshing the account now',
                       always=True)
            _maybe_periodic_sync(syncing, force=True)
    except Exception:
        pass
    try:
        from playback import tmdb_autoplay_active
    except Exception:
        tmdb_autoplay_active = None
    wait = _POLL_SECONDS
    while not monitor.abortRequested():
        wait = _POLL_SECONDS
        try:
            locale_key = _watch_locale(locale_key)
            tmdb_owns = bool(tmdb_autoplay_active and tmdb_autoplay_active())
            observer.tmdb_owns = tmdb_owns
            if not tmdb_owns:
                _start_pending_playlist()
                _sync_native_position()
                shown, remaining = _show_up_next(player, shown)
                _maybe_extend_playlist()
                _end_watch_advance(player, observer, remaining)
                _watchdog_advance(player, observer, observer.was_playing)
            else:
                remaining = None
            _refill_music_queue(player)
            try:
                observer.was_playing = bool(player.isPlaying())
            except Exception:
                observer.was_playing = False
            if observer.was_playing:
                _was_in_fullscreen()
                try:
                    _track_watch(player)
                except Exception as exc:
                    config.log('watch tracking failed: {}'.format(exc))
            if remaining is not None and 0 < remaining <= _UP_NEXT_SECONDS * 2:
                wait = _POLL_SECONDS_NEAR_END
        except Exception as exc:
            config.log('up next check failed: {}'.format(exc))
        try:
            import time
            now = time.time()
            if not watching and now - last_poll >= 30:
                last_poll = now
                watching = os.path.exists(_oauth_file())
            try:
                _modal = bool(xbmcgui.Window(10000).getProperty(
                    'tmdbm.auth_modal_open'))
            except Exception:
                _modal = False
            if watching and not _modal and now - last_poll >= 5:
                last_poll = now
                from account import youtube_sync
                result = youtube_sync.poll_pending_once()
                state = result.get('state')
                if state == 'authorized':
                    watching = False
                    try:
                        if xbmc.getCondVisibility('Window.IsActive(slideshow)'):
                            xbmc.executebuiltin('Action(Back)')
                            xbmc.sleep(500)
                    except Exception:
                        pass
                    notify(config.T(32179))
                    _sync_after_connect()
                    xbmc.executebuiltin(
                        'Container.Update({}?mode=my_youtube,replace)'.format(
                            'plugin://tmdbm.trailers/'))
                elif state in ('expired', 'failed'):
                    watching = False
                    notify(config.T(32197) if state == 'expired'
                           else config.T(32196))
        except Exception as exc:
            config.log('login watcher: {}'.format(str(exc)[:120]))
        try:
            import time
            if time.time() - last_periodic >= 1800:
                last_periodic = time.time()
                _maybe_periodic_sync(syncing)
        except Exception as exc:
            config.log('periodic sync check failed: {}'.format(str(exc)[:120]))
        # A list click leaves a pending clip for this loop to launch. Wait in
        # short slices so it starts in ~50 ms instead of the next 500 ms poll;
        # Next from the OSD does not pay that poll and opened faster.
        if wait > 0.05:
            deadline = time.time() + wait
            while not monitor.abortRequested():
                if _pending_ready():
                    break
                left = deadline - time.time()
                if left <= 0:
                    break
                if monitor.waitForAbort(min(0.05, left)):
                    break
        elif monitor.waitForAbort(wait):
            break
        if monitor.abortRequested():
            break
    try:
        # Wake every background worker now: Kodi's five second window starts
        # at the moment it asked, so do not leave this to the guard thread's
        # next 250 ms tick.
        import guard
        guard.abort_now()
    except Exception:
        pass
    del observer
    try:
        import player as _player_module
        _player_module.stop_shared_proxy()
    except Exception as exc:
        config.log('shared proxy stop failed: {}'.format(exc))


if __name__ == '__main__':
    run()