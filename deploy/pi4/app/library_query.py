"""Whole-catalog search, stable sorting and bounded pagination; no media I/O."""
import json
import math
import re
import shlex
from functools import lru_cache
import detection_quality as quality

SORTS = {'newest', 'oldest', 'largest', 'smallest', 'name', 'name-desc', 'confidence', 'objects'}
ALIASES = {'vehicle': ('car', 'truck', 'bus', 'motorcycle', 'bicycle', 'van'),
           'people': ('person',), 'human': ('person',), 'animal': quality.ANIMALS,
           'wildlife': quality.ANIMALS}
VISIBLE = "((f.kind='photos' AND (lower(f.name) LIKE '%.jpg' OR lower(f.name) LIKE '%.jpeg')) OR (f.kind='videos' AND (lower(f.name) LIKE '%.mp4' OR lower(f.name) LIKE '%.mkv' OR lower(f.name) LIKE '%.webm' OR lower(f.name) LIKE '%.avi'))) AND f.name NOT LIKE '%.companion.jpg' AND f.name NOT LIKE '%.receiver.jpg'"


def number(value, name, default=0, maximum=1e14):
    try:
        result = float(value or default)
        if not math.isfinite(result) or result < 0 or result > maximum:
            raise ValueError()
        return result
    except (TypeError, ValueError, OverflowError):
        raise ValueError('Invalid '+name)


@lru_cache(maxsize=4096)
def analysis_summary(text, minimum):
    try:
        payload = json.loads(text or '{}')
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    result = quality.summarize(payload, minimum)
    result['analyzed'] = bool(payload) and payload.get('complete', True) is True
    result['duration'] = (payload.get('sampling') or {}).get('durationSeconds')
    return result


def capture_type(row):
    name = row['name'].lower()
    if row['kind'] == 'videos':
        return 'motion' if name.startswith('motion-') else 'continuous' if name.startswith('dvr-') else 'manual'
    return 'motion' if 'motion' in name else 'interval' if name.startswith('dvr-') else 'photo'


def search(db, query):
    get = lambda key, default='': query.get(key, [default])[0]
    sort = get('sort', 'newest')
    if sort not in SORTS:
        raise ValueError('Invalid sort order')
    offset = int(number(get('offset'), 'page offset', maximum=10000000))
    limit = int(number(get('limit', '24'), 'page size', 24, 100)) or 24
    minimum = number(get('confidence', '45'), 'confidence', 45, 100)/100
    minimum = max(quality.MIN_CONFIDENCE, minimum)
    start, end = number(get('from'), 'start date'), number(get('to'), 'end date')
    if start and end and start > end:
        raise ValueError('The end date must follow the start date')
    low, high = number(get('minBytes'), 'minimum size'), number(get('maxBytes'), 'maximum size')
    if high and low > high:
        raise ValueError('The maximum size must exceed the minimum size')
    unified = db.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='library_catalog'").fetchone() is not None
    catalog = 'library_catalog' if unified else 'files'
    sequence = 'catalog_seq' if unified else 'rowid'
    snapshot=int(number(get('snapshot'), 'library snapshot', maximum=1e18)) or int(db.execute('SELECT COALESCE(MAX('+sequence+'),0) FROM '+catalog).fetchone()[0])
    where, args = [VISIBLE,'f.'+sequence+'<=?'], [snapshot]
    alert = get('alert')
    if alert:
        if alert not in ('all','zones','ordinary') and not re.fullmatch('[a-f0-9]{24}',alert):
            raise ValueError('Invalid person alert')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='person_media'").fetchone():
            condition = '(f.camera,f.id,f.sha) IN (SELECT m.camera,m.id,m.sha FROM person_media m JOIN person_events e ON e.event=m.event'
            if alert=='ordinary':
                where.append("NOT "+condition+") AND f.kind='videos' AND f.name LIKE 'motion-%'")
            elif alert=='zones':
                where.append(condition+")")
            else:
                where.append(condition+" WHERE e.category='person'"+('' if alert=='all' else ' AND m.event=?')+')')
                if alert != 'all': args.append(alert)
        else:
            where.append('0=1')
    location = get('location', 'all')
    if location not in ('all','dvr','cloud','both','cloud-only','dvr-only'):
        raise ValueError('Invalid storage location')
    if unified:
        condition = {'dvr':'f.dvr=1','cloud':'f.cloud=1','both':'f.dvr=1 AND f.cloud=1','cloud-only':'f.dvr=0 AND f.cloud=1','dvr-only':'f.dvr=1 AND f.cloud=0'}.get(location)
        if condition:where.append('('+condition+')')
    elif location in ('cloud','both','cloud-only'):
        where.append('0=1')
    for field, op, value in (('camera', '=', get('camera')), ('kind', '=', get('kind') if get('kind') in ('photos', 'videos') else ''), ('epoch', '>=', start), ('epoch', '<=', end), ('bytes', '>=', low), ('bytes', '<=', high)):
        if value:
            where.append('f.'+field+op+'?'); args.append(value)
    # Ordinary browsing must not deserialize every video's entire detection
    # history just to return one page. Keep semantic searches on the existing
    # source-matched path; use SQL count/order/limit for catalog-only filters.
    try:
        terms = shlex.split(get('q')[:160].lower())
    except ValueError:
        raise ValueError('Close the quotation marks in your search')
    filename = terms[0] if len(terms)==1 and not terms[0].startswith('-') and re.fullmatch(r'[a-z0-9_.-]+\.(?:jpg|jpeg|mp4|mkv|webm|avi)',terms[0]) else ''
    if filename:
        where.append('instr(lower(f.name),?)>0'); args.append(filename)
    semantic = ((get('q').strip() and not filename) or get('tag').strip() or get('analysis')
                or get('smart') or minimum > quality.MIN_CONFIDENCE
                or sort in ('confidence', 'objects'))
    if not semantic:
        mode = get('capture')
        if mode:
            where.append("(CASE WHEN f.kind='videos' THEN CASE WHEN f.name LIKE 'motion-%' THEN 'motion' WHEN f.name LIKE 'dvr-%' THEN 'continuous' ELSE 'manual' END WHEN lower(f.name) LIKE '%motion%' THEN 'motion' WHEN f.name LIKE 'dvr-%' THEN 'interval' ELSE 'photo' END)=?")
            args.append(mode)
        clause = ' AND '.join(where)
        order = {'newest':'f.epoch DESC', 'oldest':'f.epoch ASC',
                 'largest':'f.bytes DESC', 'smallest':'f.bytes ASC',
                 'name':'f.name COLLATE NOCASE ASC', 'name-desc':'f.name COLLATE NOCASE DESC'}[sort]
        total = db.execute('SELECT COUNT(*) FROM '+catalog+' f WHERE '+clause,args).fetchone()[0]
        selected = [dict(row) for row in db.execute('SELECT f.* FROM '+catalog+' f WHERE '+clause+
                    ' ORDER BY '+order+',f.epoch DESC,f.camera ASC,f.id ASC,f.sha ASC LIMIT ? OFFSET ?',args+[limit,offset])]
        return selected, {'total':total, 'offset':offset, 'sort':sort, 'limit':limit,
                          'filtered':bool(alert) or location!='all' or any(get(k) for k in ('q','capture','from','to','minBytes','maxBytes','camera')),
                          'searchScope':'whole-library', 'minimumConfidence':minimum, 'snapshot':snapshot}
    analysis_sql = 'CASE WHEN f.dvr=0 THEN f.cloud_analysis ELSE a.payload END' if unified else 'a.payload'
    rows = db.execute('SELECT f.*,'+analysis_sql+' AS analysis_payload FROM '+catalog+' f LEFT JOIN media_analysis a ON a.camera=f.camera AND a.id=f.id AND a.source_sha=f.sha AND a.source_bytes=f.bytes AND a.source_mtime=f.mtime WHERE '+' AND '.join(where)+' ORDER BY f.epoch DESC,f.camera ASC,f.id ASC,f.sha ASC', args)
    try:
        terms = shlex.split(get('q')[:160].lower())
    except ValueError:
        raise ValueError('Close the quotation marks in your search')
    tags = [s.strip().lower() for s in get('tag')[:160].split(',') if s.strip()]
    alert_words = {}
    if terms and db.execute("SELECT 1 FROM sqlite_master WHERE name='person_media'").fetchone():
        for cam,mid,sha,zone,category in db.execute('SELECT m.camera,m.id,m.sha,e.zone,e.category FROM person_media m JOIN person_events e ON m.event=e.event'):
            key=(cam,mid,sha)
            alert_words[key]=alert_words.get(key,'')+(' person alert person alerts ' if category=='person' else ' zone motion ')+zone.lower()
    matches = []
    for source in rows:
        row = dict(source); summary = analysis_summary(row.pop('analysis_payload'), minimum)
        labels = summary['labels']; capture = capture_type(row)
        if minimum>quality.MIN_CONFIDENCE and not labels:
            continue
        text = ' '.join([row['camera'].lower(), row['name'].lower(), row['kind'], capture, *labels])
        info = alert_words.get((row['camera'],row['id'],row['sha']),'')
        text += info
        def hit(term):
            if ' person alert ' in info and term in ('people','human'): return True
            return any(alias in labels for alias in ALIASES[term]) if term in ALIASES else term in text
        if any(hit(term[1:]) for term in terms if term.startswith('-') and len(term) > 1):
            continue
        positive = [hit(term) for term in terms if not term.startswith('-')]
        if positive and not (any(positive) if get('match') == 'any' else all(positive)):
            continue
        tag_hits = [any(label in labels for label in ALIASES.get(tag, (tag,))) for tag in tags]
        if tag_hits and not (all(tag_hits) if get('labelsMatch') == 'all' else any(tag_hits)):
            continue
        state = get('analysis') or ('analyzed' if get('smart') == 'analyzed' else '')
        if (state == 'analyzed' and not summary['analyzed'] or state == 'pending' and summary['analyzed'] or state == 'detected' and not labels or state == 'none' and (not summary['analyzed'] or labels) or state == 'uncertain' and not summary['rejected']):
            continue
        mode = get('capture') or {'video-motion': 'motion', 'video-continuous': 'continuous', 'motion': 'motion'}.get(get('smart'), '')
        if mode and capture != mode:
            continue
        row['_confidence'] = summary['confidence']; row['_objects'] = len(summary['detections'])
        matches.append(row)
    key, reverse = {'newest': ('epoch', True), 'oldest': ('epoch', False), 'largest': ('bytes', True), 'smallest': ('bytes', False), 'name': ('name', False), 'name-desc': ('name', True), 'confidence': ('_confidence', True), 'objects': ('_objects', True)}[sort]
    matches.sort(key=lambda row: str(row[key]).casefold() if key == 'name' else row[key], reverse=reverse)
    selected = matches[offset:offset+limit]
    for row in selected:
        row.pop('_confidence'); row.pop('_objects')
    return selected, {'total': len(matches), 'offset': offset, 'sort': sort, 'limit': limit,
                      'filtered': bool(alert) or location!='all' or any(get(k) for k in ('q', 'tag', 'analysis', 'capture', 'smart', 'from', 'to', 'minBytes', 'maxBytes', 'camera')),
                      'searchScope': 'whole-library', 'minimumConfidence': minimum,'snapshot':snapshot}
