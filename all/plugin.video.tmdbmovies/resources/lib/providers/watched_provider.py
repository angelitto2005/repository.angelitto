# -*- coding: utf-8 -*-
"""
Watched Status Provider abstraction layer.
Dispatching intre Trakt si MDBList in functie de setarea watched_status_provider.
"""

import os
import threading
import time
import xbmc
import xbmcgui
import xbmcvfs

from resources.lib.core.config import ADDON, ADDON_PATH, ADDON_DATA_DIR, MDBLIST_API_URL, kodi_abort_requested

# One-time provider index remap v1->v2 (renumber only; see provider_index_v2).
_PROVIDERS_V1 = ('trakt', 'mdblist', 'simkl', 'punchplay', 'local')
_provider_index_migrated = False          # memo de proces (hot path: o citire de atribut)
_provider_index_lock = threading.Lock()
_PROVIDER_INDEX_STAMP = 'provider_index_v2'
_PROVIDER_INDEX_CLAIM = 'tmdbmovies_provider_v2'   # claim cross-proces (Window 10000)
_PROVIDER_INDEX_CLAIM_STALE = 30.0                 # secunde: sub asta, alt proces chiar lucreaza


def _provider_setting_was_saved():
    """True doar daca profilul are EXPLICIT id-ul in settings.xml (alegere anterioara).

    Pe o instalare noua getSetting cade pe default-ul din resources/settings.xml ('0'),
    imposibil de distins de un user v1 cu Trakt (tot 0) -> fara testul asta am muta
    TOATE instalariile noi pe Trakt. Fail-safe: daca nu pot dovedi o alegere
    anterioara, NU renumar (default-ul nou e oricum Kodi (Local))."""
    try:
        from resources.lib.core.config import _get_settings_dict
        return 'watched_status_provider' in _get_settings_dict()
    except Exception:
        return False


def _provider_claim_state(_win):
    """'' (liber) | 'done' | timestamp (secunde) al claim-ului in curs."""
    if _win is None:
        return ''
    try:
        return _win.getProperty(_PROVIDER_INDEX_CLAIM) or ''
    except Exception:
        return ''


def _provider_claim_age(_claim):
    """Varsta claim-ului in secunde; None daca valoarea nu e un timestamp."""
    try:
        import time as _t
        return _t.time() - float(_claim)
    except Exception:
        return None


def _provider_index_remap_once():
    """Un singur pas de remapare v1 -> v2 (vezi contractul de mai sus)."""
    # 1. Persistent stamp or session 'done' claim: already remapped.
    if (ADDON.getSetting(_PROVIDER_INDEX_STAMP) or '') == 'true':
        return
    _win = None
    try:
        import xbmcgui
        _win = xbmcgui.Window(10000)
    except Exception:
        _win = None
    _claim = _provider_claim_state(_win)
    if _claim == 'done':
        return
    # 2. Another process remapping now: wait briefly, do not double-remap.
    if _claim:
        _age = _provider_claim_age(_claim)
        if _age is not None and _age < _PROVIDER_INDEX_CLAIM_STALE:
            for _ in range(10):
                try:
                    xbmc.sleep(150)
                except Exception:
                    pass
                if _provider_claim_state(_win) == 'done':
                    return
                if (ADDON.getSetting(_PROVIDER_INDEX_STAMP) or '') == 'true':
                    return
            return
    # 3. No saved choice: XML default is already Local, just stamp.
    if not _provider_setting_was_saved():
        _provider_index_stamp(_win)
        _provider_index_claim_done(_win)
        return
    # 4. Renumber: stamp first (reverse order would double-remap), claim before.
    if _win is not None:
        try:
            import time as _t
            _win.setProperty(_PROVIDER_INDEX_CLAIM, str(_t.time()))
        except Exception:
            pass
    try:
        _provider_index_stamp(_win)
        _provider_index_renumber()
    finally:
        # 'done' only now (waiters must see the renumbered value).
        _provider_index_claim_done(_win)


def _provider_index_renumber():
    """Traducerea propriu-zisa a numarului: v1 -> v2 (Local pentru gunoi)."""
    try:
        _raw = ADDON.getSetting('watched_status_provider') or ''
    except Exception:
        _raw = ''
    try:
        _old = int(_raw)
    except Exception:
        _old = None
    if _old is not None and 0 <= _old <= 4:
        _name = _PROVIDERS_V1[_old]
    else:
        _name = 'local'
        # Corrupt/out-of-range value: log once, fall back to Local (no noise if empty).
        if _old is not None or str(_raw).strip() != '':
            try:
                xbmc.log('[TMDb Movies] Provider index %s: %r -> Kodi (Local).'
                         % ('out of range' if _old is not None else 'corrupt', _raw),
                         xbmc.LOGWARNING)
            except Exception:
                pass
    try:
        _new = PROVIDERS_ALL.index(_name)
    except Exception:
        _new = 0
    if _old == _new:
        return
    try:
        ADDON.setSetting('watched_status_provider', str(_new))
    except Exception as _e:
        try:
            xbmc.log('[TMDb Movies] Provider index remap write failed: %s' % _e, xbmc.LOGWARNING)
        except Exception:
            pass
        return
    try:
        xbmc.log('[TMDb Movies] Provider index remap: %s -> %s (Kodi (Local)=0).' % (_old, _new),
                 xbmc.LOGINFO)
    except Exception:
        pass


def _provider_index_stamp(_win):
    """Stampila persistenta (supravietuieste restartului lui Kodi) - se scrie PRIMA."""
    try:
        ADDON.setSetting(_PROVIDER_INDEX_STAMP, 'true')
    except Exception:
        pass


def _provider_index_claim_done(_win):
    """Marcheaza claim-ul din sesiunea curenta ca terminat."""
    if _win is not None:
        try:
            _win.setProperty(_PROVIDER_INDEX_CLAIM, 'done')
        except Exception:
            pass


def _migrate_provider_index():
    """Remapul lazy, o singura data per proces (si per profil).

    NU se apeleaza explicit nicaieri: _get_provider_raw() e singurul cititor al
    setarii si e folosit de monitor la boot (inainte de orice click al userului)
    plus de orice plugin/context script -> acoperire totala, cost zero dupa prima
    citire (un boolean de modul). Lock-ul se ia doar pe miss, niciodata pe hot path."""
    global _provider_index_migrated
    if _provider_index_migrated:
        return
    with _provider_index_lock:
        if _provider_index_migrated:
            return
        try:
            _provider_index_remap_once()
        except Exception as _e:
            try:
                xbmc.log('[TMDb Movies] Provider index remap failed: %s' % _e, xbmc.LOGWARNING)
            except Exception:
                pass
        _provider_index_migrated = True


def _get_provider_raw():
    # Ordinea de pe disc e cea din _PROVIDERS_V1 pana la remapul one-time (lazy, aici).
    _migrate_provider_index()
    # Missing/bad value -> 'local' (only provider that cannot be dead).
    try:
        idx = int(ADDON.getSetting('watched_status_provider') or '')
    except Exception:
        idx = 0
    return PROVIDERS_ALL[idx] if 0 <= idx <= 4 else 'local'

def clear_cache():
    """No-op pastrat pentru compatibilitate (nu mai exista cache de invalidat)."""
    pass

# Defer flag: fast-cache invalidation suppressed during mark dispatch.
_DEFER_CACHE_CLEAR = {'on': False, 'at': 0.0}

# Defer is a time window (<2s), not a flag (RLI reuse would pin it).
_DEFER_WINDOW_S = 60.0


def _defer_active():
    try:
        import time as _t
        return bool(_DEFER_CACHE_CLEAR['on']) and \
            (_t.time() - float(_DEFER_CACHE_CLEAR.get('at') or 0)) < _DEFER_WINDOW_S
    except Exception:
        return False


def _snapshot_upnext():
    """Copieaza listele Up Next din cache, inainte de orice golire.

    Ordinea conteaza: _upnext_ui_sync() si providerii (mark_as_*_internal)
    apeleaza clear_list_fast_cache(). Daca am prelua copia abia la final,
    am porni de la un cache deja gol - si atunci "pastrarea" nu pastreaza
    nimic (masurat: Up Next era cold dupa fiecare marcaj de film).
    """
    try:
        from resources.lib.core.list_render import snapshot_upnext_cache
        _snap = snapshot_upnext_cache()
        return _snap
    except Exception:
        return None


def _submit_upnext_job(min_ts=0.0, watch=True):
    """Hand the Up Next prebuild (+ visible watcher) to the service loop.

    Kodi waits at the end of a plugin invocation for every thread of its
    interpreter, so the mark invocation that spawned these threads stayed
    alive for the whole prebuild plus up to 45 s of watching, blocking the
    reusable invoker and queueing every following listing behind it.
    """
    try:
        from resources.lib.playback import post_stop_prompt as _psp
        return bool(_psp.submit_upnext_job(min_ts, watch=watch))
    except Exception:
        return False


def _rebuild_upnext_after_mark(content_type):
    """Dupa un marcaj de EPISOD, lista Up Next trebuie reconstruita in fundal.

    Cand marchezi un episod din lista de sezoane (context menu -> Browse Season),
    lista Up Next pe care erai nu se mai reimprospateaza: Kodi restaureaza
    containerul din memorie la Back, fara sa re-invoce pluginul. Rezultatul:
    episodul marcat ramane in lista, ca si cum n-ar fi marcat.

    Aici:
      1. reconstruim lista Up Next in fundal (cu datele noi)
      2. pornim un supraveghetor care reimprospateaza Up Next-ul imediat ce
         userul se intoarce la el
    """
    if _is_movie_change(content_type):
        return
    try:
        import time as _t
        # min_ts: wait for the provider daemon's fresh row.
        _min_ts = _t.time() - 0.05
    except Exception:
        _min_ts = 0.0
    # Preferred: the service runs the prebuild and the watcher (own interpreter,
    # the mark invocation returns at once and the invoker stays free).
    if _submit_upnext_job(_min_ts, watch=True):
        return
    try:
        import threading as _th_u
        from resources.lib.core.list_render import _prebuild_both_variants
        _th_u.Thread(target=_prebuild_both_variants, args=(_min_ts,), daemon=True).start()
    except Exception:
        pass
    try:
        import threading as _th_v
        _th_v.Thread(target=_watch_upnext_visible, daemon=True).start()
    except Exception:
        pass


def _watch_upnext_visible(max_wait=45.0):
    """Reimprospateaza lista Up Next cand userul se intoarce la ea.

    Kodi nu re-invoaca pluginul la Back (restaureaza containerul din memorie),
    deci singura cale de a re-randa e un Container.Refresh in momentul in
    care lista Up Next devine vizibila.
    """
    try:
        import time as _t
        import xbmc as _x
    except Exception:
        return
    end = _t.time() + max_wait
    while _t.time() < end:
        try:
            if _x.Monitor().abortRequested():
                return
        except Exception:
            return
        _t.sleep(1.0)
        try:
            _folder = (_x.getInfoLabel('Container.FolderPath') or '').lower()
        except Exception:
            return
        # All Up Next folder modes (tokens from list_render, single source).
        _is_upnext = ('up_next' in _folder or 'upnext' in _folder or 'next_episodes' in _folder)
        try:
            from resources.lib.core.list_render import upnext_variant_from_path as _variant_of
            _is_upnext = bool(_variant_of(_folder))
        except Exception:
            pass
        if _is_upnext:
            try:
                _x.executebuiltin('Container.Refresh')
            except Exception:
                pass
            return


def tmdb_upnext_enabled():
    """True daca lista "TMDb UP NEXT" e activata (setare comutator).

    Unii userii folosesc doar Up Next-ul providerului activ - pentru ei, a doua
    lista inseamna un build de 160 de randuri la fiecare sync, fara rost.
    """
    try:
        from resources.lib.core.config import ADDON
        return (ADDON.getSetting('tmdb_upnext_enabled') or 'true') != 'false'
    except Exception:
        return True


def _is_movie_change(content_type):
    """True daca schimbarea e pe un FILM (nu pe un episod de serial).

    Lista Up Next e despre episoade de serial, deci un film marcat nu o
    schimba. Invalidarea globala o stergea oricum, iar deschiderea ei dupa
    aceea reconstruia tot (masurat: 13.8s de BusyDialog pe Android).
    """
    try:
        return str(content_type or '').lower() in ('movie', 'movies', 'film')
    except Exception:
        return False


def _invalidate_fast_cache(defer=False, keep_upnext=False, snap=None):
    """Invalideaza listele din fast cache (RAM) dupa o schimbare de watched status.

    Doar LISTELE: metadatele (titluri/ploturi/sezoane) nu se schimba cind
    marchezi un episod vazut, iar pastrarea lor face refresh-ul de Up Next
    instant in loc de re-constructie completa din TMDb.

    defer=True: se invalideaza TOT, dar se PASTREAZA listele Up Next peste
    invalidare (si apoi se rescriu inapoi). De ce:

    - Daca nu s-ar invalida nimic, listele ar continua sa arate starea de
      dinaintea marcajului, deci bifa de vizionat ar intarzia pana la
      urmatoarea invalidare (in practica: pana la sync-ul automat, ~30s).
    - Daca s-ar invalida tot, Up Next (160 de randuri) s-ar reconstrui de la
      zero la intoarcerea din player -> container negru cu BusyDialog.

    Pastrand doar Up Next, celelalte liste se reconstruiesc (bifa apare
    imediat) iar Up Next randeaza instant din cache. Corectitudinea e
    asigurata oricum de carpe-ul de 30s din tmdb_api, care ignora cache-ul
    dupa acel interval si reconstruieste din DB.

    keep_upnext=True: cache-ul Up Next nu se atinge deloc. Se foloseste la
    marcajele de FILM - lista Up Next e despre episoade de serial, deci un
    film marcat nu o schimba, iar invalidarea globala o stergea oricum.
    """
    # Fully-watched set always cleared (derived from the just-changed DB).
    try:
        clear_fully_watched_cache()
    except:
        pass
    _snap = snap if snap else None
    _defer = bool(defer or _defer_active())
    if _defer and not keep_upnext:
        # Mark list stale (served briefly; tmdb_api cap guarantees correctness).
        # Not for movies: Up Next lists episodes only, so its cache stays valid.
        try:
            import time as _t
            import xbmcgui as _xg
            _xg.Window(10000).setProperty('tmdbmovies.upnext_stale_since', str(_t.time()))
        except Exception:
            pass
    if keep_upnext and not _snap:
        # Keep Up Next across invalidation (snapshot taken before workers run).
        _snap = _snapshot_upnext()
        if not _snap:
            # Cache already empty: rebuild in the service (fresh data); the
            # mark invocation must not keep a prebuild thread alive.
            if not _submit_upnext_job(0.0, watch=False):
                try:
                    import threading as _th_r
                    from resources.lib.core.list_render import _prebuild_both_variants
                    _th_r.Thread(target=_prebuild_both_variants, daemon=True).start()
                except Exception:
                    pass
    try:
        from resources.lib.core.cache import clear_list_fast_cache
        # stale_ok: old list renders instantly, tick patched at render (30s cap).
        clear_list_fast_cache(force=_defer, stale_ok=_defer, keep_upnext=keep_upnext)
    except:
        pass
    if _snap:
        try:
            from resources.lib.core.list_render import restore_upnext_cache
            restore_upnext_cache(_snap)
        except Exception:
            pass

def _on_home_widget():
    try:
        return 'tmdbmovies' not in xbmc.getInfoLabel('Container.PluginName')
    except:
        return True

def widget_refresh_enabled():
    """True doar pe skinurile moderne (Settings > Skin Compatibility = Arctic Fuse 3).

    Widgeturile de pe Home se reincarca prin `UpdateLibrary(video,special://skin/foo)`
    - un path fals, care nu scaneaza nimic, dar declanseaza evenimentul de library
    update pe care skinurile moderne il asculta. Pe Estuary (varianta implicita)
    widgeturile sunt plugin paths obisnuite si se re-citesc singure la intrare,
    iar apelul nu face decat o scanare inutila:
      `Process directory 'special://skin/foo' does not exist - skipping scan.`
    Deci il facem doar cine are nevoie de el, nu pe orice skin.
    """
    try:
        return (ADDON.getSetting('skin_type') or '0') == '1'
    except Exception:
        return False


def widget_refresh():
    """Reincarca widgeturile din skin (doar pe skin modern - vezi mai sus)."""
    if not widget_refresh_enabled():
        return False
    try:
        xbmcgui.Window(10000).setProperty('tmdbmovies.last_widget_refresh', str(time.time()))
    except:
        pass
    try:
        xbmc.executebuiltin('UpdateLibrary(video,special://skin/foo)')
    except:
        pass
    return True


def widget_refresh_after(delay=2.5):
    """Refresh al widgeturilor de pe Home DUPA ce lista activa s-a re-randat.

    Container.Refresh (ce face refresh_ui intr-o lista a addonului) atinge doar
    containerul curent: widgeturile de pe Home pastreaza ListItem-ul vechi, cu
    cerc de resume, pana le re-citeste skin-ul. Dupa "Delete Resume" deja din
    lista, widgetul arata in continuare progresul sters.

    Blocheaza apelantul (scriptul RunPlugin, nu GUI-ul): un thread daemon ar
    muri odata cu interpretorul, iar UpdateLibrary nu s-ar mai executa. In
    schimb, cat timp asteptam aici, traieste si thread-ul care face
    Container.Refresh, deci lista se re-randeaza sigur.

    Intarzierea + garzile evita exact race-ul documentat: UpdateLibrary in
    aceeasi secunda cu Container.Refresh a produs crash in CDirectoryCache.
    """
    # Estuary has no widgets to reload (skip the pointless 2.5s wait).
    if not widget_refresh_enabled():
        return
    try:
        mon = xbmc.Monitor()
        _waited = 0.0
        while _waited < delay:
            if mon.abortRequested():
                return
            xbmc.sleep(200)
            _waited += 0.2
        if xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
            return
        for _ in range(80):
            if mon.abortRequested():
                return
            if (not xbmc.getCondVisibility('System.HasModalDialog')
                    and not xbmc.getCondVisibility('Container.IsUpdating')):
                break
            xbmc.sleep(100)
        else:
            return
        try:
            _stamp = float(xbmcgui.Window(10000).getProperty('tmdbmovies.last_widget_refresh') or 0)
        except Exception:
            _stamp = 0.0
        if time.time() - _stamp < 5.0:
            return
        widget_refresh()
    except Exception:
        pass

def refresh_ui():
    try:
        if _on_home_widget():
            widget_refresh()
        else:
            xbmc.executebuiltin('Container.Refresh')
    except:
        pass

_PREBUILD = {'busy': False, 'pending': False}


def _upnext_row_updated_stamp():
    """Timestamp-ul ultimei rescrieri de rand Up Next (sau 0)."""
    try:
        import xbmcgui as _xg
        return float(_xg.Window(10000).getProperty('tmdbmovies.upnext_row_updated') or 0)
    except Exception:
        return 0.0


def _prebuild_upnext_cache(container_path='', min_ts=0.0, warm_only=False, variant=None,
                           allow_pending=True):
    """Construieste lista Up Next noua in fast cache, fara GUI.

    Rulat intr-un thread de fundal la stop: cand userul inchide dialogul de binge,
    refreshul gaseste hit si randeaza in ~250ms in loc sa reconstruiasca tot.

    min_ts: asteapta ca daemonii de avansare sa fi scris randul nou (ei marcheaza
    tmdbmovies.upnext_row_updated la intrare), altfel am construi lista vechea.
    Nu ghicem ce lista e vizibila: in timpul redarii Container.FolderPath este
    GOL, deci ne uitam la ultima lista Up Next randata (tmdbmovies.upnext_view).
    """
    variant = variant or ''
    _own_busy = False
    try:
        if variant:
            pass
        elif container_path and 'plugin.video.tmdbmovies' in container_path.lower():
            variant = 'tmdb' if 'mode=tmdb_up_next' in container_path.lower() else 'provider'
        else:
            import xbmcgui as _xg
            variant = _xg.Window(10000).getProperty('tmdbmovies.upnext_view') or ''
    except Exception:
        variant = ''
    if variant not in ('tmdb', 'provider'):
        # Always build Up Next (a movie mark's global invalidation cost 14.5s).
        try:
            from resources.lib.core.utils import log
            _path = container_path or '(gol)'
            _v = ''
            try:
                import xbmcgui as _xg
                _v = _xg.Window(10000).getProperty('tmdbmovies.upnext_view') or '(gol)'
            except Exception:
                pass
            # Last user variant from settings beats a wrong guess (8.7s rebuild).
            try:
                from resources.lib.core.list_render import get_last_upnext_variant
                _last = get_last_upnext_variant()
            except Exception:
                _last = ''
            variant = _last if _last in ('tmdb', 'provider') else 'provider'
            log(f"[UP NEXT] varianta necunoscuta (path={_path}, upnext_view={_v}) - "
                f"construim lista Up Next varianta '{variant}'")
        except Exception:
            variant = 'provider'
    try:
        if min_ts:
            import time as _t
            # 8s cap (mark path writes synchronously; cap covers daemon fallback).
            _cap = 8.0
            _end = _t.time() + _cap
            while _upnext_row_updated_stamp() < min_ts and _t.time() < _end:
                _t.sleep(0.1)
            if _upnext_row_updated_stamp() < min_ts:
                try:
                    from resources.lib.core.utils import log
                    log(f"[UP NEXT] min_ts: plafon {int(_cap)}s atins, stampul de rescriere a "
                        f"randului e tot mai vechi (stamp={_upnext_row_updated_stamp():.2f}, "
                        f"tinta={min_ts:.2f}) - build-ul poate citi randuri vechi")
                except Exception:
                    pass
        params = {'use_tmdb': 'true'} if variant == 'tmdb' else {}
        from resources.lib.api import tmdb_api
        # warm_only: caches only, never touch the busy flags.
        if warm_only:
            tmdb_api.get_next_episodes(params, warm_only=True)
            return True
        if _PREBUILD['busy']:
            # allow_pending=False: opportunistic caller (no duplicate builds).
            if allow_pending:
                _PREBUILD['pending'] = True
            return False
        _PREBUILD['busy'] = True
        _own_busy = True
        try:
            import xbmcgui as _xg
            _xg.Window(10000).setProperty('tmdbmovies.prebuild_busy', 'true')
        except Exception:
            pass
        # Defer build while TV searches/prepares (GUI starvation wedges the player).
        try:
            import xbmcgui as _xgd
            import time as _td
            _wait_deadline = _td.time() + 60.0
            while _td.time() < _wait_deadline:
                _wd = _xgd.Window(10000)
                if (_wd.getProperty('tmdbmovies.searching') != '1'
                        and _wd.getProperty('tmdbmovies.play_resolving') != '1'):
                    break
                _td.sleep(0.4)
        except Exception:
            pass
        # Pre-render runs on all devices (renders are ~200ms cache hits).
        try:
            from resources.lib.core.utils import log
            _last_ms = float(tmdb_api.get_last_next_build_ms() or 0)
            log(f"[UP NEXT] pre-randare pornita (varianta {variant}, ultimul build {_last_ms:.0f}ms)")
        except Exception:
            pass
        # Real render running: wait for its cache instead of building parallel.
        while True:
            _PREBUILD['pending'] = False
            # Variant already rebuilt post-mark: a second build is wasted work.
            _tgt_pre = 0.0
            _built_at = None
            try:
                from resources.lib.core.cache import upnext_stale_since as _rss_pre, \
                    upnext_cache_built_at as _rba_pre
                _tgt_pre = _rss_pre()
                _built_at = _rba_pre
            except Exception:
                _tgt_pre, _built_at = 0.0, None
            if _tgt_pre > 0 and _built_at is not None and _built_at(variant) >= _tgt_pre:
                try:
                    from resources.lib.core.utils import log
                    log(f"[UP NEXT] pre-randare sarita (varianta {variant} deja rescrisa dupa marcaj)")
                except Exception:
                    pass
                return True
            tmdb_api.get_next_episodes(params, cache_only=True)
            if not _PREBUILD['pending']:
                break
        # Re-render only corrects the stale list; no mark = nothing to fix.
        try:
            from resources.lib.core.cache import upnext_stale_since as _read_ss
            _ss = _read_ss()
        except Exception:
            _ss = 0.0
        if not (_ss > 0):
            try:
                from resources.lib.core.utils import log
                log(f"[UP NEXT] pre-randare gata, dar nu s-a marcat nimic - fara re-randare (varianta {variant})")
            except Exception:
                pass
            return True

        # At stop the safety pass owns the refresh (waits for this build).
        try:
            import time as _tp
            import xbmcgui as _xgp
            _pend = float(_xgp.Window(10000).getProperty('tmdbmovies.stop_refresh_pending') or 0)
        except Exception:
            _pend = 0.0
        if _pend and (_tp.time() - _pend) < 90.0:
            try:
                from resources.lib.core.utils import log
                log(f"[UP NEXT] re-randare lasata safety pass-ului de la stop (varianta {variant})")
            except Exception:
                pass
            return True

        # Stale-while-revalidate: settle delay + player._safety_refresh guards.
        try:
            from resources.lib.core.cache import UP_NEXT_STALE_MAX_S as _STALE_MAX
        except Exception:
            _STALE_MAX = 30.0
        try:
            import time as _t
            import xbmc as _x
            # 0. Visible list is not Up Next: nothing for this re-render to correct.
            try:
                _folder = (_x.getInfoLabel('Container.FolderPath') or '').lower()
            except Exception:
                _folder = ''
            # Repair path for a list corrupted in the media re-init window.
            _settle = _t.time() + 2.0
            while _t.time() < _settle:
                try:
                    if _x.Monitor().abortRequested():
                        return True
                except Exception:
                    pass
                _t.sleep(0.2)
            # 2. Asteptam ca containerul sa se linisteasca (max 3s).
            _end = _t.time() + 3.0
            while _t.time() < _end:
                try:
                    if _x.Monitor().abortRequested():
                        return True
                except Exception:
                    pass
                try:
                    if not _x.getCondVisibility('Container.IsUpdating'):
                        break
                except Exception:
                    break
                _t.sleep(250)
            # 3. Still updating: old list beats a corrupt container.
            try:
                if _x.getCondVisibility('Container.IsUpdating'):
                    from resources.lib.core.utils import log
                    log("[UP NEXT] container inca in update, renunt la re-randare")
                    return True
            except Exception:
                pass
        except Exception:
            return True
        try:
            import xbmcgui as _xg
            _xg.Window(10000).clearProperty('tmdbmovies.upnext_stale_since')
        except Exception:
            pass
        try:
            from resources.lib.core.utils import log
            log("[UP NEXT] lista rescinsa in fundal, re-randare instant")
        except Exception:
            pass
        try:
            _upnext_refresh_now()
        except Exception:
            pass
        return True
    except Exception as e:
        try:
            from resources.lib.core.utils import log
            log(f"[UP NEXT] pre-randare esuita: {e}")
        except Exception:
            pass
        return False
    finally:
        if _own_busy:
            _PREBUILD['busy'] = False
            try:
                import xbmcgui as _xg
                _xg.Window(10000).clearProperty('tmdbmovies.prebuild_busy')
            except Exception:
                pass


def _upnext_refresh_now():
    """Singura poarta de re-randare a listelor Up Next dupa o scriere in DB.

    Fiecare provider si fiecare lista are propriul '_trigger_ui_refresh' cu
    guards usor diferite -> aceeasi poarta, ca sa nu se suprapuna si sa stim
    exact cand s-a re-randat. Stamp-ul se scrie DOAR dupa un Container.Refresh
    real: altfel gardele din player (cel de 10s din monitor si cel de 2s din
    safety pass) credeau lista proaspata si nu o mai re-randau.
    """
    try:
        import xbmcgui
        import time
        _w = xbmcgui.Window(10000)
        # Signal for player pre-render: cache may now hold fresh data.
        try:
            _w.setProperty('tmdbmovies.upnext_row_updated', str(time.time()))
        except Exception:
            pass
        # Guards first: modal dialog/player open means render nothing now.
        try:
            _b = float(_w.getProperty('tmdbmovies.binge_open') or 0)
        except Exception:
            _b = 0.0
        if _b > 0 and time.time() - _b < 120:
            return False
        try:
            if xbmc.getCondVisibility('Window.IsActive(fullscreenvideo)'):
                return False
        except Exception:
            pass
        # Just stopped: the player safety pass owns the re-render.
        try:
            _stop_pend = float(_w.getProperty('tmdbmovies.stop_refresh_pending') or 0)
        except Exception:
            _stop_pend = 0.0
        if _stop_pend and time.time() - _stop_pend < 90.0:
            return False
        try:
            if xbmc.getCondVisibility('System.HasModalDialog'):
                # Modal open: schedule a retry instead of rendering behind it.
                try:
                    _schedule_pending_refresh()
                    _notify_upnext_refresh_pending()
                except Exception:
                    pass
                return False
        except Exception:
            pass
        if _on_home_widget():
            # Home/other addon container: skin widgets need UpdateLibrary.
            if xbmc.getInfoLabel('Container.FolderPath'):
                return False
            widget_refresh()
            return False
        _cp = xbmc.getInfoLabel('Container.FolderPath') or ''
        if _cp and 'plugin.video.tmdbmovies' not in _cp.lower():
            return False
        # Container already loading: it reads the fresh cache at the end.
        try:
            if xbmc.getCondVisibility('Container.IsUpdating'):
                return False
        except Exception:
            pass
        xbmc.executebuiltin('Container.Refresh')
        _w.setProperty('tmdbmovies.last_upnext_refresh', str(time.time()))
        return True
    except Exception:
        return False

_PENDING_REFRESH = {'ts': 0.0}


def _schedule_pending_refresh():
    """Reincearca refreshul dupa ce dialogul modal se inchide.

    Garda System.HasModalDialog din _upnext_refresh_now() renunta definitiv;
    aici programam o re-incercare (max 30s, abort-aware). Deduplicare: doua
    apeluri in aceeasi fereastra modala nu pornesc doua thread-uri.
    """
    import time as _t
    import threading as _th
    try:
        if (_t.time() - float(_PENDING_REFRESH.get('ts') or 0)) < 5.0:
            return False
    except Exception:
        pass
    _PENDING_REFRESH['ts'] = _t.time()

    def _wait():
        import time as _t2
        from resources.lib.core.config import kodi_abort_requested as _abort
        end = _t2.time() + 30.0
        while _t2.time() < end:
            try:
                if _abort():
                    return
            except Exception:
                return
            try:
                import xbmc as _x
                if not _x.getCondVisibility('System.HasModalDialog'):
                    break
            except Exception:
                break
            _t2.sleep(0.5)
        # Dialog just closed: let the GUI dismantle it before re-rendering.
        _t2.sleep(1.0)
        try:
            import xbmc as _x2
            if _x2.getCondVisibility('System.HasModalDialog'):
                return
        except Exception:
            pass
        try:
            _upnext_refresh_now()
        except Exception:
            pass

    _th.Thread(target=_wait, daemon=True).start()
    return True


def _notify_upnext_refresh_pending():
    """Anunta userul ca lista se va reimprospata la inchiderea dialogului."""
    try:
        import xbmcgui
        _w = xbmcgui.Window(10000)
        if _w.getProperty('tmdbmovies.upnext_refresh_pending_notified') == 'true':
            return
        _w.setProperty('tmdbmovies.upnext_refresh_pending_notified', 'true')
        try:
            _color = get_color()
        except Exception:
            _color = 'FF6AFB92'
        xbmcgui.Dialog().notification(
            '[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]',
            '[B][COLOR %s]Up Next[/COLOR][/B] refreshes when you close this dialog' % _color,
            os.path.join(ADDON_PATH, 'icon.png'), 4000, False)
    except Exception:
        pass


def browse_command(url):
    try:
        if _on_home_widget():
            return 'ActivateWindow(Videos,%s,return)' % url
    except:
        pass
    return 'Container.Update(%s)' % url

# Canonical enum order (contract with disk; remap required to change).
PROVIDERS_ALL = ('local', 'trakt', 'mdblist', 'simkl', 'punchplay')
# Tintele ONLINE (fanout), derivate - fara al doilea tuplu hardcodat.
PROVIDERS_ONLINE = tuple(p for p in PROVIDERS_ALL if p != 'local')

_WATCHED_MARK_PROVIDERS = PROVIDERS_ONLINE  # tintte ONLINE (fanout)
# Local is not a fanout target; dispatch adds it explicitly when requested.

# Provider colors live in config (single source; alias kept for imports).
from resources.lib.core.config import PROVIDER_COLORS as _CFG_PROVIDER_COLORS, PROVIDER_ICONS as _CFG_PROVIDER_ICONS, provider_title as _cfg_provider_title

_WATCHED_MARK_COLORS = {p: _CFG_PROVIDER_COLORS[p] for p in ('trakt', 'mdblist', 'simkl', 'punchplay', 'local')}

_WATCHED_MARK_LABELS = {
    'trakt': _cfg_provider_title('trakt'),
    'mdblist': _cfg_provider_title('mdblist'),
    'simkl': _cfg_provider_title('simkl'),
    'punchplay': _cfg_provider_title('punchplay'),
    'local': _cfg_provider_title('local'),
}

_WATCHED_MARK_TOGGLES = {
    'trakt': 'watched_mark_trakt',
    'mdblist': 'watched_mark_mdblist',
    'simkl': 'watched_mark_simkl',
    'punchplay': 'watched_mark_punchplay',
    'local': 'watched_mark_local',
}


# Starea 'nu am putut citi' a providerului activ, pentru ultima verificare.
_PROVIDER_UNKNOWN = {'list': []}


def _connected_mark_providers():
    """Providerii la care putem salva marcaje.

    Distinge TREI stari, nu doua:
      - conectat: tokenul a fost citit si exista
      - neconectat: tokenul a fost citit si NU exista (userul n-a conectat)
      - NECUNOSCUT: citirea a ARUNCAT o exceptie (de ex. in fereastra de
        update a addonului, cand xbmcaddon.Addon e temporar invalid)

    Diferenta conteaza: "necunoscut" NU e "neconectat". In fereastra de
    update, orice setare care nu e declarata in settings.xml cade pe
    xbmcaddon.Addon si arunca "Unknown addon id" -> tokenul parea gol ->
    addonul credea ca providerul e deconectat si afisa un dialog inselator
    la pornire. Acum starea e raportata corect si nu se prompt-eaza nimic.
    """
    connected = ['local']  # local: mereu conectat (nicio retea, zero pop-up)
    unknown = []
    try:
        from resources.lib.api import trakt_api
        if trakt_api.get_trakt_token():
            connected.append('trakt')
    except Exception:
        unknown.append('trakt')
    try:
        from resources.lib.providers import mdblist
        if mdblist.is_authenticated():
            connected.append('mdblist')
    except Exception:
        unknown.append('mdblist')
    try:
        from resources.lib.providers import simkl
        if simkl.is_authenticated():
            connected.append('simkl')
    except Exception:
        unknown.append('simkl')
    try:
        from resources.lib.providers import punchplay
        if punchplay.is_authenticated():
            connected.append('punchplay')
    except Exception:
        unknown.append('punchplay')
    try:
        from resources.lib.core.cache import _PROVIDER_UNKNOWN
        _PROVIDER_UNKNOWN['list'] = unknown
    except Exception:
        pass
    return connected


def _mark_targets():
    try:
        mode = ADDON.getSetting('watched_mark_mode') or '0'
    except Exception:
        mode = '0'
    if mode not in ('1', '2'):
        return None
    connected = _connected_mark_providers()
    if mode == '1':
        targets = list(connected)
    else:
        targets = []
        for prov in connected:
            try:
                if ADDON.getSetting(_WATCHED_MARK_TOGGLES[prov]) == 'true':
                    targets.append(prov)
            except Exception:
                pass
    prov = _get_provider_raw()
    if prov in connected and prov not in targets:
        targets.append(prov)
    # Stable order; 'local' may be in targets (separate dispatch path).
    return [p for p in PROVIDERS_ALL if p in targets]


_PROVIDER_LABELS = {'trakt': 'Trakt', 'mdblist': 'MDBList', 'simkl': 'Simkl', 'punchplay': 'PunchPlay', 'local': 'Kodi (Local)'}
_PROVIDER_COLORS = {'trakt': 'pink', 'mdblist': 'lightskyblue', 'simkl': 'mediumpurple', 'punchplay': 'FFFF6600', 'local': 'FFF70D1A'}


def _run_provider_auth(prov):
    try:
        if prov == 'trakt':
            from resources.lib.api.trakt_api import trakt_auth
            trakt_auth()
        elif prov == 'mdblist':
            from resources.lib.providers.mdblist_api import mdblist_auth
            mdblist_auth()
        elif prov == 'simkl':
            from resources.lib.providers.simkl_api import simkl_auth
            simkl_auth()
        elif prov == 'punchplay':
            from resources.lib.providers.punchplay_api import punchplay_auth
            punchplay_auth()
        else:
            return
    except Exception:
        pass


def _prompt_enabled():
    """Opt-out pentru dialogul de provider deconectat. Default = True (comportament actual)."""
    try:
        return (ADDON.getSetting('watched_provider_prompt') or 'true') != 'false'
    except Exception:
        return True


_PROVIDER_RETRY_DELAY_S = 15
_PROVIDER_RECHECK_DONE = {'ts': 0.0}


def _schedule_provider_recheck():
    """Reverifica providerul activ peste ~15s, o singura data la 5 minute.

    Fereastra de update a addonului dura cateva secunde. Daca atunci tokenul
    n-a putut fi citit, nu e un semn ca providerul e deconectat - de aceea
    verificam din nou, inainte de a spune ceva userului.
    """
    try:
        import time as _t
        now = _t.time()
        if now - float(_PROVIDER_RECHECK_DONE.get('ts') or 0) < 300:
            return
        _PROVIDER_RECHECK_DONE['ts'] = now
    except Exception:
        return

    def _recheck():
        try:
            import time as _t
            _t.sleep(_PROVIDER_RETRY_DELAY_S)
        except Exception:
            return
        try:
            ensure_active_provider()
        except Exception:
            pass

    try:
        import threading
        threading.Thread(target=_recheck, daemon=True).start()
    except Exception:
        pass


def ensure_active_provider(notify=True, interactive=True):
    # Local: mereu conectat -> zero pop-up la boot. Fix-ul pentru userii fara cont.
    if _get_provider_raw() == 'local':
        return False
    try:
        prov = _get_provider_raw()
    except Exception:
        return False
    try:
        connected = _connected_mark_providers()
    except Exception:
        return False
    if prov in connected:
        return False
    # Unreadable state is not "disconnected": no prompt, retry below.
    try:
        unknown = list(_PROVIDER_UNKNOWN.get('list') or [])
    except Exception:
        unknown = []
    if prov in unknown:
        xbmc.log('[TMDb Movies] Provider check: %s - stare necunoscuta (citire esuata), '
                 'reverific in %ds.' % (prov, _PROVIDER_RETRY_DELAY_S), xbmc.LOGINFO)
        _schedule_provider_recheck()
        return False
    # Target is always Local (never move marks to another account silently).
    fallback = 'local'
    # True = reconnect chosen but failed/cancelled: falls through to Local.
    _reconnect_failed = False
    _prompt = _prompt_enabled()
    xbmc.log('[TMDb Movies] Provider check: activ=%s conectati=%s prompt=%s'
             % (prov, ','.join(connected) or '-', 'on' if _prompt else 'off'), xbmc.LOGINFO)
    if interactive and _prompt:
        try:
            import xbmcgui
            dead_lbl = _PROVIDER_LABELS.get(prov, prov)
            dead_clr = _PROVIDER_COLORS.get(prov, 'yellow')
            new_lbl = _PROVIDER_LABELS.get(fallback, fallback)
            new_clr = _PROVIDER_COLORS.get(fallback, 'yellow')
            # Native yes/no: Yes = reconnect (QR), No/Back/Esc = Local.
            heading = '[B][COLOR %s]%s[/COLOR][/B] [COLOR FFFF4444]is not connected[/COLOR]' % (dead_clr, dead_lbl)
            msg = ('In [B]Settings[/B] > [B]Accounts[/B] the active provider is set to '
                   '[B][COLOR %s]%s[/COLOR][/B], but it is [B][COLOR FFFF4444]not connected[/COLOR][/B].\n'
                   'Watched marks cannot be saved to it.\n'
                   '[COLOR FFCCCCFF]Connect it again, or switch to Kodi (Local)?[/COLOR]') % (dead_clr, dead_lbl)
            yes_lbl = '[COLOR %s]Connect %s now (QR)[/COLOR]' % (dead_clr, dead_lbl)
            no_lbl = '[COLOR %s]Switch to %s[/COLOR]' % (new_clr, new_lbl)
            dlg = xbmcgui.Dialog()
            try:
                _yes = dlg.yesno(heading, msg, nolabel=no_lbl, yeslabel=yes_lbl)
            except TypeError:
                _yes = dlg.yesno(heading, msg)
            if _yes:
                _run_provider_auth(prov)
                try:
                    reconnected = prov in _connected_mark_providers()
                except Exception:
                    reconnected = False
                if reconnected:
                    try:
                        # Canonical PROVIDERS_ALL index (0 would mean Local).
                        ADDON.setSetting('watched_status_provider', str(PROVIDERS_ALL.index(prov)))
                    except Exception:
                        return False
                    try:
                        _invalidate_fast_cache()
                    except Exception:
                        pass
                    if notify:
                        try:
                            xbmcgui.Dialog().notification('[B][COLOR FFFDBD01]Watched Provider[/COLOR][/B]',
                                                          f'Reconnected [B][COLOR {dead_clr}]{dead_lbl}[/COLOR][/B]',
                                                          os.path.join(ADDON_PATH, 'icon.png'), 5000, False)
                        except Exception:
                            pass
                    return True
                # Reconnect failed/cancelled: fall through to Local (never stay dead).
                _reconnect_failed = True
        except Exception:
            pass
    try:
        ADDON.setSetting('watched_status_provider', str(PROVIDERS_ALL.index(fallback)))
    except Exception:
        return False
    try:
        _invalidate_fast_cache()
    except Exception:
        pass
    # Always signal the Local switch (marks stop reaching any account).
    if notify:
        try:
            import xbmcgui
            dead_lbl = _PROVIDER_LABELS.get(prov, prov)
            dead_clr = _PROVIDER_COLORS.get(prov, 'yellow')
            new_lbl = _PROVIDER_LABELS.get(fallback, fallback)
            new_clr = _PROVIDER_COLORS.get(fallback, 'yellow')
            if _reconnect_failed:
                msg = (f'Reconnecting to [B][COLOR {dead_clr}]{dead_lbl}[/COLOR][/B] failed - '
                       f'active provider switched to [B][COLOR {new_clr}]{new_lbl}[/COLOR][/B].')
            else:
                msg = f'[B][COLOR {dead_clr}]{dead_lbl}[/COLOR][/B] disconnected, active provider switched to [B][COLOR {new_clr}]{new_lbl}[/COLOR][/B].'
            xbmcgui.Dialog().notification('[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]', msg, os.path.join(ADDON_PATH, 'icon.png'), 5000, False)
        except Exception:
            pass
    return True


def _split_colored(word, provs):
    n = len(provs)
    base, extra = divmod(len(word), n)
    out = ''
    pos = 0
    for i, p in enumerate(provs):
        ln = base + (1 if i < extra else 0)
        out += '[COLOR %s]%s[/COLOR]' % (_WATCHED_MARK_COLORS[p], word[pos:pos + ln])
        pos += ln
    return out


def mark_menu_label(is_watched):
    targets = _mark_targets()
    if targets is None:
        return None
    ordered = [p for p in _WATCHED_MARK_PROVIDERS if p in targets]
    if not ordered:
        return None
    if is_watched:
        return '[B][COLOR FFE41B17]Mark [/COLOR]%s[/B]' % _split_colored('Unwatched', ordered)
    return '[B][COLOR FF6AFB92]Mark [/COLOR]%s[/B]' % _split_colored('Watched', ordered)


def _fanout_mark(watched, tmdb_id, content_type, season, episode, providers, notify, sync_provider, do_refresh, keep_upnext=False, snap=None):
    targets = [p for p in _WATCHED_MARK_PROVIDERS if p in (providers or [])]
    if not targets:
        return []
    done = []
    lock = threading.Lock()
    # Up Next snapshot now (workers clear the cache inside their marks).
    _upnext_snap = snap if snap else (_snapshot_upnext() if keep_upnext else None)

    def _one(prov):
        try:
            if watched:
                if prov == 'trakt':
                    from resources.lib.providers.trakt_sync import mark_as_watched_internal
                    mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=False, sync_trakt=sync_provider, refresh_ui=False)
                elif prov == 'mdblist':
                    from resources.lib.providers.mdblist_sync import mark_as_watched_internal
                    mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=False, sync_mdblist=sync_provider, refresh_ui=False)
                elif prov == 'simkl':
                    from resources.lib.providers.simkl_sync import mark_as_watched_internal
                    mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=False, sync_simkl=sync_provider, refresh_ui=False)
                else:
                    from resources.lib.providers.punchplay_sync import mark_as_watched_internal
                    mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=False, sync_punchplay=sync_provider, refresh_ui=False)
            else:
                if prov == 'trakt':
                    from resources.lib.providers.trakt_sync import mark_as_unwatched_internal
                    mark_as_unwatched_internal(tmdb_id, content_type, season, episode, notify=False, sync_trakt=sync_provider, refresh_ui=False)
                elif prov == 'mdblist':
                    from resources.lib.providers.mdblist_sync import mark_as_unwatched_internal
                    mark_as_unwatched_internal(tmdb_id, content_type, season, episode, notify=False, sync_mdblist=sync_provider, refresh_ui=False)
                elif prov == 'simkl':
                    from resources.lib.providers.simkl_sync import mark_as_unwatched_internal
                    mark_as_unwatched_internal(tmdb_id, content_type, season, episode, notify=False, sync_simkl=sync_provider, refresh_ui=False)
                else:
                    from resources.lib.providers.punchplay_sync import mark_as_unwatched_internal
                    mark_as_unwatched_internal(tmdb_id, content_type, season, episode, notify=False, sync_punchplay=sync_provider, refresh_ui=False)
            with lock:
                done.append(prov)
        except Exception:
            pass

    workers = [threading.Thread(target=_one, args=(p,), daemon=True) for p in targets]
    for t in workers:
        t.start()
    for t in workers:
        t.join(30)
    _recompute_provider_row(tmdb_id, content_type)
    _refresh_tmdb_up_next(tmdb_id, content_type)
    _verify_tmdb_upnext_heal(tmdb_id, content_type)
    # Order matters: invalidation between UI sync and rebuild.
    try:
        _upnext_ui_sync(preserve_binge=(not do_refresh))
    except Exception:
        pass
    _invalidate_fast_cache(keep_upnext=keep_upnext, snap=_upnext_snap,
                           defer=(not watched))
    try:
        _rebuild_upnext_after_mark(content_type)
    except Exception:
        pass
    ordered_done = [p for p in _WATCHED_MARK_PROVIDERS if p in done]
    if notify:
        import xbmcgui
        _icon = os.path.join(ADDON_PATH, 'icon.png')
        # Single-provider actions (menu-ul providerului sau Custom cu un singur
        # provider online) nu trebuie sa afiseze titlul "All Providers".
        _multi = len(targets) > 1
        _title = '[B][COLOR yellow]All Providers[/COLOR][/B]' if _multi else _cfg_provider_title(targets[0])
        if ordered_done:
            _names = ' + '.join(_WATCHED_MARK_LABELS[p] for p in ordered_done)
            if watched:
                _lbl = '[B]Mark %s[/B]' % _split_colored('Watched', ordered_done)
            else:
                _lbl = '[B]Mark %s[/B]' % _split_colored('Unwatched', ordered_done)
            _msg = ('%s on %s' % (_lbl, _names)) if _multi else _lbl
            xbmcgui.Dialog().notification(_title, _msg, _icon, 5000, False)
        else:
            xbmcgui.Dialog().notification(_title, 'No provider updated', _icon, 5000, False)
    if do_refresh:
        try:
            from resources.lib.core.cache import notify_tvui_rows_changed
            notify_tvui_rows_changed()
        except Exception:
            pass
        refresh_ui()
    return ordered_done


def mark_watched_on_providers(tmdb_id, content_type, season=None, episode=None, providers=None, notify=True, sync_provider=True, do_refresh=True, keep_upnext=False, snap=None):
    return _fanout_mark(True, tmdb_id, content_type, season, episode, providers, notify, sync_provider, do_refresh, keep_upnext=keep_upnext, snap=snap)


def mark_unwatched_on_providers(tmdb_id, content_type, season=None, episode=None, providers=None, notify=True, sync_provider=True, do_refresh=True, keep_upnext=False, snap=None):
    return _fanout_mark(False, tmdb_id, content_type, season, episode, providers, notify, sync_provider, do_refresh, keep_upnext=keep_upnext, snap=snap)

def get_provider():
    return _get_provider_raw()

def is_trakt():
    return _get_provider_raw() == 'trakt'

def is_mdblist():
    return _get_provider_raw() == 'mdblist'

def is_simkl():
    return _get_provider_raw() == 'simkl'

def is_punchplay():
    return _get_provider_raw() == 'punchplay'

def is_local():
    return _get_provider_raw() == 'local'

def get_label():
    return {'trakt': 'Trakt', 'mdblist': 'MDBList', 'simkl': 'Simkl', 'punchplay': 'PunchPlay', 'local': 'Kodi (Local)'}[_get_provider_raw()]

def get_color():
    return _CFG_PROVIDER_COLORS.get(_get_provider_raw(), 'white')

def get_icon():
    return _CFG_PROVIDER_ICONS.get(_get_provider_raw()) or os.path.join(ADDON_PATH, 'resources', 'media', 'tmdb.png')

def get_status_setting():
    # local: id dummy citit cu fallback — afisam mereu "Connected (Local)", nu un setting real.
    return {'trakt': 'trakt_status', 'mdblist': 'mdblist_status', 'simkl': 'simkl_status', 'punchplay': 'punchplay_status', 'local': 'local_status_dummy'}.get(_get_provider_raw(), 'trakt_status')

def get_access_token_setting():
    return {'trakt': 'trakt_access_token', 'mdblist': 'mdblist_access_token', 'simkl': 'simkl_access_token', 'punchplay': 'punchplay_access_token', 'local': 'local_access_token_dummy'}.get(_get_provider_raw(), 'trakt_access_token')

def get_refresh_token_setting():
    return {'trakt': 'trakt_refresh_token', 'mdblist': 'mdblist_refresh_token', 'simkl': 'simkl_access_token', 'punchplay': 'punchplay_refresh_token', 'local': 'local_refresh_token_dummy'}.get(_get_provider_raw(), 'trakt_refresh_token')

def get_source_module():
    prov = _get_provider_raw()
    if prov == 'local':
        return __import__('resources.lib.providers.local_sync', fromlist=['local_sync'])
    if prov == 'punchplay':
        return __import__('resources.lib.providers.punchplay_sync', fromlist=['punchplay_sync'])
    if prov == 'simkl':
        return __import__('resources.lib.providers.simkl_sync', fromlist=['simkl_sync'])
    if prov == 'mdblist':
        return __import__('resources.lib.providers.mdblist_sync', fromlist=['mdblist_sync'])
    return __import__('resources.lib.providers.trakt_sync', fromlist=['trakt_sync'])

def dispatch_mark_watched(tmdb_id, content_type, season=None, episode=None, notify=True, sync_provider=True, do_refresh=True, async_tmdb=False, skip_library_hack=False, defer_cache_clear=False, providers=None):
    _DEFER_CACHE_CLEAR['on'] = bool(defer_cache_clear)
    try:
        import time as _t0
        _DEFER_CACHE_CLEAR['at'] = _t0.time()
    except Exception:
        pass
    _movie_keep = _is_movie_change(content_type)
    # Snapshot BEFORE any provider mark runs: mark_as_watched_internal clears
    # the list cache itself, so a snapshot taken later would be empty.
    _upnext_snap = _snapshot_upnext() if _movie_keep else None
    targets = ([p for p in providers if p in PROVIDERS_ALL]
               if providers is not None else _mark_targets())
    prov = _get_provider_raw()
    # Local is written on a separate path (never lost in All/Custom modes).
    local_pending = False
    if targets is not None and 'local' in targets:
        targets = [p for p in targets if p != 'local']
        local_pending = True
    if prov == 'local' and providers is None:
        local_pending = True
    if targets is None or (targets == [prov] and not local_pending):
        # refresh_ui=False la provider: refresh-ul si notificarea TV UI se fac
        # O SINGURA DATA mai jos, dupa rebuild (altfel ies 2 Container.Refresh).
        if prov == 'local':
            from resources.lib.providers.local_sync import mark_as_watched_internal
            mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=notify, sync_local=sync_provider, refresh_ui=False, skip_library_hack=skip_library_hack)
        elif prov == 'trakt':
            from resources.lib.providers.trakt_sync import mark_as_watched_internal
            mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=notify, sync_trakt=sync_provider, refresh_ui=False, skip_library_hack=skip_library_hack)
        elif prov == 'mdblist':
            from resources.lib.providers.mdblist_sync import mark_as_watched_internal
            mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=notify, sync_mdblist=sync_provider, refresh_ui=False)
        elif prov == 'simkl':
            from resources.lib.providers.simkl_sync import mark_as_watched_internal
            mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=notify, sync_simkl=sync_provider, refresh_ui=False)
        else:
            from resources.lib.providers.punchplay_sync import mark_as_watched_internal
            mark_as_watched_internal(tmdb_id, content_type, season, episode, notify=notify, sync_punchplay=sync_provider, refresh_ui=False)
        _recompute_provider_row(tmdb_id, content_type)
        _refresh_tmdb_up_next(tmdb_id, content_type)
        _verify_tmdb_upnext_heal(tmdb_id, content_type)
        # TMDb Up Next row rewritten synchronously here (async races the render).
        _upnext_ui_sync(preserve_binge=(not do_refresh))
        _invalidate_fast_cache(snap=_upnext_snap, keep_upnext=_movie_keep)
        _rebuild_upnext_after_mark(content_type)
        if do_refresh:
            try:
                from resources.lib.core.cache import notify_tvui_rows_changed
                notify_tvui_rows_changed()
            except Exception:
                pass
            refresh_ui()
        return
    # Fanout online: scriem si local (daca e pending), apoi providerii online.
    if local_pending:
        try:
            from resources.lib.providers.local_sync import mark_as_watched_internal as _local_mark
            _local_mark(tmdb_id, content_type, season, episode, notify=(notify if not targets else False), sync_local=False, refresh_ui=False)
        except Exception:
            pass
    if not targets:
        _recompute_provider_row(tmdb_id, content_type)
        _refresh_tmdb_up_next(tmdb_id, content_type)
        _verify_tmdb_upnext_heal(tmdb_id, content_type)
        _upnext_ui_sync(preserve_binge=(not do_refresh))
        _invalidate_fast_cache(snap=_upnext_snap, keep_upnext=_movie_keep)
        _rebuild_upnext_after_mark(content_type)
        if do_refresh:
            try:
                from resources.lib.core.cache import notify_tvui_rows_changed
                notify_tvui_rows_changed()
            except Exception:
                pass
            refresh_ui()
        return
    mark_watched_on_providers(tmdb_id, content_type, season, episode, providers=targets, notify=notify, sync_provider=sync_provider, do_refresh=do_refresh, keep_upnext=_movie_keep, snap=_upnext_snap)

def dispatch_mark_unwatched(tmdb_id, content_type, season=None, episode=None, sync_provider=True, do_refresh=True, providers=None):
    _movie_keep = _is_movie_change(content_type)
    _upnext_snap = _snapshot_upnext() if _movie_keep else None
    targets = ([p for p in providers if p in PROVIDERS_ALL]
               if providers is not None else _mark_targets())
    prov = _get_provider_raw()
    local_pending = False
    if targets is not None and 'local' in targets:
        targets = [p for p in targets if p != 'local']
        local_pending = True
    if prov == 'local' and providers is None:
        local_pending = True
    if targets is None or (targets == [prov] and not local_pending):
        # refresh_ui=False la provider: refresh-ul si notificarea TV UI se fac
        # O SINGURA DATA mai jos, dupa rebuild (altfel ies 2 Container.Refresh).
        if prov == 'local':
            from resources.lib.providers.local_sync import mark_as_unwatched_internal
            mark_as_unwatched_internal(tmdb_id, content_type, season, episode, sync_local=sync_provider, refresh_ui=False)
        elif prov == 'trakt':
            from resources.lib.providers.trakt_sync import mark_as_unwatched_internal
            mark_as_unwatched_internal(tmdb_id, content_type, season, episode, sync_trakt=sync_provider, refresh_ui=False)
        elif prov == 'mdblist':
            from resources.lib.providers.mdblist_sync import mark_as_unwatched_internal
            mark_as_unwatched_internal(tmdb_id, content_type, season, episode, sync_mdblist=sync_provider, refresh_ui=False)
        elif prov == 'simkl':
            from resources.lib.providers.simkl_sync import mark_as_unwatched_internal
            mark_as_unwatched_internal(tmdb_id, content_type, season, episode, sync_simkl=sync_provider, refresh_ui=False)
        else:
            from resources.lib.providers.punchplay_sync import mark_as_unwatched_internal
            mark_as_unwatched_internal(tmdb_id, content_type, season, episode, sync_punchplay=sync_provider, refresh_ui=False)
        _recompute_provider_row(tmdb_id, content_type)
        _refresh_tmdb_up_next(tmdb_id, content_type)
        _verify_tmdb_upnext_heal(tmdb_id, content_type)
        _upnext_ui_sync(preserve_binge=True)
        _invalidate_fast_cache(snap=_upnext_snap, defer=True,
                                       keep_upnext=_movie_keep)
        _rebuild_upnext_after_mark(content_type)
        if do_refresh:
            try:
                from resources.lib.core.cache import notify_tvui_rows_changed
                notify_tvui_rows_changed()
            except Exception:
                pass
            refresh_ui()
        return
    if local_pending:
        try:
            from resources.lib.providers.local_sync import mark_as_unwatched_internal as _local_unmark
            _local_unmark(tmdb_id, content_type, season, episode, notify=(True if not targets else False), sync_local=False, refresh_ui=False)
        except Exception:
            pass
    if not targets:
        _recompute_provider_row(tmdb_id, content_type)
        _refresh_tmdb_up_next(tmdb_id, content_type)
        _verify_tmdb_upnext_heal(tmdb_id, content_type)
        _upnext_ui_sync(preserve_binge=True)
        _invalidate_fast_cache(snap=_upnext_snap, defer=True,
                                       keep_upnext=_movie_keep)
        _rebuild_upnext_after_mark(content_type)
        if do_refresh:
            try:
                from resources.lib.core.cache import notify_tvui_rows_changed
                notify_tvui_rows_changed()
            except Exception:
                pass
            refresh_ui()
        return
    mark_unwatched_on_providers(tmdb_id, content_type, season, episode, providers=targets, notify=True, sync_provider=sync_provider, do_refresh=do_refresh, keep_upnext=_movie_keep, snap=_upnext_snap)

def dispatch_scrobble(action, tmdb_id, content_type, season, episode, progress, duration_seconds=0, position_seconds=0, watched=None, watched_threshold=None):
    prov = _get_provider_raw()
    if prov == 'local':
        # Without this, Local scrobbles would silently hit the PunchPlay API.
        if action == 'stop':
            # Film scrobble does not change episode Up Next: keep its cache.
            _invalidate_fast_cache(keep_upnext=_is_movie_change(content_type))
        return
    if prov == 'trakt':
        from resources.lib.api.trakt_api import send_trakt_scrobble
        send_trakt_scrobble(action, tmdb_id, content_type, season, episode, progress)
    elif prov == 'mdblist':
        from resources.lib.providers.mdblist_api import MDBListAPI
        api = MDBListAPI()
        if action == 'stop' and (progress or 0) <= 0:
            api.scrobble_clear(content_type, tmdb_id, season, episode, silent_404=True)
        elif action in ('start', 'scrobble', 'resume'):
            api.scrobble_start(content_type, tmdb_id, progress, season, episode)
        elif action == 'pause':
            api.scrobble_pause(content_type, tmdb_id, progress, season, episode)
        elif action == 'stop':
            api.scrobble_stop(content_type, tmdb_id, progress, season, episode)
            # Film scrobble does not change episode Up Next: keep its cache.
            _invalidate_fast_cache(keep_upnext=_is_movie_change(content_type))
    elif prov == 'simkl':
        from resources.lib.providers.simkl_api import SIMKLAPI
        api = SIMKLAPI()
        if action == 'start' or action == 'scrobble':
            api.scrobble_start(content_type, tmdb_id, progress, season, episode)
        elif action == 'pause':
            api.scrobble_pause(content_type, tmdb_id, progress, season, episode)
        elif action == 'stop':
            api.scrobble_stop(content_type, tmdb_id, progress, season, episode)
            # Film scrobble does not change episode Up Next: keep its cache.
            _invalidate_fast_cache(keep_upnext=_is_movie_change(content_type))
    else:
        from resources.lib.providers.punchplay_api import PunchplayAPI, _pp_enqueue
        api = PunchplayAPI()
        if not api.is_authenticated():
            return
        _key = (str(tmdb_id), season, episode)
        if action == 'start':
            _pp_enqueue('start', lambda: api.scrobble_start(content_type, tmdb_id, progress, season, episode))
        elif action == 'scrobble':
            _pp_enqueue('progress', lambda: api.scrobble_progress(content_type, tmdb_id, progress, season, episode, duration_seconds=duration_seconds, position_seconds=position_seconds), coalesce_key=_key)
        elif action == 'pause':
            _pp_enqueue('pause', lambda: api.scrobble_pause(content_type, tmdb_id, progress, season, episode, duration_seconds=duration_seconds, position_seconds=position_seconds))
        elif action == 'resume':
            _pp_enqueue('resume', lambda: api.scrobble_resume(content_type, tmdb_id, progress, season, episode, duration_seconds=duration_seconds, position_seconds=position_seconds))
        elif action == 'stop':
            _pp_enqueue('stop', lambda: api.scrobble_stop(content_type, tmdb_id, progress, season, episode, duration_seconds=duration_seconds, position_seconds=position_seconds, watched=watched, watched_threshold=watched_threshold))
            # Film scrobble does not change episode Up Next: keep its cache.
            _invalidate_fast_cache(keep_upnext=_is_movie_change(content_type))

def _kodi_delete_resume_bookmark(tmdb_id, content_type, season=None, episode=None):
    try:
        content_type = 'tv' if content_type in ('tv', 'episode') else 'movie'
        import glob
        import sqlite3
        db_dir = xbmcvfs.translatePath('special://userdata/Database/')
        dbs = glob.glob(os.path.join(db_dir, 'MyVideos*.db'))
        if not dbs:
            return
        db_path = max(dbs, key=os.path.getmtime)
        conn = sqlite3.connect(db_path, timeout=2)
        cur = conn.cursor()
        params = ['%mode=sources%', '%%tmdb_id=%s%%' % tmdb_id, '%%type=%s%%' % content_type]
        query = ("DELETE FROM bookmark WHERE type=1 AND idFile IN (SELECT idFile FROM files "
                 "WHERE strFilename LIKE ? AND strFilename LIKE ? AND strFilename LIKE ?")
        if content_type == 'tv' and season is not None and episode is not None:
            params += ['%%season=%s%%' % season, '%%episode=%s%%' % episode]
            query += " AND strFilename LIKE ? AND strFilename LIKE ?"
        query += ")"
        cur.execute(query, params)
        conn.commit()
        xbmc.log(f"[TMDb Movies] [RESUME] Bookmark Kodi sters: {cur.rowcount} rand(uri)", xbmc.LOGINFO)
        conn.close()
    except Exception as e:
        xbmc.log(f"[TMDb Movies] [RESUME] Bookmark Kodi stergere error: {e}", xbmc.LOGERROR)

_BOOKMARK_WIPE_PROP = 'tmdbmovies.bookmarks_dirty'

def _wipe_plugin_bookmark_db():
    try:
        import glob
        import sqlite3
        db_dir = xbmcvfs.translatePath('special://userdata/Database/')
        for db_path in glob.glob(os.path.join(db_dir, 'MyVideos*.db')):
            try:
                if os.path.getsize(db_path) == 0:
                    continue
            except:
                continue
            try:
                conn = sqlite3.connect(db_path, timeout=2)
                cur = conn.cursor()
                cur.execute("SELECT idFile FROM files WHERE strFilename LIKE '%plugin.video.tmdbmovies%'")
                ids = [r[0] for r in cur.fetchall()]
                if ids:
                    for _tbl in ('bookmark', 'streamdetails', 'files'):
                        try:
                            cur.executemany("DELETE FROM %s WHERE idFile=?" % _tbl, [(i,) for i in ids])
                        except:
                            pass
                    conn.commit()
                conn.close()
            except:
                pass
    except:
        pass

def wipe_plugin_bookmarks():
    _wipe_plugin_bookmark_db()
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty(_BOOKMARK_WIPE_PROP, 'dirty')
    except:
        pass

def wipe_plugin_bookmarks_followup():
    try:
        import xbmcgui
        if xbmcgui.Window(10000).getProperty(_BOOKMARK_WIPE_PROP) != 'dirty':
            return
    except:
        return
    _wipe_plugin_bookmark_db()
    try:
        import xbmcgui
        xbmcgui.Window(10000).clearProperty(_BOOKMARK_WIPE_PROP)
    except:
        pass

_PROVIDER_PROGRESS_DBS = (
    ('mdblist_sync.db', 'mdblist_playback_progress'),
    ('simkl_sync.db', 'simkl_playback_progress'),
    ('punchplay_sync.db', 'punchplay_playback'),
)


def _delete_provider_playback_rows(tmdb_id, content_type='movie', season=None, episode=None):
    """Sterge randul de resume din tabelele locale ale providerilor (sqlite direct).

    Fara importurile grele ale modulelor *_sync: pe Android fiecare import in
    plus se plateste inainte de refresh-ul listei.
    """
    try:
        import sqlite3
        tid = str(tmdb_id)
        ct = str(content_type or 'movie').lower()
        for db_file, table in _PROVIDER_PROGRESS_DBS:
            db_path = os.path.join(ADDON_DATA_DIR, db_file)
            if not os.path.exists(db_path):
                continue
            conn = None
            try:
                conn = sqlite3.connect(db_path, timeout=2)
                conn.execute("PRAGMA busy_timeout=2000")
                c = conn.cursor()
                if ct == 'movie':
                    c.execute("DELETE FROM %s WHERE tmdb_id=? AND media_type='movie'" % table, (tid,))
                elif season is not None and episode is not None:
                    c.execute("DELETE FROM %s WHERE tmdb_id=? AND media_type='episode' "
                              "AND season=? AND episode=?" % table,
                              (tid, int(season), int(episode)))
                elif season is not None:
                    c.execute("DELETE FROM %s WHERE tmdb_id=? AND media_type='episode' "
                              "AND season=?" % table, (tid, int(season)))
                else:
                    c.execute("DELETE FROM %s WHERE tmdb_id=? AND media_type='episode'" % table,
                              (tid,))
                conn.commit()
            except Exception:
                pass
            finally:
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
    except Exception:
        pass


def remove_progress_local(tmdb_id, content_type='movie', season=None, episode=None):
    """Sterge resume-ul local (instant, fara retea): tabele DB + bookmark Kodi."""
    # Tabela partajata de resume (cercul din liste + dialogul nativ de resume).
    # sqlite direct (modulul usor local_resume), ca sa nu importam trakt_sync inainte de refresh.
    try:
        from resources.lib.core.local_resume import delete_local_progress as _del_progress
        _del_progress(tmdb_id, content_type, season, episode)
    except Exception as e:
        try:
            xbmc.log(f"[TMDb Movies] [RESUME] local progress delete error: {e}", xbmc.LOGERROR)
        except Exception:
            pass
    # Tabelele specifice providerilor (in_progress_movies le citeste direct).
    _delete_provider_playback_rows(tmdb_id, content_type, season, episode)
    # Bookmark Kodi (dialogul nativ de resume nu mai trebuie sa apara la click).
    _kodi_delete_resume_bookmark(tmdb_id, content_type, season, episode)


def remove_progress_remote(tmdb_id, content_type='movie', season=None, episode=None):
    """Sterge resume-ul de pe serverele autorizate (retea).

    Ruleaza DUPA stergerea locala si dupa ce refresh-ul listei a fost pornit,
    ca sa nu tina interfata pe loc cat asteapta raspunsurile serverelor.
    """
    # 1. Server MDBList (daca e autorizat) - 404 = sesiune inexistenta, nu e eroare
    try:
        from resources.lib.providers.mdblist_api import MDBListAPI
        _api = MDBListAPI()
        if _api.is_authenticated():
            _api.scrobble_clear(content_type, tmdb_id, season, episode, silent_404=True)
    except Exception:
        pass
    # 1b. Server Simkl (daca e autorizat)
    try:
        from resources.lib.providers.simkl_api import SIMKLAPI
        _api = SIMKLAPI()
        if _api.is_authenticated():
            _api.playback_remove(content_type, tmdb_id, season, episode)
    except Exception:
        pass
    # 1c. Server PunchPlay (daca e autorizat)
    try:
        from resources.lib.providers.punchplay_api import PunchplayAPI
        _api = PunchplayAPI()
        if _api.is_authenticated():
            _api.playback_remove(content_type, tmdb_id, season, episode)
    except Exception:
        pass
    # 2. Server Trakt + notificarea de final (fara clear de cache global).
    try:
        from resources.lib.api.trakt_api import remove_from_progress
        remove_from_progress(tmdb_id, content_type, season, episode)
    except Exception as e:
        try:
            xbmc.log(f"[TMDb Movies] [RESUME] remote progress delete error: {e}", xbmc.LOGERROR)
        except Exception:
            pass


def dispatch_remove_progress(tmdb_id, content_type='movie', season=None, episode=None, do_refresh=True):
    """Elimina resume-ul: local intai, refresh din cache, apoi serverele.

    Nu se mai goleste cache-ul de liste/metadate: randarea din cache corecteaza
    cercul si meniul Delete Resume din baza locala (list_render._patch_resume_flags),
    iar listele In Progress scot randurile fara resume. Pe Android, rebuild-ul
    complet al listei insemna 5-8s de BusyDialog.
    """
    remove_progress_local(tmdb_id, content_type, season, episode)
    if do_refresh:
        refresh_ui()
    remove_progress_remote(tmdb_id, content_type, season, episode)

def get_watched_counts_map(tmdb_ids):
    """Count-uri pe mai multe seriale, dintr-o singura conexiune (per provider activ).

    None = providerul nu are varianta bulk / citirea a esuat -> apelantul foloseste
    numararea per serial (comportamentul de dinainte).
    """
    try:
        prov = _get_provider_raw()
        if prov == 'local':
            from resources.lib.providers.local_sync import get_watched_counts_map as _m
            return _m(tmdb_ids)
        elif prov == 'punchplay':
            from resources.lib.providers.punchplay_sync import get_watched_counts_map as _m
        elif prov == 'mdblist':
            from resources.lib.providers.mdblist_sync import get_watched_counts_map as _m
        elif prov == 'simkl':
            from resources.lib.providers.simkl_sync import get_watched_counts_map as _m
        elif prov == 'trakt':
            # Trakt did not have a bulk variant: every row opened its own SQLite
            # connection in trakt_api.get_watched_counts (~1.3s for 147 rows).
            from resources.lib.providers import trakt_sync
            try:
                if not os.path.exists(trakt_sync.DB_PATH):
                    return {}
                ids = [str(t) for t in dict.fromkeys(tmdb_ids or []) if str(t)]
                if not ids:
                    return {}
                out = {}
                conn = trakt_sync.get_connection()
                try:
                    c = conn.cursor()
                    for _i in range(0, len(ids), 400):
                        chunk = ids[_i:_i + 400]
                        c.execute("SELECT tmdb_id, COUNT(*) FROM trakt_watched_episodes "
                                  "WHERE tmdb_id IN (%s) GROUP BY tmdb_id" % ','.join(['?'] * len(chunk)),
                                  chunk)
                        for r in c.fetchall():
                            try:
                                out[str(r[0])] = int(r[1] or 0)
                            except Exception:
                                continue
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
                return out
            except Exception:
                return None
        else:
            return None
        return _m(tmdb_ids)
    except:
        return None


# Fully-watched set cached per build (per-row connections cost ~3.4s).
_FULLY_WATCHED_CACHE = {'prov': None, 'ids': None}

_FULLY_WATCHED_TABLES = {
    'local': 'local_fully_watched_shows',
    'punchplay': 'punchplay_fully_watched_shows',
    'mdblist': 'mdblist_fully_watched_shows',
    'simkl': 'simkl_fully_watched_shows',
}


_WATCHED_EP_TABLES = {
    'trakt': 'trakt_watched_episodes',
    'punchplay': 'punchplay_watched_episodes',
    'mdblist': 'mdblist_watched_episodes',
    'simkl': 'simkl_watched_episodes',
    'local': 'local_watched_episodes',
}


def get_watched_episode_keys_bulk(keys):
    """Cheile (tmdb_id, season, episode) deja vizionate, dintr-o SINGURA conexiune.

    `is_episode_watched` deschide o conexiune per apel, iar meniul contextual al
    fiecarui rind Up Next il chema o data: pe un box lent asta era cea mai
    scumpa parte din faza `meniu` (18ms/rind pe Windows, deci mult mai mult pe
    Android). Aici citim tot setul necesar o data, cu aceeasi semantica:
    episod in tabela de vizionate SAU serial complet vizionat.

    Returneaza set de tupluri, sau None daca nu se poate citi (apelantul cade
    pe `is_episode_watched` per rind, adica pe comportamentul de dinainte).
    """
    try:
        prov = _get_provider_raw()
    except Exception:
        return None
    table = _WATCHED_EP_TABLES.get(prov)
    if not table:
        return None
    try:
        import sqlite3
        mod = get_source_module()
        db_path = getattr(mod, 'DB_PATH', '')
        if not db_path or not os.path.exists(db_path):
            return None
        if hasattr(mod, '_ensure_db'):
            try:
                mod._ensure_db()
            except Exception:
                pass
        wanted = []
        for _k in keys or []:
            try:
                wanted.append((str(_k[0]), int(_k[1] or 0), int(_k[2] or 0)))
            except Exception:
                continue
        if not wanted:
            return set()
        ids = sorted({k[0] for k in wanted})
        out = set()
        full_shows = set()
        conn = sqlite3.connect(db_path)
        try:
            c = conn.cursor()
            for _i in range(0, len(ids), 400):
                chunk = ids[_i:_i + 400]
                try:
                    c.execute('SELECT tmdb_id, season, episode FROM %s WHERE tmdb_id IN (%s)'
                              % (table, ','.join(['?'] * len(chunk))), chunk)
                    for _tid, _s, _e in c.fetchall():
                        out.add((str(_tid), int(_s or 0), int(_e or 0)))
                except Exception:
                    continue
            ftable = _FULLY_WATCHED_TABLES.get(prov)
            if ftable:
                try:
                    c.execute('SELECT tmdb_id FROM ' + ftable)
                    full_shows = {str(r[0]) for r in c.fetchall() if r and r[0] is not None}
                except Exception:
                    full_shows = set()
        finally:
            conn.close()
        if full_shows:
            out.update(k for k in wanted if k[0] in full_shows)
        return out
    except Exception:
        return None


def clear_fully_watched_cache():
    _FULLY_WATCHED_CACHE['prov'] = None
    _FULLY_WATCHED_CACHE['ids'] = None


def get_fully_watched_set():
    """Set de tmdb_id marcate complet vizionate, sau None daca nu se poate citi.

    None = apelantul cade pe is_fully_watched_show per serial (comportamentul
    de dinainte). Set gol = serialul nu e complet vizionat.
    """
    prov = None
    try:
        prov = _get_provider_raw()
    except Exception:
        return None
    table = _FULLY_WATCHED_TABLES.get(prov)
    if not table:
        # Trakt nu tine tabel de "complet vizionate" (nu are nevoie de el).
        return None
    if _FULLY_WATCHED_CACHE['prov'] == prov and _FULLY_WATCHED_CACHE['ids'] is not None:
        return _FULLY_WATCHED_CACHE['ids']
    try:
        import sqlite3
        mod = get_source_module()
        db_path = getattr(mod, 'DB_PATH', '')
        if not db_path or not os.path.exists(db_path):
            return None
        if hasattr(mod, '_ensure_db'):
            try:
                mod._ensure_db()
            except Exception:
                pass
        conn = sqlite3.connect(db_path)
        try:
            c = conn.cursor()
            c.execute('SELECT tmdb_id FROM ' + table)
            ids = set(str(r[0]) for r in c.fetchall() if r and r[0] is not None)
        finally:
            conn.close()
        _FULLY_WATCHED_CACHE['prov'] = prov
        _FULLY_WATCHED_CACHE['ids'] = ids
        return ids
    except Exception:
        return None


def is_movie_watched(tmdb_id):
    return get_source_module().is_movie_watched(tmdb_id)

def is_episode_watched(tmdb_id, season, episode):
    return get_source_module().is_episode_watched(tmdb_id, season, episode)

def get_episode_watched_count(tmdb_id):
    """Numar de episoade vizionate pentru un serial (provider-aware, int)."""
    prov = _get_provider_raw()
    if prov == 'local':
        from resources.lib.providers.local_sync import get_watched_episodes_count as _chk
        return _chk(tmdb_id)
    elif prov == 'trakt':
        from resources.lib.providers.trakt_sync import get_episode_watched_count as _chk
        return _chk(tmdb_id)
    elif prov == 'mdblist':
        from resources.lib.providers.mdblist_sync import get_watched_episodes_count as _chk
        return _chk(tmdb_id)
    elif prov == 'simkl':
        from resources.lib.providers.simkl_sync import get_watched_episodes_count as _chk
        return _chk(tmdb_id)
    else:
        from resources.lib.providers.punchplay_sync import get_watched_episodes_count as _chk
        return _chk(tmdb_id)

def get_watched_episodes_set(tmdb_id):
    prov = _get_provider_raw()
    tbl = {'trakt': 'trakt_watched_episodes', 'mdblist': 'mdblist_watched_episodes', 'simkl': 'simkl_watched_episodes', 'punchplay': 'punchplay_watched_episodes', 'local': 'local_watched_episodes'}[prov]
    res = {'set': set(), 'last': None, 'last_at': ''}
    try:
        mod = get_source_module()
        conn = mod.get_connection()
        cur = conn.cursor()
        cur.execute(f"SELECT season, episode, last_watched_at FROM {tbl} WHERE tmdb_id=?", (str(tmdb_id),))
        rows = cur.fetchall()
        conn.close()
        max_at = None
        for r in rows:
            s, e, at = r[0], r[1], r[2]
            if not s or not e:
                continue
            res['set'].add((int(s), int(e)))
            if at:
                if max_at is None or at > max_at[1]:
                    max_at = ((int(s), int(e)), at)
        if max_at:
            res['last'] = max_at[0]
            res['last_at'] = max_at[1]
    except Exception:
        pass
    return res

def get_watched_movies_set_batch(tmdb_ids):
    """Filmele vizonate din providerul activ, intr-un singur query.

    Folosit la randare, ca bifa sa fie corectata fara sa reconstruim lista
    (vezi list_render._patch_watched_flags).
    """
    prov = _get_provider_raw()
    tbl = {'trakt': 'trakt_watched_movies', 'mdblist': 'mdblist_watched_movies',
           'simkl': 'simkl_watched_movies', 'punchplay': 'punchplay_watched_movies',
           'local': 'local_watched_movies'}.get(prov, 'trakt_watched_movies')
    result = set()
    ids = [str(x) for x in (tmdb_ids or []) if x]
    if not ids:
        return result
    try:
        mod = get_source_module()
        conn = mod.get_connection()
        cur = conn.cursor()
        chunk_size = 400
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i:i + chunk_size]
            placeholders = ','.join(['?'] * len(chunk))
            cur.execute(f"SELECT DISTINCT tmdb_id FROM {tbl} WHERE tmdb_id IN ({placeholders})", chunk)
            for row in cur.fetchall():
                if row and row[0] is not None:
                    result.add(str(row[0]))
        conn.close()
    except Exception:
        pass
    return result


def get_watched_episodes_set_batch(tmdb_ids):
    prov = _get_provider_raw()
    tbl = {'trakt': 'trakt_watched_episodes', 'mdblist': 'mdblist_watched_episodes', 'simkl': 'simkl_watched_episodes', 'punchplay': 'punchplay_watched_episodes', 'local': 'local_watched_episodes'}[prov]
    result = {}
    ids = [str(x) for x in (tmdb_ids or []) if x]
    if not ids:
        return result
    for tid in ids:
        result[tid] = {'set': set(), 'last': None, 'last_at': ''}
    try:
        mod = get_source_module()
        conn = mod.get_connection()
        cur = conn.cursor()
        chunk_size = 400
        for i in range(0, len(ids), chunk_size):
            chunk = ids[i:i + chunk_size]
            placeholders = ','.join(['?'] * len(chunk))
            cur.execute(f"SELECT tmdb_id, season, episode, last_watched_at FROM {tbl} WHERE tmdb_id IN ({placeholders})", chunk)
            for row in cur.fetchall():
                tid, s, e, at = str(row[0]), row[1], row[2], row[3]
                if tid not in result:
                    continue
                if not s or not e:
                    continue
                result[tid]['set'].add((int(s), int(e)))
                if at:
                    cur_last = result[tid]['last_at']
                    if not cur_last or at > cur_last:
                        result[tid]['last'] = (int(s), int(e))
                        result[tid]['last_at'] = at
        conn.close()
    except Exception:
        pass
    return result

def _refresh_tmdb_up_next(tmdb_id, content_type=None):
    """Recalculeaza randul TMDB Up Next dupa mark watched/unwatched (daca TMDb e conectat)."""
    try:
        if content_type and _is_movie_change(content_type):
            # Up Next is about episodes; a film id has no TMDb Up Next row (and
            # /tv/<movie_id> is a 404 or, on an id collision, another show).
            return
    except Exception:
        pass
    try:
        from resources.lib.core.config import TMDB_V4_TOKEN_FILE
        if os.path.exists(TMDB_V4_TOKEN_FILE):
            from resources.lib.providers.trakt_sync import refresh_next_episode_tmdb
            refresh_next_episode_tmdb(tmdb_id)
    except Exception:
        pass


def _recompute_provider_row(tmdb_id, content_type=None):
    """Rescrie SINCRON randul Up Next al providerului activ, inainte de pre-randare.

    Paritate cu _refresh_tmdb_up_next (care rescrie sincron randul-oglinda TMDb pe
    aceeasi cale): daemonii refresh_next_episode_<provider> fac acelasi lucru, dar
    ASINCRON, iar build-ul pornit de _rebuild_upnext_after_mark poate citi randul
    inainte ca daemonul sa-l fi commit-uit.

    Logul de la 19:34 (mansh, provider MDBList) arata exact asta: ambele asteptari
    min_ts au atins plafonul de 3.036s, adica stampul de rescriere a randului
    (scris imediat dupa commit) lipsea - deci build-ul de la 19:34:19 a construit
    lista din randul VECHI. Chiar si un refresh perfect sincronizat ar fi aratat
    episodul vechi; de aceea randul se scrie aici, inainte de pre-randare.

    Ordinea apelurilor: ruleaza INAINTE de _refresh_tmdb_up_next si de
    _invalidate_fast_cache (peste tot: dispatch direct, ramura local-only,
    _fanout_mark). Deci fereastra stale NU e inca deschisa cand
    refresh_next_episode_<provider> cheama clear_list_fast_cache(): golirea
    timpurie de cache din refresh este compensata imediat de
    _invalidate_fast_cache care urmeaza (restaureaza snapshot-ul / pastreaza
    Up Next pentru filme; pentru episoade bumpeaza generatia si, cind e
    defer, deschide fereastra stale). Pentru filme functia iese oricum imediat.
    Daemonul providerului ramine sa ruleze; a doua rescriere e idempotenta
    (INSERT OR REPLACE, aceeasi valoare) si acopera schimbarile de pe server.
    """
    try:
        if not tmdb_id:
            return False
        if content_type and _is_movie_change(content_type):
            # Up Next is about episodes; films have no episode row.
            return False
        prov = _get_provider_raw()
        import time as _t
        _t0 = _t.time()
        if prov == 'local':
            from resources.lib.providers.local_sync import refresh_next_episode_local as _fn
            _fn(tmdb_id, refresh_ui=False)
        elif prov == 'trakt':
            from resources.lib.providers.trakt_sync import refresh_next_episode as _fn
            _fn(tmdb_id)
        elif prov == 'simkl':
            from resources.lib.providers.simkl_sync import refresh_next_episode_simkl as _fn
            _fn(tmdb_id)
        elif prov == 'punchplay':
            from resources.lib.providers.punchplay_sync import refresh_next_episode_punchplay as _fn
            _fn(tmdb_id)
        else:
            from resources.lib.providers.mdblist_sync import refresh_next_episode_mdblist as _fn
            _fn(tmdb_id)
        _ms = int((_t.time() - _t0) * 1000)
        try:
            from resources.lib.core.utils import log
            log(f"[UP NEXT] rand provider rescris sincron la marcaj ({prov}, {_ms}ms)")
        except Exception:
            pass
        return True
    except Exception as e:
        try:
            from resources.lib.core.utils import log
            log(f"[UP NEXT] rescriere sincrona rand provider esuata: {e}")
        except Exception:
            pass
        return False


def _verify_tmdb_upnext_heal(tmdb_id, content_type=None):
    """Verifica ca rindul TMDB Up Next pentru tmdb_id corespunde deja vizionate
    locale ale providerului activ; daca nu (ex: rescrierea a esuat tranzitoriu in
    urma cu 0.2-3s), re-run refresh_next_episode_tmdb.

    Prima verificare se face IMEDIAT: sleep-ul vine doar inaintea unei
    re-verificari, ca verificarea sa nu mai coste 0.5s la fiecare oprire
    (masurat: 528ms intre rescrierea randului si pornirea dialogului de binge).
    """
    try:
        if content_type and _is_movie_change(content_type):
            # A movie id has no TMDb Up Next row; on a numeric collision the
            # heal would refresh another show's row (same guard as _refresh_tmdb_up_next).
            return
    except Exception:
        pass
    try:
        from resources.lib.core.config import TMDB_V4_TOKEN_FILE
        if not os.path.exists(TMDB_V4_TOKEN_FILE):
            return
        import time as _t
        for _i in range(3):
            if _i:
                _t.sleep(0.5 * _i)
            try:
                from resources.lib.providers import trakt_sync as _ts
                pconn = _ts.get_connection()
                pcur = pconn.cursor()
                pcur.execute("SELECT season, episode FROM tmdb_next_episodes WHERE tmdb_id=?", (str(tmdb_id),))
                row = pcur.fetchone()
                pconn.close()
            except Exception:
                return
            if row is None or row[0] is None or row[1] is None:
                return
            try:
                pseason, pep = int(row[0]), int(row[1])
            except Exception:
                return
            # Reference is the active provider row; heal TMDb row if it differs.
            ref = None
            try:
                mod = get_source_module()
                prov = _get_provider_raw()
                p_tbl = {'trakt': 'trakt_next_episodes', 'mdblist': 'mdblist_next_episodes',
                         'simkl': 'simkl_next_episodes', 'punchplay': 'punchplay_next_episodes',
                         'local': 'local_next_episodes'}[prov]
                mconn = mod.get_connection()
                mcur = mconn.cursor()
                mcur.execute("SELECT season, episode FROM %s WHERE tmdb_id=?" % p_tbl, (str(tmdb_id),))
                mrow = mcur.fetchone()
                mconn.close()
                if mrow and mrow[0] is not None and mrow[1] is not None:
                    ref = (int(mrow[0]), int(mrow[1]))
            except Exception:
                ref = None
            w = get_watched_episodes_set(tmdb_id)
            wset = w.get('set') or set()
            tmdb_pair = (pseason, pep)
            tmdb_is_ok = tmdb_pair not in wset
            ref_is_ok = (ref is None) or (ref not in wset)
            same = (ref is None) or (ref == tmdb_pair)
            if tmdb_is_ok and ref_is_ok and same:
                return  # totul consistent
            # Rindul TMDB e in urma (expus un episod vazut sau diferit de provider).
            try:
                from resources.lib.providers.trakt_sync import refresh_next_episode_tmdb
                refresh_next_episode_tmdb(tmdb_id)
            except Exception:
                pass
            return
    except Exception:
        pass


def _upnext_ui_sync(preserve_binge=True):
    """Dupa rescrierea randurilor Up Next (provider + TMDB): invalideaza listele din
    fast cache si da Container.Refresh, ca AMBELE liste Up Next (colorata dinamica
    si TMDB) sa arate noul episod la urmatoarea randare.

    preserve_binge=True pastreaza comportamentul din player: nu suprascriem un
    dialog binge/autoplay deschis si nu dam refresh daca listele s-au reimprospatat
    chiar acum (evitam randarile in paralel care lasau pagina goala).
    """
    import time as _time
    import xbmcgui
    # Respect defer_cache_clear: serve the old list instead of a black container.
    if not _defer_active():
        try:
            from resources.lib.core.cache import clear_list_fast_cache
            clear_list_fast_cache()
        except Exception:
            pass
    try:
        try:
            _binge_since = float(xbmcgui.Window(10000).getProperty('tmdbmovies.binge_open') or 0)
        except Exception:
            _binge_since = 0.0
        if preserve_binge and _binge_since > 0 and (_time.time() - _binge_since) < 120:
            return
        try:
            _last = float(xbmcgui.Window(10000).getProperty('tmdbmovies.last_upnext_refresh') or 0)
        except Exception:
            _last = 0.0
        if _time.time() - _last < 1.5:
            return
        if _upnext_refresh_now():
            widget_refresh()
    except Exception:
        pass

def get_season_watched_count(tmdb_id, season):
    """Numar de episoade vizionate dintr-un sezon (provider-aware, int)."""
    prov = _get_provider_raw()
    if prov == 'local':
        from resources.lib.providers.local_sync import get_watched_season_episodes_count as _chk
        return _chk(tmdb_id, season)
    elif prov == 'trakt':
        from resources.lib.providers.trakt_sync import get_episode_watched_count as _chk
        return _chk(tmdb_id, season)
    elif prov == 'mdblist':
        from resources.lib.providers.mdblist_sync import get_watched_season_episodes_count as _chk
        return _chk(tmdb_id, season)
    elif prov == 'simkl':
        from resources.lib.providers.simkl_sync import get_watched_season_episodes_count as _chk
        return _chk(tmdb_id, season)
    else:
        from resources.lib.providers.punchplay_sync import get_watched_season_episodes_count as _chk
        return _chk(tmdb_id, season)

# Unified sequential sync dispatcher.
_SYNC_LOCK_KEY = 'tmdbmovies_sync_active'
_SYNC_START_STAMP_KEY = 'tmdbmovies_sync_started'
_SYNC_OWNER_KEY = 'tmdbmovies_sync_owner'
_SYNC_ATTEMPT_KEY = 'tmdbmovies_sync_attempt'
_SYNC_FUTURE_SKEW = 300.0
_SYNC_STALE_AFTER = 600.0
_LAST_SYNC_STAMP_KEY = 'tmdbmovies_last_sync'


class _SyncLockGuard:
    def __init__(self, token):
        try:
            self._token = str(token or '')
        except Exception:
            self._token = ''

    def close(self):
        try:
            import xbmcgui as _xg2
            if not self._token:
                return
            _w = _xg2.Window(10000)
            if _w.getProperty(_SYNC_OWNER_KEY) == self._token:
                _w.clearProperty(_SYNC_LOCK_KEY)
                _w.clearProperty(_SYNC_START_STAMP_KEY)
                _w.clearProperty(_SYNC_OWNER_KEY)
        except Exception:
            pass


def _sync_lock_release(token):
    try:
        import xbmcgui as _xg1
        if not token:
            return
        _w = _xg1.Window(10000)
        if _w.getProperty(_SYNC_OWNER_KEY) == str(token):
            _w.clearProperty(_SYNC_LOCK_KEY)
            _w.clearProperty(_SYNC_START_STAMP_KEY)
            _w.clearProperty(_SYNC_OWNER_KEY)
    except Exception:
        pass


def _sync_lock_read():
    try:
        import xbmcgui as _xg0
        _w = _xg0.Window(10000)
        return _w.getProperty(_SYNC_LOCK_KEY), _w.getProperty(_SYNC_START_STAMP_KEY), _w.getProperty(_SYNC_OWNER_KEY)
    except Exception:
        return '', '', ''


def _sync_lock_acquire(post_update=False, update_stamp=None):
    import time as _t
    import uuid as _u
    try:
        _now = _t.time()
    except Exception:
        _now = 0.0
    _lock, _started, _owner = _sync_lock_read()
    if _lock == 'true':
        _ts = None
        try:
            _ts = float(_started) if _started else None
        except Exception:
            _ts = None
        _takeover = False
        if post_update and update_stamp is not None:
            try:
                _uts = float(update_stamp)
            except Exception:
                _uts = None
            if _uts is not None and _ts is not None and _ts < _uts and _ts <= _now + _SYNC_FUTURE_SKEW:
                _takeover = True
            elif _ts is None and not _owner:
                _takeover = True
            if _takeover:
                try:
                    xbmc.log('[SYNC DISPATCH] Post-update takeover: clearing pre-update lock.', xbmc.LOGINFO)
                except Exception:
                    pass
            else:
                return 'locked', ''
        if not _takeover and _ts is not None and (_now - _ts) < _SYNC_STALE_AFTER:
            return 'locked', ''
    try:
        _token = _u.uuid4().hex
    except Exception:
        _token = 't%d' % int(_now)
    try:
        import xbmcgui as _xg0
        _w = _xg0.Window(10000)
        _w.setProperty(_SYNC_START_STAMP_KEY, str(_now))
        _w.setProperty(_SYNC_OWNER_KEY, _token)
        _w.setProperty(_SYNC_LOCK_KEY, 'true')
    except Exception:
        return 'locked', ''
    try:
        from resources.lib.core.config import register_shutdown_iterator
        register_shutdown_iterator(_SyncLockGuard(_token))
    except Exception:
        pass
    return 'acquired', _token

_PROVIDER_SYNC_COLORS = {
    'local': 'FFF70D1A',
    'tmdb': 'FF00CED1',
    'trakt': 'pink',
    'mdblist': 'lightskyblue',
    'simkl': 'mediumpurple',
    'punchplay': 'FFFF6600',
}

_PROVIDER_SYNC_NAMES = {
    'local': 'Kodi (Local)',
    'tmdb': 'TMDb',
    'trakt': 'Trakt',
    'mdblist': 'MDBList',
    'simkl': 'Simkl',
    'punchplay': 'PunchPlay',
}


def _provider_connected(p):
    """Pre-check LOCAL de token (fara retea) pentru piciorul de sync p."""
    try:
        if p == 'local':
            return True
        if p == 'tmdb':
            from resources.lib.core.utils import read_json
            from resources.lib.core.config import TMDB_V4_TOKEN_FILE
            s = read_json(TMDB_V4_TOKEN_FILE)
            return bool(s and isinstance(s, dict) and s.get('access_token'))
        if p == 'trakt':
            from resources.lib.api import trakt_api
            return bool(trakt_api.get_trakt_token())
        if p == 'mdblist':
            return bool(ADDON.getSetting('mdblist_access_token') or ADDON.getSetting('mdblist_api'))
        if p == 'simkl':
            return bool(ADDON.getSetting('simkl_access_token'))
        if p == 'punchplay':
            return bool(ADDON.getSetting('punchplay_access_token'))
    except Exception:
        return False
    return False


def sync_full_library(silent=False, force=False, source='manual', post_update=False, update_stamp=None):
    import time as _time
    import xbmcgui as _xg

    if source == 'auto':
        try:
            from resources.lib.core.utils import is_low_memory_device
            from resources.lib.core.cache import _playback_active
            if is_low_memory_device() and _playback_active():
                xbmc.log('[SYNC DISPATCH] Auto sync deferred: playback active (low-memory device)', xbmc.LOGINFO)
                return 'deferred'
        except Exception:
            pass

    window = _xg.Window(10000)
    _acq, _own = _sync_lock_acquire(post_update=post_update, update_stamp=update_stamp)
    if _acq != 'acquired':
        xbmc.log('[SYNC DISPATCH] Sync already in progress. Ignoring new request.', xbmc.LOGINFO)
        if not silent:
            _xg.Dialog().notification("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]",
                                      "Syncing...",
                                      os.path.join(ADDON_PATH, 'icon.png'))
        return 'locked'
    _t0 = _time.time()
    _kind = 'AUTO' if source == 'auto' else ('FULL' if force else 'SMART')
    xbmc.log('[SYNC DISPATCH] === STARTING %s SYNC ===' % _kind, xbmc.LOGINFO)

    _ICON = os.path.join(ADDON_PATH, 'icon.png')

    # Visible syncs validate the active provider connection first.
    if not silent:
        try:
            ensure_active_provider()
        except Exception:
            pass

    # One DialogProgressBG throughout; heading colored by current provider.
    p_dialog = None
    if not silent:
        try:
            p_dialog = _xg.DialogProgressBG()
            p_dialog.create("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]", "Checking for changes...")
        except Exception:
            p_dialog = None

    def _say(pct, color, name, msg):
        if not p_dialog:
            return
        try:
            p_dialog.update(int(pct), heading="[B][COLOR %s]%s[/COLOR][/B]" % (color, name), message=msg)
        except Exception:
            try: p_dialog.update(int(pct), message=msg)
            except Exception: pass

    try:
        # --- Ordinea fixa: Local -> TMDb -> Trakt -> MDBList -> Simkl -> PunchPlay ---
        legs = ['local', 'tmdb', 'trakt', 'mdblist', 'simkl', 'punchplay']
        prov = _get_provider_raw()
        try:
            mark_mode = ADDON.getSetting('watched_mark_mode') or '0'
        except Exception:
            mark_mode = '0'
        try:
            local_toggled = ADDON.getSetting('watched_mark_local') == 'true'
        except Exception:
            local_toggled = False
        # Local rebuild only if Local is active or custom-selected.
        local_rebuild = (prov == 'local') or (mark_mode == '2' and local_toggled)

        connected = 0
        succeeded = 0
        failed = 0
        aborted = False
        n = len(legs)
        for i, p in enumerate(legs):
            base = int(100.0 * i / n)
            span = max(1, int(100 / n))
            color = _PROVIDER_SYNC_COLORS.get(p, 'white')
            name = _PROVIDER_SYNC_NAMES.get(p, p)

            try:
                if kodi_abort_requested():
                    aborted = True
                    break
            except Exception:
                pass

            if not _provider_connected(p):
                xbmc.log('[SYNC DISPATCH] %s leg skipped (not connected).' % p.upper(), xbmc.LOGINFO)
                continue
            connected += 1

            xbmc.log('[SYNC DISPATCH] --- %s leg starting ---' % p.upper(), xbmc.LOGINFO)

            def _leg_cb(pct, msg, _p=p, _color=color, _name=name, _base=base, _span=span):
                try:
                    shown = min(99, _base + int((int(pct or 0)) * _span / 100))
                except Exception:
                    shown = _base
                _say(shown, _color, _name, msg or 'Syncing...')

            _say(base + 1, color, name, 'Syncing...')
            try:
                if p == 'local':
                    from resources.lib.providers.local_sync import sync_full_library as _local_sync
                    _local_sync(silent=True, force=force, rebuild_upnext=local_rebuild, progress_cb=_leg_cb)
                elif p == 'tmdb':
                    from resources.lib.providers import trakt_sync as _ts
                    from resources.lib.core.utils import read_json
                    from resources.lib.core.config import TMDB_V4_TOKEN_FILE
                    _sess = read_json(TMDB_V4_TOKEN_FILE)
                    if _sess and isinstance(_sess, dict) and _sess.get('access_token'):
                        # Same gating as Trakt/MDBList legs (30min smart / 60s force dedup).
                        _last_tmdb = _ts.get_local_last_sync().get('tmdb_sync_ts', 0)
                        tmdb_needed = (_time.time() - _last_tmdb > 1800) or (force and (_time.time() - _last_tmdb > 60))
                        if tmdb_needed:
                            conn = None
                            _ok = False
                            try:
                                _ts.init_database()
                                conn = _ts.get_connection()
                                c = conn.cursor()
                                _ok = _ts.sync_tmdb_phase(c, force=tmdb_needed, silent=True, progress_cb=_leg_cb)
                                conn.commit()
                            except Exception as _e:
                                xbmc.log('[SYNC DISPATCH] TMDb phase error: %s' % _e, xbmc.LOGERROR)
                                _ok = False
                            finally:
                                try:
                                    if conn: conn.close()
                                except Exception: pass
                            # tmdb_sync_ts DOAR la faza completa (anti-141)
                            if _ok:
                                try:
                                    _ls = _ts.get_local_last_sync()
                                    _ls['tmdb_sync_ts'] = _time.time()
                                    _ts.save_local_last_sync(_ls)
                                except Exception: pass
                        else:
                            _ago_min = int((_time.time() - _last_tmdb) / 60) if _last_tmdb else -1
                            _in_min = max(0, 30 - _ago_min) if _ago_min >= 0 else 0
                            xbmc.log('[SYNC DISPATCH] TMDb leg skipped (last sync %d min ago, next in ~%d min).' % (_ago_min, _in_min), xbmc.LOGINFO)
                elif p == 'trakt':
                    from resources.lib.providers.trakt_sync import _trakt_leg
                    _trakt_leg(silent=True, force=force, progress_cb=_leg_cb, suppress_notifications=True, skip_tmdb_phase=True)
                elif p == 'mdblist':
                    from resources.lib.providers.mdblist_sync import _mdblist_leg
                    _mdblist_leg(silent=True, force=force, progress_cb=_leg_cb, suppress_notifications=True, skip_tmdb_phase=True)
                elif p == 'simkl':
                    from resources.lib.providers.simkl_sync import _simkl_leg
                    from resources.lib.providers.simkl_api import SIMKLAPI
                    _simkl_leg(api=SIMKLAPI(), is_active=(prov == 'simkl'),
                               silent=True, force=force, progress_cb=_leg_cb, suppress_notifications=True)
                else:
                    from resources.lib.providers.punchplay_sync import _punchplay_leg
                    from resources.lib.providers.punchplay_api import PunchplayAPI
                    _punchplay_leg(api=PunchplayAPI(), silent=True, force=force,
                                   progress_cb=_leg_cb, suppress_notifications=True)
            except Exception as e:
                xbmc.log('[SYNC DISPATCH] %s leg error: %s' % (p.upper(), e), xbmc.LOGERROR)
                failed += 1
            else:
                succeeded += 1

        if aborted:
            status = 'aborted'
        elif succeeded >= 1:
            status = 'ok'
        elif connected > 0:
            status = 'error'
        else:
            status = 'noop'

        if status != 'aborted':
            try:
                window.setProperty(_SYNC_ATTEMPT_KEY, str(_t0))
            except Exception:
                pass

        if status == 'ok':
            window.setProperty(_LAST_SYNC_STAMP_KEY, str(_t0))
            _say(100, 'FF00CED1', 'TMDb Movies', 'Sync complete')
            xbmc.log('[SYNC DISPATCH] === SYNC COMPLETE (%d/%d legs ok) ===' % (succeeded, connected), xbmc.LOGINFO)
            # Warm both Up Next lists after the whole sync (legs clear cache).
            try:
                import threading as _th_wu
                from resources.lib.core.list_render import _prebuild_both_variants
                _th_wu.Thread(target=_prebuild_both_variants, daemon=True).start()
            except Exception:
                pass
            if not silent:
                _xg.Dialog().notification("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]",
                                          "Sync Complete",
                                          _ICON)
        elif status == 'error':
            xbmc.log('[SYNC DISPATCH] === SYNC ERROR (%d/%d legs failed) ===' % (failed, connected), xbmc.LOGERROR)
            if not silent:
                _xg.Dialog().notification("[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]",
                                          "Sync errors - check log",
                                          _ICON)
        elif status == 'noop':
            xbmc.log('[SYNC DISPATCH] === SYNC NOOP (no provider connected) ===', xbmc.LOGINFO)
        else:
            xbmc.log('[SYNC DISPATCH] === SYNC ABORTED ===', xbmc.LOGINFO)
        if p_dialog:
            try: p_dialog.close()
            except Exception: pass
            p_dialog = None
        return status
    finally:
        if p_dialog:
            try: p_dialog.close()
            except Exception: pass
        try:
            _sync_lock_release(_own)
        except Exception:
            pass
        try:
            from resources.lib.core.cache import clear_all_fast_cache
            clear_all_fast_cache()
        except Exception: pass
        try:
            from resources.lib.providers.mdblist_sync import clear_cache_prefix
            clear_cache_prefix('trakt_calendar')
        except Exception: pass

def get_watched_counts(tmdb_id, content_type, season=None):
    """Provider-aware watched count: {watched: int, total: int}"""
    if content_type == 'movie':
        return 1 if is_movie_watched(tmdb_id) else 0
    prov = _get_provider_raw()
    if prov == 'local':
        from resources.lib.providers.local_sync import get_watched_episodes_count, get_watched_season_episodes_count
        if content_type == 'season' and season is not None:
            return get_watched_season_episodes_count(tmdb_id, season)
        else:
            return get_watched_episodes_count(tmdb_id)
    elif prov == 'trakt':
        from resources.lib.api import trakt_api
        if content_type == 'season' and season is not None:
            return trakt_api.get_watched_counts(tmdb_id, 'season', season)
        else:
            return trakt_api.get_watched_counts(tmdb_id, 'tv')
    elif prov == 'mdblist':
        from resources.lib.providers.mdblist_sync import get_watched_episodes_count, get_watched_season_episodes_count
        if content_type == 'season' and season is not None:
            return get_watched_season_episodes_count(tmdb_id, season)
        else:
            return get_watched_episodes_count(tmdb_id)
    elif prov == 'simkl':
        from resources.lib.providers.simkl_sync import get_watched_episodes_count, get_watched_season_episodes_count
        if content_type == 'season' and season is not None:
            return get_watched_season_episodes_count(tmdb_id, season)
        else:
            return get_watched_episodes_count(tmdb_id)
    else:
        from resources.lib.providers.punchplay_sync import get_watched_episodes_count, get_watched_season_episodes_count
        if content_type == 'season' and season is not None:
            return get_watched_season_episodes_count(tmdb_id, season)
        else:
            return get_watched_episodes_count(tmdb_id)
