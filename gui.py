"""Bridge between the MCP server and the native ENVI/IDL desktop session."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

from mcp.server.mcpserver.exceptions import ToolError


BRIDGE_SOURCE = Path(__file__).resolve().parent / "gui" / "envi_mcp_bridge_start.pro"
SESSION_ID = re.compile(r"[0-9a-f]{32}")
LAYER_ID = re.compile(r"l[0-9]{1,20}")
VIEW_ID = re.compile(r"v[0-9]{1,20}")
DESKTOP_IMAGES = {"envi_idl.exe", "idl.exe", "idlde.exe", "idlrt.exe"}
LAUNCH_MUTEX = r"Local\ENVI-MCP.GUI.Launch"
HEARTBEAT_SEC = 12
STARTUP_SEC = 120
RESPONSE_BYTES = 4 * 1024 * 1024


def _write_json(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("ascii"))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path, limit: int, *, legacy_idl_response: bool = False) -> dict:
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Bridge message exceeds its byte limit")
    # Unmarked IDL 8.8 bridges serialize strings in the Windows ANSI code page.
    result = json.loads(raw.decode("mbcs") if legacy_idl_response else raw)
    if not isinstance(result, dict):
        raise ValueError("Bridge message must be a JSON object")
    return result


def _desktop_processes() -> dict[int, str]:
    if os.name != "nt":
        raise ToolError("ENVI desktop tools require the signed-in Windows session")
    import win32ts

    session = win32ts.ProcessIdToSessionId(os.getpid())
    if session == 0:
        raise ToolError("ENVI desktop tools require the signed-in Windows session")
    return {
        pid: name
        for session_id, pid, name, _ in win32ts.WTSEnumerateProcesses(None)
        if session_id == session and name.casefold() in DESKTOP_IMAGES
    }


def _desktop_launch(session_dir: Path, executable: Path) -> None:
    # Explorer starts this helper outside of the MCP stdio client's process tree.
    import pythoncom
    import win32com.client
    import win32con

    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    try:
        windows = win32com.client.Dispatch("Shell.Application").Windows()
        hwnd = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        desktop = windows.FindWindowSW(0, pythoncom.Empty, 8, hwnd, 1)
        if desktop is None:
            raise ToolError("Windows Explorer desktop is unavailable")
        arguments = subprocess.list2cmdline([str(Path(__file__).resolve()), str(session_dir), str(executable)])
        desktop.Document.Application.ShellExecute(
            sys.executable, arguments, str(session_dir), "open", win32con.SW_HIDE,
        )
    finally:
        pythoncom.CoUninitialize()


def _start_idl(session_dir: Path, executable: Path) -> None:
    try:
        environment = {**os.environ, "IDL_STARTUP": str(session_dir / "launch.pro")}
        with (session_dir / "startup.log").open("ab") as log:
            process = subprocess.Popen(
                [str(executable)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                cwd=executable.parent, env=environment, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            _write_json(session_dir / "process.json", {"pid": process.pid})
            exit_code = process.wait()
        _write_json(session_dir / "exit.json", {"exit_code": exit_code})
    except Exception as exc:
        _write_json(session_dir / "exit.json", {"error": str(exc)})
        raise


def _local_raster(path: str) -> str:
    if not re.match(r"^[A-Za-z]:[\\/]", path) or ":" in path[2:]:
        raise ToolError("Raster must be an existing file on a local drive")
    try:
        source = Path(path).resolve(strict=True)
        import win32file

        if (
            not source.is_file()
            or not source.drive or source.drive.startswith("\\")
            or win32file.GetDriveType(source.anchor) not in (2, 3, 5, 6)
        ):
            raise ToolError("Raster must be an existing file on a local drive")
    except (OSError, ValueError) as exc:
        raise ToolError("Raster file is missing or unreadable") from exc
    filename = str(source)
    try:
        if filename.encode("mbcs").decode("mbcs") == filename:
            return filename
    except UnicodeError:
        pass
    raise ToolError("ENVI 5.6 needs a raster path representable in the Windows ANSI code page")


class GuiBridge:
    def __init__(self, runtime: Path, taskengine: Path):
        self.root = runtime / "gui"
        self.executable = Path(os.environ.get("ENVI_IDL_EXE", taskengine.with_name("envi_idl.exe"))).resolve()

    def _scan(self) -> dict:
        pids = _desktop_processes()
        now = time.time()
        ready = []
        pending = []
        if self.root.is_dir():
            for directory in self.root.iterdir():
                if not SESSION_ID.fullmatch(directory.name) or not directory.is_dir():
                    continue
                try:
                    state = _read_json(directory / "state.json", 16384)
                    heartbeat = state["heartbeat_at"]
                    if (type(heartbeat) in (int, float) and state["session_id"] == directory.name
                            and state["protocol_version"] == 1
                            and state["ui_connected"] in (True, 1) and type(state["pid"]) is int
                            and state["pid"] in pids and 0 <= now - heartbeat <= HEARTBEAT_SEC):
                        ready.append({**state, "heartbeat_age_sec": round(now - heartbeat, 2)})
                        continue
                except (OSError, KeyError, TypeError, ValueError):
                    pass
                try:
                    launch = _read_json(directory / "launch.json", 4096)
                    if 0 <= now - launch["started_at"] <= STARTUP_SEC and not (directory / "exit.json").exists():
                        pending.append(directory.name)
                except (OSError, KeyError, TypeError, ValueError):
                    pass
        if ready:
            state = "ready" if len(ready) == 1 else "multiple_sessions"
        elif pending:
            state = "starting"
        else:
            state = "bridge_unavailable" if pids else "not_running"
        return {"state": state, "connected": bool(ready), "sessions": ready,
                "running_pids": sorted(pids), "pending_sessions": pending}

    async def status(self) -> dict:
        return await asyncio.to_thread(self._scan)

    def _prepare(self, *, launch: bool) -> Path:
        if not BRIDGE_SOURCE.is_file():
            raise ToolError(f"IDL bridge source is missing: {BRIDGE_SOURCE}")
        session_id = uuid4().hex
        directory = self.root / session_id
        (directory / "requests").mkdir(parents=True)
        (directory / "responses").mkdir()
        (directory / "exports").mkdir()
        # Double quotes in Windows paths are disallowed, including paths used by .COMPILE.
        setup = f'.compile "{BRIDGE_SOURCE.as_posix()}"\n'
        idl_path = directory.as_posix().replace("'", "''")
        start = f"ENVI_MCP_BRIDGE_START, '{idl_path}', '{session_id}'\n"
        if launch:
            script = setup + "envi_mcp_app=ENVI(/EXIT_IDL)\n" + start
            filename = "launch.pro"
        else:
            script = setup + start
            filename = "attach.pro"
        (directory / filename).write_text(script, encoding="mbcs", newline="\r\n")
        return directory

    def _find_or_start(self) -> tuple[str | None, bool, dict | None]:
        if os.name != "nt":
            raise ToolError("ENVI desktop tools require Windows")
        import win32event

        mutex = win32event.CreateMutex(None, False, LAUNCH_MUTEX)
        try:
            lock_result = win32event.WaitForSingleObject(mutex, 1000)
            if lock_result not in (win32event.WAIT_OBJECT_0, win32event.WAIT_ABANDONED_0):
                return None, False, {"state": "launch_in_progress", "ready": False, "started": False}
            try:
                status = self._scan()
                sessions = status["sessions"]
                pending = status["pending_sessions"]
                if len(sessions) > 1 or len(pending) > 1:
                    return None, False, {**status, "ready": False, "started": False}
                if sessions:
                    return sessions[0]["session_id"], False, None
                if pending:
                    return pending[0], False, None
                if status["running_pids"]:
                    result = {**status, "ready": False, "started": False}
                    if len(status["running_pids"]) == 1:
                        processes = _desktop_processes()
                        image = processes.get(status["running_pids"][0], "").lower()
                        if image in {"idl.exe", "idlde.exe", "envi_idl.exe"}:
                            directory = self._prepare(launch=False)
                            result["attach_script"] = str(directory / "attach.pro")
                            result["attach_command"] = '@"' + (directory / "attach.pro").as_posix() + '"'
                    return None, False, result
                if self.executable.name.casefold() != "envi_idl.exe" or not self.executable.is_file():
                    raise ToolError("Set ENVI_IDL_EXE to the envi_idl.exe bundled with ENVI 5.6")
                directory = self._prepare(launch=True)
                _write_json(directory / "launch.json", {"started_at": time.time()})
                try:
                    _desktop_launch(directory, self.executable)
                except Exception as exc:
                    _write_json(directory / "exit.json", {"error": str(exc)})
                    raise ToolError(f"Windows could not launch ENVI: {exc}") from exc
                return directory.name, True, None
            finally:
                win32event.ReleaseMutex(mutex)
        finally:
            mutex.Close()

    async def launch(self, wait_seconds: int = 25) -> dict:
        if not 1 <= wait_seconds <= 60:
            raise ToolError("wait_seconds must be between 1 and 60")
        deadline = time.monotonic() + wait_seconds
        session_id, started, early = await asyncio.to_thread(self._find_or_start)
        if early is not None:
            return early
        directory = self.root / session_id
        log = str(directory / "startup.log")
        while True:
            status = await self.status()
            bridge = next((session for session in status["sessions"] if session["session_id"] == session_id), None)
            if bridge:
                return {"state": "ready", "connected": True, "ready": True, "started": started,
                        "session_id": session_id, "pid": bridge["pid"], "bridge": bridge}
            if (directory / "exit.json").is_file():
                result = _read_json(directory / "exit.json", 16384)
                return {"state": "process_exited", "connected": False, "ready": False,
                        "started": started, "session_id": session_id, "log": log, **result}
            if time.monotonic() >= deadline:
                return {"state": "starting", "connected": False, "ready": False, "started": started,
                        "session_id": session_id, "log": log}
            await asyncio.sleep(.2)

    async def _request(self, operation: str, args: dict, session_id: str | None, timeout: float) -> dict:
        if session_id is not None and not SESSION_ID.fullmatch(session_id):
            raise ToolError("Invalid ENVI session_id")
        ready = (await self.status())["sessions"]
        if session_id is not None:
            ready = [session for session in ready if session["session_id"] == session_id]
        if len(ready) != 1:
            raise ToolError("ENVI bridge session is unavailable or ambiguous. Check envi_gui_status for a live session_id")
        session_id = ready[0]["session_id"]
        if (operation not in {"state", "open_raster", "set_layer_visibility", "zoom_to_layer"}
                and ready[0].get("bridge_version") != "0.7.0"):
            raise ToolError("This ENVI window uses an older bridge. Reopen ENVI with the 0.7 bridge.")
        legacy_idl_response = ready[0].get("response_encoding") != "utf-8"
        directory = self.root / session_id
        request_id = uuid4().hex
        request = directory / "requests" / f"{request_id}.json"
        response = directory / "responses" / f"{request_id}.json"
        deadline = time.monotonic() + timeout
        payload = {"id": request_id, "session_id": session_id, "operation": operation,
                   "args": args, "deadline_at": time.time() + timeout}
        if len(json.dumps(payload, ensure_ascii=True, allow_nan=False)) > 65536:
            raise ToolError("Bridge request exceeds 64 KiB. Use a smaller geometry or import an ROI file.")
        _write_json(request, payload)
        try:
            while True:
                try:
                    result = _read_json(response, RESPONSE_BYTES, legacy_idl_response=legacy_idl_response)
                except (FileNotFoundError, PermissionError):
                    if time.monotonic() >= deadline:
                        raise ToolError("ENVI did not respond before the deadline. Recheck live view state before retrying")
                except ValueError as exc:
                    raise ToolError(f"Invalid ENVI desktop response: {exc}") from exc
                else:
                    if result.get("id") != request_id or result.get("session_id") != session_id:
                        raise ToolError("Mismatched ENVI desktop response")
                    if result.get("ok") not in (True, 1):
                        raise ToolError(f"ENVI desktop error: {result.get('error', 'unknown error')}")
                    if not isinstance(result.get("result"), dict):
                        raise ToolError("ENVI desktop response is missing a result object")
                    return result["result"]
                await asyncio.sleep(.04)
        finally:
            # A request may already have been claimed by IDL. Never repeat it here.
            try:
                request.unlink(missing_ok=True)
                response.unlink(missing_ok=True)
            except PermissionError:
                pass

    async def state(self, session_id: str | None = None) -> dict:
        return await self._request("state", {}, session_id, timeout=5)

    async def view(self, session_id: str, view_id: str) -> dict:
        if not VIEW_ID.fullmatch(view_id):
            raise ToolError("Invalid view_id")
        state = await self.state(session_id)
        for view in state['views']:
            if view['view_id'] == view_id:
                return view
        raise ToolError("Target view is no longer available")

    async def action(self, operation: str, session_id: str, view_id: str,
                     layer_id: str | None = None, **values) -> dict:
        if not SESSION_ID.fullmatch(session_id) or not VIEW_ID.fullmatch(view_id):
            raise ToolError("Use current session_id and view_id from envi_view_state")
        args = {"view_id": view_id, **{k:v for k,v in values.items() if v is not None}}
        if layer_id is not None:
            if not LAYER_ID.fullmatch(layer_id):
                raise ToolError("Invalid layer_id")
            args['layer_id'] = layer_id
        result = await self._request(operation, args, session_id, timeout=40)
        if result.get('session_id') != session_id or result.get('view_id') != view_id:
            raise ToolError("The target session or view changed during execution")
        return result

    async def open_raster(self, path: str, session_id: str, view_index: int | None = None,
                          view_id: str | None = None) -> dict:
        args = {"path": _local_raster(path)}
        if view_index is not None:
            if view_index < 0:
                raise ToolError("view_index is zero-based and cannot be negative")
            args["view_index"] = view_index
        if view_id is not None:
            if not VIEW_ID.fullmatch(view_id):
                raise ToolError("Use a view_id from envi_view_state")
            args["view_id"] = view_id
        return await self._request("open_raster", args, session_id, timeout=25)

    async def set_layer_visibility(self, session_id: str, layer_id: str, visible: bool) -> dict:
        if not LAYER_ID.fullmatch(layer_id):
            raise ToolError("Use a layer_id from envi_view_state")
        return await self._request("set_layer_visibility", {"layer_id": layer_id, "visible": visible}, session_id, timeout=5)

    async def zoom_to_layer(self, session_id: str, layer_id: str) -> dict:
        if not LAYER_ID.fullmatch(layer_id):
            raise ToolError("Use a layer_id from envi_view_state")
        return await self._request("zoom_to_layer", {"layer_id": layer_id}, session_id, timeout=5)


if __name__ == "__main__":
    _start_idl(Path(sys.argv[1]), Path(sys.argv[2]))
