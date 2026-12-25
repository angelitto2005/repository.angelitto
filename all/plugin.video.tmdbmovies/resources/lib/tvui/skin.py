"""Render the TV window template for the skin that is running."""
import json
import os
import re
import xml.etree.ElementTree as ET

import xbmc
import xbmcaddon
import xbmcvfs

XML_NAME = 'tmdbmovies-tv.xml'
XML_TRAILER = 'tmdbmovies-trailer.xml'
ADDON_PATH = xbmcvfs.translatePath(
    xbmcaddon.Addon('plugin.video.tmdbmovies').getAddonInfo('path'))
TEMPLATE = os.path.join(ADDON_PATH, 'resources', 'tv', XML_NAME)
TEMPLATE_TRAILER = os.path.join(ADDON_PATH, 'resources', 'tv', XML_TRAILER)
MEDIA = os.path.join(ADDON_PATH, 'resources', 'tv', 'media')
FALLBACK = 'font13'
# One control per focus colour; shown via the focus.color property.
FOCUS_ORDER = ('white', 'cyan', 'sky', 'mint', 'amber', 'pink', 'lavender',
               'red', 'steel')
FOCUS_COLORS = {
    'white': 'FFFFFFFF',
    'cyan': 'FF00CED1',
    'sky': 'FF33CCFF',
    'mint': 'FF6AFB92',
    'amber': 'FFFFB300',
    'pink': 'FFFF6E9C',
    'lavender': 'FFA46BFF',
    'red': 'FFF70D1A',
    'steel': 'FF8C97AD',
}

ROLES = {
    'hero_title': (46, True),
    'hero_line': (28, True),
    'hero_plot': (26, False),
    'hero_ends': (30, False),
    'hero_header': (25, True),
    'meta_value': (24, True),
    'meta_caption': (17, True),
    'star': (30, True),
    'tab': (28, False),
    'tab_active': (31, True),
    'tile_title': (21, False),
    'tile_title_bold': (23, True),
    'season_title': (26, True),
    'episode_title': (23, False),
    'tile_meta': (18, False),
    'indicator': (16, True),
    'rail': (27, False),
    'badge': (20, True),
    'menu_item': (30, False),
}
UNSUITABLE = re.compile(
    r'mono|clock|weather|flag|italic|thin|light|symbol|icon', re.I)
TRAILER_HINTS = {
    'en': 'OK / Space  pause     Left / Right  -/+ 15 sec     Back  close',
    'ro': 'OK / Space  pauza     Left / Right  -/+ 15 sec     Back  inchide',
}


def _interface_language():
    try:
        lang = (xbmc.getLanguage(xbmc.ISO_639_1) or 'en').lower()
    except Exception:
        lang = 'en'
    return 'ro' if lang.startswith('ro') else 'en'


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[TMDb Movies TV] ' + str(message), level)


def pick_fonts(fonts, roles=None):
    roles = roles or ROLES
    usable = [font for font in fonts
              if not font[3] and not UNSUITABLE.search(font[0])]
    picked = {}
    for role, (size, bold) in roles.items():
        if not usable:
            picked[role] = FALLBACK
            continue
        best = min(usable, key=lambda font: (
            abs(font[1] - size) + (6 if font[2] != bold else 0),
            len(font[0])))
        picked[role] = best[0]
    return picked


def _param_map(node, inherited=None):
    params = dict(inherited or {})
    for item in node.findall('param'):
        name = item.get('name') or ''
        if name:
            params[name] = (item.text or '').strip()
    return params


def _subst(value, params):
    value = str(value or '')
    for _ in range(6):
        changed = False
        for name, replacement in params.items():
            token = '$PARAM[{}]'.format(name)
            if token in value:
                value = value.replace(token, str(replacement))
                changed = True
        if not changed:
            break
    return value


def _load_includes(folder):
    includes = {}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return includes
    for name in names:
        if not name.lower().endswith('.xml'):
            continue
        try:
            root = ET.parse(os.path.join(folder, name)).getroot()
        except (OSError, ET.ParseError):
            continue
        for node in root.iter('include'):
            key = node.get('name')
            if key and key not in includes:
                includes[key] = node
    return includes


def _font_nodes(node, params, includes, depth=0):
    if depth > 8:
        return []
    if node.tag == 'font':
        return [(node, params)]
    if node.tag == 'include':
        name = node.get('content') or (node.text or '').strip()
        target = includes.get(name)
        if target is None:
            return []
        local = _param_map(target)
        local.update(_param_map(node, params))
        body = target.find('definition')
        children = body if body is not None else target
        found = []
        for child in list(children):
            found.extend(_font_nodes(child, local, includes, depth + 1))
        return found
    if node.tag in ('definition', 'fontset'):
        found = []
        for child in list(node):
            found.extend(_font_nodes(child, params, includes, depth + 1))
        return found
    return []


def read_fonts(path, fontset, height, includes=None):
    root = ET.parse(path).getroot()
    sets = root.findall('fontset')
    selected = next((item for item in sets if item.get('id') == fontset),
                    sets[0] if sets else None)
    if selected is None:
        return []
    scale = 1080.0 / (height or 1080)
    fonts = []
    for node, params in _font_nodes(selected, _param_map(selected),
                                    includes or {}):
        name = _subst(node.findtext('name') or '', params)
        try:
            size = float(_subst(node.findtext('size') or 0, params)) * scale
        except ValueError:
            continue
        style = _subst(node.findtext('style') or '', params).lower()
        filename = _subst(node.findtext('filename') or '', params).lower()
        bold = ('bold' in style or 'bold' in filename or
                name.lower().endswith('bold'))
        caps = 'uppercase' in style
        if UNSUITABLE.search(filename):
            continue
        fonts.append((name, size, bold, caps))
    return fonts


def _skin_font_file():
    skin_path = xbmcvfs.translatePath('special://skin/')
    root = ET.parse(os.path.join(skin_path, 'addon.xml')).getroot()
    best = None
    for res in root.iter('res'):
        path = os.path.join(skin_path, res.get('folder', ''), 'Font.xml')
        if not os.path.exists(path):
            continue
        height = int(res.get('height') or 1080)
        width = int(res.get('width') or 1920)
        if res.get('aspect') == '16:9' or abs(width / float(height) - 16 / 9.0) < 0.01:
            return path, height
        if best is None:
            best = (path, height)
    return best if best else (None, 1080)


_FONT_CACHE = [None, None]


def _fontset():
    try:
        path = xbmcvfs.translatePath('special://profile/guisettings.xml')
        mtime = os.path.getmtime(path)
        if _FONT_CACHE[0] == mtime:
            return _FONT_CACHE[1]
        root = ET.parse(path).getroot()
        value = 'Default'
        for element in root.iter('setting'):
            if element.get('id') == 'lookandfeel.font':
                value = (element.text or '').strip() or 'Default'
                break
        _FONT_CACHE[:] = [mtime, value]
        return value
    except (OSError, ET.ParseError, ValueError, TypeError):
        pass
    try:
        reply = json.loads(xbmc.executeJSONRPC(json.dumps({
            'jsonrpc': '2.0', 'id': 1,
            'method': 'Settings.GetSettingValue',
            'params': {'setting': 'lookandfeel.font'}})))
        return reply.get('result', {}).get('value', 'Default')
    except Exception:
        return 'Default'


def current_fonts():
    try:
        path, height = _skin_font_file()
        if path:
            includes = _load_includes(os.path.dirname(path))
            return pick_fonts(read_fonts(path, _fontset(), height, includes))
    except (OSError, ET.ParseError, ValueError, TypeError) as exc:
        log('reading skin fonts failed: {}'.format(exc))
    return dict.fromkeys(ROLES, FALLBACK)


def focus_color_key():
    try:
        value = int(xbmcaddon.Addon('plugin.video.tmdbmovies').getSetting(
            'tvui_focus_color') or 0)
    except (TypeError, ValueError, RuntimeError):
        value = 0
    if not 0 <= value < len(FOCUS_ORDER):
        value = 0
    return FOCUS_ORDER[value]


def focus_color():
    return FOCUS_COLORS[focus_color_key()]


def _color_condition(key):
    if key == 'white':
        # Nothing set yet must not leave the focus invisible.
        return ('String.IsEqual(Window.Property(focus.color),white) | '
                'String.IsEmpty(Window.Property(focus.color))')
    return 'String.IsEqual(Window.Property(focus.color),{})'.format(key)


def _expand_colors(match):
    block = match.group(1)
    out = []
    for key in FOCUS_ORDER:
        out.append(block.replace('@colorhex@', FOCUS_COLORS[key])
                   .replace('@colorcond@', _color_condition(key)))
    return ''.join(out)


def _forcolors(text):
    return re.sub(r'@forcolors@(.*?)@colorend@', _expand_colors, text,
                  flags=re.S)


def render(template, fonts, media, lang=None, icon=''):
    includes = {}

    def extract(match):
        includes[match.group(1)] = match.group(2)
        return ''

    text = re.sub(r'\s*<include name="(\w+)">(.*?)</include>', extract,
                  template, flags=re.S)
    text = re.sub(r'@include:(\w+)@',
                  lambda match: includes.get(match.group(1), ''), text)
    text = re.sub(r'@font:(\w+)@',
                  lambda match: fonts.get(match.group(1), FALLBACK), text)
    text = _forcolors(text)
    media = media.replace('\\', '/')
    text = text.replace('@media@', media)
    if icon:
        text = text.replace('@icon@', icon.replace('\\', '/'))
    hint = TRAILER_HINTS.get(lang or _interface_language(),
                             TRAILER_HINTS['en'])
    return text.replace('@trailer_hint@', hint)


def _prepare_signature(template_path, lang=''):
    try:
        path, _height = _skin_font_file()
    except (OSError, ET.ParseError, ValueError, TypeError):
        path = ''
    parts = [TEMPLATE, TEMPLATE_TRAILER, MEDIA, str(_fontset()), path,
             repr(sorted(ROLES.items())), lang]
    for template in (template_path, TEMPLATE_TRAILER):
        try:
            parts.append('{:.6f}'.format(os.path.getmtime(template)))
        except OSError:
            parts.append('-')
    folder = os.path.dirname(path) if path else ''
    try:
        names = sorted(name for name in os.listdir(folder)
                       if name.lower().endswith('.xml'))
    except OSError:
        names = []
    for name in names:
        try:
            parts.append('{}:{:.6f}'.format(
                name, os.path.getmtime(os.path.join(folder, name))))
        except OSError:
            parts.append(name + ':-')
    return '\n'.join(parts)


def prepare():
    root = xbmcvfs.translatePath('special://temp/tmdbmovies-tv')
    target = os.path.join(root, 'resources', 'skins', 'Default', '1080i')
    os.makedirs(target, exist_ok=True)
    xml_path = os.path.join(target, XML_NAME)
    trailer_path = os.path.join(target, XML_TRAILER)
    key_path = os.path.join(root, '.tmdbmovies-tv.key')
    lang = _interface_language()
    signature = _prepare_signature(TEMPLATE, lang)
    try:
        with open(key_path, 'r', encoding='utf-8') as handle:
            cached = handle.read()
    except OSError:
        cached = None
    if (cached == signature and os.path.isfile(xml_path)
            and os.path.isfile(trailer_path)):
        return root
    fonts = current_fonts()
    log('fonts: {}'.format(fonts))
    for name, template in ((XML_NAME, TEMPLATE),
                           (XML_TRAILER, TEMPLATE_TRAILER)):
        with open(template, 'r', encoding='utf-8') as handle:
            text = handle.read()
        with open(os.path.join(target, name), 'w', encoding='utf-8') as handle:
            handle.write(render(text, fonts, MEDIA, lang,
                                os.path.join(ADDON_PATH, 'icon.png')))
    if any(value != FALLBACK for value in fonts.values()):
        try:
            with open(key_path, 'w', encoding='utf-8') as handle:
                handle.write(signature)
        except OSError:
            pass
    return root
