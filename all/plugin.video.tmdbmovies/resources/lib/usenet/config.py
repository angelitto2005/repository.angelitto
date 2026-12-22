"""The settings from Settings > Usenet, read in the shape the engine wants."""

import hashlib
import json
import os
import re
import threading
import time

PORT_BY_CHOICE = ('563', '443', '119')
CLIENT_AGENTS = (
    '',
    'SABnzbd/4.4.2',
    'NZBGet/21.1',
    'Sonarr/4.0.12.2823',
    'Radarr/5.18.4.9677',
    'Prowlarr/1.30.2.4933',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    '',
)
CUSTOM_CLIENT = 7
DEFAULT_TIMEOUT = 20
DEFAULT_CONNECTIONS = 20
DEFAULT_PREFETCH_MB = 12
DEFAULT_CACHE_MB = 36
DEFAULT_HOLE_PERCENT = 2
DEFAULT_HOLE_CONSECUTIVE = 4
NZB_KEEP_SECONDS = 3 * 86400
NZB_MAX_BYTES = 256 * 1024 * 1024
INDEXER_SLOTS = 6
PROVIDER_SLOTS = 3
NZBINDEX_URL = 'https://www.nzbindex.com'
BINSEARCH_URL = 'https://www.binsearch.info'
NZBKING_URL = 'https://www.nzbking.com'


def addon():
    from resources.lib.core.config import ADDON
    return ADDON


def text(key, default=''):
    try:
        value = addon().getSetting(key)
    except Exception:
        return default
    if value is None or value == '':
        return default
    return value


def flag(key, default=False):
    value = str(text(key, '')).strip().lower()
    if not value:
        return default
    return value in ('true', '1', 'yes', 'on')


def number(key, default, low=None, high=None):
    try:
        value = int(float(str(text(key, '')).strip()))
    except Exception:
        value = default
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


# -- files ---------------------------------------------------------------------

def profile_dir():
    try:
        import xbmcvfs
        path = xbmcvfs.translatePath(addon().getAddonInfo('profile'))
    except Exception:
        return ''
    path = path.replace('\\', '/')
    return path if path.endswith('/') else path + '/'


def data_file(name):
    return profile_dir() + name


def nzb_dir():
    path = profile_dir() + 'usenet/nzb/'
    try:
        if not os.path.isdir(path):
            os.makedirs(path)
    except Exception:
        return ''
    return path


def nzb_key(url):
    """Same key everywhere: md5 of the NZB link, without the API key on disk."""
    return hashlib.md5((url or '').encode('utf-8')).hexdigest()


def episode_token(key, season=None, episode=None, alt_season=None, alt_episode=None):
    """The plan/session name for one episode of a pack; the NZB keeps its key."""
    parts = []
    for one_season, one_episode in ((season, episode), (alt_season, alt_episode)):
        try:
            part = 's%02de%02d' % (int(one_season), int(one_episode))
        except (TypeError, ValueError):
            continue
        if part not in parts:
            parts.append(part)
    if not parts:
        return key
    return hashlib.md5(('%s %s' % (key, ' '.join(parts))).encode('utf-8')).hexdigest()


# -- what the NZB really holds, kept between listings ----------------------------

RELEASE_KEEP_SECONDS = 45 * 86400
RELEASE_MAX = 500
_RELEASE_LOCK = threading.Lock()
_RELEASE_CACHE = {'path': None, 'mtime': None, 'data': None}


def release_records():
    """Every release the engine has opened: {nzb key: {'pack', 'episodes', 'played', 'nested'}}."""
    path = data_file('usenet_packs.json')
    if not path:
        return {}
    try:
        mtime = os.stat(path).st_mtime
    except Exception:
        return {}
    cached = _RELEASE_CACHE
    if (cached['path'] == path and cached['mtime'] == mtime
            and cached['data'] is not None):
        return dict(cached['data'])
    try:
        with open(path, encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return {}
    if not isinstance(data, dict):
        data = {}
    cached['path'] = path
    cached['mtime'] = mtime
    cached['data'] = data
    return dict(data)


def remember_release(key, info, played=True):
    """Keep the file list the engine saw, so the source list can label the release."""
    if not key or not isinstance(info, dict):
        return
    path = data_file('usenet_packs.json')
    if not path:
        return
    now = time.time()
    with _RELEASE_LOCK:
        records = release_records()
        record = dict(records.get(key) or {})
        for name in ('pack', 'episodes', 'per_episode', 'nested', 'open_pack', 'subs'):
            if name in info:
                record[name] = info[name]
        record['at'] = now
        if played:
            record['played'] = 1
        records[key] = record
        kept = sorted(((name, value) for name, value in records.items()
                       if now - (value.get('at') or 0) < RELEASE_KEEP_SECONDS),
                      key=lambda pair: pair[1].get('at') or 0, reverse=True)[:RELEASE_MAX]
        try:
            temp = path + '.tmp'
            with open(temp, 'w', encoding='utf-8') as handle:
                json.dump(dict(kept), handle)
            os.replace(temp, path)
        except Exception:
            _RELEASE_CACHE['data'] = None
            return
        try:
            _RELEASE_CACHE['path'] = path
            _RELEASE_CACHE['mtime'] = os.stat(path).st_mtime
            _RELEASE_CACHE['data'] = dict(kept)
        except Exception:
            _RELEASE_CACHE['data'] = None


RAR_INDEX_MAX = 120
_RAR_INDEX_LOCK = threading.Lock()


def nzb_data_key(data):
    """A stable key for the NZB bytes, for callers that have no file key."""
    return hashlib.sha1(data or b'').hexdigest()[:20]


def rar_index(key):
    """Episode starts already found in this release: {name: [volume, offset, length]}.

    Walking a 40 volume season pack costs one head per volume, so the walk is
    kept and the next episode is served straight from it.
    """
    if not key:
        return {}
    try:
        with open(data_file('usenet_rar_index.json'), encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return {}
    record = (data or {}).get(key) if isinstance(data, dict) else None
    files = (record or {}).get('files') if isinstance(record, dict) else None
    return files if isinstance(files, dict) else {}


def remember_rar_index(key, found):
    """Keep the episode starts of one release, so the next episode skips the walk."""
    if not key or not isinstance(found, dict) or not found:
        return
    path = data_file('usenet_rar_index.json')
    if not path:
        return
    now = time.time()
    with _RAR_INDEX_LOCK:
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
        except Exception:
            data = {}
        data = data if isinstance(data, dict) else {}
        record = data.get(key) if isinstance(data.get(key), dict) else {}
        files = dict(record.get('files') or {})
        files.update(found)
        data[key] = {'at': now, 'files': files}
        kept = sorted(((name, value) for name, value in data.items()
                       if now - ((value or {}).get('at') or 0) < RELEASE_KEEP_SECONDS),
                      key=lambda pair: pair[1].get('at') or 0, reverse=True)[:RAR_INDEX_MAX]
        try:
            temp = path + '.tmp'
            with open(temp, 'w', encoding='utf-8') as handle:
                json.dump(dict(kept), handle)
            os.replace(temp, path)
        except Exception:
            pass


def volume_sizes(key):
    """Decoded sizes of the archive volumes already measured for this NZB.

    A poster that gives no decoded size in the subject makes every volume cost
    one article read before playback; the sizes never change, so they are kept.
    """
    if not key:
        return {}
    try:
        with open(data_file('usenet_volume_sizes.json'), encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return {}
    record = (data or {}).get(key) if isinstance(data, dict) else None
    sizes = (record or {}).get('sizes') if isinstance(record, dict) else None
    result = {}
    if isinstance(sizes, dict):
        for name, value in sizes.items():
            try:
                result[int(name)] = int(value)
            except (TypeError, ValueError):
                continue
    return result


def remember_volume_sizes(key, count, sizes):
    """Keep the measured volume sizes, so the next open needs no article."""
    if not key or not isinstance(sizes, dict) or not sizes:
        return
    path = data_file('usenet_volume_sizes.json')
    if not path:
        return
    now = time.time()
    with _RAR_INDEX_LOCK:
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
        except Exception:
            data = {}
        data = data if isinstance(data, dict) else {}
        record = data.get(key) if isinstance(data.get(key), dict) else {}
        if int(record.get('count') or 0) != int(count or 0):
            record = {'count': int(count or 0), 'sizes': {}}
        kept_sizes = dict(record.get('sizes') or {})
        for index, size in sizes.items():
            if int(size or 0) > 0:
                kept_sizes[str(int(index))] = int(size)
        data[key] = {'at': now, 'count': int(count or 0), 'sizes': kept_sizes}
        kept = sorted(((name, value) for name, value in data.items()
                       if now - ((value or {}).get('at') or 0) < RELEASE_KEEP_SECONDS),
                      key=lambda pair: pair[1].get('at') or 0, reverse=True)[:RAR_INDEX_MAX]
        try:
            temp = path + '.tmp'
            with open(temp, 'w', encoding='utf-8') as handle:
                json.dump(dict(kept), handle)
            os.replace(temp, path)
        except Exception:
            pass


def seven_layout(key):
    """What an earlier open learned from a 7z archive header.

    The header sits at the end of the set, so learning it costs article reads.
    It never changes for a posted NZB: keeping it makes the next open
    immediate and tells the plugin, without any read, that an encrypted set
    has to go to the local server.
    """
    if not key:
        return {}
    try:
        with open(data_file('usenet_seven.json'), encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return {}
    record = (data or {}).get(key) if isinstance(data, dict) else None
    return record if isinstance(record, dict) else {}


def remember_seven_layout(key, record):
    """Keep the 7z header facts of this NZB for the next open."""
    if not key or not isinstance(record, dict) or not record:
        return
    path = data_file('usenet_seven.json')
    if not path:
        return
    now = time.time()
    with _RAR_INDEX_LOCK:
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
        except Exception:
            data = {}
        data = data if isinstance(data, dict) else {}
        record = dict(record)
        record['at'] = now
        data[key] = record
        kept = sorted(((name, value) for name, value in data.items()
                       if now - ((value or {}).get('at') or 0) < RELEASE_KEEP_SECONDS),
                      key=lambda pair: pair[1].get('at') or 0, reverse=True)[:RAR_INDEX_MAX]
        try:
            temp = path + '.tmp'
            with open(temp, 'w', encoding='utf-8') as handle:
                json.dump(dict(kept), handle)
            os.replace(temp, path)
        except Exception:
            pass


def nzb_path(key):
    folder = nzb_dir()
    return (folder + key + '.nzb') if folder else ''


def cleanup_nzb(max_age=NZB_KEEP_SECONDS, max_bytes=NZB_MAX_BYTES):
    """Drop old NZBs, then the oldest ones until the folder fits max_bytes.

    A plan only needs its NZB while it is built or reused, so an old file is
    worth nothing; the size cap keeps a long browsing session from growing the
    profile without bound.
    """
    folder = nzb_dir()
    if not folder:
        return
    import time
    now = time.time()
    try:
        names = os.listdir(folder)
    except Exception:
        return
    kept = []
    for name in names:
        path = folder + name
        try:
            stat = os.stat(path)
            if now - stat.st_mtime > max_age:
                os.remove(path)
                continue
            kept.append((stat.st_mtime, stat.st_size, path))
        except Exception:
            continue
    total = sum(size for _mtime, size, _path in kept)
    if total <= max_bytes:
        return
    for _mtime, size, path in sorted(kept):
        try:
            os.remove(path)
            total -= size
        except Exception:
            continue
        if total <= max_bytes:
            break


# -- prefs ---------------------------------------------------------------------

def enabled():
    return flag('use_usenet_nzb')


def episodes_only():
    return flag('usenet_nzb.episodes_only', True)


def min_size_bytes():
    return number('usenet_nzb.min_size_mb', 50, 0, 500) * 1024 * 1024


def max_results():
    return number('usenet_nzb.max_results', 30, 5, 100)


def pack_pages():
    """How many pages a season-pack search may read while 1080p/720p packs are missing."""
    return number('usenet_nzb.pack_pages', 1, 1, 3)


def indexer_agent():
    """The identity sent to indexers; empty means the add-on's own name."""
    choice = number('usenet_nzb.client', 0, 0, len(CLIENT_AGENTS) - 1)
    if choice == CUSTOM_CLIENT:
        return str(text('usenet_nzb.user_agent', '')).strip()
    return CLIENT_AGENTS[choice]


def health_mode():
    """0 = off, 1 = before playing; saved NZBs are also checked in the list."""
    raw = str(text('usenet_nzb.health', '')).strip()
    try:
        value = int(float(raw))
    except Exception:
        value = 1
    if value > 1:
        value = 1
        try:
            addon().setSetting('usenet_nzb.health', '1')
        except Exception:
            pass
    return max(0, value)


def dovi_enabled():
    """Read FEL/MEL/P7 from the first megabytes of the release."""
    return flag('usenet_nzb.dovi', True)


def timeout():
    return number('usenet_nzb.timeout', DEFAULT_TIMEOUT, 10, 60)


def prefetch_bytes():
    return number('usenet_nzb.prefetch_mb', DEFAULT_PREFETCH_MB, 4, 64) * 1024 * 1024


def cache_bytes():
    return number('usenet_nzb.cache_mb', DEFAULT_CACHE_MB, 8, 128) * 1024 * 1024


def age_badge():
    return flag('usenet_nzb.age_badge', True)


def grabs_badge():
    """How many times the NZB was grabbed - a good sign it is still there."""
    return flag('usenet_nzb.grabs_badge', True)


def hole_filling():
    """Keep playing a slightly damaged release instead of refusing it."""
    return flag('usenet_nzb.hole_filling', True)


def hole_percent():
    """0 = no percentage limit, otherwise how much of the read data may be missing."""
    return number('usenet_nzb.hole_percent', DEFAULT_HOLE_PERCENT, 0, 10)


def hole_consecutive():
    """0 = no run limit, otherwise how many articles in a row may be gone."""
    return number('usenet_nzb.hole_consecutive', DEFAULT_HOLE_CONSECUTIVE, 0, 30)


def performance_profile():
    """0 auto, 1 low-end, 2 fast, 3 custom - see engine.PROFILE_*."""
    return number('usenet_nzb.performance', 0, 0, 3)


def player_options(season=None, episode=None, alt_season=None, alt_episode=None):
    options = {'timeout': timeout(), 'prefetch_bytes': prefetch_bytes(),
               'cache_bytes': cache_bytes(), 'profile': performance_profile(),
               'hole_filling': hole_filling(), 'hole_percent': hole_percent(),
               'hole_consecutive': hole_consecutive(), 'health': health_mode(),
               'disc': flag('usenet_nzb.allow_iso', False)}
    try:
        options['season'] = int(season)
        options['episode'] = int(episode)
    except (TypeError, ValueError):
        pass
    try:
        options['alt_season'] = int(alt_season)
        options['alt_episode'] = int(alt_episode)
    except (TypeError, ValueError):
        pass
    return options


# -- providers -----------------------------------------------------------------

def provider_enabled(index):
    return flag('usenet_nzb.provider%d.enabled' % index, True)


def provider(index):
    if not provider_enabled(index):
        return None
    host = str(text('usenet_nzb.provider%d.host' % index, '')).strip()
    if not host:
        return None
    if '://' in host:
        host = host.split('://', 1)[1]
    host = host.split('/', 1)[0].strip()
    if not host:
        return None
    port = PORT_BY_CHOICE[number('usenet_nzb.provider%d.port' % index, 0, 0, 2)]
    return {
        'index': index,
        'label': host,
        'host': host,
        'port': int(port),
        'ssl': flag('usenet_nzb.provider%d.ssl' % index, True),
        'connections': number('usenet_nzb.provider%d.connections' % index, DEFAULT_CONNECTIONS, 1, 60),
        'user': str(text('usenet_nzb.provider%d.user' % index, '')).strip(),
        'password': str(text('usenet_nzb.provider%d.password' % index, '')),
        'backup': index > 1 and flag('usenet_nzb.provider%d.backup' % index, True),
        'timeout': timeout(),
    }


def providers():
    return [item for item in (provider(number) for number in range(1, PROVIDER_SLOTS + 1)) if item]


def primary_providers():
    marked = [item for item in providers() if not item.get('backup')]
    return marked or providers()[:1]


def backup_providers():
    primary = set(item.get('index') for item in primary_providers())
    return [item for item in providers() if item.get('backup') and item.get('index') not in primary]


_PROVIDER_NAMES = {
    'easynews.com': 'EasyNews',
    'newshosting.com': 'Newshosting',
    'tweaknews.eu': 'TweakNews',
    'tweak-news.eu': 'TweakNews',
    'thundernews.com': 'Thundernews',
    'eweka.nl': 'Eweka',
    'usenetserver.com': 'UsenetServer',
    'frugalusenet.com': 'Frugal Usenet',
    'blocknews.net': 'BlockNews',
    'newsdemon.com': 'NewsDemon',
    'usenetexpress.com': 'UsenetExpress',
    'vipernews.com': 'ViperNews',
    'giganews.com': 'GigaNews',
    'xsusenet.com': 'XS Usenet',
}

STATE_FILE = 'usenet_state.json'
PRIMARY_DOWN_SECONDS = 600


def provider_name(item):
    """'news.easynews.com' -> 'EasyNews' - what the user sees in the list."""
    host = str((item or {}).get('host') or '').lower()
    if not host:
        return ''
    for key, name in _PROVIDER_NAMES.items():
        if host == key or host.endswith('.' + key):
            return name
    cleaned = re.sub(r'^(news|secure|ssl|reader)\.', '', host)
    return cleaned.split('.')[0].capitalize()


def state():
    try:
        import json
        with open(data_file(STATE_FILE), encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _state_update(values):
    import json
    data = state()
    data.update(values)
    path = data_file(STATE_FILE)
    if not path:
        return
    try:
        temp = path + '.tmp'
        with open(temp, 'w', encoding='utf-8') as handle:
            json.dump(data, handle)
        os.replace(temp, path)
    except Exception:
        pass


def mark_primary_down(seconds=PRIMARY_DOWN_SECONDS):
    """The primary refused a connection: the backup answers until this expires."""
    import time
    _state_update({'primary_down_until': time.time() + seconds})


def clear_primary_down():
    import time
    if state().get('primary_down_until'):
        _state_update({'primary_down_until': 0, 'primary_ok_at': time.time()})


def provider_down():
    import time
    try:
        return float(state().get('primary_down_until') or 0) > time.time()
    except Exception:
        return False


def active_provider_name():
    """The provider asked first: the primary, or the backup while it is down."""
    primary = primary_providers()
    backup = backup_providers()
    if primary and not (backup and provider_down()):
        return provider_name(primary[0])
    if backup:
        return provider_name(backup[0])
    return provider_name(primary[0]) if primary else ''


def providers_ready():
    return all(item.get('user') and item.get('password') for item in primary_providers())


# -- indexers ------------------------------------------------------------------

_PRESETS = {
    'nzbgeek': 'NZBgeek', 'api.nzbgeek.info': 'NZBgeek',
    'nzbfinder': 'NZBFinder', 'nzbfinder.ws': 'NZBFinder',
    'drunkenslug': 'DrunkenSlug', 'drunkenslug.com': 'DrunkenSlug',
    'nzbplanet': 'NZBPlanet', 'api.nzbplanet.net': 'NZBPlanet',
    'nzbsu': 'nzb.su', 'api.nzb.su': 'nzb.su',
    'althub': 'altHUB', 'api.althub.co.za': 'altHUB',
    'ninjacentral': 'NinjaCentral', 'ninjacentral.co.za': 'NinjaCentral',
    'usenet-crawler': 'Usenet Crawler', 'usenet-crawler.com': 'Usenet Crawler',
    'nzbstars': 'NZBStars', 'nzbstars.com': 'NZBStars',
    'tabula-rasa': 'Tabula Rasa', 'tabula-rasa.pw': 'Tabula Rasa',
    'nzb.su': 'nzb.su',
    'nzb.info': 'NZB.Info', 'api.nzb.info': 'NZB.Info',
    'nzb.life': 'NZB.Life', 'api.nzb.life': 'NZB.Life',
}


def normalise_url(value):
    url = str(value or '').strip().split('?', 1)[0].rstrip('/')
    if not url:
        return ''
    if not re.match(r'https?://', url, re.I):
        url = 'https://' + url
    if not url.lower().endswith('/api'):
        url += '/api'
    return url


def indexer_name(url):
    host = re.sub(r'^https?://', '', str(url or ''), flags=re.I).split('/', 1)[0].lower()
    host = host.split(':', 1)[0]
    for key, name in _PRESETS.items():
        if host == key or host.startswith(key + '.') or host.endswith('.' + key):
            return name
    cleaned = re.sub(r'^(api|www|feed)\.', '', host)
    for key, name in _PRESETS.items():
        if cleaned == key:
            return name
    labels = cleaned.split('.') if cleaned else []
    if len(labels) > 1 and len(labels[0]) <= 4:
        # nzb.info / nzb.life share the first label: keep the domain too.
        return labels[0].upper() + '.' + labels[1].capitalize()
    return labels[0].capitalize() if labels else 'Indexer'


def split_entry(chunk):
    """'https://api.site.com : KEY' -> ('https://api.site.com', 'KEY').

    The colon of 'https:' is not the separator, so the last colon wins, and only
    when what follows it looks like a key: no slash, no space. A '|' or a plain
    space still work, and '?apikey=KEY' links are understood too.
    """
    chunk = (chunk or '').strip()
    if not chunk:
        return '', ''
    known = re.search('[?&]apikey=([^& ]+)', chunk, re.I)
    if known:
        return chunk[:known.start()], known.group(1)
    if '|' in chunk:
        url, key = chunk.split('|', 1)
        return url.strip(), key.strip()
    at = chunk.rfind(':')
    if at > 0:
        url = chunk[:at].strip()
        key = chunk[at + 1:].strip()
        if key and not any(ch in key for ch in '/?&') and not any(ch.isspace() for ch in key):
            if '://' in url or ('.' in url and not any(ch.isspace() for ch in url)):
                return url, key
    pieces = chunk.split(None, 1)
    return pieces[0], (pieces[1].strip() if len(pieces) > 1 else '')


def _indexer(url, key):
    url = normalise_url(url)
    key = str(key or '').strip()
    if not url or not key or any(ch.isspace() for ch in key):
        return None
    return {'name': indexer_name(url), 'url': url, 'key': key}


def parse_indexers(raw):
    """'address : key, address : key' -> [{'name', 'url', 'key'}]."""
    found = []
    for chunk in re.split('[,;\n]+', str(raw or '')):
        item = _indexer(*split_entry(chunk))
        if item:
            found.append(item)
    return found


def indexer_slot(number):
    """One of the six indexer slots, or None when it is off or incomplete.

    'full' marks an unlimited account: it is asked together with the free
    built-ins instead of the quota-saving Free/Trial loop.
    """
    if not flag('usenet_nzb.indexer%d.enabled' % number, False):
        return None
    item = _indexer(text('usenet_nzb.indexer%d.url' % number, ''),
                    text('usenet_nzb.indexer%d.key' % number, ''))
    if item:
        item['full'] = flag('usenet_nzb.indexer%d.full' % number, False)
    return item


def nzbindex_enabled():
    """The built-in free search; no account and no key."""
    return flag('usenet_nzb.nzbindex', True)


def binsearch_enabled():
    """The second free search; it reads the site's HTML, so it is opt-in."""
    return flag('usenet_nzb.binsearch', False)


def nzbking_enabled():
    """The third free search; its HTML search is opt-in and rate-limited."""
    return flag('usenet_nzb.nzbking', False)


def indexers():
    """The slots in order, then the extra comma list; one entry per address."""
    found = []
    seen = set()
    if nzbindex_enabled():
        # Asked first: a free search should not spend a paid indexer's quota.
        found.append({'name': 'NZBIndex', 'url': NZBINDEX_URL, 'key': 'free',
                      'builtin': 'nzbindex'})
        seen.add(NZBINDEX_URL)
    if binsearch_enabled():
        found.append({'name': 'Binsearch', 'url': BINSEARCH_URL, 'key': 'free',
                      'builtin': 'binsearch'})
        seen.add(BINSEARCH_URL)
    if nzbking_enabled():
        found.append({'name': 'NZBKing', 'url': NZBKING_URL, 'key': 'free',
                      'builtin': 'nzbking'})
        seen.add(NZBKING_URL)
    for number in range(1, INDEXER_SLOTS + 1):
        item = indexer_slot(number)
        if item and item['url'] not in seen:
            seen.add(item['url'])
            found.append(item)
    for item in parse_indexers(text('usenet_nzb.indexers', '')):
        if item['url'] not in seen:
            seen.add(item['url'])
            found.append(item)
    return found


def fetch_mode():
    """'sequential' asks the free built-ins and the Full keyed indexers together,
    then the Free/Trial keyed ones one at a time; 'parallel' asks all at once."""
    return 'parallel' if number('usenet_nzb.fetch_mode', 0, 0, 1) == 1 else 'sequential'


def stop_after():
    """In sequential mode the next Free/Trial indexer is asked while fewer keyed results are usable."""
    return number('usenet_nzb.stop_after', 4, 1, 10)


def search_mode():
    """'auto' asks by IMDb and falls back to the name; 'both' always asks both."""
    return 'both' if number('usenet_nzb.search_mode', 0, 0, 1) == 1 else 'auto'


def context_search_scope():
    """'all', 'free' or 'paid' for the custom text search."""
    return ('all', 'free', 'paid')[number('usenet_nzb.context_search_scope', 1, 0, 2)]


def context_search_easynews():
    """Include EasyNews Direct rows in the custom text search."""
    return flag('usenet_nzb.context_search_easynews', True)


def ready():
    return bool(enabled() and indexers() and providers() and providers_ready())
