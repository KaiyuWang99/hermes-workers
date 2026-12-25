"""Install one reversible worker router without changing Hermes source."""

from __future__ import annotations

import logging
from typing import Any, Callable


logger = logging.getLogger(__name__)
_PATCH_STATE = "_workers_spawn_default"


def _router_spawn(task: Any, workspace: str, *, board: str | None = None):
    from .workers_core.registry import spawn_task

    return spawn_task(task, workspace, board=board)


def _install_spawn_default(kanban_dispatch: Any) -> Callable[[], None]:
    native = kanban_dispatch.dispatch_once
    current = dict(native.__kwdefaults__ or {})
    if current.get("spawn_fn") is _router_spawn:
        return lambda: None

    previous = dict(current)
    current["spawn_fn"] = _router_spawn
    native.__kwdefaults__ = current
    setattr(
        kanban_dispatch,
        _PATCH_STATE,
        {"native": native, "previous_kwdefaults": previous, "spawn_fn": _router_spawn},
    )

    def restore() -> None:
        active = dict(native.__kwdefaults__ or {})
        if active.get("spawn_fn") is _router_spawn:
            native.__kwdefaults__ = dict(previous)

    return restore


def _register_external_backends() -> dict[str, Any]:
    """Announce out-of-tree backends through the ``workers.backends`` group.

    A failing descriptor is logged and reported, never fatal: one bad plugin
    package must not stop the router or the lane registration below.
    """
    from importlib.metadata import entry_points

    from .workers_core.backend_registry import register_backend

    registered: list[str] = []
    failed: list[dict[str, str]] = []
    try:
        points = list(entry_points(group="workers.backends"))
    except Exception as exc:  # pragma: no cover - stdlib drift guard
        logger.warning("Workers: entry-point discovery unavailable: %s", exc)
        points = []
    for point in points:
        try:
            value = point.load()
            spec = value() if callable(value) else value
            register_backend(spec)
            registered.append(str(getattr(spec, "id", point.name)))
        except Exception as exc:
            failed.append(
                {
                    "entry_point": str(getattr(point, "name", "?")),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    for item in failed:
        logger.warning(
            "Workers: external backend entry point %s failed to register: %s",
            item["entry_point"],
            item["error"],
        )
    return {"registered": registered, "failed": failed}


def register(ctx) -> None:
    from .workers_core.compat import require
    from .workers_core.config import ensure_config
    from .workers_core.provider_errors import correct_api_error_classification

    require()
    ensure_config()
    _register_external_backends()
    ctx.register_hook(
        "transform_api_error_classification", correct_api_error_classification
    )

    try:
        from .workers_core.lane import register_lane
    except Exception as exc:
        logger.warning("Workers lane adapter unavailable; using spawn_fn fallback: %s", exc)
        register_lane = None
    if register_lane is not None and register_lane(ctx):
        return

    from hermes_cli import kanban_db_dispatch

    ctx.on_unload(_install_spawn_default(kanban_db_dispatch))
