"""Reference fake-runner backend: a credential-free lifecycle contract.

Echo launches a small Python runner instead of a provider CLI. It exists so the
registration seam, routing, settings validation, spawn supervision,
exit-trailer handling and run-directory cleanup can be exercised in contract
tests and on a mock board without credentials, network or a paid provider run.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

from ..common import WorkerLaunchContext, worker_log
from ..config import hermes_root
from ..process_group import supervise

RUNNER = Path(__file__).with_name("echo_runner.py")


def defaults() -> dict[str, Any]:
    return {
        "enabled": False,
        "binary": sys.executable,
        "model": "",
        "reasoning_effort": "",
        "exit_code": 0,
        "heartbeat_seconds": 0.0,
        "duration_seconds": 0.0,
    }


def validate_settings(entry: dict[str, Any]) -> dict[str, Any]:
    """Normalize echo settings and preserve unknown user fields."""
    if not isinstance(entry, Mapping):
        raise ValueError("workers.echo must be an object")
    result = dict(entry)
    if not str(result.get("binary") or "").strip():
        raise ValueError("workers.echo.binary is required")
    exit_code = result.get("exit_code", 0)
    if (
        isinstance(exit_code, bool)
        or not isinstance(exit_code, int)
        or not 0 <= exit_code <= 255
    ):
        raise ValueError("workers.echo.exit_code must be an integer in 0-255")
    for key in ("heartbeat_seconds", "duration_seconds"):
        value = result.get(key, 0.0)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError(f"workers.echo.{key} must be a finite non-negative number")
    return result


def validate_selection(
    entry: dict[str, Any], *, models: list[dict[str, Any]] | None = None
) -> None:
    """Reject an enabled selection whose executable cannot run."""
    del models
    if not bool(entry.get("enabled")):
        return
    binary = Path(str(entry.get("binary") or "")).expanduser()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError(f"Echo worker executable is unavailable: {binary}")


def model_options(
    entry: dict[str, Any],
    *,
    model: str,
    refresh: bool = False,
    scope: str = "",
    models_loader: Any = None,
) -> dict[str, Any]:
    del entry, model, refresh, scope, models_loader
    return {"options": [], "default": "", "source": "echo"}


def list_models(config: dict[str, Any], *, refresh: bool = False) -> list[dict[str, Any]]:
    del config, refresh
    return []


def doctor(config: dict[str, Any]) -> dict[str, Any]:
    """Local readiness only: executable and interpreter version. Never spawns."""
    entry = dict((config.get("workers") or {}).get("echo") or defaults())
    binary = Path(str(entry.get("binary") or sys.executable)).expanduser()
    result: dict[str, Any] = {
        "backend": "echo",
        "binary": str(binary),
        "binary_ok": binary.is_file() and os.access(binary, os.X_OK),
    }
    if not result["binary_ok"]:
        result.update({"ok": False, "error": "Echo executable is unavailable"})
        return result
    try:
        run = subprocess.run(
            [str(binary), "--version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result.update({"ok": False, "error": str(exc)})
        return result
    result["version"] = (run.stdout or run.stderr).strip()
    result["version_ok"] = run.returncode == 0
    result["ok"] = run.returncode == 0
    return result


def _entry(config: dict[str, Any]) -> dict[str, Any]:
    return dict((config.get("workers") or {}).get("echo") or {})


def spawn(launch: WorkerLaunchContext, *, config: dict[str, Any]) -> int:
    """Launch the fake runner detached; the watchdog owns its process group."""
    task = launch.task
    entry = validate_settings({**defaults(), **_entry(config)})
    binary = Path(str(entry["binary"])).expanduser()
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError(f"Echo worker executable is unavailable: {binary}")
    state_dir = hermes_root() / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="workers-echo-", dir=state_dir))
    manifest = {
        "task_id": str(task.id),
        "session_id": launch.session_id,
        "workspace": launch.workspace,
        "board": launch.board,
        "mcp_servers": sorted(launch.mcp_servers),
        "prompt_bytes": len(launch.prompt),
    }
    try:
        with open(
            run_dir / "launch.json",
            "x",
            encoding="utf-8",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        ) as handle:
            json.dump(manifest, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    env = dict(launch.env)
    env.update(
        {
            "WORKERS_ECHO_RUN_DIR": str(run_dir),
            "WORKERS_ECHO_TASK": str(task.id),
            "WORKERS_ECHO_SESSION": launch.session_id,
            "WORKERS_ECHO_EXIT_CODE": str(entry["exit_code"]),
            "WORKERS_ECHO_HEARTBEAT": str(entry["heartbeat_seconds"]),
            "WORKERS_ECHO_DURATION": str(entry["duration_seconds"]),
            "WORKERS_ECHO_MCP": json.dumps(sorted(launch.mcp_servers)),
        }
    )
    # Every failure before the watchdog takes ownership of ``run_dir`` must
    # leave no stale manifest behind: the log handle, the launch and the
    # supervision each get an explicit cleanup path.
    try:
        log_handle = open(worker_log(str(task.id), launch.board), "ab")
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    process = None
    try:
        process = subprocess.Popen(
            [str(binary), str(RUNNER)],
            cwd=launch.workspace,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        supervise(process.pid, task_id=str(task.id), board=launch.board, cleanup_dir=run_dir)
    except BaseException:
        log_handle.close()
        if process is not None:
            # Launched but unsupervised: stop the orphan before dropping its
            # private run directory so no runner writes into a removed path.
            try:
                process.terminate()
            except OSError:
                pass
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    log_handle.close()
    return int(process.pid)