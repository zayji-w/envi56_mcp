"""Bounded-memory raster statistics and strictly arithmetic band expressions."""
import ast
import math
import operator
import re

import numpy as np
from rasterio.windows import Window


def tiles(width, height, size=512):
    for y in range(0, height, size):
        for x in range(0, width, size):
            yield Window(x, y, min(width-x, size), min(height-y, size))


# Reserve all-zero RGB for masked pixels, including when the output is ENVI Standard.
PALETTES = {
    'vegetation': [(46,79,127),(177,138,87),(247,229,154),(150,198,100),(45,140,77),(3,66,47)],
    'water': [(249,239,207),(173,223,214),(69,174,195),(23,97,161),(10,32,91)],
    'terrain': [(28,94,80),(123,167,94),(226,209,135),(172,129,96),(248,248,241)],
    'thermal': [(34,20,82),(89,61,159),(201,70,117),(249,143,67),(251,243,179)],
    'gray': [(1,1,1),(255,255,255)],
}


def colorize(src,dst,p):
    lo,hi=p['minimum'],p['maximum']
    if not math.isfinite(lo) or not math.isfinite(hi) or not lo<hi or not math.isfinite(hi-lo):
        raise ValueError('Use finite minimum < maximum')
    palette=PALETTES[p['palette']]
    stops=np.linspace(lo,hi,len(palette))
    dst.descriptions=('Red','Green','Blue')
    if dst.driver=='ENVI':
        dst.update_tags(ns='ENVI',default_bands='{1,2,3}')
    valid=0
    for win in tiles(src.width,src.height):
        arr=src.read(p['band'],window=win,masked=True)
        good=~np.ma.getmaskarray(arr) & np.isfinite(arr.data)
        valid+=int(good.sum())
        values=arr.data[good]
        rgb=np.zeros((3,*arr.shape),dtype='uint8')
        for i,channel in enumerate(zip(*palette)):
            rgb[i,good]=np.rint(np.interp(values,stops,channel)).astype('uint8')
        dst.write(rgb,window=win)
    return dict(display_only=True,palette=p['palette'],stops=stops.tolist(),rgb=palette,
                valid_pixels=valid,source_band=p['band'],stretch='no stretch')


def band_ids(src, bands):
    if bands is None:
        return list(src.indexes)
    if not bands or len(set(bands)) != len(bands) or any(b not in src.indexes for b in bands):
        raise ValueError(f'Choose distinct band numbers in 1..{src.count}')
    return bands


def statistics(src, bands, bins):
    if bins != 0 and not 2 <= bins <= 1024:
        raise ValueError('histogram_bins must be 0 or 2..1024')
    results = []
    for b in band_ids(src, bands):
        def valid_values():
            for win in tiles(src.width, src.height):
                values = src.read(b, window=win, masked=True).compressed().astype('float64')
                values = values[np.isfinite(values)]
                if values.size:
                    yield values
        n = 0
        mean = m2 = 0.
        low, high = math.inf, -math.inf
        for v in valid_values():
            low, high = min(low, float(v.min())), max(high, float(v.max()))
            delta = float(v.mean()) - mean
            total = n + v.size
            mean += delta * (v.size / total)
            m2 += float(v.var()) * v.size + delta * delta * n * v.size / total
            n = total
        item = dict(band=b, valid_pixels=n, invalid_pixels=src.width*src.height-n,
                    min=low if n else None, max=high if n else None, mean=mean if n else None,
                    stddev=math.sqrt(m2/n) if n else None)
        if bins and n:
            edges = np.histogram_bin_edges([low, high], bins=bins)
            counts = np.zeros(bins, 'int64')
            for v in valid_values():
                counts += np.histogram(v,bins=edges)[0]
            item['histogram'] = dict(edges=edges.tolist(), counts=counts.tolist())
        results.append(item)
    return dict(backend='rasterio_numpy', statistics=results, stddev_definition='population')


INDICES = {
    'NDVI': ('nir','red'), 'NDMI': ('nir','swir1'), 'GNDVI': ('nir','green'),
    'NDWI': ('green','nir'), 'MNDWI': ('green','swir1'), 'NDBI': ('swir1','nir'),
    'NBR': ('nir','swir2'), 'EVI': ('nir','red','blue'), 'SAVI': ('nir','red'),
}


def index_expression(src, params):
    index = params['index'].upper()
    roles = INDICES.get(index)
    mapping = {k.lower():v for k,v in params['bands'].items()}
    if not roles or set(mapping) != set(roles) or len(mapping) != len(params['bands']):
        raise ValueError(f'{index} requires {roles}; supported names: {list(INDICES)}')
    numbers = band_ids(src, [mapping[k] for k in roles])
    a, b = (f'B{i}' for i in numbers[:2])
    if index in ('EVI','SAVI') and params['scale'] is None:
        raise ValueError('EVI/SAVI require explicit reflectance scale, e.g. 1 for reflectance')
    if index == 'EVI':
        return f'2.5*({a}-{b})/({a}+6*{b}-7.5*B{numbers[2]}+1)'
    if index == 'SAVI':
        return f'1.5*({a}-{b})/({a}+{b}+0.5)'
    return f'({a}-{b})/({a}+{b})'


def divide(left, right):
    return np.where(np.asarray(right)==0, np.nan, np.divide(left,right))


OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
       ast.Div: divide, ast.USub: operator.neg, ast.UAdd: operator.pos}


def parse(expression, count):
    if not expression or len(expression)>512:
        raise ValueError('Expression must be 1..512 characters')
    try:
        root = ast.parse(expression.strip(), mode='eval').body
    except SyntaxError as exc:
        raise ValueError('Invalid arithmetic expression') from exc
    if sum(1 for _ in ast.walk(root)) > 96:
        raise ValueError('Expression too complex')
    used = set()

    def visit(node):
        if isinstance(node, ast.Name) and re.fullmatch(r'[bB][1-9]\d*', node.id):
            number = int(node.id[1:])
            if number > count:
                raise ValueError(f'No band {number} in {count}-band raster')
            used.add(number)
            return lambda data: data[number]
        if isinstance(node, ast.Constant) and type(node.value) in (int,float) and math.isfinite(node.value):
            return lambda data: float(node.value)
        if isinstance(node, ast.UnaryOp) and type(node.op) in OPS:
            operand = visit(node.operand)
            return lambda data: OPS[type(node.op)](operand(data))
        if isinstance(node, ast.BinOp) and type(node.op) in OPS:
            left, right = visit(node.left), visit(node.right)
            return lambda data: OPS[type(node.op)](left(data),right(data))
        raise ValueError('Use B1, B2, numbers, parentheses and + - * / only')
    calculate = visit(root)
    if not used:
        raise ValueError('At least one band is required')
    return sorted(used), calculate


def calculate_tiles(src, dst, expression, scale, offset, nodata):
    ids, calculate = parse(expression, src.count)
    if not math.isfinite(scale) or scale <= 0 or not math.isfinite(offset):
        raise ValueError('Use a finite positive scale and finite offset')
    valid = 0
    with np.errstate(all='ignore'):
        for win in tiles(src.width, src.height):
            data = {}
            for i in ids:
                values = src.read(i, window=win, masked=True).astype('float64').filled(np.nan)
                values[~np.isfinite(values)] = np.nan
                data[i] = values*scale+offset
            result = np.asarray(calculate(data), dtype='float32')
            good = np.isfinite(result)
            if np.any(good & (result == np.float32(nodata))):
                raise ValueError('NoData collides with a valid arithmetic result. Choose a different value.')
            valid += int(good.sum())
            result[~good] = nodata
            dst.write(result,1,window=win)
    return dict(expression=expression, bands=ids, scale=scale, offset=offset, valid_pixels=valid)
