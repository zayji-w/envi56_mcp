"""Typed MCP endpoints. Heavy geospatial modules load only when needed."""
from __future__ import annotations

from tool_errors import tool

import asyncio
from typing import Literal

Method = Literal["nearest", "bilinear", "cubic"]


def register(mcp, read, write, dispatch):
    @tool(mcp, annotations=write)
    async def envi_colorize_raster(input_path: str, output_path: str, minimum: float, maximum: float,
                                   palette: Literal['vegetation','water','terrain','thermal','gray']='vegetation',
                                   band: int=1, idempotency_key: str | None=None, timeout_sec: int=600) -> dict:
        """按给定数值范围分块生成三波段 RGB 渲染副本，保留源图和 NoData 掩膜。植被、水体、地形、热力和灰度五种配色。仅用于显示，ENVI 中选 no stretch。传幂等键转后台。"""
        return await dispatch("colorize_raster",output_path,idempotency_key,timeout_sec,input_path=input_path,
                              minimum=minimum,maximum=maximum,palette=palette,band=band)

    @tool(mcp, annotations=read)
    async def envi_check_alignment(paths: list[str], tolerance_pixels: float = 1e-6) -> dict:
        """按第一幅影像逐一比对坐标系、尺寸、像元与原点。容差单位为像元，无坐标系时不判为已对齐。"""
        from raster_io import alignment
        return await asyncio.to_thread(alignment, paths, tolerance_pixels)

    @tool(mcp, annotations=read)
    async def envi_raster_statistics(input_path: str, bands: list[int] | None = None,
                                     histogram_bins: int = 0, idempotency_key: str | None = None,
                                     timeout_sec: int = 600) -> dict:
        """分块统计原始像元值，忽略掩膜、NoData 和非有限值。波段从 1 开始，直方图 0 关闭或 2..1024。传幂等键转后台。"""
        return await dispatch("statistics", None, idempotency_key, timeout_sec,
                              input_path=input_path, bands=bands, histogram_bins=histogram_bins)

    @tool(mcp, annotations=write)
    async def envi_clip_raster(input_path: str, output_path: str, bounds: list[float] | None = None,
                               window: list[int] | None = None, mask_path: str | None = None,
                               bands: list[int] | None = None, nodata: float | None = None,
                               idempotency_key: str | None = None, timeout_sec: int = 600) -> dict:
        """裁剪到新 .dat 或 .tif。源坐标范围 [左,下,右,上]、像元窗口 [零起始列,行,宽,高]、面 SHP/GeoJSON 三选一。波段从 1 开始。面外填 NoData。传幂等键转后台。"""
        return await dispatch("clip", output_path, idempotency_key, timeout_sec, input_path=input_path,
                              bounds=bounds, window=window, mask_path=mask_path, bands=bands, nodata=nodata)

    @tool(mcp, annotations=write)
    async def envi_resample(input_path: str, output_path: str, resolution: float | None = None,
                            reference_path: str | None = None, method: Method = "nearest",
                            nodata: float | None = None, idempotency_key: str | None = None,
                            timeout_sec: int = 600) -> dict:
        """同坐标系重采样。传源坐标单位的正方形像元大小或参考栅格路径二选一。参考模式复制网格与范围。分类数据用 nearest。传幂等键转后台。"""
        return await dispatch("resample", output_path, idempotency_key, timeout_sec, input_path=input_path,
                              resolution=resolution, reference_path=reference_path, method=method, nodata=nodata)

    @tool(mcp, annotations=write)
    async def envi_reproject(input_path: str, output_path: str, epsg: int | None = None,
                             resolution: float | None = None, reference_path: str | None = None,
                             method: Method = "nearest", nodata: float | None = None,
                             idempotency_key: str | None = None, timeout_sec: int = 600) -> dict:
        """按 EPSG 投影转换，可给目标单位分辨率。也可只传参考栅格对齐到其坐标系与网格。传幂等键转后台。"""
        return await dispatch("reproject", output_path, idempotency_key, timeout_sec, input_path=input_path,
                              epsg=epsg, resolution=resolution, reference_path=reference_path, method=method, nodata=nodata)

    @tool(mcp, annotations=write)
    async def envi_layer_stack(input_paths: list[str], output_path: str,
                              idempotency_key: str | None = None, timeout_sec: int = 600) -> dict:
        """ENVI 按输入顺序合成波段。要求相同像元网格、数据类型和 NoData。传幂等键转后台。"""
        return await dispatch("layer_stack", output_path, idempotency_key, timeout_sec, input_paths=input_paths)

    @tool(mcp, annotations=write)
    async def envi_mosaic(input_paths: list[str], output_path: str, nodata: float | None = None,
                          idempotency_key: str | None = None, timeout_sec: int = 600) -> dict:
        """ENVI 镶嵌相同投影、分辨率、像元格网、类型和波段数的影像，按输入顺序提交。需定义背景 NoData。传幂等键转后台。"""
        return await dispatch("mosaic", output_path, idempotency_key, timeout_sec,
                              input_paths=input_paths, nodata=nodata)

    @tool(mcp, annotations=write)
    async def envi_band_math(input_path: str, output_path: str, expression: str, nodata: float = -9999,
                             idempotency_key: str | None = None, timeout_sec: int = 600) -> dict:
        """单幅多波段影像分块运算。仅允许 B1、B2 等波段、数值、括号和加减乘除。除零和无效输入写 NoData，输出 float32。传幂等键转后台。"""
        return await dispatch("band_math", output_path, idempotency_key, timeout_sec,
                              input_path=input_path, expression=expression, nodata=nodata)

    @tool(mcp, annotations=write)
    async def envi_spectral_index(input_path: str, output_path: str, index: str,
                                  bands: dict[str, int] | None = None, scale: float | None = None,
                                  offset: float = 0, idempotency_key: str | None = None,
                                  timeout_sec: int = 600) -> dict:
        """不传 bands 时按波长运行 ENVI SpectralIndex。显式指定从 1 开始的映射如 {"nir":4,"red":3}，支持 NDVI、NDWI、MNDWI、NDMI、NDBI、EVI、SAVI、GNDVI、NBR。反射率=原始值*scale+offset，EVI/SAVI 须明确 scale。传幂等键转后台。"""
        return await dispatch("spectral_index", output_path, idempotency_key, timeout_sec, input_path=input_path,
                              index=index, bands=bands, scale=scale, offset=offset)

    @tool(mcp, annotations=write)
    async def envi_cloud_mask(input_path: str, output_path: str,
                              method: Literal["classes","fmask","product"],
                              excluded_classes: list[int] | None = None, reference_path: str | None = None,
                              apply_to_reference: bool = False, nodata: float | None = None,
                              thermal_path: str | None = None, cirrus_path: str | None = None,
                              kernel_size: int = 7, cloud_threshold: float = 22.5,
                              idempotency_key: str | None = None, timeout_sec: int = 600) -> dict:
        """classes 用显式排除值生成掩膜，最近邻对齐参考。1 排除、0 保留、255 无效。apply_to_reference=true 直接输出掩膜后的参考影像。fmask 输入 TOA 反射率，product 输入传感器产品，两者保留 ENVI 编码。传幂等键转后台。"""
        return await dispatch("cloud_mask", output_path, idempotency_key, timeout_sec, input_path=input_path,
                              method=method, excluded_classes=excluded_classes, reference_path=reference_path,
                              apply_to_reference=apply_to_reference, nodata=nodata,
                              thermal_path=thermal_path, cirrus_path=cirrus_path, kernel_size=kernel_size,
                              cloud_threshold=cloud_threshold)

    @tool(mcp, annotations=write)
    async def envi_export_raster(input_path: str, output_path: str,
                                 idempotency_key: str | None = None, timeout_sec: int = 600) -> dict:
        """用 ENVI 导出新 .tif/.tiff 或 ENVI .dat + .hdr，回读检查尺寸和空间信息。传幂等键转后台。"""
        return await dispatch("export_raster", output_path, idempotency_key, timeout_sec, input_path=input_path)

    # Workflow planning reuses these exact signatures, including defaults and Literal choices.
    return {fn.__name__: fn for fn in (
        envi_colorize_raster, envi_raster_statistics, envi_clip_raster, envi_resample,
        envi_reproject, envi_layer_stack, envi_mosaic, envi_band_math, envi_spectral_index,
        envi_cloud_mask, envi_export_raster,
    )}
