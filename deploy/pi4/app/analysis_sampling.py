"""Compact sampled-video metadata without keeping empty sample timestamps."""
import copy
import math


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) and value >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _count(value):
    value = _number(value)
    return int(value) if value is not None and value.is_integer() else 0


def compact_video_analysis(payload):
    """Return fresh metadata with positive frame records and aggregate timing.

    Successful sampling/completion is independent of whether an object was found.
    The display tolerance is captured before empty samples are removed, so sparse
    positive results cannot cause boxes to remain visible across empty moments.
    """
    result = copy.deepcopy(payload)
    if (not isinstance(result, dict) or not isinstance(result.get('frames'), list)
            or result.get('mediaKind') not in (None, '', 'video', 'videos')):
        return result
    frames = [frame for frame in result['frames'] if isinstance(frame, dict)]
    sampling = result.get('sampling')
    sampling = dict(sampling) if isinstance(sampling, dict) else {}
    old_offsets = sampling.pop('offsetsSeconds', [])
    offsets = [frame.get('offsetSeconds') for frame in frames]
    if isinstance(old_offsets, list):
        offsets.extend(old_offsets)
    offsets = sorted({number for value in offsets
                      for number in [_number(value)] if number is not None})
    gap = min((right-left for left, right in zip(offsets, offsets[1:])
               if right > left), default=None)
    tolerance = _number(sampling.get('displayToleranceSeconds'))
    if tolerance is None or tolerance <= 0:
        fallback_gap = _number(sampling.get('maxGapSeconds'))
        if gap is None:
            gap = fallback_gap if fallback_gap and fallback_gap > 0 else None
        tolerance = gap*.45 if gap is not None else .5
    tolerance = round(max(.05, min(.5, tolerance)), 6)

    prior = sampling.get('omittedFrameRejections')
    prior = prior if isinstance(prior, dict) else {}
    rejected_count = _count(prior.get('count'))
    prior_reasons = prior.get('reasons')
    prior_reasons = prior_reasons if isinstance(prior_reasons, list) else []
    reasons = {str(reason) for reason in prior_reasons
               if isinstance(reason, str) and reason}
    kept = []
    for frame in frames:
        detections = frame.get('detections')
        if isinstance(detections, list) and any(isinstance(item, dict) for item in detections):
            kept.append(frame)
            continue
        for item in frame.get('rejectedDetections') or []:
            if isinstance(item, dict):
                rejected_count += 1
                reasons.add(str(item.get('reason') or 'uncertain prediction'))
    sampling.update(storage='detections-only',
                    sampledFrames=max(_count(sampling.get('sampledFrames')), len(frames)),
                    detectionFrames=len(kept), displayToleranceSeconds=tolerance)
    if rejected_count:
        sampling['omittedFrameRejections'] = dict(count=rejected_count, reasons=sorted(reasons))
    else:
        sampling.pop('omittedFrameRejections', None)
    result.update(frames=kept, sampling=sampling)
    return result
