"""Durable jobs; detached supervisors outlive the MCP connection (Windows)."""
from __future__ import annotations
import hashlib
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

from output_guard import is_output_key, output_paths

TERMINAL = {"succeeded", "failed", "cancelled", "timed_out", "interrupted"}
STALE_AFTER = 60
ROOT = Path(__file__).resolve().parent


@asynccontextmanager
async def engine_slot(runtime):
    """Share the supervisor lock with legacy synchronous calls and metadata refresh."""
    directory = Path(runtime) / 'background'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory/'execution.lock').open('a+b') as lock:
        if lock.tell() == 0:
            lock.write(b'0'); lock.flush()
        while True:
            try:
                lock.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                await asyncio.sleep(.2)
        yield


def decorate(body):
    now = time.time()
    terminal = body['state'] in TERMINAL
    age = max(0, now - body.get('heartbeat_at', body['created_at']))
    body['execution_unverified'] = not terminal and age > STALE_AFTER
    body['heartbeat_age_sec'] = None if terminal else round(age, 2)
    end = body.get('finished_at', now)
    body['queue_sec'] = round(max(0, body.get('started_at', end) - body['created_at']), 2)
    body['execution_sec'] = round(max(0, end-body['started_at']), 2) if 'started_at' in body else 0
    return body


def recovery_blockers(body):
    """Conservative, read-only liveness check. Never kill or adopt by PID."""
    import psutil
    blockers = []
    for key in ('supervisor_pid', 'worker_pid'):
        if body.get(key) and psutil.pid_exists(body[key]):
            blockers.append(key + ' still in use')
    if not body.get('supervisor_pid') or body.get('state') == 'running':
        for proc in psutil.process_iter(['name']):
            try:
                name = (proc.info['name'] or '').lower()
                if name == 'taskengine.exe':
                    blockers.append('ENVI engine still active')
                elif name.startswith('python') and body['job_id'] in ' '.join(proc.cmdline()):
                    blockers.append('job process still active')
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                blockers.append('cannot establish process identity')
    return blockers


class JobStore:
    def __init__(self, runtime):
        self.root = Path(runtime).resolve() / 'background'
        self.root.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, key TEXT UNIQUE, fingerprint TEXT, body TEXT)')

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.root / 'jobs.sqlite', timeout=10)) as db, db:
            yield db

    def status(self, job_id):
        if not re.fullmatch('[0-9a-f]{32}', job_id):
            raise ValueError('Invalid job_id')
        with self.db() as db:
            row = db.execute('SELECT body FROM jobs WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown job_id')
        body = decorate(json.loads(row[0]))
        if body['state'] == 'queued':
            body['queue_position'] = self.ahead(job_id) + 1
        return body

    def ahead(self, job_id):
        with self.db() as db:
            return db.execute("""SELECT count(*) FROM jobs WHERE rowid < (SELECT rowid FROM jobs WHERE id=?)
                AND json_extract(body, '$.state') IN ('queued','running')""", (job_id,)).fetchone()[0]

    def recover(self, job_id, resolve=False):
        """Explicitly close a stale job only after confirming no owner is alive."""
        body = self.status(job_id)
        if not body['execution_unverified']:
            if resolve:
                raise ValueError('Only stale, unfinished jobs can be resolved')
            return dict(job=body, can_resolve=False, blockers=['not stale'])
        blockers = recovery_blockers(body)
        found = [p for p in body.get('outputs', []) if Path(p).exists()]
        if not resolve:
            return dict(job=body, can_resolve=not blockers, blockers=blockers, existing_outputs=found)
        if blockers:
            raise ValueError('Cannot resolve: ' + ', '.join(blockers))
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            current = json.loads(db.execute('SELECT body FROM jobs WHERE id=?', (job_id,)).fetchone()[0])
            if current['updated_at'] != body['updated_at'] or current['state'] in TERMINAL:
                raise ValueError('Job changed. Inspect again.')
            current.update(state='interrupted', partial_outputs_possible=True, updated_at=time.time(),
                           finished_at=time.time(), error='Stale job reconciled. Inspect any partial outputs.')
            if current.get('display',{}).get('state')=='pending':
                current['display'].update(state='skipped',finished_at=time.time())
            db.execute('UPDATE jobs SET body=? WHERE id=?', (json.dumps(current),job_id))
        return dict(job=decorate(current), resolved=True, existing_outputs=found)

    def retry(self, job_id, key, overrides=None, timeout=None):
        old = self.status(job_id)
        if old['state'] not in TERMINAL - {'succeeded'}:
            raise ValueError('Only failed, interrupted, cancelled or timed out jobs can be retried')
        request = json.loads((self.root/job_id/'request.json').read_text(encoding='utf-8'))
        params = request['parameters']
        for k, v in (overrides or {}).items():
            if k not in params or not is_output_key(k):
                raise ValueError('Only original output path parameters may be replaced')
            if isinstance(params[k],list):
                raise ValueError('For multiple output URIs submit a new job with a new list')
            if not isinstance(v, str) or not Path(v).is_absolute():
                raise ValueError('Retries require absolute new output paths')
            if request.get('operation') == 'raster' and Path(v).suffix.lower() not in {'.dat','.tif','.tiff'}:
                raise ValueError('Typed raster output must be .dat, .tif or .tiff')
            params[k] = v
        return self.submit(request['task_name'], params, key,
                           request['timeout_sec'] if timeout is None else timeout, request['engine_path'],
                           operation=request.get('operation','execute'), retry_of=job_id)

    def update(self, job_id, **fields):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT body FROM jobs WHERE id=?', (job_id,)).fetchone()
            body = json.loads(row[0])
            body.update(fields, updated_at=time.time())
            if (fields.get('state') in TERMINAL - {'succeeded'} and
                    body.get('display',{}).get('state')=='pending'):
                body['display'].update(state='skipped', finished_at=time.time())
            db.execute('UPDATE jobs SET body=? WHERE id=?', (json.dumps(body), job_id))
        return body

    def enqueue(self, db, name, parameters, key, timeout, engine, operation, retry_of=None, workflow_id=None):
        """Caller owns the write transaction, so a step and its job can be committed together."""
        if not isinstance(key, str) or not 1 <= len(key) <= 128 or not key.strip():
            raise ValueError('idempotency_key must be 1..128 nonblank characters')
        if not 1 <= timeout <= 3600:
            raise ValueError('timeout_sec must be 1..3600')
        payload = dict(task_name=name, parameters=parameters, timeout_sec=timeout, engine_path=str(engine))
        if operation != 'execute':
            payload['operation'] = operation
        if retry_of:
            payload['retry_of'] = retry_of
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
        old = db.execute('SELECT fingerprint,body FROM jobs WHERE key=?', (key,)).fetchone()
        if old:
            if old[0] != fingerprint:
                raise ValueError('Idempotency key already used with different parameters')
            return {**decorate(json.loads(old[1])), 'reused': True}
        paths = output_paths(parameters)
        job_id = uuid4().hex
        directory = self.root / job_id
        directory.mkdir()
        body = dict(job_id=job_id, state='queued', progress=None, task_name=name,
                    created_at=time.time(), updated_at=time.time(), cancel_requested=False,
                    job_dir=str(directory), outputs=paths, result=None, error=None)
        body.update(operation=operation, retry_of=retry_of)
        if workflow_id:
            body.update(workflow_id=workflow_id, supervisor_pid=os.getpid(), heartbeat_at=time.time())
        request = {**payload, 'operation': operation, 'job_dir': str(directory)}
        (directory / 'request.json').write_text(json.dumps(request), encoding='utf-8')
        db.execute('INSERT INTO jobs VALUES (?,?,?,?)', (job_id, key, fingerprint, json.dumps(body)))
        return body

    def submit(self, name, parameters, key, timeout, engine, operation='execute', retry_of=None):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            body = self.enqueue(db, name, parameters, key, timeout, engine, operation, retry_of)
        if body.get('reused'):
            return body
        job_id = body['job_id']
        try:
            command = [sys.executable, str(ROOT / 'jobs.py'), str(self.root.parent), job_id]
            pid = launch_detached(command, self.root / job_id / 'supervisor.log')
            self.update(job_id, supervisor_pid=pid)
        except Exception as exc:
            self.update(job_id, state='failed', error=f'Supervisor launch failed: {exc}')
            raise
        return self.status(job_id)

    def cancel(self, job_id):
        self.status(job_id)
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            body = json.loads(db.execute('SELECT body FROM jobs WHERE id=?', (job_id,)).fetchone()[0])
            if body['state'] not in TERMINAL:
                body.update(cancel_requested=True, updated_at=time.time())
                db.execute('UPDATE jobs SET body=? WHERE id=?', (json.dumps(body), job_id))
        return body

    def list(self, offset, limit):
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError('offset >= 0; limit 1..100')
        with self.db() as db:
            rows = db.execute('SELECT body FROM jobs ORDER BY rowid DESC LIMIT ? OFFSET ?', (limit+1, offset)).fetchall()
        bodies = [decorate(json.loads(row[0])) for row in rows[:limit]]
        return {'jobs': [{k: v for k, v in body.items() if k != 'result'} for body in bodies],
                'next_offset': offset+limit if len(rows) > limit else None}


def launch_detached(command, log_path):
    """Launch a hidden supervisor outside the MCP client's process tree."""
    if os.name == 'nt':
        # MCP clients can taskkill the whole stdio tree on disconnect.
        # WMI owns this hidden worker, independent of that process tree.
        literal = subprocess.list2cmdline(command).replace("'", "''")
        script = ("$ErrorActionPreference='Stop'; "
            "$s=New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[uint16]0}; "
            " $r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
            "@{CommandLine='"+literal+"'; ProcessStartupInformation=$s}; "
            "if($r.ReturnValue -ne 0){throw ('WMI launch failed: '+$r.ReturnValue)}; $r.ProcessId")
        launched = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],
            capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
        if launched.returncode:
            raise RuntimeError(launched.stderr)
        pid = int(launched.stdout.strip())
    else:
        with log_path.open('ab') as log:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                stderr=log, close_fds=True, start_new_session=True)
        pid = process.pid
    return pid


def terminate(process):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill.exe', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=20)
    else:
        import signal
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=20)


def supervise(runtime, job_id, *, before_start=None):
    store = JobStore(runtime)
    directory = Path(store.status(job_id)['job_dir'])
    request_path = directory / 'request.json'
    request = json.loads(request_path.read_text(encoding='utf-8'))
    process = None
    last_heartbeat = 0
    try:
        # OS lock is released automatically if this supervisor exits/crashes.
        with (store.root / 'execution.lock').open('a+b') as lock:
            if lock.tell() == 0:
                lock.write(b'0'); lock.flush()
            while True:
                if time.monotonic()-last_heartbeat >= 1:
                    store.update(job_id, heartbeat_at=time.time())
                    last_heartbeat = time.monotonic()
                if store.status(job_id)['cancel_requested']:
                    store.update(job_id, state='cancelled', finished_at=time.time())
                    return
                if store.ahead(job_id):
                    time.sleep(.2)
                    continue
                try:
                    lock.seek(0)
                    if os.name == 'nt':
                        import msvcrt
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    time.sleep(.2)
            if before_start:
                before_start()
            output_paths(request['parameters'])  # Recheck after waiting for another job.
            environment = os.environ.copy()
            environment.update(LOCALAPPDATA=str(Path(runtime)/'AppData'), PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
            with (directory/'stdout.log').open('wb') as out, (directory/'stderr.log').open('wb') as err:
                process = subprocess.Popen([sys.executable, '-u', str(ROOT/'worker.py'), str(request_path)],
                    cwd=directory, env=environment, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                    start_new_session=os.name != 'nt')
                start = time.monotonic()
                store.update(job_id, state='running', started_at=time.time(), worker_pid=process.pid)
                while process.poll() is None:
                    if time.monotonic()-last_heartbeat >= 1:
                        store.update(job_id, heartbeat_at=time.time())
                        last_heartbeat = time.monotonic()
                    cancel = store.status(job_id)['cancel_requested']
                    if cancel or time.monotonic()-start >= request['timeout_sec']:
                        terminate(process)
                        store.update(job_id, state='cancelled' if cancel else 'timed_out', finished_at=time.time(),
                                     partial_outputs_possible=True)
                        return
                    time.sleep(.1)
            response = json.loads((directory/'stdout.log').read_text(encoding='utf-8'))
            ok = process.returncode == 0 and response.get('ok')
            validation = response.get('output_validation', [])
            if ok and (len(validation) != len(store.status(job_id)['outputs']) or
                       not all(item.get('valid') for item in validation)):
                ok = False
                response['error'] = 'Missing or invalid output verification'
            completed = store.update(job_id, state='succeeded' if ok else 'failed', finished_at=time.time(),
                         partial_outputs_possible=not ok, validation_scope=response.get('validation_scope'),
                         result=response.get('result'), error=response.get('error'), output_validation=validation)
    except Exception as exc:
        if process is not None and process.poll() is None:
            terminate(process)
        store.update(job_id, state='failed', error=f'{type(exc).__name__}: {exc}',
                     partial_outputs_possible=process is not None, finished_at=time.time())
        return

    if ok and completed.get('display', {}).get('state')=='pending':
        try:
            from desktop_jobs import deliver_pending
            deliver_pending(store, job_id, request['engine_path'])
        except Exception as exc:
            # A failed desktop connection never changes the computation's terminal state.
            store.update(job_id, display={**completed['display'], 'state':'failed', 'verified':False,
                                          'error':str(exc),'finished_at':time.time()})


if __name__ == '__main__':
    supervise(sys.argv[1], sys.argv[2])
