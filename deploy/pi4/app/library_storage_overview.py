"""Read-only dashboard. Provider quota checks never run on an HTTP thread."""
import copy
import json
import re
import shutil
import subprocess
import threading
import time

import lifecycle_archive as archive
import library_archive_pool


class QuotaAuthorizationRequired(archive.CloudAuthorizationRequired):
    def __init__(self, provider):
        super().__init__()
        self.provider = dict(provider=provider['provider'], providerName=provider['name'])


def capacity(total=None, used=None, free=None):
    """Unknown/unlimited capacity stays unknown; account use includes other apps."""
    valid = lambda n: type(n) is int and n >= 0
    total = total if valid(total) and total > 0 else None
    used = used if valid(used) else None
    free = free if valid(free) else None
    if total is not None and free is not None:
        if free > total:
            return dict(totalBytes=None, usedBytes=used, freeBytes=None, usedPercent=None)
        used = total - free
    elif total is not None and used is not None and used <= total:
        free = total - used
    percent = round(used / total * 100, 2) if total and used is not None and used <= total else None
    return dict(totalBytes=total, usedBytes=used, freeBytes=free, usedPercent=percent)


def read_quota(remote):
    # No arbitrary paths, file listings, uploads, or provider errors in responses.
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', str(remote)):
        raise ValueError('Invalid saved remote')
    authorized = next((r for r in archive.remotes()['remotes'] if r['id'] == remote), None)
    if not authorized:
        raise OSError('Cloud account is not available on the DVR')
    result = subprocess.run(archive.background_command('about', remote + ':', '--json'),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=22, env=archive.environment())
    if result.returncode:
        try:
            archive.cloud_command_failed(result.stderr, 'This provider could not report storage capacity')
        except archive.CloudAuthorizationRequired:
            raise QuotaAuthorizationRequired(authorized) from None
    if len(result.stdout) > 16384:
        raise OSError('This provider could not report storage capacity')
    value = json.loads(result.stdout)
    if not isinstance(value, dict):
        raise ValueError('Invalid capacity response')
    data = capacity(value.get('total'), value.get('used'), value.get('free'))
    return dict(data, provider=authorized['provider'], providerName=authorized['name'],
                otherBytes=value.get('other') if type(value.get('other')) is int and value['other'] >= 0 else None)


class QuotaCache:
    """At most one bounded background read at a time, shared by both pages."""
    def __init__(self, reader=read_quota, clock=time.time):
        self.reader, self.clock = reader, clock
        self.lock = threading.Lock()
        self.entries = {}
        self.running = False

    def snapshot(self, destinations):
        # Multiple folders of one remote share the same quota; don't add it twice.
        grouped = {}
        for d in destinations:
            remote = d.get('remote', '')
            if re.fullmatch(r'[A-Za-z0-9_-]{1,48}', remote):
                grouped.setdefault(remote, []).append({k: d.get(k, '') for k in ('id', 'name', 'folder')})
        now = self.clock()
        with self.lock:
            self.entries = {k: v for k, v in self.entries.items() if k in grouped}
            due = [k for k in grouped if now >= self.entries.get(k, {}).get('nextCheck', 0)]
            if due and not self.running:
                self.running = True
                threading.Thread(target=self._refresh, args=(due,), daemon=True, name='library-cloud-capacity').start()
            result = []
            for remote, folders in grouped.items():
                cached = self.entries.get(remote, {})
                value = copy.deepcopy(cached.get('value', capacity()))
                state = cached.get('state', 'checking')
                value.update(remote=remote, destinations=folders, checkedEpoch=cached.get('checked'),
                             state=state,
                             refreshing=self.running and remote in due,
                             stale=cached.get('checked') is not None and
                             (state != 'ready' or now - cached['checked'] >= 300))
                result.append(value)
        return result

    def _refresh(self, remotes):
        try:
            for remote in remotes:
                try:
                    value = self.reader(remote)
                    entry = dict(value=value, checked=self.clock(), nextCheck=self.clock() + 300, state='ready')
                except Exception as error:
                    # Keep a successful reading on transient failure, clearly marked stale.
                    with self.lock:
                        previous = copy.deepcopy(self.entries.get(remote, {}))
                    if isinstance(error, QuotaAuthorizationRequired):
                        value = dict(previous.get('value', capacity()), **error.provider)
                        entry = dict(previous, value=value, nextCheck=self.clock() + 60,
                                     state='authorization-required')
                    else:
                        entry = dict(previous, nextCheck=self.clock() + 120, state='unavailable')
                with self.lock:
                    self.entries[remote] = entry
        finally:
            with self.lock:
                self.running = False


class Overview:
    def __init__(self, engine):
        self.engine = engine
        self.quota = QuotaCache()
        self.lock = threading.Lock()
        self.cached = None
        self.updated = 0

    def snapshot(self):
        # Local statistics are cheap, but share them across simultaneous viewers.
        with self.lock:
            if self.cached is None or time.monotonic() - self.updated >= 10:
                self.cached = self.local()
                self.updated = time.monotonic()
            result = copy.deepcopy(self.cached)
        result['cloud'] = self.quota.snapshot(result.pop('_destinations'))
        result['checkedEpoch'] = time.time()
        result['activity'] = self.engine.message
        if result['activity'].startswith('Automatic workflows are off.'):
            if result['automation']['waiting']:
                result['activity'] = 'Approved batches are queued; start times, daily limits and processing capacity apply.'
            elif result['automation']['enabled']:
                result['activity'] = 'Scheduling is enabled. Waiting for the next daily review or batch approval.'
        result['processing'] = library_archive_pool.get(self.engine.ns).status()
        processing = result['processing']
        if (self.engine.work.locked() and processing.get('stage') in
                ('preparing', 'verifying', 'receiving', 'cloud-transfer')):
            result['automation']['running'] = max(1, result['automation']['running'])
            result['automation']['waiting'] = max(0, result['automation']['waiting'] - 1)
        return result

    def local(self):
        config, enabled = self.engine.settings()
        with self.engine.db() as db:
            states = {r['state']: r['n'] for r in db.execute('SELECT state,COUNT(*) n FROM lifecycle_plans GROUP BY state')}
            last = db.execute('''SELECT p.id,p.state,p.mode,p.created,MAX(r.updated) updated,
              COUNT(*) processed,SUM(r.state='complete') completed,SUM(r.state IN ('retry','failed')) issues
              FROM lifecycle_plans p JOIN lifecycle_results r ON r.plan=p.id
              GROUP BY p.id ORDER BY updated DESC LIMIT 1''').fetchone()
            totals = db.execute("SELECT COALESCE(SUM(freed),0) freed FROM lifecycle_results WHERE state='complete'").fetchone()
            protected = db.execute('SELECT COUNT(*) FROM lifecycle_protection').fetchone()[0]
            trash = 0
            for row in db.execute("SELECT snapshot FROM lifecycle_trash WHERE state IN ('held','preparing','purging','restore_requested')"):
                trash += sum(r['bytes'] for r in json.loads(row['snapshot']).get('rows', []))
            # Exact journal identities avoid counting retries and repeated backups twice.
            cloud, local = {}, {}
            for row in db.execute("SELECT artifact,receipt FROM lifecycle_results WHERE state='complete'"):
                artifact, receipt = json.loads(row['artifact'] or '{}'), json.loads(row['receipt'] or '{}')
                if receipt.get('verifiedEpoch') and receipt.get('path') and receipt.get('sha'):
                    key = receipt['destination'], receipt['path'], receipt['sha']
                    cloud[key] = receipt.get('bytes', 0)
                if str(artifact.get('relative', '')).startswith('.lifecycle/archives/'):
                    local[artifact['relative']] = artifact.get('bytes', 0)
        drive = dict(capacity(), available=False)
        try:
            with self.engine.ns['external'](require_reserve=False) as root:
                usage = shutil.disk_usage(root)
            drive = dict(capacity(usage.total, usage.used, usage.free), available=True)
        except OSError:
            pass
        rules = config.get('rules', [])
        return dict(dvr=drive, automation=dict(enabled=enabled, workflows=len(rules),
                    enabledWorkflows=sum(r.get('enabled') is True for r in rules),
                    running=states.get('running', 0), waiting=states.get('waiting', 0),
                    needsApproval=states.get('pending_review', 0), lastRun=dict(last) if last else None,
                    dailyTime=config.get('runTime'), timezone=config.get('timezone')),
                    archives=dict(cloudCount=len(cloud), cloudBytes=sum(cloud.values()),
                                  localCount=len(local), localBytes=sum(local.values())),
                    freedBytes=totals['freed'], trashBytes=trash, protectedItems=protected,
                    _destinations=self.engine.destinations())
