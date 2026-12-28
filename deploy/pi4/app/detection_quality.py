"""Conservative, explainable presentation of detector predictions.

Raw metadata stays intact. A prediction is not a guarantee of an object's presence.
"""
import math

VERSION = 2
MIN_CONFIDENCE = .45
ANIMALS = ('bird', 'cat', 'dog', 'horse', 'sheep', 'cow', 'elephant', 'bear', 'zebra', 'giraffe')


def assess(item, width=0, height=0, minimum=MIN_CONFIDENCE):
    if not isinstance(item, dict):
        return None, 'invalid prediction'
    label = str(item.get('label', '')).strip().lower()
    if not label or label in ('n/a', 'unknown'):
        return None, 'unknown class'
    box = item.get('boxNormalized')
    try:
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            box = list(item.get('box', []))
            if len(box) != 4 or not width or not height:
                # Retain old label-only annotations; never fabricate a box.
                if not width or not height:
                    confidence=item.get('confidence')
                    if confidence is None and minimum<=MIN_CONFIDENCE or confidence is not None and math.isfinite(float(confidence)) and minimum<=float(confidence)<=1:
                        return dict(item, label=label), ''
                return None, 'missing location'
            box = [box[0]/width, box[1]/height, box[2]/width, box[3]/height]
        box = [float(v) for v in box]
        if not all(math.isfinite(v) for v in box):
            return None, 'invalid location'
        box = [max(0., min(1., v)) for v in box]
        if box[2] <= box[0] or box[3] <= box[1]:
            return None, 'invalid location'
        score = item.get('confidence')
        if score is None and minimum>MIN_CONFIDENCE:
            return None, 'confidence unavailable'
        if score is not None:
            score = float(score)
            if not math.isfinite(score) or not 0 <= score <= 1:
                return None, 'invalid confidence'
            if score < minimum:
                return None, 'low confidence'
        # A window/frame is often mistaken for a display. Do not convert a
        # nearly screen-filling, uncertain prediction into a TV object tag.
        area = (box[2]-box[0])*(box[3]-box[1])
        edges = sum((box[0] <= .06, box[1] <= .06, box[2] >= .94, box[3] >= .94))
        if label in ('tv', 'television', 'monitor') and area >= .7 and edges >= 3 and (score is None or score < .9):
            return None, 'frame-sized screen prediction'
    except (TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None, 'invalid prediction'
    return dict(item, label=label, boxNormalized=[round(v, 6) for v in box]), ''


def summarize(payload, minimum=MIN_CONFIDENCE):
    payload = payload if isinstance(payload, dict) else {}
    accepted, rejected = [], []
    frames = payload.get('frames') or [payload]
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        rejected.extend(str(item.get('reason','uncertain prediction')) for item in frame.get('rejectedDetections') or [] if isinstance(item,dict))
        for item in frame.get('detections') or []:
            value, reason = assess(item, frame.get('sourceWidth', 0), frame.get('sourceHeight', 0), minimum)
            if value:
                accepted.append(value)
            else:
                rejected.append(reason)
    # Empty sampled frames have no timeline records. Keep their rejection
    # diagnostics as aggregate counts/reasons without retaining their offsets.
    sampling = payload.get('sampling')
    omitted = sampling.get('omittedFrameRejections') if isinstance(sampling, dict) else None
    omitted = omitted if isinstance(omitted, dict) else {}
    omitted_count = omitted.get('count', 0)
    omitted_count = omitted_count if type(omitted_count) is int and omitted_count >= 0 else 0
    omitted_reasons = omitted.get('reasons')
    omitted_reasons = [reason for reason in omitted_reasons if isinstance(reason, str) and reason] if isinstance(omitted_reasons, list) else []
    return {'labels': sorted({d['label'] for d in accepted}), 'detections': accepted,
            'confidence': max((float(d.get('confidence', 0)) for d in accepted), default=0),
            'rejected': len(rejected)+omitted_count, 'reasons': sorted(set(rejected+omitted_reasons)), 'version': VERSION}


def filtered(payload, minimum=MIN_CONFIDENCE):
    if not isinstance(payload, dict) or not payload:
        return {}
    def clean(frame):
        return dict(frame, detections=[value for item in frame.get('detections') or []
            for value, _ in [assess(item, frame.get('sourceWidth', 0), frame.get('sourceHeight', 0), minimum)] if value])
    result = clean(payload)
    if isinstance(payload.get('frames'), list):
        result['frames'] = [clean(frame) for frame in payload['frames'] if isinstance(frame, dict)]
    result['quality'] = summarize(payload,minimum)
    return result
