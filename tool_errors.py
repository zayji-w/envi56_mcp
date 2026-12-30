"""Expose anticipated validation errors through MCP without publishing tracebacks."""
from functools import wraps
import inspect
from mcp.server.mcpserver.exceptions import ToolError


def tool(mcp, *, annotations):
    def decorate(fn):
        @wraps(fn)
        async def checked(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except (ValueError, FileNotFoundError, FileExistsError, PermissionError) as exc:
                raise ToolError(str(exc)) from exc

        # Resolve module-local aliases (Literal, Method, Stretch) before registration.
        checked.__signature__ = inspect.signature(fn, eval_str=True)
        mcp.tool(annotations=annotations)(checked)
        return fn
    return decorate
