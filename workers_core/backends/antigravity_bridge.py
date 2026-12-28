"""Hermes' tools on a loopback port, answering before agy starts."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import urllib.error
import urllib.request
from typing import Any, Mapping

from ..common_mcp import WORKER_MCP_SERVER

#: agy's own documented limit for connecting to an MCP server.
_CONNECT_SECONDS = 300


class ToolBridge:
    """Run the ``hermes-worker`` MCP server over HTTP for one card.

    agy 1.6.4 kills an MCP server that needs more than about six seconds to start
    and begins the turn without its tools. Loading Hermes takes that long, so the
    bridge starts first and agy connects to a server that already answers.
    """

    def __init__(self, spec: Mapping[str, Any]) -> None:
        token = secrets.token_urlsafe(32)
        with socket.create_server(("127.0.0.1", 0)) as listener:
            self._url = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
            self.process = subprocess.Popen(
                [spec["command"], *spec["args"]],
                cwd=spec["cwd"],
                env={
                    **os.environ,
                    **spec["env"],
                    "WORKERS_BRIDGE_FD": str(listener.fileno()),
                    "WORKERS_BRIDGE_TOKEN": token,
                },
                stdin=subprocess.DEVNULL,
                pass_fds=(listener.fileno(),),
            )
        self._authorization = f"Bearer {token}"

    def wait_until_ready(self) -> None:
        """Block until the server answers; the open socket queues this request."""
        try:
            urllib.request.urlopen(self._url, timeout=_CONNECT_SECONDS).close()
        except urllib.error.HTTPError as answer:
            answer.close()  # 401: this request carries no token, but the server is up.
        except OSError as exc:
            raise RuntimeError(f"Hermes tools did not start for this card: {exc}") from exc

    def acp_entry(self) -> dict[str, Any]:
        return {
            "type": "http",
            "name": WORKER_MCP_SERVER,
            "url": self._url,
            "headers": [{"name": "Authorization", "value": self._authorization}],
        }

    def close(self) -> None:
        self.process.terminate()
