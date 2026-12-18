"""A video's comments, read from its watch page like the YouTube TV client.

The watch page has a Comments panel with a token for each order (Top,
Newest). Sending a token back to next returns a page of about 20 comment
threads and a token for the next page.

The page answers in YouTube's entity format: the thread entries carry a key,
and the text, author and like count of each comment are in the
frameworkUpdates entities of the same response. Older answers that still
carry a commentRenderer are read too.
"""
import json
import re

import requests

import config

from .scrapetube import scrapetube as st

SECTION = 'comment-item-section'
TOP, NEWEST = 'top', 'newest'
_API_KEY = re.compile(r'"INNERTUBE_API_KEY":"([^"]+)"')
_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
       '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
_HEADERS = {'User-Agent': _UA, 'Content-Type': 'application/json'}
_CACHE = {}
_HL = {'pt-br': 'pt-BR', 'pt-pt': 'pt-PT'}


def _hl():
    """YouTube UI language, so relative dates come back like the add-on UI."""
    try:
        code = config.ui_language()
    except Exception:
        code = 'en'
    return _HL.get(code, code)


def _accept_language(hl):
    base = str(hl or 'en').split('-', 1)[0]
    return '{0},{1};q=0.9,en;q=0.5'.format(hl or 'en', base)


def _text(node):
    if not isinstance(node, dict):
        return ''
    if node.get('simpleText') is not None:
        return str(node['simpleText'])
    return ''.join(str(run.get('text') or '')
                   for run in node.get('runs') or []
                   if isinstance(run, dict))


def _clean(value):
    return str(value or '').strip()


def _thumb(node):
    best = None
    for candidate in (node or {}).get('thumbnails') or []:
        if best is None or ((candidate.get('width') or 0) *
                            (candidate.get('height') or 0) >
                            (best.get('width') or 0) * (best.get('height') or 0)):
            best = candidate
    url = str((best or {}).get('url') or '')
    if url.startswith('//'):
        url = 'https:' + url
    return url


def _json(response):
    text = response.text or ''
    if text.startswith(")]}'"):
        text = text[4:].lstrip('\r\n')
    return json.loads(text)


def _watch(video_id):
    """(initial data, api key, innertube context) from the watch page."""
    hl = _hl()
    cached = _CACHE.get((video_id, hl))
    if cached:
        return cached
    response = requests.get(
        'https://www.youtube.com/watch', params={'v': video_id, 'hl': hl},
        headers={'User-Agent': _UA, 'Accept-Language': _accept_language(hl)},
        cookies={'CONSENT': 'YES+cb'}, timeout=20)
    if response.status_code != 200:
        raise ValueError('watch page HTTP {}'.format(response.status_code))
    html = response.text or ''
    data = st._extract_yt_initial_data(html)
    if not isinstance(data, dict):
        raise ValueError('no initial data in the watch page')
    key = _API_KEY.search(html)
    context = st._extract_innertube_context(html) or {}
    client = context.get('client')
    if isinstance(client, dict):
        client['hl'] = hl
    found = (data, key.group(1) if key else '', context)
    _CACHE[(video_id, hl)] = found
    return found


def _comment_panel(data):
    """The watch page's Comments panel, or None when comments are off."""
    for panel in data.get('engagementPanels') or []:
        renderer = panel.get('engagementPanelSectionListRenderer', {})
        for section in ((renderer.get('content') or {}).get(
                'sectionListRenderer') or {}).get('contents') or []:
            if (section.get('itemSectionRenderer') or {}).get(
                    'sectionIdentifier') == SECTION:
                return renderer
    return None


def _reload_token(node):
    for continuation in (node or {}).get('continuations') or []:
        token = (continuation.get('reloadContinuationData') or {}).get(
            'continuation')
        if token:
            return token
    return None


def _menu_token(item):
    """The token of one order entry: old next answers and new service ones."""
    token = (((item.get('continuation') or {}).get(
        'reloadContinuationData') or {}).get('continuation'))
    if not token:
        token = (((item.get('serviceEndpoint') or {}).get(
            'continuationCommand') or {}).get('token'))
    return token


def order_tokens(data):
    """{'top': token, 'newest': token}, {} when the video's comments are off."""
    panel = _comment_panel(data)
    if not panel:
        return {}
    header = (panel.get('header') or {}).get(
        'engagementPanelTitleHeaderRenderer') or {}
    items = ((header.get('menu') or {}).get(
        'sortFilterSubMenuRenderer') or {}).get('subMenuItems') or []
    tokens = {}
    for order, item in zip((TOP, NEWEST), items):
        token = _menu_token(item)
        if token:
            tokens[order] = token
    if TOP not in tokens:
        contents = ((panel.get('content') or {}).get(
            'sectionListRenderer') or {}).get('contents') or []
        token = _reload_token((contents[0].get('itemSectionRenderer')
                               if contents else {}) or {})
        if token:
            tokens[TOP] = token
    return tokens


def _next(context, api_key, token):
    hl = ((context or {}).get('client') or {}).get('hl') or 'en'
    headers = dict(_HEADERS)
    headers['Accept-Language'] = _accept_language(hl)
    response = requests.post(
        'https://www.youtube.com/youtubei/v1/next',
        params={'key': api_key, 'prettyPrint': 'false'} if api_key else None,
        json={'context': context, 'continuation': token},
        headers=headers, timeout=20)
    if response.status_code != 200:
        raise ValueError('comments HTTP {}'.format(response.status_code))
    return _json(response)


def _entities(payload):
    """entityKey -> entity, from the frameworkUpdates of an answer."""
    found = {}
    batch = (payload.get('frameworkUpdates') or {}).get(
        'entityBatchUpdate') or {}
    for mutation in batch.get('mutations') or []:
        key = mutation.get('entityKey')
        entity = mutation.get('payload') or {}
        if key and entity:
            found[key] = entity
    return found


def _items(payload):
    items = []
    for endpoint in payload.get('onResponseReceivedEndpoints') or []:
        command = (endpoint.get('reloadContinuationItemsCommand')
                   or endpoint.get('appendContinuationItemsAction') or {})
        items.extend(command.get('continuationItems') or [])
    return items


def _token_of(node):
    token = ((((node or {}).get('continuationEndpoint') or {}).get(
        'continuationCommand') or {}).get('token'))
    if token:
        return token
    command = ((((node or {}).get('button') or {}).get(
        'buttonRenderer') or {}).get('command') or {})
    return (command.get('continuationCommand') or {}).get('token')


def _entity_comment(view, entities):
    """A comment from the entity format (text, author and likes beside it)."""
    data = entities.get(view.get('commentKey') or '') or {}
    comment = data.get('commentEntityPayload') or {}
    if not comment:
        return None
    toolbar_key = view.get('toolbarStateKey') or ''
    toolbar_state = (entities.get(toolbar_key) or {}).get(
        'engagementToolbarStateEntityPayload') or {}
    properties = comment.get('properties') or {}
    author = comment.get('author') or {}
    toolbar = comment.get('toolbar') or {}
    likes = toolbar.get('likeCountLiked') if (
        toolbar_state.get('likeState') == 'TOOLBAR_LIKE_STATE_LIKED') else \
        toolbar.get('likeCountNotliked')
    published = _clean(properties.get('publishedTime'))
    return {
        'id': properties.get('commentId') or '',
        'author': _clean(author.get('displayName')),
        'thumb': author.get('avatarThumbnailUrl') or '',
        'text': ((properties.get('content') or {}).get('content') or '').replace('\r', ''),
        'likes': _clean(likes),
        'published': published,
        'edited': '(edited)' in published.casefold(),
        'replies': int(toolbar.get('replyCount') or 0),
        'replies_token': None,
    }


def parse_renderer(renderer):
    """A commentRenderer as {'id', 'author', 'thumb', 'text', 'likes',
    'published', 'replies', 'replies_token'}."""
    replies_section = ((renderer.get('detailViewEndpoint') or {}).get(
        'showEngagementPanelEndpoint') or {}).get('engagementPanel', {}).get(
        'engagementPanelSectionListRenderer', {}).get('content', {}).get(
        'sectionListRenderer', {}).get('contents') or []
    replies_token = None
    if renderer.get('replyCount'):
        for section in replies_section:
            replies_token = _reload_token(
                section.get('itemSectionRenderer') or {})
            if replies_token:
                break
    published = _clean(_text(renderer.get('publishedTimeText')))
    return {
        'id': renderer.get('commentId', ''),
        'author': _clean(_text(renderer.get('authorText'))),
        'thumb': _thumb(renderer.get('authorThumbnail')),
        'text': _text(renderer.get('contentText')).replace('\r', ''),
        'likes': _clean(_text(renderer.get('voteCount'))),
        'published': published,
        'edited': '(edited)' in published.casefold(),
        'replies': int(renderer.get('replyCount') or 0),
        'replies_token': replies_token,
    }


def _replies_token(thread):
    replies = thread.get('replies') or {}
    sub_threads = ((replies.get('commentRepliesRenderer') or {}).get(
        'subThreads') or [])
    for item in sub_threads:
        token = _token_of(item.get('continuationItemRenderer') or {})
        if token:
            return token
    return None


def _thread_comment(thread, entities):
    view = (thread.get('commentViewModel') or {}).get(
        'commentViewModel') or {}
    comment = _entity_comment(view, entities)
    if comment is None:
        renderer = ((thread.get('comment') or {}).get('commentRenderer'))
        comment = parse_renderer(renderer) if renderer else None
    return comment


def _collect_thread(thread, entities, found):
    """Add a comment thread and the replies nested inside its subThreads."""
    comment = _thread_comment(thread, entities)
    if comment is not None:
        if comment.get('replies'):
            comment['replies_token'] = _replies_token(thread)
        found.append(comment)
    replies = thread.get('replies') or {}
    for sub in ((replies.get('commentRepliesRenderer') or {}).get(
            'subThreads') or []):
        nested = sub.get('commentThreadRenderer')
        if nested:
            _collect_thread(nested, entities, found)


def parse_page(payload):
    """A page of comments: ([comment, ...], next page token or None)."""
    entities = _entities(payload)
    items = _items(payload)
    found = []
    for item in items:
        thread = item.get('commentThreadRenderer')
        if thread:
            _collect_thread(thread, entities, found)
            continue
        renderer = item.get('commentRenderer')
        if renderer:
            found.append(parse_renderer(renderer))
    token = None
    for item in items:
        token = _token_of(item.get('continuationItemRenderer') or {}) or token
    if not token:
        body = (payload.get('continuationContents') or {}).get(
            'itemSectionContinuation') or {}
        for continuation in body.get('continuations') or []:
            token = ((continuation.get('nextContinuationData') or {}).get(
                'continuation') or token)
    return found, token


def comments_page(video_id, order=TOP, token=None):
    """A page of a video's comments: ([comment, ...], next token or None).

    `order` is TOP or NEWEST and only matters for the first page.
    """
    data, api_key, context = _watch(video_id)
    if not token:
        tokens = order_tokens(data)
        token = tokens.get(order) or tokens.get(TOP)
        if not token:
            return [], None
    return parse_page(_next(context, api_key, token))
