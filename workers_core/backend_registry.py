"""Static registry for the Hermes Native and external CLI worker backends."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from importlib import import_module
from types import ModuleType
from typing import Any, Literal

logger = logging.getLogger(__name__)

ModelSource = Literal["hermes", "cli", "none"]
OptionKind = Literal["effort", "variant", "reasoning_effort"]

#: Methods every adapter module must expose; registration imports the module
#: and rejects a descriptor whose adapter cannot serve at spawn time.
ADAPTER_CONTRACT = (
    "defaults",
    "validate_settings",
    "validate_selection",
    "model_options",
    "list_models",
    "doctor",
    "spawn",
)


@dataclass(frozen=True)
class BackendSpec:
    """Stable metadata shared by routing, configuration and model settings."""

    id: str
    label: str
    module: str
    model_source: ModelSource
    option_kind: OptionKind | None
    inherit_credentials: bool = False
    supervises_children: bool = False
    # Settings whose change requires re-validating an enabled backend's selection.
    selection_fields: tuple[str, ...] = ()

    def load(self) -> ModuleType:
        """Import a backend only when a caller needs its implementation.

        In-tree backends resolve under ``workers_core.backends``; a module
        containing a dot is imported verbatim so out-of-tree packages can
        register their own adapters (see :func:`register_backend`).
        """
        if "." in self.module:
            return import_module(self.module)
        return import_module(f"{__package__}.backends.{self.module}")

    def public(self) -> dict[str, str | None]:
        """Return the backend metadata safe for API/UI serialization."""
        return {
            "id": self.id,
            "label": self.label,
            "model_source": self.model_source,
            "option_kind": self.option_kind,
        }


BACKENDS: dict[str, BackendSpec] = {
    "native": BackendSpec(
        id="native",
        label="Hermes Native",
        module="native",
        model_source="none",
        option_kind=None,
        supervises_children=True,
        selection_fields=(),
    ),
    "opencode": BackendSpec(
        id="opencode",
        label="OpenCode Worker",
        module="opencode",
        model_source="hermes",
        option_kind="variant",
        supervises_children=True,
        selection_fields=("model", "reasoning_effort", "binary"),
    ),
    "codex": BackendSpec(
        id="codex",
        label="Codex",
        module="codex",
        model_source="cli",
        option_kind="reasoning_effort",
        selection_fields=("model", "reasoning_effort", "binary", "codex_home", "service_tier"),
    ),
    "claude-code": BackendSpec(
        id="claude-code",
        label="Claude Code",
        module="claudecode",
        model_source="hermes",
        option_kind="effort",
        inherit_credentials=True,
        supervises_children=True,
        selection_fields=(
            "model",
            "reasoning_effort",
            "binary",
            "strict_mcp_config",
            "settings_sources",
            "native_skills",
            "permission_mode",
        ),
    ),
    "qoder": BackendSpec(
        id="qoder",
        label="Qoder Worker",
        module="qoder",
        model_source="cli",
        option_kind="reasoning_effort",
        supervises_children=True,
        selection_fields=("model", "reasoning_effort", "binary", "permission_mode"),
    ),
    "echo": BackendSpec(
        id="echo",
        label="Echo Worker",
        module="echo",
        model_source="none",
        option_kind=None,
        supervises_children=True,
        selection_fields=("binary",),
    ),
}

EXTERNAL_BACKENDS: list[BackendSpec] = [
    spec for key, spec in BACKENDS.items() if key != "native"
]

_MODEL_SOURCES = ("hermes", "cli", "none")
_OPTION_KINDS = ("effort", "variant", "reasoning_effort")


def _refresh_external_backends() -> None:
    """Rebuild ``EXTERNAL_BACKENDS`` in place from ``BACKENDS``."""
    EXTERNAL_BACKENDS.clear()
    EXTERNAL_BACKENDS.extend(
        spec for key, spec in BACKENDS.items() if key != "native"
    )


def register_backend(spec: BackendSpec, *, replace: bool = False) -> BackendSpec:
    """Register an additional backend descriptor at runtime.

    Built-in backends live in ``BACKENDS``; independently contributed packages
    register through the ``workers.backends`` entry-point group (see
    ``__init__.py``) or call this function directly. Registration is validated
    so a bad descriptor fails here with an actionable message instead of at
    first spawn, and is idempotent for an identical spec (plugin reload).
    """
    if not isinstance(spec, BackendSpec):
        raise TypeError(
            f"backend spec must be a BackendSpec, got {type(spec).__name__}"
        )
    backend_id = str(spec.id or "")
    if not backend_id.strip() or backend_id != backend_id.strip():
        raise ValueError(f"backend id must be a non-empty stripped string: {spec.id!r}")
    if not str(spec.label or "").strip():
        raise ValueError(f"backend {backend_id!r} must declare a label")
    if not str(spec.module or "").strip():
        raise ValueError(f"backend {backend_id!r} must declare a module")
    if spec.model_source not in _MODEL_SOURCES:
        raise ValueError(
            f"backend {backend_id!r} model_source must be one of "
            f"{_MODEL_SOURCES}, got {spec.model_source!r}"
        )
    if spec.option_kind is not None and spec.option_kind not in _OPTION_KINDS:
        raise ValueError(
            f"backend {backend_id!r} option_kind must be one of "
            f"{_OPTION_KINDS} or None, got {spec.option_kind!r}"
        )
    if not isinstance(spec.inherit_credentials, bool):
        raise ValueError(f"backend {backend_id!r} inherit_credentials must be a boolean")
    if not isinstance(spec.supervises_children, bool):
        raise ValueError(f"backend {backend_id!r} supervises_children must be a boolean")
    fields = tuple(spec.selection_fields or ())
    for field in fields:
        if not str(field).strip():
            raise ValueError(
                f"backend {backend_id!r} selection_fields must be non-empty strings"
            )
    if backend_id != "native" and not fields:
        raise ValueError(
            f"external backend {backend_id!r} must declare at least one selection field"
        )
    # The adapter must be importable and expose the full module contract: a
    # descriptor that only validates as metadata would otherwise fail at first
    # spawn, deep inside routing, with a bare ImportError.
    try:
        module = spec.load()
    except Exception as exc:
        raise ValueError(
            f"backend {backend_id!r} module {spec.module!r} failed to import: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    missing = [
        name for name in ADAPTER_CONTRACT if not callable(getattr(module, name, None))
    ]
    if missing:
        raise ValueError(
            f"backend {backend_id!r} adapter {spec.module!r} is missing contract "
            f"methods: {', '.join(missing)}"
        )
    existing = BACKENDS.get(backend_id)
    if existing is not None:
        same = (
            existing.module == spec.module
            and existing.label == spec.label
            and existing.model_source == spec.model_source
            and existing.option_kind == spec.option_kind
            and existing.inherit_credentials == spec.inherit_credentials
            and existing.supervises_children == spec.supervises_children
            and existing.selection_fields == fields
        )
        if same:
            return existing
        if not replace:
            raise ValueError(
                f"backend {backend_id!r} is already registered with different "
                "metadata; pass replace=True to overwrite"
            )
    registered = spec if fields == spec.selection_fields else dataclass_replace(
        spec, selection_fields=fields
    )
    BACKENDS[backend_id] = registered
    _refresh_external_backends()
    return registered


def unregister_backend(backend_id: str) -> BackendSpec | None:
    """Remove a registered backend; returns it, or None when unknown."""
    spec = BACKENDS.pop(str(backend_id), None)
    if spec is not None:
        _refresh_external_backends()
    return spec


def get_backend(backend_id: str) -> BackendSpec:
    """Return the registered backend descriptor or raise a clear error."""
    try:
        return BACKENDS[str(backend_id)]
    except KeyError as exc:
        raise ValueError(f"unknown worker backend: {backend_id!r}") from exc


def discover_external_backends() -> dict[str, Any]:
    """Register every ``workers.backends`` entry point into this registry.

    This is the single deterministic discovery path: the plugin ``register()``,
    the dashboard mount and any test bootstrap call this same function, so one
    registry state and one ``BackendSpec`` identity serve every boundary.
    Idempotent (an identical spec re-registers as a no-op) and isolated per
    descriptor: one failing package is logged and reported, never fatal.
    Entry points are processed in name order for a stable result.
    """
    from importlib.metadata import entry_points

    registered: list[str] = []
    failed: list[dict[str, str]] = []
    try:
        points = list(entry_points(group="workers.backends"))
    except Exception as exc:  # pragma: no cover - stdlib drift guard
        logger.warning("Workers: entry-point discovery unavailable: %s", exc)
        points = []
    for point in sorted(points, key=lambda item: str(getattr(item, "name", ""))):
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
