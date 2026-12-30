"""Test ENVI through Codex's native MCP client, with no model inference."""
import asyncio
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VERIFY_GUI = "--gui" in sys.argv[1:]
EVIDENCE = ROOT / "connection" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
EVIDENCE.mkdir(parents=True, exist_ok=True)
report = {"started_at_utc": datetime.now(timezone.utc).isoformat(),
          "method": "Codex app-server native mcpServer/tool/call over JSON-RPC",
          "model_inference_used": False, "persistent_chat_created": False,
          "server": "my_envi56", "passed": False, "checks": [],
          "evidence_file": str(EVIDENCE / "codex_rpc.jsonl")}


async def main():
    args = [shutil.which("codex") or "codex", "app-server", "--stdio",
            "-c", "mcp_servers.arcgispro.enabled=false",
            "-c", "mcp_servers.node_repl.enabled=false",
            "-c", "mcp_servers.my_envi56.required=true"]
    with (EVIDENCE / "codex.stderr.log").open("wb") as errlog, \
            (EVIDENCE / "codex_rpc.jsonl").open("w", encoding="utf-8") as transcript:
        process = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=errlog, cwd=str(ROOT), creationflags=subprocess.CREATE_NO_WINDOW,limit=4*1024*1024)
        next_id = 0

        def record(direction, payload):
            transcript.write(json.dumps({"direction": direction, "payload": payload}, ensure_ascii=False) + "\n")
            transcript.flush()

        async def send(payload):
            record("sent", payload)
            process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            await process.stdin.drain()

        async def request(method, params=None):
            nonlocal next_id
            next_id += 1
            request_id = next_id
            payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
            if params is not None:
                payload["params"] = params
            await send(payload)
            while True:
                line = await asyncio.wait_for(process.stdout.readline(), 90)
                if not line:
                    raise RuntimeError(f"Codex app-server exited: {process.returncode}; see {EVIDENCE}")
                response = json.loads(line)
                record("received", response)
                if "method" in response and "id" in response:
                    raise RuntimeError(f"Unexpected server request: {response['method']}")
                if response.get("id") == request_id:
                    if "error" in response:
                        raise RuntimeError(response["error"])
                    return response["result"]

        try:
            await request("initialize", {"clientInfo": {"name": "envi-mcp-connectivity-test", "version": "1.0"},
                                         "capabilities": {"experimentalApi": True}})
            await send({"jsonrpc": "2.0", "method": "initialized"})
            context = await request("thread/start", {"cwd": str(ROOT), "ephemeral": True})
            thread_id = context["thread"]["id"]
            report["ephemeral_context_id"] = thread_id
            inventory = await request("mcpServerStatus/list", {"threadId": thread_id, "serverName": "my_envi56"})
            (EVIDENCE / "mcp_inventory.json").write_text(json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8")
            report["inventory"] = inventory
            print("PASS Codex MCP client initialized", flush=True)

            async def call(tool, arguments, expect_error=False):
                start = time.perf_counter()
                response = await request("mcpServer/tool/call", {"threadId": thread_id,
                    "server": "my_envi56", "tool": tool, "arguments": arguments})
                elapsed = time.perf_counter() - start
                result = response.get("structuredContent")
                if result is None and not response.get("isError"):
                    result = json.loads(next(c["text"] for c in response["content"] if c["type"] == "text"))
                passed = bool(response.get("isError")) if expect_error else not response.get("isError")
                report["checks"].append({"tool": tool, "arguments": arguments,
                    "elapsed_sec": round(elapsed, 4), "expected_error": expect_error,
                    "passed": passed, "result": result if result is not None else response})
                if not passed:
                    raise RuntimeError(response)
                print(f"PASS {tool} {elapsed:.4f}s", flush=True)
                return result

            state = await call("envi_status", {})
            report["service_version"] = state.get("version")
            current = next(item for item in inventory["data"] if item["name"]=="my_envi56")
            report["tool_count"] = len(current["tools"])
            assert state["version"]=="0.8.0" and "envi_open_job_output" in current["tools"]
            assert report["tool_count"] == 48
            assert "envi_submit_workflow" in current["tools"]
            workflows = await call("envi_list_workflows", {"limit":1})
            assert isinstance(workflows["workflows"], list)
            if VERIFY_GUI:
                status = await call("envi_gui_status", {})
                assert status["connected"] and len(status["sessions"]) == 1
                live = await call("envi_view_state", {"session_id": status["sessions"][0]["session_id"]})
                assert live["views"]
                view = live['views'][live['current_view_index']]
                raster = next((x for x in view['layers'] if x['type']=='envirasterlayer'),None)
                if raster and status['sessions'][0].get('bridge_version')=='0.7.0':
                    regions = await call("envi_list_rois", {"session_id":live["session_id"],
                        "view_id":view["view_id"],"layer_id":raster["layer_id"],"include_counts":False})
                    assert regions['parent_layer_id']==raster['layer_id'] and isinstance(regions['rois'],list)
                await call("envi_view_state", {"session_id": "invalid"}, expect_error=True)
                jobs = await call("envi_list_jobs", {"limit": 1})
                assert isinstance(jobs["jobs"], list)
                report["passed"] = True
                return
            health = await call("envi_status", {"live": True})
            assert health["connected"] is True
            listing = await call("envi_list_tasks", {"keyword": "Subset"})
            assert "SubsetRaster" in listing["tasks"]
            definition = await call("envi_task_info", {"task_name": "SubsetRaster"})
            assert any(p["name"] == "INPUT_RASTER" for p in definition["parameters"])
            await call("envi_task_info", {"task_name": "NonexistentTaskForBoundaryTest"}, expect_error=True)
            # Self-contained four-pixel test, no user files or live desktop required.
            fixture=EVIDENCE/"two_bands.dat"
            fixture.write_bytes(bytes([1,2,3,4,3,6,9,12]))
            fixture.with_suffix(".hdr").write_text(
                "ENVI\nsamples = 2\nlines = 2\nbands = 2\nheader offset = 0\n"
                "file type = ENVI Standard\ndata type = 1\ninterleave = bsq\nbyte order = 0\n")
            info = await call("envi_describe_raster", {"path":str(fixture)})
            assert info["bands"] == 2
            target = EVIDENCE/"index.tif"
            mask = await call("envi_spectral_index", {"input_path":str(fixture),"output_path":str(target),
                              "index":"NDVI", "bands":{"red":1,"nir":2}})
            assert mask["output_validation"][0]["valid"]
            stats = await call("envi_raster_statistics", {"input_path":str(target)})
            assert stats["result"]["statistics"][0]["mean"]==0.5
            colorized = await call("envi_colorize_raster", {"input_path":str(target),
                "output_path":str(EVIDENCE/"rgb.tif"),"minimum":-1,"maximum":1})
            assert colorized['output_validation'][0]['raster']['bands']==3
            flow = {"output_dir":str(EVIDENCE),"scenes":[{"id":"tiny","inputs":{"bands":str(fixture)}}],
                    "steps":[{"id":"index","tool":"envi_spectral_index","args":{
                        "input_path":"$input.bands","index":"NDVI","bands":{"red":1,"nir":2}}},
                             {"id":"stats","tool":"envi_raster_statistics","args":{"input_path":"$step.index"}}]}
            preview = await call("envi_plan_workflow", flow)
            assert not preview["executed"] and preview["total_steps"]==2
            queued = await call("envi_submit_workflow", {**flow, "idempotency_key":"codex-"+EVIDENCE.name})
            for _ in range(120):
                await asyncio.sleep(.5)
                finished = await call("envi_workflow_status", {"workflow_id":queued["workflow_id"]})
                if finished["state"] not in ("queued","running"):
                    break
            assert finished["state"] == "succeeded"
            readback = await call("envi_job_status", {"job_id":finished["nodes"][1]["job_id"]})
            assert readback["result"]["statistics"][0]["mean"]==0.5
            report["workflow_id"] = queued["workflow_id"]
            report["engine_version"] = health["last_live_check"]["engine_version"]["outputParameters"]
            report["task_count"] = health["task_count"]
            report["passed"] = True
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except BaseException as exc:
        report["error"] = str(exc)
        raise
    finally:
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        report_path = EVIDENCE / ("gui-connection.json" if VERIFY_GUI else "connection.json")
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Report: {report_path}", flush=True)
