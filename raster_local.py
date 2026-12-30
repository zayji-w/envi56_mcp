"""Pixel-grid operations that require explicit resolution, alignment or masks."""
from contextlib import ExitStack
import json
import math

import numpy as np
import rasterio as rio
from rasterio.enums import Resampling
from rasterio.features import geometry_mask, geometry_window, is_valid_geom
from rasterio.vrt import WarpedVRT
from rasterio.warp import calculate_default_transform, reproject, transform_geom
from rasterio.windows import Window, from_bounds

from raster_io import grid, local_file
from raster_math import tiles


def north_up(src):
    if not src.crs or src.transform.a <= 0 or src.transform.e >= 0 or src.transform.b or src.transform.d:
        raise ValueError('A georeferenced, north-up raster is required for this operation')


def checked_nodata(value, dtype, required=False):
    if value is None:
        if required:
            raise ValueError('Supply an unused nodata value for background pixels')
        return None
    dt = np.dtype(dtype)
    if not math.isfinite(value):
        raise ValueError('A finite NoData value is required')
    if dt.kind in 'ui':
        if int(value)!=value or not np.iinfo(dt).min <= value <= np.iinfo(dt).max:
            raise ValueError(f'NoData outside {dtype} integer range')
        return int(value)
    if dt.kind!='f' or abs(value)>np.finfo(dt).max:
        raise ValueError(f'NoData outside {dtype} range')
    return float(dt.type(value))


def writer(path, src, *, count=None, dtype=None, transform=None, width=None, height=None,
           crs=None, nodata=None):
    is_envi = path.suffix.lower()=='.dat'
    options = dict(interleave='bsq') if is_envi else dict(compress='deflate', tiled=True, BIGTIFF='IF_SAFER')
    return rio.open(path, 'w', driver='ENVI' if is_envi else 'GTiff',
                    width=width or src.width, height=height or src.height,
                    count=count or src.count, dtype=dtype or src.dtypes[0],
                    transform=transform or src.transform, crs=crs or src.crs, nodata=nodata, **options)


def preserve_bands(src, dst, ids):
    dst.descriptions = tuple(src.descriptions[i-1] for i in ids)
    dst.scales = tuple(src.scales[i-1] for i in ids)
    dst.offsets = tuple(src.offsets[i-1] for i in ids)
    tags = src.tags(ns='ENVI')
    w = tags.get('wavelength','').strip('{} ').split(',')
    if len(w)==src.count and w[0].strip():
        values = [w[i-1].strip() for i in ids]
        if dst.driver == 'ENVI':
            dst.update_tags(ns='ENVI', wavelength='{'+','.join(values)+'}',
                            wavelength_units=tags.get('wavelength_units','Unknown'))
        else:
            for i, value in enumerate(values,1):
                dst.update_tags(i, wavelength=value, wavelength_units=tags.get('wavelength_units','Unknown'))


def clip_window(src, p):
    if sum(p[k] is not None for k in ('bounds','window','mask_path')) != 1:
        raise ValueError('Choose exactly one of bounds, window or mask_path')
    if p['window'] is not None:
        if len(p['window']) != 4:
            raise ValueError('window = [column, row, width, height]')
        x,y,w,h = p['window']
        if min(x,y)<0 or min(w,h)<1 or x+w>src.width or y+h>src.height:
            raise ValueError('Pixel window must be within the input raster')
        return Window(x,y,w,h)
    north_up(src)
    bounds = p['bounds']
    if len(bounds)!=4 or not all(map(math.isfinite,bounds)) or bounds[0]>=bounds[2] or bounds[1]>=bounds[3]:
        raise ValueError('bounds = [xmin,ymin,xmax,ymax] in input CRS')
    raw = from_bounds(*bounds, transform=src.transform)
    x,y = math.floor(raw.col_off+1e-9), math.floor(raw.row_off+1e-9)
    x1,y1 = math.ceil(raw.col_off+raw.width-1e-9), math.ceil(raw.row_off+raw.height-1e-9)
    return Window(x,y,x1-x,y1-y).intersection(Window(0,0,src.width,src.height))


def read_polygons(path, crs):
    path = local_file(path)
    if path.suffix.lower()=='.shp':
        import shapefile
        prj = path.with_suffix('.prj')
        if not prj.exists():
            raise ValueError('Shapefile must include a .prj file')
        source = rio.CRS.from_wkt(prj.read_text(encoding='utf-8-sig'))
        with shapefile.Reader(str(path)) as reader:
            shapes = [s.__geo_interface__ for s in reader.iterShapes() if s.shapeType]
    elif path.suffix.lower() in ('.geojson','.json'):
        obj = json.loads(path.read_text(encoding='utf-8-sig'))
        name = (obj.get('crs') or {}).get('properties',{}).get('name')
        source = rio.CRS.from_user_input(name or 'EPSG:4326')
        shapes = [f['geometry'] for f in obj['features']] if obj['type']=='FeatureCollection' else [obj.get('geometry',obj)]
    else:
        raise ValueError('Use a polygon shapefile or GeoJSON')
    if not shapes or any(not s or s.get('type') not in ('Polygon','MultiPolygon') or
                         not is_valid_geom(s) for s in shapes):
        raise ValueError('Expected nonempty polygon geometries')
    if crs!=source:
        shapes = [transform_geom(source,crs,g) for g in shapes]
    return shapes


def polygon_clip(src, out, p, ids):
    north_up(src)
    shapes = read_polygons(p['mask_path'],src.crs)
    area = geometry_window(src,shapes)
    value = checked_nodata(src.nodata if p['nodata'] is None else p['nodata'],src.dtypes[0],True)
    transform = src.window_transform(area)
    inside = 0
    with writer(out,src,count=len(ids),transform=transform,width=area.width,height=area.height,nodata=value) as dst:
        preserve_bands(src,dst,ids)
        for w in tiles(dst.width,dst.height):
            read = Window(area.col_off+w.col_off,area.row_off+w.row_off,w.width,w.height)
            outside = geometry_mask(shapes,out_shape=(w.height,w.width),transform=src.window_transform(read))
            inside += int((~outside).sum())
            for target, b in enumerate(ids,1):
                data = src.read(b,window=read,masked=True)
                data.mask = np.ma.getmaskarray(data) | outside
                if value != src.nodata and np.any(data.compressed()==value):
                    raise ValueError('NoData collides with retained pixel values')
                dst.write(data.filled(value),target,window=w)
        if not inside:
            raise ValueError('No pixel centers inside polygons')
    return {**grid(src), 'transform':list(transform)[:6], 'width':area.width,'height':area.height,
            'bands':len(ids),'nodata':value}


def warp(src, out, p, project):
    north_up(src)
    ref, resolution = p['reference_path'], p['resolution']
    if resolution is not None and (not math.isfinite(resolution) or resolution<=0):
        raise ValueError('Resolution must be positive and finite')
    if ref:
        if resolution is not None or p.get('epsg') is not None:
            raise ValueError('Reference grid cannot be combined with resolution or EPSG')
        with rio.open(local_file(ref)) as template:
            north_up(template)
            if not project and template.crs!=src.crs:
                raise ValueError('Different CRS. Use envi_reproject with reference_path.')
            crs,tr,w,h = template.crs,template.transform,template.width,template.height
    elif project:
        if not p['epsg']:
            raise ValueError('Provide EPSG or a reference raster')
        crs = rio.CRS.from_epsg(p['epsg'])
        tr,w,h = calculate_default_transform(src.crs,crs,src.width,src.height,*src.bounds,resolution=resolution)
    else:
        if not resolution:
            raise ValueError('Provide resolution or a reference raster')
        crs = src.crs
        tr = rio.transform.from_origin(src.bounds.left,src.bounds.top,resolution,resolution)
        w,h = (max(1,math.ceil(n*res/resolution-1e-9)) for n,res in zip(src.shape[::-1],src.res))
    if not 1 <= min(w,h) or max(w,h) > 2147483647:
        raise ValueError(f'Check coordinate units: requested shape {w} x {h} x {src.count}')
    value = checked_nodata(src.nodata if p['nodata'] is None else p['nodata'], src.dtypes[0],
                           required=bool(project or ref or (w*tr.a > src.width*src.res[0]+1e-8)
                                         or (h*abs(tr.e) > src.height*src.res[1]+1e-8)))
    with writer(out,src,transform=tr,width=w,height=h,crs=crs,nodata=value) as dst:
        preserve_bands(src,dst,src.indexes)
        for b in src.indexes:
            reproject(rio.band(src,b),rio.band(dst,b),src_transform=src.transform,
                      src_crs=src.crs,src_nodata=src.nodata,dst_transform=tr,dst_crs=crs,
                      dst_nodata=value,resampling=Resampling[p['method']])
    return dict(crs=crs.to_string(), transform=list(tr)[:6], width=w,height=h,bands=src.count,nodata=value)


def class_mask(src, out, p):
    codes = p['excluded_classes']
    apply = p['apply_to_reference']
    if apply and not p['reference_path']:
        raise ValueError('apply_to_reference requires reference_path')
    if not apply and p['nodata'] is not None:
        raise ValueError('nodata is only for applying a mask to the reference')
    if src.count!=1 or np.dtype(src.dtypes[0]).kind not in 'ui' or not codes:
        raise ValueError('Class mask needs a single integer band and nonempty excluded_classes')
    if p['thermal_path'] or p['cirrus_path'] or p['kernel_size']!=7 or p['cloud_threshold']!=22.5:
        raise ValueError('Do not supply Fmask options when masking classes')
    for code in codes:
        checked_nodata(code,src.dtypes[0])
    with ExitStack() as stack:
        data = src
        if p['reference_path']:
            north_up(src)
            template = stack.enter_context(rio.open(local_file(p['reference_path'])))
            north_up(template)
            data = stack.enter_context(WarpedVRT(src, crs=template.crs, transform=template.transform,
                width=template.width, height=template.height, resampling=Resampling.nearest,
                dtype='float64', nodata=-1e30, src_nodata=src.nodata))
        if apply:
            fill = checked_nodata(template.nodata if p['nodata'] is None else p['nodata'],template.dtypes[0],True)
            destination = writer(out,template,nodata=fill)
            expected = {**grid(template),'nodata':fill}
        else:
            destination = writer(out,data,count=1,dtype='uint8',nodata=255)
            expected = {**grid(data),'bands':1,'nodata':255,'dtype':'uint8'}
        with destination as dst:
            if apply:
                preserve_bands(template,dst,template.indexes)
            else:
                dst.set_band_description(1,'1 excluded, 0 retained, 255 NoData')
            counts = {'excluded':0,'retained':0,'invalid':0}
            for w in tiles(data.width,data.height):
                a = data.read(1,window=w,masked=True)
                result = np.isin(a.data,codes).astype('uint8')
                result[np.ma.getmaskarray(a)]=255
                for key, value in [('excluded',1),('retained',0),('invalid',255)]:
                    counts[key] += int((result==value).sum())
                if apply:
                    for b in template.indexes:
                        band = template.read(b,window=w,masked=True)
                        band.mask = np.ma.getmaskarray(band) | (result!=0)
                        if fill!=template.nodata and np.any(band.compressed()==fill):
                            raise ValueError('NoData collides with retained values')
                        dst.write(band.filled(fill),b,window=w)
                else:
                    dst.write(result,1,window=w)
        return expected, counts
