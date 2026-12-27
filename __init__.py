"""Install one reversible worker router without changing Hermes source."""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import logging
import sys
from pathlib import Path
from typing import Any, Callable


logger = logging.getLogger(__name__)
_PATCH_STATE = "_workers_spawn_default"


class _CanonicalAliasLoader(importlib.abc.Loader):
    """Serve the already-imported canonical module under the plugin-side name."""

    def __init__(self, module: Any) -> None:
        self._module = module

    def create_module(self, spec: Any) -> Any:
        return self._module

    def exec_module(self, module: Any) -> None:
        return None


class _CanonicalAliasFinder(importlib.abc.MetaPathFinder):
    """Route ``<plugin-package>.workers_core[.sub]`` to top-level ``workers_core``.

    The plugin host imports this package as ``hermes_plugins.<slug>`` while the
    dashboard mounts ``dashboard/plugin_api.py`` standalone and imports the
    plugin root as a top-level ``workers_core``. Aliasing both spellings to one
    module object keeps a single registry state and a single ``BackendSpec``
    identity across the plugin, dashboard and worker process boundaries.
    """

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> Any:
        if fullname != self._prefix and not fullname.startswith(self._prefix + "."):
            return None
        real = "workers_core" + fullname[len(self._prefix):]
        module = sys.modules.get(real)
        if module is None:
            module = importlib.import_module(real)
        spec = importlib.machinery.ModuleSpec(fullname, _CanonicalAliasLoader(module))
        locations = getattr(module, "__path__", None)
        if locations is not None:
            spec.submodule_search_locations = list(locations)
        return spec


_INSTALLED_PREFIXES: set[str] = set()

#: Submodules the plugin root imports relatively; each is aliased into
#: ``sys.modules`` up front so the import machinery never rebuilds them under
#: the plugin-side name (which would overwrite ``__spec__``/``__name__`` and
#: break ``importlib.reload``). The finder below stays as a fallback for any
#: other plugin-side ``workers_core`` name.
_CANONICAL_SUBMODULES = (
    "backend_registry",
    "compat",
    "config",
    "lane",
    "provider_errors",
    "registry",
)


def _install_canonical_alias() -> None:
    """Install the canonical alias once per plugin package name."""
    prefix = f"{__name__}.workers_core"
    if prefix in _INSTALLED_PREFIXES:
        return
    root = str(Path(__file__).resolve().parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    workers_core = importlib.import_module("workers_core")
    sys.modules[prefix] = workers_core
    for name in _CANONICAL_SUBMODULES:
        sys.modules[f"{prefix}.{name}"] = importlib.import_module(f"workers_core.{name}")
    sys.meta_path.insert(0, _CanonicalAliasFinder(prefix))
    _INSTALLED_PREFIXES.add(prefix)


_install_canonical_alias()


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
    package must not stop the router or the lane registration below. The
    discovery itself lives in the canonical registry module so the dashboard
    bootstrap observes the same state.
    """
    from .workers_core.backend_registry import discover_external_backends

    return discover_external_backends()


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
