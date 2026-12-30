"""ENVI 5.6 MCP starter. Python 3.12 / MCP SDK 2.2 / Windows."""
from __future__ import annotations

from tool_errors import tool

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any
from uuid import uuid4

from mcp import types
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from gui import GuiBridge
from jobs import JobStore, engine_slot
from output_guard import output_paths
import raster_tools
import desktop_tools
import workflow_tools

ROOT = Path(__file__).resolve().parent
ENGINE = Path(os.environ.get(
    "ENVI_TASKENGINE", r"D:\ENVI\ENVI56\IDL88\bin\bin.x86_64\taskengine.exe"
)).resolve()
RUNTIME = Path(os.environ.get("ENVI_MCP_RUNTIME", str(ROOT / "runtime"))).resolve()
CACHE_TTL_SEC = int(os.environ.get("ENVI_MCP_CACHE_TTL_SEC", "86400"))
STALE_GRACE_SEC = max(0, int(os.environ.get("ENVI_MCP_STALE_GRACE_SEC", "604800")))
gui = GuiBridge(RUNTIME, ENGINE)
logging.basicConfig(level=logging.INFO, stream=sys.stderr)

VERSION = "0.8.0"
mcp = MCPServer(
    "my-envi56",
    version=VERSION,
    instructions=(
        "ENVI 5.6 local Task Engine. Startup never launches ENVI. Catalog and task "
        "definitions are cached on disk for 24 hours by default. Read-only lookups may "
        "return marked stale metadata while refreshing. Use refresh=true "
        "after installing or changing tasks. envi_status defaults to a quick local "
        "check; live=true explicitly checks current ENVI connectivity. "
        "Prefer typed raster tools for common operations. They use ENVI or local GDAL/NumPy "
        "and report the backend. Pass idempotency_key for background execution. "
        "Use absolute, new .dat (ENVI) or .tif output paths. Bands start at 1 in typed tools. "
        "For generic ENVI tasks discover tasks and inspect their parameters "
        "before executing. Use absolute local file paths. This server can run "
        "all installed ENVI tasks; it is a trusted-local adapter, not a file sandbox. "
        "Some tasks write files or contact external services. Select only operations "
        "authorized by the user. ENVI task output does not establish GUI display success."
        " For long processing use envi_submit_task with an idempotency_key, then "
        "envi_job_status or envi_cancel_job. Jobs survive MCP reconnection. "
        "For multiple scenes use envi_plan_workflow before envi_submit_workflow. "
        "Track or resume verified steps via envi_workflow_status and envi_resume_workflow. "
        "For the live desktop, call envi_gui_status, then envi_launch if requested, "
        "then envi_view_state. Use its session, view and layer IDs. Changing raster bands "
        "creates a display layer; use its new ID. envi_open_job_output can register pending "
        "jobs for automatic display. Verify display.state and display.verified separately from job state."
    ),
)
READ = types.ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                             idempotentHint=True, openWorldHint=False)
WRITE = types.ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                              idempotentHint=False, openWorldHint=True)
DISPLAY = types.ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                idempotentHint=False, openWorldHint=False)
SET_DISPLAY = types.ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                    idempotentHint=True, openWorldHint=False)
_lock = asyncio.Lock()
_cache_lock = asyncio.Lock()
_snapshot: dict[str, Any] | None = None
_cache_source = "none"
_engine_invocations = 0
_refresh_task: asyncio.Task | None = None
_refresh_error: str | None = None
_retry_after = 0.0


def _engine_signature() -> dict:
    stat = ENGINE.stat()
    return {"path": str(ENGINE), "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}


def _load_snapshot(*, allow_stale=False) -> dict | None:
    global _snapshot, _cache_source
    ttl = CACHE_TTL_SEC
    if allow_stale and ttl>0:
        ttl += STALE_GRACE_SEC
    try:
        candidate = _snapshot
        if candidate is None or time.time()-candidate["created_at"]>=ttl:
            candidate = json.loads((RUNTIME / "metadata-cache.json").read_text(encoding="utf-8"))
            source = "disk"
        else:
            source = "memory"
        if (candidate["schema"] != 1 or candidate["engine"] != _engine_signature()
                or not 0 <= time.time() - candidate["created_at"] < ttl
                or not isinstance(candidate["definitions"], dict)
                or not candidate["definitions"]):
            _snapshot, _cache_source = None, 'none'
            return None
        _snapshot, _cache_source = candidate, source
        return candidate
    except (OSError, ValueError, KeyError, TypeError):
        _snapshot, _cache_source = None, 'none'
        return None


def _save_snapshot() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    temporary = RUNTIME / ("metadata-cache." + uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(_snapshot, ensure_ascii=False), encoding="utf-8")
    temporary.replace(RUNTIME / "metadata-cache.json")


def _normalize_definition(raw: dict) -> dict:
    result = {key.lower(): value for key, value in raw.items() if key != "PARAMETERS"}
    result["parameters"] = []
    for raw_parameter in raw["PARAMETERS"].values():
        parameter = {key.lower(): value for key, value in raw_parameter.items()}
        parameter["direction"] = parameter.get("direction", "INPUT").lower()
        default = parameter.pop("default", None)
        if default is not None:
            parameter["default_value"] = default
        engine_type = parameter["type"]
        parameter["engine_type"] = engine_type
        if "[" in engine_type:
            parameter["type"], dimensions = engine_type.split("[", 1)
            parameter.setdefault("dimensions", "[" + dimensions)
        elif engine_type.endswith("ARRAY"):
            parameter["type"] = engine_type[:-5]
        result["parameters"].append(parameter)
    return result


def _cache_info() -> dict:
    return {"source": _cache_source, "file": str(RUNTIME / "metadata-cache.json"),
            "age_sec": round(time.time() - _snapshot["created_at"], 3) if _snapshot else None,
            "ttl_sec": CACHE_TTL_SEC, "stale_grace_sec": STALE_GRACE_SEC,
            "stale": bool(_snapshot and time.time()-_snapshot["created_at"]>=CACHE_TTL_SEC),
            "refreshing": _refresh_task is not None and not _refresh_task.done(),
            "last_refresh_error": _refresh_error}


async def _refresh_in_background():
    global _refresh_error, _retry_after
    try:
        await _ensure_snapshot()
    except Exception as exc:
        _refresh_error = type(exc).__name__
        _retry_after = time.monotonic()+30
        logging.warning("Background task catalog refresh failed: %s", exc)


async def _lookup_snapshot(refresh=False):
    """Only discovery may use an expired, same-engine snapshot; never task execution."""
    global _refresh_task
    if not refresh:
        candidate = _load_snapshot(allow_stale=True)
        if candidate is not None:
            if (time.time()-candidate["created_at"]>=CACHE_TTL_SEC
                    and (_refresh_task is None or _refresh_task.done())
                    and not _cache_lock.locked() and time.monotonic()>=_retry_after):
                _refresh_task = asyncio.create_task(_refresh_in_background())
            return candidate
    if _refresh_task is not None and not _refresh_task.done():
        await asyncio.shield(_refresh_task)
        return await _ensure_snapshot()
    return await _ensure_snapshot(refresh)


async def _ensure_snapshot(refresh: bool = False) -> dict:
    global _snapshot, _cache_source, _refresh_error, _retry_after
    async with _cache_lock:
        if not refresh:
            cached = _load_snapshot()
            if cached is not None:
                return cached
        # One ENVI launch collects all definitions, rather than one launch per task.
        raw = (await _invoke("execute", task_name="QueryAllTasks", parameters={})) ["result"]
        definitions = raw["outputParameters"]["TASK_DEFINITIONS"]
        normalized = {_definition["NAME"]: _normalize_definition(_definition)
                      for _definition in definitions.values()}
        _snapshot = {"schema": 1, "engine": _engine_signature(), "created_at": time.time(),
                     "definitions": normalized, "live_health": None}
        _cache_source = "engine"
        _save_snapshot()
        _refresh_error, _retry_after = None, 0.0
        return _snapshot


async def _kill_tree(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill.exe", "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        await killer.wait()
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


async def _invoke(operation: str, timeout_sec: int = 180, **payload: Any) -> dict:
    global _engine_invocations
    if operation == "execute" and not ENGINE.is_file():
        raise ToolError(f"Task Engine not found: {ENGINE}. Set ENVI_TASKENGINE.")
    if not 1 <= timeout_sec <= 3600:
        raise ValueError("timeout_sec must be between 1 and 3600 seconds.")
    async with _lock, engine_slot(RUNTIME):  # Also serialize across MCP processes.
        output_paths(payload.get("parameters", {}))
        started = time.perf_counter()
        job = RUNTIME / "jobs" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid4().hex[:12])
        job.mkdir(parents=True)
        request = {"operation": operation, "engine_path": str(ENGINE),
                   "job_dir": str(job), **payload}
        request_path = job / "request.json"
        request_path.write_text(json.dumps(request, ensure_ascii=False, indent=2), encoding="utf-8")
        environment = os.environ.copy()
        environment.update({"LOCALAPPDATA": str(RUNTIME / "AppData"),
                            "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(ROOT / "worker.py"), str(request_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=str(job), env=environment, **flags,
        )
        if operation == "execute":
            _engine_invocations += 1
        communication = asyncio.create_task(process.communicate())
        try:
            stdout, stderr = await asyncio.wait_for(asyncio.shield(communication), timeout_sec)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            await _kill_tree(process)
            stdout, stderr = await communication
            (job / "stderr.log").write_bytes(stderr)
            state = "timeout" if isinstance(exc, asyncio.TimeoutError) else "cancelled"
            (job / "result.json").write_text(json.dumps({"ok": False, "state": state}), encoding="utf-8")
            if state == "timeout":
                raise ToolError(f"ENVI timed out after {timeout_sec}s; process tree stopped. Logs: {job}") from exc
            raise
        (job / "stderr.log").write_bytes(stderr)
        try:
            response = json.loads(stdout.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            (job / "stdout.log").write_bytes(stdout)
            raise RuntimeError(f"Invalid ENVI worker response; exit={process.returncode}. Logs: {job}") from exc
        (job / "result.json").write_text(json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8")
        if operation == "raster" and response.get("engine_invoked"):
            _engine_invocations += 1
        if process.returncode != 0 or not response.get("ok"):
            raise ToolError(f"ENVI failed: {response.get('error', 'unknown error')}. Logs: {job}")
        return {"result": response["result"], "job_dir": str(job),
                "output_validation": response.get("output_validation", []),
                "validation_scope": response.get("validation_scope"),
                "elapsed_sec": round(time.perf_counter() - started, 4)}


def _task_name(name: str, definitions: dict) -> str:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
        raise ToolError("Invalid ENVI task name. Use envi_list_tasks.")
    matches = {item.casefold(): item for item in definitions}
    if name.casefold() not in matches:
        raise ToolError(f"Unknown task: {name}. Use envi_list_tasks with refresh=true to update the catalog.")
    return matches[name.casefold()]


@tool(mcp, annotations=READ)
async def envi_status(live: bool = False) -> dict:
    """默认只检查本地路径和缓存，快速返回；live=true 才实际启动 ENVI 验证连接。"""
    snapshot = _load_snapshot(allow_stale=not live)
    health = snapshot.get("live_health") if snapshot else None
    if live:
        snapshot = await _ensure_snapshot()
        engine_version = (await _invoke("execute", task_name="GetVersion", parameters={})) ["result"]
        health = {"verified_at_utc": datetime.now(timezone.utc).isoformat(), "engine_version": engine_version}
        snapshot["live_health"] = health
        _save_snapshot()
    return {"version": VERSION, "mode": "live" if live else "quick", "connected": True if live else None,
            "engine_exists": ENGINE.is_file(), "engine_path": str(ENGINE),
            "last_live_check": health, "task_count": len(snapshot["definitions"]) if snapshot else None,
            "cache_ready": snapshot is not None, "cache": _cache_info(),
            "engine_invocations_this_session": _engine_invocations, "python": sys.version.split()[0],
            "mcp": version("mcp"), "envipyengine": version("envipyengine"),
            "runtime_dir": str(RUNTIME)}


@tool(mcp, annotations=READ)
async def envi_list_tasks(keyword: str = "", offset: int = 0, limit: int = 50,
                          refresh: bool = False) -> dict:
    """按任务名检索 ENVI 目录。过期缓存返回 stale 标志并后台更新，refresh=true 等待最新目录。"""
    if offset < 0 or not 1 <= limit <= 250:
        raise ValueError("offset must be >= 0; limit must be 1..250.")
    catalog = sorted((await _lookup_snapshot(refresh))["definitions"])
    matches = [name for name in catalog if keyword.casefold() in name.casefold()]
    end = offset + limit
    return {"installed_total": len(catalog), "matched_total": len(matches),
            "tasks": matches[offset:end], "next_offset": end if end < len(matches) else None,
            "cache": _cache_info()}


@tool(mcp, annotations=READ)
async def envi_task_info(task_name: str, refresh: bool = False) -> dict:
    """从已验证的本地缓存读取任务参数；refresh=true 重新向 ENVI 查询全部定义。"""
    definitions = (await _lookup_snapshot(refresh))["definitions"]
    definition = definitions[_task_name(task_name,definitions)]
    return {**definition, "cache": _cache_info()}


@tool(mcp, annotations=WRITE)
async def envi_run_task(task_name: str, parameters: dict[str, Any], timeout_sec: int = 600) -> dict:
    """执行本机 ENVI 任务。先调用 envi_task_info；无参数任务传 {}。

    栅格输入示例：{"INPUT_RASTER":{"url":"D:/data/input.dat","factory":"URLRaster"}}。
    显式输出文件必须为新绝对路径，输出目录必须新建或为空。此通用接口以本地用户权限运行。
    """
    if not 1 <= timeout_sec <= 3600:
        raise ValueError("timeout_sec must be 1..3600.")
    name, normalized = await _validate_task(task_name, parameters)
    result = await _invoke("execute", timeout_sec=timeout_sec,
                           task_name=name, parameters=normalized)
    return {"task_name": name, **result}


async def _validate_task(task_name: str, parameters: dict) -> tuple[str, dict]:
    definitions = (await _ensure_snapshot())['definitions']
    name = _task_name(task_name,definitions)
    definition = definitions[name]
    inputs = {p["name"].upper(): p for p in definition["parameters"]
              if p.get("direction", "input") == "input"}
    normalized: dict[str, Any] = {}
    for key, value in parameters.items():
        upper = key.upper()
        if upper not in inputs:
            raise ValueError(f"Unknown input parameter: {key}. Use envi_task_info.")
        if upper in normalized:
            raise ValueError(f"Duplicate parameter (case insensitive): {key}")
        if upper.startswith("OUTPUT_") and (upper.endswith("_URI") or upper == "OUTPUT_DIRECTORY"):
            param = inputs[upper]
            values = value if isinstance(value, list) else [value]
            if isinstance(value, list) and not param["engine_type"].endswith("ARRAY"):
                raise ValueError(f"Single path expected: {key}")
            for v in values:
                if v == '*' and param['type'] != 'ENVIVIRTUALIZABLEURI':
                    raise ValueError(f"Virtual output not supported for {key}")
                if v == '!' and not param.get("is_temporary"):
                    raise ValueError(f"Temporary output not supported for {key}")
                if isinstance(v, str) and v not in ('!', '*') and param.get('auto_extension') and not Path(v).suffix:
                    raise ValueError(f"Supply an explicit extension for {key}, e.g. {param['auto_extension']}")
        normalized[upper] = value
    missing = [key for key, p in inputs.items() if p.get("required")
               and "default_value" not in p and key not in normalized]
    if missing:
        raise ValueError(f"Missing required parameters: {', '.join(missing)}")
    return name, normalized


@tool(mcp, annotations=WRITE)
async def envi_submit_task(task_name: str, parameters: dict[str, Any],
                           idempotency_key: str, timeout_sec: int = 600) -> dict:
    """提交后台任务并返回 job_id；相同键和参数重复提交复用任务，改参数须换键。

    后台任务串行执行；执行超时不含排队。显式 OUTPUT_*_URI 必须是未占用绝对路径。
    状态持久化；客户端断开后继续运行。先查询任务定义。不是文件沙箱。
    """
    name, normalized = await _validate_task(task_name, parameters)
    return await asyncio.to_thread(JobStore(RUNTIME).submit, name, normalized,
                                   idempotency_key, timeout_sec, ENGINE)


@tool(mcp, annotations=READ)
async def envi_job_status(job_id: str) -> dict:
    """读取后台任务状态、结果和日志位置。progress=null 表示引擎未提供百分比。预约显示时另查 display.state 和 display.verified。"""
    return JobStore(RUNTIME).status(job_id)


@tool(mcp, annotations=WRITE)
async def envi_cancel_job(job_id: str) -> dict:
    """请求取消排队或运行任务；继续查询直到终态。可能留下部分文件，不自动删除。"""
    return JobStore(RUNTIME).cancel(job_id)


@tool(mcp, annotations=READ)
async def envi_list_jobs(offset: int = 0, limit: int = 20) -> dict:
    """按提交时间倒序分页查看持久化后台任务。"""
    return JobStore(RUNTIME).list(offset, limit)


@tool(mcp, annotations=WRITE)
async def envi_recover_job(job_id: str, resolve: bool = False) -> dict:
    """核对超过 60 秒无心跳的任务。默认仅检查。确认进程退出后 resolve=true 标记中断，保留部分结果。"""
    return await asyncio.to_thread(JobStore(RUNTIME).recover, job_id, resolve)


@tool(mcp, annotations=WRITE)
async def envi_retry_job(job_id: str, idempotency_key: str,
                         output_overrides: dict[str, str] | None = None, timeout_sec: int | None = None) -> dict:
    """重试失败、中断、取消或超时作业，传新的幂等键。部分文件存在时用原输出参数名指定新路径。"""
    return await asyncio.to_thread(JobStore(RUNTIME).retry, job_id, idempotency_key, output_overrides, timeout_sec)


@tool(mcp, annotations=READ)
async def envi_describe_raster(path: str) -> dict:
    """快速读取本地栅格行列、波段、波长、类型、NoData、仿射矩阵、像元大小、坐标系和范围。"""
    from raster_io import describe
    return await asyncio.to_thread(describe, path)


@tool(mcp, annotations=READ)
async def envi_gui_status() -> dict:
    """检查 ENVI 桌面桥接状态。不会启动 ENVI；引擎连接请查 envi_status。"""
    return await gui.status()


@tool(mcp, annotations=DISPLAY)
async def envi_launch(wait_seconds: int = 25) -> dict:
    """启动本机 ENVI 桌面并验证 IDL 桥接。已有会话时报告其状态。"""
    return await gui.launch(wait_seconds)


@tool(mcp, annotations=READ)
async def envi_view_state(session_id: str | None = None) -> dict:
    """读取真实 ENVI 窗口的当前视图、图层及标识。"""
    return await gui.state(session_id)


@tool(mcp, annotations=DISPLAY)
async def envi_open_raster(path: str, session_id: str, view_index: int | None = None,
                           view_id: str | None = None) -> dict:
    """在指定 ENVI 会话的视图加载本地栅格。先读取 envi_view_state。"""
    return await gui.open_raster(path, session_id, view_index, view_id)


@tool(mcp, annotations=SET_DISPLAY)
async def envi_set_layer_visibility(session_id: str, layer_id: str, visible: bool) -> dict:
    """设置 ENVI 视图中指定图层的显隐，含矢量和 ROI 子图层。"""
    return await gui.set_layer_visibility(session_id, layer_id, visible)


@tool(mcp, annotations=SET_DISPLAY)
async def envi_zoom_to_layer(session_id: str, layer_id: str) -> dict:
    """缩放到指定 ENVI 栅格图层的完整范围。"""
    return await gui.zoom_to_layer(session_id, layer_id)


async def _raster_dispatch(name, output, key, timeout, **params):
    if name != 'statistics':
        if not output or not Path(output).is_absolute() or Path(output).suffix.lower() not in {'.dat','.tif','.tiff'}:
            raise ValueError('Expected an absolute new .dat, .tif or .tiff path')
        params['OUTPUT_RASTER_URI'] = output
    if key is not None:
        return await asyncio.to_thread(JobStore(RUNTIME).submit, name, params, key, timeout, ENGINE, 'raster')
    result = await _invoke("raster", timeout_sec=timeout, task_name=name, parameters=params)
    return {"task_name": name, **result}


raster_handlers = raster_tools.register(mcp, READ, WRITE, _raster_dispatch)
desktop_tools.register(mcp, gui, RUNTIME, READ, DISPLAY, WRITE)
workflow_tools.register(mcp, RUNTIME, ENGINE, raster_handlers, READ, WRITE)


if __name__ == "__main__":
    mcp.run(transport="stdio")
