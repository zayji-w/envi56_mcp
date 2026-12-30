"""Shared contract for explicit, local file and directory outputs."""
from __future__ import annotations

import os
from pathlib import Path
import re

RASTER_EXTENSIONS = {'.tif', '.tiff', '.img', '.bsq', '.bil', '.bip', '.jp2', '.ntf'}
RASTER_KEY = re.compile(r'.*_RASTER\d*_URI$')


def is_output_key(key):
    return key in {'OUTPUT_DIRECTORY', 'TRAINED_CLASSIFIER_URI'} or (
        key.startswith('OUTPUT_') and key.endswith('_URI'))


def _nested_targets(value):
    if isinstance(value, dict):
        yield from targets({k:v for k,v in value.items() if is_output_key(k.upper())})
        for item in value.values():
            yield from _nested_targets(item)
    elif isinstance(value, list):
        for item in value:
            yield from _nested_targets(item)


def targets(parameters):
    for key, raw in parameters.items():
        key = key.upper()
        directory = key == 'OUTPUT_DIRECTORY'
        if key == 'TASK_TO_EXECUTE':
            yield from _nested_targets(raw)
        if not is_output_key(key):
            continue
        values = raw if isinstance(raw, list) and not directory else [raw]
        if not values:
            raise ValueError(f'{key} cannot be empty')
        for value in values:
            if value in ('*', '!'):  # explicit virtual / temporary outputs, no persistence promised
                continue
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError(f'{key} must be an absolute new path')
            p = Path(value)
            if not p.name or '..' in p.parts or any(part.endswith((' ', '.')) or ':' in part
                                                    for part in p.parts[1:]):
                raise ValueError(f'Invalid output name: {value}')
            if p.is_symlink() or p.is_junction() or p.is_reserved():
                raise ValueError(f'Refusing output link or device: {p}')
            yield key, p.resolve(), directory


def companions(path):
    result = {path, path.with_suffix('.hdr'), Path(str(path)+'.hdr'),
              Path(str(path)+'.aux.xml'), Path(str(path)+'.ovr'),
              path.with_suffix('.sta'), path.with_suffix('.enp')}
    if path.suffix.lower() == '.shp':
        result.update(path.with_suffix(ext) for ext in ('.dbf', '.shx', '.prj', '.cpg', '.sbn', '.sbx'))
    return result


def output_paths(parameters, *, prepare=False):
    paths, occupied, dirs = [], set(), []
    for key, path, directory in targets(parameters):
        if not path.parent.is_dir():
            raise ValueError(f'Output parent directory must exist: {path.parent}')
        if directory:
            if path.exists() and (not path.is_dir() or any(path.iterdir())):
                raise ValueError(f'Output directory must be new or empty: {path}')
            dirs.append(path)
            files = {path}
        else:
            files = companions(path)
            conflict = next((f for f in files if os.path.lexists(f)), None)
            if conflict:
                raise ValueError(f'Output already exists: {conflict}')
        if occupied.intersection(files):
            raise ValueError('Output paths and companion files must be distinct')
        occupied.update(files)
        paths.append(str(path))
    if any(d in p.parents for d in dirs for p in occupied):
        raise ValueError('Do not mix a directory output with file outputs inside it')
    if prepare:
        for d in dirs:
            d.mkdir(exist_ok=True)
            if any(d.iterdir()):
                raise ValueError(f'Output directory is no longer empty: {d}')
    return paths


def _read_file(path, raster, expected=None):
    if not path.is_file() or not path.stat().st_size:
        raise ValueError(f'Missing or empty output: {path}')
    stat = path.stat()
    result = dict(path=str(path), exists=True, bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
    if raster:
        from raster_io import describe, grid_differences
        result['raster'] = describe(path, verify=True)
        if result['raster'].get('header'):
            result['header_mtime_ns'] = Path(result['raster']['header']).stat().st_mtime_ns
        if expected:
            issues = grid_differences(expected, result['raster'])
            if issues:
                raise ValueError(f'Unexpected raster {", ".join(issues)}: {path}')
            result['checked_fields'] = list(expected)
    return result


def validate_outputs(parameters, expected=None):
    validation = []
    for key, path, directory in targets(parameters):
        item = dict(key=key, path=str(path), exists=path.exists(), valid=False)
        try:
            if directory:
                count = size = rasters = 0
                examples = []
                for f in path.rglob('*'):
                    if f.is_symlink() or f.is_junction():
                        raise ValueError(f'Unexpected output link: {f}')
                    if f.is_file():
                        is_raster = f.suffix.lower() in RASTER_EXTENSIONS or f.suffix.lower()=='.dat'
                        info = _read_file(f, is_raster)
                        size += info['bytes']
                        count += 1
                        rasters += int(is_raster)
                        if len(examples) < 8:
                            examples.append(str(f))
                if not count:
                    raise ValueError(f'Output directory has no files: {path}')
                item.update(files=count, bytes=size, raster_count=rasters, examples=examples)
            else:
                is_raster = bool(RASTER_KEY.fullmatch(key)) or path.suffix.lower() in RASTER_EXTENSIONS
                item.update(_read_file(path, is_raster, expected if key=='OUTPUT_RASTER_URI' else None))
            item['valid'] = True
        except Exception as exc:
            item['error'] = f'{type(exc).__name__}: {exc}'
        validation.append(item)
    return validation
