"""Antigravity CLI (``agy``) backend.

Antigravity runs its own loop, system prompt and tools, and keeps its own
account login. Workers starts the unmodified CLI as an ACP server and sends the
Hermes context as user text. It never reads or forwards that login.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping

from ..common import WorkerLaunchContext, worker_log, worker_runner_command
from ..common_mcp import WORKER_MCP_SERVER
from ..config import hermes_root
from ..executables import resolve_executable
from .antigravity_account import require_access
from .antigravity_acp import AcpClient

#: agy 1.6.4 cuts a prompt near 192,000 bytes and drops the end without an error.
_PROMPT_LIMIT_BYTES = 190_000
_PROBE_TIMEOUT = 30.0
#: agy has its own shell, file and code tools, and its PreToolUse hooks only see
#: those. The bridge therefore leaves the Hermes versions out.
_NATIVE_TOOLSETS = ("terminal", "file", "code_execution")
_HARNESS_NOTE = """\
## Where you are
You run in Antigravity. The Hermes tools that these instructions name, such as \
`kanban_show`, come from the MCP server `hermes-worker`. Hermes' own `terminal`, \
`execute_code`, `tool_search` and file tools do not exist here: use your own \
shell and file tools.

Read documents with your file tool, because Antigravity cuts the middle out of \
any command output above 10 KB."""
#: Without this, Gemini 4 Neon searches for Skills but opens none.
_SKILL_NOTE = """\
Before you start on the card, look for Hermes skills that fit it and open each \
of them with `skill_view`. They hold how this team does that kind of work."""


def _entry(config: Mapping[str, Any]) -> dict[str, Any]:
    return dict((config.get("workers") or {}).get("antigravity") or {})


def _require_binary(entry: Mapping[str, Any]) -> str:
    binary = resolve_executable(str(entry.get("binary") or ""))
    if not binary:
        raise RuntimeError("Antigravity CLI executable is unavailable.")
    return binary


def defaults() -> dict[str, Any]:
    from ..config import _which

    return {
        "enabled": False,
        "binary": _which("agy", str(Path.home() / ".local" / "bin" / "agy")),
        "model": "",
        "reasoning_effort": "",
    }


def validate_settings(entry: dict[str, Any]) -> dict[str, Any]:
    """Check the stored settings while preserving unrecognized user fields."""
    if not isinstance(entry, Mapping):
        raise ValueError("workers.antigravity must be an object")
    if not str(entry.get("binary") or "").strip():
        raise ValueError("workers.antigravity.binary is required")
    return dict(entry)


def validate_selection(
    entry: dict[str, Any], *, models: list[dict[str, Any]] | None = None
) -> None:
    if not bool(entry.get("enabled")):
        return
    if not resolve_executable(str(entry.get("binary") or "")):
        raise ValueError("Antigravity CLI executable is unavailable.")
    selected = str(entry.get("model") or "").strip()
    if selected and models and not any(item.get("id") == selected for item in models):
        raise ValueError(f"Antigravity model {selected!r} is unavailable.")


def _probe(entry: Mapping[str, Any], *, model: str = "") -> dict[str, dict[str, Any]]:
    """Read the options that the signed-in account offers, without sending a prompt."""
    binary = _require_binary(entry)
    with tempfile.TemporaryDirectory(prefix="workers-antigravity-") as workspace:
        with AcpClient(
            binary,
            cwd=workspace,
            env=os.environ,
            on_update=lambda _update: None,
            stderr=subprocess.DEVNULL,
        ) as client:
            options = client.open_session(workspace, [], timeout=_PROBE_TIMEOUT)
            if model:
                options = client.select("model", model, timeout=_PROBE_TIMEOUT)
    return options


def list_models(
    config: dict[str, Any], *, refresh: bool = False
) -> list[dict[str, Any]]:
    del refresh
    return [
        {"id": choice["value"], "displayName": str(choice.get("name") or choice["value"])}
        for choice in _probe(_entry(config))["model"]["options"]
    ]


def model_options(
    entry: dict[str, Any],
    *,
    model: str,
    refresh: bool = False,
    scope: str = "",
    models_loader: Any = None,
) -> dict[str, Any]:
    del refresh, scope, models_loader
    from ..options import BackendOptionsError

    try:
        level = _probe(entry, model=model).get("thought_level")
    except RuntimeError as exc:
        raise BackendOptionsError(str(exc)) from exc
    return {
        "options": [choice["value"] for choice in level["options"]] if level else [],
        "default": level["currentValue"] if level else "",
        "source": "agy-acp",
    }


def _run_agy(binary: str, *args: str) -> subprocess.CompletedProcess[str]:
    require_access()
    return subprocess.run([binary, *args], capture_output=True, text=True, timeout=10)


def doctor(config: dict[str, Any]) -> dict[str, Any]:
    entry = _entry(config)
    result: dict[str, Any] = {
        "backend": "antigravity",
        "binary": str(entry.get("binary") or ""),
        "model": str(entry.get("model") or "Antigravity default"),
    }
    try:
        binary = _require_binary(entry)
        version = _run_agy(binary, "--version")
        login = _run_agy(binary, "login", "--status")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {**result, "ok": False, "login_ok": False, "error": str(exc)}
    version_ok, login_ok = version.returncode == 0, login.returncode == 0
    return {
        **result,
        "version": version.stdout.strip(),
        "version_ok": version_ok,
        "login": "Logged in" if login_ok else "Not logged in",
        "login_ok": login_ok,
        "ok": version_ok and login_ok,
    }


def _pairs(values: Mapping[str, Any] | None) -> list[dict[str, str]]:
    return [{"name": str(key), "value": str(value)} for key, value in (values or {}).items()]


def acp_mcp_servers(servers: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Translate resolved Hermes MCP connections into ACP session entries."""
    entries: list[dict[str, Any]] = []
    for name, server in servers.items():
        if "url" in server:
            entries.append(
                {
                    "type": server["type"],
                    "name": name,
                    "url": server["url"],
                    "headers": _pairs(server.get("headers")),
                }
            )
            continue
        command, args = str(server["command"]), [str(arg) for arg in server.get("args") or []]
        if server.get("cwd"):
            # ACP has no working directory for MCP servers.
            args = ["-c", 'cd "$0" && exec "$@"', str(server["cwd"]), command, *args]
            command = "/bin/sh"
        entries.append(
            {"name": name, "command": command, "args": args, "env": _pairs(server.get("env"))}
        )
    return entries


def _bridge_spec(server: Mapping[str, Any]) -> dict[str, Any]:
    """Return the Hermes tool server without the tools that agy has itself."""
    env = dict(server["env"])
    hidden = json.loads(env["WORKERS_DIRECT_MCP_TOOLSETS"])
    env["WORKERS_DIRECT_MCP_TOOLSETS"] = json.dumps([*hidden, *_NATIVE_TOOLSETS])
    return {**server, "env": env}


def build_payload(launch: WorkerLaunchContext, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve one card into the runner's input; the card's choices win over the settings."""
    task = launch.task
    if getattr(task, "goal_mode", False):
        raise RuntimeError("Antigravity workers do not support goal-mode cards")
    provider = str(getattr(task, "provider_override", "") or "").strip().lower()
    if provider not in ("", "antigravity"):
        raise RuntimeError(f"Card requests provider {provider!r}, not Antigravity")
    servers = dict(launch.mcp_servers)
    bridge = _bridge_spec(servers.pop(WORKER_MCP_SERVER))
    notes = [_HARNESS_NOTE]
    if "skills" in json.loads(bridge["env"]["WORKERS_HERMES_TOOLSETS"]):
        notes.append(_SKILL_NOTE)
    prompt = "\n\n".join([launch.prompt, *notes, f"Work Card {task.id} now."])
    size = len(prompt.encode())
    if size > _PROMPT_LIMIT_BYTES:
        raise RuntimeError(
            f"The worker prompt has {size} bytes and Antigravity silently cuts it at "
            f"{_PROMPT_LIMIT_BYTES}. Name fewer Skills on the card or turn off an "
            "inheritance switch."
        )
    return {
        "binary": _require_binary(entry),
        "workspace": launch.workspace,
        "prompt": prompt,
        "model": str(getattr(task, "model_override", "") or entry.get("model") or "").strip(),
        "reasoning_effort": str(
            getattr(task, "reasoning_effort", "") or entry.get("reasoning_effort") or ""
        ).strip(),
        "bridge": bridge,
        "mcp_servers": acp_mcp_servers(servers),
    }


def spawn(launch: WorkerLaunchContext, *, config: dict[str, Any]) -> int:
    from ..process_group import supervise

    require_access()
    payload = build_payload(launch, _entry(config))
    state_dir = hermes_root() / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="workers-antigravity-run-", dir=state_dir))
    payload["bridge"]["env"]["WORKERS_RESULT_DIR"] = str(run_dir)
    task_id = str(launch.task.id)
    try:
        with open(worker_log(task_id, launch.board), "ab") as log:
            process = subprocess.Popen(
                worker_runner_command("workers_core.backends.antigravity_runner"),
                cwd=launch.workspace,
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=launch.env,
                start_new_session=True,
                text=True,
            )
        try:
            process.stdin.write(json.dumps(payload))
            process.stdin.close()
        except OSError as exc:
            process.terminate()
            raise RuntimeError(
                f"Antigravity runner rejected its launch payload: {exc}"
            ) from exc
    except BaseException:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    supervise(process.pid, task_id=task_id, board=launch.board, cleanup_dir=run_dir)
    return int(process.pid)
