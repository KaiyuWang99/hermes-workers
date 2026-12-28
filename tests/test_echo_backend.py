from __future__ import annotations

import os
import signal
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest

from workers_core import config as workers_config
from workers_core import registry
from workers_core.backends import echo
from workers_core.common import worker_log
from workers_core.contracts import WorkerLaunchContext


def _entry(**overrides):
    return {**echo.defaults(), **overrides}


def _launch(tmp_path, task_id):
    workspace = tmp_path / f"ws-{task_id}"
    workspace.mkdir(exist_ok=True)
    return WorkerLaunchContext(
        task=SimpleNamespace(id=task_id, assignee="default"),
        workspace=str(workspace),
        board=None,
        session_id=f"session-{task_id}",
        env={
            "HERMES_HOME": str(tmp_path / "hermes-home"),
            "HERMES_PROFILE": "default",
        },
        mcp_servers={},
        prompt="synthetic prompt",
    )


def _wait(predicate, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def test_defaults_and_validator_preserve_unknown_fields():
    entry = _entry()
    assert entry["enabled"] is False
    assert entry["model"] == ""
    assert entry["reasoning_effort"] == ""
    normalized = echo.validate_settings({**entry, "future_setting": {"keep": True}})
    assert normalized["future_setting"] == {"keep": True}
    with pytest.raises(ValueError, match="binary"):
        echo.validate_settings({**entry, "binary": " "})
    with pytest.raises(ValueError, match="exit_code"):
        echo.validate_settings({**entry, "exit_code": "0"})
    with pytest.raises(ValueError, match="heartbeat_seconds"):
        echo.validate_settings({**entry, "heartbeat_seconds": -1})


@pytest.mark.parametrize("key", ["heartbeat_seconds", "duration_seconds"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_validator_rejects_non_finite_numbers(key, value):
    with pytest.raises(ValueError, match="finite non-negative"):
        echo.validate_settings(_entry(**{key: value}))


def test_selection_requires_executable_when_enabled(tmp_path):
    with pytest.raises(ValueError, match="unavailable"):
        echo.validate_selection(_entry(enabled=True, binary=str(tmp_path / "missing")))
    script = tmp_path / "fake-cli"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    echo.validate_selection(_entry(enabled=True, binary=str(script)))


def test_doctor_is_read_only(tmp_path):
    result = echo.doctor({"workers": {"echo": _entry(binary=sys.executable)}})
    assert result["ok"] is True
    assert result["binary_ok"] is True
    missing = echo.doctor({"workers": {"echo": _entry(binary=str(tmp_path / "missing"))}})
    assert missing["ok"] is False


def test_spawn_runs_fake_runner_with_exit_code_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    from workers_core.config import hermes_root

    log_path = worker_log("t-echo-exit", None)
    log_path.unlink(missing_ok=True)
    before = set((hermes_root() / "state").glob("workers-echo-*"))
    launch = _launch(tmp_path, "t-echo-exit")
    pid = echo.spawn(
        launch, config={"workers": {"echo": _entry(enabled=True, exit_code=75)}}
    )
    assert pid > 0
    status = os.waitpid(pid, 0)[1]
    assert os.waitstatus_to_exitcode(status) == 75
    log = log_path.read_text()
    assert '"event": "started"' in log, log
    assert "[kanban-worker-exit] rc=75" in log, log
    new_dirs = set((hermes_root() / "state").glob("workers-echo-*")) - before
    assert new_dirs
    assert _wait(lambda: not any(directory.exists() for directory in new_dirs))


def test_popen_failure_leaves_no_stale_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    from workers_core.config import hermes_root

    state = hermes_root() / "state"
    state.mkdir(parents=True, exist_ok=True)
    before = set(state.glob("workers-echo-*"))
    launch = _launch(tmp_path, "t-echo-popen-fail")

    def _boom(*args, **kwargs):
        raise OSError("noexec")

    monkeypatch.setattr(echo.subprocess, "Popen", _boom)
    with pytest.raises(OSError, match="noexec"):
        echo.spawn(launch, config={"workers": {"echo": _entry(enabled=True)}})
    assert set(state.glob("workers-echo-*")) == before


def test_log_open_failure_leaves_no_stale_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    from workers_core.config import hermes_root

    state = hermes_root() / "state"
    state.mkdir(parents=True, exist_ok=True)
    before = set(state.glob("workers-echo-*"))
    launch = _launch(tmp_path, "t-echo-log-fail")

    def _boom(_task_id, _board):
        raise OSError("logdir")

    monkeypatch.setattr(echo, "worker_log", _boom)
    with pytest.raises(OSError, match="logdir"):
        echo.spawn(launch, config={"workers": {"echo": _entry(enabled=True)}})
    assert set(state.glob("workers-echo-*")) == before


def test_supervise_failure_terminates_orphan_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    from workers_core.config import hermes_root

    state = hermes_root() / "state"
    state.mkdir(parents=True, exist_ok=True)
    before = set(state.glob("workers-echo-*"))
    launch = _launch(tmp_path, "t-echo-sup-fail")

    spawned: dict[str, Any] = {}
    real_popen = echo.subprocess.Popen

    def _record(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        spawned["proc"] = process
        return process

    monkeypatch.setattr(echo.subprocess, "Popen", _record)

    def _fail(*args, **kwargs):
        raise RuntimeError("watchdog")

    monkeypatch.setattr(echo, "supervise", _fail)
    with pytest.raises(RuntimeError, match="watchdog"):
        echo.spawn(
            launch,
            config={"workers": {"echo": _entry(enabled=True, duration_seconds=30)}},
        )
    # The unsupervised orphan is stopped, not left running: either the
    # runner's SIGTERM handler ran (rc 0) or the signal landed during
    # interpreter startup (rc -15). Both prove termination. Reap through the
    # Popen object so an earlier _cleanup reaping cannot race the assertion;
    # wait() returns the normalized exit status directly.
    status = spawned["proc"].wait(timeout=10)
    assert status in (0, -15)
    assert set(state.glob("workers-echo-*")) == before


def test_cancellation_writes_terminated_and_trailer(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    log_path = worker_log("t-echo-cancel", None)
    log_path.unlink(missing_ok=True)
    launch = _launch(tmp_path, "t-echo-cancel")
    pid = echo.spawn(
        launch,
        config={
            "workers": {
                "echo": _entry(enabled=True, heartbeat_seconds=0.05, duration_seconds=30)
            }
        },
    )
    assert _wait(lambda: log_path.exists() and "started" in log_path.read_text())
    os.kill(pid, signal.SIGTERM)
    status = os.waitpid(pid, 0)[1]
    assert os.waitstatus_to_exitcode(status) == 0, log_path.read_text()
    assert _wait(lambda: "terminated" in log_path.read_text())
    assert "[kanban-worker-exit] rc=0" in log_path.read_text()


def test_routing_uses_registered_echo(tmp_path):
    document = workers_config.default_config()
    document["workers"]["echo"]["enabled"] = True
    assert (
        registry.resolve_backend(SimpleNamespace(assignee="default"), document) == "echo"
    )
    document["routes_by_assignee"] = {"dev": "echo"}
    assert registry.resolve_backend(SimpleNamespace(assignee="dev"), document) == "echo"