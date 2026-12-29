# -*- coding: utf-8 -*-
"""Strip SDH / hearing-impaired marks from SRT text, keeping dialogue and timings.

Ported from Nuvio's SubtitleSdhFilter:
  * removes speaker-change chevrons (>>, <<)
  * removes speaker labels such as "JOHN:" or "John:"
  * removes [sound descriptions]
  * removes (sound descriptions), but keeps numbers like (2024) and sentences
    with punctuation that do not look like a sound tag

A cue whose text becomes empty is removed from the SRT. Timings of the other
cues do not change.
"""
import re

try:
    import subtitle_sync
except Exception:
    subtitle_sync = None

_CHEVRON_RE = re.compile(r'[<>]{2,}[ \t]*')
_SPEAKER_LABEL_RE = re.compile(
    r"(?m)^([ \t]*-[ \t]*)?((?:[\w ()'#.,-]+|\[[^\]\r\n]*\])):(?=\s|$)[ \t]*",
    re.UNICODE,
)
_SQUARE_RE = re.compile(r'\[[^\]\r\n]*\][ \t]*')
_PAREN_RE = re.compile(r'[(（]([^()（）]*)[)）][ \t]*')
_PAREN_EXTRA = set("'#.,\"\\-\r\n")


def _is_speaker_label(label, text_follows):
    if label.startswith('['):
        return True
    if not any(ch.isalpha() for ch in label):
        return False
    if not any(ch.islower() for ch in label):
        return True
    if not text_follows:
        return False
    words = label.strip().split()
    if not words or len(words) > 3:
        return False
    return all(word and not word[0].islower() for word in words)


def _paren_allowed(inner):
    if not any(ch.isalpha() for ch in inner):
        return False
    for ch in inner:
        if ch.isalnum() or ch.isspace() or ch in _PAREN_EXTRA:
            continue
        return False
    return True


def filter_cue_text(text):
    """Return clean dialogue text for one cue, or '' when the cue has only SDH tags."""
    if not text:
        return ''
    filtered = _CHEVRON_RE.sub('', text)
    unlabelled = filtered

    def replace_label(match):
        label = match.group(2) or ''
        text_follows = bool(unlabelled[match.end():].strip())
        if _is_speaker_label(label, text_follows):
            return match.group(1) or ''
        return match.group(0)

    filtered = _SPEAKER_LABEL_RE.sub(replace_label, unlabelled)
    filtered = _SQUARE_RE.sub('', filtered)

    def replace_paren(match):
        inner = match.group(1) or ''
        if not inner.strip():
            return ''
        return '' if _paren_allowed(inner) else match.group(0)

    filtered = _PAREN_RE.sub(replace_paren, filtered)

    lines = []
    for line in filtered.split('\n'):
        line = line.strip()
        if not line:
            continue
        if all(ch.isspace() or ch == '-' for ch in line):
            continue
        lines.append(line)
    return '\n'.join(lines)


def filter_sdh_srt(text):
    """Return (filtered_srt, removed_cues, changed_cues)."""
    if not text or '-->' not in text or subtitle_sync is None:
        return text, 0, 0
    cues = subtitle_sync.parse_srt(text)
    if not cues:
        return text, 0, 0
    kept = []
    removed = 0
    changed = 0
    for cue in cues:
        original = cue.get('text') or ''
        cleaned = filter_cue_text(original)
        if not cleaned:
            removed += 1
            continue
        if cleaned != original:
            changed += 1
        kept.append({
            'start': cue['start'],
            'end': cue['end'],
            'text': cleaned,
        })
    if removed == 0 and changed == 0:
        return text, 0, 0
    if not kept:
        return '', removed, changed
    return subtitle_sync.format_srt(kept), removed, changed
