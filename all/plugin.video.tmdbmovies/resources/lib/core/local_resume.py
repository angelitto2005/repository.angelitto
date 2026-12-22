# -*- coding: utf-8 -*-
"""Citirea rapida a progresului local (resume) pentru randarea listelor.

Modul separat, minimal (doar sqlite3 + calea bazei de date), ca list_render sa
nu importe trakt_sync (care aduce requests, ThreadPoolExecutor, xbmc etc.) pe
calea critica de randare din fast cache. Pe Android fiecare import greu platit
la Container.Refresh se vede direct in timpul pana apare lista.
"""
import os
import sqlite3

from resources.lib.core.config import ADDON_DATA_DIR

_DB_PATH = os.path.join(ADDON_DATA_DIR, 'trakt_sync.db')
_CHUNK = 400


def _connect():
    conn = sqlite3.connect(_DB_PATH, timeout=1.0)
    try:
        conn.execute('PRAGMA busy_timeout=1000')
    except Exception:
        pass
    return conn


def get_local_resume_progress_bulk(movie_ids, episode_keys):
    """Progres local (resume) pentru filme SI episoade, dintr-o SINGURA conexiune.

    Returneaza {'movies': {tmdb_id: progress}, 'episodes': {(tmdb_id, season, episode): progress}}
    sau None daca citirea a esuat (apelantul pastreaza valorile din cache).
    Aceeasi semantica ca trakt_sync.get_local_resume_progress_bulk.
    """
    try:
        movies = set()
        for m in (movie_ids or []):
            try:
                if m is not None and str(m):
                    movies.add(str(m))
            except Exception:
                continue
        eps = set()
        for k in (episode_keys or []):
            try:
                eps.add((str(k[0]), int(k[1]), int(k[2])))
            except Exception:
                continue
        out = {'movies': {}, 'episodes': {}}
        if not movies and not eps:
            return out
        if not os.path.exists(_DB_PATH):
            return out
        conn = _connect()
        try:
            c = conn.cursor()
            if movies:
                ids = sorted(movies)
                for i in range(0, len(ids), _CHUNK):
                    chunk = ids[i:i + _CHUNK]
                    marks = ','.join(['?'] * len(chunk))
                    c.execute("SELECT tmdb_id, progress FROM playback_progress "
                              "WHERE media_type='movie' AND tmdb_id IN (%s)" % marks, chunk)
                    for tid, prog in c.fetchall():
                        out['movies'][str(tid)] = float(prog or 0)
            if eps:
                ids = sorted({t for (t, _s, _e) in eps})
                for i in range(0, len(ids), _CHUNK):
                    chunk = ids[i:i + _CHUNK]
                    marks = ','.join(['?'] * len(chunk))
                    c.execute("SELECT tmdb_id, season, episode, progress FROM playback_progress "
                              "WHERE media_type='episode' AND tmdb_id IN (%s)" % marks, chunk)
                    for tid, season, episode, prog in c.fetchall():
                        try:
                            key = (str(tid), int(season or 0), int(episode or 0))
                        except Exception:
                            continue
                        if key in eps:
                            out['episodes'][key] = float(prog or 0)
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return out
    except Exception:
        return None


def delete_local_progress(tmdb_id, content_type='movie', season=None, episode=None):
    """Sterge randurile de resume din tabela partajata playback_progress (sqlite direct).

    Aceeasi semantica ca trakt_sync.remove_local_progress, dar fara importul greu
    al trakt_sync pe calea Delete Resume. Intoarce True/False.
    """
    try:
        tid = str(tmdb_id)
        ct = str(content_type or 'movie').lower()
        if not os.path.exists(_DB_PATH):
            return False
        conn = sqlite3.connect(_DB_PATH, timeout=2.0)
        try:
            try:
                conn.execute('PRAGMA busy_timeout=2000')
            except Exception:
                pass
            c = conn.cursor()
            if ct == 'movie':
                c.execute("DELETE FROM playback_progress WHERE tmdb_id=? AND media_type='movie'", (tid,))
            elif season is not None and episode is not None:
                c.execute("DELETE FROM playback_progress WHERE tmdb_id=? AND media_type='episode' "
                          "AND season=? AND episode=?", (tid, int(season), int(episode)))
            elif season is not None:
                c.execute("DELETE FROM playback_progress WHERE tmdb_id=? AND media_type='episode' "
                          "AND season=?", (tid, int(season)))
            else:
                c.execute("DELETE FROM playback_progress WHERE tmdb_id=?", (tid,))
            conn.commit()
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return True
    except Exception:
        return False


def get_local_shows_with_progress_bulk(tmdb_ids):
    """Set de tmdb_id-uri de seriale care au macar un episod cu resume (o conexiune).

    None = citirea a esuat (apelantul lasa meniul din cache neatins).
    """
    try:
        ids = []
        seen = set()
        for x in (tmdb_ids or []):
            s = str(x or '')
            if s and s not in seen:
                seen.add(s)
                ids.append(s)
        if not ids:
            return set()
        if not os.path.exists(_DB_PATH):
            return set()
        conn = _connect()
        out = set()
        try:
            c = conn.cursor()
            for i in range(0, len(ids), _CHUNK):
                chunk = ids[i:i + _CHUNK]
                marks = ','.join(['?'] * len(chunk))
                c.execute("SELECT DISTINCT tmdb_id FROM playback_progress "
                          "WHERE media_type='episode' AND tmdb_id IN (%s)" % marks, chunk)
                for (tid,) in c.fetchall():
                    out.add(str(tid))
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return out
    except Exception:
        return None
