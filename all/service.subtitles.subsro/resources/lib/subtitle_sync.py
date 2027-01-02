# -*- coding: utf-8 -*-
"""Auto Sync: align a downloaded subtitle to the subtitle embedded in the video.

Only timestamps are compared. The text is never translated or modified; only
the start/end times are rewritten when a confident match is found.

The aligner searches a constant delay first (scale 1.0). If that is not a
confident match, it also tries the common frame-rate ratios (23.976 / 24 / 25).
A coarse activity correlation finds candidate delays; a cue-level interval and
start-time check refines and validates the best ones. If the match is not
confident, the original SRT is returned unchanged.

When the target was made for another cut of the film (scenes added or removed),
the delay is not constant: the single-shift fit is weak (low score or high
residual) and the aligner then looks for a piecewise-constant shift over the
whole film (same engine as Angelo_Subtitle_AutoSync v7.0, SRT reference only).
Only timestamps change; every cue keeps its own duration and, like the script,
short lines are extended to reading speed and a 50 ms gap is kept between cues.
"""

import array
import bisect
import math
import re

try:
    _bit_count = int.bit_count
except AttributeError:
    def _bit_count(value):
        return bin(value).count('1')



CANDIDATE_SCALES = (
    1.0,
    24000.0 / 23976.0,
    23976.0 / 24000.0,
    25000.0 / 23976.0,
    23976.0 / 25000.0,
    25000.0 / 24000.0,
    24000.0 / 25000.0,
)

MIN_CUES = 4
MAX_OFFSET_MS = 600000
COARSE_BIN_MS = 1000
COARSE_PEAKS = 3
COARSE_MIN_SCORE = 0.60
PEAK_SEPARATION_BINS = 1
EXTRA_SCALES = 2
START_TOLERANCE_MS = 1200
MATCH_EXPAND_MS = 600
FINE_COARSE_STEP_MS = 100
FINE_COARSE_RADIUS_MS = 1500
FINE_FINE_STEP_MS = 25
FINE_FINE_RADIUS_MS = 100

# Live sync: a reference that covers only part of the film.
PARTIAL_REF_MIN_CUES = 8
PARTIAL_REF_MIN_SPAN_MS = 15000
PARTIAL_REF_SCALE_SPAN_RATIO = 0.50
PARTIAL_REF_MIN_MARGIN = 0.04

# Sparse/gappy reference seeds from cue-start differences.
SAMPLED_MAX_OFFSET_MS = 600000
SAMPLED_BIN_MS = 250
SAMPLED_TOLERANCE_MS = 1250
SAMPLED_DISTINCT_MS = 3000
SAMPLED_MIN_MATCHES = 8
SAMPLED_MIN_COVERAGE = 0.60
SAMPLED_MIN_MARGIN = 0.06
SAMPLED_SEGMENTS = 3
SAMPLED_SEEDS = 4
SAMPLED_HIST_CANDIDATES = 6

_TIME_LINE_RE = re.compile(
    r'(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*'
    r'(\d{1,2}):(\d{2}):(\d{2})[,.](\d{3})'
)

# Legacy (ANSI) SRT bytes: UTF-8 / UTF-16 are tried first, then the code page
# that gives the most plausible text. Romanian ANSI files are CP1250; CP1252
# maps the same bytes (0xE3, 0xBA, 0xFE ...) to "ã", "º", "þ", so reading a
# CP1250 file as CP1252 shows exactly those characters instead of a-breve,
# s/t with comma. Score good diacritics up and those tell-tale characters down.
_LEGACY_GOOD_CHARS = (
    '\u0103\u00e2\u00ee\u0219\u021b\u015f\u0163'
    '\u0102\u00c2\u00ce\u0218\u021a\u015e\u0162'
    '\u00e1\u00e9\u00ed\u00f3\u00fa\u00e0\u00e8\u00ec\u00f2\u00f9'
    '\u00e4\u00eb\u00ef\u00f6\u00fc\u00e7\u00f1\u00f5\u00e5\u00e6\u00f8'
    '\u00c1\u00c9\u00cd\u00d3\u00da\u00c0\u00c8\u00cc\u00d2\u00d9'
    '\u00c4\u00cb\u00cf\u00d6\u00dc\u00c7\u00d1\u00d5\u00c5\u00c6\u00d8'
)
_LEGACY_BAD_CHARS = '\u00e3\u00c3\u00ba\u00aa\u00fe\u00de\u00f0\u00d0\u00ff'
_LEGACY_ENCODINGS = ('cp1250', 'cp1252', 'iso-8859-2', 'cp1251', 'latin-1')


def _legacy_text_score(text):
    score = 0
    for ch in _LEGACY_GOOD_CHARS:
        score += text.count(ch)
    for ch in _LEGACY_BAD_CHARS:
        score -= 2 * text.count(ch)
    for code in range(32):
        if code not in (9, 10, 13):
            score -= 5 * text.count(chr(code))
    return score


def decode_subtitle_bytes(data):
    """Decode SRT bytes: UTF-8 / UTF-16 first, then legacy ANSI code pages.

    The returned text is always unicode; callers write it back as UTF-8, so
    the diacritics of an ANSI file survive the sync untouched.
    """
    if not data:
        return ''
    if isinstance(data, str):
        return data.lstrip('\ufeff')
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        try:
            return data.decode('utf-16')
        except UnicodeDecodeError:
            return data.decode('utf-16', errors='replace')
    if b'\x00' in data and data.count(b'\x00') * 4 >= len(data):
        # UTF-16 without BOM: one zero byte per character.
        best = None
        for encoding in ('utf-16-le', 'utf-16-be'):
            try:
                alt = data.decode(encoding)
            except UnicodeDecodeError:
                continue
            score = _legacy_text_score(alt)
            if best is None or score > best[0]:
                best = (score, alt)
        if best is not None:
            return best[1]
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        pass
    best_text = None
    best_score = None
    for encoding in _LEGACY_ENCODINGS:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        score = _legacy_text_score(text)
        if best_score is None or score > best_score:
            best_text = text
            best_score = score
    if best_text is not None:
        return best_text
    return data.decode('cp1250', errors='replace')


def _to_ms(hours, minutes, seconds, millis):
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(millis)


def _ms_to_srt(ms):
    ms = max(0, int(round(ms)))
    hours, rem = divmod(ms, 3600000)
    minutes, rem = divmod(rem, 60000)
    seconds, millis = divmod(rem, 1000)
    return '%02d:%02d:%02d,%03d' % (hours, minutes, seconds, millis)


def parse_srt(text):
    """Parse SRT cues into dicts: {'start': ms, 'end': ms, 'text': str}."""
    if not text:
        return []
    if isinstance(text, bytes):
        text = decode_subtitle_bytes(text)
    text = text.lstrip('\ufeff').replace('\r\n', '\n').replace('\r', '\n')
    cues = []
    for block in re.split(r'\n[ \t]*\n', text.strip()):
        lines = block.split('\n')
        timing_index = -1
        match = None
        for index, line in enumerate(lines):
            match = _TIME_LINE_RE.search(line)
            if match:
                timing_index = index
                break
        if match is None:
            continue
        start = _to_ms(*match.groups()[:4])
        end = _to_ms(*match.groups()[4:8])
        body = '\n'.join(lines[timing_index + 1:]).strip('\n')
        if end <= start:
            end = start + 1
        cues.append({'start': start, 'end': end, 'text': body})
    cues.sort(key=lambda cue: cue['start'])
    return cues


def format_srt(cues):
    parts = []
    for number, cue in enumerate(cues, 1):
        parts.append('%d\n%s --> %s\n%s\n' % (
            number,
            _ms_to_srt(cue['start']),
            _ms_to_srt(cue['end']),
            cue.get('text', ''),
        ))
    return '\n'.join(parts)


def _merge_intervals(intervals):
    merged = []
    for start, end in intervals:
        if end <= start:
            end = start + 1
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _total_duration(intervals):
    return sum(end - start for start, end in intervals)


def _overlap_ms(first, second):
    i = j = 0
    total = 0
    while i < len(first) and j < len(second):
        a0, a1 = first[i]
        b0, b1 = second[j]
        lo = a0 if a0 > b0 else b0
        hi = a1 if a1 < b1 else b1
        if hi > lo:
            total += hi - lo
        if a1 < b1:
            i += 1
        else:
            j += 1
    return total


def _overlaps_any(start, end, merged, starts):
    """True if [start, end] intersects any interval in merged."""
    if not merged:
        return False
    index = bisect.bisect_left(starts, end + 1)
    # The last interval starting before end, and the next one, cover all cases.
    for candidate in (index - 1, index):
        if 0 <= candidate < len(merged):
            lo, hi = merged[candidate]
            if hi > start and lo < end:
                return True
    return False


def _build_activity(cues, scale, bin_ms):
    """Binary activity per coarse bin, plus the sorted active bin indices."""
    if not cues:
        return bytearray(), []
    max_end = max(cue['end'] for cue in cues) * scale
    count = int(max_end // bin_ms) + 2
    activity = bytearray(count)
    for cue in cues:
        start = int((cue['start'] * scale) // bin_ms)
        end = int((cue['end'] * scale + bin_ms - 1) // bin_ms)
        if start < 0:
            start = 0
        if end > count:
            end = count
        if end > start:
            activity[start:end] = b'\x01' * (end - start)
    active = [index for index, value in enumerate(activity) if value]
    return activity, active


def _coarse_candidates(ref_bins, ref_prefix, ref_len, target_bins,
                       min_lag_bins, max_lag_bins, partial_ref=False,
                       ref_origin_bins=0):
    """Find up to COARSE_PEAKS candidate delays by activity correlation.

    For a partial reference the activity array is indexed from the first cue of
    the reference window, so ref_origin_bins (the window start on the film
    timeline, in coarse bins) is subtracted when mapping target bins into it.
    Without this a mid-film window counted the target activity before the
    window as well, diluting the score below COARSE_MIN_SCORE.
    """
    if not target_bins or ref_len <= 0:
        return []
    target_total = len(target_bins)
    if partial_ref:
        ref_active_total = ref_prefix[-1] if ref_prefix else 0
        min_target_in = max(2, int(ref_active_total * 0.35))
    else:
        min_target_in = max(1, int(target_total * 0.35))
    scores = []
    for lag in range(min_lag_bins, max_lag_bins + 1):
        base = lag - ref_origin_bins
        lo_index = bisect.bisect_left(target_bins, -base)
        hi_index = bisect.bisect_right(target_bins, ref_len - 1 - base)
        target_in = hi_index - lo_index
        if target_in <= 0:
            continue
        # For a full target, ignore lags where most of it falls outside the
        # reference. For a partial reference, only the region around the
        # reference is compared.
        if target_in < min_target_in:
            continue
        overlap = 0
        for position in range(lo_index, hi_index):
            index = target_bins[position] + base
            overlap += ref_bins[index]
        if overlap <= 0:
            continue
        first_ref = target_bins[lo_index] + base
        last_ref = target_bins[hi_index - 1] + base + 1
        if first_ref < 0:
            first_ref = 0
        if last_ref > ref_len:
            last_ref = ref_len
        ref_in = ref_prefix[last_ref] - ref_prefix[first_ref]
        if ref_in <= 0:
            continue
        if partial_ref:
            # The target must cover the whole reference, not only a dense tail.
            score = overlap / math.sqrt(target_in * max(1, ref_active_total))
        else:
            score = overlap / math.sqrt(target_in * ref_in)
        if score >= COARSE_MIN_SCORE:
            scores.append((lag, score))

    if not scores:
        return []
    scores.sort(key=lambda item: item[1], reverse=True)
    peaks = []
    for lag, score in scores:
        if all(abs(lag - chosen[0]) > PEAK_SEPARATION_BINS for chosen in peaks):
            peaks.append((lag, score))
            if len(peaks) >= COARSE_PEAKS:
                break
    return peaks


def _nearest_residual(value, sorted_values):
    if not sorted_values:
        return None
    index = bisect.bisect_left(sorted_values, value)
    best = None
    for position in (index - 1, index):
        if 0 <= position < len(sorted_values):
            delta = abs(sorted_values[position] - value)
            if best is None or delta < best:
                best = delta
    return best


def _evaluate_shift(reference, ref_starts, ref_merged, ref_merged_starts,
                    ref_duration, target, scale, shift, partial, partial_ref=False):
    """Cue-level score and validation numbers for one (scale, shift)."""
    mapped = []
    for cue in target:
        start = int(round(cue['start'] * scale + shift))
        end = int(round(cue['end'] * scale + shift))
        if start < 0:
            start = 0
        if end <= start:
            end = start + 1
        mapped.append((start, end))
    mapped.sort()
    all_mapped_starts = [start for start, _end in mapped]
    if partial_ref:
        # Only cues that land around a reference segment are scored. This lets
        # a short live reference validate a full target without penalising the
        # rest of the film. Gaps between sparse reference segments are ignored.
        scored = []
        for start, end in mapped:
            if _overlaps_any(start - MATCH_EXPAND_MS, end + MATCH_EXPAND_MS,
                             ref_merged, ref_merged_starts):
                scored.append((start, end))
        if len(scored) < MIN_CUES:
            return None
        target_merged = _merge_intervals(scored)
        target_starts = [start for start, _end in scored]
        scored_target_count = len(scored)
    else:
        scored = mapped
        target_merged = _merge_intervals(mapped)
        target_starts = all_mapped_starts
        scored_target_count = len(mapped)
    target_duration = _total_duration(target_merged)
    if target_duration <= 0 or ref_duration <= 0:
        return None

    overlap_ms = _overlap_ms(target_merged, ref_merged)
    overlap_target = overlap_ms / float(target_duration)
    overlap_reference = overlap_ms / float(ref_duration)

    matched_starts = 0
    residuals = []
    # Both lists are sorted: a two-pointer scan is much cheaper than a bisect
    # per cue (this function runs dozens of times per sync on every live tick).
    if ref_starts:
        _j = 0
        _nr = len(ref_starts)
        for start in target_starts:
            while _j + 1 < _nr and abs(ref_starts[_j + 1] - start) <= abs(ref_starts[_j] - start):
                _j += 1
            residual = abs(ref_starts[_j] - start)
            if residual <= START_TOLERANCE_MS:
                matched_starts += 1
                residuals.append(residual)
    matched_ref_starts = 0
    if all_mapped_starts:
        _j = 0
        _nm = len(all_mapped_starts)
        for ref_start in ref_starts:
            while _j + 1 < _nm and abs(all_mapped_starts[_j + 1] - ref_start) <= abs(all_mapped_starts[_j] - ref_start):
                _j += 1
            residual = abs(all_mapped_starts[_j] - ref_start)
            if residual <= START_TOLERANCE_MS:
                matched_ref_starts += 1

    start_agree_target = matched_starts / float(max(1, scored_target_count))
    start_agree_reference = matched_ref_starts / float(len(reference))

    matched_cues = 0
    target_merged_starts = [interval[0] for interval in target_merged]
    for start, end in scored:
        # A cue matches when it overlaps the reference, with a small tolerance
        # for differently split lines and subtitle lead/lag.
        expanded_start = start - MATCH_EXPAND_MS
        expanded_end = end + MATCH_EXPAND_MS
        if _overlaps_any(expanded_start, expanded_end, ref_merged, ref_merged_starts):
            matched_cues += 1
    matched_target = matched_cues / float(max(1, scored_target_count))

    matched_reference_cues = 0
    for cue in reference:
        if _overlaps_any(cue['start'] - MATCH_EXPAND_MS, cue['end'] + MATCH_EXPAND_MS,
                         target_merged, target_merged_starts):
            matched_reference_cues += 1
    matched_reference = matched_reference_cues / float(len(reference))

    if residuals:
        residuals.sort()
        middle = len(residuals) // 2
        if len(residuals) % 2:
            median_residual = residuals[middle]
        else:
            median_residual = (residuals[middle - 1] + residuals[middle]) / 2.0
    else:
        median_residual = 9999.0

    if partial:
        score = (0.55 * overlap_target + 0.35 * start_agree_target +
                 0.10 * overlap_reference)
    else:
        score = (0.40 * overlap_target + 0.25 * overlap_reference +
                 0.25 * start_agree_target + 0.10 * start_agree_reference)

    return {
        'score': score,
        'shift': shift,
        'scale': scale,
        'overlap_target': overlap_target,
        'overlap_reference': overlap_reference,
        'start_agree_target': start_agree_target,
        'start_agree_reference': start_agree_reference,
        'matched_target': matched_target,
        'matched_reference': matched_reference,
        'median_residual_ms': median_residual,
        'scored_target_count': scored_target_count,
        'mapped': mapped,
    }


def _is_confident(result, target, reference, partial, partial_ref=False, strict=False):
    if len(target) < MIN_CUES or len(reference) < MIN_CUES:
        return False
    if result is None:
        return False
    if partial_ref:
        if len(reference) < PARTIAL_REF_MIN_CUES:
            return False
        min_scored = max(MIN_CUES, int(min(len(reference), len(target)) * 0.60))
        if result.get('scored_target_count', 0) < min_scored:
            return False
        if result['overlap_target'] < 0.70:
            return False
        if result['start_agree_target'] < 0.55 and result['matched_target'] < 0.75:
            return False
        if result['median_residual_ms'] > 350:
            return False
        if result['score'] < 0.72:
            return False
        if result['overlap_reference'] < 0.60:
            return False
        if (result['start_agree_reference'] < 0.45 and
                result['matched_reference'] < 0.70):
            return False
        return True
    if result['overlap_target'] < 0.58:
        return False
    if result['start_agree_target'] < 0.45 and result['matched_target'] < 0.70:
        return False
    if result['median_residual_ms'] > 550:
        return False
    if result['score'] < 0.60:
        return False
    if partial:
        if result['overlap_target'] < 0.65 or result['start_agree_target'] < 0.55:
            return False
    else:
        if result['overlap_reference'] < 0.48:
            return False
        if (result['start_agree_reference'] < 0.35 and
                result['matched_reference'] < 0.55):
            return False
    if strict:
        # Other releases can have many more target cues than the reference
        # (different segmentation), so do not require 70% target overlap here.
        if result['overlap_target'] < 0.60 or result['overlap_reference'] < 0.55:
            return False
        if result['start_agree_target'] < 0.55 and result['matched_target'] < 0.80:
            return False
        if result['median_residual_ms'] > 400:
            return False
        if result['score'] < 0.72:
            return False
    return True


def _best_shift_for_peak(reference, ref_starts, ref_merged, ref_merged_starts,
                         ref_duration, target, scale, coarse_shift, partial,
                         partial_ref=False):
    best = None
    coarse_step = FINE_COARSE_STEP_MS
    coarse_radius = FINE_COARSE_RADIUS_MS
    shift = coarse_shift - coarse_radius
    while shift <= coarse_shift + coarse_radius:
        result = _evaluate_shift(
            reference, ref_starts, ref_merged, ref_merged_starts,
            ref_duration, target, scale, shift, partial, partial_ref)
        if result is not None and (best is None or result['score'] > best['score']):
            best = result
        shift += coarse_step
    if best is None:
        return None
    center = best['shift']
    shift = center - FINE_FINE_RADIUS_MS
    while shift <= center + FINE_FINE_RADIUS_MS:
        result = _evaluate_shift(
            reference, ref_starts, ref_merged, ref_merged_starts,
            ref_duration, target, scale, shift, partial, partial_ref)
        if result is not None and result['score'] > best['score']:
            best = result
        shift += FINE_FINE_STEP_MS
    return best


def _sampled_matches(offset, ref_starts, target_starts, tolerance):
    """One-to-one ordered cue-start matches for a constant delay."""
    matches = []
    minimum_index = 0
    size = len(target_starts)
    for ref_index, ref_ms in enumerate(ref_starts):
        expected = ref_ms - offset
        start = bisect.bisect_left(target_starts, expected - tolerance, minimum_index)
        stop = bisect.bisect_right(target_starts, expected + tolerance, start)
        best_index = -1
        best_residual = None
        for index in range(start, stop):
            residual = abs((target_starts[index] + offset) - ref_ms)
            if best_residual is None or residual < best_residual:
                best_residual = residual
                best_index = index
        if best_index >= 0:
            matches.append((ref_index, best_index))
            minimum_index = best_index + 1
            if minimum_index >= size:
                break
    return matches


def _sampled_delay_candidates(reference, target, scale=1.0):
    """Seed delays for a short or sparse reference from cue-start differences."""
    if len(reference) < PARTIAL_REF_MIN_CUES or len(target) < MIN_CUES:
        return []
    ref_starts = sorted(cue['start'] for cue in reference)
    target_starts = sorted(int(round(cue['start'] * scale)) for cue in target)
    max_bin = SAMPLED_MAX_OFFSET_MS // SAMPLED_BIN_MS
    histogram = [0] * (2 * max_bin + 1)
    for ref_ms in ref_starts:
        lo = bisect.bisect_left(target_starts, ref_ms - SAMPLED_MAX_OFFSET_MS)
        hi = bisect.bisect_right(target_starts, ref_ms + SAMPLED_MAX_OFFSET_MS)
        for index in range(lo, hi):
            diff = ref_ms - target_starts[index]
            bucket = int(round(diff / float(SAMPLED_BIN_MS))) + max_bin
            if 0 <= bucket < len(histogram):
                histogram[bucket] += 1

    seeds = []
    for _ in range(SAMPLED_HIST_CANDIDATES):
        best_bin = -1
        best_count = 0
        for index, count in enumerate(histogram):
            if count > best_count:
                best_count = count
                best_bin = index
        if best_bin < 0:
            break
        histogram[best_bin] = 0
        offset = (best_bin - max_bin) * SAMPLED_BIN_MS
        if all(abs(offset - seed) >= SAMPLED_DISTINCT_MS for seed in seeds):
            seeds.append(offset)
    if not seeds:
        return []

    first = ref_starts[0]
    span_plus_one = max(1, ref_starts[-1] - first) + 1
    available_mask = 0
    for ref_ms in ref_starts:
        segment = int((ref_ms - first) * 3 / float(span_plus_one))
        available_mask |= 1 << max(0, min(2, segment))
    available_segments = bin(available_mask).count('1')

    candidates = []
    ref_size = len(ref_starts)
    for seed in seeds:
        initial = _sampled_matches(seed, ref_starts, target_starts, SAMPLED_TOLERANCE_MS)
        if not initial:
            continue
        deltas = sorted(ref_starts[r_idx] - target_starts[t_idx]
                        for r_idx, t_idx in initial)
        refined = deltas[len(deltas) // 2]
        matches = _sampled_matches(refined, ref_starts, target_starts, SAMPLED_TOLERANCE_MS)
        if not matches:
            continue
        time_mask = 0
        index_mask = 0
        for r_idx, _t_idx in matches:
            segment = int((ref_starts[r_idx] - first) * 3 / float(span_plus_one))
            time_mask |= 1 << max(0, min(2, segment))
            index_mask |= 1 << min(2, r_idx * 3 // max(1, ref_size))
        time_segments = bin(time_mask).count('1')
        index_segments = bin(index_mask).count('1')
        if available_segments < SAMPLED_SEGMENTS and time_segments == available_segments:
            segments = index_segments
        else:
            segments = time_segments
        coverage = len(matches) / float(ref_size)
        candidates.append({
            'shift': refined,
            'coverage': coverage,
            'matches': len(matches),
            'segments': segments,
        })

    eligible = [item for item in candidates
                if item['matches'] >= SAMPLED_MIN_MATCHES
                and item['coverage'] >= SAMPLED_MIN_COVERAGE
                and item['segments'] >= SAMPLED_SEGMENTS]
    eligible.sort(key=lambda item: item['coverage'], reverse=True)
    for item in eligible:
        other = 0.0
        for peer in eligible:
            if abs(peer['shift'] - item['shift']) >= SAMPLED_DISTINCT_MS:
                if peer['coverage'] > other:
                    other = peer['coverage']
        item['margin'] = item['coverage'] - other
    eligible = [item for item in eligible if item['margin'] >= SAMPLED_MIN_MARGIN]
    return eligible[:SAMPLED_SEEDS]


# ── durations and retiming (same rules as Angelo_Subtitle_AutoSync v7.0) ──
# Only the start time is moved; every cue keeps its own duration from the
# target. Then lines too short for reading speed are extended and a minimum
# gap is kept between consecutive cues (only the end time changes).
READING_SPEED = 14
MIN_DURATION_MS = 1000
MAX_DURATION_MS = 10000
MIN_GAP_MS = 50
ADJUST_GAP_OFFSET_MS = 41


def adjust_durations(cues):
    """Extend lines that are too short for reading speed and keep a 50 ms gap.

    Returns (extended, trimmed, skipped_overlaps) compared to the input ends.
    """
    before = [cue['end'] for cue in cues]
    for index, sub in enumerate(cues):
        original_dur = sub['end'] - sub['start']
        clean_text = sub['text'].strip().lower()
        chars = 0 if clean_text == '(nothing)' else len(
            re.sub(r'<.*?>|\u266a|\n', '', sub['text']))
        ideal_dur = max(MIN_DURATION_MS, int((chars / float(READING_SPEED)) * 1000))
        if original_dur < ideal_dur:
            new_end = sub['start'] + ideal_dur
            if (index < len(cues) - 1 and cues[index + 1]['start'] > sub['start']
                    and new_end >= cues[index + 1]['start']):
                new_end = cues[index + 1]['start'] - ADJUST_GAP_OFFSET_MS
            sub['end'] = min(new_end, sub['start'] + MAX_DURATION_MS)

    skipped = 0
    for index in range(len(cues) - 1):
        current = cues[index]
        following = cues[index + 1]
        if following['start'] - current['end'] < MIN_GAP_MS:
            new_end = following['start'] - MIN_GAP_MS
            if new_end <= current['start']:
                skipped += 1
                continue
            current['end'] = new_end

    extended = sum(1 for old_end, cue in zip(before, cues) if cue['end'] > old_end)
    trimmed = sum(1 for old_end, cue in zip(before, cues) if cue['end'] < old_end)
    return extended, trimmed, skipped


def retime_cues(target_cues, scale, shift):
    """Move only the start (scale + shift); duration comes from the target."""
    retimed = []
    max_change = 0
    for cue in target_cues:
        original_duration = cue['end'] - cue['start']
        start = int(round(cue['start'] * scale + shift))
        if start < 0:
            start = 0
        end = start + original_duration
        if end <= start:
            end = start + 1
        max_change = max(max_change, abs(start - cue['start']))
        retimed.append({'start': start, 'end': end, 'text': cue.get('text', '')})
    extended, trimmed, skipped = adjust_durations(retimed)
    return retimed, max_change, extended, trimmed, skipped


def retime_cues_variable(target_cues, states, levels):
    """Like retime_cues, but each cue is shifted by the level of its segment."""
    retimed = []
    max_change = 0
    for index, cue in enumerate(target_cues):
        original_duration = cue['end'] - cue['start']
        lag = levels[states[index]]
        start = int(round(cue['start'] + lag))
        if start < 0:
            start = 0
        end = start + original_duration
        if end <= start:
            end = start + 1
        max_change = max(max_change, abs(start - cue['start']))
        retimed.append({'start': start, 'end': end, 'text': cue.get('text', '')})
    extended, trimmed, skipped = adjust_durations(retimed)
    return retimed, max_change, extended, trimmed, skipped


# ── variable shift sync (subtitle made for another cut of the film) ──
# 20 ms frame signals of the reference: dialogue coverage and line starts.
AUDIO_FRAME_MS = 20
AUDIO_START_HALF_MS = 80.0

VAR_FRAME_MS = 20
VAR_WINDOW_MS = 120000
VAR_STEP_MS = 30000
VAR_MAX_SHIFT_MS = 150000
VAR_MIN_WINDOW_CUES = 15
VAR_PROM_EXCLUSION_MS = 2500
VAR_LEVEL_TOL_MS = 500
VAR_MIN_CUES = 40
VAR_MIN_SEGMENTS = 2
VAR_MIN_RANGE_MS = 1500
VAR_SRT_OBS_JUMP_PEN = 0.03
VAR_SRT_CUE_JUMP_PEN = 2.0
VAR_SRT_MIN_SCORE = 0.74
VAR_SRT_MIN_OVERLAP_TARGET = 0.68
VAR_SRT_MIN_OVERLAP_REFERENCE = 0.62
VAR_SRT_MAX_RESIDUAL_MS = 350
VAR_SRT_MIN_GAIN_PER_CUE = 0.05
VAR_SRT_MIN_GAIN_ABS = 15.0
VAR_TRIGGER_SCORE = 0.90  # script v7.0 uses 0.78; a cut where one step holds 70-85% scores 0.85-0.92
VAR_TRIGGER_RESIDUAL_MS = 350.0
VAR_IMPROVE_MARGIN = 0.04
VAR_COARSE_LAG_STEP = 10  # 200 ms scan, then 20 ms refinement around the peak


def _audio_add_span(box, a, b, n):
    if b <= a or a >= n:
        return
    if a < 0.0:
        a = 0.0
    if b > n:
        b = float(n)
        if b <= a:
            return
    ia = int(a)
    ib = int(b)
    if ia >= n:
        return
    if ia == ib:
        box[ia] += b - a
        return
    box[ia] += ia + 1 - a
    stop = ib if ib < n else n
    for k in range(ia + 1, stop):
        box[k] += 1.0
    if ib < n:
        box[ib] += b - ib


def _audio_render_spans(spans, n):
    out = [0.0] * n
    for a, b in spans:
        _audio_add_span(out, a, b, n)
    for k in range(n):
        if out[k] > 1.0:
            out[k] = 1.0
    return out


def render_audio_coverage(cues_ms, scale):
    """Fractional subtitle coverage per 20 ms frame on the subtitle timeline."""
    spans = []
    last = 0.0
    for s, e in cues_ms:
        a = s * scale / AUDIO_FRAME_MS
        b = e * scale / AUDIO_FRAME_MS
        if b > a:
            spans.append((a, b))
            if b > last:
                last = b
    if not spans:
        return []
    return _audio_render_spans(spans, int(math.ceil(last)) + 1)


def render_audio_starts(cues_ms, scale, half_ms=AUDIO_START_HALF_MS):
    """Short boxes around every line start (subtitle timeline, scaled)."""
    half = half_ms / AUDIO_FRAME_MS
    spans = []
    last = 0.0
    for s, e in cues_ms:
        center = s * scale / AUDIO_FRAME_MS
        a = center - half
        b = center + half
        if b <= 0.0:
            continue
        spans.append((a, b))
        if b > last:
            last = b
    if not spans:
        return []
    return _audio_render_spans(spans, int(math.ceil(last)) + 1)


def _audio_bits(values, threshold=0.5):
    arr = bytearray((len(values) + 7) // 8)
    for k, v in enumerate(values):
        if v >= threshold:
            arr[k >> 3] |= 1 << (k & 7)
    return int.from_bytes(bytes(arr), 'little')


def _cosine_lags(sub_bits, ref_bits, max_lag, step=1, center=None, radius=0):
    """Cosine overlap of two frame bit signals for a range of lags."""
    sub_count = _bit_count(sub_bits)
    ref_count = _bit_count(ref_bits)
    if not sub_count or not ref_count:
        return None
    norm = math.sqrt(float(sub_count) * float(ref_count))
    if center is None:
        lags = range(-max_lag, max_lag + 1, step)
    else:
        lags = range(center - radius, center + radius + 1)
    out = []
    for lag in lags:
        if lag >= 0:
            overlap = _bit_count((ref_bits >> lag) & sub_bits)
        else:
            overlap = _bit_count((sub_bits >> (-lag)) & ref_bits)
        out.append((lag, overlap / norm))
    return out


def _var_best_lag(sub_bits, ref_bits, max_lag, exclusion_frames, coarse_step):
    """Coarse-to-fine cosine peak: (lag_frames, score, prominence) or None."""
    coarse = _cosine_lags(sub_bits, ref_bits, max_lag, step=coarse_step)
    if not coarse:
        return None
    best_lag, best_score = coarse[0]
    for lag, value in coarse:
        if value > best_score:
            best_lag, best_score = lag, value
    fine = _cosine_lags(sub_bits, ref_bits, max_lag, center=best_lag, radius=coarse_step)
    peak_lag, peak_score = best_lag, best_score
    if fine:
        for lag, value in fine:
            if value > peak_score:
                peak_lag, peak_score = lag, value
    runner = 0.0
    for lag, value in coarse:
        if abs(lag - peak_lag) > exclusion_frames and value > runner:
            runner = value
    return peak_lag, peak_score, peak_score - runner


def _var_prefix_bits(values, threshold):
    """Cumulative count of frames with value >= threshold (array of len+1)."""
    pref = array.array('I', [0]) * (len(values) + 1)
    count = 0
    for index, value in enumerate(values):
        if value >= threshold:
            count += 1
        pref[index + 1] = count
    return pref


def _var_prefix_floats(values):
    pref = array.array('d', [0.0]) * (len(values) + 1)
    running = 0.0
    for index, value in enumerate(values):
        running += value
        pref[index + 1] = running
    return pref


def _var_range_sum(pref, a, b, n):
    if a < 0:
        a = 0
    if a >= n:
        return 0
    if b > n:
        b = n
    if b <= a:
        return 0
    return pref[b] - pref[a]


def _var_collect_observations(cues_ms, ref_a_bits, ref_b_bits,
                              window_ms=VAR_WINDOW_MS, step_ms=VAR_STEP_MS,
                              max_shift_ms=VAR_MAX_SHIFT_MS,
                              min_cues=VAR_MIN_WINDOW_CUES):
    """Best local shift for every sliding 2-minute window of the subtitle."""
    max_lag = int(max_shift_ms // VAR_FRAME_MS)
    excl = int(VAR_PROM_EXCLUSION_MS // VAR_FRAME_MS)
    coarse_step = max(1, int(VAR_COARSE_LAG_STEP))
    if not cues_ms:
        return []
    tmax = max(e for _s, e in cues_ms)
    observations = []
    w0 = 0
    while w0 < tmax:
        sub = [(s - w0, e - w0) for s, e in cues_ms if s >= w0 and s < w0 + window_ms]
        if len(sub) >= min_cues:
            cov_f = render_audio_coverage(sub, 1.0)
            starts_f = render_audio_starts(sub, 1.0)
            cov_bits = _audio_bits(cov_f, 0.5)
            start_bits = _audio_bits(starts_f, 0.5)
            p0 = w0 // VAR_FRAME_MS
            width = max(len(cov_f), len(starts_f), 1) + 2 * max_lag + 32
            mask = (1 << width) - 1
            a_bits = (ref_a_bits >> p0) & mask
            b_bits = (ref_b_bits >> p0) & mask
            if a_bits and b_bits and cov_bits and start_bits:
                peak_a = _var_best_lag(cov_bits, a_bits, max_lag, excl, coarse_step)
                peak_b = _var_best_lag(start_bits, b_bits, max_lag, excl, coarse_step)
                if peak_a is not None and peak_b is not None:
                    observations.append({
                        't': w0 + window_ms // 2,
                        'a_lag': peak_a[0] * VAR_FRAME_MS,
                        'a_score': peak_a[1], 'a_prom': peak_a[2],
                        'b_lag': peak_b[0] * VAR_FRAME_MS,
                        'b_score': peak_b[1], 'b_prom': peak_b[2],
                    })
        w0 += step_ms
    return observations


def _var_cluster_levels(observations, keys, tol=VAR_LEVEL_TOL_MS):
    """Group observed lags within +-tol into candidate shift levels."""
    points = []
    for obs in observations:
        for key in keys:
            weight = obs[key + '_prom']
            if weight > 0.0:
                points.append((obs[key + '_lag'], weight))
    points.sort()
    clusters = []
    current = []
    for lag, weight in points:
        if current and lag - current[-1][0] > tol:
            clusters.append(current)
            current = []
        current.append((lag, weight))
    if current:
        clusters.append(current)
    levels = []
    for cluster in clusters:
        total = sum(w for _lag, w in cluster) or 1e-9
        center = sum(lag * w for lag, w in cluster) / total
        item = {'center': center, 'weight': total}
        if levels and item['center'] - levels[-1]['center'] <= tol:
            prev = levels[-1]
            weight = prev['weight'] + item['weight']
            prev['center'] = (prev['center'] * prev['weight'] + item['center'] * item['weight']) / weight
            prev['weight'] = weight
        else:
            levels.append(item)
    return levels


def _var_obs_chain(observations, keys, jump_pen, direction, tol=VAR_LEVEL_TOL_MS):
    """DP over window observations: monotone piecewise constant shift chain.

    direction=+1 allows the shift to grow over the film (scenes added in the
    reference), direction=-1 allows it to shrink (scenes removed).
    """
    levels = _var_cluster_levels(observations, keys, tol)
    if direction < 0:
        levels = levels[::-1]
    count = len(levels)
    if count == 0 or not observations:
        return levels, [], 0.0

    def reward(obs, k):
        value = 0.0
        center = levels[k]['center']
        for key in keys:
            if abs(obs[key + '_lag'] - center) <= tol:
                value += obs[key + '_prom']
        return value

    n = len(observations)
    neg = -1e18
    dp = [[neg] * count for _ in range(n)]
    back = [[-1] * count for _ in range(n)]
    for k in range(count):
        dp[0][k] = reward(observations[0], k)
    for i in range(1, n):
        pref = [neg] * count
        pref_k = [0] * count
        best = neg
        best_k = 0
        for k in range(count):
            if dp[i - 1][k] > best:
                best = dp[i - 1][k]
                best_k = k
            pref[k] = best
            pref_k[k] = best_k
        for k in range(count):
            stay = dp[i - 1][k]
            jump = (pref[k - 1] - jump_pen) if k > 0 else neg
            if stay >= jump:
                dp[i][k] = stay + reward(observations[i], k)
                back[i][k] = k
            else:
                dp[i][k] = jump + reward(observations[i], k)
                back[i][k] = pref_k[k - 1]
    last = max(range(count), key=lambda k: dp[n - 1][k])
    score = dp[n - 1][last]
    states = [0] * n
    k = last
    for i in range(n - 1, -1, -1):
        states[i] = k
        k = back[i][k]
    chain = []
    prev = None
    for obs, k in zip(observations, states):
        if k != prev:
            chain.append(levels[k]['center'])
            prev = k
    return levels, chain, score


def _abort_now(abort_fn):
    """True when the caller asked to stop (live sync: playback ended).

    The live worker passes a "still playing" check so a long alignment gives
    up right after stop: the worker then exits and closes the VFS side reader,
    which lets the stream close (and the usenet engine threads end) at once
    instead of minutes later.
    """
    if abort_fn is None:
        return False
    try:
        return bool(abort_fn())
    except Exception:
        return False


def _aborted_result(fallback):
    fallback['status'] = 'aborted'
    fallback['reason'] = 'aborted'
    return fallback


def _var_cue_dp(cues_ms, levels, reward_fn, jump_pen, abort_fn=None):
    """Assign a shift level to every cue (monotone over cue index)."""
    count = len(levels)
    n = len(cues_ms)
    neg = -1e18
    rewards = []
    for i in range(n):
        if abort_fn is not None and (i & 63) == 0 and _abort_now(abort_fn):
            return None, 0.0
        rewards.append([reward_fn(cues_ms[i], level) for level in levels])
    dp = [[neg] * count for _ in range(n)]
    back = [[-1] * count for _ in range(n)]
    for k in range(count):
        dp[0][k] = rewards[0][k]
    for i in range(1, n):
        if abort_fn is not None and (i & 31) == 0 and _abort_now(abort_fn):
            return None, 0.0
        pref = [neg] * count
        pref_k = [0] * count
        best = neg
        best_k = 0
        for k in range(count):
            if dp[i - 1][k] > best:
                best = dp[i - 1][k]
                best_k = k
            pref[k] = best
            pref_k[k] = best_k
        for k in range(count):
            stay = dp[i - 1][k]
            jump = (pref[k - 1] - jump_pen) if k > 0 else neg
            if stay >= jump:
                dp[i][k] = stay + rewards[i][k]
                back[i][k] = k
            else:
                dp[i][k] = jump + rewards[i][k]
                back[i][k] = pref_k[k - 1]
    last = max(range(count), key=lambda k: dp[n - 1][k])
    states = [0] * n
    k = last
    for i in range(n - 1, -1, -1):
        states[i] = k
        k = back[i][k]
    return states, dp[n - 1][last]


def _var_segments(states, levels, cues_ms):
    segments = []
    prev = None
    for index, k in enumerate(states):
        if k != prev:
            segments.append({'index': index, 'time_ms': cues_ms[index][0], 'lag_ms': levels[k]})
            prev = k
    return segments


def _var_quality(mapped, ref_cues):
    """Same kind of cue-level quality numbers as the classic sync."""
    ref_starts = [s for s, _e in ref_cues]
    ref_merged = _merge_intervals(ref_cues)
    ref_merged_starts = [interval[0] for interval in ref_merged]
    ref_duration = _total_duration(ref_merged)
    target_merged = _merge_intervals(mapped)
    target_merged_starts = [interval[0] for interval in target_merged]
    target_duration = _total_duration(target_merged)
    if ref_duration <= 0 or target_duration <= 0:
        return None
    overlap = _overlap_ms(target_merged, ref_merged)
    overlap_target = overlap / float(target_duration)
    overlap_reference = overlap / float(ref_duration)
    mapped_starts = [s for s, _e in mapped]
    residuals = []
    for start in mapped_starts:
        residual = _nearest_residual(start, ref_starts)
        if residual is not None and residual <= START_TOLERANCE_MS:
            residuals.append(residual)
    start_agree_target = len(residuals) / float(len(mapped))
    residuals.sort()
    if residuals:
        median_residual = residuals[len(residuals) // 2]
    else:
        median_residual = 9999.0
    matched_target = sum(
        1 for s, e in mapped
        if _overlaps_any(s - MATCH_EXPAND_MS, e + MATCH_EXPAND_MS, ref_merged, ref_merged_starts)
    ) / float(len(mapped))
    matched_reference = sum(
        1 for s, e in ref_cues
        if _overlaps_any(s - MATCH_EXPAND_MS, e + MATCH_EXPAND_MS, target_merged, target_merged_starts)
    ) / float(len(ref_cues))
    score = (0.40 * overlap_target + 0.25 * overlap_reference +
             0.25 * start_agree_target + 0.10 * matched_reference)
    return {
        'score': score, 'overlap_target': overlap_target, 'overlap_reference': overlap_reference,
        'start_agree_target': start_agree_target, 'matched_target': matched_target,
        'matched_reference': matched_reference, 'median_residual_ms': median_residual,
    }


def find_variable_sync_srt(target_cues, ref_cues, abort_fn=None):
    """Piecewise-constant shift mapping target cues onto a full SRT reference.

    Returns a dict with status 'ok' only when the variable mapping is clearly
    good and clearly better than any single constant shift.
    """
    result = {
        'status': 'invalid', 'scale': 1.0, 'levels': [], 'states': [], 'segments': [],
        'cues': len(target_cues), 'reference_cues': len(ref_cues), 'reason': '',
        'score': 0.0, 'overlap_target': 0.0, 'overlap_reference': 0.0,
        'median_residual_ms': 9999.0, 'direction': 1, 'shift_min_ms': 0.0,
        'shift_max_ms': 0.0, 'gain': 0.0, 'observations': 0,
    }
    if len(target_cues) < VAR_MIN_CUES or len(ref_cues) < VAR_MIN_CUES:
        result['reason'] = 'too few cues for variable sync'
        return result
    if _abort_now(abort_fn):
        result['reason'] = 'aborted'
        return result
    ref_cov = render_audio_coverage(ref_cues, 1.0)
    ref_starts = render_audio_starts(ref_cues, 1.0)
    if not ref_cov or not ref_starts:
        result['reason'] = 'reference too short for variable sync'
        return result
    n_cov = len(ref_cov)
    n_starts = len(ref_starts)
    pref_cov = _var_prefix_bits(ref_cov, 0.5)
    pref_starts = _var_prefix_bits(ref_starts, 0.5)

    def reward(cue, lag):
        s, e = cue
        a = int(math.floor((s + lag) / float(VAR_FRAME_MS)))
        b = int(math.ceil((e + lag) / float(VAR_FRAME_MS)))
        if a < 0:
            a = 0
        if b > n_cov:
            b = n_cov
        if b <= a:
            return -1.0
        coverage = (pref_cov[b] - pref_cov[a]) / float(b - a)
        half = int(AUDIO_START_HALF_MS) // VAR_FRAME_MS
        hit = 1.0 if _var_range_sum(pref_starts, a - half - 1, a + half + 2, n_starts) > 0 else 0.0
        return coverage + 0.35 * hit

    observations = _var_collect_observations(
        target_cues, _audio_bits(ref_cov, 0.5), _audio_bits(ref_starts, 0.5))
    result['observations'] = len(observations)
    if len(observations) < 6:
        result['reason'] = 'too few windows for variable sync'
        return result
    if _abort_now(abort_fn):
        result['reason'] = 'aborted'
        return result

    best = None
    for direction in (1, -1):
        if _abort_now(abort_fn):
            result['reason'] = 'aborted'
            return result
        levels_all, chain, _obs_score = _var_obs_chain(
            observations, ('a', 'b'), VAR_SRT_OBS_JUMP_PEN, direction)
        levels = []
        for center in chain:
            if not levels or abs(center - levels[-1]) > VAR_LEVEL_TOL_MS:
                levels.append(center)
        if not levels:
            continue
        states, total = _var_cue_dp(target_cues, levels, reward, VAR_SRT_CUE_JUMP_PEN,
                                    abort_fn=abort_fn)
        if states is None:
            result['reason'] = 'aborted'
            return result
        if best is None or total > best['total']:
            best = {'direction': direction, 'levels': levels, 'states': states,
                    'total': total, 'levels_all': levels_all}
    if best is None:
        result['reason'] = 'could not compute variable shift'
        return result

    levels = best['levels']
    states = best['states']
    used = sorted(set(levels[k] for k in states))
    if len(used) < VAR_MIN_SEGMENTS or used[-1] - used[0] < VAR_MIN_RANGE_MS:
        result['reason'] = 'shift looks constant'
        return result

    all_levels = sorted(set(
        [int(round(item['center'])) for item in best['levels_all']] + [int(round(l)) for l in levels]))
    best_constant = max(sum(reward(cue, lag) for cue in target_cues) for lag in all_levels)
    gain = best['total'] - best_constant
    mapped = [(max(0, s + levels[k]), e + levels[k])
              for (s, e), k in zip(target_cues, states)]
    quality = _var_quality(mapped, ref_cues)
    result.update({
        'direction': best['direction'], 'levels': levels, 'states': states,
        'segments': _var_segments(states, levels, target_cues),
        'shift_min_ms': int(round(used[0])), 'shift_max_ms': int(round(used[-1])),
        'gain': gain,
    })
    if quality is not None:
        result.update(quality)
    if gain < max(VAR_SRT_MIN_GAIN_ABS, VAR_SRT_MIN_GAIN_PER_CUE * len(target_cues)):
        result['reason'] = 'variable shift does not improve clearly'
        return result
    if (quality is None or quality['score'] < VAR_SRT_MIN_SCORE or
            quality['overlap_target'] < VAR_SRT_MIN_OVERLAP_TARGET or
            quality['overlap_reference'] < VAR_SRT_MIN_OVERLAP_REFERENCE or
            quality['median_residual_ms'] > VAR_SRT_MAX_RESIDUAL_MS):
        result['reason'] = 'weak match with variable shift'
        return result
    result['status'] = 'ok'
    return result


def _variable_details(target_srt, target, reference, tolerance_ms, min_score=None,
                      abort_fn=None):
    """Build a sync result dict from find_variable_sync_srt, or None if not clearly better."""
    if len(target) < VAR_MIN_CUES or len(reference) < VAR_MIN_CUES:
        return None
    try:
        var = find_variable_sync_srt(
            [(cue['start'], cue['end']) for cue in target],
            [(cue['start'], cue['end']) for cue in reference],
            abort_fn=abort_fn)
    except Exception:
        return None
    if not var or var.get('status') != 'ok':
        return None
    if min_score is not None and float(var.get('score', 0.0)) < min_score:
        return None
    retimed, max_change, extended, trimmed, skipped = retime_cues_variable(
        target, var['states'], var['levels'])
    details = {
        'status': 'synced',
        'srt': format_srt(retimed),
        'scale': 1.0,
        'shift_ms': 0.0,
        'offset_ms': 0,
        'max_change_ms': max_change,
        'score': var.get('score', 0.0),
        'margin': 0.0,
        'variable': True,
        'segments': var.get('segments') or [],
        'shift_min_ms': var.get('shift_min_ms', 0.0),
        'shift_max_ms': var.get('shift_max_ms', 0.0),
        'direction': var.get('direction', 1),
        'partial_reference': False,
        'reference_cues': len(reference),
        'scored_target_count': len(target),
        'overlap_target': var.get('overlap_target', 0.0),
        'overlap_reference': var.get('overlap_reference', 0.0),
        'start_agree_target': var.get('start_agree_target', 0.0),
        'start_agree_reference': 0.0,
        'matched_target': var.get('matched_target', 0.0),
        'matched_reference': var.get('matched_reference', 0.0),
        'median_residual_ms': var.get('median_residual_ms', 9999.0),
        'cues': len(target),
        'duration_extended': extended,
        'duration_trimmed': trimmed,
        'duration_skipped': skipped,
        'reason': '',
    }
    if max_change == 0 or (tolerance_ms > 0 and max_change <= tolerance_ms):
        details['status'] = 'not_needed'
        details['srt'] = target_srt
        details['reason'] = 'correction within tolerance'
    return details


def sync_srt(target_srt, reference_srt, tolerance_ms=300, strict=False, abort_fn=None):
    """Align target_srt to reference_srt.

    The reference can be the whole film or only a segment (live sync).
    abort_fn: optional zero-arg callable; when it returns True the alignment
    stops at the next check and returns status 'aborted' (live sync uses it to
    let go at once when playback stops).

    Returns a dict with:
      status: 'synced' | 'not_needed' | 'no_fit' | 'invalid' | 'aborted'
      srt: the original text, or the retimed text when status == 'synced'
      scale, shift_ms, max_change_ms, score, coverage...
    """
    target = parse_srt(target_srt)
    reference = parse_srt(reference_srt)
    fallback = {
        'status': 'invalid',
        'srt': target_srt,
        'scale': 1.0,
        'shift_ms': 0.0,
        'offset_ms': 0,
        'max_change_ms': 0,
        'score': 0.0,
        'margin': 0.0,
        'overlap_target': 0.0,
        'overlap_reference': 0.0,
        'start_agree_target': 0.0,
        'start_agree_reference': 0.0,
        'matched_target': 0.0,
        'matched_reference': 0.0,
        'median_residual_ms': 9999.0,
        'scored_target_count': 0,
        'cues': len(target),
        'reference_cues': len(reference),
        'partial_reference': False,
        'best_score': 0.0,
        'best_shift_ms': 0.0,
        'reason': '',
    }
    if len(target) < MIN_CUES or len(reference) < MIN_CUES:
        fallback['reason'] = 'too few cues'
        return fallback
    fallback['status'] = 'no_fit'
    if _abort_now(abort_fn):
        return _aborted_result(fallback)

    try:
        tolerance_ms = int(tolerance_ms)
    except Exception:
        tolerance_ms = 300
    if tolerance_ms < 0:
        tolerance_ms = 0

    reference = [cue for cue in reference if cue['end'] > cue['start']]
    target = [cue for cue in target if cue['end'] > cue['start']]
    if len(target) < MIN_CUES or len(reference) < MIN_CUES:
        fallback['reason'] = 'too few cues'
        return fallback

    ref_starts = [cue['start'] for cue in reference]
    ref_merged = _merge_intervals((cue['start'], cue['end']) for cue in reference)
    ref_merged_starts = [interval[0] for interval in ref_merged]
    ref_duration = _total_duration(ref_merged)
    ref_span = reference[-1]['end'] - reference[0]['start']
    target_span = max(1, target[-1]['end'] - target[0]['start'])
    partial = target_span < 0.75 * max(1, ref_span)
    partial_ref = ref_span < 0.75 * max(1, target_span)
    fallback['partial_reference'] = partial_ref
    fallback['reference_cues'] = len(reference)
    if partial_ref and (len(reference) < PARTIAL_REF_MIN_CUES or
                        ref_span < PARTIAL_REF_MIN_SPAN_MS):
        fallback['reason'] = 'reference segment too short'
        return fallback

    ref_origin_ms = 0
    ref_activity_cues = reference
    if partial_ref:
        # Index the window from its own first cue so the film timeline before
        # the window does not count as target activity in the coarse score.
        ref_origin_ms = int(reference[0]['start'])
        ref_activity_cues = [
            {'start': cue['start'] - ref_origin_ms, 'end': cue['end'] - ref_origin_ms}
            for cue in reference
        ]
    ref_activity, _ = _build_activity(ref_activity_cues, 1.0, COARSE_BIN_MS)
    ref_len = len(ref_activity)
    prefix = [0] * (ref_len + 1)
    running = 0
    for index, value in enumerate(ref_activity):
        running += value
        prefix[index + 1] = running
    ref_active_total = running

    scales = [1.0]
    allow_scales = (not partial and not partial_ref) or (
        partial_ref and ref_span >= target_span * PARTIAL_REF_SCALE_SPAN_RATIO)
    if allow_scales:
        # For a full reference the span ratio points at the frame-rate ratio.
        # For a partial reference the span ratio says nothing about the speed,
        # so try the standard ratios closest to 1.0.
        extras = [scale for scale in CANDIDATE_SCALES[1:]]
        if partial_ref:
            extras.sort(key=lambda scale: abs(math.log(scale)))
            scales.extend(extras[:4])
        else:
            span_ratio = ref_span / float(target_span)
            extras.sort(key=lambda scale: abs(math.log(scale / span_ratio)))
            scales.extend(extras[:EXTRA_SCALES])

    candidates = []
    scored_by_shift = {}
    for scale in scales:
        if _abort_now(abort_fn):
            return _aborted_result(fallback)
        _activity, target_bins = _build_activity(target, scale, COARSE_BIN_MS)
        if not target_bins:
            continue
        ref_end = reference[-1]['end']
        if partial or partial_ref:
            min_lag_ms = -MAX_OFFSET_MS
            max_lag_ms = MAX_OFFSET_MS
        else:
            min_lag_ms = -MAX_OFFSET_MS
            max_lag_ms = MAX_OFFSET_MS
        peaks = _coarse_candidates(
            ref_activity, prefix, ref_len, target_bins,
            int(min_lag_ms // COARSE_BIN_MS) - 1,
            int(max_lag_ms // COARSE_BIN_MS) + 1,
            partial_ref=partial_ref,
            ref_origin_bins=ref_origin_ms // COARSE_BIN_MS)
        seed_shifts = [lag * COARSE_BIN_MS for lag, _score in peaks]
        sparse_reference = (len(reference) <= 150 or
                            ref_active_total * 10 < ref_len * 4)
        if partial_ref and (sparse_reference or not seed_shifts):
            for info in _sampled_delay_candidates(reference, target, scale):
                shift = info['shift']
                if all(abs(shift - existing) >= 1000 for existing in seed_shifts):
                    seed_shifts.append(shift)
        if not seed_shifts:
            continue
        scale_best = None
        for seed_shift in seed_shifts:
            if _abort_now(abort_fn):
                return _aborted_result(fallback)
            result = _best_shift_for_peak(
                reference, ref_starts, ref_merged, ref_merged_starts,
                ref_duration, target, scale, seed_shift, partial, partial_ref)
            if result is None:
                continue
            key = int(round(result['shift'] / 500.0))
            previous = scored_by_shift.get(key)
            if previous is None or result['score'] > previous[1]['score']:
                scored_by_shift[key] = (scale, result)
            if scale_best is None or result['score'] > scale_best['score']:
                scale_best = result
            # A strong, tight match on the first peaks needs no other seeds
            # (full references only: partial ones still need the margin check).
            if (not partial_ref and result['score'] >= 0.78 and
                    result['median_residual_ms'] <= 150 and
                    _is_confident(result, target, reference, partial, partial_ref, strict)):
                break
        if scale_best is None or not _is_confident(
                scale_best, target, reference, partial, partial_ref, strict):
            continue
        rank = scale_best['score'] - (0.0 if scale == 1.0 else 0.005)
        candidates.append((rank, scale_best))
        if not partial_ref and (scale_best['score'] >= 0.85 or
                                (scale == 1.0 and scale_best['score'] >= 0.78 and
                                 scale_best['median_residual_ms'] <= 250)):
            break

    if not candidates:
        if scored_by_shift:
            # Keep the best rejected attempt for the log (no_fit diagnostics).
            best_any = max(scored_by_shift.values(), key=lambda item: item[1]['score'])[1]
            fallback['best_score'] = best_any['score']
            fallback['best_shift_ms'] = best_any['shift']
            fallback['best_overlap_target'] = best_any['overlap_target']
            fallback['best_overlap_reference'] = best_any['overlap_reference']
            fallback['best_start_agree_target'] = best_any['start_agree_target']
            fallback['best_matched_target'] = best_any['matched_target']
            fallback['best_median_residual_ms'] = best_any['median_residual_ms']
            fallback['best_reference_cues'] = len(reference)
        # A full reference that no single shift can match may still match with a
        # piecewise-constant shift (subtitle made for another cut of the film).
        if not partial_ref:
            variable = _variable_details(target_srt, target, reference, tolerance_ms,
                                         abort_fn=abort_fn)
            if _abort_now(abort_fn):
                return _aborted_result(fallback)
            if variable is not None:
                return variable
        return fallback
    candidates.sort(key=lambda item: item[0], reverse=True)
    best = candidates[0][1]
    margin = 1.0
    if partial_ref:
        other_scores = []
        for other_scale, other in scored_by_shift.values():
            if (abs(other['shift'] - best['shift']) > SAMPLED_DISTINCT_MS or
                    abs(other_scale - best['scale']) > 1e-6):
                other_scores.append(other['score'])
        margin = best['score'] - (max(other_scores) if other_scores else 0.0)
        if margin < PARTIAL_REF_MIN_MARGIN:
            fallback['reason'] = 'ambiguous partial reference'
            return fallback
    scale = best['scale']
    shift = best['shift']

    # Move only the start time; every cue keeps its own duration from the
    # target. Short lines are then extended to reading speed and a 50 ms gap
    # is kept between cues (only the end time changes).
    retimed, max_change, extended, trimmed, skipped = retime_cues(target, scale, shift)

    # Keep the source order and text exactly as parsed.
    details = {
        'status': 'synced',
        'srt': format_srt(retimed),
        'scale': scale,
        'shift_ms': shift,
        'offset_ms': int(round(shift)),
        'max_change_ms': max_change,
        'score': best['score'],
        'margin': margin,
        'partial_reference': partial_ref,
        'reference_cues': len(reference),
        'scored_target_count': best.get('scored_target_count', len(target)),
        'overlap_target': best['overlap_target'],
        'overlap_reference': best['overlap_reference'],
        'start_agree_target': best['start_agree_target'],
        'start_agree_reference': best['start_agree_reference'],
        'matched_target': best['matched_target'],
        'matched_reference': best['matched_reference'],
        'median_residual_ms': best['median_residual_ms'],
        'cues': len(target),
        'duration_extended': extended,
        'duration_trimmed': trimmed,
        'duration_skipped': skipped,
        'reason': '',
    }
    if max_change == 0 or (tolerance_ms > 0 and max_change <= tolerance_ms):
        # Already in sync within tolerance: the variable pass would only burn
        # CPU (seconds on a Mi Box) to change nothing.
        details['status'] = 'not_needed'
        details['srt'] = target_srt
        details['reason'] = 'correction within tolerance'
        return details
    # A single shift that barely passes the thresholds can be a compromise
    # between several steps (another cut of the film). For a full reference
    # with scale 1.0, try the variable mapping and keep it only if it is
    # clearly better than the constant fit.
    if (not partial_ref and abs(scale - 1.0) < 1e-6 and
            (best['score'] < VAR_TRIGGER_SCORE or
             best['median_residual_ms'] > VAR_TRIGGER_RESIDUAL_MS)):
        variable = _variable_details(
            target_srt, target, reference, tolerance_ms,
            min_score=float(best['score']) + VAR_IMPROVE_MARGIN,
            abort_fn=abort_fn)
        if _abort_now(abort_fn):
            return _aborted_result(fallback)
        if variable is not None:
            return variable
    return details


__all__ = ['parse_srt', 'format_srt', 'sync_srt', 'decode_subtitle_bytes',
           'find_variable_sync_srt', 'CANDIDATE_SCALES']
