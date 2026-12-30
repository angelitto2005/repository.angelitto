# -*- coding: utf-8 -*-
"""Minimal HTTP client on top of urllib (replaces requests for Subs.ro).

requests pulls urllib3, certifi, idna and charset_normalizer, which costs
several seconds on slow Android boxes because Kodi starts a new Python process
for every subtitle action. This module keeps the small subset the addon uses:
Session with headers and cookies, get/post, and a Response with status_code,
content, text, json(), raise_for_status() and ok.
"""
import gzip
import http.cookiejar
import json as _json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import zlib

DEFAULT_USER_AGENT = 'python-requests/2.31.0'
_CHARSET_RE = re.compile(r'charset=([\w\-]+)', re.IGNORECASE)


def _verified_context():
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except Exception:
        pass
    return context


def _unverified_context():
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


class HTTPError(Exception):
    def __init__(self, status_code, reason=''):
        Exception.__init__(self, 'HTTP %s: %s' % (status_code, reason))
        self.status_code = status_code


class CaseInsensitiveDict(dict):
    def __init__(self, data=None):
        dict.__init__(self)
        self._keys = {}
        if data:
            for key, value in data.items():
                self[key] = value

    def __setitem__(self, key, value):
        dict.__setitem__(self, key, value)
        self._keys[str(key).lower()] = key

    def __getitem__(self, key):
        return dict.__getitem__(self, self._keys[str(key).lower()])

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        return str(key).lower() in self._keys


class Response(object):
    def __init__(self, status_code, headers, content, url=''):
        self.status_code = int(status_code)
        self.headers = CaseInsensitiveDict(headers or {})
        self.content = content or b''
        self.url = url

    def close(self):
        pass

    @property
    def ok(self):
        return 200 <= self.status_code < 400

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self.status_code, self.headers.get('reason', ''))

    def _header(self, name):
        wanted = name.lower()
        for key, value in self.headers.items():
            if str(key).lower() == wanted:
                return value
        return ''

    @property
    def text(self):
        match = _CHARSET_RE.search(self._header('content-type') or '')
        if match:
            try:
                return self.content.decode(match.group(1), errors='replace')
            except LookupError:
                pass
        for encoding in ('utf-8', 'cp1250', 'latin-1'):
            try:
                return self.content.decode(encoding)
            except UnicodeDecodeError:
                continue
        return self.content.decode('utf-8', errors='replace')

    def json(self):
        return _json.loads(self.text)


class Session(object):
    def __init__(self):
        self.headers = {'User-Agent': DEFAULT_USER_AGENT}
        self.cookies = http.cookiejar.CookieJar()
        self._opener_verified = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies),
            urllib.request.HTTPSHandler(context=_verified_context()))
        self._opener_unverified = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies),
            urllib.request.HTTPSHandler(context=_unverified_context()))

    def request(self, method, url, data=None, headers=None, timeout=None, verify=True, stream=False):
        merged = dict(self.headers)
        if headers:
            merged.update(headers)
        body = None
        if data is not None:
            if isinstance(data, dict):
                body = urllib.parse.urlencode(data).encode('utf-8')
            elif isinstance(data, str):
                body = data.encode('utf-8')
            else:
                body = data
        request = urllib.request.Request(url, data=body, method=method)
        for key, value in merged.items():
            if value is not None:
                request.add_header(key, value)
        opener = self._opener_verified if verify else self._opener_unverified
        try:
            if timeout is None:
                raw = opener.open(request)
            else:
                raw = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            body_bytes = b''
            try:
                body_bytes = exc.read() or b''
            except Exception:
                pass
            response_headers = dict(exc.headers.items()) if exc.headers else {}
            response_headers['reason'] = str(getattr(exc, 'reason', '') or '')
            return Response(exc.code, response_headers, body_bytes, url)
        try:
            content = raw.read()
            status = getattr(raw, 'status', None) or raw.getcode() or 200
            response_headers = dict(raw.headers.items()) if raw.headers else {}
            final_url = raw.geturl() or url
        finally:
            try:
                raw.close()
            except Exception:
                pass
        encoding = ''
        for key, value in response_headers.items():
            if str(key).lower() == 'content-encoding':
                encoding = str(value).lower()
                break
        if encoding == 'gzip':
            try:
                content = gzip.decompress(content)
            except Exception:
                pass
        elif encoding == 'deflate':
            try:
                content = zlib.decompress(content)
            except Exception:
                try:
                    content = zlib.decompress(content, -zlib.MAX_WBITS)
                except Exception:
                    pass
        return Response(status, response_headers, content, final_url)

    def get(self, url, headers=None, timeout=None, verify=True, stream=False):
        return self.request('GET', url, headers=headers, timeout=timeout, verify=verify)

    def post(self, url, data=None, headers=None, timeout=None, verify=True, stream=False):
        return self.request('POST', url, data=data, headers=headers, timeout=timeout, verify=verify)


def get(url, headers=None, timeout=None, verify=True):
    return Session().get(url, headers=headers, timeout=timeout, verify=verify)
