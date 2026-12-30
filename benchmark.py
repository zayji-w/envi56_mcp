"""Compare real stdio calls; the old installation is read-only reference input."""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent
EVIDENCE = ROOT / "performance" / uuid4().hex[:8]
EVIDENCE.mkdir(parents=True)
OLD = Path(os.environ["ENVI_MCP_REFERENCE"]) if os.environ.get("ENVI_MCP_REFERENCE") else None
ENGINE = os.environ.get("ENVI_TASKENGINE", r"D:\ENVI\ENVI56\IDL88\bin\bin.x86_64\taskengine.exe")
report = {"measured_at_utc": datetime.now(timezone.utc).isoformat(),
          "method": "official MCP client, real stdio servers, elapsed wall clock",
          "scope": "startup and queries only; no large-raster speed claim",
          "records": [], "passed": False, "evidence_dir": str(EVIDENCE)}


async def measure(label, old=False, restart=False):
    initial_cache_ready = False
    env = os.environ.copy()
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "ENVI_ENGINE": ENGINE})
    if old:
        env["PYTHONPATH"] = str(OLD / "src")
        env["LOCALAPPDATA"] = str(EVIDENCE / "old-AppData")
        spec = StdioServerParameters(command=str(OLD / ".venv312/Scripts/python.exe"),
                                    args=["-m", "envi_mcp.server"], env=env, cwd=str(EVIDENCE))
        queries = [("connect_live", "check_envi_connectivity", {}),
                   ("list_cached", "list_envi_tasks", {"filter_str": "Subset"}),
                   ("info_first", "get_envi_task_info", {"task_name": "SubsetRaster"}),
                   ("info_repeat_1", "get_envi_task_info", {"task_name": "SubsetRaster"}),
                   ("info_repeat_2", "get_envi_task_info", {"task_name": "SubsetRaster"})]
    else:
        env["ENVI_MCP_RUNTIME"] = str(ROOT / "runtime")
        spec = StdioServerParameters(command=sys.executable, args=["-u", str(ROOT / "server.py")],
                                    env=env, cwd=str(ROOT))
        queries = [("status_quick", "envi_status", {}),
                   ("list_first", "envi_list_tasks", {"keyword": "Subset"}),
                   ("list_cached", "envi_list_tasks", {"keyword": "Subset"}),
                   ("info_first", "envi_task_info", {"task_name": "SubsetRaster"}),
                   ("info_repeat_1", "envi_task_info", {"task_name": "SubsetRaster"}),
                   ("info_repeat_2", "envi_task_info", {"task_name": "SubsetRaster"}),
                   ("status_after_queries", "envi_status", {})]
    t0 = time.perf_counter()
    with (EVIDENCE / (label + ".stderr.log")).open("w", encoding="utf-8") as errlog:
        async with stdio_client(spec, errlog=errlog) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=240) as session:
                init = await session.initialize()
                report["records"].append({"server": label, "operation": "startup_handshake",
                                          "seconds": round(time.perf_counter()-t0, 6),
                                          "name": init.server_info.name})
                for operation, tool, arguments in queries:
                    start = time.perf_counter()
                    response = await session.call_tool(tool, arguments)
                    elapsed = time.perf_counter() - start
                    raw = response.model_dump(mode="json", by_alias=True)
                    if response.is_error:
                        raise RuntimeError(raw)
                    data = raw.get("structuredContent")
                    if data is None:
                        data = json.loads(next(c.text for c in response.content if c.type == "text"))
                    if data.get("success") is False:
                        raise RuntimeError(data)
                    record = {"server": label, "operation": operation, "seconds": round(elapsed, 6),
                              "tool": tool, "arguments": arguments, "result": data}
                    report["records"].append(record)
                    print(f"{label} {operation}: {elapsed:.4f}s", flush=True)
                    if not old and operation == "status_quick":
                        initial_cache_ready = data["cache_ready"]
                    if not old and operation == "status_after_queries":
                        expected = 0 if initial_cache_ready else 1
                        if data["engine_invocations_this_session"] != expected:
                            raise AssertionError(f"Expected {expected} ENVI launches: {data}")
                        if restart and not initial_cache_ready:
                            raise AssertionError("Restart did not reuse disk cache")


async def main():
    if OLD is not None:
        await measure("reference_old", old=True)
    await measure("new_first_session")
    await measure("new_restarted_session", restart=True)
    report["passed"] = True


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except BaseException as exc:
        report["error"] = str(exc)
        raise
    finally:
        (ROOT / "performance.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Report: {ROOT / 'performance.json'}", flush=True)
