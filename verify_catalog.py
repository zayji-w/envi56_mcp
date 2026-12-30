"""Reproduce catalog expiry without modifying the production metadata file."""
import asyncio
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT=Path(__file__).resolve().parent
RUN=ROOT/'validation'/('catalog_'+uuid4().hex[:10])
report=dict(passed=False,checks=[],calls=[])


def check(name,ok):
    print(name,bool(ok),flush=True)
    report['checks'].append(dict(name=name,passed=bool(ok)))
    assert ok,name


async def main():
    runtime=RUN/'runtime'
    runtime.mkdir()
    params=StdioServerParameters(command=sys.executable,args=['-u',str(ROOT/'server.py')],
        env=dict(os.environ,PYTHONUTF8='1',ENVI_MCP_RUNTIME=str(runtime),
                 ENVI_MCP_CACHE_TTL_SEC='86400', ENVI_MCP_STALE_GRACE_SEC='604800'))
    cache=runtime/'metadata-cache.json'
    seed=ROOT/'runtime'/'metadata-cache.json'
    if seed.exists():
        cache.write_bytes(seed.read_bytes())
    with (RUN/'mcp.log').open('w',encoding='utf8') as log:
        async def call(client,tool,**kwargs):
            start=time.perf_counter()
            result=await client.call_tool('envi_'+tool,kwargs)
            elapsed=round(time.perf_counter()-start,5)
            raw=result.content[0].text
            if result.is_error:
                raise RuntimeError(raw)
            body=json.loads(raw)
            report['calls'].append(dict(name=tool,elapsed_sec=elapsed,cache=body.get('cache')))
            return body

        if not cache.exists():
            async with stdio_client(params,errlog=log) as (r,w):
                async with ClientSession(r,w,read_timeout_seconds=180) as client:
                    await client.initialize()
                    await call(client,'list_tasks',refresh=True)
        obj=json.loads(cache.read_text(encoding='utf8'))
        obj['created_at']=time.time()-90000
        # This synthetic alias must never be accepted for execution.
        obj['definitions']['StaleOnly']={'name':'StaleOnly','parameters':[]}
        cache.write_text(json.dumps(obj),encoding='utf8')
        start=time.perf_counter()
        async with stdio_client(params,errlog=log) as (r,w):
            async with ClientSession(r,w,read_timeout_seconds=180) as client:
                init=await client.initialize()
                report['handshake_sec']=round(time.perf_counter()-start,4)
                report['version']=init.server_info.version
                quick=await call(client,'status')
                check('quick_never_launches',not quick['engine_invocations_this_session'] and quick['cache']['stale'])
                a=await call(client,'list_tasks',keyword='Subset')
                report['first_stale_ms']=round(report['calls'][-1]['elapsed_sec']*1000,2)
                check('stale_marked_nonblocking',a['cache']['stale'] and a['cache']['refreshing']
                      and 'SubsetRaster' in a['tasks'] and report['first_stale_ms']<1000)
                info=await call(client,'task_info',task_name='SubsetRaster')
                check('can_read_during_refresh',info['name']=='SubsetRaster' and info['cache']['refreshing'])
                result=await client.call_tool('envi_run_task',{'task_name':'StaleOnly','parameters':{}})
                check('stale_task_not_executed',result.is_error and 'Unknown task' in result.content[0].text)
                current=await call(client,'status')
                check('exactly_one_engine_invocation',current['engine_invocations_this_session']==1)
                check('fresh_after_background_update',not current['cache']['stale'] and
                      not current['cache']['refreshing'] and current['task_count']==a['installed_total']-1)
                await call(client,'list_tasks',keyword='Subset')
                report['hot_ms']=round(report['calls'][-1]['elapsed_sec']*1000,2)
                print('handshake',report['handshake_sec'],'stale_ms',report['first_stale_ms'],'hot_ms',report['hot_ms'])
        report['passed']=True


if __name__=='__main__':
    RUN.mkdir(parents=True)
    try:
        asyncio.run(main())
    finally:
        (RUN/'report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
        print('Evidence:',RUN)
