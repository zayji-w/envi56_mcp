"""Integration test against an ENVI 5.6 desktop, using only temporary, owned layers."""
from __future__ import annotations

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
import shapefile
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT=Path(__file__).resolve().parent
RUN=ROOT/'validation'/('desktop_'+uuid4().hex[:10])
REPORT=dict(passed=False,checks=[],calls=[])
TOKEN=RUN.name


def check(name,condition):
    REPORT['checks'].append(dict(name=name,passed=bool(condition)))
    print('PASS' if condition else 'FAIL',name,flush=True)
    if not condition:
        raise AssertionError(name)


def fixture():
    path=RUN/'test.dat'
    y,x=np.indices((128,128))
    values=np.stack([x*2,y*2,(127-x)*2,(127-y)*2]).astype('uint16')
    with rio.open(path,'w',driver='ENVI',width=128,height=128,count=4,dtype='uint16',
                  crs='EPSG:32650',transform=rio.transform.from_origin(500000,3500000,10,10)) as ds:
        ds.write(values)
        ds.update_tags(ns='ENVI',default_bands='{3,2,1}',wavelength='{490,560,665,842}',wavelength_units='Nanometers')
    poly=[[500080,3499920],[500600,3499920],[500600,3499400],[500080,3499400],[500080,3499920]]
    shp=RUN/'test_vec.shp'
    with shapefile.Writer(str(shp),shapeType=shapefile.POLYGON) as w:
        w.field('id','N')
        w.poly([poly])
        w.record(1)
    shp.with_suffix('.prj').write_text(rio.CRS.from_epsg(32650).to_wkt())
    return path,shp,poly


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


@asynccontextmanager
async def client():
    srv=StdioServerParameters(command=sys.executable,args=['-u',str(ROOT/'server.py')],
                              env={**os.environ,'PYTHONUTF8':'1'})
    with (RUN/'mcp.log').open('a',encoding='utf8') as log:
        async with stdio_client(srv,errlog=log) as (r,w):
            async with ClientSession(r,w,read_timeout_seconds=120) as s:
                init=await s.initialize()
                REPORT['server_version']=init.server_info.version
                async def call(name,/,reject=False,**args):
                    start=time.monotonic()
                    res=await s.call_tool('envi_'+name,args)
                    body=res.content[0].text if res.is_error else json.loads(res.content[0].text)
                    REPORT['calls'].append(dict(tool=name,arguments=args,result=body,error=res.is_error,
                                                elapsed_sec=round(time.monotonic()-start,4)))
                    if reject:
                        check('reject_'+name,res.is_error)
                        return body
                    if res.is_error:
                        raise RuntimeError(f'{name}: {body}')
                    return body
                yield call


async def wait(call,job_id):
    for _ in range(360):
        result=await call('job_status',job_id=job_id)
        if (result['state'] not in ('queued','running') and
                result.get('display',{}).get('state') not in ('pending','opening')):
            return result
        await asyncio.sleep(.25)
    raise TimeoutError(job_id)


async def view(call,tgt):
    state=await call('view_state',session_id=tgt['session_id'])
    return next(v for v in state['views'] if v['view_id']==tgt['view_id'])


async def cleanup(call,tgt):
    state=await view(call,tgt)
    for layer in state['layers']:
        path=layer.get('path')
        if not path or Path(path).parent!=RUN:
            continue
        for child in layer.get('rois',[]):
            await call('remove_layer',**tgt,layer_id=child['layer_id'])
        await call('remove_layer',**tgt,layer_id=layer['layer_id'])


async def controls(call,tgt,src,shp,polygon):
    data=await call('open_raster',**tgt,path=str(src))
    first=data['layer']['layer_id']
    await call('set_raster_display',True,**tgt,layer_id=first,bands=[5,2,1])
    reason=await call('set_raster_display',True,**tgt,layer_id=first,bands=[1,2])
    check('explains_bad_bands','three RGB bands' in reason)
    await call('set_raster_display',True,**tgt,layer_id=first,contrast=101)
    await call('rename_layer',True,session_id=tgt['session_id'],view_id='v9999999999',layer_id=first,name='wrong')
    check('unchanged_after_invalid_request',(await view(call,tgt))['layers'][0]['layer_id']==first)
    style=await call('set_raster_display',**tgt,layer_id=first,bands=[4,3,2],stretch='linear 2%',transparency=10)
    alt=style['layer']['layer_id']
    check('false_color_new_layer',style['created'] and style['verified'] and first!=alt and
          style['layer']['bands']==[4,3,2] and style['layer']['transparency']==10)
    old=next(l for l in (await view(call,tgt))['layers'] if l['layer_id']==first)
    check('source_preserved',not old['visible'] and old['bands']!=[4,3,2])
    restyle=await call('set_raster_display',**tgt,layer_id=alt,bands=[4,3,2],stretch='linear 5%',transparency=0)
    check('in_place_stretch',not restyle['created'] and restyle['layer']['layer_id']==alt)
    tone=await call('set_raster_display',**tgt,layer_id=alt,brightness=55,contrast=35)
    check('brightness_contrast',tone['layer']['brightness']==55 and tone['layer']['contrast']==35)
    renamed=await call('rename_layer',**tgt,layer_id=alt,name='近红外合成')
    check('rename_chinese',renamed['layer']['name']=='近红外合成' and src.is_file())
    mono=await call('set_raster_display',**tgt,layer_id=alt,bands=[2])
    check('gray_single_band',mono['layer']['bands']==[2])
    await call('remove_layer',**tgt,layer_id=mono['layer']['layer_id'])
    await call('set_layer_visibility',session_id=tgt['session_id'],layer_id=alt,visible=True)
    await call('zoom_to_layer',session_id=tgt['session_id'],layer_id=alt)
    vector=await call('open_vector',**tgt,path=str(shp))
    vl=vector['layer']['layer_id']
    check('vector_uri',Path(vector['layer']['path'])==shp)
    check('vector_reused',(await call('open_vector',**tgt,path=str(shp)))['reused'])
    styled=await call('set_vector_style',**tgt,layer_id=vl,color=[255,238,112],thickness=3,
                      transparency=25,fill=True,fill_color=[15,161,201])
    check('vector_style',styled['verified'] and styled['layer']['fill'])
    await call('set_vector_style',True,**tgt,layer_id=vl,color=[-1,0,0])
    for direction in ('down','bottom','up','top'):
        check('layer_order_'+direction,(await call('move_layer',**tgt,layer_id=vl,direction=direction))['verified'])
    await call('create_roi',True,**tgt,layer_id=alt,name='outside',coordinates='pixel',
               points=[[1000,1000],[1010,1000],[1000,1030]])
    region=await call('create_roi',**tgt,layer_id=alt,name='样区一',points=polygon[:-1],
                      coordinates='map',color=[251,130,32])
    rid=region['layer']['layer_id']
    check('map_roi_count',region['pixel_count']==52**2 and region['layer']['color']==[251,130,32])
    await call('remove_layer',True,**tgt,layer_id=alt)
    pixel=await call('create_roi',**tgt,layer_id=alt,name='two',coordinates='pixel',geometry='pixels',
                     points=[[70,75],[55,86]])
    check('pixel_roi_count',pixel['pixel_count']==2)
    area=await call('create_roi',**tgt,layer_id=alt,name='square',coordinates='pixel',
                    points=[[80,50],[80,60],[90,60],[90,50]])
    check('pixel_polygon_count',area['pixel_count']==100)
    await call('set_layer_visibility',session_id=tgt['session_id'],layer_id=rid,visible=False)
    rois=await call('list_rois',**tgt,layer_id=alt)
    check('native_roi_visibility',len(rois['rois'])==3 and any(not item['visible'] and item['layer_id']==rid
          for item in rois['rois']))
    xml=RUN/'training.xml'
    saved=await call('save_roi',**tgt,layer_id=rid,output_path=str(xml))
    check('roi_xml',saved['verified'] and xml.is_file())
    await call('save_roi',True,**tgt,layer_id=rid,output_path=str(xml))
    await call('remove_layer',**tgt,layer_id=rid)
    reopened=await call('open_roi',**tgt,layer_id=alt,path=str(xml))
    check('roi_roundtrip',reopened['pixel_count']==52**2 and reopened['layer']['name']=='样区一')
    await call('remove_layer',True,**tgt,layer_id=rid)
    for ext in ['png','tif']:
        path=RUN/('view.'+ext)
        exported=await call('export_view',**tgt,output_path=str(path))
        with rio.open(path) as ds:
            check('display_export_'+ext,ds.width==exported['width'] and ds.height==exported['height'] and
                  ds.count>=3 and np.ptp(ds.read(1))>0)
        before=digest(path)
        await call('export_view',True,**tgt,output_path=str(path))
        check('protect_export_'+ext,digest(path)==before)
    await cleanup(call,tgt)


async def main():
    src,shp,polygon=fixture()
    protected={p:digest(p) for p in RUN.iterdir() if p.is_file()}
    async with client() as call:
        launch=await call('launch',wait_seconds=60)
        check('bridge_v07',launch.get('ready') and launch['bridge'].get('bridge_version')=='0.7.0')
        sid=launch['session_id']
        state=await call('view_state',session_id=sid)
        current=state['views'][state['current_view_index']]
        original=[l['layer_id'] for l in current['layers']]
        tgt=dict(session_id=sid,view_id=current['view_id'])
        REPORT['target']=tgt
        await controls(call,tgt,src,shp,polygon)
        output=RUN/'clip.dat'
        job=await call('clip_raster',input_path=str(src),output_path=str(output),
                       window=[10,10,96,96],idempotency_key=TOKEN+'_clip')
        registration=await call('open_job_output',**tgt,job_id=job['job_id'])
        check('registered_while_running',registration['display']['state']=='pending')
        also=await call('open_job_output',**tgt,job_id=job['job_id'])
        check('schedule_idempotent',registration['display']['request_id']==also['display']['request_id'])
    async with client() as call:
        done=await wait(call,job['job_id'])
        check('display_survives_disconnect',done['state']=='succeeded' and done['display']['state']=='shown'
              and done['display']['verified'])
        again=await call('open_job_output',**tgt,job_id=job['job_id'])
        check('job_display_reused',again['display']['reused'] and
              again['display']['layer_id']==done['display']['layer_id'])
        await call('open_job_output',True,**tgt,job_id=job['job_id'],output_index=3)
        await call('remove_layer',**tgt,layer_id=again['display']['layer_id'])
        os.utime(output,ns=(output.stat().st_atime_ns,output.stat().st_mtime_ns+2_000_000_000))
        changed=await call('open_job_output',True,**tgt,job_id=job['job_id'])
        check('explains_changed_raster','changed since verification' in changed)
        check('changed_output_refused',(await call('job_status',job_id=job['job_id']))['state']=='succeeded')
        queued=await call('clip_raster',input_path=str(src),output_path=str(RUN/'unshown.dat'),
                          window=[0,0,64,64],idempotency_key=TOKEN+'_cancel_display')
        await call('open_job_output',**tgt,job_id=queued['job_id'])
        await call('cancel_job_display',job_id=queued['job_id'])
        finished=await wait(call,queued['job_id'])
        check('display_cancel_keeps_result',finished['state']=='succeeded' and finished['display']['state']=='cancelled')
        check('all_test_layers_removed',[l['layer_id'] for l in (await view(call,tgt))['layers']]==original)
        check('source_hashes',all(digest(p)==h for p,h in protected.items()))
    REPORT['passed']=True


if __name__=='__main__':
    RUN.mkdir(parents=True)
    try:
        asyncio.run(main())
    except BaseException as exc:
        REPORT['error']=str(exc)
        if REPORT.get('target'):
            async def restore():
                async with client() as call:
                    await cleanup(call,REPORT['target'])
            asyncio.run(restore())
        raise
    finally:
        (RUN/'report.json').write_text(json.dumps(REPORT,ensure_ascii=False,indent=2),encoding='utf8')
        print('Evidence:',RUN)
