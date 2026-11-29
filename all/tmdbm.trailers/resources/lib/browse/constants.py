import config
from .cache import FunctionCache

CACHE_DIR = config.ensure_dir(config.profile_path('cache'))
_FUNCTION_CACHE = FunctionCache(CACHE_DIR)

cache_function = _FUNCTION_CACHE.cache_function
reset_cache = _FUNCTION_CACHE.reset_cache

# 100 is what a playlist page arrives with, so a page that size is served
# by a single request; kept last so the saved indexes do not move
PER_PAGE = (5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 100)
FEED_PER_CHANNEL = (1, 2, 3, 4, 5, 6, 8, 10, 12, 15, 20)

COUNTRIES = ('AO', 'AR', 'AT', 'AU', 'BE', 'BR', 'CA', 'CH', 'CL', 'CO', 'CV',
             'DK', 'ES', 'FI', 'FR', 'GB', 'GR', 'HU', 'ID', 'IE', 'IN', 'IT', 'JP',
             'KR', 'MX', 'MZ', 'NL', 'NO', 'NZ', 'PE', 'PH', 'PL', 'PT', 'RO',
             'SE', 'TR', 'US', 'ZA')

LANGUAGES = ('pt-PT', 'pt-BR', 'en', 'es', 'fr', 'de', 'it', 'nl', 'ro', 'tr',
             'ja', 'ko', 'hu', 'id')

TRENDING_CATEGORIES = ('music', 'gaming', 'news', 'live')
LIVE_CATEGORIES = ('news', 'music', 'gaming', 'sports', 'podcasts')
TRAILER_AUDIO = ('original', 'localized')
SUBTITLE_MODES = ('off', 'original', 'preferred')
IMAGE_QUALITIES = ('high', 'original', 'low')


def _enum(name, values, fallback_index):
    raw = str(config.get_setting(name, '') or '').strip()
    for value in values:
        if raw == value or raw.lower() == str(value).lower():
            return value
    try:
        index = int(raw)
    except (TypeError, ValueError):
        index = -1
    if 0 <= index < len(values):
        return values[index]
    return values[fallback_index]


def results_per_page():
    return _enum('results_per_page', PER_PAGE, 4)


def feed_per_channel():
    return _enum('feed_per_channel', FEED_PER_CHANNEL, 4)


def trending_category():
    return _enum('trending_category', TRENDING_CATEGORIES, 0)


def live_category():
    return _enum('live_category', LIVE_CATEGORIES, 0)


def trailer_audio():
    return _enum('trailer_audio', TRAILER_AUDIO, 0)


def autoplay_next():
    """Master switch: keep playing the next videos of the same list."""
    return config.get_bool('autoplay_next', True)


def playback_mode():
    raw = str(config.get_setting('playback_mode', '') or '').strip().lower()
    if raw in ('off', 'shuffle', 'related'):
        return raw
    try:
        if config.get_bool('shuffle_play', False):
            return 'shuffle'
    except Exception:
        pass
    return 'off'


def subtitles_enabled():
    return _enum('subtitles', SUBTITLE_MODES, 0)


def image_quality():
    return _enum('image_quality', IMAGE_QUALITIES, 0)


def show_fanart():
    return config.get_bool('show_fanart', True)


def cache_duration(minutes):
    return 0 if config.get_bool('debug', False) else minutes