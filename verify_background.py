"""Actual stdio/ENVI acceptance; creates only owned synthetic data."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
import struct
import sys
import time
from uuid import uuid4
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent
RUN = ROOT/'validation'/('background_'+uuid4().hex[:10])
RUN.mkdir(parents=True)
events = []
checks = []

def check(name, ok):
    checks.append({'name': name, 'passed': bool(ok)})
    print(name, bool(ok), flush=True)
    assert ok, name

@asynccontextmanager
async def client():
    env = {**os.environ, 'ENVI_MCP_RUNTIME': str(RUN/'runtime'), 'PYTHONUTF8': '1'}
    with (RUN/'mcp.log').open('a', encoding='utf-8') as log:
        async with stdio_client(StdioServerParameters(command=sys.executable,
                args=[str(ROOT/'server.py')], env=env), errlog=log) as (r,w):
            async with ClientSession(r,w,read_timeout_seconds=180) as session:
                await session.initialize()
                yield session

async def call(session, name, args, error=False):
    response = await session.call_tool(name,args)
    raw = response.model_dump(mode='json',by_alias=True)
    events.append({'tool':name,'arguments':args,'response':raw})
    if error:
        check('rejected_'+name, response.is_error)
        return
    assert not response.is_error, raw
    return raw.get('structuredContent') or json.loads(response.content[0].text)

async def wait(session, job):
    deadline = time.monotonic()+90
    while time.monotonic()<deadline:
        status = await call(session,'envi_job_status',{'job_id':job['job_id']})
        if status['state'] in ('succeeded','failed','cancelled','timed_out','interrupted'):
            return status
        await asyncio.sleep(.2)
    raise TimeoutError(job)

async def main():
    fixture = RUN/'input.dat'
    fixture.write_bytes(struct.pack('<16H',*range(16)))
    fixture.with_suffix('.hdr').write_text('ENVI\nsamples = 4\nlines = 4\nbands = 1\nheader offset = 0\nfile type = ENVI Standard\ndata type = 12\ninterleave = bsq\nbyte order = 0\n')
    out = RUN/'subset.dat'
    args = {'task_name':'SubsetRaster','parameters':{'INPUT_RASTER':{'url':str(fixture),'factory':'URLRaster'},
            'SUB_RECT':[1,1,2,2],'OUTPUT_RASTER_URI':str(out)},'idempotency_key':'subset'}
    async with client() as s:
        tools = await s.list_tools()
        names = {tool.name for tool in tools.tools}
        check('background_tools', {'envi_submit_task', 'envi_job_status',
                                   'envi_cancel_job', 'envi_list_jobs'} <= names)
        await call(s,'envi_list_tasks',{})  # Warm catalog, separate from submit latency.
        start=time.monotonic()
        job=await call(s,'envi_submit_task',args)
        check('submit_under_two_seconds',time.monotonic()-start<2)
        repeated=await call(s,'envi_submit_task',args)
        check('same_key_same_job',repeated['job_id']==job['job_id'])
        await call(s,'envi_submit_task',{**args,'timeout_sec':3},error=True)
        await call(s,'envi_submit_task',{'task_name':'NoSuchTask','parameters':{},'idempotency_key':'bad'},error=True)
    # Deliberately close the MCP process while ENVI is running, then reconnect.
    async with client() as s:
        done=await wait(s,job)
        check('survives_mcp_disconnect',done['state']=='succeeded')
        check('correct_pixels',list(struct.unpack('<4H',out.read_bytes()))==[5,6,9,10])
        repeated=await call(s,'envi_submit_task',args)
        check('replay_after_completion',repeated['job_id']==job['job_id'])
        await call(s,'envi_submit_task',{**args,'idempotency_key':'overwrite'},error=True)
        await call(s,'envi_job_status',{'job_id':'../outside'},error=True)
        running=await call(s,'envi_submit_task',{'task_name':'GetVersion','parameters':{},'idempotency_key':'cancel'})
        for _ in range(100):
            state=await call(s,'envi_job_status',{'job_id':running['job_id']})
            if state['state']=='running': break
            await asyncio.sleep(.05)
        check('observed_running',state['state']=='running')
        legacy = asyncio.create_task(call(s,'envi_run_task',{'task_name':'GetVersion','parameters':{}}))
        await asyncio.sleep(.2)
        check('legacy_waits_for_background',not legacy.done())
        queued=await call(s,'envi_submit_task',{'task_name':'GetVersion','parameters':{},'idempotency_key':'queued'})
        await call(s,'envi_cancel_job',{'job_id':queued['job_id']})
        check('cancel_queued',(await wait(s,queued))['state']=='cancelled')
        await call(s,'envi_cancel_job',{'job_id':running['job_id']})
        check('cancel_running',(await wait(s,running))['state']=='cancelled')
        check('legacy_resumes_after_cancel','result' in await legacy)
        timed=await call(s,'envi_submit_task',{'task_name':'GetVersion','parameters':{},'idempotency_key':'timeout','timeout_sec':1})
        check('real_timeout',(await wait(s,timed))['state']=='timed_out')
        retry=await call(s,'envi_retry_job',{'job_id':timed['job_id'],'idempotency_key':'retry','timeout_sec':90})
        check('retry_new_job',retry['retry_of']==timed['job_id'] and (await wait(s,retry))['state']=='succeeded')
        await call(s,'envi_retry_job',{'job_id':retry['job_id'],'idempotency_key':'retry2'},error=True)
        check('retry_kept_history',(await call(s,'envi_job_status',{'job_id':timed['job_id']}))['state']=='timed_out')
        fail=await call(s,'envi_submit_task',{'task_name':'RasterProperties','parameters':{'INPUT_RASTER':{'url':str(RUN/'missing.dat'),'factory':'URLRaster'}},'idempotency_key':'failure'})
        check('engine_error_persisted',(await wait(s,fail))['state']=='failed')
        listing=await call(s,'envi_list_jobs',{'limit':2})
        check('pagination',len(listing['jobs'])==2 and listing['next_offset']==2)

if __name__=='__main__':
    completed = False
    try:
        asyncio.run(main())
        completed = True
    finally:
        report={'checks':checks,'passed':completed and bool(checks) and all(c['passed'] for c in checks),
                'method':'real MCP SDK stdio + installed ENVI', 'current_chat_tools_reloaded':False,
                'envi_gui_verified':False,'events':events}
        (RUN/'report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
        print('Evidence:',RUN,flush=True)
