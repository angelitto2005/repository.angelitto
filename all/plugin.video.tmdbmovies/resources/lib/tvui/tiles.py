"""List items rendered by the TV window."""
import re

import xbmc
import xbmcgui

_BBCODE = re.compile(r'\[/?[^\]]+\]')
_WATCHED = re.compile(r'watched:?\s*(\d+)\s*/\s*(\d+)', re.I)
_PROGRESS = re.compile(r'progress:?\s*(\d+)\s*%', re.I)
_COUNT_SUFFIX = re.compile(r'\s*\(\s*\d+\s*/\s*\d+\s*\)\s*$')
_NO_ART_LOGGED = set()


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[TMDb Movies TV] ' + str(message), level)


def clean(text):
    return _BBCODE.sub('', str(text or '')).strip()


def _get(obj, name, default=None):
    try:
        value = getattr(obj, name)()
    except Exception:
        return default
    return default if value is None else value


def _duration(seconds):
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return ''
    if seconds <= 0:
        return ''
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours and minutes:
        return '{}h {}m'.format(hours, minutes)
    if hours:
        return '{}h'.format(hours)
    return '{}m'.format(minutes)


def age_text(cert):
    """The certificate as an age: PG-13 -> 16+, R -> 18+."""
    try:
        from resources.lib.core.utils import age_rating
        return age_rating(cert)
    except Exception:
        return ''


def meta(tag, compact=False):
    if tag is None:
        return ''
    parts = []
    media_type = _get(tag, 'getMediaType', '') or ''
    if media_type == 'episode':
        if not compact:
            season = _get(tag, 'getSeason', 0) or 0
            episode = _get(tag, 'getEpisode', 0) or 0
            if season > 0 and episode > 0:
                parts.append('S%02dE%02d' % (season, episode))
    mpaa = _get(tag, 'getMpaa', '') or _get(tag, 'getMPAARating', '') or ''
    age = age_text(clean(mpaa))
    if age:
        parts.append(age)
    year = _get(tag, 'getYear', 0) or 0
    if year > 0:
        parts.append(str(year))
    genres = _get(tag, 'getGenres', []) or []
    if genres:
        parts.append(', '.join(clean(item) for item in genres[:2]))
    duration = _duration(_get(tag, 'getDuration', 0))
    if duration:
        parts.append(duration)
    rating = _get(tag, 'getRating', 0) or 0
    if rating > 0:
        parts.append('%.1f' % rating)
    return ' • '.join(part for part in parts if part)


def _valid_ymd(value, zero_wrap=False):
    digits = re.findall(r'\d+', clean(value))
    if len(digits) < 3 or len(digits[0]) != 4:
        return None
    try:
        import datetime
        day = datetime.date(int(digits[0]), int(digits[1]), int(digits[2]))
    except ValueError:
        return None
    if day.year < 1900:
        return None
    if zero_wrap and (day.year, day.month, day.day) == (2009, 4, 22):
        return None
    return day.year, day.month, day.day


def _air_date(tag):
    # W3C getters only: localized dates follow the region field order.
    for name in ('getFirstAiredAsW3C', 'getPremieredAsW3C'):
        value = clean(_get(tag, name, '') or '')
        if _valid_ymd(value, True):
            return value[:10]
    return ''


def _air_day(tag):
    """(date, days from today) of an episode, or (None, None)."""
    import datetime
    digits = re.findall(r'\d+', _air_date(tag))
    if len(digits) < 3:
        return None, None
    try:
        day = datetime.date(int(digits[0]), int(digits[1]), int(digits[2]))
    except ValueError:
        return None, None
    return day, (day - datetime.date.today()).days


def _relative_day(day):
    if day is None:
        return ''
    import datetime
    delta = (day - datetime.date.today()).days
    if delta == 0:
        return 'Today'
    if delta == 1:
        return 'Tomorrow'
    if delta == -1:
        return 'Yesterday'
    if 1 < delta < 7:
        return day.strftime('%a, %d %b')
    return day.strftime('%d %b %Y')


def episode_air_meta(tag):
    """The line under an episode tile.

    It only carries the air day and time: MPAA, year, genres, duration and
    rating are already in the hero block on the left, so they were removed
    from here instead of being shown twice.
    """
    day, delta = _air_day(tag)
    if delta is not None and delta < 0:
        # Already aired: the hero already shows the date, so no second line.
        return ''
    text = _relative_day(day)
    try:
        tmdb = str(tag.getUniqueID('tmdb') or '')
    except Exception:
        tmdb = ''
    season = _get(tag, 'getSeason', 0) or 0
    episode = _get(tag, 'getEpisode', 0) or 0
    air_time = ''
    if tmdb and season > 0 and episode > 0:
        try:
            from resources.lib.core.utils import get_episode_air_time
            air_time = get_episode_air_time(tmdb, season, episode) or ''
        except Exception:
            air_time = ''
    if air_time:
        if delta is not None and delta == 0:
            try:
                from resources.lib.core.utils import air_time_ahead
                if not air_time_ahead(air_time):
                    air_time = ''
            except Exception:
                pass
        if air_time:
            return '{} • {}'.format(text, air_time) if text else air_time
    return text


def episode_label(raw, tag):
    """Air-date colours, the same ones the classic lists use: unreleased
    episodes are magenta, today's stay lavender with a yellow (Today) tag."""
    raw = str(raw or '')
    if not raw or '[color' in raw.lower():
        return raw
    day, delta = _air_day(tag)
    if delta is None or delta < 0:
        return raw
    if delta > 0:
        return '[B][COLOR FFE238EC]{}[/COLOR][/B]'.format(raw)
    return '{} [B][COLOR yellow](Today)[/COLOR][/B]'.format(raw)


def format_date(value, zero_wrap=False):
    value = clean(value)
    digits = re.findall(r'\d+', value)
    if len(digits) >= 3 and len(digits[0]) == 4:
        if not _valid_ymd(value, zero_wrap):
            return ''
        return '{}-{}-{}'.format(digits[2][:2], digits[1][:2], digits[0])
    if len(digits) >= 3 and len(digits[-1]) == 4:
        # DD-MM-YYYY: keep only real dates (a US MM/DD/YYYY with day > 12 is dropped).
        try:
            import datetime
            day = datetime.date(int(digits[2]), int(digits[1]), int(digits[0]))
        except ValueError:
            return ''
        if day.year < 1900:
            return ''
        if zero_wrap and (day.year, day.month, day.day) == (2009, 4, 22):
            return ''
    return value


def _premiered(tag):
    # W3C getters first; an unset field reads 1601-01-01, so validity picks.
    for name in ('getFirstAiredAsW3C', 'getPremieredAsW3C'):
        value = format_date(_get(tag, name, '') or '', True)
        if value:
            return value
    return format_date(_get(tag, 'getPremiered', '') or '', True)


def runtime_text(seconds):
    try:
        minutes = int(round(float(seconds) / 60.0))
    except (TypeError, ValueError):
        minutes = 0
    if minutes >= 60:
        hours, mins = divmod(minutes, 60)
        if mins:
            return '{} hr {} mins'.format(hours, mins)
        return '{} hr'.format(hours)
    if minutes > 0:
        return '{} mins'.format(minutes)
    return ''


def premiered_colored(value):
    """Premiered date coloured by release state: green = already out,
    yellow = today, magenta = not released yet. The exact date lives here in
    the hero, so the calendar labels only need the relative word."""
    text = str(value or '')
    if not text:
        return ''
    import datetime
    digits = re.findall(r'\d+', text)
    if len(digits) < 3:
        return text
    try:
        if len(digits[0]) == 4:      # yyyy-mm-dd
            day = datetime.date(int(digits[0]), int(digits[1]), int(digits[2]))
        else:                        # dd-mm-yyyy
            day = datetime.date(int(digits[2]), int(digits[1]), int(digits[0]))
        if day.year < 1900:
            return ''
        delta = (day - datetime.date.today()).days
    except Exception:
        return ''
    if delta < 0:
        color = 'FF03B585'
    elif delta == 0:
        color = 'yellow'
    else:
        color = 'FFE238EC'
    return '[COLOR {}]{}[/COLOR]'.format(color, text)


def hero_parts(tag):
    parts = {'stars_level': 0, 'premiered': '', 'rated': '', 'runtime': '',
             'rating': 0.0}
    if tag is None:
        return parts
    try:
        rating = float(_get(tag, 'getRating', 0) or 0)
    except (TypeError, ValueError):
        rating = 0.0
    parts['rating'] = rating
    parts['stars_level'] = max(0, min(10, int(rating + 0.5)))
    parts['premiered'] = premiered_colored(_premiered(tag))
    rated = clean(
        _get(tag, 'getMpaa', '') or _get(tag, 'getMPAARating', '') or '')
    parts['rated'] = age_text(rated)
    parts['runtime'] = runtime_text(_get(tag, 'getDuration', 0) or 0)
    return parts


def _extra_rating(tag, kind):
    value = 0
    try:
        value = tag.getRating(kind) or 0
    except Exception:
        value = 0
    if not value:
        try:
            ratings = tag.getRatings() or {}
        except Exception:
            ratings = {}
        entry = ratings.get(kind) if isinstance(ratings, dict) else None
        if isinstance(entry, dict):
            value = entry.get('rating') or 0
        elif isinstance(entry, (int, float)):
            value = entry
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def hero_ratings(tag):
    out = {'tmdb': '', 'imdb': '', 'trakt': ''}
    if tag is None:
        return out
    try:
        main = float(_get(tag, 'getRating', 0) or 0)
    except (TypeError, ValueError):
        main = 0.0
    if main > 0:
        out['tmdb'] = '%.1f' % main
    imdb = _extra_rating(tag, 'imdb')
    if imdb > 0:
        out['imdb'] = '%.1f' % imdb
    trakt = _extra_rating(tag, 'trakt')
    if trakt > 0:
        out['trakt'] = '%d%%' % int(round(trakt * 10)) if trakt <= 10 else '%d%%' % int(round(trakt))
    return out


def hero_episode(tag):
    if tag is None or (_get(tag, 'getMediaType', '') or '') != 'episode':
        return ''
    season = _get(tag, 'getSeason', 0) or 0
    episode = _get(tag, 'getEpisode', 0) or 0
    if season <= 0 or episode <= 0:
        return ''
    title = clean(_get(tag, 'getTitle', '') or '')
    # Placeholder names fall back so the hero never shows just '6x06'.
    if (not title
            or re.match(r'^s\d+e\d+$', title, re.I)
            or re.match(r'^(episode|episodul)\s+\d+$', title, re.I)
            or re.match(r'^\d{1,2}[:.]\d{2}\s*(am|pm)?'
                        r'\s*(?:[-\u2013]|to)?\s*(?:\d{1,2}[:.]\d{2}'
                        r'\s*(?:am|pm)?)?$', title, re.I)):
        title = 'Episode %d' % episode
    line = '%dx%02d.' % (season, episode)
    if title:
        line += ' ' + title
    return line


def fit_line(text, limit=60):
    """One line of text, cut with '...' when it would wrap on the hero."""
    text = clean(text or '')
    if len(text) <= limit:
        return text
    return text[:limit - 3].rstrip(' ,.;:|/-') + '...'


def _plot_header(tag):
    """(motto, genres) from the header TMDb prepends to the plot."""
    if tag is None:
        return '', ''
    raw = str(_get(tag, 'getPlot', '') or '').replace('\r', '')
    for line in raw.split('\n')[:4]:
        text = line.strip()
        if not text:
            continue
        plain = clean(text)
        low = plain.lower()
        if low.startswith('watched') or low.startswith('progress'):
            continue
        colored = text.lower()
        if '[color' not in colored:
            continue
        parts = [part.strip() for part in plain.split('|')]
        if len(parts) > 1:
            # Yellow = motto, cyan = genres.
            return parts[0], parts[1]
        # Yellow alone is the motto; cyan alone is genres.
        if 'yellow' in colored:
            return parts[0], ''
        if '00ced1' in colored or 'cyan' in colored:
            return '', parts[0]
    return '', ''


def hero_motto(tag):
    return _plot_header(tag)[0]


def hero_genres(tag):
    if tag is not None:
        names = [clean(item) for item in (_get(tag, 'getGenres', []) or [])]
        names = ', '.join(item for item in names if item)
        if names:
            return names
    return _plot_header(tag)[1]


def hero_plot(tag):
    if tag is None:
        return ''
    plot = clean(_get(tag, 'getPlot', '') or '')
    if not plot:
        return ''
    genres = hero_genres(tag)
    lines = plot.split('\n')
    index = 0
    while index < len(lines) and index < 4:
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        low = line.lower()
        if low.startswith('watched') or low.startswith('progress'):
            index += 1
            continue
        # Motto/genre header is drawn separately from the plot.
        if '[color' in low and ('yellow' in low or 'ff00ced1' in low):
            index += 1
            continue
        if ' | ' in line or (genres and line.endswith(genres)):
            index += 1
            continue
        break
    return '\n'.join(lines[index:]).strip()


def hero_header(tag):
    if tag is None:
        return ''
    raw = str(_get(tag, 'getPlot', '') or '')
    picked = []
    for line in raw.replace('\r', '').split('\n')[:3]:
        text = line.strip()
        if not text:
            continue
        low = clean(text).lower()
        if low.startswith('watched') or low.startswith('progress'):
            continue
        if '[color yellow]' in low or 'ff00ced1' in low:
            picked.append(text)
        elif ' | ' in clean(text):
            picked.append(text)
    return '   '.join(picked)


def watched_remaining(tag):
    if tag is None:
        return 0, 0
    plot = clean(_get(tag, 'getPlot', '') or '')
    match = _WATCHED.search(plot)
    if match:
        watched = int(match.group(1))
        total = int(match.group(2))
        if 0 < watched < total:
            percent = int((float(watched) / float(total)) * 100)
            return percent, (total - watched) * 60
        return 0, 0
    match = _PROGRESS.search(plot)
    if match:
        percent = int(match.group(1))
        if 0 < percent < 100:
            return percent, 0
    return 0, 0


def _progress(tag, li):
    resume = _get(tag, 'getResumeTime', 0) or 0
    total = _get(tag, 'getResumeTimeTotal', 0) or 0
    percent = 0
    if total > 0 and 0 < resume < total:
        percent = int((float(resume) / float(total)) * 100)
    if not percent:
        prop = li.getProperty('WatchedProgress') or ''
        if prop.isdigit():
            percent = int(prop)
    if not percent:
        percent, _remaining = watched_remaining(tag)
    if 0 < percent < 100:
        li.setProperty('progress', str(percent))


def _tile_art(li, media_type, kind):
    art = {}
    for name in ('poster', 'tvshow.poster', 'season.poster', 'thumb',
                 'landscape', 'fanart', 'tvshow.fanart'):
        try:
            art[name] = li.getArt(name) or ''
        except Exception:
            art[name] = ''
    if media_type == 'episode':
        if kind == 'poster':
            return (art['tvshow.poster'] or art['poster'] or
                    art['thumb'] or art['landscape'])
        still = art['thumb'] or art['landscape']
        if not still or still in (art['tvshow.poster'], art['season.poster']):
            # Fara still: fanart-ul serialului (posterul ar intra in masca de landscape).
            return (art['fanart'] or art['tvshow.fanart'] or still or
                    art['poster'] or art['tvshow.poster'])
        return still
    return (art['poster'] or art['tvshow.poster'] or
            art['thumb'] or art['landscape'])


def _tile_kind(entry, media_type):
    if entry.get('folder') and not media_type:
        return 'icon'
    if entry.get('video_row'):
        return 'episode'
    if media_type == 'episode' and not entry.get('poster_row'):
        return 'episode'
    if media_type == 'season':
        return 'season'
    return 'poster'


_EPISODE_BADGES = {
    'series_premiere': 'Series Premiere',
    'season_premiere': 'Season Premiere',
    'mid_season_premiere': 'Mid-Season Premiere',
    'series_finale': 'Series Finale',
    'season_finale': 'Season Finale',
    'mid_season_finale': 'Mid-Season Finale',
}

_EPISODE_COLORS = {
    'series_premiere': 'FF0385B5',
    'season_premiere': 'FF03B585',
    'mid_season_premiere': 'FF85B503',
    'series_finale': 'FF8503B5',
    'season_finale': 'FFB50385',
    'mid_season_finale': 'FFB58503',
}

GREEN = 'FF6AFB92'
YELLOW = 'FFEFD702'
WHITE = 'FFE8EDF6'


def _episode_counts(li):
    def _int(name):
        try:
            return int(li.getProperty(name) or 0)
        except (TypeError, ValueError):
            return 0
    total = _int('TotalEpisodes')
    watched = _int('WatchedEpisodes')
    if total > 0 and watched <= 0:
        unwatched = _int('UnWatchedEpisodes')
        if unwatched > 0:
            watched = max(0, total - unwatched)
    return watched, total


def prepare(entry):
    li = entry.get('li')
    if li is None:
        return None
    raw_label = str(li.getLabel() or '')
    plain_label = clean(raw_label)
    label = _COUNT_SUFFIX.sub('', plain_label) or plain_label
    display = _COUNT_SUFFIX.sub('', raw_label).strip() or label
    if display:
        li.setLabel(display)
    tag = None
    try:
        tag = li.getVideoInfoTag()
    except Exception:
        tag = None
    media_type = _get(tag, 'getMediaType', '') if tag is not None else ''
    kind = _tile_kind(entry, media_type)
    li.setProperty('tile_kind', kind)
    li.setProperty('tv_meta', meta(tag))
    if kind == 'episode':
        colored = episode_label(display, tag)
        if colored != display:
            li.setLabel(colored)
        li.setProperty('tile_meta', episode_air_meta(tag))
    _progress(tag, li)
    if kind == 'icon':
        li.setProperty('icon_tile', '1')
    if kind in ('poster', 'season'):
        try:
            unwatched = int(li.getProperty('UnWatchedEpisodes') or 0)
        except (TypeError, ValueError):
            unwatched = 0
        if unwatched <= 0:
            # Fast-cache replay loses watched properties; parse the suffix.
            match = re.search(r'\((\d+)\s*/\s*(\d+)\)\s*$', plain_label)
            if match:
                watched_n = int(match.group(1))
                total_n = int(match.group(2))
                if 0 < watched_n < total_n:
                    unwatched = total_n - watched_n
        if unwatched > 0:
            li.setProperty('badge', str(unwatched))
    if kind == 'season':
        watched, total = _episode_counts(li)
        color = WHITE
        if total > 0 and watched >= total:
            color = GREEN
        elif watched > 0:
            color = YELLOW
        li.setProperty('tile_color', color)
        li.setProperty('tile_label',
                       '[COLOR {}]{}[/COLOR]'.format(color, label))
    if kind == 'poster' and media_type == 'tvshow':
        watched, total = _episode_counts(li)
        try:
            playcount = int(_get(tag, 'getPlayCount', 0) or 0)
        except (TypeError, ValueError):
            playcount = 0
        if playcount > 0 or (total > 0 and watched >= total):
            li.setProperty('watched', '1')
    if media_type == 'episode':
        ep_type = li.getProperty('episode_type') or ''
        badge = _EPISODE_BADGES.get(ep_type)
        if badge:
            li.setProperty('episode_badge', badge)
            li.setProperty('episode_badge_color',
                           _EPISODE_COLORS.get(ep_type, 'FF0385B5'))
    if kind in ('poster', 'episode') and media_type in ('movie', 'episode'):
        try:
            playcount = int(_get(tag, 'getPlayCount', 0) or 0)
        except (TypeError, ValueError):
            playcount = 0
        if playcount > 0:
            li.setProperty('watched', '1')
    tile_art = _tile_art(li, media_type, kind)
    if tile_art:
        li.setProperty('tile_art', tile_art)
    elif kind != 'icon':
        key = entry.get('url') or label
        if key not in _NO_ART_LOGGED:
            _NO_ART_LOGGED.add(key)
            log('tile without art: kind={} label={!r} url={}'.format(
                kind, label, entry.get('url')))
    return li


def tab_item(title, active):
    li = xbmcgui.ListItem(title)
    li.setProperty('active', '1' if active else '0')
    return li


def rail_item(title, icon, current=False, now_playing=False, entry_id=''):
    li = xbmcgui.ListItem(title)
    if icon:
        li.setArt({'icon': icon, 'thumb': icon})
    if current:
        li.setProperty('current', '1')
    if now_playing:
        li.setProperty('now_playing', '1')
    if entry_id:
        li.setProperty('id', str(entry_id))
    return li
