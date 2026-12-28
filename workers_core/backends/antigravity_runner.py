"""Work one Kanban card in Antigravity and exit the way a native worker does.

The launcher passes the run as JSON on stdin, which keeps prompts and MCP
credentials off the command line and out of a payload file. agy itself stores the
conversation, with the whole prompt in it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from ..runner_support import heartbeat, install_terminate_handlers, liveness_grace_seconds
from .antigravity_account import AccessDenied, check_failure
from .antigravity_acp import AcpClient, AcpError
from .antigravity_bridge import ToolBridge

_TICK_SECONDS = 1.0
#: agy prints a failed model call as assistant text and still ends the turn normally.
_FAILURE_PREFIXES = ("⚠ agent executor error:", "Individual quota reached")


class SelectionError(RuntimeError):
    """The card or the settings name a model that this account cannot select."""


def _write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def run_ended() -> bool:
    """True once the board closed this worker's run: completed, blocked or in review."""
    from hermes_cli.kanban_db import get_task
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(Path(os.environ["HERMES_KANBAN_DB"])) as conn:
        task = get_task(conn, os.environ["HERMES_KANBAN_TASK"])
    return task is None or str(task.current_run_id) != os.environ["HERMES_KANBAN_RUN_ID"]


def failure_exit_code(failure: str) -> int:
    """Book a provider failure with the same codes as a native worker."""
    from agent.error_classifier import classify_api_error
    from hermes_cli.turn_exit import turn_exit_code

    error = RuntimeError(failure)
    status = re.search(r"\bError (\d{3})\b", failure)
    if status:
        error.status_code = int(status[1])
    reason = classify_api_error(error, provider="google").reason.value
    return turn_exit_code({"failed": True, "failure_reason": reason}, kanban_worker=True)


class CardSession:
    """One agy session that works a card until the board closes its run."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self._failure = ""
        self._titles: dict[str, str] = {}
        self._open_prompts: set[int] = set()
        self._last_message = time.monotonic()
        self.usage: Counter[str] = Counter()
        self._bridge = ToolBridge(payload["bridge"])
        self.client: AcpClient | None = None

    @property
    def child(self) -> subprocess.Popen[Any]:
        """The process whose end stops this run: agy, or the tool server before agy starts."""
        return (self.client or self._bridge).process

    def work(self) -> str:
        """Run turns until the card is handed off; return agy's failure text, if any."""
        from agent.kanban_stop import build_kanban_stop_nudge

        self._bridge.wait_until_ready()
        self.client = AcpClient(
            self._payload["binary"],
            cwd=self._payload["workspace"],
            env=os.environ,
            on_update=self._show,
        )
        self._select_model()
        text: str | None = self._payload["prompt"]
        nudges = 0
        while text:
            self._turn(text)
            if self._failure or run_ended():
                break
            text = build_kanban_stop_nudge(attempts=nudges)
            nudges += 1
        return self._failure

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
        self._bridge.close()

    def steer(self, text: str) -> bool:
        """Send user text; also the interface that Hermes' comment injection calls."""
        self._open_prompts.add(self.client.prompt(text))
        return True

    def _select_model(self) -> None:
        from agent.reasoning_effort import clamp_effort

        options = self.client.open_session(
            self._payload["workspace"],
            [self._bridge.acp_entry(), *self._payload["mcp_servers"]],
        )
        model, effort = self._payload["model"], self._payload["reasoning_effort"]
        if model:
            offered = [choice["value"] for choice in options["model"]["options"]]
            if model not in offered:
                raise SelectionError(
                    f"Antigravity does not offer model {model!r} on this account. "
                    f"Available: {', '.join(offered)}"
                )
            options = self.client.select("model", model)
        if effort and "thought_level" in options:
            offered = [choice["value"] for choice in options["thought_level"]["options"]]
            options = self.client.select("thought_level", clamp_effort(effort, offered))
        level = options["thought_level"]["currentValue"] if "thought_level" in options else "none"
        _write(
            f"[antigravity] model {options['model']['currentValue']}, reasoning {level}"
            + (f" (card asked for {effort})" if effort and effort != level else "")
            + "\n"
        )

    def _turn(self, text: str) -> None:
        from tools.kanban_tools import inject_new_comments_from_env

        self._failure = ""
        self.steer(text)
        while self._open_prompts:
            if self.client.pump(_TICK_SECONDS):
                self._last_message = time.monotonic()
            # A silent agy still counts as alive up to core's own threshold. After
            # that the heartbeats stop, so the board can reclaim a wedged worker.
            if time.monotonic() - self._last_message < liveness_grace_seconds():
                heartbeat()
            inject_new_comments_from_env(self)
            for request in tuple(self._open_prompts):
                answer = self.client.take(request)
                if answer is not None:
                    self._open_prompts.remove(request)
                    self.usage.update(answer.get("usage") or {})

    def _show(self, update: dict[str, Any]) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = str(update["content"].get("text") or "")
            _write(text)
            if text.strip():
                failed = text.strip().startswith(_FAILURE_PREFIXES)
                self._failure = text.strip() if failed else ""
                check_failure(self._failure)
        elif kind == "tool_call":
            self._failure = ""
            title = str(update.get("title") or update.get("name") or "tool")
            self._titles[update["toolCallId"]] = title
            _write(f"\n[tool] {title}\n")
        if kind in ("tool_call", "tool_call_update") and update.get("status") == "failed":
            title = self._titles.get(update["toolCallId"], "tool")
            _write(f"[tool failed] {title}: {str(update.get('rawOutput') or '')[:500]}\n")


def _work_card(payload: dict[str, Any]) -> int:
    from hermes_cli.kanban_db import KANBAN_TERMINAL_PROVIDER_EXIT_CODE

    session = CardSession(payload)
    install_terminate_handlers(lambda: session.child)
    try:
        failure = session.work()
    except (AccessDenied, SelectionError) as exc:
        _write(f"\n[antigravity] {exc}\n")
        return 0 if run_ended() else KANBAN_TERMINAL_PROVIDER_EXIT_CODE
    except AcpError as exc:
        failure = str(exc)
        _write(f"\n[antigravity] {failure}\n")
    finally:
        session.close()
        if session.usage:
            totals = ", ".join(f"{name} {count}" for name, count in sorted(session.usage.items()))
            _write(f"\n[antigravity] usage: {totals}\n")
    if not failure or run_ended():
        return 0
    return failure_exit_code(failure)


def main() -> int:
    from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER

    code = _work_card(json.load(sys.stdin))
    # The dispatcher reads this line when it is not the parent of the worker.
    _write(f"\n{KANBAN_WORKER_EXIT_TRAILER}{code}\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
