"""The window a comment opens in: its author line on top, then the whole text.

The wide chevrons on both sides, the left/right keys or a click on them move
to the previous/next comment of the page without closing the window.
"""
import xbmcgui

_CLOSING_ACTIONS = (9, 10, 13, 92, 110, 511, 7, 100)
ACTION_LEFT = 1
ACTION_RIGHT = 2
ACTION_OK = 7
PREVIOUS = 2002
NEXT = 2003


class CommentDialog(xbmcgui.WindowXMLDialog):
    def __init__(self, *args, **kwargs):
        self.comments = list(kwargs.pop('comments', []) or [])
        try:
            self.index = int(kwargs.pop('index', 0) or 0)
        except (TypeError, ValueError):
            self.index = 0
        super().__init__(*args)

    def onInit(self):  # noqa: N802
        try:
            self._show()
            self.setProperty('tmdbm.comment_count', str(len(self.comments)))
            self.setFocusId(2001)
        except Exception:
            pass

    def _comment(self):
        if not self.comments:
            return {}
        self.index = max(0, min(self.index, len(self.comments) - 1))
        return self.comments[self.index]

    def _show(self):
        comment = self._comment()
        self.setProperty('tmdbm.comment_head',
                         comment.get('comment_head') or '')
        self.setProperty('tmdbm.comment_text',
                         comment.get('comment_text') or '')
        self.setProperty('tmdbm.comment_thumb',
                         comment.get('comment_thumb') or '')

    def _step(self, delta):
        if len(self.comments) < 2:
            return
        self.index = (self.index + delta) % len(self.comments)
        self._show()

    def onClick(self, control_id):  # noqa: N802
        if control_id == PREVIOUS:
            self._step(-1)
        elif control_id == NEXT:
            self._step(1)
        elif control_id in (1000, 2001):
            self.close()

    def onAction(self, action):  # noqa: N802
        try:
            action_id = action.getId()
        except Exception:
            return
        if action_id in _CLOSING_ACTIONS:
            if action_id == ACTION_OK and self.getFocusId() in (PREVIOUS, NEXT):
                # OK on an arrow is its click, which steps the comment.
                return
            self.close()
        elif action_id == ACTION_LEFT:
            self._step(-1)
        elif action_id == ACTION_RIGHT:
            self._step(1)
