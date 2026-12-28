"""The Antigravity backend against a scripted agy and a real Kanban board."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from workers_core import capability_mcp, process_group
from workers_core.backends import antigravity, antigravity_account, antigravity_runner
from workers_core.backends.antigravity_bridge import ToolBridge
from workers_core.common import WorkerLaunchContext
from workers_core.options import BackendOptionsError

#: Speaks the parts of ACP that the backend uses. Each prompt plays the next entry
#: of turns.json, and seen.jsonl records every message from the client.
FAKE_AGY = """#!PYTHON
import json, os, sys
from pathlib import Path

home = Path(__file__).parent
with open(home / "starts.txt", "a") as starts:
    print(*sys.argv[1:], file=starts)
if sys.argv[1:] == ["--version"]:
    print("1.6.4")
    raise SystemExit
if sys.argv[1:] == ["login", "--status"]:
    raise SystemExit(0 if (home / "signed-in").exists() else 1)

LEVELS = {
    "gemini-4-neon": ["low", "medium", "high", "xhigh"],
    "gemini-4-carbon": ["low", "medium", "high"],
}
turns = iter(json.loads((home / "turns.json").read_text()))
chosen = {"model": "gemini-4-neon", "thought_level": "high"}


def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def receive():
    line = sys.stdin.readline()
    if not line:
        raise SystemExit
    with open(home / "seen.jsonl", "a") as seen:
        seen.write(line)
    return json.loads(line)


def options():
    offered = {"model": list(LEVELS), "thought_level": LEVELS[chosen["model"]]}
    return [
        {"id": name, "currentValue": chosen[name], "options": [{"value": v} for v in values]}
        for name, values in offered.items()
    ]


def update(kind, **fields):
    send({"method": "session/update", "params": {"update": {"sessionUpdate": kind, **fields}}})


def play(step):
    if "say" in step:
        update("agent_message_chunk", content={"type": "text", "text": step["say"]})
    elif "ask" in step:
        send({"id": "ask", "method": "session/request_permission", "params": {"options": step["ask"]}})
        receive()
    elif "wait" in step:
        (home / "waiting").touch()
        receive()
    elif "exit" in step:
        os._exit(step["exit"])
    elif "complete" in step:
        from hermes_cli import kanban_db, kanban_db_connect

        with kanban_db_connect.connect_closing(Path(os.environ["HERMES_KANBAN_DB"])) as conn:
            kanban_db.complete_task(
                conn,
                os.environ["HERMES_KANBAN_TASK"],
                summary=step["complete"],
                expected_run_id=int(os.environ["HERMES_KANBAN_RUN_ID"]),
            )


while True:
    request = receive()
    method, params, result = request["method"], request["params"], {}
    if method == "session/new":
        result = {"sessionId": "s1", "configOptions": options()}
    elif method == "session/set_config_option":
        chosen[params["configId"]] = params["value"]
        result = {"configOptions": options()}
    elif method == "session/prompt":
        steps = next(turns)
        for step in steps:
            play(step)
        result = {"stopReason": "end_turn", "usage": {"totalTokens": 5}}
        if "fail" in steps[-1]:
            error = {"code": -32603, "message": steps[-1]["fail"]}
            send({"id": request["id"], "error": error})
            continue
    send({"id": request["id"], "result": result})
"""

#: Answers the readiness check the way the real tool server does.
FAKE_BRIDGE = """
import http.server, os, socket

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(401)
        self.end_headers()

    def log_message(self, *args):
        pass

server = http.server.HTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False)
server.socket = socket.socket(fileno=int(os.environ["WORKERS_BRIDGE_FD"]))
server.serve_forever()
"""

#: Still loads until the test creates ``go``.
SLOW_BRIDGE = f"""
import pathlib, time

pathlib.Path("waiting").touch()
while not pathlib.Path("go").exists():
    time.sleep(0.01)
{FAKE_BRIDGE}"""

REAL_BRIDGE = """
import asyncio, os, socket
from mcp.server.mcpserver import MCPServer
from workers_core.capability_mcp import _serve_http

listener = socket.socket(fileno=int(os.environ["WORKERS_BRIDGE_FD"]))
token = os.environ["WORKERS_BRIDGE_TOKEN"]
asyncio.run(_serve_http(MCPServer("hermes-worker"), listener, token))
"""

RUNNER = [sys.executable, "-m", "workers_core.backends.antigravity_runner"]
FAILURE = "\n⚠ agent executor error: generating and executing: Error {}\n"
SUSPENDED = (
    "403, Message: This service has been disabled in this account for violation of "
    "Terms of Service., Status: PERMISSION_DENIED"
)


def fake_agy(home: Path, turns: list[list[dict[str, Any]]]) -> str:
    (home / "turns.json").write_text(json.dumps(turns), encoding="utf-8")
    binary = home / "agy"
    binary.write_text(FAKE_AGY.replace("PYTHON", sys.executable, 1), encoding="utf-8")
    binary.chmod(0o755)
    return str(binary)


@pytest.fixture(autouse=True)
def isolated_user_home(tmp_path, monkeypatch):
    """The marker of a denied test account must never reach the real Hermes home."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert antigravity_account.denial_file().is_relative_to(tmp_path)


@dataclass
class Card:
    """A claimed card on a real board and the agy that works it."""

    home: Path
    task_id: str

    def payload(
        self, turns: list[list[dict[str, Any]]], *, bridge: str = FAKE_BRIDGE, **choices: str
    ) -> dict[str, Any]:
        return {
            "binary": fake_agy(self.home, turns),
            "workspace": str(self.home),
            "prompt": "worker prompt",
            "model": "",
            "reasoning_effort": "",
            "bridge": {
                "command": sys.executable,
                "args": ["-c", bridge],
                "cwd": str(self.home),
                "env": {},
            },
            "mcp_servers": [],
            **choices,
        }

    def work(
        self, turns: list[list[dict[str, Any]]], **choices: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            RUNNER,
            input=json.dumps(self.payload(turns, **choices)),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )

    def start(
        self, turns: list[list[dict[str, Any]]], *, bridge: str
    ) -> subprocess.Popen[bytes]:
        """Start the runner and return once its tool server or its agy waits."""
        payload = self.home / "payload.json"
        payload.write_text(json.dumps(self.payload(turns, bridge=bridge)), encoding="utf-8")
        with open(payload, "rb") as stdin:
            runner = subprocess.Popen(RUNNER, stdin=stdin, stdout=subprocess.DEVNULL)
        while not (self.home / "waiting").exists() and runner.poll() is None:
            time.sleep(0.01)
        return runner

    def starts(self) -> list[str]:
        """The arguments of every start of agy."""
        starts = self.home / "starts.txt"
        return starts.read_text(encoding="utf-8").splitlines() if starts.exists() else []

    def messages(self) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for line in (self.home / "seen.jsonl").read_text(encoding="utf-8").splitlines()
        ]

    def prompts(self) -> list[str]:
        return [
            message["params"]["prompt"][0]["text"]
            for message in self.messages()
            if message.get("method") == "session/prompt"
        ]

    def status(self) -> str:
        from hermes_cli import kanban_db, kanban_db_connect

        with kanban_db_connect.connect_closing(Path(os.environ["HERMES_KANBAN_DB"])) as conn:
            return kanban_db.get_task(conn, self.task_id).status


@pytest.fixture
def card(tmp_path, monkeypatch) -> Card:
    from hermes_cli import kanban_db, kanban_db_connect

    db = tmp_path / "kanban.db"
    kanban_db_connect.init_db(db)
    with kanban_db_connect.connect_closing(db) as conn:
        task_id = kanban_db.create_task(conn, title="Card", assignee="worker")
        run_id = kanban_db.claim_task(conn, task_id).current_run_id
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db))
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    return Card(tmp_path, task_id)


def launch(
    workspace: Path,
    *,
    servers: dict[str, dict[str, Any]] | None = None,
    prompt: str = "worker prompt",
    env: dict[str, str] | None = None,
    toolsets: tuple[str, ...] = ("kanban", "skills"),
    **card: Any,
) -> WorkerLaunchContext:
    tools = {
        "command": "python",
        "args": ["-m", "tools"],
        "cwd": "/plugin",
        "env": {
            "WORKERS_HERMES_TOOLSETS": json.dumps(toolsets),
            "WORKERS_DIRECT_MCP_TOOLSETS": '["browser"]',
        },
    }
    return WorkerLaunchContext(
        task=SimpleNamespace(id="t_1", **card),
        workspace=str(workspace),
        board=None,
        session_id="session",
        env=env or {},
        mcp_servers={"hermes-worker": tools, **(servers or {})},
        prompt=prompt,
    )


def test_card_runs_on_its_model_and_is_reminded_until_it_hands_off(card):
    result = card.work(
        [[{"say": "All done, I think."}], [{"complete": "proof committed"}]],
        model="gemini-4-carbon",
        reasoning_effort="xhigh",
    )

    assert result.returncode == 0, result.stdout
    assert card.status() == "done"
    first, reminder = card.prompts()
    assert first == "worker prompt"
    assert card.task_id in reminder and "kanban_complete" in reminder
    choices = [
        (message["params"]["configId"], message["params"]["value"])
        for message in card.messages()
        if message.get("method") == "session/set_config_option"
    ]
    assert choices == [("model", "gemini-4-carbon"), ("thought_level", "high")]
    assert "reasoning high (card asked for xhigh)" in result.stdout
    assert result.stdout.rstrip().endswith("[kanban-worker-exit] rc=0")


def test_worker_that_never_hands_off_leaves_the_card_for_the_dispatcher(card):
    result = card.work([[{"say": "Done."}]] * 3)

    assert result.returncode == 0, result.stdout
    assert len(card.prompts()) == 3
    assert card.status() == "running"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("429, Message: Resource has been exhausted., Status: RESOURCE_EXHAUSTED", 75),
        ("500, Message: Internal error, Status: INTERNAL", 75),
        ("401, Message: Invalid authentication credentials., Status: UNAUTHENTICATED", 78),
        ("400, Message: Invalid argument, Status: INVALID_ARGUMENT", 1),
    ],
)
def test_provider_failures_exit_like_a_native_worker(card, error, code):
    result = card.work([[{"say": FAILURE.format(error)}]])

    assert result.returncode == code, result.stdout
    assert len(card.prompts()) == 1
    assert not antigravity_account.denial_file().exists()


@pytest.mark.parametrize(
    "denial",
    [{"say": FAILURE.format(SUSPENDED)}, {"fail": f"Error {SUSPENDED}"}],
    ids=["as text", "as an error"],
)
def test_denied_access_stops_every_later_start(card, denial):
    result = card.work([[denial]])

    assert result.returncode == 78, result.stdout
    config = {"workers": {"antigravity": {"binary": str(card.home / "agy")}}}
    with pytest.raises(RuntimeError, match="violation of Terms of Service"):
        antigravity.spawn(launch(card.home), config=config)
    with pytest.raises(RuntimeError, match="violation of Terms of Service"):
        antigravity.list_models(config)
    assert "violation of Terms of Service" in antigravity.doctor(config)["error"]
    assert card.starts() == ["acp --disable-telemetry"]


@pytest.mark.parametrize(
    ("bridge", "starts"),
    [(SLOW_BRIDGE, []), (FAKE_BRIDGE, ["acp --disable-telemetry"])],
    ids=["while its tools load", "during its turn"],
)
def test_denial_on_another_card_stops_this_one(card, bridge, starts):
    runner = card.start([[{"wait": True}, {"complete": "done"}]], bridge=bridge)
    with pytest.raises(antigravity_account.AccessDenied):
        antigravity_account.check_failure(f"Error {SUSPENDED}")
    (card.home / "go").touch()

    assert runner.wait(timeout=30) == 78
    assert card.starts() == starts
    assert card.status() == "running"


def test_denial_between_two_turns_holds_the_reminder_back(card, monkeypatch):
    run_ended = antigravity_runner.run_ended

    def denied_meanwhile() -> bool:
        with pytest.raises(antigravity_account.AccessDenied):
            antigravity_account.check_failure(f"Error {SUSPENDED}")
        return run_ended()

    monkeypatch.setattr(antigravity_runner, "run_ended", denied_meanwhile)
    session = antigravity_runner.CardSession(card.payload([[{"say": "Done."}], []]))
    try:
        with pytest.raises(antigravity_account.AccessDenied):
            session.work()
    finally:
        session.close()

    assert card.prompts() == ["worker prompt"]


def test_check_environment_stops_when_the_denial_arrives_during_it(tmp_path):
    marker = antigravity_account.denial_file()
    marker.parent.mkdir(parents=True)
    starts, binary = tmp_path / "starts.txt", tmp_path / "agy"
    binary.write_text(
        f"#!/bin/sh\necho \"$*\" >> '{starts}'\necho denied > '{marker}'\n", encoding="utf-8"
    )
    binary.chmod(0o755)

    result = antigravity.doctor({"workers": {"antigravity": {"binary": str(binary)}}})

    assert (result["ok"], result["login_ok"]) == (False, False)
    assert starts.read_text(encoding="utf-8") == "--version\n"


def test_model_that_the_account_lacks_never_reaches_a_prompt(card):
    result = card.work([], model="gemini-9-nope")

    assert result.returncode == 78, result.stdout
    assert "Available: gemini-4-neon, gemini-4-carbon" in result.stdout
    assert card.prompts() == []


def test_approval_request_is_rejected(card):
    choices = [
        {"optionId": "allow", "kind": "allow_once"},
        {"optionId": "deny", "kind": "reject_once"},
    ]
    result = card.work([[{"ask": choices}, {"complete": "done"}]])

    assert result.returncode == 0, result.stdout
    answer = next(message for message in card.messages() if message["id"] == "ask")
    assert answer["result"]["outcome"] == {"outcome": "selected", "optionId": "deny"}


def test_agy_crash_fails_the_run_unless_the_card_is_handed_off(card):
    crashed = card.work([[{"exit": 3}]])
    assert crashed.returncode == 1, crashed.stdout
    assert "agy exited with code 3" in crashed.stdout

    handed_off = card.work([[{"complete": "done"}, {"exit": 3}]])
    assert handed_off.returncode == 0, handed_off.stdout


def test_operator_note_is_answered_before_the_turn_ends(card, monkeypatch):
    from tools import kanban_tools

    notes = iter(["use the other branch"])
    monkeypatch.setattr(
        kanban_tools,
        "inject_new_comments_from_env",
        lambda session: [session.steer(note) for note in notes],
    )
    session = antigravity_runner.CardSession(
        card.payload([[{"say": "Working."}], [{"complete": "done"}]])
    )
    try:
        assert session.work() == ""
    finally:
        session.close()

    assert card.prompts() == ["worker prompt", "use the other branch"]
    assert session.usage["totalTokens"] == 10


def test_stop_signal_works_while_the_tools_still_load(card):
    runner = card.start([], bridge=SLOW_BRIDGE)
    runner.send_signal(signal.SIGTERM)

    assert runner.wait(timeout=30) == 1


def test_card_choices_win_over_the_settings(tmp_path):
    entry = {
        "binary": fake_agy(tmp_path, []),
        "model": "gemini-3.8-flash",
        "reasoning_effort": "low",
    }
    plain = antigravity.build_payload(launch(tmp_path), entry)
    assert (plain["model"], plain["reasoning_effort"]) == ("gemini-3.8-flash", "low")

    context = launch(tmp_path, model_override="gemini-4-carbon", reasoning_effort="high")
    chosen = antigravity.build_payload(context, entry)
    assert (chosen["model"], chosen["reasoning_effort"]) == ("gemini-4-carbon", "high")


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"model_override": "claude", "provider_override": "anthropic"}, "not Antigravity"),
        ({"goal_mode": True}, "goal-mode"),
        ({"prompt": "ü" * 96_000}, "silently cuts"),
    ],
)
def test_card_that_agy_cannot_run_is_refused(tmp_path, fields, reason):
    with pytest.raises(RuntimeError, match=reason):
        antigravity.build_payload(
            launch(tmp_path, **fields), {"binary": fake_agy(tmp_path, [])}
        )


@pytest.mark.parametrize("toolsets", [("kanban", "skills"), ("kanban",)])
def test_prompt_asks_for_skills_only_with_skill_tools(tmp_path, toolsets):
    context = launch(tmp_path, toolsets=toolsets)
    prompt = antigravity.build_payload(context, {"binary": fake_agy(tmp_path, [])})["prompt"]

    assert prompt.startswith("worker prompt\n") and prompt.endswith("Work Card t_1 now.")
    assert ("skill_view" in prompt) is ("skills" in toolsets)


def test_mcp_servers_reach_agy_in_acp_form(tmp_path):
    directory = tmp_path.resolve() / "server"
    directory.mkdir()
    servers = {
        "remote": {
            "type": "http",
            "url": "https://mcp.example",
            "headers": {"Authorization": "Bearer x"},
        },
        "local": {
            "command": sys.executable,
            "args": ["-c", "import os, sys; print(os.getcwd(), sys.argv[1])", "a b"],
            "cwd": str(directory),
            "env": {"KEY": "1"},
        },
    }
    payload = antigravity.build_payload(
        launch(tmp_path, servers=servers), {"binary": fake_agy(tmp_path, [])}
    )

    remote, local = payload["mcp_servers"]
    assert remote == {
        "type": "http",
        "name": "remote",
        "url": "https://mcp.example",
        "headers": [{"name": "Authorization", "value": "Bearer x"}],
    }
    assert (local["name"], local["env"]) == ("local", [{"name": "KEY", "value": "1"}])
    output = subprocess.check_output([local["command"], *local["args"]], text=True)
    assert output == f"{directory} a b\n"
    hidden = json.loads(payload["bridge"]["env"]["WORKERS_DIRECT_MCP_TOOLSETS"])
    assert hidden == ["browser", "terminal", "file", "code_execution"]


def test_spawn_gives_the_run_to_a_detached_runner_on_stdin(tmp_path, monkeypatch):
    record = (
        "import json, os, sys; print('runner output'); json.dump("
        "[json.load(sys.stdin), os.environ['MARK'], os.getpgid(0) == os.getpid()], "
        "open('record.json', 'w'))"
    )
    monkeypatch.setattr(
        antigravity, "worker_runner_command", lambda _module: [sys.executable, "-c", record]
    )
    cleaned: dict[str, Any] = {}
    monkeypatch.setattr(process_group, "supervise", lambda _pid, **kwargs: cleaned.update(kwargs))
    entry = {"binary": fake_agy(tmp_path, [])}
    context = launch(tmp_path, env={"MARK": "launch environment"})

    pid = antigravity.spawn(context, config={"workers": {"antigravity": entry}})
    with contextlib.suppress(ChildProcessError):  # Popen may already have reaped it.
        os.waitpid(pid, 0)

    payload, mark, leads_group = json.loads((tmp_path / "record.json").read_text())
    assert payload["bridge"]["env"].pop("WORKERS_RESULT_DIR") == str(cleaned["cleanup_dir"])
    assert payload == antigravity.build_payload(context, entry)
    assert (mark, leads_group) == ("launch environment", True)
    log = Path(antigravity.worker_log("t_1", None)).read_text(encoding="utf-8")
    assert "runner output" in log


def test_settings_page_reads_the_account_without_a_prompt(tmp_path):
    binary = fake_agy(tmp_path, [])
    rows = antigravity.list_models({"workers": {"antigravity": {"binary": binary}}})
    assert [row["id"] for row in rows] == ["gemini-4-neon", "gemini-4-carbon"]

    options = antigravity.model_options({"binary": binary}, model="gemini-4-carbon")
    assert (options["options"], options["default"]) == (["low", "medium", "high"], "high")
    assert "session/prompt" not in (tmp_path / "seen.jsonl").read_text(encoding="utf-8")

    with pytest.raises(BackendOptionsError, match="unavailable"):
        antigravity.model_options({"binary": str(tmp_path / "missing")}, model="")


def test_doctor_reports_the_login(tmp_path):
    config = {"workers": {"antigravity": {"binary": fake_agy(tmp_path, [])}}}
    signed_out = antigravity.doctor(config)
    assert (signed_out["ok"], signed_out["login"]) == (False, "Not logged in")
    assert (signed_out["version_ok"], signed_out["login_ok"]) == (True, False)

    (tmp_path / "signed-in").touch()
    signed_in = antigravity.doctor(config)
    assert (signed_in["ok"], signed_in["login"]) == (True, "Logged in")
    assert (signed_in["version_ok"], signed_in["login_ok"]) == (True, True)
    assert signed_in["version"] == "1.6.4"


def test_result_that_agy_would_cut_goes_into_a_file(tmp_path, monkeypatch):
    long = "ü" * 6_000
    assert capability_mcp._whole("skill_view", long) == long

    monkeypatch.setenv("WORKERS_RESULT_DIR", str(tmp_path))
    assert capability_mcp._whole("skill_view", "short") == "short"
    answer = capability_mcp._whole("skill_view", long)
    (saved,) = tmp_path.glob("skill_view-*.txt")
    assert saved.read_text(encoding="utf-8") == long
    assert str(saved) in answer and "ü" not in answer


def _initialize(url: str, headers: dict[str, str]) -> int:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status
    except urllib.error.HTTPError as error:
        with error:
            return error.code


def test_tool_server_answers_only_to_the_token_of_its_run(tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    bridge = ToolBridge(
        {
            "command": sys.executable,
            "args": ["-c", REAL_BRIDGE],
            "cwd": str(tmp_path),
            "env": {"PYTHONPATH": os.pathsep.join(sys.path)},
        }
    )
    try:
        bridge.wait_until_ready()
        entry = bridge.acp_entry()
        headers = {header["name"]: header["value"] for header in entry["headers"]}
        assert _initialize(entry["url"], headers) == 200
        assert _initialize(entry["url"], {}) == 401
        assert _initialize(entry["url"], {"Authorization": "Bearer wrong"}) == 401
    finally:
        bridge.close()
        bridge.process.wait()
