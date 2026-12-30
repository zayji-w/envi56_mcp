"""Windows workflow supervisor. A single detached process admits one FIFO job at a time."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

from jobs import JobStore, STALE_AFTER, TERMINAL, launch_detached, supervise
from workflow_plan import check_stamp, compile_plan, file_stamp, fingerprint


def state_of(body):
    if body['state'] in TERMINAL:
        return body['state']
    if body['state'] == 'queued':
        if time.time() - body['queued_at'] > STALE_AFTER:
            return 'interrupted'
    else:
        import psutil
        try:
            owner = psutil.Process(body['pid'])
            if owner.create_time() != body['pid_started'] or not owner.is_running():
                return 'interrupted'
        except psutil.NoSuchProcess:
            return 'interrupted'
        except psutil.AccessDenied:
            pass  # Never assume a process whose identity cannot be checked is gone.
    return body['state']


def summary(body):
    counts = Counter(node['state'] for node in body['nodes'])
    state = state_of(body)
    return dict(workflow_id=body['workflow_id'], state=state, run=body['run'],
                scene_count=body['scene_count'], output_dir=body['output_dir'],
                created_at=body['created_at'], updated_at=body['updated_at'],
                integrity=body['integrity'], total_steps=len(body['nodes']), counts=dict(counts),
                completed_steps=counts['succeeded'], cancel_requested=body['cancel_requested'],
                resumable=state in TERMINAL - {'succeeded'}, error=body.get('error'))


def page(offset, limit):
    if offset < 0 or not 1 <= limit <= 100:
        raise ValueError('offset >= 0, limit 1..100')


class Workflows:
    def __init__(self, runtime):
        self.jobs = JobStore(runtime)
        with self.jobs.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS workflows
                (id TEXT PRIMARY KEY, key TEXT UNIQUE, fingerprint TEXT, plan TEXT, body TEXT)''')

    @staticmethod
    def _get(db, wid):
        if not re.fullmatch('[0-9a-f]{32}', wid):
            raise ValueError('Invalid workflow_id')
        row = db.execute('SELECT body FROM workflows WHERE id=?', (wid,)).fetchone()
        if not row:
            raise ValueError('Unknown workflow_id')
        return json.loads(row[0])

    @contextmanager
    def edit(self, wid, run=None):
        with self.jobs.db() as db:
            db.execute('BEGIN IMMEDIATE')
            body = self._get(db, wid)
            if run is not None and body['run'] != run:
                raise ValueError('Workflow run changed, read envi_workflow_status again')
            yield db, body
            body['updated_at'] = time.time()
            db.execute('UPDATE workflows SET body=? WHERE id=?', (json.dumps(body), wid))

    def status(self, wid, offset=0, limit=20):
        page(offset, limit)
        with self.jobs.db() as db:
            body = self._get(db, wid)
        result = summary(body)
        nodes = body['nodes'][offset:offset+limit]
        for node in nodes:
            if node['state'] == 'running':
                job = self.jobs.status(node['job_id'])
                node['job_state'] = job['state']
                node['execution_unverified'] = job['execution_unverified']
        return dict(**result, nodes=nodes, next_offset=offset+limit if offset+limit<len(body['nodes']) else None)

    def list(self, offset, limit):
        page(offset, limit)
        with self.jobs.db() as db:
            rows = db.execute('SELECT body FROM workflows ORDER BY rowid DESC LIMIT ? OFFSET ?',
                              (limit+1,offset)).fetchall()
        return dict(workflows=[summary(json.loads(row[0])) for row in rows[:limit]],
                    next_offset=offset+limit if len(rows)>limit else None)

    def submit(self, key, scenes, steps, output_dir, integrity, handlers, engine):
        if not 1 <= len(key) <= 128 or not key.strip():
            raise ValueError('idempotency_key must be 1..128 nonblank characters')
        digest = fingerprint(dict(scenes=[s.model_dump() for s in scenes],
                                  steps=[s.model_dump(exclude_unset=True) for s in steps],
                                  output_dir=output_dir, integrity=integrity, engine=str(engine)))

        def previous(db):
            old = db.execute('SELECT fingerprint,body FROM workflows WHERE key=?', (key,)).fetchone()
            if old:
                if old[0] != digest:
                    raise ValueError('Workflow idempotency key already used with different parameters')
                return dict(**summary(json.loads(old[1])), reused=True)

        # Replays must also work once the original output paths are occupied.
        with self.jobs.db() as db:
            prior = previous(db)
            if prior:
                return prior
        plan = compile_plan(scenes, steps, output_dir, handlers, integrity)
        plan['engine'] = str(engine)
        wid, now = uuid4().hex, time.time()
        nodes = [dict(node_id=n['node_id'], tool=n['tool'], output_path=n['output_path'],
                      dependencies=n['dependencies'], state='pending', job_id=None, attempts=0)
                 for n in plan['nodes']]
        body = dict(workflow_id=wid, state='queued', run=1, scene_count=len(scenes),
                    created_at=now, updated_at=now, queued_at=now, cancel_requested=False,
                    output_dir=plan['output_dir'], nodes=nodes, integrity=integrity, stamps={})
        with self.jobs.db() as db:
            db.execute('BEGIN IMMEDIATE')
            prior = previous(db)
            if prior:
                return prior
            db.execute('INSERT INTO workflows VALUES (?,?,?,?,?)',
                       (wid,key,digest,json.dumps(plan),json.dumps(body)))
        return self._launch(wid, 1)

    def _launch(self, wid, run):
        try:
            launch_detached([sys.executable, str(Path(__file__).resolve()), str(self.jobs.root.parent),
                             wid, str(run)], self.jobs.root / f'workflow-{wid}.log')
        except Exception as exc:
            with self.edit(wid, run) as (_, body):
                if body['state'] == 'queued':
                    body.update(state='failed', error=f'Workflow launch failed: {exc}')
        return self.status(wid)

    def cancel(self, wid, finish_current=True):
        with self.edit(wid) as (db, body):
            if body['state'] not in TERMINAL:
                body['cancel_requested'] = True
                if not finish_current:
                    for node in body['nodes']:
                        if node['state'] == 'running':
                            db.execute("""UPDATE jobs SET body=json_set(body,'$.cancel_requested',json('true'),
                                '$.updated_at',?) WHERE id=? AND json_extract(body,'$.state') IN ('queued','running')""",
                                (time.time(),node['job_id']))
        return self.status(wid)

    def resume(self, wid, expected_run, timeout_sec=None):
        if timeout_sec is not None and not 1 <= timeout_sec <= 3600:
            raise ValueError('timeout_sec must be 1..3600')
        with self.jobs.db() as db:
            old = self._get(db, wid)
        if old['run'] != expected_run or state_of(old) not in TERMINAL - {'succeeded'}:
            raise ValueError('Only the current failed, cancelled or interrupted run can resume')
        # An orphaned worker must not compete with a replacement for the same path.
        for n in old['nodes']:
            if n['state'] == 'running':
                job = self.jobs.status(n['job_id'])
                if job['state'] not in TERMINAL:
                    if not job['execution_unverified']:
                        raise ValueError('Previous step heartbeat is recent. Wait for 60 seconds without a heartbeat.')
                    self.jobs.recover(n['job_id'], resolve=True)
        with self.edit(wid, expected_run) as (_, body):
            if state_of(body) not in TERMINAL - {'succeeded'}:
                raise ValueError('A supervisor is still active')
            body.update(state='queued', run=expected_run+1, cancel_requested=False, error=None,
                        queued_at=time.time(), timeout_override=timeout_sec)
        return self._launch(wid, expected_run+1)

    def _finish_job(self, wid, run, i):
        with self.jobs.db() as db:
            body = self._get(db,wid)
        node = body['nodes'][i]
        job = self.jobs.status(node['job_id'])
        if job['state'] not in TERMINAL or job.get('workflow_id') != wid:
            raise ValueError('Unresolved step job: ' + node['job_id'])
        state, error, stamp = job['state'], job.get('error'), None
        if state == 'succeeded' and node['output_path']:
            from desktop_jobs import verified_path
            path = verified_path(job, 0)
            if path != node['output_path']:
                raise ValueError('Checkpoint path mismatch')
            stamp = file_stamp(path, body['integrity'] == 'sha256')
        with self.edit(wid, run) as (_, body):
            body['nodes'][i].update(state=state, error=error,
                                    backend=(job.get('result') or {}).get('backend'))
            if stamp:
                body['stamps'][path] = stamp

    def _restore(self, wid, run, plan):
        with self.jobs.db() as db:
            body = self._get(db, wid)
        strong = body['integrity'] == 'sha256'
        stamps = body['stamps']
        for path, original in plan['sources'].items():
            if path not in stamps:
                stamps[path] = file_stamp(path, strong)
                check_stamp(path, original)
            else:
                check_stamp(path, stamps[path], strong)
        for i, node in enumerate(body['nodes']):
            if node['state'] == 'succeeded' and node['output_path']:
                from desktop_jobs import verified_path
                path = node['output_path']
                check_stamp(path, stamps[path], strong)
                if verified_path(self.jobs.status(node['job_id']), 0) != path:
                    raise ValueError('Checkpoint path mismatch')
        with self.edit(wid, run) as (_, live):
            live['stamps'] = stamps
        for i, node in enumerate(body['nodes']):
            if node['state'] == 'running':
                # Crash after committing a job but before committing its checkpoint.
                self._finish_job(wid, run, i)
        with self.edit(wid, run) as (_, live):
            for node in live['nodes']:
                if node['state'] != 'succeeded':
                    node.update(state='pending', error=None)
        return live

    def run(self, wid, run):
        import psutil
        with self.edit(wid, run) as (db, body):
            if body['state'] != 'queued':
                return
            body.update(state='running', pid=os.getpid(), pid_started=psutil.Process().create_time())
            plan = json.loads(db.execute('SELECT plan FROM workflows WHERE id=?',(wid,)).fetchone()[0])
        try:
            body = self._restore(wid, run, plan)
            finished = {n['node_id'] for n in body['nodes'] if n['state'] == 'succeeded'}
            for i, step in enumerate(plan['nodes']):
                if step['node_id'] in finished:
                    continue
                with self.edit(wid, run) as (db, body):
                    if body['cancel_requested']:
                        break
                    node = body['nodes'][i]
                    if not finished.issuperset(step['dependencies']):
                        node.update(state='blocked', error='Upstream step did not succeed')
                        continue
                    try:
                        for path in step['files']:
                            check_stamp(path, body['stamps'][path])
                        job = self.jobs.enqueue(db, step['operation'], step['params'], uuid4().hex,
                            body.get('timeout_override') or step['timeout_sec'], plan['engine'], 'raster',
                            retry_of=node['job_id'], workflow_id=wid)
                    except (ValueError, OSError) as exc:
                        node.update(state='failed', error=str(exc))
                        continue
                    node.update(state='running', job_id=job['job_id'], attempts=node['attempts']+1)
                def validate_inputs():
                    for path in step['files']:
                        check_stamp(path, body['stamps'][path])

                supervise(self.jobs.root.parent, job['job_id'], before_start=validate_inputs)
                validate_inputs()
                self._finish_job(wid, run, i)
                if self.jobs.status(job['job_id'])['state'] == 'succeeded':
                    finished.add(step['node_id'])
            with self.edit(wid, run) as (_, body):
                if len(finished) == len(body['nodes']):
                    body.update(state='succeeded')
                elif body['cancel_requested']:
                    body.update(state='cancelled')
                else:
                    body.update(state='failed', error='See failed and blocked nodes for details')
        except Exception as exc:
            with self.edit(wid, run) as (_, body):
                body.update(state='failed', error=f'{type(exc).__name__}: {exc}')


if __name__ == '__main__':
    Workflows(sys.argv[1]).run(sys.argv[2], int(sys.argv[3]))
