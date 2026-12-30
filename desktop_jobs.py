"""Durable, opt-in display of a single verified background result."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from uuid import uuid4

from gui import GuiBridge, _local_raster


def verified_path(job, position):
    """Check an explicit, successfully verified raster again just before opening it."""
    from raster_io import describe, grid_differences
    if job['state'] != 'succeeded':
        raise ValueError('Only completed, successful jobs can be displayed')
    checks = job.get('output_validation') or []
    if position < 0 or position >= len(checks) or position >= len(job['outputs']):
        raise ValueError('No explicit output at that index')
    check = checks[position]
    if not check.get('valid') or not check.get('raster'):
        raise ValueError('The selected output lacks a verified raster record')
    p = Path(_local_raster(job['outputs'][position]))
    if p != Path(check['path']):
        raise ValueError('Output path changed since verification')
    s = p.stat()
    if s.st_size != check['bytes'] or (
        s.st_mtime_ns != check['mtime_ns'] if 'mtime_ns' in check else s.st_mtime > job['finished_at']
    ):
        raise ValueError('Raster file changed since verification')
    original = check['raster']
    header = original.get('header')
    if header:
        info = Path(header).stat()
        if ('header_mtime_ns' in check and info.st_mtime_ns != check['header_mtime_ns']) or (
                'header_mtime_ns' not in check and info.st_mtime > job['finished_at']):
            raise ValueError('ENVI header changed since verification')
    actual = describe(p,verify=True)
    issues = grid_differences(original,actual)
    if issues:
        raise ValueError('Output metadata changed: ' + ', '.join(issues))
    return str(p)


def _change(store, job_id, edit):
    """Serialize registration and claiming against the existing SQLite job transition."""
    store.status(job_id)
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        body = json.loads(db.execute('SELECT body FROM jobs WHERE id=?',(job_id,)).fetchone()[0])
        value = edit(body)
        body['updated_at'] = time.time()
        db.execute('UPDATE jobs SET body=? WHERE id=?',(json.dumps(body),job_id))
        return value


def register_display(store, job_id, target):
    def edit(body):
        if body['state'] not in ('succeeded','queued','running') or body.get('cancel_requested'):
            raise ValueError('Only pending or successful jobs may be displayed')
        pos = target['output_index']
        if not 0 <= pos < len(body['outputs']):
            raise ValueError('Select an explicit raster from outputs using a zero-based output_index')
        current = body.get('display',{})
        if (current.get('state')=='opening' and
                time.time()-current.get('started_at',current['requested_at']) > 180):
            # A disconnected immediate client may have exited after asking IDL to open
            # the file. Only an explicit request can retry. The bridge reuses its path.
            current = {}
        if current.get('state') in ('pending','opening'):
            if current['target'] != target:
                raise ValueError('Another view request is already registered for this job')
            return current, False
        immediate = body['state']=='succeeded'
        body['display'] = dict(request_id=uuid4().hex, target=target, requested_at=time.time(),
                               state='opening' if immediate else 'pending')
        return body['display'], immediate
    return _change(store,job_id,edit)


def cancel_display(store, job_id):
    def edit(body):
        current = body.get('display',{})
        if current.get('state') != 'pending':
            raise ValueError('Only a pending display request can be cancelled')
        current.update(state='cancelled', finished_at=time.time())
        return current
    return _change(store,job_id,edit)


def _claim(store, job_id):
    def edit(body):
        current = body.get('display',{})
        if current.get('state') != 'pending' or body['state']!='succeeded':
            return None
        current.update(state='opening',started_at=time.time())
        return current
    return _change(store,job_id,edit)


async def show_result(gui, store, job_id, request):
    target = request['target']
    sid,vid = target['session_id'],target['view_id']
    try:
        job = store.status(job_id)
        path = await asyncio.to_thread(verified_path,job,target['output_index'])
        await gui.view(sid,vid)
        opened = await gui.action('open_raster',sid,vid,path=path,show=True)
        layer_id = opened['layer']['layer_id']
        if job.get('operation')=='raster' and job['task_name']=='colorize_raster':
            rgb = await gui.action('raster_display',sid,vid,layer_id,bands=[1,2,3],stretch='no stretch')
            layer_id = rgb['layer']['layer_id']
            if rgb['layer']['bands']!=[1,2,3] or rgb['layer']['stretch']!='no stretch':
                raise ValueError('The rendered RGB layer did not retain its colors')
        if target['zoom']:
            zoomed = await gui.action('zoom_to_layer',sid,vid,layer_id)
            if zoomed['layer']['layer_id'] != layer_id:
                raise ValueError('Zoom target changed')
        state = await gui.view(sid,vid)
        layer = next((layer for layer in state['layers'] if layer['layer_id']==layer_id),None)
        if not layer or not layer['visible'] or Path(layer['path'])!=Path(path):
            raise ValueError('Output is not visible in the intended view')
        request.update(state='shown', verified=True, path=path, layer_id=layer_id,
                       layer=layer, reused=opened['reused'])
        if target['zoom']:
            request['extent']=zoomed.get('extent')
    except Exception as exc:
        request.update(state='failed', verified=False, error=f'{type(exc).__name__}: {exc}')
    request['finished_at']=time.time()
    def finish(body):
        if body.get('display',{}).get('request_id')!=request['request_id']:
            raise ValueError('This display request has been superseded')
        body['display']=request
        return request
    return _change(store,job_id,finish)


async def open_job_output(gui, store, job_id, session_id, view_id, output_index, zoom):
    target=dict(session_id=session_id,view_id=view_id,output_index=output_index,zoom=zoom)
    await gui.view(session_id,view_id)
    if not any(s['session_id']==session_id and s.get('bridge_version')=='0.7.0'
               for s in (await gui.status())['sessions']):
        raise ValueError('The destination requires a 0.7 desktop bridge')
    request,immediate=register_display(store,job_id,target)
    if immediate:
        request=await show_result(gui,store,job_id,request)
        if not request['verified']:
            raise ValueError(request['error'])
    return dict(job_id=job_id,display=request)


def deliver_pending(store, job_id, engine):
    """The detached supervisor calls this outside the ENVI engine lock."""
    request = _claim(store,job_id)
    if request:
        gui = GuiBridge(store.root.parent, Path(engine))
        asyncio.run(show_result(gui,store,job_id,request))
