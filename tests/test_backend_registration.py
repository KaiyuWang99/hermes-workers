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
    discover_external_backends,
    get_backend,
    register_backend,
    unregister_backend,
)

BUILTIN = {"native", "opencode", "codex", "claude-code", "qoder", "echo"}


def _fake_adapter_module(name: str = "extw_pkg.ext_fake_adapter", **overrides) -> ModuleType:
    """Install an importable adapter fixture under a dotted module name."""
    parts = name.split(".")
    for index in range(1, len(parts)):
        parent = ".".join(parts[:index])
        if parent not in sys.modules:
            namespace = ModuleType(parent)
            namespace.__path__ = []
            sys.modules[parent] = namespace
    module = ModuleType(name)
    contract = {
        "defaults": lambda *args, **kwargs: None,
        "validate_settings": lambda entry, *args, **kwargs: dict(entry),
        "validate_selection": lambda *args, **kwargs: None,
        "model_options": lambda *args, **kwargs: {},
        "list_models": lambda *args, **kwargs: [],
        "doctor": lambda *args, **kwargs: {"ok": True},
        "spawn": lambda *args, **kwargs: 4242,
    }
    contract.update(overrides)
    for method, function in contract.items():
        setattr(module, method, function)
    sys.modules[name] = module
    return module


def _spec(**overrides) -> BackendSpec:
    base = dict(
        id="ext-fake",
        label="Fake External Worker",
        module="extw_pkg.ext_fake_adapter",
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
    _fake_adapter_module()
    yield
    for backend_id in [key for key in BACKENDS if key not in BUILTIN]:
        unregister_backend(backend_id)
    sys.modules.pop("extw_pkg.ext_fake_adapter", None)
    sys.modules.pop("extw_pkg", None)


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


def test_register_rejects_unimportable_module(registry_state):
    with pytest.raises(ValueError, match="failed to import"):
        register_backend(_spec(id="ext-ghost", module="no_such_module_q42"))


def test_register_rejects_adapter_missing_contract_methods(registry_state):
    module = ModuleType("extw_pkg.ext_partial_adapter")
    for name in ("defaults", "validate_settings"):
        setattr(module, name, lambda *args, **kwargs: None)
    sys.modules["extw_pkg.ext_partial_adapter"] = module
    try:
        with pytest.raises(ValueError, match="missing contract"):
            register_backend(
                _spec(id="ext-partial", module="extw_pkg.ext_partial_adapter")
            )
    finally:
        sys.modules.pop("extw_pkg.ext_partial_adapter", None)


def test_list_selection_fields_normalize_to_tuple(registry_state):
    registered = register_backend(_spec(id="ext-list", selection_fields=["model"]))
    assert registered.selection_fields == ("model",)
    assert get_backend("ext-list").selection_fields == ("model",)
    # A conflicting replacement with a list must normalize too: the bool
    # ``replace`` parameter used to shadow dataclasses.replace (TypeError).
    replaced = register_backend(
        _spec(id="ext-list", label="Other Label", selection_fields=["model"]),
        replace=True,
    )
    assert replaced.label == "Other Label"
    assert replaced.selection_fields == ("model",)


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
            module="extw_pkg.ext_fake_adapter",
            model_source="cli",
            option_kind=None,
            inherit_credentials=False,
            supervises_children=True,
            selection_fields=("model",),
        )
        base.update(overrides)
        return registry.BackendSpec(**base)

    _fake_adapter_module()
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
        # Discovery is deterministic: entry points process in name order.
        assert result["registered"] == ["ext-factory", "ext-fake"]
        assert result["failed"] == [
            {"entry_point": "ext-broken", "error": "RuntimeError: boom"}
        ]
        assert registry.get_backend("ext-fake").label == "Fake External Worker"
    finally:
        for backend_id in ("ext-fake", "ext-factory"):
            registry.unregister_backend(backend_id)
        sys.modules.pop("extw_pkg.ext_fake_adapter", None)
        sys.modules.pop("extw_pkg", None)


def test_plugin_package_and_top_level_share_one_registry_identity():
    """The plugin host loads ``hermes_plugins.<slug>``; the dashboard imports
    top-level ``workers_core``. Both spellings must be one module object."""
    _load_plugin_root()
    plugin_registry = importlib.import_module("extwroot.workers_core.backend_registry")
    top_registry = importlib.import_module("workers_core.backend_registry")
    assert plugin_registry is top_registry
    assert plugin_registry.BACKENDS is top_registry.BACKENDS
    assert plugin_registry.EXTERNAL_BACKENDS is top_registry.EXTERNAL_BACKENDS
    assert plugin_registry.BackendSpec is top_registry.BackendSpec


def test_discovery_through_plugin_package_is_visible_to_dashboard(monkeypatch):
    root = _load_plugin_root()
    plugin_registry = importlib.import_module("extwroot.workers_core.backend_registry")
    top_registry = importlib.import_module("workers_core.backend_registry")
    _fake_adapter_module()

    def spec():
        return plugin_registry.BackendSpec(
            id="ext-xproc",
            label="Xproc Worker",
            module="extw_pkg.ext_fake_adapter",
            model_source="cli",
            option_kind=None,
            supervises_children=True,
            selection_fields=("model",),
        )

    monkeypatch.setattr(
        importlib.metadata, "entry_points", lambda group: [SimpleNamespace(name="ext-xproc", load=spec)]
    )
    try:
        result = root._register_external_backends()
        assert result["registered"] == ["ext-xproc"]
        # The dashboard reads the absolute top-level registry: it must observe
        # what the plugin package registered, with one BackendSpec identity.
        observed = top_registry.get_backend("ext-xproc")
        assert observed.label == "Xproc Worker"
        assert isinstance(observed, plugin_registry.BackendSpec)
    finally:
        plugin_registry.unregister_backend("ext-xproc")
        sys.modules.pop("extw_pkg.ext_fake_adapter", None)
        sys.modules.pop("extw_pkg", None)


def test_real_packaged_entry_point_registers_offline(tmp_path, monkeypatch):
    """A genuine third-party distribution (dist-info + package on sys.path),
    discovered through the real ``workers.backends`` entry-point group."""
    package = tmp_path / "extfake_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "impl.py").write_text(
        "def defaults():\n"
        "    return {'enabled': False, 'binary': 'ext-fake', 'model': ''}\n"
        "def validate_settings(entry):\n"
        "    return dict(entry)\n"
        "def validate_selection(entry, *, models=None):\n"
        "    return None\n"
        "def model_options(entry, *, model, refresh=False, scope='', models_loader=None):\n"
        "    return {'options': [], 'default': '', 'source': 'ext-fake'}\n"
        "def list_models(config, *, refresh=False):\n"
        "    return []\n"
        "def doctor(config):\n"
        "    return {'backend': 'ext-packaged', 'ok': True}\n"
        "def spawn(launch, *, config):\n"
        "    return 4242\n"
    )
    (package / "adapter.py").write_text(
        "from workers_core.backend_registry import BackendSpec\n"
        "\n"
        "def spec():\n"
        "    return BackendSpec(\n"
        "        id='ext-packaged',\n"
        "        label='Packaged Fake',\n"
        "        module='extfake_pkg.impl',\n"
        "        model_source='cli',\n"
        "        option_kind=None,\n"
        "        supervises_children=True,\n"
        "        selection_fields=('model',),\n"
        "    )\n"
    )
    dist = tmp_path / "extfake_pkg-0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: extfake-pkg\nVersion: 0.1\n"
    )
    (dist / "entry_points.txt").write_text(
        "[workers.backends]\next-packaged = extfake_pkg.adapter:spec\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        result = discover_external_backends()
        assert result == {"registered": ["ext-packaged"], "failed": []}
        observed = get_backend("ext-packaged")
        assert observed.label == "Packaged Fake"
        assert observed.load().spawn(None, config={}) == 4242
    finally:
        unregister_backend("ext-packaged")
        for name in ("extfake_pkg", "extfake_pkg.adapter", "extfake_pkg.impl"):
            sys.modules.pop(name, None)