"""One ENVI invocation per process; stdout contains only our JSON response."""
import contextlib
import json
import sys
from pathlib import Path

from output_guard import output_paths, validate_outputs


def execute(request, task_name, parameters):
    import envipyengine
    from envipyengine import Engine

    envipyengine.config.set("engine", request["engine_path"])
    engine = Engine("ENVI", cwd=request["job_dir"])
    return engine.task(task_name).execute(dict(parameters))


def main():
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    invoked = False

    def engine_call(name, params):
        nonlocal invoked
        invoked = True
        return execute(request, name, params)

    try:
        with contextlib.redirect_stdout(sys.stderr):
            parameters = request['parameters']
            output_paths(parameters, prepare=True)
            operation = request["operation"]
            expected = None
            if operation == "execute":
                result = engine_call(request["task_name"], parameters)
                if request["task_name"] == "SubsetRaster" and "SUB_RECT" in parameters:
                    x0, y0, x1, y1 = parameters["SUB_RECT"]
                    expected = dict(width=x1-x0+1, height=y1-y0+1)
            elif operation == "raster":
                from raster_ops import run
                result, expected = run(request["task_name"], parameters, engine_call)
            else:
                raise ValueError(f"Unknown worker operation: {operation}")
            validation = validate_outputs(parameters, expected)
            errors = [item['error'] for item in validation if not item['valid']]
        response = dict(ok=not errors, result=result, output_validation=validation,
                        validation_scope='explicit_outputs' if validation else 'no_explicit_files')
        if errors:
            response["error"] = "Output validation failed: " + " / ".join(errors)
    except Exception as exc:
        response = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
    response["engine_invoked"] = invoked
    print(json.dumps(response, ensure_ascii=False))
    return 0 if response["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
