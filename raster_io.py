"""Lazy-loaded, local GDAL/rasterio readback. No ENVI process for metadata."""
from __future__ import annotations

import math
from pathlib import Path
import re

import numpy as np
import rasterio as rio
from rasterio.windows import Window


def local_file(path):
    p = Path(path)
    if not p.is_absolute() or not p.is_file():
        raise ValueError(f"Expected an existing absolute local file: {path}")
    return p.resolve()


def number(x):
    if x is None or math.isfinite(x):
        return x
    return str(x)


def metadata(src):
    tags = {k.lower().replace(' ', '_'): v for k, v in src.tags(ns='ENVI').items()}
    wavelengths = []
    if tags.get('wavelength'):
        wavelengths = [float(x) for x in re.findall(
            r"[-+]?(?:\d*\.\d+|\d+\.?\d*)(?:[eE][-+]?\d+)?", tags['wavelength'])]
    elif src.count and 'wavelength' in src.tags(1):
        try:
            wavelengths = [float(src.tags(i)['wavelength']) for i in src.indexes]
        except (KeyError, ValueError):
            wavelengths = []
    affine = list(src.transform)[:6]
    if min(src.count, src.width, src.height) < 1 or not all(map(math.isfinite, affine)) or src.transform.is_degenerate:
        raise ValueError('Invalid raster shape or transform')
    return dict(path=src.name, driver=src.driver, width=src.width, height=src.height, bands=src.count,
                dtype=src.dtypes[0], dtypes=list(src.dtypes), band_names=list(src.descriptions),
                crs=src.crs.to_string() if src.crs else None, epsg=src.crs.to_epsg() if src.crs else None,
                georeferenced=bool(src.crs), pixel_size=list(src.res), transform=affine,
                bounds=list(src.bounds), nodata=number(src.nodata),
                nodata_values=[number(v) for v in src.nodatavals],
                scales=list(src.scales), offsets=list(src.offsets),
                wavelengths=wavelengths, wavelength_units=tags.get('wavelength_units') or src.tags(1).get('wavelength_units'),
                reflectance_scale_factor=tags.get('reflectance_scale_factor'))


def describe(path, verify=False):
    p = local_file(path)
    with rio.open(p) as src:
        info = metadata(src)
        if verify:
            if src.driver == 'ENVI':
                hdr = next((Path(f) for f in src.files if f.lower().endswith('.hdr')), None)
                if not hdr or not hdr.is_file() or not hdr.stat().st_size:
                    raise ValueError('Missing or empty ENVI header')
                info['header'] = str(hdr)
                tags = src.tags(ns='ENVI')
                if str(tags.get('file_compression', '0')) == '0':
                    expected = int(tags.get('header_offset', 0)) + src.width * src.height * sum(
                        np.dtype(dt).itemsize for dt in src.dtypes)
                    if p.stat().st_size < expected:
                        raise ValueError(f'Truncated ENVI image, expected >= {expected} bytes')
            # Probe corner blocks on each band without calculating whole-image statistics.
            for x, y in ((0, 0), (src.width - 1, src.height - 1)):
                src.read(window=Window(x, y, 1, 1))
            info['sampled'] = True
        return info


def grid_differences(expected, actual, tolerance_pixels=1e-6):
    issues = []
    for key in ('width', 'height', 'bands', 'dtype', 'driver'):
        if key in expected and expected[key] != actual.get(key):
            issues.append(key)
    if 'crs' in expected:
        a, b = expected['crs'], actual['crs']
        if a != b and (not a or not b or not rio.CRS.from_user_input(a).equals(
                rio.CRS.from_user_input(b), ignore_axis_order=True)):
            issues.append('crs')
    if 'transform' in expected:
        base = rio.Affine(*expected['transform'])
        delta = ~base @ rio.Affine(*actual['transform'])
        if any(max(abs(u-x), abs(v-y)) > tolerance_pixels for x,y in (
                (0, 0), (actual['width'], 0), (0, actual['height']),
                (actual['width'], actual['height'])) for u, v in [delta @ (x,y)]):
            issues.append('transform')
    if 'nodata' in expected:
        a, b = expected['nodata'], actual['nodata']
        if a != b and not (isinstance(a, (int, float)) and isinstance(b, (int, float))
                            and math.isclose(a, b, rel_tol=1e-7)):
            issues.append('nodata')
    return issues


def grid(src, *, include_bands=True, include_nodata=True):
    result = dict(width=src.width, height=src.height, transform=list(src.transform)[:6],
                  crs=src.crs.to_string() if src.crs else None)
    if include_bands:
        result['bands'] = src.count
    if include_nodata:
        result['nodata'] = number(src.nodata)
    return result


def alignment(paths, tolerance_pixels):
    if not 2 <= len(paths) <= 128 or not 0 <= tolerance_pixels <= .01:
        raise ValueError('Supply 2..128 paths and a tolerance of 0..0.01 pixels')
    with rio.open(local_file(paths[0])) as base:
        expected = grid(base, include_bands=False, include_nodata=False)
    comparisons = []
    for path in paths[1:]:
        with rio.open(local_file(path)) as src:
            actual = grid(src, include_bands=False, include_nodata=False)
        issues = grid_differences(expected, actual, tolerance_pixels)
        if not expected['crs'] or not actual['crs']:
            issues.append('unknown_crs')
        comparisons.append(dict(path=path, grid=actual, differences=issues, aligned=not issues))
    return dict(reference=paths[0], grid=expected, tolerance_pixels=tolerance_pixels,
                aligned=all(r['aligned'] for r in comparisons), comparisons=comparisons)
