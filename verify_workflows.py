import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

import numpy as np
import rasterio as rio
from rasterio.transform import from_origin
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent
RUN = ROOT / 'validation' / ('workflow_' + uuid4().hex[:10])
RUNTIME = RUN / 'runtime'
report = dict(passed=False, checks=[], calls=[])


def check(name, ok):
    report['checks'].append(dict(name=name, passed=bool(ok)))
    print('PASS' if ok else 'FAIL', name, flush=True)
    assert ok, name


@asynccontextmanager
async def client():
    env = {'ENVI_MCP_RUNTIME':str(RUNTIME), 'PYTHONUTF8':'1'}
    if 'ENVI_TASKENGINE' in os.environ:
        env['ENVI_TASKENGINE'] = os.environ['ENVI_TASKENGINE']
    params = StdioServerParameters(command=sys.executable, args=['-u',str(ROOT/'server.py')], env=env)
    with (RUN/'stdio.log').open('a',encoding='utf8') as log:
        async with stdio_client(params, errlog=log) as (read, write):
            async with ClientSession(read,write,read_timeout_seconds=120) as session:
                init = await session.initialize()
                report['version'] = init.server_info.version

                async def call(name, error=False, **args):
                    response = await session.call_tool('envi_'+name, args)
                    raw = response.content[0].text
                    result = raw if response.is_error else json.loads(raw)
                    if name!='workflow_status' or response.is_error or result['state'] not in ('queued','running'):
                        report['calls'].append(dict(name=name,args=args,result=result))
                    if error:
                        check('reject_'+name, response.is_error)
                    elif response.is_error:
                        raise RuntimeError(raw)
                    return result

                yield call, session


async def wait(call, wid, predicate=None):
    for _ in range(600):
        body = await call('workflow_status',workflow_id=wid)
        if body['state'] not in {'queued','running'} or (predicate and predicate(body)):
            return body
        await asyncio.sleep(.2)
    raise TimeoutError(wid)


def fixture(label, x, delta):
    path = RUN / (label+'.tif')
    red = np.arange(256).reshape(16,16).astype('int16') + 100 + delta
    nir = red*2 + 35
    with rio.open(path, 'w', driver='GTiff', width=16,height=16,count=2,dtype='int16',
                  transform=from_origin(x,3500000,10,10),crs='EPSG:32650',nodata=-9999) as ds:
        ds.write(np.stack([red,nir]))
    return str(path), (nir-red)/(nir+red)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


async def main():
    left, a = fixture('west',500000,0)
    right, b = fixture('east',500160,150)
    hashes = {p:sha(p) for p in (left,right)}
    out = RUN/'out'
    out.mkdir()
    scenes = [dict(id='west',inputs={'image':left}),dict(id='east',inputs={'image':right})]
    steps = [
        dict(id='ndvi',tool='envi_spectral_index',args=dict(input_path='$input.image',
            index='NDVI',bands=dict(red=1,nir=2))),
        dict(id='copy',tool='envi_export_raster',args=dict(input_path='$step.ndvi'),format='dat'),
        dict(id='join',scope='batch',tool='envi_mosaic',args=dict(input_paths='$all.copy',nodata=-9999)),
        dict(id='stats',scope='batch',tool='envi_raster_statistics',args=dict(input_path='$step.join'))]
    args = dict(scenes=scenes,steps=steps,output_dir=str(out),integrity='sha256')
    async with client() as (call,session):
        inventory = await session.list_tools()
        names = {t.name for t in inventory.tools}
        check('48_tools',len(names)==48 and len([n for n in names if 'workflow' in n])==6)
        plan = await call('plan_workflow',**args)
        check('ordered_plan',plan['total_steps']==6 and plan['nodes'][4]['dependencies']==['west.copy','east.copy'])
        check('dry_run',not list(out.iterdir()) and (await call('status'))['engine_invocations_this_session']==0)
        job = await call('submit_workflow',idempotency_key='two_tiles',**args)
        wid = job['workflow_id']
        check('submitted',job['state'] in ('running','queued'))
        busy = await wait(call,wid,lambda w:w['nodes'][1]['state']=='running')
        check('step_running',busy['nodes'][1]['state']=='running')
        await call('cancel_workflow',workflow_id=wid)
    async with client() as (call,_):
        cancelled = await wait(call,wid)
        check('cancel_between_steps',cancelled['state']=='cancelled' and cancelled['completed_steps']==2)
        done = cancelled['nodes'][:2]
        mtimes = [Path(n['output_path']).stat().st_mtime_ns for n in done]
        batch = await call('list_workflows',limit=1)
        check('find_after_reconnect',batch['workflows'][0]['workflow_id']==wid)
        repeated = await call('submit_workflow',idempotency_key='two_tiles',**args)
        check('idempotent_replay',repeated['reused'] and repeated['workflow_id']==wid)
        await call('submit_workflow',error=True,idempotency_key='two_tiles',**{**args,'integrity':'metadata'})
        await call('resume_workflow',workflow_id=wid,expected_run=1)
        await call('resume_workflow',error=True,workflow_id=wid,expected_run=1)
    async with client() as (call,_):
        end = await wait(call,wid)
        if end['state'] != 'succeeded':
            print(end)
        check('survives_disconnect',end['state']=='succeeded' and end['run']==2 and end['completed_steps']==6)
        check('kept_job_ids',[n['job_id'] for n in done]==[n['job_id'] for n in end['nodes'][:2]])
        check('kept_files',mtimes==[Path(n['output_path']).stat().st_mtime_ns for n in done])
        page = await call('workflow_status',workflow_id=wid,offset=1,limit=2)
        check('paging',page['next_offset']==3 and page['nodes']==end['nodes'][1:3])
        check('native_ENVI',end['nodes'][4]['backend']=='ENVI')
        with rio.open(end['nodes'][4]['output_path']) as ds:
            expected = np.hstack([a,b])
            check('grid',ds.crs.to_epsg()==32650 and ds.shape==(16,32) and ds.transform.c==500000)
            check('all_mosaic_pixels',np.allclose(ds.read(1),expected,atol=1e-6,rtol=0))
        stats = await call('job_status',job_id=end['nodes'][5]['job_id'])
        check('statistics',abs(stats['result']['statistics'][0]['mean']-expected.mean())<1e-6)
        check('workflow_link',stats['workflow_id']==wid)
        await call('resume_workflow',error=True,workflow_id=wid,expected_run=2)
        check('protected_inputs',hashes=={p:sha(p) for p in hashes})
        # A pre-existing unrelated file must survive both planning and execution.
        await call('plan_workflow',error=True,**args)
        branch = RUN / '隔离测试'
        branch.mkdir()
        more = {**args,'output_dir':str(branch),'steps':[
            dict(id='native',tool='envi_clip_raster',args=dict(input_path='$input.image',window=[0,0,8,8])),
            dict(id='ndvi',tool='envi_spectral_index',args=dict(input_path='$step.native',index='NDVI',
                bands=dict(red=1,nir=2))),
            dict(id='stats',tool='envi_raster_statistics',args=dict(input_path='$step.ndvi'))]}
        await call('plan_workflow',error=True,**{**more,'steps':[dict(id='self',tool='envi_band_math',
            args=dict(input_path='$step.self',expression='B1'))]})
        busy = await call('submit_workflow',idempotency_key='collision',**more)
        other = busy['workflow_id']
        external = branch/'west__ndvi.tif'
        with external.open('xb') as f:
            f.write(b'unrelated')
        failed = await wait(call,other)
        check('no_overwrite',external.read_bytes()==b'unrelated')
        if failed['counts']!={'succeeded':4,'failed':1,'blocked':1}:
            print(failed)
        check('isolate_fault',failed['counts']=={'succeeded':4,'failed':1,'blocked':1})
        check('dependency_skip',failed['nodes'][2]['state']=='blocked' and failed['nodes'][2]['job_id'] is None)
        external.rename(branch/'preserved.txt')
        # Same-size, same-mtime source and result substitutions must fail SHA verification.
        for label, target in [('source',Path(right)),('checkpoint',Path(failed['nodes'][4]['output_path']))]:
            st = target.stat()
            buf = target.read_bytes()
            try:
                target.write_bytes(buf[:-1]+bytes([buf[-1]^1]))
                os.utime(target,ns=(st.st_atime_ns,st.st_mtime_ns))
                await call('resume_workflow',workflow_id=other,expected_run=failed['run'])
                failed = await wait(call,other)
                check('reject_modified_'+label,failed['state']=='failed' and 'changed' in failed['error'].lower()
                      and failed['completed_steps']==4 and not external.exists())
            finally:
                target.write_bytes(buf)
                os.utime(target,ns=(st.st_atime_ns,st.st_mtime_ns))
        await call('resume_workflow',workflow_id=other,expected_run=failed['run'])
        restored = await wait(call,other)
        check('recover_failed_branch',restored['state']=='succeeded' and restored['completed_steps']==6)
        check('only_missing_steps',all(n['attempts']==1 for n in restored['nodes']))
        check('original_inputs_restored',hashes=={p:sha(p) for p in hashes})
    report['passed']=True


if __name__ == '__main__':
    RUN.mkdir(parents=True)
    print(RUN,flush=True)
    try:
        asyncio.run(main())
    finally:
        (RUN/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
