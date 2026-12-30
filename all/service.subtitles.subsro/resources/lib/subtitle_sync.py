# -*- coding: utf-8 -*-
"""Auto Sync: align a downloaded subtitle to the subtitle embedded in the video.

Only timestamps are compared. The text is never translated or modified; only
the start/end times are rewritten when a confident match is found.

The aligner searches a constant delay first (scale 1.0). If that is not a
confident match, it also tries the common frame-rate ratios (23.976 / 24 / 25).
A coarse activity correlation finds candidate delays; a cue-level interval and
start-time check refines and validates the best ones. If the match is not
confident, the original SRT is returned unchanged.
"""

import bisect
import math
import re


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
        text = text.decode('utf-8-sig', errors='replace')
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
                       min_lag_bins, max_lag_bins, partial_ref=False):
    """Find up to COARSE_PEAKS candidate delays by activity correlation."""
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
        lo_index = bisect.bisect_left(target_bins, -lag)
        hi_index = bisect.bisect_right(target_bins, ref_len - 1 - lag)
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
            index = target_bins[position] + lag
            overlap += ref_bins[index]
        if overlap <= 0:
            continue
        first_ref = target_bins[lo_index] + lag
        last_ref = target_bins[hi_index - 1] + lag + 1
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
    for start in target_starts:
        residual = _nearest_residual(start, ref_starts)
        if residual is not None and residual <= START_TOLERANCE_MS:
            matched_starts += 1
            residuals.append(residual)
    matched_ref_starts = 0
    for ref_start in ref_starts:
        residual = _nearest_residual(ref_start, all_mapped_starts)
        if residual is not None and residual <= START_TOLERANCE_MS:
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


def sync_srt(target_srt, reference_srt, tolerance_ms=300, strict=False):
    """Align target_srt to reference_srt.

    The reference can be the whole film or only a segment (live sync).

    Returns a dict with:
      status: 'synced' | 'not_needed' | 'no_fit' | 'invalid'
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
        'reason': '',
    }
    if len(target) < MIN_CUES or len(reference) < MIN_CUES:
        fallback['reason'] = 'too few cues'
        return fallback
    fallback['status'] = 'no_fit'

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

    ref_activity, _ = _build_activity(reference, 1.0, COARSE_BIN_MS)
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
            partial_ref=partial_ref)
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
        if scale_best is None or not _is_confident(
                scale_best, target, reference, partial, partial_ref, strict):
            continue
        rank = scale_best['score'] - (0.0 if scale == 1.0 else 0.005)
        candidates.append((rank, scale_best))
        if scale_best['score'] >= 0.85 and not partial_ref:
            break

    if not candidates:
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

    retimed = []
    max_change = 0
    for cue in target:
        start = int(round(cue['start'] * scale + shift))
        end = int(round(cue['end'] * scale + shift))
        if start < 0:
            start = 0
        if end <= start:
            end = start + 1
        max_change = max(max_change, abs(start - cue['start']), abs(end - cue['end']))
        retimed.append({'start': start, 'end': end, 'text': cue.get('text', '')})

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
        'reason': '',
    }
    if max_change == 0 or (tolerance_ms > 0 and max_change <= tolerance_ms):
        details['status'] = 'not_needed'
        details['srt'] = target_srt
        details['reason'] = 'correction within tolerance'
    return details


__all__ = ['parse_srt', 'format_srt', 'sync_srt', 'CANDIDATE_SCALES']
