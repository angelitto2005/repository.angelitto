"""Prepare the add-on's TV window for the skin that is running.

Kodi resolves WindowXML files and fonts relative to the current skin. The
layout is a template with role names instead of skin-specific font names; it is
rendered into Kodi's temporary folder with the closest font from the active
skin, then opened from there.
"""
import json
import os
import re
import xml.etree.ElementTree as ET

import xbmc
import xbmcvfs

import config

XML_NAME = 'tmdbm-tv.xml'
TEMPLATE = os.path.join(config.ADDON_PATH, 'resources', 'tv', XML_NAME)
MEDIA = os.path.join(config.ADDON_PATH, 'resources', 'tv', 'media')
FALLBACK = 'font13'

ROLES = {
    'hero_title': (42, True),
    'hero_plot': (26, False),
    'screen_title': (27, True),
    'row_title': (31, True),
    'tile_title': (24, False),
    'tile_meta': (21, False),
    'rail': (28, False),
    'badge': (19, True),
}
UNSUITABLE = re.compile(
    r'mono|clock|weather|flag|italic|thin|light|symbol|icon', re.I)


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
        path = os.path.join(folder, name)
        try:
            root = ET.parse(path).getroot()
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
    found = []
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
        for child in list(children):
            found.extend(_font_nodes(child, local, includes, depth + 1))
        return found
    if node.tag in ('definition', 'fontset'):
        for child in list(node):
            found.extend(_font_nodes(child, params, includes, depth + 1))
        return found
    return found


def read_fonts(path, fontset, height, includes=None):
    root = ET.parse(path).getroot()
    sets = root.findall('fontset')
    selected = next((item for item in sets if item.get('id') == fontset),
                    sets[0] if sets else None)
    if selected is None:
        return []
    scale = 1080.0 / (height or 1080)
    nodes = _font_nodes(selected, _param_map(selected), includes or {})
    fonts = []
    for node, params in nodes:
        name = _subst(node.findtext('name') or '', params)
        try:
            size = float(_subst(node.findtext('size') or 0, params)) * scale
        except ValueError:
            continue
        style = _subst(node.findtext('style') or '', params).lower()
        filename = _subst(node.findtext('filename') or '', params).lower()
        bold = 'bold' in style or 'bold' in filename or \
            name.lower().endswith('bold')
        caps = 'uppercase' in style
        if UNSUITABLE.search(filename):
            continue
        fonts.append((name, size, bold, caps))
    return fonts


def _skin_font_file():
    skin_path = xbmcvfs.translatePath('special://skin/')
    root = ET.parse(os.path.join(skin_path, 'addon.xml')).getroot()
    for res in root.iter('res'):
        path = os.path.join(skin_path, res.get('folder', ''), 'Font.xml')
        if os.path.exists(path):
            return path, int(res.get('height') or 1080)
    return None, 1080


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
        config.log('TV UI: reading skin fonts failed: {}'.format(exc))
    return dict.fromkeys(ROLES, FALLBACK)


def render(template, fonts, media, icon):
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
    media = media.replace('\\', '/')
    icon = icon.replace('\\', '/')
    return text.replace('@media@', media).replace('@icon@', icon)


def _prepare_signature(template_path):
    """Everything that changes the rendered TV XML, without parsing it."""
    try:
        path, _height = _skin_font_file()
    except (OSError, ET.ParseError, ValueError, TypeError):
        path = ''
    parts = [TEMPLATE, MEDIA, str(_fontset()), path,
             '{:.6f}'.format(os.path.getmtime(template_path))]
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
    root = xbmcvfs.translatePath('special://temp/tmdbm-tv')
    target = os.path.join(root, 'resources', 'skins', 'Default', '1080i')
    os.makedirs(target, exist_ok=True)
    xml_path = os.path.join(target, XML_NAME)
    key_path = os.path.join(root, '.tmdbm-tv.key')
    signature = _prepare_signature(TEMPLATE)
    try:
        with open(key_path, 'r', encoding='utf-8') as handle:
            cached = handle.read()
    except OSError:
        cached = None
    if cached == signature and os.path.isfile(xml_path):
        return root
    with open(TEMPLATE, 'r', encoding='utf-8') as handle:
        template = handle.read()
    fonts = current_fonts()
    config.log('TV UI fonts: {}'.format(fonts))
    with open(xml_path, 'w', encoding='utf-8') as handle:
        handle.write(render(template, fonts, MEDIA,
                            os.path.join(MEDIA, 'icon.png')))
    if any(value != FALLBACK for value in fonts.values()):
        try:
            with open(key_path, 'w', encoding='utf-8') as handle:
                handle.write(signature)
        except OSError:
            pass
    return root