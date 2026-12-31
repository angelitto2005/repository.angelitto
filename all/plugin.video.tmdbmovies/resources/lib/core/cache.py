import json
import time
import zlib
import sqlite3
import os
import xbmcgui
from resources.lib.core.database import connect
from resources.lib.core.config import ADDON, ADDON_DATA_DIR

class MainCache:
    SOURCES_REV = 12

    @staticmethod
    def _scan_rev():
        """The source list depends on the Usenet pack settings: toggling one
        must not keep the old list for hours."""
        try:
            if (ADDON.getSetting('use_usenet_nzb') != 'true'
                    and ADDON.getSetting('use_easynews_direct') != 'true'):
                return 0
            only = 1 if ADDON.getSetting('usenet_nzb.episodes_only') == 'true' else 0
            both = 1 if ADDON.getSetting('usenet_nzb.search_mode') == '1' else 0
            try:
                pages = int(ADDON.getSetting('usenet_nzb.pack_pages') or '1')
            except (TypeError, ValueError):
                pages = 1
            return 1 + only * 4 + both * 8 + max(1, min(3, pages))
        except Exception:
            return 0

    @staticmethod
    def _indexer_rev():
        """The source list depends on which Usenet indexers are enabled: turning
        a new one on must re-ask Usenet instead of replaying the cached list."""
        try:
            if ADDON.getSetting('use_usenet_nzb') != 'true':
                return 0
            from resources.lib.usenet import config as _usenet_config
            entries = sorted('%s|%s' % ((item.get('url') or ''), (item.get('name') or ''))
                             for item in _usenet_config.indexers())
            return zlib.crc32(';'.join(entries).encode('utf-8')) % 1000003
        except Exception:
            return 0

    def source_rev(self):
        return (self.SOURCES_REV * 32 + self._scan_rev()) * 1000003 + self._indexer_rev()

    def __init__(self):
        self.dbcon = connect()
        self.dbcur = self.dbcon.cursor()
        self._create_tables()

    def _create_tables(self):
        try:
            self.dbcur.execute("""CREATE TABLE IF NOT EXISTS maincache 
                           (id text unique, data blob, expires integer)""")
            
            # Migration: add scanned_providers if missing.
            self.dbcur.execute("""CREATE TABLE IF NOT EXISTS sources_cache 
                           (id text unique, streams blob, failed_providers text, scanned_providers text, sort_opt text, expires integer)""")
            
            # Migration for existing users (try/except ignores if already exists)
            try:
                self.dbcur.execute("ALTER TABLE sources_cache ADD COLUMN scanned_providers text")
            except: pass
            try:
                self.dbcur.execute("ALTER TABLE sources_cache ADD COLUMN sort_opt text")
            except: pass
            try:
                self.dbcur.execute("ALTER TABLE sources_cache ADD COLUMN rev integer")
            except: pass
            
            self.dbcon.commit()
        except: pass

    def get(self, string):
        try:
            current_time = int(time.time())
            self.dbcur.execute("SELECT expires, data FROM maincache WHERE id = ?", (string,))
            result = self.dbcur.fetchone()
            if result:
                expires, data_blob = result
                if expires > current_time:
                    if isinstance(data_blob, bytes):
                        return json.loads(zlib.decompress(data_blob))
                    return json.loads(data_blob)
                else:
                    self.delete(string)
        except: pass
        return None

    def set(self, string, data, expiration=48):
        try:
            expires = int(time.time() + (expiration * 3600))
            json_data = json.dumps(data)
            compressed = zlib.compress(json_data.encode('utf-8'))
            self.dbcur.execute("INSERT OR REPLACE INTO maincache (id, data, expires) VALUES (?, ?, ?)", 
                               (string, compressed, expires))
            self.dbcon.commit()
        except: pass

    def delete(self, string):
        try:
            self.dbcur.execute("DELETE FROM maincache WHERE id = ?", (string,))
            self.dbcon.commit()
        except: pass

    def delete_prefix(self, prefix):
        try:
            self.dbcur.execute("DELETE FROM maincache WHERE id GLOB ?", (prefix + '*',))
            self.dbcon.commit()
        except: pass
            
    def delete_all(self):
        try:
            self.dbcur.execute("DELETE FROM maincache")
            self.dbcur.execute("DELETE FROM sources_cache") # Also clear sources
            self.dbcon.execute("VACUUM")
            self.dbcon.commit()
        except: pass

# --- NEW METHODS FOR SOURCES (MODIFIED) ---
    def get_source_cache(self, search_id):
        """Returneaza: (streams, error_providers, empty_providers, scanned_providers, sort_opt)
        sort_opt = optiunea de sortare folosita cand lista a fost salvata (None pt randuri vechi)."""
        try:
            current_time = int(time.time())
            self.dbcur.execute("SELECT expires, streams, failed_providers, scanned_providers, sort_opt, rev FROM sources_cache WHERE id = ?", (search_id,))
            result = self.dbcur.fetchone()
            
            if result:
                expires, streams_blob, failed_json, scanned_json, saved_sort_opt, saved_rev = result
                if expires > current_time and saved_rev == self.source_rev():
                    streams = []
                    if streams_blob:
                        try: streams = json.loads(zlib.decompress(streams_blob))
                        except: pass
                    
                    error_list = []
                    empty_list = []
                    if failed_json:
                        try:
                            parsed = json.loads(failed_json)
                            if isinstance(parsed, list):
                                # Old format: all providers are errors (retry)
                                error_list = parsed
                            elif isinstance(parsed, dict):
                                error_list = parsed.get('error', [])
                                empty_list = parsed.get('empty', [])
                        except: pass
                    
                    scanned_list = []
                    if scanned_json:
                        try: scanned_list = json.loads(scanned_json)
                        except: pass
                        
                    try: saved_sort_opt = int(saved_sort_opt)
                    except: saved_sort_opt = None
                    
                    return streams, error_list, empty_list, scanned_list, saved_sort_opt
                else:
                    self.delete_source_cache(search_id)
        except Exception as e:
            pass
        return None, None, None, None, None

    def get_source_caches_like(self, prefix):
        """Every unexpired source list whose id starts with prefix (one season)."""
        found = []
        try:
            current_time = int(time.time())
            self.dbcur.execute("SELECT streams FROM sources_cache WHERE id GLOB ? AND expires > ? AND rev = ?",
                               (prefix + '*', current_time, self.source_rev()))
            rows = self.dbcur.fetchall()
        except Exception:
            return found
        for (streams_blob,) in rows:
            if not streams_blob:
                continue
            try:
                streams = json.loads(zlib.decompress(streams_blob))
            except Exception:
                continue
            if isinstance(streams, list):
                found.append(streams)
        return found

    def set_source_cache(self, search_id, streams, error_providers, empty_providers, scanned_providers, expiration_hours, sort_opt=None):
        try:
            expires = int(time.time() + (expiration_hours * 3600))
            
            json_streams = json.dumps(streams)
            compressed_streams = zlib.compress(json_streams.encode('utf-8'))
            
            json_failed = json.dumps({"error": error_providers, "empty": empty_providers})
            json_scanned = json.dumps(scanned_providers)
            
            self.dbcur.execute("INSERT OR REPLACE INTO sources_cache (id, streams, failed_providers, scanned_providers, sort_opt, expires, rev) VALUES (?, ?, ?, ?, ?, ?, ?)", 
                               (search_id, compressed_streams, json_failed, json_scanned, sort_opt, expires, self.source_rev()))
            self.dbcon.commit()
        except: pass
        
    def delete_source_cache(self, search_id):
        try:
            self.dbcur.execute("DELETE FROM sources_cache WHERE id = ?", (search_id,))
            self.dbcon.commit()
        except: pass

def cache_object(function, string, url, json_output=True, expiration=48):
    cache = MainCache()
    cached_data = cache.get(string)
    if cached_data: return cached_data
    
    if isinstance(url, list): result = function(*url)
    else: result = function(url)
        
    if result:
        if json_output and hasattr(result, 'json'):
            try: data = result.json()
            except: data = result
        else: data = result
        cache.set(string, data, expiration=expiration)
        return data
    return None
    

# --- FAST CACHE (RAM) ---
# --- On-disk copy of the Up Next lists (instant first entry after a restart) ---
# The RAM fast cache (Window properties) is lost when Kodi restarts, and the
# service rebuilds both Up Next lists only after the startup sync (10-15s on a
# Mi Box). The last built list is also written to a small JSON file and served
# until the lists are invalidated (mark, sync, settings change); those bump a
# small generation file, so an old copy is never served after a change.
_UPNEXT_DISK_PREFIX = 'next_episodes_'
_UPNEXT_DISK_MAX_AGE = 7 * 86400


def _upnext_disk_gen():
    try:
        with open(os.path.join(ADDON_DATA_DIR, 'upnext_disk_gen.txt'), 'r') as _f:
            return _f.read().strip() or '0'
    except Exception:
        return '0'


def bump_upnext_disk_gen():
    try:
        _path = os.path.join(ADDON_DATA_DIR, 'upnext_disk_gen.txt')
        _tmp = _path + '.tmp.%d' % os.getpid()
        with open(_tmp, 'w') as _f:
            _f.write(str(time.time()))
        os.replace(_tmp, _path)
    except Exception:
        pass


def clear_upnext_disk_cache():
    """Full wipe of the on-disk Up Next copies (used by Clear cache/maintenance)."""
    bump_upnext_disk_gen()
    try:
        folder = ADDON_DATA_DIR
        for _name in os.listdir(folder):
            if _name.startswith('upnext_cache_'):
                try:
                    os.remove(os.path.join(folder, _name))
                except Exception:
                    pass
    except Exception:
        pass


def _upnext_disk_base(actual_key):
    import hashlib
    return os.path.join(ADDON_DATA_DIR,
                        'upnext_cache_' + hashlib.md5(actual_key.encode('utf-8')).hexdigest()[:16])


def _write_upnext_disk(actual_key, payload):
    try:
        base = _upnext_disk_base(actual_key)
        cur_gen = _upnext_disk_gen()
        path = base + '_' + cur_gen + '.json'
        tmp = path + '.tmp.%d.%d' % (os.getpid(), int(time.time() * 1000))
        with open(tmp, 'w', encoding='utf-8') as _f:
            _f.write(payload)
        os.replace(tmp, path)
        prefix = os.path.basename(base) + '_'
        folder = os.path.dirname(base) or '.'
        try:
            cur_gen_f = float(cur_gen)
        except Exception:
            cur_gen_f = None
        for _name in os.listdir(folder):
            if not (_name.startswith(prefix) and _name != os.path.basename(path)
                    and _name.endswith('.json')):
                continue
            # Only remove older generations; a concurrent writer may already
            # have written a newer generation after a bump.
            try:
                _g = _name[len(prefix):-5]
                _gf = float(_g) if cur_gen_f is not None else None
                if cur_gen_f is None or _gf is None or _gf < cur_gen_f:
                    os.remove(os.path.join(folder, _name))
            except Exception:
                pass
    except Exception:
        pass


def _read_upnext_disk(actual_key, version=None):
    try:
        path = _upnext_disk_base(actual_key) + '_' + _upnext_disk_gen() + '.json'
        if not os.path.exists(path):
            return None
        if time.time() - os.path.getmtime(path) > _UPNEXT_DISK_MAX_AGE:
            return None
        with open(path, 'r', encoding='utf-8') as _f:
            cache_obj = json.loads(_f.read())
        if version is not None and cache_obj.get('data_ver') != version:
            return None
        items = cache_obj.get('items')
        return items if isinstance(items, list) and items else None
    except Exception:
        return None


def get_fast_cache(key, fresh_only=False, version=None):
    """Returns data from RAM. Language + page_limit + select action + auto_play are part of the key to react instantly to setting changes.

    fresh_only=True: NU intoarce copia din fereastra stale-while-revalidate.
    Folosit de constructorul de liste (_list_build_wait), unde datele vechi nu
    pot insemna "alt proces a terminat build-ul" - exact confuzia care lasa
    una din variantele Up Next nereconstruita dupa un marcaj.

    version: pentru listele care depind de un snapshot (trending), cache-ul
    e valabil doar cat timp snapshot-ul are acelasi stamp. Altfel pagina 2
    ar putea veni din alt ranking decat pagina 1.
    """
    try:
        import xbmcgui
        from resources.lib.core.config import get_page_limit_index
        curr_lang = ADDON.getSetting('plot_language')
        curr_limit = get_page_limit_index()
        curr_select = ADDON.getSetting('select_ext_info') or '0'
        curr_autoplay = ADDON.getSetting('auto_play')
        actual_key = f"{key}_{curr_lang}_{curr_limit}_{curr_select}_{curr_autoplay}"

        window = xbmcgui.Window(10000)
        ver = window.getProperty("tmdbmovies_fast_cache_version")
        data = window.getProperty(f"tmdbmovies_fast_{actual_key}")

        if data:
            cache_obj = json.loads(data)
            if version is not None and cache_obj.get('data_ver') != version:
                return None
            if cache_obj.get('ver') == ver:
                return cache_obj.get('items')
            if fresh_only:
                return None
            # Stale fallback after a mark: old list renders, flags patched from DB.
            try:
                _ss = float(window.getProperty("tmdbmovies_watched_stale_since") or 0)
                if _ss > 0 and (time.time() - _ss) < UP_NEXT_STALE_MAX_S:
                    return cache_obj.get('items')
            except Exception:
                pass
        # RAM miss (e.g. after a Kodi restart): the Up Next list saved on disk.
        if not fresh_only and str(key).startswith(_UPNEXT_DISK_PREFIX):
            _disk = _read_upnext_disk(actual_key, version)
            if _disk:
                try:
                    _warm = {'ver': ver, 'items': _disk}
                    if version is not None:
                        _warm['data_ver'] = version
                    window.setProperty(f"tmdbmovies_fast_{actual_key}", json.dumps(_warm))
                except Exception:
                    pass
                return _disk
    except: pass
    return None

def set_fast_cache(key, items, version=None):
    """Saves data in RAM."""
    try:
        import xbmcgui
        from resources.lib.core.config import get_page_limit_index
        curr_lang = ADDON.getSetting('plot_language')
        curr_limit = get_page_limit_index()
        curr_select = ADDON.getSetting('select_ext_info') or '0'
        curr_autoplay = ADDON.getSetting('auto_play')
        actual_key = f"{key}_{curr_lang}_{curr_limit}_{curr_select}_{curr_autoplay}"

        window = xbmcgui.Window(10000)
        ver = window.getProperty("tmdbmovies_fast_cache_version")
        cache_obj = {'ver': ver, 'items': items}
        if version is not None:
            cache_obj['data_ver'] = version
        payload = json.dumps(cache_obj)
        window.setProperty(f"tmdbmovies_fast_{actual_key}", payload)
        if str(key).startswith(_UPNEXT_DISK_PREFIX):
            _write_upnext_disk(actual_key, payload)
    except: pass

# Stale window after a mark (kept here to avoid a tmdb_api import cycle).
UP_NEXT_STALE_MAX_S = 30.0


def upnext_stale_since():
    """Timestamp-ul la care s-a deschis fereastra stale-while-revalidate, sau 0.0.

    Defensiv pe citire: o valoare corupta NU trebuie sa blocheze invalidarea
    cache-urilor (float('abc') arunca si, intr-un try comun, ar opri tot blocul).
    """
    try:
        import xbmcgui
        v = xbmcgui.Window(10000).getProperty("tmdbmovies.upnext_stale_since")
        return float(v) if v else 0.0
    except Exception:
        return 0.0


def upnext_stale_active():
    try:
        _ss = upnext_stale_since()
        return _ss > 0 and (time.time() - _ss) < UP_NEXT_STALE_MAX_S
    except Exception:
        return False


def mark_upnext_cache_built(variant='', built_from=0.0):
    """Semnal cross-proces: lista Up Next a fost rescrisa ACUM in fast cache.

    Scris de build-ul real (api/tmdb_api.get_next_episodes) la fiecare scriere.
    Citit de safety pass-ul din player ca sa stie daca refreshul lui ar randa
    date vechi: in fereastra stale-while-revalidate `get_fast_cache` intoarce
    intentionat lista veche, deci "a terminat pre-randarea" nu inseamna "cache-ul
    e proaspat" (pre-randarea poate si sa renunte).

    Varianta conteaza: listele TMDb si provider se construiesc separat, iar un
    build al celeilalte variante nu face lista vizibila proaspata.

    built_from: momentul in care build-ul a CITIT randurile din DB. Stampul
    trebuie sa fie acela, nu momentul scrierii: un build pornit inainte de
    marcaj poate termina dupa el si ar scrie lista veche cu stamp „proaspat"
    (log real: build pornit 22:42:12.8, marcaj 22:42:21.4, scriere 22:42:28.6).
    """
    try:
        import xbmcgui
        w = xbmcgui.Window(10000)
        _now = str(built_from or time.time())
        w.setProperty('tmdbmovies.upnext_cache_built_at', _now)
        if variant in ('tmdb', 'provider'):
            w.setProperty('tmdbmovies.upnext_built_at_' + variant, _now)
        return True
    except Exception:
        return False


def upnext_cache_built_at(variant=''):
    """Timestamp-ul ultimului build Up Next scris in cache (0.0 = necunoscut).

    Cu `variant` citeste STRICT stampul acelei variante. Fara fallback pe cel
    generic: stampul generic e scris de ORICE build, deci un build al celeilalte
    variante "valida" poarta si refresh-ul randa lista veche (la primul stop
    dupa un restart al Kodi stampul variantei lipseste cu desavarsire).
    0.0 = varianta respectiva nu a fost construita in aceasta sesiune.
    """
    try:
        import xbmcgui
        w = xbmcgui.Window(10000)
        if variant in ('tmdb', 'provider'):
            return float(w.getProperty('tmdbmovies.upnext_built_at_' + variant) or 0)
        return float(w.getProperty('tmdbmovies.upnext_cache_built_at') or 0)
    except Exception:
        return 0.0


def upnext_built_for(variant):
    """Stampul de build relevant pentru lista Up Next de pe ecran.

    Varianta cunoscuta: STRICT stampul ei. Un build al celeilalte liste nu face
    lista vizibila proaspata, iar acceptarea lui duce la re-randare pe cache
    vechi (log 19:34, mansh: pass-ul a validat stampul listei tmdb in timp ce pe
    ecran era lista provider).

    Varianta necunoscuta: stampul generic, deliberat. Daca nu se poate rezolva
    din calea de la stop, nici din cea live (list_render.upnext_variant_from_path)
    si nici din amintirea ultimei randari reale, atunci containerul nu e un
    folder Up Next (orice randare reala a unei liste Up Next scrie amintirea),
    deci nu exista cache Up Next de aparat.

    De ce NU cerem ambele stampuri cand varianta e necunoscuta: cine are lista
    TMDb dezactivata din setari (tmdb_upnext_enabled=false) nu o construieste
    niciodata, deci stampul ei ramine 0 pentru totdeauna - conditia nu s-ar
    implini, safety pass-ul ar expira si lista nu s-ar mai reimprospata deloc.
    """
    try:
        if variant in ('tmdb', 'provider'):
            return upnext_cache_built_at(variant)
        return upnext_cache_built_at('')
    except Exception:
        return 0.0


def _playback_active():
    """True cat timp ruleaza un episod.

    In timpul redarii lista Up Next nu e pe ecran, deci nu are rost sa o
    golim - si nimeni nu se uita la ea pana la urmatorul Container.Refresh.
    Masurat pe debug log: lista era scrisa la 00:30:02 (85%), si la randarea
    de la stop (00:30:24) cache-ul era din nou gol -> light path-ul rata ->
    ~2.8s de import tmdb_api + DialogBusy peste 6s. Nu am urmarit cine o
    goleste (ghost scraper, daemonii de refresh, sync-urile) pentru ca orice
    gard pus la un singur apelator se poate ocoli. Gardul e aici, in punctul
    central, si acopera orice golire, indiferent de origine.
    Plagiu de 6h: daca monitorul ar muri inainte sa stinga flagul, lista ar
    ramane blocata pana la restart. Timestampul face gardul sa se auto-repara.
    """
    try:
        import xbmcgui
        w = xbmcgui.Window(10000)
        if w.getProperty('tmdbmovies.playback_active') != 'true':
            return False
        return (time.time() - float(w.getProperty('tmdbmovies.playback_since') or 0)) < 21600
    except Exception:
        return False


def set_playback_active(active):
    try:
        import xbmcgui
        w = xbmcgui.Window(10000)
        if active:
            w.setProperty('tmdbmovies.playback_active', 'true')
            w.setProperty('tmdbmovies.playback_since', str(time.time()))
        else:
            w.clearProperty('tmdbmovies.playback_active')
            w.clearProperty('tmdbmovies.playback_since')
    except Exception:
        pass




def clear_list_fast_cache(force=False, stale_ok=False, keep_upnext=False):
    """Invalideaza DOAR listele (fast cache), pastrind cache-ul RAM de metadate.

    Watched status nu schimba metadatele (titluri/ploturi/sezoane/imagini), dar
    clear_all_fast_cache() bumpa si versiunea de metadate -> dupa FIECARE episod
    vazut, listele se re-construiau cu toate cererile TMDb de la zero (secunde
    bune de spinner la revenirea in Up Next). Aici listele se re-build din DB,
    iar metadatele raman instant din cache.

    FEREASTA STALE-WHILE-REVALIDATE: dupa un marcaj, lista se pastreaza intentionat
    ca "veche" (max UP_NEXT_STALE_MAX_S), ca sa nu ramana containerul negru cu
    BusyDialog in timp ce pre-randarea rescrie lista in fundal. Orice golire in
    acest interval - inclusiv cea din daemonii de refresh ai providerului
    (trakt/mdblist/simkl/punchplay/local) - ar reface lista de la zero si ar
    reintroduce exact problema pe care o rezolvam. Deci golirea e amanata.
    Corectitudinea nu depinde de asta: carpe-ul din tmdb_api ignora cache-ul
    dupa prag, iar pre-randarea il rescrie imediat ce termina.
    """
    # force: invalidate everything; Up Next is kept separately.
    if not force:
        if upnext_stale_active():
            return
        if _playback_active():
            return
    try:
        import xbmcgui
        window = xbmcgui.Window(10000)
        window.setProperty("tmdbmovies_fast_cache_version", str(time.time()))
        if not keep_upnext:
            bump_upnext_disk_gen()
        if stale_ok:
            # Mark invalidation: old list stays usable as fallback.
            window.setProperty("tmdbmovies_watched_stale_since", str(time.time()))
        else:
            # Normal invalidation: old list must not be served.
            window.clearProperty("tmdbmovies_watched_stale_since")
    except: pass


def notify_tvui_rows_changed():
    """Semnal pentru interfata TV: listele curente trebuie reincarcate."""
    try:
        import xbmcgui
        xbmcgui.Window(10000).setProperty('tmdbmovies_tv_rows', str(time.time()))
    except Exception:
        pass


def clear_all_fast_cache(force=False):
    try:
        import xbmcgui
        window = xbmcgui.Window(10000)
        # Keep the list version in the stale window so renders stay instant.
        _stale = (not force) and (upnext_stale_active() or _playback_active())
        if not _stale:
            window.setProperty("tmdbmovies_fast_cache_version", str(time.time()))
            bump_upnext_disk_gen()
            try:
                window.clearProperty("tmdbmovies_watched_stale_since")
            except Exception:
                pass
        window.setProperty("tmdbmovies_ram_cache_version", str(time.time()))
    except: pass


# Ensure ram cache version is initialized on first access
def _ensure_ram_cache_ver():
    try:
        w = _get_ram_window()
        if not w.getProperty("tmdbmovies_ram_cache_version"):
            w.setProperty("tmdbmovies_ram_cache_version", str(time.time()))
    except:
        pass


# RAM meta cache (Window Properties).
_RAM_WINDOW = None

def _get_ram_window():
    global _RAM_WINDOW
    if _RAM_WINDOW is None:
        import xbmcgui
        _RAM_WINDOW = xbmcgui.Window(10000)
    return _RAM_WINDOW

_RAM_TTL = 168 * 3600  # 7 days in seconds

def ram_cache_get(tag, key):
    """Generic RAM cache get. Checks version + TTL."""
    try:
        w = _get_ram_window()
        ver = w.getProperty("tmdbmovies_ram_cache_version")
        raw = w.getProperty(f'tmdb_ram_{tag}_{key}')
        if not raw:
            return None
        import json
        data = json.loads(raw)
        if data.get('_ver') != ver:
            w.clearProperty(f'tmdb_ram_{tag}_{key}')
            return None
        expires = data.get('_expires', 0)
        if time.time() > expires:
            w.clearProperty(f'tmdb_ram_{tag}_{key}')
            return None
        return data.get('meta')
    except:
        return None

def ram_cache_set(tag, key, data, ttl=_RAM_TTL):
    """Generic RAM cache set."""
    try:
        import json
        w = _get_ram_window()
        ver = w.getProperty("tmdbmovies_ram_cache_version")
        cache_obj = {'meta': data, '_expires': time.time() + ttl, '_ver': ver}
        w.setProperty(f'tmdb_ram_{tag}_{key}', json.dumps(cache_obj))
    except:
        pass

def ram_cache_get_tvshow(tmdb_id):
    return ram_cache_get('tv', tmdb_id)

def ram_cache_set_tvshow(tmdb_id, data, ttl=_RAM_TTL):
    ram_cache_set('tv', tmdb_id, data, ttl)

def ram_cache_get_season(tmdb_id, season_num):
    return ram_cache_get('season', f'{tmdb_id}_{season_num}')

def ram_cache_set_season(tmdb_id, season_num, data, ttl=_RAM_TTL):
    ram_cache_set('season', f'{tmdb_id}_{season_num}', data, ttl)

def ram_cache_clear_all():
    """Clear all RAM cache by bumping version. All entries with old ver become stale."""
    try:
        w = _get_ram_window()
        w.setProperty("tmdbmovies_ram_cache_version", str(time.time()))
    except:
        pass

# Global RAM meta pool (plain dict).
_RAM_META_POOL = {}
_RAM_META_POOL_MAX = 500

def ram_pool_get(tmdb_id):
    """O(1) dict lookup — instant, no serialization."""
    return _RAM_META_POOL.get(str(tmdb_id))

def ram_pool_set(tmdb_id, data):
    """Store metadata in global pool. Silently skips if pool is full."""
    if len(_RAM_META_POOL) >= _RAM_META_POOL_MAX:
        return
    _RAM_META_POOL[str(tmdb_id)] = data

def ram_pool_clear():
    _RAM_META_POOL.clear()

def warm_ram_pool_from_db():
    """Load most recent non‑expired metadata entries into the global RAM pool.
    Called once at service startup — makes trending lists load instantly
    for shows the user has already browsed."""
    try:
        conn = sqlite3.connect(os.path.join(ADDON_DATA_DIR, 'trakt_sync.db'), timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        c = conn.cursor()
        now = int(time.time())
        c.execute("SELECT tmdb_id, media_type, data FROM meta_cache_items WHERE expires > ? ORDER BY rowid DESC LIMIT ?", (now, _RAM_META_POOL_MAX))
        rows = c.fetchall()
        conn.close()
        count = 0
        for tmdb_id, media_type, data_blob in rows:
            try:
                if isinstance(data_blob, bytes):
                    data = json.loads(zlib.decompress(data_blob))
                else:
                    data = json.loads(data_blob)
                _RAM_META_POOL[str(tmdb_id)] = data
                count += 1
            except:
                pass
        if count:
            from resources.lib.core.utils import log
            log(f"[CACHE] RAM meta pool warmed with {count} entries")
    except Exception as e:
        from resources.lib.core.utils import log
        log(f"[CACHE] RAM meta pool warmup skipped: {e}")

