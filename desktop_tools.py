"""Desktop controls. No arbitrary IDL, shell strings, or implicit current view writes."""
from __future__ import annotations

from tool_errors import tool

import asyncio
import math
import os
from pathlib import Path
import shutil
import tempfile
from typing import Literal
from uuid import uuid4

from desktop_jobs import cancel_display, open_job_output
from gui import _local_raster
from jobs import JobStore

Stretch = Literal['linear','linear 1%','linear 2%','linear 5%','equalization','gaussian',
                  'logarithmic','no stretch','optimized linear','square root']


def _rgb(color):
    if color is not None and (len(color)!=3 or any(not 0<=v<=255 for v in color)):
        raise ValueError('Colors are [red,green,blue] integers in 0..255')
    return color


def _label(name):
    if not name.strip() or len(name)>160 or any(ord(c)<32 for c in name):
        raise ValueError('Provide a nonblank display name up to 160 characters without control characters')
    if name.encode('mbcs').decode('mbcs')!=name:
        raise ValueError('ENVI 5.6 requires a name representable in the Windows ANSI code page')
    return name


def _percent(*values):
    if any(x is not None and not 0<=x<=100 for x in values):
        raise ValueError('Transparency, brightness and contrast must be in 0..100')


def _points(points, geometry, coordinates):
    if not points or any(len(p)!=2 or not all(map(math.isfinite,p)) for p in points):
        raise ValueError('Supply finite [x,y] pairs')
    if geometry=='pixels':
        if coordinates!='pixel' or any(not float(v).is_integer() for p in points for v in p):
            raise ValueError('Use integer pixel coordinates for a pixel ROI')
    else:
        if points[0]!=points[-1]:
            points=points+[points[0]]
        if len(set(map(tuple,points)))<3:
            raise ValueError('A polygon needs at least three different vertices')
        x0,y0=points[0]
        area=math.fsum((x-x0)*(b-y0)-(a-x0)*(y-y0) for (x,y),(a,b) in zip(points,points[1:]))
        if not area:
            raise ValueError('Degenerate polygon')
    return [pt[0] for pt in points],[pt[1] for pt in points]


def _all_layers(view):
    return [item for layer in view['layers'] for item in [layer,*layer.get('rois',[])]]


async def _confirm(gui, result, **fields):
    view = await gui.view(result['session_id'],result['view_id'])
    lid = result['layer']['layer_id']
    layers = _all_layers(view)
    current = next((layer for layer in layers if layer['layer_id']==lid), None)
    if result.get('removed'):
        if current is not None:
            raise ValueError('Layer still present after removal')
    else:
        if current is None:
            raise ValueError('Target layer not present on readback')
        if result.get('parent_layer_id'):
            parent=next((item for item in view['layers'] if item['layer_id']==result['parent_layer_id']),None)
            if not parent or current not in parent.get('rois',[]):
                raise ValueError('ROI missing from the selected raster')
        for k,v in fields.items():
            if v is not None and current.get(k)!=v:
                raise ValueError(f'ENVI readback mismatch: {k} expected {v}, got {current.get(k)}')
        result['layer']=current
    result['verified']=True
    return result


def _output(path, allowed):
    dest=Path(path)
    if not dest.is_absolute() or dest.suffix.lower() not in allowed or not dest.parent.is_dir():
        raise ValueError(f'Supply a new absolute local path ending in {sorted(allowed)} with an existing parent')
    if dest.is_reserved() or dest.drive.startswith('\\') or ':' in str(dest)[2:]:
        raise ValueError('Expected a local output path')
    local_dir=dest.parent.resolve(strict=True)
    import win32file
    if win32file.GetDriveType(local_dir.anchor) not in (2,3,6):
        raise ValueError('Export to a local disk')
    dest=local_dir/dest.name
    if os.path.lexists(dest) or os.path.lexists(str(dest)+'.aux.xml'):
        raise FileExistsError(f'Output already exists: {dest}')
    return dest


def _publish(source, target):
    if source.is_symlink() or not source.is_file() or not source.stat().st_size:
        raise ValueError('ENVI did not produce an export file')
    details={}
    with tempfile.TemporaryDirectory(prefix='.envi_export_',dir=target.parent) as tmp:
        staged=Path(tmp)/target.name
        if target.suffix.lower()=='.xml':
            import xml.etree.ElementTree as ET
            shutil.copyfile(source,staged)
            root=ET.parse(staged).getroot()
            regions=root.findall('Region')
            if root.tag!='RegionsOfInterest' or not regions:
                raise ValueError('ENVI export is missing ROI data')
            details.update(names=[region.get('name') for region in regions])
        else:
            import rasterio as rio
            from rasterio.shutil import copy as copy_raster
            if target.suffix.lower()=='.png':
                with rio.Env(GDAL_PAM_ENABLED='NO'):
                    copy_raster(source,staged,driver='PNG')
            else:
                shutil.copyfile(source,staged)
            with rio.open(staged) as src:
                details.update(width=src.width,height=src.height,bands=src.count,format=src.driver)
                if src.width<1 or src.height<1:
                    raise ValueError('Empty view export')
                src.read(1,out_shape=(min(128,src.height),min(128,src.width)))
        if os.name=='nt':
            staged.rename(target)  # Windows refuses to replace a racing writer.
        else:
            os.link(staged,target)
    return dict(path=str(target),bytes=target.stat().st_size,verified=True,**details)


async def _export(gui, session_id, view_id, output_path, layer_id=None):
    roi=layer_id is not None
    target=_output(output_path,{'.xml'} if roi else {'.tif','.tiff','.png'})
    token=uuid4().hex
    result=await gui.action('save_roi' if roi else 'export_view',session_id,view_id,layer_id,file_id=token)
    if result.get('file_id')!=token:
        raise ValueError('Mismatched IDL file receipt')
    source=gui.root/session_id/'exports'/(token+('.xml' if roi else '.tif'))
    published=await asyncio.to_thread(_publish,source,target)
    if not roi:
        source.unlink(missing_ok=True)
    return {**result,**published}


def register(mcp, gui, runtime, read, display, write):
    @tool(mcp, annotations=display)
    async def envi_open_job_output(job_id:str, session_id:str, view_id:str,
                                   output_index:int=0, zoom:bool=True) -> dict:
        """把已核验的后台栅格显示到指定视图。输出下标从 0 开始。未完成时预约成功后自动加载，通过 envi_job_status 看 display.state 和 verified。"""
        return await open_job_output(gui,JobStore(runtime),job_id,session_id,view_id,output_index,zoom)

    @tool(mcp, annotations=display)
    async def envi_cancel_job_display(job_id:str) -> dict:
        """撤销尚未执行的自动显示预约。后台计算继续。"""
        return await asyncio.to_thread(cancel_display,JobStore(runtime),job_id)

    @tool(mcp, annotations=display)
    async def envi_set_raster_display(session_id:str, view_id:str, layer_id:str,
                                      bands:list[int]|None=None, stretch:Stretch|None=None,
                                      transparency:int|None=None, brightness:int|None=None,
                                      contrast:int|None=None) -> dict:
        """设置单波段灰度或三波段 RGB（从 1 开始）、快速拉伸、透明度、亮度和对比度（0..100）。换波段保留并隐藏原图层，后续使用返回的新 layer_id。"""
        if bands is not None and (len(bands) not in (1,3) or min(bands)<1):
            raise ValueError('Choose one grayscale band or three RGB bands, numbered from 1')
        _percent(transparency,brightness,contrast)
        options=dict(bands=bands,stretch=stretch,transparency=transparency,brightness=brightness,contrast=contrast)
        if not any(v is not None for v in options.values()):
            raise ValueError('Choose at least one display setting')
        result=await gui.action('raster_display',session_id,view_id,layer_id,**options)
        return await _confirm(gui,result,**options)

    @tool(mcp, annotations=display)
    async def envi_rename_layer(session_id:str, view_id:str, layer_id:str, name:str) -> dict:
        """更改栅格或矢量图层显示名称，磁盘文件名保持不变。"""
        result=await gui.action('rename_layer',session_id,view_id,layer_id,name=_label(name))
        return await _confirm(gui,result,name=name)

    @tool(mcp, annotations=display)
    async def envi_move_layer(session_id:str, view_id:str, layer_id:str,
                              direction:Literal['top','up','down','bottom']) -> dict:
        """调整视图中栅格或矢量图层的顺序。返回从顶部开始的 0 基下标。"""
        view=await gui.view(session_id,view_id)
        order=[item['layer_id'] for item in view['layers']]
        if layer_id not in order:
            raise ValueError('Select a top-level layer in the specified view')
        old=order.index(layer_id)
        pos={'top':0,'bottom':len(order)-1,'up':max(old-1,0),'down':min(old+1,len(order)-1)}[direction]
        if pos!=old:
            await gui.action('move_layer',session_id,view_id,layer_id,direction=direction)
        order.insert(pos,order.pop(old))
        after=await gui.view(session_id,view_id)
        if [item['layer_id'] for item in after['layers']]!=order:
            raise ValueError('Unexpected layer order on readback. Recheck envi_view_state.')
        return dict(session_id=session_id,view_id=view_id,layer=after['layers'][pos],position=pos,
                    order=order,verified=True)

    @tool(mcp, annotations=write)
    async def envi_remove_layer(session_id:str, view_id:str, layer_id:str) -> dict:
        """从指定视图移除栅格、矢量或 ROI 图层，不删除源文件。仍有子 ROI 的栅格拒绝移除。"""
        result=await gui.action('remove_layer',session_id,view_id,layer_id)
        return await _confirm(gui,result)

    @tool(mcp, annotations=display)
    async def envi_open_vector(path:str, session_id:str, view_id:str) -> dict:
        """把本机 Shapefile 加载到明确指定的视图。同源图层复用并设为可见。"""
        path=_local_raster(path)
        if Path(path).suffix.lower()!='.shp':
            raise ValueError('A local .shp file is required')
        result=await gui.action('open_vector',session_id,view_id,path=path,show=True)
        if Path(result['layer']['path'])!=Path(path):
            raise ValueError('Unexpected vector source')
        return await _confirm(gui,result,visible=True)

    @tool(mcp, annotations=display)
    async def envi_set_vector_style(session_id:str, view_id:str, layer_id:str,color:list[int]|None=None,
                                    thickness:int|None=None,fill:bool|None=None,fill_color:list[int]|None=None,
                                    transparency:int|None=None) -> dict:
        """设置矢量线色、线宽 1..10、面填充、填充色和透明度 0..100。颜色用 RGB 三个 0..255 整数。"""
        _percent(transparency)
        if thickness is not None and not 1<=thickness<=10:
            raise ValueError('thickness must be in 1..10')
        options=dict(color=_rgb(color),thickness=thickness,fill=fill,fill_color=_rgb(fill_color),
                     transparency=transparency)
        if not any(v is not None for v in options.values()):
            raise ValueError('Choose at least one style setting')
        result=await gui.action('vector_style',session_id,view_id,layer_id,**options)
        return await _confirm(gui,result,**options)

    @tool(mcp, annotations=display)
    async def envi_create_roi(session_id:str, view_id:str, layer_id:str, name:str, points:list[list[float]],
                              coordinates:Literal['pixel','map'], geometry:Literal['polygon','pixels']='polygon',
                              color:list[int]|None=None) -> dict:
        """给目标栅格添加多边形或离散像元 ROI。points 为 [x,y] 数组，pixel 用 0 基列行，map 用影像坐标系。多边形自动闭合。"""
        xs,ys=_points(points,geometry,coordinates)
        result=await gui.action('create_roi',session_id,view_id,layer_id,name=_label(name),
                                color=_rgb(color) or [255,80,30],xs=xs,ys=ys,coordinates=coordinates,geometry=geometry)
        return await _confirm(gui,result,name=name)

    @tool(mcp, annotations=read)
    async def envi_list_rois(session_id:str, view_id:str, layer_id:str, include_counts:bool=True) -> dict:
        """列出指定栅格下的 ROI 子图层 ID、名称、颜色和显隐。include_counts 读取对应像元数。"""
        return await gui.action('list_rois',session_id,view_id,layer_id,include_counts=include_counts)

    @tool(mcp, annotations=display)
    async def envi_open_roi(session_id:str, view_id:str, layer_id:str, path:str, roi_index:int=0) -> dict:
        """从本地 .xml 或 .roi 导入一个 ROI 到指定栅格，序号从 0 开始。返回文件中的名称列表。"""
        if Path(path).suffix.lower() not in ('.xml','.roi') or roi_index<0:
            raise ValueError('Use an ROI XML or .roi file and a non-negative index')
        result=await gui.action('open_roi',session_id,view_id,layer_id,path=_local_raster(path),roi_index=roi_index)
        return await _confirm(gui,result)

    @tool(mcp, annotations=write)
    async def envi_save_roi(session_id:str, view_id:str, layer_id:str, output_path:str) -> dict:
        """将一个 ROI 子图层保存成新 ENVI XML 文件，传 ROI 自身的 layer_id。"""
        return await _export(gui,session_id,view_id,output_path,layer_id)

    @tool(mcp, annotations=write)
    async def envi_export_view(session_id:str, view_id:str, output_path:str) -> dict:
        """通过 ENVI 导出指定视图当前可见内容到新的 PNG 或 TIFF 文件，保留显示样式。"""
        return await _export(gui,session_id,view_id,output_path)
