"""Hand a release to the native vfs.tmdbm add-on instead of the local server.

The VFS add-on reads Usenet itself in C++, so the film never passes through
Python or a local HTTP socket. The Python side only downloads the NZB, reads the
first article to learn the container and the RAR layout, and writes a small plan
file that the VFS add-on follows:

    tmdbm://<key>/<name>

The local HTTP server stays as the fallback when the VFS add-on is missing or
the plan cannot be written - and for password-protected 7z sets, which the
native add-on cannot decrypt: those are handed to the local server instead.
"""

import base64
import hashlib
import os
import time
import zlib
from urllib.parse import quote

from . import config, engine, indexer, nzb

ADDON_ID = 'vfs.tmdbm'
SCHEME = 'tmdbm'
FOLDER = 'usenet-vfs/'
KEEP_SECONDS = 12 * 3600
PLAN_VERSION = 18
MIN_CRYPTO_VERSION = (0, 1, 17)


def enabled():
    return config.flag('usenet_nzb.vfs', True)


def available():
    try:
        import xbmc
        return bool(xbmc.getCondVisibility('System.AddonIsEnabled(%s)' % ADDON_ID))
    except Exception:
        return False


def supports_crypto():
    """True when the installed vfs.tmdbm can decrypt AES archives itself."""
    try:
        import xbmcaddon
        version = xbmcaddon.Addon(ADDON_ID).getAddonInfo('version') or ''
    except Exception:
        return False
    parts = []
    for piece in str(version).replace('-', '.').replace('+', '.').split('.'):
        digits = ''
        for ch in piece:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3]) >= MIN_CRYPTO_VERSION


def _folder():
    base = config.profile_dir()
    if not base:
        return ''
    path = base + FOLDER
    try:
        if not os.path.isdir(path):
            os.makedirs(path)
    except Exception:
        return ''
    return path


def cleanup(max_age=KEEP_SECONDS):
    folder = _folder()
    if not folder:
        return
    now = time.time()
    try:
        names = os.listdir(folder)
    except Exception:
        return
    for name in names:
        if name != 'active' and not name.endswith(('.plan', '.first', '.first2', '.hints', '.tail', '.tmp')):
            continue
        path = folder + name
        try:
            if now - os.path.getmtime(path) > max_age:
                os.remove(path)
        except Exception:
            pass


def _b64(value):
    encoded = base64.b64encode(str(value or '').encode('utf-8')).decode('ascii')
    return encoded or '===='


def _plan_text(session, info, providers, digest=''):
    lines = ['tmdbm-plan 1']
    if digest:
        lines.append('# meta ' + digest)
    lines.extend([
             'token ' + session.key,
             'name ' + (info.get('name') or 'video.mkv'),
             'container ' + (session.container or 'mkv'),
             'length ' + str(int(session.length)),
             'timeout ' + str(int(session.timeout)),
             'prefetch ' + str(int(session.prefetch_bytes)),
             'cache ' + str(int(session.cache_limit)),
             'pipeline ' + str(int(session.pipeline)),
             'workers ' + str(int(session.worker_target)),
             'holefilling ' + ('1' if session.hole_filling else '0'),
             'holepercent ' + ('%g' % session.hole_percent),
             'holeconsecutive ' + str(int(session.hole_consecutive))])
    crypto = getattr(session, 'crypto', None)
    if crypto and crypto.get('key') and crypto.get('iv'):
        lines.append('crypto %d %s %s' % (
            int(crypto.get('shift') or 0),
            base64.b64encode(bytes(crypto['key'])).decode('ascii'),
            base64.b64encode(bytes(crypto['iv'])).decode('ascii')))
    for provider in providers:
        lines.append('server %s %d %d %d %d %s %s %s' % (
            provider.get('host') or '',
            int(provider.get('port') or 563),
            1 if provider.get('ssl', True) else 0,
            max(1, int(provider.get('connections') or 1)),
            1 if provider.get('backup') else 0,
            _b64(provider.get('user')),
            _b64(provider.get('password')),
            _b64(provider.get('label') or provider.get('host'))))
    for part in session.parts:
        lines.append('part %d %d %d %d' % (part['id'], int(part.get('skip') or 0),
                                           int(part['length']),
                                           int(part.get('part_size') or 0)))
        for message_id in part['segments']:
            lines.append('a %d %s' % (part['id'], message_id))
    return '\n'.join(lines) + '\n'


def _fingerprint(session, path, providers):
    try:
        stat = os.stat(path)
    except Exception:
        return ''
    bits = ['plan %d' % PLAN_VERSION,
            'nzb %d %d' % (stat.st_size, stat.st_mtime_ns),
            'opts %d %d %d %d %d %d %s %d %d' % (
                int(session.timeout), int(session.prefetch_bytes),
                int(session.cache_limit), int(session.pipeline),
                int(session.worker_target), 1 if session.hole_filling else 0,
                '%g' % session.hole_percent, int(session.hole_consecutive),
                1 if session.options.get('disc') else 0)]
    for provider in providers:
        bits.append('srv %s %d %d %d %d %s %s %s' % (
            provider.get('host') or '',
            int(provider.get('port') or 563),
            1 if provider.get('ssl', True) else 0,
            max(1, int(provider.get('connections') or 1)),
            1 if provider.get('backup') else 0,
            provider.get('user') or '',
            provider.get('password') or '',
            provider.get('label') or provider.get('host') or ''))
    return hashlib.sha256('\n'.join(bits).encode('utf-8')).hexdigest()


def _plan_reuse(path, digest):
    try:
        if time.time() - os.path.getmtime(path) > KEEP_SECONDS:
            return ''
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            head = handle.read(8192)
    except Exception:
        return ''
    meta = ''
    name = ''
    for line in head.splitlines():
        if line.startswith('# meta '):
            meta = line[7:].strip()
        elif line.startswith('name ') and not name:
            name = line[5:].strip()
        elif line.startswith('part '):
            break
    if not name or meta != digest:
        return ''
    return name


def _write(path, text):
    temp = path + '.tmp'
    with open(temp, 'w', encoding='utf-8', newline='\n') as handle:
        handle.write(text)
    os.replace(temp, path)


def _write_active(folder, key):
    """Tell the VFS which plan is playing, so it stops probing older ones."""
    try:
        _write(folder + 'active', 'tmdbm-active 1\n%s\n' % key)
    except Exception:
        pass


def _write_first(path, session):
    """Keep the article prepare() already decoded, so the VFS need not fetch it."""
    data = session.first_article()
    segments = session.parts[0]['segments'] if session.parts else []
    if not data or not segments or not session.first_crc_ok:
        return False
    header = 'tmdbm-first 1 %s %d %08x\n' % (
        segments[0], len(data), zlib.crc32(data) & 0xffffffff)
    temp = path + '.tmp'
    with open(temp, 'wb') as handle:
        handle.write(header.encode('utf-8'))
        handle.write(data)
    os.replace(temp, path)
    return True


def _write_warm(path, session):
    """Keep the first few articles prepare() already decoded beside the plan."""
    articles = session.warm
    if not articles or not session.first_crc_ok:
        return False
    total = sum(len(item[2]) for item in articles)
    lines = ['tmdbm-warm 1 %d %d' % (len(articles), total)]
    for index, message_id, data in articles:
        lines.append('%d %s %d %08x' % (
            index, message_id, len(data), zlib.crc32(data) & 0xffffffff))
    temp = path + '.tmp'
    with open(temp, 'wb') as handle:
        handle.write(('\n'.join(lines) + '\n').encode('utf-8'))
        for _index, _message_id, data in articles:
            handle.write(data)
    os.replace(temp, path)
    return True


def _is_seven(data, season=None, episode=None, alt_season=None, alt_episode=None):
    """True when the post is a 7z set - names only, no article is read."""
    try:
        files = nzb.parse(data)
        _media, kind = nzb.select_media(files, season, episode, alt_season, alt_episode)
    except Exception:
        return False
    return kind == '7z'


def write_plan(session, info, token, path, providers, digest='', activate=True):
    """The plan, its first/warm articles and the active marker, all or error.

    activate=False prepares the plan for a later play (next episode during
    playback): the marker stays on the source that is playing right now.
    """
    folder = _folder()
    if not folder:
        raise IOError('the profile folder is not writable')
    if not digest:
        digest = _fingerprint(session, path, providers)
    cleanup()
    try:
        if not _write_first(folder + token + '.first', session):
            engine._log('first article not cached for %s' % token)
    except Exception as exc:
        engine._log('first article cache failed (%s)' % str(exc)[:90])
        try:
            os.remove(folder + token + '.first')
        except Exception:
            pass
    try:
        _write_warm(folder + token + '.first2', session)
    except Exception as exc:
        engine._log('warm article cache failed (%s)' % str(exc)[:90])
        try:
            os.remove(folder + token + '.first2')
        except Exception:
            pass
    _write(folder + token + '.plan', _plan_text(session, info, providers, digest))
    if activate:
        _write_active(folder, token)
    name = info.get('name') or 'video.mkv'
    return '%s://%s/%s' % (SCHEME, token, quote(name))


def _has_subtitles(path):
    try:
        with open(path, 'rb') as handle:
            data = handle.read()
        return any(item.kind == 'sub' for item in nzb.parse(data))
    except Exception:
        return False


def prepare_stream(nzb_url, season=None, episode=None, alt_season=None, alt_episode=None,
                   should_continue=None, indexer_name='', activate=True):
    """(url, error, retry_with_server).

    retry_with_server is True only when the plan itself could not be produced,
    so the caller may repeat the release through the local HTTP server. A
    release that simply has no working articles is not retried there.

    should_continue is checked before the slow work and again before the active
    marker is written: an abandoned attempt must not take the VFS away from the
    source that is already playing.

    activate=False builds the plan and its caches for a later play (the next
    episode prepared during playback) without touching the active marker and
    without cleaning the NZBs that are still needed.
    """
    if should_continue and not should_continue():
        return '', 'cancelled', False
    if not nzb_url:
        return '', 'this source has no NZB link', False
    try:
        cleanup()
        if activate:
            config.cleanup_nzb()
    except Exception:
        pass
    key = config.nzb_key(nzb_url)
    token = config.episode_token(key, season, episode, alt_season, alt_episode)
    if not indexer.fetch_nzb(nzb_url, key, indexer_name=indexer_name):
        return '', 'the NZB could not be downloaded from the indexer', False
    path = config.nzb_path(key)
    providers = config.primary_providers() + config.backup_providers()
    try:
        session = engine.Session(token, b'', providers,
                                 config.player_options(season, episode,
                                                       alt_season, alt_episode))
        session.options['health_key'] = key
    except engine.SessionError as exc:
        return '', str(exc), False
    except Exception as exc:
        return '', 'the release could not be opened (%s)' % str(exc)[:90], False
    try:
        folder = _folder()
        digest = _fingerprint(session, path, providers) if folder else ''
        subs = None
        try:
            subs = (config.release_records().get(key) or {}).get('subs')
        except Exception:
            subs = None
        if subs is None:
            subs = 1 if _has_subtitles(path) else 0
            try:
                config.remember_release(key, {'subs': subs}, played=False)
            except Exception:
                pass
        if digest and not subs:
            name = _plan_reuse(folder + token + '.plan', digest)
            if name:
                if should_continue and not should_continue():
                    return '', 'cancelled', False
                engine._log('plan reused for %s' % token)
                if activate:
                    _write_active(folder, token)
                return '%s://%s/%s' % (SCHEME, token, quote(name)), '', False
        try:
            with open(path, 'rb') as handle:
                data = handle.read()
        except Exception as exc:
            return '', 'the NZB could not be read (%s)' % exc, False
        session.data = data
        try:
            known = config.seven_layout(config.nzb_data_key(data))
        except Exception:
            known = {}
        crypto_vfs = supports_crypto()
        if known.get('crypto') and not crypto_vfs:
            # Older native add-on cannot peel AES: skip the plan prepare.
            engine._log('encrypted 7z %s known from an earlier open - the local server opens it'
                        % (known.get('name') or token))
            return '', 'this 7z release is encrypted - playing it through the local server', True
        if not known and _is_seven(data, season, episode, alt_season, alt_episode):
            # Stored 7z also goes straight to the VFS plan: prepare() reads the
            # header once and finds every volume size, then the C++ engine plays.
            engine._log('7z set - preparing the VFS plan directly')
        started = time.time()
        try:
            info = session.prepare()
        except engine.SessionError as exc:
            if 'rar inside a rar' in str(exc).lower():
                try:
                    config.remember_release(key, {'nested': 1}, played=False)
                except Exception:
                    pass
            if getattr(exc, 'bad_nzb', False):
                try:
                    os.remove(path)
                except Exception:
                    pass
            return '', str(exc), False
        except Exception as exc:
            return '', 'the release could not be opened (%s)' % str(exc)[:90], False
        engine._log('opened %s in %.1fs (%d part(s))'
                    % (getattr(session, 'media_name', '') or token,
                       time.time() - started, len(session.parts)))
        if should_continue and not should_continue():
            return '', 'cancelled', False
        try:
            config.remember_release(key, session.pack, played=activate)
        except Exception:
            pass
        if session.crypto and not crypto_vfs:
            # The native add-on cannot peel AES: the local server can.
            return '', 'this 7z release is encrypted - playing it through the local server', True
        if getattr(session, 'subtitles', None):
            # Standalone NZB subtitles are served by the local server beside the film.
            return '', 'this release carries subtitles - playing it through the local server', True
        if getattr(session, 'loose_disc', False):
            # Loose Blu-ray discs are played from the local server: it also
            # serves the playlists and clip info beside the film.
            return '', 'this release is a loose Blu-ray set - playing it through the local server', True
        try:
            url = write_plan(session, info, token, path, providers, digest, activate=activate)
        except Exception as exc:
            return '', 'the VFS plan could not be written (%s)' % str(exc)[:90], True
        return url, '', False
    finally:
        session.close()
