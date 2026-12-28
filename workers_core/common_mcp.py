"""MCP inheritance: translate profile MCP selection into worker connections."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any, Iterable

WORKER_MCP_SERVER = "hermes-worker"


def unbridged_tools() -> set[str]:
    """Hermes tools that need a live Hermes agent, so no CLI gets them over MCP."""
    from model_tools import _AGENT_LOOP_TOOLS

    # Session search has a native standalone DB path.
    return set(_AGENT_LOOP_TOOLS) - {"session_search"}


def _native_mcp_modules():
    """Return Hermes' MCP common/config/transport modules on any known layout.

    Current Hermes keeps enablement in ``models`` and config loading in
    ``transport``. Earlier layouts expose separate state/common and config
    modules, or the monolithic ``tools/mcp_tool_*.py`` modules.
    """
    try:
        from tools.mcp import models, transport
    except ImportError:
        pass
    else:
        return models, transport, transport

    try:
        from tools.mcp.state import mcp_server_enabled
        from tools.mcp import config, transport
    except ImportError:
        try:
            from tools.mcp import common, config, transport
        except ImportError:
            from tools import mcp_tool_common as common
            from tools import mcp_tool_config as config
            from tools import mcp_tool_transport as transport
        mcp_server_enabled = common.mcp_server_enabled
    common = types.SimpleNamespace(mcp_server_enabled=mcp_server_enabled)
    return common, config, transport


def write_mcp_config(
    run_dir: Path, servers: dict[str, dict[str, Any]]
) -> Path:
    """Write one run's MCP definition with owner-only permissions."""
    target = run_dir / "mcp.json"
    target.write_text(
        json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    target.chmod(0o600)
    return target


def worker_mcp_servers(
    hermes_home: str,
    toolsets: Iterable[str],
    *,
    workspace: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Translate the profile's native MCP selection into Claude connection entries."""
    from agent import runtime_cwd
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    from toolsets import get_toolset, resolve_toolset

    common_mod, config_mod, transport_mod = _native_mcp_modules()
    enabled_names = set(toolsets)
    selected: dict[str, dict[str, Any]] = {}
    with _worker_profile_scope(hermes_home):
        selected_tools = set().union(*(set(resolve_toolset(value)) for value in enabled_names))
        # Native composites may name a configured MCP before its tools have
        # connected and registered. Follow the native definitions in that case.
        pending = list(enabled_names)
        expanded_names: set[str] = set()
        while pending:
            value = pending.pop()
            if value not in expanded_names:
                expanded_names.add(value)
                pending.extend((get_toolset(value) or {}).get("includes", []))
        cwd_token = runtime_cwd.set_session_cwd(workspace) if workspace else None
        try:
            for name, raw in config_mod._load_mcp_config().items():
                canonical = f"mcp-{name}"
                included = bool(selected_tools.intersection(resolve_toolset(canonical)))
                if not common_mod.mcp_server_enabled(raw) or not (
                    name in expanded_names or canonical in expanded_names
                    or enabled_names.intersection({"all", "*"}) or included
                ):
                    continue
                inputs, _header_names = transport_mod._connect_inputs(name, raw)
                if "url" in raw:
                    url, headers = inputs
                    entry = {
                        "type": "sse" if raw.get("transport") == "sse" else "http",
                        "url": url,
                    }
                    if headers:
                        entry["headers"] = headers
                else:
                    command, env, cwd = inputs
                    entry = {"command": command, "args": list(raw.get("args") or [])}
                    if env:
                        entry["env"] = env
                    if cwd:
                        entry["cwd"] = str(cwd)
                selected[name] = entry
        finally:
            if cwd_token is not None:
                runtime_cwd.reset_session_cwd(cwd_token)
    return selected


def inherited_mcp_toolsets(hermes_home: str) -> list[str]:
    """Identify external MCP toolsets without opening their connections.

    Use native config/profile resolution and canonical toolset names.  A server
    alias can collide with built-ins such as ``memory`` or ``browser``; disabling
    its canonical ``mcp-*`` toolset preserves those built-in Hermes tools.
    """
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope

    _common, config_mod, _transport = _native_mcp_modules()
    with _worker_profile_scope(hermes_home):
        return [f"mcp-{name}" for name in config_mod._load_mcp_config()]
