"""Opt-in Library lifecycle rules. Pure validation and deterministic matching."""
import hashlib
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VERSION = 1
MAX_RULES = 64
DEFAULT = dict(version=VERSION, runTime='03:30', timezone='America/Los_Angeles', warningHours=24, trashDays=7, reviewEveryBatch=True,
               dailyItems=100, dailyGiB=20, cpuCeiling=65, uploadMiB=4, rules=[])
ACTIONS = ('trash', 'archive', 'cloud_copy', 'cloud_move', 'cloud_offload')
FORMATS = ('original', 'zip', 'h264', 'h264_small')
CAMERA = re.compile(r'^[a-z0-9_-]{1,40}$')
KEY = re.compile(r'^[a-zA-Z0-9_-]{1,48}$')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{name} must be an integer from {low} to {high}')
    return value


def date_epoch(value, end=False):
    if value == '':
        return None
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('Capture dates must use YYYY-MM-DD')
    # The UI explicitly labels these optional boundaries UTC, avoiding host/DST ambiguity.
    return datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp() + (86400 if end else 0)


def validate(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULT) or value.get('version') != VERSION:
        raise ValueError('Unsupported workflow settings')
    result = dict(value)
    try:
        ZoneInfo(value['timezone'])
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise ValueError('Choose a valid IANA schedule time zone')
    if type(value['reviewEveryBatch']) is not bool:
        raise ValueError('Batch approval must be enabled or disabled')
    if not isinstance(value['runTime'], str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value['runTime']):
        raise ValueError('Daily time must use HH:MM')
    for name, low, high in [('warningHours', 1, 720), ('trashDays', 1, 365), ('dailyItems', 0, 10000),
                            ('dailyGiB', 1, 1024), ('cpuCeiling', 10, 90), ('uploadMiB', 1, 100)]:
        integer(value[name], low, high, name)
    if not isinstance(value['rules'], list) or len(value['rules']) > MAX_RULES:
        raise ValueError(f'Use up to {MAX_RULES} workflow rules')
    ids = set()
    fields = {'id', 'name', 'enabled', 'cameras', 'kinds', 'ageDays', 'fromDate', 'toDate',
              'capture', 'keepNewest', 'action', 'format', 'destination', 'removeOriginal', 'requireCloud'}
    result['rules'] = []
    for rule in value['rules']:
        if not isinstance(rule, dict) or set(rule) != fields:
            raise ValueError('Unsupported rule fields')
        if not isinstance(rule['id'], str) or not KEY.fullmatch(rule['id']) or rule['id'] in ids:
            raise ValueError('Rules need unique identifiers')
        ids.add(rule['id'])
        if not isinstance(rule['name'], str) or not 1 <= len(rule['name'].strip()) <= 100:
            raise ValueError('Give each rule a short name')
        for key in ('enabled', 'removeOriginal', 'requireCloud'):
            if type(rule[key]) is not bool:
                raise ValueError(f'{key} must be true or false')
        cameras = rule['cameras']
        if (not isinstance(cameras, list) or not 1 <= len(cameras) <= 100 or len(set(cameras)) != len(cameras)
                or any(not isinstance(c, str) or c != '*' and not CAMERA.fullmatch(c) for c in cameras)
                or '*' in cameras and len(cameras) != 1):
            raise ValueError('Choose exact Library devices or All devices')
        if not isinstance(rule['kinds'], list) or not rule['kinds'] or len(set(rule['kinds'])) != len(rule['kinds']) or set(rule['kinds']) - {'photos', 'videos'}:
            raise ValueError('Choose photos, videos, or both')
        integer(rule['ageDays'], 1, 3650, 'Retention age')
        integer(rule['keepNewest'], 0, 10000, 'Keep newest count')
        start, end = date_epoch(rule['fromDate']), date_epoch(rule['toDate'], True)
        if start is not None and end is not None and start >= end:
            raise ValueError('The capture date range is reversed')
        if rule['capture'] not in ('all', 'manual', 'motion', 'interval', 'exclude_manual'):
            raise ValueError('Invalid capture stream')
        if rule['action'] not in ACTIONS or rule['format'] not in FORMATS:
            raise ValueError('Choose a supported action and archive format')
        if rule['action'] == 'cloud_offload' and rule['format'] not in ('original', 'zip'):
            raise ValueError('Cloud offload requires exact-original ZIP archives; lossy copies cannot replace the DVR original')
        if rule['format'].startswith('h264') and rule['kinds'] != ['videos']:
            raise ValueError('H.264 archive rules must select videos only')
        if rule['action'] == 'trash' and (rule['format'] != 'original' or rule['removeOriginal']):
            raise ValueError('Trash rules use the original source')
        if rule['action'] == 'archive' and rule['format'] == 'original':
            raise ValueError('Choose ZIP or H.264 for a local archive')
        if rule['action'].startswith('cloud'):
            if not isinstance(rule['destination'], str) or not KEY.fullmatch(rule['destination']):
                raise ValueError('Choose a connected cloud destination')
        elif rule['destination']:
            raise ValueError('Only cloud actions select a destination')
        if rule['removeOriginal'] and rule['action'] != 'archive':
            raise ValueError('Use Move to cloud or Trash for source removal')
        if rule['requireCloud'] and rule['action'] not in ('trash', 'archive'):
            raise ValueError('Cloud actions perform their own upload verification')
        result['rules'].append(dict(rule, name=rule['name'].strip()))
    return result


def visible(row):
    name = row['name'].lower()
    return row['kind'] == 'photos' and name.endswith(('.jpg', '.jpeg')) or row['kind'] == 'videos' and name.endswith(('.mkv', '.mp4', '.webm', '.avi'))


def capture_type(row):
    name = row['name'].lower()
    return 'manual' if name.startswith('manual-') else 'motion' if name.startswith(('motion-', 'history-', 'event-')) else 'interval'


def matches(row, rule, now, rank):
    if not rule['enabled'] or not visible(row) or row['epoch'] <= 0 or row['epoch'] >= now - rule['ageDays'] * 86400:
        return False
    if '*' not in rule['cameras'] and row['camera'] not in rule['cameras'] or row['kind'] not in rule['kinds']:
        return False
    if rank <= rule['keepNewest']:
        return False
    start, end = date_epoch(rule['fromDate']), date_epoch(rule['toDate'], True)
    if start is not None and row['epoch'] < start or end is not None and row['epoch'] >= end:
        return False
    kind = capture_type(row)
    return rule['capture'] == 'all' or rule['capture'] == kind or rule['capture'] == 'exclude_manual' and kind != 'manual'


def destructive(rule):
    return rule['action'] in ('trash', 'cloud_move', 'cloud_offload') or rule['removeOriginal']


def local_now(config):
    return datetime.now(ZoneInfo(config['timezone']))
