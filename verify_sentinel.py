"""Real Sentinel-2 L2A window test. --download reads only small public COG windows."""
import asyncio
import hashlib
import os
import json
from pathlib import Path
import sys
from uuid import uuid4

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
import numpy as np
import rasterio as rio
from rasterio.windows import Window

ROOT=Path(__file__).resolve().parent
DISPLAY='--display' in sys.argv
WORKFLOW=DISPLAY or '--workflow' in sys.argv
SCENE='S2A_50RNU_20210928_0_L2A'
BASE='https://sentinel-cogs.s3.us-west-2.amazonaws.com/sentinel-s2-l2a-cogs/50/R/NU/2021/9/'+SCENE+'/'
CACHE=ROOT/'validation'/SCENE
RUN=ROOT/'validation'/('sentinel_'+uuid4().hex[:10])
report=dict(passed=False,scene=SCENE,source=BASE,description='Modified Copernicus Sentinel data 2021',
            checks=[],calls=[],excluded_classes=[3,8,9,10],input_sha256={})


def fixture(band):
    f=CACHE/(band+'.tif')
    if not f.is_file():
        if '--download' not in sys.argv:
            raise ValueError('Supply --download for the initial public COG window fetch')
        ratio=1 if band=='SCL' else 2
        w=Window(1024*ratio,2048*ratio,256*ratio,256*ratio)
        with rio.Env(GDAL_DISABLE_READDIR_ON_OPEN='EMPTY_DIR',GDAL_HTTP_TIMEOUT=25,
                     CPL_VSIL_CURL_ALLOWED_EXTENSIONS='.tif', GDAL_HTTP_CONNECTTIMEOUT=12):
            with rio.open(BASE+band+'.tif') as ds:
                pixels=ds.read(1,window=w)
                with rio.open(f,'w',driver='GTiff',width=w.width,height=w.height,count=1,dtype=ds.dtypes[0],
                              transform=ds.window_transform(w),crs=ds.crs,nodata=ds.nodata) as target:
                    target.write(pixels,1)
    report['input_sha256'][f.name]=hashlib.sha256(f.read_bytes()).hexdigest()
    return str(f)


def check(name,value):
    report['checks'].append(dict(name=name,passed=bool(value)))
    print(name,bool(value),flush=True)
    assert value,name


async def main():
    red,nir,scl=[fixture(b) for b in ('B04','B08','SCL')]
    stack=str(RUN/'B04_B08.dat')
    ndvi=str(RUN/'ndvi.tif')
    final=str(RUN/'ndvi_masked.tif')
    with (RUN/'stdio.log').open('w',encoding='utf8') as log:
        env={'PYTHONUTF8':'1'}
        if 'ENVI_TASKENGINE' in os.environ:
            env['ENVI_TASKENGINE']=os.environ['ENVI_TASKENGINE']
        env['ENVI_MCP_RUNTIME']=os.environ.get('ENVI_MCP_RUNTIME',str(ROOT/'runtime')) if DISPLAY else str(RUN/'runtime')
        server=StdioServerParameters(command=sys.executable,args=['-u',str(ROOT/'server.py')],
                                    env=env)
        async with stdio_client(server,errlog=log) as (reader,writer):
            async with ClientSession(reader,writer,read_timeout_seconds=180) as client:
                init=await client.initialize()
                report['version']=init.server_info.version
                async def call(name,/,**args):
                    resp=await client.call_tool(name,args)
                    value=resp.content[0].text
                    report['calls'].append(dict(name=name,arguments=args,
                        response=value if resp.is_error else json.loads(value)))
                    if resp.is_error:
                        raise RuntimeError(value)
                    return json.loads(value)

                check('B04_B08_grid',(await call('envi_check_alignment',paths=[red,nir]))['aligned'])
                check('different_SCL_grid',not (await call('envi_check_alignment',paths=[red,scl]))['aligned'])
                if WORKFLOW:
                    example=json.loads((ROOT/'examples'/'sentinel2.json').read_text(encoding='utf8'))
                    example['scenes'][0]['inputs']=dict(red=red,nir=nir,scl=scl)
                    example['output_dir']=str(RUN)
                    plan=await call('envi_plan_workflow',**example)
                    check('plan_5_steps',plan['total_steps']==5 and not plan['executed'])
                    flow=await call('envi_submit_workflow',**example,idempotency_key=RUN.name)
                    report['workflow_id']=flow['workflow_id']
                    for _ in range(300):
                        await asyncio.sleep(.5)
                        flow=await call('envi_workflow_status',workflow_id=report['workflow_id'])
                        if flow['state'] not in ('queued','running'):
                            break
                    check('workflow_success',flow['state']=='succeeded' and flow['completed_steps']==5)
                    nodes=flow['nodes']
                    check('ENVI_build_stack',nodes[0]['backend']=='ENVI')
                    final=nodes[2]['output_path']
                    applied=await call('envi_job_status',job_id=nodes[2]['job_id'])
                    stats=await call('envi_job_status',job_id=nodes[3]['job_id'])
                    if DISPLAY:
                        session=await call('envi_gui_status')
                        check('one_live_bridge',session['connected'] and len(session['sessions'])==1)
                        sid=session['sessions'][0]['session_id']
                        state=await call('envi_view_state',session_id=sid)
                        view=state['views'][state['current_view_index']]
                        check('empty_demo_view',not view['layers'])
                        tgt=dict(session_id=sid,view_id=view['view_id'])
                        shown=await call('envi_open_job_output',job_id=nodes[4]['job_id'],**tgt)
                        display=shown['display']
                        check('rgb_visible',display['state']=='shown' and display['verified'])
                        await call('envi_rename_layer',**tgt,layer_id=display['layer_id'],
                                   name='Sentinel-2 NDVI  |  2021-09-28  |  MCP 0.8')
                        await call('envi_export_view',**tgt,output_path=str(RUN/'ENVI_view.png'))
                        check('view_saved',(RUN/'ENVI_view.png').stat().st_size>1024)
                else:
                    result=await call('envi_layer_stack',input_paths=[red,nir],output_path=stack)
                    check('ENVI_build_stack',result['result']['backend']=='ENVI')
                    await call('envi_spectral_index',input_path=stack,output_path=ndvi,index='NDVI',
                               bands={'red':1,'nir':2},scale=.0001)
                    applied=await call('envi_cloud_mask',input_path=scl,method='classes',
                        excluded_classes=report['excluded_classes'],reference_path=ndvi,
                        apply_to_reference=True,output_path=final)
                    stats=await call('envi_raster_statistics',input_path=final,histogram_bins=16)
                report['class_counts']=applied['result']['class_counts']
                check('output_grid',(await call('envi_check_alignment',paths=[red,final]))['aligned'])
                report['statistics']=stats['result']['statistics'][0]

    with rio.open(red) as r,rio.open(nir) as n,rio.open(scl) as s,rio.open(final) as out:
        a,b=r.read(1,masked=True).astype('float64'),n.read(1,masked=True).astype('float64')
        c=s.read(1,masked=True)
        exclude=np.ma.getmaskarray(c) | np.isin(c.data,report['excluded_classes'])
        mask=np.ma.getmaskarray(a) | np.ma.getmaskarray(b) | ((a.data+b.data)==0) | exclude.repeat(2,0).repeat(2,1)
        actual=out.read(1,masked=True)
        expected=(b.data[~mask]-a.data[~mask])/(b.data[~mask]+a.data[~mask])
        check('mask_exact',mask.any() and not mask.all() and np.array_equal(mask,np.ma.getmaskarray(actual)))
        report['pixels_checked']=int(mask.size)
        report['max_abs_error']=float(np.abs(expected-actual.data[~mask]).max())
        check('all_valid_ndvi',report['max_abs_error']<1e-6)
        check('statistics_count',report['statistics']['valid_pixels']==int((~mask).sum()))
        check('statistics_mean',abs(report['statistics']['mean']-float(expected.mean()))<1e-6)
        check('protected_files',all(hashlib.sha256((CACHE/n).read_bytes()).hexdigest()==h
                                    for n,h in report['input_sha256'].items()))
    report['passed']=True


if __name__=='__main__':
    RUN.mkdir(parents=True)
    CACHE.mkdir(exist_ok=True)
    try:
        asyncio.run(main())
    finally:
        (RUN/'report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf8')
        print('Evidence:',RUN)
