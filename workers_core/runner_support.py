"""Signal handling and liveness shared by the plugin-owned worker runners."""

from __future__ import annotations

import logging
import signal
from typing import Any, Callable

logger = logging.getLogger(__name__)


def terminate_child(child: Any) -> None:
    if child is not None and child.poll() is None:
        child.terminate()


def install_terminate_handlers(get_child: Callable[[], Any]) -> None:
    """Forward SIGTERM/SIGINT to the runner's active CLI child."""

    def _terminate(_signum, _frame) -> None:
        terminate_child(get_child())

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)


def heartbeat() -> None:
    """Extend the claim and stamp liveness through Hermes' own worker bridge.

    ``heartbeat_current_worker_from_env`` is the call a native worker's agent
    loop makes as a side effect of real progress, so reusing it inherits core's
    rate limit, run-id fence, and claim-TTL extension instead of the runner
    keeping a liveness rule the board cannot compare against.
    """
    try:
        from tools.kanban_tools import heartbeat_current_worker_from_env

        heartbeat_current_worker_from_env()
    except Exception as exc:
        logger.debug("heartbeat: kanban heartbeat failed: %s", exc)


def liveness_grace_seconds() -> float:
    """Silence still worth reporting as liveness, read from core.

    ``release_stale_claims`` reclaims a live PID whose heartbeat is older than
    ``DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS`` as wedged, so heartbeating
    past that point only hides the stall.  Tolerating exactly core's threshold
    keeps a slow upstream turn alive without making a wedged worker look busy.
    """
    try:
        from hermes_cli.kanban_db import DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS

        return float(DEFAULT_CLAIM_HEARTBEAT_MAX_STALE_SECONDS)
    except Exception as exc:
        logger.debug("liveness_grace_seconds: default unavailable: %s", exc)
        return 3600.0
