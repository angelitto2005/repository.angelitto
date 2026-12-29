# -*- coding: utf-8 -*-
import xbmc, xbmcgui, xbmcvfs, xbmcaddon
import os, re, json, time
import urllib.parse, urllib.request, urllib.error

try:
    from utils import repair_mojibake
except Exception:
    def repair_mojibake(text):
        return text.lstrip('\ufeff') if isinstance(text, str) else text

try:
    import gemini as _gemini
except Exception:
    _gemini = None

ADDON_NAME = '[B][COLOR FFB048B5]Sub[/COLOR][COLOR FF00BFFF]Studio[/COLOR][/B]'

GOOGLE_ENDPOINT = 'https://translate.googleapis.com/translate_a/t'
GOOGLE_CLIENT = 'dict-chrome-ex'
REQUEST_TIMEOUT = 35
MAX_RETRIES = 5              # transient network / 5xx retries
MAX_RESPONSE_RETRIES = 5     # malformed / partial (empty items) response retries
REQUEST_DELAY = 12.0         # 12s pause between batches: ~5 requests/minute max
MAX_BATCH_CHARS = 12000      # safe per-request text budget (multiple q params)
MAX_BATCH_SEGMENTS = 120     # max subtitle blocks per request
MAX_BATCH_ENCODED_BYTES = 30000  # encoded POST body budget (tested well above this)
BALANCE_LIMIT = 42

# Google's anonymous endpoint returns HTTP 429 ("unusual traffic"/CAPTCHA)
# when requests are too fast. Stop sending traffic during these cooldowns.
# Google says the block clears "after those requests stop"; in practice it can
# last minutes to hours, so start high and never hammer it.
RATE_LIMIT_COOLDOWNS = (300, 600, 1200, 2400, 3600, 3600, 3600, 3600)

_last_request_time = 0.0
_current_request_delay = REQUEST_DELAY
_status_callback = None


def _log(msg, level=None):
    try:
        if level is None:
            level = xbmc.LOGINFO
        xbmc.log(f"GOOGLE FREE: {msg}", level)
    except Exception:
        pass


def _get_addon_icon():
    try:
        return os.path.join(xbmcaddon.Addon().getAddonInfo('path'), 'icon.png')
    except Exception:
        return ''


def _notify(msg, duration=4000, error=False):
    try:
        icon = _get_addon_icon()
        if not icon:
            icon = xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO
        xbmcgui.Dialog().notification(ADDON_NAME, msg, icon, duration)
    except Exception:
        pass


def _player_has_media():
    try:
        return bool(xbmc.getCondVisibility('Player.HasMedia') or xbmc.getCondVisibility('Player.Paused'))
    except Exception:
        return False


def _status(message):
    callback = _status_callback
    if callback is not None:
        try:
            callback(message)
        except Exception:
            pass


def _wait_with_status(seconds, reason):
    """Sleep in 1s steps; stop early if the player/media is closed."""
    remaining = int(max(0, seconds))
    while remaining > 0:
        if not _player_has_media():
            return False
        _status(f'{reason} - {remaining}s')
        try:
            time.sleep(1)
        except Exception:
            return False
        remaining -= 1
    return _player_has_media()


def _make_batches(segments):
    batches = []
    current = []
    current_chars = 0
    current_bytes = 0
    for idx, text in enumerate(segments):
        cost_chars = len(text)
        cost_bytes = len(urllib.parse.quote_plus(text).encode('ascii')) + 2  # q=
        if current and (
            len(current) >= MAX_BATCH_SEGMENTS
            or current_chars + cost_chars > MAX_BATCH_CHARS
            or current_bytes + cost_bytes > MAX_BATCH_ENCODED_BYTES
        ):
            batches.append(current)
            current = []
            current_chars = 0
            current_bytes = 0
        current.append(idx)
        current_chars += cost_chars
        current_bytes += cost_bytes
    if current:
        batches.append(current)
    return batches


def _extract_response_value(item):
    if isinstance(item, str):
        return item
    if isinstance(item, list) and item:
        if isinstance(item[0], str):
            return item[0]
        if isinstance(item[0], list) and item[0] and isinstance(item[0][0], str):
            return item[0][0]
    return None


def _parse_batch_response(data, expected_count):
    if not isinstance(data, list) or len(data) != expected_count:
        return None
    return [_extract_response_value(item) for item in data]


def _request_google_batch(texts, target_lang):
    global _last_request_time, _current_request_delay
    if not texts:
        return []
    if not any(t and t.strip() for t in texts):
        return list(texts)

    query = urllib.parse.urlencode({
        'client': GOOGLE_CLIENT,
        'sl': 'auto',
        'tl': target_lang,
    })
    url = f'{GOOGLE_ENDPOINT}?{query}'
    body = urllib.parse.urlencode([('q', text) for text in texts]).encode('utf-8')

    rate_round = 0
    transient_round = 0
    response_round = 0

    while True:
        if not _player_has_media():
            return None

        wait = _current_request_delay - (time.time() - _last_request_time)
        if wait > 0:
            if not _wait_with_status(wait, 'Google Translate: pauză'):
                return None

        if not _player_has_media():
            return None

        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                    'Content-Type': 'application/x-www-form-urlencoded; charset=utf-8',
                    'Accept': 'application/json',
                },
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read().decode('utf-8', errors='replace')
            _last_request_time = time.time()

            data = json.loads(raw)
            parsed = _parse_batch_response(data, len(texts))
            if parsed is None:
                response_round += 1
                shape = (
                    f"type={type(data).__name__}, "
                    f"len={len(data) if isinstance(data, list) else '-'}, "
                    f"expected={len(texts)}"
                )
                if response_round <= MAX_RESPONSE_RETRIES:
                    _log(
                        f"Unexpected Google response ({shape}); "
                        f"retry {response_round}/{MAX_RESPONSE_RETRIES}.",
                        xbmc.LOGWARNING
                    )
                    if not _wait_with_status(2, 'Google Translate: răspuns invalid'):
                        return None
                    continue
                _log(
                    f"Unexpected Google response after {MAX_RESPONSE_RETRIES} retries ({shape}).",
                    xbmc.LOGERROR
                )
                return None

            bad_indices = [
                i for i, value in enumerate(parsed)
                if value is None or not value.strip()
            ]
            if bad_indices:
                # Google occasionally returns HTTP 200 with some empty entries.
                # Retry up to MAX_RESPONSE_RETRIES; if still empty, keep the
                # original text for those positions instead of aborting the batch.
                if response_round < MAX_RESPONSE_RETRIES:
                    response_round += 1
                    _log(
                        f"Google response had {len(bad_indices)}/{len(texts)} empty items; "
                        f"retry {response_round}/{MAX_RESPONSE_RETRIES}.",
                        xbmc.LOGWARNING
                    )
                    if not _wait_with_status(2, 'Google Translate: răspuns parțial'):
                        return None
                    continue
                if len(bad_indices) >= len(texts):
                    _log(
                        f"Google response had only empty items after "
                        f"{MAX_RESPONSE_RETRIES} retries.",
                        xbmc.LOGERROR
                    )
                    return None
                _log(
                    f"Google response still had {len(bad_indices)}/{len(texts)} empty items "
                    f"after {MAX_RESPONSE_RETRIES} retries; keeping source text for them.",
                    xbmc.LOGWARNING
                )
                for i in bad_indices:
                    parsed[i] = texts[i]
            return [value.strip() for value in parsed]

        except urllib.error.HTTPError as e:
            _last_request_time = time.time()

            if e.code in (403, 429):
                # Anti-bot / "unusual traffic" page. Stop sending requests for
                # a long enough cooldown, then continue instead of aborting.
                if rate_round >= len(RATE_LIMIT_COOLDOWNS):
                    _log(f"HTTP {e.code}; all cooldown rounds exhausted.", xbmc.LOGERROR)
                    return None
                cooldown = RATE_LIMIT_COOLDOWNS[rate_round]
                rate_round += 1
                # After a limit hit, stay slower for the rest of the run.
                _current_request_delay = min(15.0, max(6.0, _current_request_delay + 3.0))
                _log(
                    f"HTTP {e.code} (temporary Google limit); waiting {cooldown}s "
                    f"({rate_round}/{len(RATE_LIMIT_COOLDOWNS)})",
                    xbmc.LOGWARNING
                )
                if not _wait_with_status(cooldown, f'Google limită temporară (HTTP {e.code})'):
                    return None
                continue

            if e.code in (500, 502, 503, 504):
                transient_round += 1
                if transient_round > MAX_RETRIES:
                    _log(f"HTTP {e.code}; transient retries exhausted.", xbmc.LOGERROR)
                    return None
                wait_s = 5 * transient_round
                _log(f"HTTP {e.code}; retry {transient_round}/{MAX_RETRIES} in {wait_s}s", xbmc.LOGWARNING)
                if not _wait_with_status(wait_s, f'Google Translate: eroare {e.code}'):
                    return None
                continue

            _log(f"HTTP {e.code} from Google Translate", xbmc.LOGERROR)
            return None

        except Exception as e:
            _last_request_time = time.time()
            transient_round += 1
            if transient_round > MAX_RETRIES:
                _log(f"Request error ({type(e).__name__}): {e}; retries exhausted.", xbmc.LOGERROR)
                return None
            wait_s = 2 * transient_round
            _log(
                f"Request error ({type(e).__name__}): {e}; "
                f"retry {transient_round}/{MAX_RETRIES} in {wait_s}s",
                xbmc.LOGWARNING
            )
            if not _wait_with_status(wait_s, 'Google Translate: reîncerc...'):
                return None


def _translate_texts(texts, target_lang):
    if not texts:
        return []
    return _request_google_batch(texts, target_lang)


def _parse_srt(content):
    content = content.replace('\r\n', '\n').replace('\r', '\n').replace('\x00', '')
    pattern = re.compile(
        r'(\d+)\n'
        r'(\d{2}:\d{2}:\d{2},\d{3}\s*-->\s*\d{2}:\d{2}:\d{2},\d{3})\n'
        r'(.*?)(?=\n\n|\Z)',
        re.DOTALL,
    )
    blocks = []
    for bid, timing, text in pattern.findall(content.strip()):
        text = re.sub(r'\{.*?\}', '', text).strip()
        if text:
            blocks.append([bid.strip(), timing.strip(), text])
    return blocks


def _prepare_source_text(text):
    """Light source cleanup (same rules as the Gemini robot); never returns empty."""
    original = text.strip()
    if _gemini is not None:
        try:
            cleaned = _gemini._clean_hi_text(original)
            cleaned = _gemini._clean_interjections(cleaned, is_translated=False)
            if cleaned and cleaned.strip():
                return cleaned.strip()
        except Exception:
            pass
    return original


def _prepare_translation_text(text):
    # <br/> keeps line breaks inside a subtitle block intact through Google Translate.
    return text.replace('\n', '<br/>')


def _postprocess_translation(original_text, translated_text):
    raw = re.sub(r'<br\s*/?>', '\n', translated_text or '', flags=re.IGNORECASE).strip()
    if not raw:
        return original_text

    tr = raw
    if _gemini is not None:
        try:
            tr = _gemini._clean_hi_text(tr)
            tr = _gemini._clean_interjections(tr, is_translated=True)
        except Exception:
            tr = raw

    if not tr or not tr.strip():
        return _balance_block(raw)

    if _gemini is not None:
        try:
            tr = _gemini._post_process_text(tr)
            tr = _gemini._restore_formatting(original_text, tr)
        except Exception:
            pass

    tr = _balance_block(tr)
    return tr if tr.strip() else _balance_block(raw)


def _balance_block(text, limit=BALANCE_LIMIT):
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    if len(lines) == 1 and len(lines[0]) > limit:
        words = lines[0].split()
        if len(words) > 1:
            best = None
            for i in range(1, len(words)):
                first = ' '.join(words[:i])
                second = ' '.join(words[i:])
                if len(first) <= limit and len(second) <= limit:
                    score = abs(len(first) - len(second))
                    if best is None or score < best[0]:
                        best = (score, first, second)
            if best:
                return best[1] + '\n' + best[2]
    return '\n'.join(lines)


def _build_srt(blocks, translated_texts):
    parts = []
    for i, (bid, timing, original_text) in enumerate(blocks):
        text = translated_texts[i] if i < len(translated_texts) and translated_texts[i] else original_text
        parts.append(f"{bid}\n{timing}\n{text}\n")
    return '\n'.join(parts)


def _write_subtitle_file(path, raw_bytes):
    try:
        parent = os.path.dirname(path)
        if parent and not xbmcvfs.exists(parent):
            xbmcvfs.mkdirs(parent)
        fh = xbmcvfs.File(path, 'wb')
        fh.write(raw_bytes)
        fh.close()
        return True
    except Exception:
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, 'wb') as f:
                f.write(raw_bytes)
            return True
        except Exception as e:
            _log(f"Write error: {e}", xbmc.LOGERROR)
            return False


def _write_output(output_path, srt_content, target_lang, activate=True, is_final=False, activate_path=None):
    # Google Translate must keep the original SRT timings exactly, so no
    # duration adjustment is applied here.
    try:
        raw = repair_mojibake(srt_content).encode('utf-8')
    except Exception:
        raw = srt_content.encode('utf-8')

    if not _write_subtitle_file(output_path, raw):
        return False

    if activate and _player_has_media():
        temp_sub = activate_path
        if not temp_sub:
            try:
                temp_dir = xbmcvfs.translatePath('special://temp/substudio_subs/')
                temp_sub = os.path.join(temp_dir, f"google_{int(time.time())}.srt")
            except Exception:
                temp_sub = output_path
        if _write_subtitle_file(temp_sub, raw):
            try:
                if xbmc.getCondVisibility('Player.HasVideo'):
                    # Reuse the same path for every batch. Kodi reopens the
                    # subtitle file on setSubtitles() and keeps a single entry
                    # in the player subtitle list.
                    xbmc.Player().setSubtitles(temp_sub)
            except Exception as e:
                _log(f"Activate error: {e}", xbmc.LOGWARNING)
    return True


def run_translation(sub_addon_id, source_activate_event=None, progressive=False, result_info=None):
    global _status_callback, _current_request_delay, _last_request_time
    # Wait for service.py's delayed activation of the original subtitle to
    # finish first; otherwise that delayed call would switch the player back
    # to the source SRT after our first translated batch was already shown.
    if source_activate_event is not None:
        try:
            source_activate_event.wait(2.0)
        except Exception:
            pass
    try:
        _addon = xbmcaddon.Addon(sub_addon_id)
    except Exception as e:
        _log(f"Cannot access addon {sub_addon_id}: {e}", xbmc.LOGERROR)
        return

    if _addon.getSetting('robot_activat') != 'true':
        return

    _current_request_delay = REQUEST_DELAY
    _last_request_time = 0.0

    langs = ["ro", "en", "es", "fr", "de", "it", "hu", "pt", "ru", "tr",
             "bg", "el", "pl", "cs", "nl", "id", "ar"]
    try:
        target_lang = langs[_addon.getSettingInt('subs_languages')]
    except Exception:
        target_lang = "ro"

    profile_path = xbmcvfs.translatePath('special://profile/addon_data/%s/' % sub_addon_id)
    try:
        res = xbmcvfs.listdir(profile_path)
        files = res[1] if isinstance(res, tuple) else res
    except Exception as e:
        _log(f"listdir failed: {e}", xbmc.LOGERROR)
        return

    srt_files = [f for f in files if f.lower().endswith('.srt') and not f.startswith('robot_tradus')]
    if not srt_files:
        _notify('No SRT file to translate!', error=True)
        return

    original_name = srt_files[0]
    sub_path = os.path.join(profile_path, original_name)

    try:
        fh = xbmcvfs.File(sub_path)
        content = fh.read()
        fh.close()
        if isinstance(content, bytes):
            content = content.decode('utf-8-sig', errors='replace')
        content = repair_mojibake(content)
    except Exception as e:
        _log(f"Cannot read {original_name}: {e}", xbmc.LOGERROR)
        _notify('Cannot read subtitle file!', error=True)
        return

    blocks = _parse_srt(content)

    base = re.sub(r'\.[a-z]{2,3}$', '', os.path.splitext(original_name)[0], flags=re.IGNORECASE)
    output_name = f"{base}.(Google).{target_lang}.srt"
    output_path = os.path.join(profile_path, output_name)
    if xbmcvfs.exists(output_path):
        try:
            xbmcvfs.delete(output_path)
        except Exception:
            pass

    try:
        temp_root = xbmcvfs.translatePath('special://temp/substudio_subs/')
        active_sub_path = os.path.join(
            temp_root, f"google_active_{int(time.time())}", output_name
        )
    except Exception:
        active_sub_path = None

    if progressive:
        _run_progressive_google(sub_addon_id, target_lang, original_name, sub_path,
                                output_path, output_name, active_sub_path, blocks)
        return

    if not blocks:
        _log("0 valid SRT blocks.", xbmc.LOGERROR)
        _notify('Invalid SRT file (0 blocks)!', error=True)
        return

    block_texts = [text for _bid, _timing, text in blocks]
    segments = [_prepare_translation_text(_prepare_source_text(text)) for text in block_texts]
    if not segments:
        _notify('No text to translate!', error=True)
        return

    batches = _make_batches(segments)
    total = len(segments)
    translated = list(block_texts)
    processed = 0
    completed = True
    start_time = time.time()

    _log(f"Translating {original_name} -> {output_name} | {len(blocks)} blocks, {len(batches)} batches")
    _notify(
        f'[B][COLOR orange]Google Translate[/COLOR][/B]: '
        f'[B][COLOR yellow]{len(blocks)}[/COLOR][/B] blocks, '
        f'[B][COLOR lime]{len(batches)}[/COLOR][/B] batches'
    )

    pDialog = xbmcgui.DialogProgressBG()
    try:
        pDialog.create(ADDON_NAME, f'Google Translate: 0/{total} blocks')
    except Exception:
        pDialog = None

    if pDialog is not None:
        def _update_status_dialog(message):
            try:
                pDialog.update(int(processed / total * 100), ADDON_NAME, message)
            except Exception:
                pass
        _status_callback = _update_status_dialog

    try:
        for batch_no, batch_indices in enumerate(batches, 1):
            if not _player_has_media():
                _log("Player stopped; aborting Google Translate.", xbmc.LOGINFO)
                completed = False
                break

            batch_texts = [segments[i] for i in batch_indices]
            results = _translate_texts(batch_texts, target_lang)
            if results is None:
                _log(f"Batch {batch_no}/{len(batches)} failed (HTTP/limit).", xbmc.LOGERROR)
                completed = False
                break

            for idx, translated_text in zip(batch_indices, results):
                if translated_text:
                    translated[idx] = _postprocess_translation(block_texts[idx], translated_text)

            processed += len(batch_indices)
            srt_now = _build_srt(blocks, translated)
            # Show partial translation immediately and update the SAME temp
            # subtitle path for every batch (Kodi reloads it in place, so the
            # player keeps only one translated SRT entry).
            _write_output(
                output_path, srt_now, target_lang,
                activate=True, activate_path=active_sub_path
            )
            _log(f"Batch {batch_no}/{len(batches)} translated ({processed}/{total} blocks).")

            if pDialog is not None:
                try:
                    pDialog.update(
                        int(processed / total * 100),
                        ADDON_NAME,
                        f'Google Translate: {processed}/{total} blocks ({batch_no}/{len(batches)})'
                    )
                except Exception:
                    pass

            if batch_no < len(batches):
                if not _wait_with_status(_current_request_delay, 'Google Translate: pauză'):
                    completed = False
                    break
    except Exception as e:
        _log(f"Critical error: {type(e).__name__}: {e}", xbmc.LOGERROR)
        completed = False
    finally:
        _status_callback = None
        if pDialog is not None:
            try:
                pDialog.close()
            except Exception:
                pass

    elapsed = int(time.time() - start_time)
    minutes = elapsed // 60
    seconds = elapsed % 60
    is_complete = bool(completed and processed == total and total > 0)
    if is_complete:
        srt_final = _build_srt(blocks, translated)
        _write_output(
            output_path, srt_final, target_lang,
            activate=True, is_final=True, activate_path=active_sub_path
        )
        if _gemini is not None:
            try:
                _gemini._save_translation(output_path, output_name, sub_addon_id)
            except Exception as e:
                _log(f"Save translation error: {e}", xbmc.LOGWARNING)
        _log(f"FINISHED - {len(blocks)} blocks in {elapsed}s", xbmc.LOGINFO)
        _notify(
            f'[B][COLOR lime]Google Translate finished![/COLOR][/B] '
            f'[B][COLOR yellow]{total}[/COLOR][/B] blocks in '
            f'[B][COLOR pink]{minutes}m{seconds}s[/COLOR][/B]',
            duration=5000
        )
    elif processed > 0:
        srt_partial = _build_srt(blocks, translated)
        _write_output(
            output_path, srt_partial, target_lang,
            activate=True, is_final=True, activate_path=active_sub_path
        )
        _notify(
            f'[B][COLOR orange]Google Translate stopped[/COLOR][/B] '
            f'[B][COLOR yellow]{processed}[/COLOR][/B]/[B]{total}[/B] blocks in '
            f'[B][COLOR pink]{minutes}m{seconds}s[/COLOR][/B]',
            duration=5000
        )
    else:
        _notify('[B][COLOR red]Google Translate failed![/COLOR][/B] Try again later.', duration=5000)
    if isinstance(result_info, dict):
        result_info.update({
            'complete': is_complete,
            'output_path': output_path,
            'output_name': output_name,
            'active_path': active_sub_path or '',
        })


# ═══════════════════════════════════════════════════════════════════
#  PROGRESSIVE (LIVE) TRANSLATION — Usenet VFS embedded subtitle
#  The source SRT grows while the film plays; new blocks are translated
#  as they appear and the same temp subtitle path is updated in place.
# ═══════════════════════════════════════════════════════════════════
PROGRESSIVE_SAFE_AHEAD = 20.0
PROGRESSIVE_MAX_WAIT = 45.0


def _timing_end_seconds(timing):
    try:
        _left, right = str(timing).split('-->', 1)
        h, m, rest = right.strip().split(':')
        s, ms = rest.split(',')
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0
    except Exception:
        return 0.0


def _player_time_seconds():
    try:
        return float(xbmc.Player().getTime() or 0.0)
    except Exception:
        return 0.0


def _translated_coverage(blocks, translated):
    coverage = 0.0
    for _bid, timing, text in blocks:
        if (timing, text) in translated:
            end = _timing_end_seconds(timing)
            if end > coverage:
                coverage = end
    return coverage


def _srt_from_map(blocks, translated):
    parts = []
    for bid, timing, text in blocks:
        value = translated.get((timing, text))
        if value is None:
            value = text
        parts.append(f"{bid}\n{timing}\n{value}\n")
    return '\n'.join(parts)


def _read_live_source(path):
    try:
        fh = xbmcvfs.File(path)
        content = fh.read()
        fh.close()
        if isinstance(content, bytes):
            content = content.decode('utf-8-sig', errors='replace')
        return repair_mojibake(content or '')
    except Exception:
        return ''


def _live_source_marker_complete(path):
    """True only when the embedded live reader reached the END of the track.
    The worker writes 'done' when follower.done, 'stopped' when playback ended early."""
    try:
        if not (xbmcvfs.exists(path) or os.path.exists(path)):
            return False
        fh = xbmcvfs.File(path)
        raw = fh.read()
        fh.close()
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='ignore')
        return (raw or '').strip().lower() == 'done'
    except Exception:
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as fh:
                return (fh.read() or '').strip().lower() == 'done'
        except Exception:
            return False


def _run_progressive_google(sub_addon_id, target_lang, original_name, sub_path,
                            output_path, output_name, active_sub_path, first_blocks):
    global _current_request_delay, _last_request_time
    translated = {}
    last_request = 0.0
    pending_since = None
    last_sig = None
    started = time.time()
    done_marker = sub_path + '.done'
    _log(f"Progressive translation {original_name} -> {output_name} (live source)")
    _notify(
        f'[B][COLOR orange]Google Translate[/COLOR][/B]: '
        f'[B][COLOR lime]live[/COLOR][/B] from the video'
    )
    pDialog = xbmcgui.DialogProgressBG()
    try:
        pDialog.create(ADDON_NAME, 'Google Translate: live subtitle')
    except Exception:
        pDialog = None
    completed = False
    try:
        while True:
            if not _player_has_media():
                _log("Player stopped; ending live Google Translate.", xbmc.LOGINFO)
                break
            content = _read_live_source(sub_path)
            blocks = _parse_srt(content) if content else []
            if not blocks:
                blocks = list(first_blocks or [])
            pending = []
            for bid, timing, text in blocks:
                key = (timing, text)
                if key not in translated:
                    pending.append((key, text))
            source_done = _live_source_marker_complete(done_marker)
            now = time.time()
            if pending:
                if pending_since is None:
                    pending_since = now
                waited = now - pending_since
                coverage = _translated_coverage(blocks, translated)
                play_t = _player_time_seconds()
                behind = coverage <= play_t + PROGRESSIVE_SAFE_AHEAD
                if (now - last_request) >= _current_request_delay and (
                        not translated or source_done or behind
                        or len(pending) >= MAX_BATCH_SEGMENTS
                        or waited >= PROGRESSIVE_MAX_WAIT):
                    batch = pending[:MAX_BATCH_SEGMENTS]
                    _log(f"Live batch: {len(batch)} line(s) (pending {len(pending)}, "
                         f"coverage {int(coverage)}s, player {int(play_t)}s)")
                    texts = [_prepare_translation_text(_prepare_source_text(text))
                             for _key, text in batch]
                    results = _translate_texts(texts, target_lang)
                    last_request = time.time()
                    pending_since = None
                    if results is None:
                        _log("Live batch failed (HTTP/limit); stopping.", xbmc.LOGERROR)
                        break
                    for (key, original), value in zip(batch, results):
                        if value:
                            translated[key] = _postprocess_translation(original, value)
            else:
                pending_since = None
            sig = (len(blocks), len(translated))
            if blocks and sig != last_sig:
                srt_now = _srt_from_map(blocks, translated)
                _write_output(output_path, srt_now, target_lang,
                              activate=True, activate_path=active_sub_path)
                last_sig = sig
            if source_done and not pending:
                completed = True
                break
            if pDialog is not None:
                try:
                    pDialog.update(0, ADDON_NAME,
                                   f'Google Translate: {len(translated)}/{len(blocks)} lines (live)')
                except Exception:
                    pass
            time.sleep(1.0)
    except Exception as exc:
        _log(f"Live critical error: {type(exc).__name__}: {exc}", xbmc.LOGERROR)
    finally:
        if pDialog is not None:
            try:
                pDialog.close()
            except Exception:
                pass

    content = _read_live_source(sub_path)
    blocks = _parse_srt(content) if content else []
    if not blocks:
        blocks = list(first_blocks or [])
    leftover = [(timing, text) for _bid, timing, text in blocks if (timing, text) not in translated]
    if leftover:
        try:
            for start in range(0, len(leftover), MAX_BATCH_SEGMENTS):
                chunk = leftover[start:start + MAX_BATCH_SEGMENTS]
                texts = [_prepare_translation_text(_prepare_source_text(text)) for _key, text in chunk]
                results = _translate_texts(texts, target_lang)
                if results is None:
                    break
                for (key, original), value in zip(chunk, results):
                    if value:
                        translated[key] = _postprocess_translation(original, value)
            _log(f"Live leftover translated: {len(translated)}/{len(blocks)} blocks")
        except Exception as exc:
            _log(f"Live leftover error: {exc}", xbmc.LOGWARNING)
    elapsed = int(time.time() - started)
    source_complete = _live_source_marker_complete(done_marker)
    all_translated = bool(blocks) and all(
        (timing, text) in translated for _bid, timing, text in blocks)
    can_save = bool(all_translated and source_complete)
    if blocks and translated:
        srt_final = _srt_from_map(blocks, translated)
        _write_output(output_path, srt_final, target_lang,
                      activate=True, is_final=True, activate_path=active_sub_path)
        if can_save:
            if _gemini is not None:
                try:
                    _gemini._save_translation(output_path, output_name, sub_addon_id)
                except Exception as exc:
                    _log(f"Save translation error: {exc}", xbmc.LOGWARNING)
            _log(f"LIVE FINISHED - {len(translated)}/{len(blocks)} blocks in {elapsed}s", xbmc.LOGINFO)
            _notify(
                f'[B][COLOR lime]Google Translate[/COLOR][/B]: '
                f'[B][COLOR yellow]{len(translated)}[/COLOR][/B] lines translated',
                duration=5000
            )
        else:
            _log(f"LIVE STOPPED - {len(translated)}/{len(blocks)} blocks in {elapsed}s "
                 f"(not saved: source_complete={source_complete}, all_translated={all_translated})",
                 xbmc.LOGINFO)
            _notify(
                f'[B][COLOR orange]Google Translate stopped[/COLOR][/B]: '
                f'[B][COLOR yellow]{len(translated)}[/COLOR][/B]/[B]{len(blocks)}[/B] lines (not saved)',
                duration=5000
            )
    else:
        _notify('[B][COLOR red]Google Translate failed![/COLOR][/B] Try again later.', duration=5000)
