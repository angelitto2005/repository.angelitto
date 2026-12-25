"""Rounded popup menu for the TV interface.

Kodi's own select dialog has the plain list look of whatever skin is running.
This one renders in the TV interface language instead: rounded panel, the
same colours, the skin fonts and a highlighted row. The entries live in a real
list control, so a menu taller than the screen scrolls with the focus like the
classic Kodi menu instead of running off the bottom edge.
"""
import os
import re

import xbmc
import xbmcgui

from resources.lib.tvui import skin

MENU_XML = 'tmdbmovies-menu.xml'
LIST_ID = 700
WIDTH = 620
ITEM_H = 58
PAD_TOP = 110
PAD_BOTTOM = 56
MAX_HEIGHT = 984
ACTION_SELECT = 7
ACTION_BACK = (9, 10, 92)

_PANEL = 'F0101626'
_PANEL_EDGE = '26FFFFFF'
_FOCUS = 'FF1B3350'
_ACCENT = 'FF00CED1'
_TEXT = 'FFDDE3F0'
_HINT = '59FFFFFF'
_TAGS = re.compile(r'\[/?(?:B|I|UPPERCASE|LOWERCASE|LIGHT|COLOR[^\]]*)\]', re.I)


def plain(text):
    """Label text without the Kodi markup, for the menu heading."""
    return re.sub(r'\s+', ' ', _TAGS.sub('', str(text or ''))).strip()


def _escape(text):
    return (str(text or '').replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


def _xml(count, heading, media, fonts):
    count = max(1, int(count or 0))
    inner_height = MAX_HEIGHT - PAD_TOP - PAD_BOTTOM
    list_height = min(count * ITEM_H, inner_height)
    height = PAD_TOP + list_height + PAD_BOTTOM
    left = (1920 - WIDTH) // 2
    top = max(48, (1080 - height) // 2)
    title_font = fonts.get('tile_title_bold') or fonts.get('tile_title')
    meta_font = fonts.get('tile_meta') or title_font
    item_font = (fonts.get('menu_item') or fonts.get('episode_title')
                 or title_font)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<window type="dialog">\n'
        '    <coordinates><left>0</left><top>0</top></coordinates>\n'
        '    <defaultcontrol always="true">{list}</defaultcontrol>\n'
        '    <controls>\n'
        '        <control type="image">\n'
        '            <left>0</left><top>0</top>'
        '<width>1920</width><height>1080</height>\n'
        '            <texture colordiffuse="B4000000">{media}/white.png</texture>\n'
        '        </control>\n'
        '        <control type="group">\n'
        '            <left>{left}</left><top>{top}</top>'
        '<width>{width}</width><height>{height}</height>\n'
        '            <animation effect="fade" start="0" end="100" time="120"'
        ' tween="sine">WindowOpen</animation>\n'
        '            <control type="image">\n'
        '                <left>0</left><top>0</top>'
        '<width>{width}</width><height>{height}</height>\n'
        '                <texture border="26" colordiffuse="{panel}">'
        '{media}/rounded.png</texture>\n'
        '            </control>\n'
        '            <control type="image">\n'
        '                <left>26</left><top>{divider}</top>'
        '<width>{inner}</width><height>1</height>\n'
        '                <texture colordiffuse="{edge}">{media}/white.png'
        '</texture>\n'
        '            </control>\n'
        '            <control type="image">\n'
        '                <left>28</left><top>26</top>'
        '<width>44</width><height>3</height>\n'
        '                <texture colordiffuse="{accent}">{media}/white.png'
        '</texture>\n'
        '            </control>\n'
        '            <control type="label">\n'
        '                <left>28</left><top>32</top>'
        '<width>{inner}</width><height>30</height>\n'
        '                <font>{title_font}</font>'
        '<textcolor>{accent}</textcolor>\n'
        '                <label>[B]OPTIONS[/B]</label>\n'
        '            </control>\n'
        '            <control type="label">\n'
        '                <left>28</left><top>66</top>'
        '<width>{inner}</width><height>28</height>\n'
        '                <font>{meta_font}</font><textcolor>8CFFFFFF</textcolor>\n'
        '                <label>{heading}</label>\n'
        '            </control>\n'
        '            <control type="list" id="{list}">\n'
        '                <left>14</left><top>{items_top}</top>'
        '<width>{rows_width}</width><height>{list_height}</height>\n'
        '                <scrolltime tween="sine">120</scrolltime>\n'
        '                <itemlayout height="{item_h}">\n'
        '                    <control type="image">\n'
        '                        <left>0</left><top>0</top>'
        '<width>{rows_width}</width><height>{box_h}</height>\n'
        '                        <texture>{media}/blank.png</texture>\n'
        '                    </control>\n'
        '                    <control type="label">\n'
        '                        <left>24</left><top>0</top>'
        '<width>{text_width}</width><height>{box_h}</height>\n'
        '                        <font>{item_font}</font>'
        '<textcolor>{text}</textcolor>\n'
        '                        <shadowcolor>99000000</shadowcolor>'
        '<align>left</align><aligny>center</aligny>\n'
        '                        <label>$INFO[ListItem.Label]</label>\n'
        '                    </control>\n'
        '                </itemlayout>\n'
        '                <focusedlayout height="{item_h}">\n'
        '                    <control type="image">\n'
        '                        <left>0</left><top>0</top>'
        '<width>{rows_width}</width><height>{box_h}</height>\n'
        '                        <texture border="12" colordiffuse="{focus}">'
        '{media}/rounded.png</texture>\n'
        '                    </control>\n'
        '                    <control type="label">\n'
        '                        <left>24</left><top>0</top>'
        '<width>{text_width}</width><height>{box_h}</height>\n'
        '                        <font>{item_font}</font>'
        '<textcolor>FFFFFFFF</textcolor>\n'
        '                        <shadowcolor>99000000</shadowcolor>'
        '<align>left</align><aligny>center</aligny>\n'
        '                        <label>$INFO[ListItem.Label]</label>\n'
        '                    </control>\n'
        '                </focusedlayout>\n'
        '            </control>\n'
        '            <control type="label">\n'
        '                <left>28</left><top>{footer}</top>'
        '<width>{inner}</width><height>24</height>\n'
        '                <font>{meta_font}</font><textcolor>{hint}</textcolor>\n'
        '                <label>OK select      Back close</label>\n'
        '            </control>\n'
        '        </control>\n'
        '    </controls>\n'
        '</window>\n'
    ).format(list=LIST_ID, media=media, left=left, top=top, width=WIDTH,
             height=height, panel=_PANEL, divider=PAD_TOP - 10,
             inner=WIDTH - 52, edge=_PANEL_EDGE, accent=_ACCENT,
             title_font=title_font, meta_font=meta_font,
             heading=_escape(heading), text=_TEXT, focus=_FOCUS,
             item_font=item_font, rows_width=WIDTH - 28, item_h=ITEM_H,
             box_h=ITEM_H - 6, text_width=WIDTH - 84,
             items_top=PAD_TOP, list_height=list_height,
             footer=height - PAD_BOTTOM + 12, hint=_HINT)


class MenuWindow(xbmcgui.WindowXMLDialog):
    def __init__(self, *args, **kwargs):
        self._labels = list(kwargs.pop('labels', []) or [])
        self.choice = -1
        super().__init__(*args)

    def onInit(self):  # noqa: N802
        try:
            control = self.getControl(LIST_ID)
            control.reset()
            for label in self._labels:
                control.addItem(xbmcgui.ListItem(label))
        except Exception:
            pass
        self.setFocusId(LIST_ID)

    def _pick(self):
        if self.choice >= 0:
            return
        try:
            self.choice = self.getControl(LIST_ID).getSelectedPosition()
        except Exception:
            self.choice = -1
        self.close()

    def onClick(self, control_id):  # noqa: N802
        if control_id == LIST_ID:
            self._pick()

    def onAction(self, action):  # noqa: N802
        action_id = action.getId()
        if action_id in ACTION_BACK:
            self.close()
            return
        if action_id == ACTION_SELECT:
            self._pick()


def show(items, heading=''):
    """Open the menu and return the chosen index, -1 when it is dismissed."""
    labels = [item.get('label') if isinstance(item, dict) else item
              for item in (items or [])]
    if not labels:
        return -1
    try:
        root = skin.prepare()
        path = os.path.join(root, 'resources', 'skins', 'Default', '1080i',
                            MENU_XML)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(_xml(len(labels), plain(heading), skin.MEDIA,
                              skin.current_fonts()))
        window = MenuWindow(MENU_XML, root, 'Default', '1080i', labels=labels)
    except Exception:
        xbmc.log('[TMDb Movies TV] menu failed: ' + str(labels),
                 xbmc.LOGWARNING)
        return xbmcgui.Dialog().select('Options', [plain(label)
                                                   for label in labels])
    window.doModal()
    choice = window.choice
    del window
    return choice
