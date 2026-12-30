"""One typed job, one guarded destination. Publish only after checking the staged raster."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import tempfile

import numpy as np
import rasterio as rio
from rasterio.shutil import copy as copy_raster

from output_guard import output_paths, validate_outputs
from raster_io import grid, grid_differences, local_file, metadata
from raster_local import (checked_nodata, class_mask, clip_window, north_up, polygon_clip,
                          preserve_bands, warp, writer)
from raster_math import band_ids, calculate_tiles, index_expression, statistics
from raster_math import colorize

METHODS = {'nearest':'Nearest Neighbor', 'bilinear':'Bilinear', 'cubic':'Cubic Convolution'}


def url(path):
    return dict(factory='URLRaster', url=str(local_file(path)))


def combine(name, p, stack):
    paths = p['input_paths']
    if not 2 <= len(paths) <= 128:
        raise ValueError('Supply 2..128 raster paths')
    files = [stack.enter_context(rio.open(local_file(path))) for path in paths]
    first = files[0]
    expected = grid(first, include_bands=False)
    mosaic = name == 'mosaic'
    if mosaic:
        north_up(first)
        expected['bands'] = first.count
    elif not first.crs:
        raise ValueError('Missing CRS for band stacking')
    for other in files[1:]:
        if set(first.dtypes+other.dtypes) != {first.dtypes[0]}:
            raise ValueError('All input rasters must have the same data type')
        current = grid(other)
        if mosaic:
            north_up(other)
            diff = ~first.transform @ other.transform
            if max(abs(diff.a-1)*other.width,abs(diff.e-1)*other.height,abs(diff.c-round(diff.c)),
                   abs(diff.f-round(diff.f))) > 1e-6:
                raise ValueError('Mosaic inputs must share a grid lattice and resolution')
            current.update(width=first.width,height=first.height,transform=expected['transform'])
        issues = grid_differences(expected,current)
        if issues:
            raise ValueError(f'Incompatible inputs ({", ".join(issues)}). Align first: {other.name}')
    params = dict(INPUT_RASTERS=[url(f.name) for f in files])
    if not mosaic:
        expected['bands'] = sum(f.count for f in files)
        return 'BuildBandStack',params,expected
    v = checked_nodata(first.nodata if p['nodata'] is None else p['nodata'],first.dtypes[0],True)
    params.update(DATA_IGNORE_VALUE=v,BACKGROUND=v)
    left,bottom = min(f.bounds.left for f in files),min(f.bounds.bottom for f in files)
    right,top = max(f.bounds.right for f in files),max(f.bounds.top for f in files)
    dx,dy = first.res
    expected.update(width=round((right-left)/dx),height=round((top-bottom)/dy),
                    transform=[dx,0,left,0,-dy,top],nodata=v)
    return 'BuildMosaicRaster',params,expected


def cloud_parameters(p):
    if p['apply_to_reference'] or p['nodata'] is not None:
        raise ValueError('Mask application is available in classes mode only')
    if p['excluded_classes'] is not None or p['reference_path'] or not 1<=p['kernel_size']<=65535 or not 0<=p['cloud_threshold']<=100:
        raise ValueError('Fmask needs a positive kernel size, threshold 0..100 and no class mask options')
    params = dict(KERNEL_SIZE=p['kernel_size'],CLOUD_THRESHOLD=p['cloud_threshold'])
    if p['method']=='product':
        if p['thermal_path'] or p['cirrus_path']:
            raise ValueError('Use fmask to supply separate thermal and cirrus inputs')
        params['INPUT_RASTERS']=[url(p['input_path'])]
        return 'CalculateCloudMaskForProduct',params
    params['INPUT_REFLECTANCE_RASTER']=url(p['input_path'])
    if p['thermal_path']:
        params['INPUT_BRIGHTNESS_TEMPERATURE_RASTER']=url(p['thermal_path'])
    if p['cirrus_path']:
        params['INPUT_CIRRUS_RASTER']=url(p['cirrus_path'])
    return 'CalculateCloudMaskUsingFmask',params


def compute(name, p, out, native):
    """Return the expected grid separately from the output readback."""
    if name in ('layer_stack','mosaic'):
        with ExitStack() as stack:
            task,params,expected = combine(name,p,stack)
        native(task,params)
        return expected, {}
    if name=='cloud_mask' and p['method']!='classes':
        task,params = cloud_parameters(p)
        native(task,params)
        return {'bands':1}, {'encoding':'ENVI native cloud mask'}
    path = local_file(p['input_path'])
    with rio.open(path) as src:
        if any(np.dtype(d).kind not in 'uif' for d in src.dtypes):
            raise ValueError('Use real-valued input bands')
        params = dict(INPUT_RASTER=url(path))
        expected = grid(src)
        if name=='colorize_raster':
            band_ids(src,[p['band']])
            with writer(out,src,count=3,dtype='uint8',nodata=0) as dst:
                details=colorize(src,dst,p)
            expected.update(nodata=0,bands=3,dtype='uint8')
            return expected,details
        if name=='clip':
            ids = band_ids(src,p['bands'])
            if p['mask_path'] is not None:
                if p['bounds'] is not None or p['window'] is not None:
                    raise ValueError('Use only one of mask_path, bounds and window')
                return polygon_clip(src,out,p,ids), {'clip':'polygon','bands':ids}
            if p['nodata'] is not None:
                raise ValueError('nodata is for polygon masks only')
            w = clip_window(src,p)
            x,y = int(w.col_off),int(w.row_off)
            params.update(SUB_RECT=[x,y,x+int(w.width)-1,y+int(w.height)-1], BANDS=[b-1 for b in ids])
            expected.update(width=w.width,height=w.height,bands=len(ids))
            if src.crs:
                expected['transform'] = list(src.window_transform(w))[:6]
            native('SubsetRaster',params)
            return expected, {'window':[x,y,w.width,w.height],'bands':ids}
        if name in ('resample','reproject'):
            if name=='reproject' and p.get('epsg') and p['reference_path'] is None and p['resolution'] is None:
                north_up(src)
                target = rio.CRS.from_epsg(p['epsg'])
                value = checked_nodata(src.nodata if p['nodata'] is None else p['nodata'],src.dtypes[0],True)
                params.update(COORD_SYS={'factory':'CoordSys','coord_sys_code':p['epsg']},
                              RESAMPLING=METHODS[p['method']], DATA_IGNORE_VALUE=value)
                native('ReprojectRaster',params)
                return dict(crs=target.to_string(),bands=src.count,nodata=value), {'method':p['method']}
            return warp(src,out,p,name=='reproject'), {'method':p['method']}
        if name=='cloud_mask':
            expected,counts=class_mask(src,out,p)
            if p['apply_to_reference']:
                return expected, {'class_counts':counts,'applied_to':p['reference_path']}
            return expected, {'counts':counts,'encoding':{'0':'retained','1':'excluded','255':'nodata'}}
        if name=='spectral_index' and p['bands'] is None:
            if p['scale'] is not None or p['offset']:
                raise ValueError('For custom scale/offset specify the band mapping')
            if len(metadata(src)['wavelengths']) != src.count:
                raise ValueError('Missing wavelengths. Supply explicit bands, e.g. nir and red.')
            params['INDEX']=p['index'].upper()
            native('SpectralIndex',params)
            expected.pop('nodata')
            expected.update(bands=1)
            return expected, {'index':p['index'],'selection':'ENVI wavelengths'}
        if name in ('band_math','spectral_index'):
            expression = p['expression'] if name=='band_math' else index_expression(src,p)
            nodata = checked_nodata(p.get('nodata',-9999),'float32',True)
            scale = 1. if p.get('scale') is None else p['scale']
            with writer(out,src,count=1,dtype='float32',nodata=nodata) as dst:
                dst.set_band_description(1,p.get('index','Band Math'))
                details = calculate_tiles(src,dst,expression,scale,p.get('offset',0),nodata)
            expected.update(nodata=nodata,bands=1,dtype='float32')
            return expected, details
        if name=='export_raster':
            if src.nodata is not None:
                params['DATA_IGNORE_VALUE']=checked_nodata(src.nodata,src.dtypes[0])
            native('ExportRasterToENVI' if out.suffix.lower()=='.dat' else 'ExportRasterToTIFF',params)
            expected.update(dtype=src.dtypes[0])
            return expected, {}
    raise ValueError(f'Unknown raster operation: {name}')


def publish(folder, staged, target, params):
    output_paths(params)
    files = [f for f in folder.iterdir() if f.is_file()]
    if any(not f.name.startswith(staged.stem + '.') for f in files):
        raise RuntimeError('Unexpected staged filenames')
    destinations = [(f, target.parent/f.name) for f in files]
    if any(os.path.lexists(path) for _,path in destinations):
        raise FileExistsError('Destination or sidecar was created during processing')
    # Place the data file last. Windows rename refuses to replace existing destinations.
    for source,path in sorted(destinations,key=lambda pair:pair[0]==staged):
        if os.name=='nt':
            source.rename(path)
        else:
            os.link(source,path)


def run(name, p, engine_call):
    if name=='statistics':
        with rio.open(local_file(p['input_path'])) as src:
            if any(np.dtype(d).kind not in 'uif' for d in src.dtypes):
                raise ValueError('Use real-valued input bands')
            return statistics(src,p['bands'],p['histogram_bins']), None

    target = Path(p['OUTPUT_RASTER_URI']).resolve()
    if target.suffix.lower() not in ('.dat','.tif','.tiff'):
        raise ValueError('Use .dat (ENVI) or .tif/.tiff (GeoTIFF)')
    with tempfile.TemporaryDirectory(dir=target.parent,prefix='.envi_mcp_') as d:
        folder = Path(d)
        out = folder / target.name
        result = dict(backend='rasterio_numpy',output_path=str(target))

        def native(task, parameters):
            convert = target.suffix.lower()!='.dat' and task!='ExportRasterToTIFF'
            dest = out
            if convert:
                work = folder / 'native'
                work.mkdir()
                dest = work/'intermediate.dat'
            engine_call(task,{**parameters,'OUTPUT_RASTER_URI':str(dest)})
            result.update(backend='ENVI',envi_task=task)
            if convert:
                with rio.open(dest) as src:
                    copy_raster(src,out,driver='GTiff',compress='deflate',tiled=True,BIGTIFF='IF_SAFER')
                    with rio.open(out,'r+') as dst:
                        preserve_bands(src,dst,src.indexes)
                result['format_conversion']='rasterio'
        expected,details = compute(name,p,out,native)
        # GDAL writes the temporary name into ENVI's free-form description.
        hdr = out.with_suffix('.hdr')
        if hdr.is_file():
            raw = hdr.read_bytes()
            clean = raw.replace(str(out).encode('utf-8'),str(target).encode('utf-8'))
            if raw != clean:
                hdr.write_bytes(clean)
        expected['driver'] = 'ENVI' if target.suffix.lower()=='.dat' else 'GTiff'
        check = validate_outputs({'OUTPUT_RASTER_URI':str(out)},expected)[0]
        if not check['valid']:
            raise ValueError(check['error'])
        publish(folder,out,target,p)
        result.update(details)
        result['outputParameters']={'OUTPUT_RASTER':dict(factory='URLRaster',url=str(target))}
        return result, expected
