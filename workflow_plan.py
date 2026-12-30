"""Compile a bounded scene/step graph into existing typed raster jobs. No worker launches."""
from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from output_guard import output_paths

ID = r'^[\w-]{1,48}$'
Integrity = Literal['metadata', 'sha256']


class Scene(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(pattern=ID)
    inputs: dict[str, str] = Field(min_length=1, max_length=32)


class Step(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(pattern=ID)
    tool: Literal['envi_spectral_index', 'envi_clip_raster', 'envi_band_math', 'envi_cloud_mask',
                  'envi_resample', 'envi_reproject', 'envi_layer_stack', 'envi_mosaic',
                  'envi_export_raster', 'envi_colorize_raster', 'envi_raster_statistics']
    args: dict[str, Any]
    scope: Literal['scene', 'batch'] = 'scene'
    format: Literal['tif', 'dat'] = 'tif'
    timeout_sec: int = Field(default=600, ge=1, le=3600)


def fingerprint(value):
    try:
        raw = json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':'))
    except ValueError as exc:
        raise ValueError('Use finite JSON numbers') from exc
    return hashlib.sha256(raw.encode()).hexdigest()


def file_stamp(path, strong=False):
    """Include sidecars that can change the pixels, mask or interpretation of a raster."""
    p = Path(path)
    if not p.is_absolute() or not p.is_file() or p.is_symlink():
        raise ValueError(f'Expected an existing absolute input file: {p}')
    files = {p}
    if p.suffix.lower() == '.shp':
        files.update(p.with_suffix(s) for s in ('.shx', '.prj', '.dbf', '.cpg'))
    else:
        files.update(Path(str(p)+s) for s in ('.msk', '.aux.xml', '.hdr'))
        files.update(p.with_suffix(s) for s in ('.hdr', '.tfw', '.prj'))
    result = {}
    for f in sorted(files):
        if not f.is_file():
            if f == p:
                raise ValueError(f'Missing input: {p}')
            continue
        before = f.stat()
        item = [before.st_size, before.st_mtime_ns]
        if strong:
            with f.open('rb') as stream:
                item.append(hashlib.file_digest(stream, 'sha256').hexdigest())
            after = f.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError(f'File changed during hashing: {f}')
        result[str(f)] = item
    return result


def check_stamp(path, expected, strong=False):
    current = file_stamp(path, strong)
    for f, info in current.items():
        if expected.get(f, [])[:len(info)] != info:
            raise ValueError(f'File changed since checkpoint: {f}')
    if current.keys() != expected.keys():
        raise ValueError(f'Companion files changed since checkpoint: {path}')
    return current


def compile_plan(scenes, steps, output_dir, handlers, integrity='metadata'):
    import re
    if not 1 <= len(scenes) <= 128 or not 1 <= len(steps) <= 32:
        raise ValueError('Use 1..128 scenes and 1..32 steps')
    folder = Path(output_dir)
    if not folder.is_absolute() or not folder.is_dir():
        raise ValueError('output_dir must be an existing absolute directory')
    folder = folder.resolve()
    for group in (scenes, steps):
        if len({i.id.casefold() for i in group}) != len(group):
            raise ValueError('Scene IDs and step IDs must be unique within their group')
    per_scene = [s for s in steps if s.scope == 'scene']
    aggregate = [s for s in steps if s.scope == 'batch']
    if not per_scene or steps != per_scene + aggregate:
        raise ValueError('Place scene steps first, followed by optional batch steps')
    if len(scenes)*len(per_scene) + len(aggregate) > 512:
        raise ValueError('A workflow supports at most 512 expanded steps')

    sources, outputs, nodes, refs = {}, [], [], {}
    for scene in scenes:
        for alias, value in scene.inputs.items():
            if not re.fullmatch(ID, alias):
                raise ValueError(f'Invalid input alias: {alias}')
            if not Path(value).is_absolute():
                raise ValueError(f'Input paths must be absolute: {value}')
            path = str(Path(value).resolve())
            if path not in sources:
                sources[path] = file_stamp(path)
    adapters = {}

    def build(scene, step):
        prefix = scene.id if scene else '@batch'
        node_id = prefix + '.' + step.id
        deps, files = [], []

        def upstream(key):
            if key not in refs:
                raise ValueError(f'{node_id}: no earlier raster output {key}')
            deps.append(key)
            return refs[key]

        def resolve(value):
            if not isinstance(value, str):
                raise ValueError(f'{node_id}: each input path must be a reference')
            kind, _, name = value.partition('.')
            if kind == '$input' and scene and name in scene.inputs:
                return str(Path(scene.inputs[name]).resolve())
            if kind == '$step':
                return upstream(prefix + '.' + name)
            if kind == '$all' and not scene:
                return [upstream(s.id + '.' + name) for s in scenes]
            raise ValueError(f'{node_id}: invalid or missing reference {value}')

        args = dict(step.args)
        if {'output_path', 'timeout_sec', 'idempotency_key'} & args.keys():
            raise ValueError(f'{node_id}: output path, key and timeout are managed by the workflow')
        for key, value in list(args.items()):
            if value is None:
                continue
            if key == 'input_paths':
                paths = [resolve(v) for v in value] if isinstance(value, list) else resolve(value)
                if not isinstance(paths, list) or not 2 <= len(paths) <= 128 or not all(
                        isinstance(v, str) for v in paths):
                    raise ValueError(f'{node_id}: input_paths needs 2..128 references or one $all.id')
                args[key] = paths
                files.extend(paths)
            elif key.endswith('_path'):
                args[key] = resolve(value)
                if not isinstance(args[key], str):
                    raise ValueError(f'{node_id}: use $all only for input_paths')
                files.append(args[key])
        op = {'envi_raster_statistics':'statistics', 'envi_clip_raster':'clip'}.get(
            step.tool, step.tool.removeprefix('envi_'))
        target = None
        if op != 'statistics':
            target = str(folder / f'{prefix}__{step.id}.{step.format}')
            args['output_path'] = target
            outputs.append(target)
            refs[node_id] = target
        elif 'format' in step.model_fields_set:
            raise ValueError('Statistics returns data and has no output format')

        if step.tool not in adapters:
            sig = inspect.signature(handlers[step.tool], eval_str=True)
            adapters[step.tool] = (sig, {k: TypeAdapter(v.annotation) for k, v in sig.parameters.items()})
        sig, types = adapters[step.tool]
        try:
            bound = sig.bind(**args)
            bound.apply_defaults()
            params = {k: types[k].validate_python(v, strict=True) for k,v in bound.arguments.items()
                      if k not in {'output_path','timeout_sec','idempotency_key'}}
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{node_id} ({step.tool}): {exc}') from exc
        if target:
            params['OUTPUT_RASTER_URI'] = target
        nodes.append(dict(node_id=node_id, tool=step.tool, operation=op, params=params,
                          files=list(dict.fromkeys(files)), dependencies=list(dict.fromkeys(deps)),
                          output_path=target, timeout_sec=step.timeout_sec))

    for scene in scenes:
        for step in per_scene:
            build(scene, step)
    for step in aggregate:
        build(None, step)
    if outputs:
        output_paths({'OUTPUT_RASTER_URI':outputs})
    plan = dict(scenes=len(scenes), output_dir=str(folder), integrity=integrity, sources=sources, nodes=nodes)
    fingerprint(plan)
    return plan


def preview(plan):
    return dict(scene_count=plan['scenes'], total_steps=len(plan['nodes']), output_dir=plan['output_dir'],
                integrity=plan['integrity'], executed=False,
                nodes=[{k:v for k,v in n.items() if k not in ('params','operation')} for n in plan['nodes']])
