"""Exercise the actual MCP GUI tools in a signed-in Windows desktop session."""
from argparse import ArgumentParser
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import sys
from uuid import uuid4

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

ROOT = Path(__file__).resolve().parent
GUI_TOOLS = {
    "envi_gui_status", "envi_launch", "envi_view_state", "envi_open_raster",
    "envi_set_layer_visibility", "envi_zoom_to_layer",
}


async def verify(run, report, chinese_path=False):
    def check(name, condition, detail=None):
        report["checks"].append({"name": name, "passed": bool(condition), "detail": detail})
        print(f"{'PASS' if condition else 'FAIL'} {name}", flush=True)
        if not condition:
            raise AssertionError(f"{name}: {detail!r}")

    # Distinct bands and quadrants give the live view an identifiable test image.
    path = run / "synthetic_gui.dat"
    if chinese_path:
        # On CP936, 乗京 includes a multibyte character ending in a backslash byte.
        path = run / "测试影像_乗京" / "中文图层.dat"
        path.parent.mkdir()
    size = 96
    plane = size * size
    pixels = bytearray(plane * 3)
    for row in range(size):
        for column in range(size):
            pos = row * size + column
            pixels[pos] = 220 if column < size // 2 else 30
            pixels[plane + pos] = 195 if row < size // 2 else 20
            pixels[2 * plane + pos] = 245 if row > column else 15
    path.write_bytes(pixels)
    path.with_suffix(".hdr").write_text(
        f"ENVI\nsamples = {size}\nlines = {size}\nbands = 3\nheader offset = 0\n"
        "file type = ENVI Standard\ndata type = 1\ninterleave = bsq\nbyte order = 0\n"
        "default bands = {1, 2, 3}\n", encoding="ascii")

    parameters = StdioServerParameters(
        command=sys.executable, args=["-u", str(ROOT / "server.py")],
        env={**os.environ, "PYTHONUTF8": "1"}, cwd=str(ROOT),
    )
    with (run / "mcp.stderr.log").open("w", encoding="utf-8") as stderr:
        async with stdio_client(parameters, errlog=stderr) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=90) as client:
                initialized = await client.initialize()
                names = {tool.name for tool in (await client.list_tools()).tools}
                check("discovered_gui_tools", GUI_TOOLS <= names, sorted(names))
                report["server_version"] = initialized.server_info.version

                async def call(tool, arguments=None, expect_error=False):
                    response = await client.call_tool(tool, arguments or {})
                    raw = response.model_dump(mode="json", by_alias=True)
                    report["calls"].append({"tool": tool, "arguments": arguments or {}, "response": raw})
                    if expect_error:
                        check(f"reject_{tool}", response.is_error, raw)
                        return None
                    if response.is_error:
                        raise RuntimeError(f"{tool}: {raw}")
                    return raw.get("structuredContent") or json.loads(response.content[0].text)

                await call("envi_gui_status")
                launch = await call("envi_launch", {"wait_seconds": 60})
                check("live_window_bridge_ready", launch.get("ready"), launch)
                session_id = launch["session_id"]
                session = {"session_id": session_id}
                before = await call("envi_view_state", session)
                check("reads_native_view", bool(before.get("views")), before)
                known = {layer["layer_id"] for view in before["views"] for layer in view["layers"]}
                await call("envi_open_raster", {"path": str(path.with_name("missing.dat")), **session}, True)
                await call("envi_open_raster", {"path": str(path), "session_id": uuid4().hex}, True)
                opened = await call("envi_open_raster", {"path": str(path), **session})
                layer_id = opened["layer"]["layer_id"]

                async def layer_snapshot():
                    state = await call("envi_view_state", session)
                    return {layer["layer_id"]: layer for view in state["views"] for layer in view["layers"]}

                layers = await layer_snapshot()
                check("live_view_contains_test_raster", layer_id in layers and
                      Path(layers[layer_id]["path"]).resolve() == path, layers)
                if chinese_path:
                    check("chinese_layer_name_round_trips", layers[layer_id]["name"] == path.name,
                          layers[layer_id]["name"])
                check("other_layers_preserved", known <= set(layers), sorted(known))
                repeated = await call("envi_open_raster", {"path": str(path), **session})
                check("reuses_existing_layer", repeated["layer"]["layer_id"] == layer_id)
                await call("envi_set_layer_visibility", {**session, "layer_id": layer_id, "visible": False})
                check("layer_hidden_readback", (await layer_snapshot())[layer_id]["visible"] is False)
                await call("envi_set_layer_visibility", {**session, "layer_id": layer_id, "visible": True})
                check("layer_shown_readback", (await layer_snapshot())[layer_id]["visible"] is True)
                zoomed = await call("envi_zoom_to_layer", {**session, "layer_id": layer_id})
                check("zoom_completed_on_target", zoomed["layer"]["layer_id"] == layer_id, zoomed)
                reconnected = await call("envi_launch", {"wait_seconds": 1})
                check("launch_reuses_ready_session", reconnected.get("ready") and
                      reconnected.get("session_id") == session_id and not reconnected.get("started"), reconnected)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--chinese-path", action="store_true",
                        help="Test a raster in a Chinese directory with a Chinese filename")
    arguments = parser.parse_args()
    run = ROOT / "validation" / ("gui_" + uuid4().hex[:10])
    run.mkdir(parents=True)
    report = {"started_at_utc": datetime.now(timezone.utc).isoformat(),
              "method": "MCP SDK stdio and native ENVI desktop", "checks": [], "calls": [], "passed": False,
              "chinese_path": arguments.chinese_path}
    try:
        asyncio.run(verify(run, report, arguments.chinese_path))
        report["passed"] = True
    except BaseException as exc:
        report["error"] = str(exc)
        raise
    finally:
        (run / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Report: {run / 'report.json'}", flush=True)
