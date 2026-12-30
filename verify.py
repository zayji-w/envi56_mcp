"""Real MCP stdio integration test against the installed ENVI engine."""
import asyncio
import hashlib
import json
import os
import re
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent
RUN = ROOT / "validation" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid4().hex[:8])
RUN.mkdir(parents=True)
report = {"started_at_utc": datetime.now(timezone.utc).isoformat(),
          "python_executable": sys.executable, "transport": "stdio",
          "verification_method": "official MCP SDK client starts server.py and calls tools",
          "codex_host_integration_verified": False, "envi_gui_verified": False,
          "checks": [], "evidence_dir": str(RUN), "passed": False}
events = []


def check(name, passed, detail=None):
    report["checks"].append({"name": name, "passed": bool(passed), "detail": detail})
    print(f"{'PASS' if passed else 'FAIL'} {name}", flush=True)
    if not passed:
        raise AssertionError(f"Check failed: {name}: {detail}")


async def main():
    environment = os.environ.copy()
    environment.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
                        "ENVI_MCP_RUNTIME": str(RUN / "runtime")})
    server = StdioServerParameters(command=sys.executable,
                                   args=["-u", str(ROOT / "server.py")],
                                   env=environment, cwd=str(ROOT))
    with (RUN / "mcp.stderr.log").open("w", encoding="utf-8") as errlog:
        async with stdio_client(server, errlog=errlog) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=240) as session:
                initialized = await session.initialize()
                events.append({"method": "initialize", "result": initialized.model_dump(mode="json", by_alias=True)})
                check("mcp_initialize", initialized.server_info.name == "my-envi56",
                      {"server": initialized.server_info.name, "protocol": initialized.protocol_version})
                tools = await session.list_tools()
                names = [t.name for t in tools.tools]
                events.append({"method": "tools/list", "result": tools.model_dump(mode="json", by_alias=True)})
                check("core_tools_discovered", set(names) >= {
                    "envi_status", "envi_list_tasks", "envi_task_info", "envi_run_task",
                    "envi_submit_task", "envi_job_status", "envi_cancel_job", "envi_list_jobs",
                    "envi_gui_status", "envi_launch", "envi_view_state", "envi_open_raster",
                    "envi_set_layer_visibility", "envi_zoom_to_layer",
                    "envi_describe_raster", "envi_retry_job", "envi_recover_job"}, names)

                async def call(name, arguments, expect_error=False):
                    response = await session.call_tool(name, arguments)
                    raw = response.model_dump(mode="json", by_alias=True)
                    events.append({"method": "tools/call", "name": name,
                                   "arguments": arguments, "result": raw})
                    if expect_error:
                        check(f"reject_{arguments.get('task_name', name)}", response.is_error, raw)
                        return raw
                    if response.is_error:
                        raise RuntimeError(json.dumps(raw, ensure_ascii=False))
                    result = raw.get("structuredContent")
                    if result is None:
                        result = json.loads(next(c.text for c in response.content if c.type == "text"))
                    return result

                quick = await call("envi_status", {})
                check("quick_status_does_not_launch_envi", quick["engine_invocations_this_session"] == 0 and
                      quick["connected"] is None and quick["mode"] == "quick", quick)
                status = await call("envi_status", {"live": True})
                report["engine_status"] = status
                check("envi_connected", status["connected"] and status["task_count"] > 0, status)
                listing = await call("envi_list_tasks", {"keyword": "Subset", "limit": 50})
                check("task_search", "SubsetRaster" in listing["tasks"], listing)
                definition = await call("envi_task_info", {"task_name": "SubsetRaster"})
                check("task_parameters", any(p["name"] == "INPUT_RASTER" for p in definition["parameters"]))
                cached_status = await call("envi_status", {})
                check("metadata_queries_do_not_restart_envi", cached_status["engine_invocations_this_session"] == 2)
                refreshed = await call("envi_list_tasks", {"keyword": "Subset", "refresh": True})
                refresh_status = await call("envi_status", {})
                check("explicit_refresh_updates_cache", refreshed["tasks"] == listing["tasks"] and
                      refresh_status["engine_invocations_this_session"] == 3)
                queried = await call("envi_run_task", {"task_name": "QueryTaskCatalog", "parameters": {}})
                tasks = queried["result"]["outputParameters"]["TASKS"]
                check("execute_parameterless_task", len(tasks) == status["task_count"], len(tasks))

                await call("envi_run_task", {"task_name": "NonexistentTaskForBoundaryTest", "parameters": {}}, True)
                await call("envi_run_task", {"task_name": "../SubsetRaster", "parameters": {}}, True)
                await call("envi_run_task", {"task_name": "SubsetRaster", "parameters": {}}, True)
                await call("envi_run_task", {"task_name": "QueryTaskCatalog", "parameters": {"BOGUS": 1}}, True)

                fixture = RUN / "synthetic_input.dat"
                fixture.write_bytes(struct.pack("<16H", *range(16)))
                fixture.with_suffix(".hdr").write_text(
                    "ENVI\nsamples = 4\nlines = 4\nbands = 1\nheader offset = 0\n"
                    "file type = ENVI Standard\ndata type = 12\ninterleave = bsq\nbyte order = 0\n",
                    encoding="ascii")
                target = RUN / "synthetic_subset.dat"
                crop = await call("envi_run_task", {"task_name": "SubsetRaster", "parameters": {
                    "INPUT_RASTER": {"url": str(fixture), "factory": "URLRaster"},
                    "SUB_RECT": [1, 1, 2, 2], "OUTPUT_RASTER_URI": str(target)}, "timeout_sec": 180})
                check("subset_files_exist", target.is_file() and target.with_suffix(".hdr").is_file(), crop)
                pixels = list(struct.unpack("<4H", target.read_bytes()))
                check("subset_pixel_values", pixels == [5, 6, 9, 10], pixels)
                header = target.with_suffix(".hdr").read_text(encoding="ascii")
                check("subset_dimensions", bool(re.search(r"(?m)^samples\s*=\s*2\s*$", header)) and
                      bool(re.search(r"(?m)^lines\s*=\s*2\s*$", header)), header)
                check("raster_readback", crop['output_validation'][0]['raster']['bands']==1)
                meta = await call("envi_describe_raster", {"path":str(target)})
                check("inspect_local_raster", meta['width']==2 and meta['height']==2 and meta['dtype']=='uint16')
                source = {"url": str(fixture), "factory": "URLRaster"}
                await call("envi_run_task", {"task_name":"SubsetRaster", "parameters":{
                    "INPUT_RASTER":source,"SUB_RECT":[0,0,1,1],"OUTPUT_RASTER_URI":str(target)}},True)
                check("existing_output_unchanged", list(struct.unpack("<4H", target.read_bytes()))==pixels)
                await call("envi_run_task", {"task_name":"ExportRastersToDirectory","parameters":{
                    "INPUT_RASTERS":[source],"OUTPUT_DIRECTORY":str(RUN)}},True)
                exported = await call("envi_run_task", {"task_name":"ExportRastersToDirectory","parameters":{
                    "INPUT_RASTERS":[source],"OUTPUT_DIRECTORY":str(RUN/"exported")}})
                check("verified_directory",exported['output_validation'][0]['raster_count']==1,exported)
                report["passed"] = True


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except BaseException as exc:
        report["error"] = str(exc)
        raise
    finally:
        report["source_sha256"] = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                                   for name in ("server.py", "worker.py", "requirements.lock.txt")}
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        (RUN / "mcp_calls.json").write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8")
        (RUN / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Report: {RUN / 'report.json'}", flush=True)
