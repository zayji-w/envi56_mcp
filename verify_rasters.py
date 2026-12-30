"""End-to-end stdio tests, synthetic UTM data and optional local QuickBird example."""
from __future__ import annotations
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
import numpy as np
import rasterio as rio
from rasterio.transform import from_origin
import shapefile

ROOT = Path(__file__).resolve().parent
RUN = ROOT/'validation'/('raster_'+uuid4().hex[:10])
RUN.mkdir(parents=True)
report = dict(passed=False, checks=[], calls=[], method='MCP stdio + ENVI 5.6 + independent pixel comparisons')


def check(label, ok):
    report['checks'].append({'name':label,'passed':bool(ok)})
    print('PASS' if ok else 'FAIL',label,flush=True)
    if not ok:
        raise AssertionError(label)


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def fixture(name, left=500000, increment=0):
    out = RUN/name
    values = np.stack([np.arange(120).reshape(10,12)+(i+1)*1000+increment for i in range(4)]).astype('int16')
    values[:,0,0] = -9999
    with rio.open(out,'w',driver='ENVI',width=12,height=10,count=4,dtype='int16',crs='EPSG:32650',
                  transform=from_origin(left,3500000,10,10),nodata=-9999) as ds:
        ds.write(values)
        ds.descriptions=('blue','green','red','nir')
        ds.update_tags(ns='ENVI',wavelength='{490,560,665,842}',wavelength_units='Nanometers')
    return str(out),values


def path(name):
    return str(RUN/name)


def read(name):
    with rio.open(RUN/name) as src:
        return src.read()


def geometry():
    corners = [[500010,3499990],[500050,3499990],[500050,3499980],[500020,3499980],
               [500020,3499950],[500010,3499950],[500010,3499990]]
    with shapefile.Writer(path('roi.shp'),shapeType=shapefile.POLYGON) as shp:
        shp.field('id','N')
        shp.poly([corners])
        shp.record(1)
    (RUN/'roi.prj').write_text(rio.CRS.from_epsg(32650).to_wkt())
    obj = {'type':'Polygon','coordinates':[corners],'crs':{'type':'name','properties':{'name':'EPSG:32650'}}}
    (RUN/'roi.geojson').write_text(json.dumps(obj))


async def test(s):
    async def call(name, error=False, **params):
        started=time.perf_counter()
        r=await s.call_tool('envi_'+name,params)
        value = r.content[0].text
        report['calls'].append(dict(name=name,params=params,error=r.is_error,
            seconds=round(time.perf_counter()-started,4),result=value if r.is_error else json.loads(value)))
        if error:
            check('reject_'+name,r.is_error)
            return
        if r.is_error:
            raise RuntimeError(f'{name}: {value}')
        return json.loads(value)

    async def wait(job):
        for _ in range(300):
            info=await call('job_status',job_id=job['job_id'])
            if info['state']=='succeeded':
                return info
            if info['state'] not in ('queued','running'):
                raise RuntimeError(info)
            await asyncio.sleep(.3)
        raise TimeoutError(job)

    tools=await s.list_tools()
    report['tools']=[t.name for t in tools.tools]
    check('48_tools',len(set(report['tools']))==48)
    status=await call('status')
    check('startup_no_engine',status['version']=='0.8.0' and status['engine_invocations_this_session']==0)
    src,values=fixture('src.dat')
    adjacent,right=fixture('right.dat',500120,500)
    shifted,_=fixture('shift.dat',500005)
    other,other_values=fixture('other.dat',500000,20)
    geometry()
    classes=np.array([[0,4,3,8,9,10]]*5,dtype='uint8')
    with rio.open(path('scl.tif'),'w',driver='GTiff',width=6,height=5,count=1,dtype='uint8',
                  crs='EPSG:32650',transform=from_origin(500000,3500000,20,20),nodata=0) as ds:
        ds.write(classes,1)
    protected={f:digest(f) for f in RUN.iterdir() if f.is_file() and f.suffix not in ('.log',)}
    info=await call('describe_raster',path=src)
    check('metadata',info['epsg']==32650 and info['wavelengths']==[490,560,665,842] and info['nodata']==-9999)
    compare=await call('check_alignment',paths=[src,other,shifted])
    check('half_pixel_shift',not compare['aligned'] and compare['comparisons'][0]['aligned']
          and 'transform' in compare['comparisons'][1]['differences'])
    stats=(await call('raster_statistics',input_path=src,bands=[3],histogram_bins=7))['result']['statistics'][0]
    good=values[2].ravel()[1:]
    check('masked_stats_histogram',stats['valid_pixels']==119 and sum(stats['histogram']['counts'])==119 and
          abs(stats['mean']-good.mean())<1e-8 and abs(stats['stddev']-good.std())<1e-8)
    await call('resample',input_path=src,output_path=path('coarse.dat'),resolution=20)
    check('20m_reference',(await call('check_alignment',paths=[path('scl.tif'),path('coarse.dat')]))['aligned'])
    check('nearest_pixels',np.array_equal(read('coarse.dat'),values[:,1::2,1::2]))
    await call('resample',input_path=path('coarse.dat'),output_path=path('back.tif'),method='bilinear',reference_path=src)
    check('reference_grid',(await call('check_alignment',paths=[src,path('back.tif')]))['aligned'])
    await call('cloud_mask',input_path=path('scl.tif'),output_path=path('mask.tif'),method='classes',
               reference_path=src,excluded_classes=[3,8,9,10])
    expected=np.repeat(np.repeat(np.where(classes==0,255,np.isin(classes,[3,8,9,10])),2,axis=0),2,axis=1)
    check('class_mask_counts_and_grid',np.array_equal(read('mask.tif')[0],expected))
    await call('cloud_mask',input_path=path('scl.tif'),output_path=path('applied.tif'),method='classes',
               reference_path=src,excluded_classes=[3,8,9,10],apply_to_reference=True)
    check('mask_application',np.array_equal(read('applied.tif'),np.where(expected==0,values,-9999)))
    for ext in ('shp','geojson'):
        await call('clip_raster',input_path=src,mask_path=path('roi.'+ext),output_path=path(ext+'.tif'))
        clipped=read(ext+'.tif')
        check(ext+'_polygon',clipped.shape==(4,4,4) and np.all(clipped[:,1:,1:]==-9999)
              and np.array_equal(clipped[:,0],values[:,1,1:5]))
    manual={'nir':4,'red':3}
    await call('spectral_index',index='NDVI',bands=manual,input_path=src,output_path=path('manual.tif'))
    ndvi=(values[3].astype('float64')-values[2])/(values[3].astype('float64')+values[2])
    ndvi[0,0]=-9999
    check('explicit_ndvi',np.allclose(read('manual.tif')[0],ndvi))
    await call('colorize_raster',input_path=path('manual.tif'),output_path=path('rgb.tif'),
               minimum=-.2,maximum=.8,palette='vegetation')
    rgb=read('rgb.tif')
    check('colorized_and_source_preserved',rgb.shape==(3,10,12) and np.all(rgb[:,0,0]==0)
          and np.all(rgb[:,1:,:]>0) and np.allclose(read('manual.tif')[0],ndvi))
    await call('spectral_index',index='EVI',bands={**manual,'blue':1},scale=.0001,
               input_path=src,output_path=path('evi.dat'))
    check('evi_scaled',np.isclose(read('evi.dat')[0,0,1],2.5*.1/(.4001+6*.3001-7.5*.1001+1)))
    await call('band_math',input_path=src,output_path=path('math.dat'),expression='(B4-B3)/(B4+B3)')
    check('band_math',np.allclose(read('math.dat')[0],ndvi))
    await call('band_math',input_path=src,output_path=path('divzero.dat'),expression='B3/(B4/(B1-B1))')
    check('divide_by_zero',np.all(read('divzero.dat')==-9999))
    await call('band_math',True,input_path=src,output_path=path('reject.tif'),expression='sum(B1)')
    await call('spectral_index',True,input_path=src,index='NDVI',bands={'nir':9,'red':3},output_path=path('reject.tif'))
    await call('layer_stack',True,input_paths=[src,shifted],output_path=path('reject.dat'))
    await call('clip_raster',True,input_path=src,window=[1,1,4,4],output_path=src)
    check('no_invalid_output',not (RUN/'reject.tif').exists() and not (RUN/'reject.dat').exists())
    check('local_no_engine',(await call('status'))['engine_invocations_this_session']==0)

    clip_args=dict(input_path=src,output_path=path('clip.dat'),bounds=[500020,3499920,500080,3499980],
                   bands=[3,4],idempotency_key='utm-clip')
    job=await call('clip_raster',**clip_args)
    second=await call('raster_statistics',input_path=path('clip.dat'),idempotency_key='queued-stats')
    done=await wait(job)
    queued=await wait(second)
    check('fifo_dependency',queued['started_at']>=done['finished_at'] and
          queued['result']['statistics'][0]['valid_pixels']==36)
    check('async_envi_subset',done['result']['envi_task']=='SubsetRaster' and
          done['output_validation'][0]['valid'] and np.array_equal(read('clip.dat'),values[2:,2:8,2:8]))
    check('typed_replay',(await call('clip_raster',**clip_args))['job_id']==job['job_id'])
    await call('spectral_index',index='NDVI',input_path=src,output_path=path('native.dat'))
    native=read('native.dat')[0]
    check('envi_spectral_index',np.allclose(native.ravel()[1:],ndvi.ravel()[1:]) and native[0,0]<-1e30)
    await call('layer_stack',input_paths=[src,other],output_path=path('stack.dat'))
    check('envi_band_order',np.array_equal(read('stack.dat'),np.concatenate([values,other_values])))
    await call('mosaic',input_paths=[src,adjacent],output_path=path('mosaic.tif'))
    check('envi_mosaic',np.array_equal(read('mosaic.tif'),np.concatenate([values,right],axis=2)))
    projected=await call('reproject',input_path=src,epsg=4326,output_path=path('lonlat.dat'))
    check('envi_reproject',projected['result']['envi_task']=='ReprojectRaster' and
          np.count_nonzero(read('lonlat.dat')!=-9999)>0)
    await call('reproject',input_path=path('lonlat.dat'),reference_path=src,output_path=path('projected.tif'))
    check('reproject_to_reference',(await call('check_alignment',paths=[src,path('projected.tif')]))['aligned'])
    await call('export_raster',input_path=src,output_path=path('export.tif'))
    check('envi_export_geotiff',np.array_equal(read('export.tif'),values))
    await call('export_raster',input_path=path('export.tif'),output_path=path('export_back.dat'))
    check('envi_export_dat',np.array_equal(read('export_back.dat'),values))
    toa=np.random.default_rng(555).random((6,128,128))*.02+np.array([.08,.09,.04,.35,.15,.06])[:,None,None]
    toa[:,20:60,30:70]=.79
    with rio.open(path('toa.dat'),'w',driver='ENVI',width=128,height=128,count=6,dtype='float32',
                  crs='EPSG:32650',transform=from_origin(500000,3500000,30,30)) as ds:
        ds.write(toa.astype('float32'))
        ds.update_tags(ns='ENVI',wavelength='{480,560,660,850,1610,2200}',
                       wavelength_units='Nanometers',reflectance_scale_factor='1')
    fmask=await call('cloud_mask',input_path=path('toa.dat'),output_path=path('fmask.dat'),method='fmask')
    result=read('fmask.dat')
    check('synthetic_fmask',fmask['result']['envi_task']=='CalculateCloudMaskUsingFmask' and
          result.shape==(1,128,128) and result[0,32,50]!=result[0,111,111])
    check('no_staging_paths',not any(b'.envi_mcp_' in f.read_bytes() for f in RUN.glob('*.hdr')))
    check('protected_inputs',all(digest(f)==v for f,v in protected.items()))

    if '--quickbird' in sys.argv:
        sample=Path(os.environ.get('ENVI_TASKENGINE',r'D:\ENVI\ENVI56\IDL88\bin\bin.x86_64\taskengine.exe')).parents[3]/'data'/'qb_boulder_msi'
        original={s:digest(s) for s in [sample,sample.with_suffix('.hdr')]}
        for f in original:
            (RUN/f.name).write_bytes(f.read_bytes())
        qb=path('qb_boulder_msi')
        await call('clip_raster',input_path=qb,window=[250,300,256,256],output_path=path('qbclip.dat'))
        await call('spectral_index',input_path=path('qbclip.dat'),index='NDVI',output_path=path('qbndvi.tif'))
        with rio.open(qb) as ds:
            red,nir=ds.read([3,4],window=rio.windows.Window(250,300,256,256)).astype('float64')
        ok=(red+nir)!=0
        target=read('qbndvi.tif')[0]
        check('quickbird_pixels',ok.sum()>60000 and np.allclose(target[ok],(nir-red)[ok]/(nir+red)[ok],atol=1e-6))
        check('sample_unchanged',all(digest(f)==v for f,v in original.items()))
        report['quickbird_compared_pixels']=int(ok.sum())


async def main():
    env=dict(os.environ,ENVI_MCP_RUNTIME=str(RUN/'runtime'),PYTHONUTF8='1')
    server=StdioServerParameters(command=sys.executable,args=['-u',str(ROOT/'server.py')],env=env)
    with (RUN/'mcp.log').open('w',encoding='utf8') as log:
        start=time.perf_counter()
        async with stdio_client(server,errlog=log) as (r,w):
            async with ClientSession(r,w,read_timeout_seconds=180) as s:
                init=await s.initialize()
                report.update(version=init.server_info.version,handshake_sec=round(time.perf_counter()-start,4))
                await test(s)
                report['passed']=True


if __name__=='__main__':
    try:
        asyncio.run(main())
    finally:
        (RUN/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(RUN/'report.json',flush=True)
