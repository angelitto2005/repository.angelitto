# -*- coding: utf-8 -*-
"""Randarea listelor din fast cache, fara a importa api/tmdb_api sau providerii.

Randarea cache-uita este cea care se declanseaza la intoarcerea din player. Cand
rezolvam aici, evitam ~700ms de importuri (tmdb_api + trakt_sync + providers) pe
calea critica. De aceea modulul sta la baza si nu aduce nimic greu cu el.
"""
import re
from urllib.parse import urlencode

import xbmcgui
import xbmcplugin

from resources.lib.core import config as _cfg
from resources.lib.core.utils import apply_air_times_to_cache_items, set_resume_point, log, PLUGIN_URL

NEXT_EPISODES_LABEL_VERSION = "13"

_REL_CMD_RE = re.compile(r'(RunPlugin\(|Container\.Update\(|ActivateWindow\([^,]+,\s*)\?')


def _handle():
    # HANDLE read dynamically (rewritten per invocation; a copy would freeze).
    try:
        return _cfg.HANDLE
    except Exception:
        return -1


def _set_views_apply(view_type, content=None):
    """Set Views: aplica view-ul salvat DUPA endOfDirectory (content None -> folosim view_type)."""
    try:
        from resources.lib.core import views
        views.apply_view(view_type, view_type if content is None else content)
    except Exception:
        pass


def _safe_set_prop(li, key, value):
    try:
        li.setProperty(str(key), str(value))
        return True
    except Exception as e:
        log(f"[LIST] setProperty esuat ({key}): {e}")
        return False


_WATCHED_GREEN = '[B][COLOR FF6AFB92]'


def _patch_watched_flags(items):
    """Corecteaza bifa de vizionare la randare, din baza de date locala.

    Cache-ul tine starea de vizionare de la momentul constructiei listei. Daca
    intre timp a fost marcat un film/serial, randarea din cache ar arata bifa
    veche. Aici recitim starea curenta (un singur query in batch, baza locala)
    si corectam randurile - fara sa reconstruim lista, deci fara BusyDialog.

    Se aplica doar pe filmele si episodele (randurile care au o bifa proprie).
    Serialele (mediatype tvshow) au bifa de "complet vizionat", care depinde de
    numaratoare - aia raman cum le-a construit cache-ul.
    """
    try:
        import re
        from resources.lib.providers.watched_provider import (
            get_watched_movies_set_batch, get_watched_episodes_set_batch)
    except Exception:
        return
    try:
        movies = []
        episodes = []
        for it in items:
            info = it.get('info') or {}
            mt = info.get('mediatype')
            if mt not in ('movie', 'episode'):
                continue
            u = str(it.get('url') or '')
            m = re.search(r'tmdb_id=(\d+)', u)
            tid = m.group(1) if m else ''
            if not tid:
                try:
                    tid = str((it.get('unique_ids') or {}).get('tmdb') or '')
                except Exception:
                    tid = ''
            if not tid:
                continue
            if mt == 'movie':
                movies.append((it, tid))
            else:
                s_m = re.search(r'season=(\d+)', u)
                e_m = re.search(r'episode=(\d+)', u)
                try:
                    # Extended Info poate redirecta catre pagina serialului (fara season/episode in URL).
                    se = int(s_m.group(1)) if s_m else int(info.get('season'))
                    ep = int(e_m.group(1)) if e_m else int(info.get('episode'))
                except Exception:
                    continue
                episodes.append((it, tid, se, ep))
        if not movies and not episodes:
            return
        watched_movies = get_watched_movies_set_batch([t for _, t in movies]) if movies else set()
        watched_eps = {}
        if episodes:
            watched_eps = get_watched_episodes_set_batch([t for _, t, _, _ in episodes])
    except Exception:
        return

    def _fix_watch_cm(item, is_watched):
        """Corecteaza optiunea "Mark Watched/Unwatched" din meniul contextual.

        Meniul e construit la momentul listii si pastrat in cache. Daca lista e
        servita "veche" (fallback stale), optiunea ramane cea de la build - deci
        filmul nevedionut ar primi "Mark Unwatched" (si invers). Se corecteaza
        aici, la randare, inainte sa fie aplicat meniul.
        """
        cm = item.get('cm') or []
        idx = -1
        for _i, _e in enumerate(cm):
            if not isinstance(_e, (list, tuple)) or len(_e) < 2:
                continue
            _cmd = str(_e[1] or '')
            if 'mark_watched' in _cmd or 'mark_unwatched' in _cmd:
                idx = _i
                break
        if idx < 0:
            return
        _lbl, _cmd = cm[idx][0], str(cm[idx][1] or '')
        if is_watched:
            _new_cmd = _cmd.replace('mode=mark_watched', 'mode=mark_unwatched')
        else:
            _new_cmd = _cmd.replace('mode=mark_unwatched', 'mode=mark_watched')
        if _new_cmd == _cmd:
            return
        _new_lbl = None
        try:
            from resources.lib.providers.watched_provider import mark_menu_label
            _new_lbl = mark_menu_label(is_watched)
        except Exception:
            _new_lbl = None
        if not _new_lbl:
            if is_watched:
                _new_lbl = str(_lbl).replace('Mark Watched', 'Mark Unwatched')\
                    .replace('FF6AFB92', 'FFE41B17')
            else:
                _new_lbl = str(_lbl).replace('Mark Unwatched', 'Mark Watched')\
                    .replace('FFE41B17', 'FF6AFB92')
        cm[idx] = (_new_lbl, _new_cmd)
        item['cm'] = cm

    def _apply(item, is_watched):
        info = item.get('info') or {}
        try:
            was = int(info.get('playcount') or 0) == 1
        except Exception:
            was = False
        if was == is_watched:
            return
        info['playcount'] = 1 if is_watched else 0
        item['info'] = info
        label = item.get('label') or ''
        if is_watched:
            if '[COLOR' not in label:
                item['label'] = '%s%s[/COLOR][/B]' % (_WATCHED_GREEN, label)
        else:
            if label.startswith(_WATCHED_GREEN) and label.endswith('[/COLOR][/B]'):
                item['label'] = label[len(_WATCHED_GREEN):-len('[/COLOR][/B]')]
        try:
            _fix_watch_cm(item, is_watched)
        except Exception:
            pass

    for it, tid in movies:
        try:
            _apply(it, tid in watched_movies)
        except Exception:
            continue
    for it, tid, se, ep in episodes:
        try:
            st = watched_eps.get(tid) or {}
            _apply(it, (se, ep) in (st.get('set') or set()))
        except Exception:
            continue


def _patch_resume_flags(items, drop_unresumed=False):
    """Reciteste pozitia de resume din baza locala si o aplica randarii.

    Cache-ul pastreaza resume_time de la construire. O oprire sub 85% nu
    invalideaza lista, deci cercul ar lipsi pana la urmatorul rebuild.
    Meniul contextual a fost construit inainte de oprire, asa ca intrarea
    Delete Resume se adauga/scoate tot aici.

    drop_unresumed=True: listele In Progress isi scot randurile al caror
    resume a fost sters (altfel randul ar ramane fara cerc pana la rebuild).
    """
    try:
        import re
        # Modul usor (doar sqlite3): nu importa trakt_sync pe calea de randare.
        from resources.lib.core.local_resume import get_local_resume_progress_bulk
    except Exception:
        return
    movies = []
    episodes = []
    shows = []
    try:
        for it in items:
            info = it.get('info') or {}
            mt = info.get('mediatype')
            if mt not in ('movie', 'episode', 'tvshow', 'tv', 'show'):
                continue
            u = str(it.get('url') or '')
            m = re.search(r'tmdb_id=(\d+)', u)
            tid = m.group(1) if m else ''
            if not tid:
                try:
                    tid = str((it.get('unique_ids') or {}).get('tmdb') or '')
                except Exception:
                    tid = ''
            if not tid:
                continue
            if mt == 'movie':
                movies.append((it, tid))
            elif mt == 'episode':
                s_m = re.search(r'season=(\d+)', u)
                e_m = re.search(r'episode=(\d+)', u)
                try:
                    # Extended Info poate redirecta catre pagina serialului (fara season/episode in URL).
                    se = int(s_m.group(1)) if s_m else int(info.get('season'))
                    ep = int(e_m.group(1)) if e_m else int(info.get('episode'))
                except Exception:
                    continue
                episodes.append((it, tid, se, ep))
            else:
                shows.append((it, tid))
    except Exception:
        return
    if not movies and not episodes and not shows:
        return
    data = get_local_resume_progress_bulk([t for _, t in movies],
                                          [(t, s, e) for _, t, s, e in episodes])
    if not isinstance(data, dict):
        return
    mv = data.get('movies') or {}
    eps = data.get('episodes') or {}

    def _total(it):
        try:
            total = float(it.get('total_time') or 0)
        except Exception:
            total = 0.0
        if total <= 0:
            try:
                total = float((it.get('info') or {}).get('duration') or 0)
            except Exception:
                total = 0.0
        return total

    def _set_resume_menu(it, mt, tid, season, episode, wanted):
        cm = it.get('cm')
        entries = list(cm) if isinstance(cm, (list, tuple)) else []
        kept = []
        removed = False
        for entry in entries:
            try:
                command = str(entry[1])
            except Exception:
                command = ''
            if 'remove_progress' in command:
                removed = True
                continue
            kept.append(entry)
        changed = removed
        if wanted and mt in ('movie', 'episode', 'tv', 'tvshow', 'show') and tid:
            params = {'mode': 'remove_progress', 'tmdb_id': str(tid),
                      'type': 'tv' if mt in ('tv', 'tvshow', 'show') else mt}
            if mt == 'episode':
                params['season'] = str(season)
                params['episode'] = str(episode)
            entry = ('[B][COLOR FFFF4444]Delete Resume[/COLOR][/B]',
                     'RunPlugin(%s?%s)' % (PLUGIN_URL, urlencode(params)))
            position = len(kept)
            for index, old in enumerate(kept):
                try:
                    command = str(old[1])
                except Exception:
                    command = ''
                if ('youtube_search' in command or 'usenet_search' in command
                        or 'detonate_search' in command):
                    position = index
                    break
            kept.insert(position, entry)
            changed = True
        if changed:
            it['cm'] = kept

    def _apply(it, progress, mt='', tid='', season=None, episode=None):
        try:
            progress = float(progress or 0)
        except Exception:
            progress = 0.0
        total = _total(it)
        resume = 0
        if progress >= 1000000:
            resume = int(progress - 1000000)
        elif 0 < progress < 90 and total > 0:
            resume = int((progress / 100.0) * total)
        if resume > 0 and total > 0:
            it['resume_time'] = resume
            it['total_time'] = int(total)
        else:
            it['resume_time'] = 0
            if total > 0:
                it['total_time'] = int(total)
        _set_resume_menu(it, mt, tid, season, episode,
                         progress >= 1000000 or 0 < progress < 90)
        return progress > 0 or resume > 0

    if drop_unresumed:
        # Doar randurile de film/episod fara resume se scot; restul (ex. randul
        # de paginare) raman pe loc, in ordinea originala.
        drop_ids = set()
        for it, tid in movies:
            if not _apply(it, mv.get(tid, 0), 'movie', tid):
                drop_ids.add(id(it))
        for it, tid, s, e in episodes:
            if not _apply(it, eps.get((tid, s, e), 0), 'episode', tid, s, e):
                drop_ids.add(id(it))
        if drop_ids:
            items[:] = [it for it in items if id(it) not in drop_ids]
    else:
        for it, tid in movies:
            _apply(it, mv.get(tid, 0), 'movie', tid)
        for it, tid, s, e in episodes:
            _apply(it, eps.get((tid, s, e), 0), 'episode', tid, s, e)

    if shows:
        try:
            from resources.lib.core.local_resume import get_local_shows_with_progress_bulk
            show_wp = get_local_shows_with_progress_bulk([t for _, t in shows])
        except Exception:
            show_wp = None
        if show_wp is not None:
            for it, tid in shows:
                _set_resume_menu(it, 'tv', tid, None, None, tid in show_wp)


def _abs_url(u):
    """Repara URL-urile relative din cache (construite in thread de fundal)."""
    try:
        u = str(u or '')
    except Exception:
        return u
    if not u:
        return u
    if u.startswith('?'):
        from resources.lib.core.config import PLUGIN_URL
        return PLUGIN_URL + u
    return u


def _abs_cm(cm):
    """Repara URL-urile relative din meniurile contextuale ale unui rand."""
    try:
        if not cm:
            return cm
        from resources.lib.core.config import PLUGIN_URL
        out = []
        changed = False
        for e in cm:
            try:
                lbl, cmd = e[0], str(e[1] or '')
            except Exception:
                out.append(e)
                continue
            new = _REL_CMD_RE.sub(lambda m: m.group(1) + PLUGIN_URL + '?', cmd)
            if new == cmd:
                out.append(e)
                continue
            changed = True
            if isinstance(e, (list, tuple)) and len(e) > 2:
                out.append((lbl, new) + tuple(e[2:]))
            else:
                out.append((lbl, new))
        return out if changed else cm
    except Exception:
        return cm


def _notify_links_repaired(n):
    """Notifica o singura data pe sesiune ca linkurile relative au fost reparate."""
    try:
        import os
        from resources.lib.core.config import ADDON_PATH
        if xbmcgui.Window(10000).getProperty('tmdbmovies.links_repaired_notified') == 'true':
            return
        xbmcgui.Window(10000).setProperty('tmdbmovies.links_repaired_notified', 'true')
        try:
            from resources.lib.providers.watched_provider import get_color as _pc
            _color = _pc()
        except Exception:
            _color = 'FF6AFB92'
        xbmcgui.Dialog().notification(
            '[B][COLOR FF00CED1]TMDb [COLOR FFCCCCFF]Movies[/COLOR][/B]',
            'Repaired broken links in [B][COLOR %s]Up Next[/COLOR][/B]' % _color,
            os.path.join(ADDON_PATH, 'icon.png'), 4000, False)
    except Exception:
        pass


def render_from_fast_cache(items, view_type=None, drop_unresumed=False, empty_item=None, content=None):
    """Deseneaza lista instantaneu din datele cached folosind Batch Add.

    view_type: override Set Views pentru aceasta listare (ex. 'episode_lists').
    drop_unresumed: listele In Progress scot randurile fara resume (dupa Delete Resume).
    empty_item: randul informativ afisat cand lista ramane goala dupa filtrare.
    content: content-ul Kodi fortat (ex. 'movies' chiar daca a ramas doar randul Next Page).
    """
    # Cached air-time token replaced with the real time from sqlite.
    items = apply_air_times_to_cache_items(items)
    try:
        _patch_watched_flags(items)
    except Exception:
        pass
    try:
        _patch_resume_flags(items, drop_unresumed=drop_unresumed)
    except Exception:
        pass
    handle = _handle()
    items_to_add = []
    _repaired = 0

    for item in items:
        _u = _abs_url(item.get('url'))
        if _u != item.get('url'):
            item['url'] = _u
            _repaired += 1
        _cm = _abs_cm(item.get('cm'))
        if _cm is not item.get('cm'):
            item['cm'] = _cm
            _repaired += 1
        # Reconstructie ListItem daca vine din JSON (warmup)
        if 'li' in item and isinstance(item['li'], xbmcgui.ListItem):
            li = item['li']
        else:
            li = xbmcgui.ListItem(item['label'])
            li.setArt(item['art'])

            tag = li.getVideoInfoTag()
            info = item['info']

            tag.setMediaType(info.get('mediatype', 'video'))
            tag.setTitle(info.get('title', ''))
            tag.setPlot(info.get('plot', ''))
            _safe_set_prop(li, 'dbtype', info.get('mediatype', 'video'))

            # --- FIX BUG AN (None) ---
            if info.get('year'):
                try:
                    # Convertim in string apoi verificam daca e cifra
                    year_str = str(info['year'])
                    if year_str.isdigit():
                        tag.setYear(int(year_str))
                except:
                    pass # Daca e "None" sau gol, pur si simplu nu setam anul
            # -------------------------

            if info.get('rating'): tag.setRating(float(info['rating']))
            if info.get('votes'): tag.setVotes(int(info['votes']))
            if info.get('duration'): tag.setDuration(int(info['duration']))
            if info.get('premiered'): tag.setPremiered(info['premiered'])
            if info.get('studio'):
                st_val = info['studio']
                # Verificam daca e deja o lista, daca nu, o punem noi intr-una
                if isinstance(st_val, list):
                    tag.setStudios(st_val)
                else:
                    tag.setStudios([str(st_val)])
            if info.get('genre'):
                if isinstance(info['genre'], list):
                    tag.setGenres(info['genre'])
                elif isinstance(info['genre'], str):
                    tag.setGenres(info['genre'].split(', '))
            if info.get('mpaa'):
                tag.setMpaa(str(info['mpaa']))
                try:
                    li.setProperty('mpaa', str(info['mpaa']))
                except Exception:
                    pass
            if info.get('season'):
                try:
                    tag.setSeason(int(info['season']))
                except:
                    pass
            if info.get('episode'):
                try:
                    tag.setEpisode(int(info['episode']))
                except:
                    pass
            if info.get('tvshowtitle'):
                tag.setTvShowTitle(str(info['tvshowtitle']))
            # Live-render metadata lost on the cache path (motto, IDs, etc.).
            if info.get('tagline'):
                tag.setTagLine(str(info['tagline']))
            if info.get('originaltitle'):
                tag.setOriginalTitle(str(info['originaltitle']))
            if info.get('director'):
                tag.setDirectors(info['director'] if isinstance(info['director'], list) else [str(info['director'])])
            if info.get('writer'):
                tag.setWriters(info['writer'] if isinstance(info['writer'], list) else [str(info['writer'])])
            _uid = item.get('unique_ids')
            if _uid:
                try:
                    _default = 'imdb' if 'imdb' in _uid else 'tmdb'
                    tag.setUniqueIDs(_uid, _default)
                except:
                    pass

            # APLICAM BIFA DOAR DACA NU E FOLDER (Butonul Next nu are bifa)
            if not item['is_folder']:
                if info.get('playcount') == 1:
                    tag.setPlaycount(1)
                else:
                    tag.setPlaycount(0)

                # Intotdeauna verificam daca exista resume_time (chiar daca e watched, poate utilizatorul l-a reinceput)
                if item.get('resume_time') and item.get('total_time'):
                    set_resume_point(li, item['resume_time'], item['total_time'])
                elif info.get('playcount') == 1:
                    tag.setResumePoint(0.0, 0.0)
            else:
                if info.get('playcount') == 1:
                    tag.setPlaycount(1)
                else:
                    tag.setPlaycount(0)

            if item.get('cm'):
                li.addContextMenuItems(item['cm'])

            # Restored properties (episode_type badge, watched counts).
            _props = item.get('properties') or {}
            for _k, _v in _props.items():
                if _v:
                    _safe_set_prop(li, _k, str(_v))

        items_to_add.append((item['url'], li, item['is_folder']))

    if _repaired:
        log(f"[LIST] Reparate {_repaired} linkuri relative din cache")
        _notify_links_repaired(_repaired)

    _content = content or ''
    if not items_to_add and empty_item:
        # Lista In Progress ramasa goala dupa Delete Resume: acelasi rand informativ ca la build.
        try:
            _li = xbmcgui.ListItem(str(empty_item.get('label') or ''))
            _icon = empty_item.get('icon') or 'DefaultIconInfo.png'
            _li.setArt({'icon': _icon, 'thumb': _icon})
            _url = empty_item.get('url') or ('%s?mode=noop' % PLUGIN_URL)
            items_to_add.append((_url, _li, bool(empty_item.get('is_folder'))))
            _content = _content or empty_item.get('content') or ''
        except Exception:
            pass

    if items_to_add:
        xbmcplugin.addDirectoryItems(handle, items_to_add, len(items_to_add))

    if items and not _content:
        try:
            _content = (items[0]['info'].get('mediatype', 'movies') or 'movies') + 's'
        except Exception:
            _content = 'movies'
    if _content:
        xbmcplugin.setContent(handle, _content)
    xbmcplugin.endOfDirectory(handle, cacheToDisc=True)
    # View only from explicit override (content cannot distinguish the lists).
    if view_type:
        _set_views_apply(view_type, _content or None)
    else:
        log('[SET VIEWS] render_from_fast_cache apelat fara view_type (content=%r) - nu se aplica nimic' % (_content,))


def next_episodes_cache_key(params=None, use_tmdb=None, use_mdblist=None,
                            use_simkl=None, use_punchplay=None, use_local=None):
    """Cheia de fast cache pentru listele Up Next (identica cu cea din tmdb_api).

    Functia e aici, nu in tmdb_api, tocmai ca entry.py sa poata verifica hit-ul
    in cache SAU sa construiasca lista NOUA fara sa importe modulul greu.
    Providerul vine din providerul ACTIV de watched status (nu din params) -
    altfel am putea servi lista altui provider.
    """
    params = params or {}
    if use_tmdb is None:
        use_tmdb = str(params.get('use_tmdb') or '') == 'true'
    if use_mdblist is None and use_simkl is None and use_punchplay is None and use_local is None:
        # apelul din entry.py: providerul trebuie citit din setare
        if use_tmdb:
            prov = 'tmdb'
        else:
            try:
                from resources.lib.providers.watched_provider import _get_provider_raw
                prov = _get_provider_raw()
            except Exception:
                prov = 'trakt'
    else:
        prov = ('tmdb' if use_tmdb else ('local' if use_local else ('simkl' if use_simkl else
               ('mdblist' if use_mdblist else ('punchplay' if use_punchplay else 'trakt')))))
    try:
        from resources.lib.core.config import ADDON
        show_future = ADDON.getSetting('upnext_show_future') == 'true'
    except Exception:
        show_future = False
    # TV Up Next excludes unstarted shows; cache key must differ from classic.
    tvui = 1 if str((params or {}).get('tvui_upnext') or '') == '1' else 0
    try:
        unstarted = 0 if tvui else (1 if ADDON.getSetting('tmdb_upnext_show_unstarted') == 'true' else 0)
    except Exception:
        unstarted = 0 if tvui else 1
    try:
        air_time_on = 1 if ADDON.getSetting('show_air_time') == 'true' else 0
    except Exception:
        air_time_on = 0
    return "next_episodes_all_future_%s_%s_%d_%s_%d_%d" % (
        prov, str(show_future), unstarted, NEXT_EPISODES_LABEL_VERSION, air_time_on, tvui)


_UPNEXT_TMDB_TOKEN = 'tmdb_up_next'
# Three folder modes for the provider list (next_episodes + provider upnexts).
_UPNEXT_PROVIDER_TOKENS = ('next_episodes', 'mdblist_upnext', 'simkl_upnext', 'punchplay_upnext')


def upnext_variant_from_path(path):
    """Varianta Up Next ('tmdb'/'provider'/'') dedusa din calea containerului.

    Sursa UNICA a tokenilor de folder, ca player-ul si pre-randarea sa foloseasca
    aceeasi definitie. Recunoasterea doar a 'mode=tmdb_up_next'/'mode=next_episodes'
    (cum era in safety pass-ul din player) insemna ca intr-un folder de provider
    de tip *_upnext varianta cadea pe amintirea din window property - iar aceea
    putea fi rescrisa de un build de fundal. Rezultatul, pe log (19:34, mansh,
    provider MDBList): refresh prea devreme, pe cache-ul VECHI al listei vizibile.
    """
    try:
        _p = (path or '')
        if not _p:
            return ''
        _pl = _p.lower()
    except Exception:
        return ''
    if _UPNEXT_TMDB_TOKEN in _pl:
        return 'tmdb'
    for _tok in _UPNEXT_PROVIDER_TOKENS:
        if _tok in _pl:
            return 'provider'
    return ''


def remember_upnext_view(variant):
    """Memoram ce lista Up Next era vizibila ('provider' sau 'tmdb').

    In timpul redarii Container.FolderPath este GOL (de asta conditia veche
    'not container_path'), deci threadul de avansare nu poate afla ce lista va
    re-randa userul. Fara aceasta amintire, pre-randarea nu s-ar declanesa niciodata.

    Se salveaza si intr-un FISIER, ca sa supravietuiasca repornirii: la prima
    pre-randare dupa un restart, proprietatea de window e goala, iar fara
    persistenta se ghicea varianta 'provider' - chiar daca userul foloseste
    'tmdb'. Pre-randarea construia atunci lista gresita, iar deschiderea
    listei reale reconstruia tot de la zero (masurat: 8.7s pe Android).

    FISIER, NU SETARE KODI: ADDON.setSetting() declanseaza evenimentul de
    schimbare a setarilor, iar onSettingsChanged apeleaza clear_all_fast_cache()
    -> cache-ul de liste se gola la fiecare randare Up Next (cu tot cu lista
    tocmai construita). Masurat: intrarea in Up Next era cold de fiecare data.
    """
    try:
        import xbmcgui as _xg
        w = _xg.Window(10000)
        if w.getProperty('tmdbmovies.upnext_view') == (variant or ''):
            return
        w.setProperty('tmdbmovies.upnext_view', variant or '')
    except Exception:
        pass
    try:
        import os
        import xbmcvfs
        from resources.lib.core.config import ADDON_DATA_DIR
        _p = os.path.join(ADDON_DATA_DIR, 'upnext_variant.txt')
        _cur = ''
        try:
            _f = xbmcvfs.File(_p, 'r')
            _cur = _f.read()
            _f.close()
        except Exception:
            _cur = ''
        if _cur != (variant or ''):
            _f = xbmcvfs.File(_p, 'w')
            _f.write(variant or '')
            _f.close()
    except Exception:
        pass


def get_last_upnext_variant():
    """Ultima varianta Up Next folosita de user, din fisier (sau '').

    Fisier, nu setare Kodi: o setare ar declansa onSettingsChanged ->
    clear_all_fast_cache() -> golirea cache-ului de liste la fiecare randare.
    """
    try:
        import os
        import xbmcvfs
        from resources.lib.core.config import ADDON_DATA_DIR
        _p = os.path.join(ADDON_DATA_DIR, 'upnext_variant.txt')
        _f = xbmcvfs.File(_p, 'r')
        _v = _f.read()
        _f.close()
        _v = (_v or '').strip()
        return _v if _v in ('tmdb', 'provider') else ''
    except Exception:
        return ''


def prebuild_busy(wait=0.0):
    """Intreaba daca o pre-randare ruleaza; la wait>0 asteapta upana acolo."""
    import time as _t
    end = _t.time() + max(0.0, wait)
    while True:
        try:
            import xbmcgui as _xg
            busy = _xg.Window(10000).getProperty('tmdbmovies.prebuild_busy') == 'true'
        except Exception:
            return False
        if not busy or _t.time() >= end:
            return busy
        _t.sleep(0.1)


def snapshot_upnext_cache():
    """Salveaza listele Up Next din cache, inainte de invalidare.

    Versiunea cache-ului de liste e UN SINGUR property global
    (tmdbmovies_fast_cache_version), deci nu putem invalida "tot exceptand
    Up Next" - dar putem pastra datele peste bump si sa le scriem inapoi.

    De ce conteaza: la oprirea din player, invalidarea completa face ca
    listele sa se reconstruiasca, iar bifa de vizionat sa apara imediat
    (corect). Dar Up Next poate avea 160 de randuri, iar reconstructia dura
    secunde -> container negru cu BusyDialog. Pastrand doar Up Next, el
    ramane instant, iar restul listelor se reconstruiesc corect.
    """
    out = {}
    try:
        from resources.lib.core.cache import get_fast_cache
        for params in ({'use_tmdb': 'true'}, {}):
            try:
                key = next_episodes_cache_key(params)
                items = get_fast_cache(key)
                if items:
                    out[key] = items
            except Exception:
                continue
    except Exception:
        return {}
    return out


def _prebuild_both_variants(min_ts=0.0):
    """Incalzeste ambele liste Up Next (TMDb + provider) in cache.

    Ruleaza dupa sync: listele trebuie sa fie gata la prima accesare dupa un
    restart, fara sa reconstruiasca tot de la zero.

    min_ts: asteapta ca randul nou sa fie scris (min_ts = momentul marcajului),
    ca pre-randarea sa nu construiasca lista cu randul vechi.
    """
    try:
        from resources.lib.core.utils import is_low_memory_device, log as _log_pb
        from resources.lib.core.cache import _playback_active
        if is_low_memory_device() and _playback_active():
            _log_pb("[UP NEXT] pre-randare amanata: redare activa (low-memory)")
            return
    except Exception:
        pass
    _variants = ['provider']
    try:
        from resources.lib.core.config import ADDON
        if (ADDON.getSetting('tmdb_upnext_enabled') or 'true') != 'false':
            _variants.append('tmdb')
    except Exception:
        _variants.append('tmdb')
    # Visible variant builds first (each build costs 10-13s on Android boxes).
    _visible = ''
    try:
        import xbmcgui as _xgv
        _visible = (_xgv.Window(10000).getProperty('tmdbmovies.upnext_view') or '').strip()
    except Exception:
        _visible = ''
    if _visible not in ('tmdb', 'provider'):
        try:
            _visible = get_last_upnext_variant()
        except Exception:
            _visible = ''
    if _visible in _variants:
        _variants = [_visible] + [v for v in _variants if v != _visible]
    _done = {}
    for _v in _variants:
        try:
            from resources.lib.providers.watched_provider import _prebuild_upnext_cache
            _done[_v] = bool(_prebuild_upnext_cache('', min_ts, False, _v))
        except Exception:
            _done[_v] = False
    try:
        from resources.lib.core.utils import log
        # Log the real result per variant (the old line claimed both always).
        log("[UP NEXT] pre-randare variante: " + ', '.join(
            f"{_v}={'ok' if _ok else 'nu'}" for _v, _ok in _done.items()))
    except Exception:
        pass


def restore_upnext_cache(snap):
    """Scrie inapoi listele Up Next pastrate de snapshot_upnext_cache()."""
    if not snap:
        return 0
    n = 0
    try:
        from resources.lib.core.cache import set_fast_cache
        for key, items in snap.items():
            try:
                set_fast_cache(key, items)
                n += 1
            except Exception:
                continue
    except Exception:
        return 0
    return n


def try_render_cached_next_episodes(params=None, view_type='episode_lists'):
    """Randare immediate daca lista Up Next e deja in fast cache.

    Cheia de cache e construita aici, deci nu e nevoie de tmdb_api/provideri:
    la intoarcerea din player asta scade ~700ms de importuri. False = nu era
    cache, apelantul continua pe calea normala (import greu + constructie).
    Daca o pre-randare ruleaza chiar acum (threadul de avansare), o asteptam
    scurt: asa randarea prinde lista noua in loc sa o construiasca din nou.
    """
    try:
        if str((params or {}).get('tvui_upnext') or '') == '1':
            # TV always builds from DB; stale window would serve a watched episode.
            return False
        from resources.lib.core.cache import get_fast_cache
        key = next_episodes_cache_key(params)
        cached = get_fast_cache(key)
        if not cached and prebuild_busy(wait=3.0):
            cached = get_fast_cache(key)
        if not cached:
            # Diagnostic: a silent miss here means the listing fell through to
            # the full build path (heavy imports + possible inline rebuild).
            log("[LIST] Up Next nu era in fast cache - urmeaza randarea completa")
            return False
        remember_upnext_view('tmdb' if str((params or {}).get('use_tmdb') or '') == 'true' else 'provider')
        render_from_fast_cache(cached, view_type=view_type)
        log(f"[LIST] Up Next randat instant din fast cache: {len(cached)} randuri")
        return True
    except Exception as e:
        log(f"[LIST] cache-hit Up Next esuat: {e}")
        return False


_IN_PROGRESS_TVSHOWS_LABEL_VERSION = "8"


def in_progress_cache_key(kind, provider=None, page=1):
    """Cheia de fast cache pentru listele In Progress (sursa unica entry/tmdb_api)."""
    if provider is None:
        try:
            from resources.lib.providers.watched_provider import _get_provider_raw
            provider = _get_provider_raw()
        except Exception:
            provider = 'trakt'
    if kind == 'movies':
        return f"in_progress_movies_all_{provider}_p{int(page)}"
    use_mdblist = provider == 'mdblist'
    use_simkl = provider == 'simkl'
    use_punchplay = provider == 'punchplay'
    use_local = provider == 'local'
    if kind == 'episodes':
        return f"in_progress_episodes_all_{use_mdblist}_{use_simkl}_{use_punchplay}_{use_local}"
    try:
        show_future = _cfg.ADDON.getSetting('upnext_show_future') == 'true'
    except Exception:
        show_future = False
    try:
        hide_unaired = _cfg.ADDON.getSetting('hide_unaired_episodes') == 'true'
    except Exception:
        hide_unaired = False
    try:
        air_time_on = _cfg.ADDON.getSetting('show_air_time') == 'true'
    except Exception:
        air_time_on = False
    return ("in_progress_tvshows_all_future_%s_%s_%s_%s_%s_%s_%s_%d" % (
        use_mdblist, use_simkl, use_punchplay, use_local,
        show_future, hide_unaired, _IN_PROGRESS_TVSHOWS_LABEL_VERSION,
        int(air_time_on)))


def in_progress_empty_item(kind, provider='trakt'):
    """Randul informativ afisat de listele In Progress cand nu au randuri."""
    if kind == 'movies':
        if provider == 'mdblist':
            label, mode = "[COLOR cyan]No movies started. Sync MDBList.[/COLOR]", 'mdblist_sync'
        elif provider == 'simkl':
            label, mode = "[COLOR cyan]No movies started. Sync Simkl.[/COLOR]", 'simkl_sync'
        elif provider == 'punchplay':
            label, mode = "[COLOR cyan]No movies started. Sync PunchPlay.[/COLOR]", 'punchplay_sync'
        elif provider == 'local':
            label, mode = ("[COLOR cyan]No movies started yet - play something or mark a "
                           "movie as watched (Kodi Local).[/COLOR]"), 'main'
        else:
            label, mode = "[COLOR cyan]No movies started. Sync Trakt.[/COLOR]", 'trakt_sync_db'
        content = 'movies'
    else:
        if provider == 'mdblist':
            label, mode = "[COLOR cyan]No episodes paused midway. Sync MDBList.[/COLOR]", 'mdblist_sync'
        elif provider == 'simkl':
            label, mode = "[COLOR cyan]No episodes paused midway. Sync Simkl.[/COLOR]", 'simkl_sync'
        elif provider == 'punchplay':
            label, mode = "[COLOR cyan]No episodes paused midway. Sync PunchPlay.[/COLOR]", 'punchplay_sync'
        elif provider == 'local':
            label, mode = ("[COLOR cyan]No episodes paused midway yet - play something or mark "
                           "an episode as watched (Kodi Local).[/COLOR]"), 'main'
        else:
            label, mode = "[COLOR cyan]No episodes paused midway. Sync Trakt.[/COLOR]", 'trakt_sync_db'
        content = 'episodes'
    return {'label': label, 'icon': 'DefaultIconInfo.png',
            'url': '%s?%s' % (PLUGIN_URL, urlencode({'mode': mode})),
            'is_folder': False, 'content': content}


def try_render_cached_in_progress(mode, params=None):
    """Randare instant din fast cache pentru In Progress, fara import tmdb_api.

    Intoarce True daca lista a fost randata din cache (inclusiv cazul in care
    Delete Resume a golit-o si a ramas doar randul informativ).
    """
    try:
        kind = {'in_progress_movies': 'movies',
                'in_progress_tvshows': 'tvshows',
                'in_progress_episodes': 'episodes'}.get(mode)
        if not kind:
            return False
        params = params or {}
        try:
            page = int(params.get('page') or 1)
        except Exception:
            page = 1
        try:
            from resources.lib.providers.watched_provider import _get_provider_raw
            prov = _get_provider_raw()
        except Exception:
            prov = 'trakt'
        from resources.lib.core.cache import get_fast_cache
        cached = get_fast_cache(in_progress_cache_key(kind, provider=prov, page=page))
        if not cached:
            return False
        view = {'movies': 'movies', 'tvshows': 'tvshows',
                'episodes': 'episode_lists'}[kind]
        if kind == 'tvshows':
            render_from_fast_cache(cached, view_type=view, content='tvshows')
        else:
            render_from_fast_cache(cached, view_type=view, drop_unresumed=True,
                                   empty_item=in_progress_empty_item(kind, prov),
                                   content=kind)
        return True
    except Exception as e:
        log(f"[LIST] cache-hit In Progress esuat ({mode}): {e}")
        return False