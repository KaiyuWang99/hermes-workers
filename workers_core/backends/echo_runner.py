"""Credential-free fake worker runner for the echo backend.

Stdlib only. Simulates the observable worker lifecycle a real harness CLI
would produce: a start line, periodic heartbeats until cancelled or the
duration elapses, a file artifact in the private run directory, and the
Hermes exit trailer ``[kanban-worker-exit] rc=<code>`` on stderr (which the
dispatcher parses from the worker log).
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

EXIT_TRAILER = "[kanban-worker-exit] rc="


def main() -> int:
    run_dir = Path(os.environ.get("WORKERS_ECHO_RUN_DIR") or ".")
    task = os.environ.get("WORKERS_ECHO_TASK", "")
    session = os.environ.get("WORKERS_ECHO_SESSION", "")
    exit_code = int(os.environ.get("WORKERS_ECHO_EXIT_CODE", "0") or 0)
    heartbeat = float(os.environ.get("WORKERS_ECHO_HEARTBEAT", "0") or 0)
    duration = float(os.environ.get("WORKERS_ECHO_DURATION", "0") or 0)
    mcp = json.loads(os.environ.get("WORKERS_ECHO_MCP", "[]") or "[]")
    state = {"stop": False}

    def _on_signal(_number, _frame):
        state["stop"] = True

    for name in ("SIGTERM", "SIGINT"):
        handler = getattr(signal, name, None)
        if handler is not None:
            signal.signal(handler, _on_signal)

    def emit(event: str, **fields) -> None:
        print(
            json.dumps({"event": event, "task": task, "session": session, **fields}),
            flush=True,
        )

    emit("started", mcp_servers=mcp, heartbeat=heartbeat, duration=duration)
    deadline = time.monotonic() + duration
    tick = heartbeat if heartbeat > 0 else 0.1
    while not state["stop"]:
        remaining = deadline - time.monotonic()
        if duration <= 0 or remaining <= 0:
            break
        time.sleep(min(tick, remaining))
        emit("heartbeat")
    cancelled = state["stop"]
    if cancelled:
        emit("terminated")
    artifact = run_dir / "echo-artifact.txt"
    artifact.write_text(f"echo artifact for task {task}\n", encoding="utf-8")
    emit("completed" if not cancelled else "cancelled", artifact=str(artifact))
    code = 0 if cancelled else exit_code
    print(f"\n{EXIT_TRAILER}{code}", file=sys.stderr, flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())