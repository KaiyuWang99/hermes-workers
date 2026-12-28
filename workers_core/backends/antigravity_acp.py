"""Agent Client Protocol (ACP) client for one ``agy acp`` process."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
from typing import Any, Callable, Mapping

from ..compat import _workers_version
from ..process_group import _TERM_GRACE_SECONDS
from .antigravity_account import check_failure, require_access


class AcpError(RuntimeError):
    """Antigravity refused a request or closed the connection."""


def _options_by_id(result: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {option["id"]: option for option in result["configOptions"]}


class AcpClient:
    """Speak ACP to one agy process.

    Only the reader has its own thread. Every message is handled inside
    ``pump``, so callers need no locks. Once Google has denied access for
    any card, nothing more goes to agy: the start, every message and every
    ``pump`` raise ``AccessDenied``.
    """

    def __init__(
        self,
        binary: str,
        *,
        cwd: str,
        env: Mapping[str, str],
        on_update: Callable[[dict[str, Any]], None],
        stderr: int | None = None,
    ) -> None:
        require_access()
        self.process = subprocess.Popen(
            [binary, "acp", "--disable-telemetry"],
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._on_update = on_update
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._answers: dict[int, dict[str, Any]] = {}
        self._last_id = 0
        self._session_id = ""
        threading.Thread(target=self._read, daemon=True).start()

    def __enter__(self) -> AcpClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _read(self) -> None:
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _send(self, message: dict[str, Any]) -> None:
        require_access()
        try:
            self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise AcpError("agy closed its input") from exc

    def post(self, method: str, params: dict[str, Any]) -> int:
        """Send a request and return its id without waiting for the answer."""
        self._last_id += 1
        self._send({"id": self._last_id, "method": method, "params": params})
        return self._last_id

    def take(self, request: int) -> dict[str, Any] | None:
        """Return the result of an answered request, or None while it is open."""
        answer = self._answers.pop(request, None)
        if answer is None:
            return None
        if "error" in answer:
            failure = str(answer["error"].get("message") or answer["error"])
            check_failure(failure)
            raise AcpError(failure)
        return answer.get("result") or {}

    def pump(self, timeout: float | None) -> bool:
        """Handle one message; return False when none arrived in time."""
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            return False
        finally:
            # agy calls Google by itself during a turn, so waiting must stop too.
            require_access()
        if line is None:
            self._lines.put(None)
            raise AcpError(f"agy exited with code {self.process.wait()}")
        message = json.loads(line)
        if "method" not in message:
            self._answers[message["id"]] = message
        elif message["method"] == "session/update":
            self._on_update(message["params"]["update"])
        elif "id" in message:
            self._send({"id": message["id"], **self._reply(message)})
        return True

    @staticmethod
    def _reply(message: dict[str, Any]) -> dict[str, Any]:
        if message["method"] != "session/request_permission":
            return {"error": {"code": -32601, "message": "Method not found"}}
        # With toolPermission=always-proceed only an explicit "ask" rule or hook
        # still gets here. Nobody can answer it, so the guard's caution wins.
        for option in message["params"]["options"]:
            if option["kind"] == "reject_once":
                return {
                    "result": {
                        "outcome": {"outcome": "selected", "optionId": option["optionId"]}
                    }
                }
        return {"result": {"outcome": {"outcome": "cancelled"}}}

    def call(
        self, method: str, params: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        request = self.post(method, params)
        while (result := self.take(request)) is None:
            if not self.pump(timeout):
                raise AcpError(f"agy did not answer {method} within {timeout} seconds")
        return result

    def open_session(
        self,
        workspace: str,
        mcp_servers: list[dict[str, Any]],
        *,
        timeout: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Start a session; return its selectable options (model, level) by id."""
        self.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "hermes-workers", "version": _workers_version()},
            },
            timeout=timeout,
        )
        session = self.call(
            "session/new", {"cwd": workspace, "mcpServers": mcp_servers}, timeout=timeout
        )
        self._session_id = session["sessionId"]
        return _options_by_id(session)

    def select(
        self, option: str, value: str, *, timeout: float | None = None
    ) -> dict[str, dict[str, Any]]:
        """Set one option; return all options, because levels depend on the model."""
        return _options_by_id(
            self.call(
                "session/set_config_option",
                {"sessionId": self._session_id, "configId": option, "value": value},
                timeout=timeout,
            )
        )

    def prompt(self, text: str) -> int:
        """Send user text. During a running turn agy adds it to that turn."""
        return self.post(
            "session/prompt",
            {"sessionId": self._session_id, "prompt": [{"type": "text", "text": text}]},
        )

    def close(self) -> None:
        """Let agy exit by itself.

        It stops its background commands when its input closes. Those commands
        run in their own sessions, so they would survive a SIGKILL of agy.
        """
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=_TERM_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            self.process.terminate()
