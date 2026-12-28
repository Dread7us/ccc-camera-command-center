"""Durable cloud authorization attention. HTTP reads use local state only.

No OAuth tokens, provider diagnostics or remote/folder identifiers are returned.
Only an actual readable-destination test or verified cloud copy may clear a flag.
"""
import configparser
import contextlib
import functools
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid

KEY = 'library-attention-v1'
LEGACY = 'cloud-authorization-retry'
IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,48}\Z')
MESSAGE = 'Reconnect your cloud account to resume approved backups. Your recordings are preserved.'


def number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def identity(value):
    if (not isinstance(value, dict) or not IDENTIFIER.fullmatch(str(value.get('id', '')))
            or not IDENTIFIER.fullmatch(str(value.get('remote', '')))
            or not isinstance(value.get('folder'), str) or not 1 <= len(value['folder']) <= 180
            or not isinstance(value.get('name'), str) or not 1 <= len(value['name'].strip()) <= 80):
        raise ValueError('Invalid cloud destination identity')
    body = json.dumps([value['remote'], value['folder']], separators=(',', ':')).encode()
    return hashlib.sha256(body).hexdigest()


class Store:
    def __init__(self, ns, archive):
        self.ns = ns
        self.archive = archive
        self.lock = threading.RLock()
        self.cached = None
        self.cache_time = 0

    @contextlib.contextmanager
    def db(self):
        @contextlib.contextmanager
        def connection():
            if 'BASE' not in self.ns:
                with self.ns['database']() as db:
                    yield db
                return
            path = Path(self.ns['BASE']) / 'catalog.sqlite'
            if path.is_symlink():
                raise OSError('Unsafe local attention database')
            # Bounded local query; do not run the storage service's full schema
            # bootstrap or wait behind a long writer on every header poll.
            db = sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=rw', uri=True, timeout=.25)
            try:
                with db:
                    yield db
            finally:
                db.close()
        with connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS lifecycle_settings(key TEXT PRIMARY KEY,payload TEXT)')
            # The context owns its own connection; serialize external reconnect
            # helpers as well as threads before inspecting/modifying generations.
            db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def read(db, key, default):
        row = db.execute('SELECT payload FROM lifecycle_settings WHERE key=?', (key,)).fetchone()
        if not row:
            return default
        if not isinstance(row[0], str) or len(row[0]) > 262144:
            raise ValueError('Invalid local attention state')
        return json.loads(row[0])

    def load(self, db):
        state = self.read(db, KEY, {'version': 1, 'destinations': {}})
        if (not isinstance(state, dict) or state.get('version') != 1
                or not isinstance(state.get('destinations'), dict) or len(state['destinations']) > 128):
            raise ValueError('Invalid local attention state')
        for key, row in state['destinations'].items():
            if (not IDENTIFIER.fullmatch(key) or not isinstance(row, dict)
                    or row.get('state') not in ('authorization-required', 'verified')
                    or not isinstance(row.get('generation'), str)
                    or not all(number(row.get(k, 0)) for k in ('failedAt', 'verifiedAt', 'legacyRetrySeen'))):
                raise ValueError('Invalid local attention record')
        return state

    def write(self, db, state):
        if len(state['destinations']) > 128:
            raise ValueError('Attention destination limit reached')
        db.execute('INSERT OR REPLACE INTO lifecycle_settings VALUES(?,?)',
                   (KEY, json.dumps(state, sort_keys=True, separators=(',', ':'))))
        self.cached = None

    def provider(self, value):
        # Local configuration metadata only. Do not use archive.remotes(), which
        # can launch a provider-capability process, even on an HTTP read.
        try:
            path = self.archive.CONFIG
            if path.is_symlink() or path.stat().st_size > 1024 * 1024:
                return 'cloud'
            parser = configparser.ConfigParser(interpolation=None)
            parser.read(path, encoding='utf-8')
            return 'drive' if parser.get(value['remote'], 'type', fallback='') == 'drive' else 'cloud'
        except (OSError, AttributeError, configparser.Error):
            return 'cloud'

    def row(self, value, *, state, generation, failed=0, verified=0, legacy=0):
        return dict(id=value['id'], name=value['name'].strip(), identity=identity(value),
                    provider=self.provider(value), state=state, generation=generation,
                    failedAt=failed, verifiedAt=verified, legacyRetrySeen=legacy)

    @staticmethod
    def failure_time(old):
        # Preserve event order across a backward system-clock correction, so a
        # client's cached older verified row cannot clear a newer rejection.
        prior = max((old or {}).get('failedAt', 0), (old or {}).get('verifiedAt', 0))
        return max(time.time(), math.nextafter(prior, math.inf))

    def bootstrap(self, db, state):
        """An expired retry timer is still evidence, never evidence of recovery."""
        retries = self.read(db, LEGACY, {})
        saved = self.read(db, 'destinations', [])
        if not isinstance(retries, dict) or not isinstance(saved, list) or len(saved) > 20:
            raise ValueError('Invalid saved cloud attention inputs')
        changed = False
        for value in saved:
            ident = identity(value)
            retry = retries.get(value['id'], 0)
            if not number(retry):
                raise ValueError('Invalid saved cloud retry')
            old = state['destinations'].get(value['id'])
            if retry and (old is None or retry > old.get('legacyRetrySeen', 0)):
                # Exact clock time of the original failure is unavailable; this
                # timestamp labels when CCC restored its known required action.
                state['destinations'][value['id']] = self.row(value, state='authorization-required',
                    generation=uuid.uuid4().hex, failed=self.failure_time(old), legacy=retry)
                changed = True
            elif old and old.get('identity') == ident and old.get('name') != value['name'].strip():
                old['name'] = value['name'].strip()
                changed = True
        if changed:
            self.write(db, state)
        return state

    def begin(self, value):
        ident = identity(value)
        with self.lock, self.db() as db:
            state = self.bootstrap(db, self.load(db))
            old = state['destinations'].get(value['id'])
            return ident, old['generation'] if old else None

    def failed(self, value):
        with self.lock, self.db() as db:
            state = self.load(db)
            retries = self.read(db, LEGACY, {})
            legacy = retries.get(value['id'], 0) if isinstance(retries, dict) else 0
            if not number(legacy):
                legacy = 0
            state['destinations'][value['id']] = self.row(value, state='authorization-required',
                generation=uuid.uuid4().hex, failed=self.failure_time(state['destinations'].get(value['id'])), legacy=legacy)
            self.write(db, state)

    def verified(self, value, token):
        """Do not let an older in-flight success hide a concurrent rejection."""
        if identity(value) != token[0]:
            raise ValueError('Destination changed during verification')
        with self.lock, self.db() as db:
            state = self.load(db)
            old = state['destinations'].get(value['id'])
            if (old['generation'] if old else None) != token[1]:
                return False
            retries = self.read(db, LEGACY, {})
            legacy = retries.get(value['id'], 0) if isinstance(retries, dict) else 0
            if not number(legacy):
                legacy = 0
            failed = old.get('failedAt', 0) if old else 0
            state['destinations'][value['id']] = self.row(value, state='verified',
                generation=uuid.uuid4().hex, failed=failed,
                verified=max(time.time(), math.nextafter(failed, math.inf)), legacy=legacy)
            self.write(db, state)
            return True

    def perform(self, original, value, args, kwargs, kind):
        # Persistence failure cannot turn an authorization rejection into an
        # ordinary per-file failure or invalidate an already verified receipt.
        try:
            token = self.begin(value)
        except Exception:
            token = None
            print(json.dumps({'libraryAttention': 'local-state-unavailable'}), flush=True)
        try:
            result = original(*args, **kwargs)
        except self.archive.CloudAuthorizationRequired:
            try:
                self.failed(value)
            except Exception:
                print(json.dumps({'libraryAttention': 'local-state-unavailable'}), flush=True)
            raise
        good = isinstance(result, dict) and (
            result.get('connected') is True if kind == 'test' else
            result.get('destination') == value['id'] and number(result.get('verifiedEpoch'))
            and result['verifiedEpoch'] > 0 and type(result.get('bytes')) is int and result['bytes'] > 0
            and re.fullmatch('[a-f0-9]{64}', str(result.get('sha', ''))))
        if good and token is not None:
            try:
                self.verified(value, token)
            except Exception:
                print(json.dumps({'libraryAttention': 'local-state-unavailable'}), flush=True)
        return result

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            if self.cached is not None and 0 <= now - self.cache_time < 2:
                return json.loads(json.dumps(self.cached))
            with self.db() as db:
                state = self.bootstrap(db, self.load(db))
                saved = self.read(db, 'destinations', [])
                if not isinstance(saved, list) or len(saved) > 20:
                    raise ValueError('Invalid saved cloud destinations')
                configured = {value['id']: identity(value) for value in saved}
                if len(configured) != len(saved):
                    raise ValueError('Duplicate saved cloud destinations')
            rows = []
            for ident, row in sorted(state['destinations'].items()):
                if configured.get(ident) != row.get('identity'):
                    continue
                rows.append(dict(id=ident, name=str(row.get('name', 'Cloud backup'))[:80],
                    provider='drive' if row.get('provider') == 'drive' else 'cloud', state=row['state'],
                    failedAt=row.get('failedAt', 0), verifiedAt=row.get('verifiedAt', 0),
                    reconnectHref='/library-workflows?reconnect=' + urllib.parse.quote(ident, safe='') + '#cloud'))
            result = dict(version=1, sampledAt=time.time(), destinations=rows,
                          configuredDestinationIds=sorted(configured),
                          requiresAttention=any(r['state'] == 'authorization-required' for r in rows))
            self.cached = result
            self.cache_time = now
            return json.loads(json.dumps(result))


def verify_destination(ns, value, archive):
    """Trusted local reconnect helpers call this actual test, never a clear API."""
    original = getattr(archive.test_destination, '__library_attention_original__', archive.test_destination)
    return Store(ns, archive).perform(original, value, (value,), {}, 'test')


def install(handler, ns):
    import lifecycle_archive as archive
    store = Store(ns, archive)
    ns['library_attention'] = store
    for name, position, kind in (('test_destination', 0, 'test'), ('cloud_copy', 2, 'copy')):
        original = getattr(archive, name)
        if hasattr(original, '__library_attention_original__'):
            raise RuntimeError('Cloud attention already installed')
        def wrap(original=original, position=position, kind=kind):
            @functools.wraps(original)
            def call(*args, **kwargs):
                value = args[position] if len(args) > position else kwargs['value']
                return store.perform(original, value, args, kwargs, kind)
            call.__library_attention_original__ = original
            return call
        setattr(archive, name, wrap())
    old_get = handler.do_GET
    def get(request):
        path = urllib.parse.urlsplit(request.path).path
        prefix = ns['CFG'].get('publicPath', '')
        if prefix and path.startswith(prefix + '/'):
            path = path[len(prefix):]
        if path != '/library/attention':
            return old_get(request)
        if not ns['CFG'].get('central'):
            return request.json({'error': 'Cloud status is hosted by the central Library'}, 404)
        try:
            return request.json(store.snapshot())
        except Exception:
            return request.json({'error': 'Cloud connection status is temporarily unavailable.'}, 503)
    handler.do_GET = get
