from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from workers_core.backend_registry import (
    BACKENDS,
    EXTERNAL_BACKENDS,
    BackendSpec,
    get_backend,
    register_backend,
    unregister_backend,
)

BUILTIN = {"native", "opencode", "codex", "claude-code", "qoder", "echo"}


def _spec(**overrides) -> BackendSpec:
    base = dict(
        id="ext-fake",
        label="Fake External Worker",
        module="ext_fake_adapter",
        model_source="cli",
        option_kind=None,
        inherit_credentials=False,
        supervises_children=True,
        selection_fields=("model",),
    )
    base.update(overrides)
    return BackendSpec(**base)


@pytest.fixture()
def registry_state():
    yield
    for backend_id in [key for key in BACKENDS if key not in BUILTIN]:
        unregister_backend(backend_id)


def test_register_validates_descriptors(registry_state):
    with pytest.raises(TypeError):
        register_backend(SimpleNamespace(id="ext-fake"))
    with pytest.raises(ValueError, match="non-empty"):
        register_backend(_spec(id=" "))
    with pytest.raises(ValueError, match="label"):
        register_backend(_spec(label=" "))
    with pytest.raises(ValueError, match="module"):
        register_backend(_spec(module=""))
    with pytest.raises(ValueError, match="model_source"):
        register_backend(_spec(model_source="bogus"))
    with pytest.raises(ValueError, match="option_kind"):
        register_backend(_spec(option_kind="bogus"))
    with pytest.raises(ValueError, match="selection field"):
        register_backend(_spec(id="ext-broken", selection_fields=()))


def test_register_is_idempotent_and_conflicts_need_replace(registry_state):
    spec = _spec()
    assert register_backend(spec) is spec
    assert register_backend(_spec()) is spec
    with pytest.raises(ValueError, match="replace=True"):
        register_backend(_spec(label="Other Label"))
    replaced = register_backend(_spec(label="Other Label"), replace=True)
    assert replaced.label == "Other Label"
    assert get_backend("ext-fake").label == "Other Label"


def test_dotted_module_loads_out_of_tree_adapter(registry_state):
    module = ModuleType("some.pkg.ext_fake_adapter")
    for name in (
        "defaults",
        "validate_settings",
        "validate_selection",
        "model_options",
        "list_models",
        "doctor",
        "spawn",
    ):
        setattr(module, name, lambda *args, **kwargs: None)
    sys.modules["some"] = ModuleType("some")
    sys.modules["some.pkg"] = ModuleType("some.pkg")
    sys.modules["some.pkg.ext_fake_adapter"] = module
    try:
        registered = register_backend(_spec(module="some.pkg.ext_fake_adapter"))
        assert registered.load() is module
    finally:
        for key in ("some", "some.pkg", "some.pkg.ext_fake_adapter"):
            sys.modules.pop(key, None)


def test_unregister_keeps_the_shared_registry_object(registry_state):
    register_backend(_spec())
    shared = EXTERNAL_BACKENDS
    removed = unregister_backend("ext-fake")
    assert removed is not None and removed.id == "ext-fake"
    assert EXTERNAL_BACKENDS is shared
    assert "ext-fake" not in BACKENDS
    assert unregister_backend("ext-fake") is None


def _load_plugin_root():
    """Load the plugin root as a real package so its relative imports work."""
    path = Path(__file__).resolve().parents[1] / "__init__.py"
    name = "extwroot"
    spec = importlib.util.spec_from_file_location(
        name, path, submodule_search_locations=[str(path.parent)]
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_entry_point_discovery_registers_and_isolates_failures(monkeypatch):
    root = _load_plugin_root()
    registry = importlib.import_module("extwroot.workers_core.backend_registry")

    def spec(**overrides):
        base = dict(
            id="ext-fake",
            label="Fake External Worker",
            module="ext_fake_adapter",
            model_source="cli",
            option_kind=None,
            inherit_credentials=False,
            supervises_children=True,
            selection_fields=("model",),
        )
        base.update(overrides)
        return registry.BackendSpec(**base)

    points = [
        SimpleNamespace(name="ext-fake", load=lambda: spec()),
        SimpleNamespace(name="ext-factory", load=lambda: lambda: spec(id="ext-factory")),
        SimpleNamespace(
            name="ext-broken",
            load=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        ),
    ]
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group: list(points))
    try:
        result = root._register_external_backends()
        assert result["registered"] == ["ext-fake", "ext-factory"]
        assert result["failed"] == [
            {"entry_point": "ext-broken", "error": "RuntimeError: boom"}
        ]
        assert registry.get_backend("ext-fake").label == "Fake External Worker"
    finally:
        for backend_id in ("ext-fake", "ext-factory"):
            registry.unregister_backend(backend_id)