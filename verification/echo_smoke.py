"""End-to-end echo smoke: synthetic board, one task, one routed spawn.

Runs on Hermes' dependency bootstrap with a temporary HERMES_HOME and a fresh
kanban database; no live board, no provider credentials, no network.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

PLUGIN = Path(__file__).resolve().parents[1]
SOURCE = Path(
    os.environ.get("HERMES_SOURCE", str(Path.home() / ".hermes" / "hermes-agent"))
)
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(SOURCE))


def main() -> int:
    from hermes_cli import kanban_db, kanban_db_connect
    from workers_core import config as workers_config
    from workers_core import registry
    from workers_core.common import worker_log

    with tempfile.TemporaryDirectory(prefix="workers-echo-smoke-") as temporary:
        root = Path(temporary)
        home, workspace = root / "home", root / "ws"
        home.mkdir()
        workspace.mkdir()
        os.environ["HERMES_HOME"] = str(home)
        database = root / "kanban.db"
        with kanban_db_connect.connect_closing(database) as connection:
            task_id = kanban_db.create_task(
                connection,
                title="Echo smoke",
                body="SYNTHETIC CARD BODY",
                assignee="default",
                initial_status="running",
            )
        document = workers_config.default_config()
        document["workers"]["echo"].update(enabled=True, exit_code=0, duration_seconds=0)
        workers_config.save_config(document)
        task = SimpleNamespace(
            id=task_id,
            assignee="default",
            tenant=None,
            branch_name=None,
            current_run_id=None,
            claim_lock=None,
            goal_mode=False,
            max_runtime_seconds=None,
            skills=[],
        )
        pid = registry.spawn_task(task, str(workspace), board=None)
        exit_code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        log = worker_log(task_id, None).read_text()
        ok = (
            exit_code == 0
            and "[kanban-worker-exit] rc=0" in log
            and '"event": "started"' in log
        )
        print(json.dumps({"pid": pid, "exit_code": exit_code, "log_ok": ok}))
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())