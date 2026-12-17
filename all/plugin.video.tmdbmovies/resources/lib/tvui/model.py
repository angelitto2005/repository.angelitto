"""Screens and category tabs for the TV window."""
import threading

import xbmc

from resources.lib.tvui import data


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[TMDb Movies TV] ' + str(message), level)


class Tab:
    def __init__(self, spec):
        self.title = spec.get('title') or ''
        self.loader = spec.get('loader')
        self.url = spec.get('url')
        self.entries = None
        self.pos = 0
        self.loading = False
        self.stale = False
        self.gen = 0
        self.error = ''
        self.version = 0
        self.history = []
        self._lock = threading.Lock()

    def goto(self, url):
        if not url:
            return False
        with self._lock:
            if self.loading:
                return False
            self.url = url
            self.loader = (lambda u=url: data.load_url(u))
            self.entries = None
            self.pos = 0
            self.error = ''
            self.loading = False
            self.stale = False
            self.version += 1
        return True

    def mark_stale(self):
        """Datele s-au schimbat; randul vizibil isi pastreaza lista veche."""
        with self._lock:
            self.gen += 1
            if self.entries is not None:
                self.stale = True

    def reload(self):
        """Reincarca in fundal, fara sa goleasca lista de pe ecran."""
        with self._lock:
            if self.loading:
                return None
            self.loading = True
            gen = self.gen
        entries = []
        error = ''
        try:
            entries = self.loader() or []
        except Exception as exc:
            error = str(exc)[:120]
            log('tab {} failed: {}'.format(self.title, exc), xbmc.LOGERROR)
        with self._lock:
            self.entries = entries
            self.error = error
            self.loading = False
            self.version += 1
            self.stale = self.gen != gen
        return entries

    def load(self):
        with self._lock:
            if self.entries is not None:
                return self.entries
            if self.loading:
                return None
            self.loading = True
        entries = []
        error = ''
        try:
            entries = self.loader() or []
        except Exception as exc:
            error = str(exc)[:120]
            log('tab {} failed: {}'.format(self.title, exc), xbmc.LOGERROR)
        with self._lock:
            self.entries = entries
            self.error = error
            self.loading = False
            self.version += 1
        return entries


class Screen:
    def __init__(self, title, tabs):
        self.title = title
        self.tabs = tabs
        self.active = 0

    def tab(self):
        if not self.tabs:
            return None
        self.active = max(0, min(self.active, len(self.tabs) - 1))
        return self.tabs[self.active]


class HomeScreen(Screen):
    def __init__(self):
        super().__init__('Home', [Tab(spec) for spec in data.home_tabs()])


class DirectoryScreen(Screen):
    def __init__(self, title, url):
        self.url = url
        super().__init__(title, [Tab({
            'title': title,
            'url': url,
            'loader': lambda: data.load_url(url),
        })])


class MenuScreen(Screen):
    def __init__(self, title, items):
        tabs = []
        for item in items or []:
            tabs.append(Tab({
                'title': item['title'],
                'url': item['url'],
                'loader': (lambda u=item['url']: data.load_url(u)),
            }))
        super().__init__(title, tabs)


def rail_entries():
    return data.rail_entries()
