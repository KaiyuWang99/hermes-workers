# External backends: seam, credentials and dispatch semantics

Design draft and reference implementation for independently contributed,
installable Workers backends. Upstream refs:
KaiyuWang99/hermes-workers `main` @ `755caa0` (1.7.2); NousResearch/hermes-agent
PR #170601 head `dcdaac9` (worker-lane seam, unmerged).

## 1. Harness vs provider

A **harness** is an agent CLI that owns its own loop and tooling (Claude Code,
Codex, OpenCode, Qoder, and any future CLI such as a Qwen Code adapter). A
**provider** is an API endpoint/credential source (Anthropic, OpenAI, DeepSeek,
Qwen, a local OpenAI-compatible server). Workers has one adapter per harness;
providers are resolved by Hermes, never duplicated per backend:

- `model_source="hermes"` backends (Claude Code, OpenCode) take models from the
  Hermes SDK catalog and bind credentials through the Hermes pool; OpenCode's
  own provider support is fed by transient overlays, so no provider-specific
  worker is needed for it.
- `model_source="cli"` backends (Codex, Qoder) keep their own login/catalog.
- A new harness that reuses Hermes providers would be `model_source="cli"` plus
  `credentials.py` bindings; a harness with its own login (like Qoder) needs no
  credential plumbing at all. That is why a Qwen CLI adapter is an architecture
  draft here, not an implementation: without live credentials its only
  verifiable surface is command construction and `doctor()`.

## 2. Registration seam (what this change adds)

- `backend_registry.register_backend(spec)` / `unregister_backend(id)`: runtime
  registration of a validated `BackendSpec`; `EXTERNAL_BACKENDS` is a shared
  list mutated in place so config, routing and the dashboard observe it.
  Registration imports the adapter module and enforces the section 2 contract
  (`defaults`, `validate_settings`, `validate_selection`, `model_options`,
  `list_models`, `doctor`, `spawn`); a bad descriptor fails here with an
  actionable message, never at first spawn.
- `BackendSpec.load()` imports a dotted `module` verbatim for out-of-tree
  packages; in-tree modules keep the `workers_core.backends` prefix.
- `workers.backends` entry-point group: an installed package announces its spec
  (instance or factory). `backend_registry.discover_external_backends()` is the
  single deterministic discovery path (entry points process in name order,
  per-descriptor failure isolation, idempotent): the plugin `register()` and
  the dashboard mount both bootstrap through it, so every process boundary
  observes the same registry.
- Canonical identity: the plugin host loads this package as
  `hermes_plugins.<slug>` while the dashboard imports the plugin root as a
  top-level `workers_core`; the plugin root aliases both spellings to one
  module object, so there is a single registry state and a single
  `BackendSpec` identity across plugin, dashboard and worker boundaries.
- Routing fails closed on an explicitly assigned backend that is stale
  (unregistered), unimportable, or otherwise unservable: `resolve_backend()`
  raises with the route named instead of silently falling back to Native;
  `default_config()`/`validate_config()` isolate one broken adapter instead of
  poisoning the whole document.
- Version checks: the plugin floor stays `plugin.yaml requires_hermes`;
  `compat.check()/require()` gate the private Hermes APIs.

## 3. Lifecycle contract (unchanged upstream ownership)

Hermes owns claims, run records, retries, circuit breaker, caps, heartbeat
staleness and claim-TTL reclaim. A backend owns only `spawn()` → PID:

- detached launch (`start_new_session=True`), stdout/stderr → worker log;
- cancellation/reaping: `process_group.supervise()` SIGTERM → grace → SIGKILL;
  backends that supervise internally set `supervises_children=True`;
- exit trailer `[kanban-worker-exit] rc=<code>`: 0 success, 75 rate-limit
  cooldown (uncounted), 78 terminal config rejection (parked blocked);
- artifacts: Workers-level file artifacts live in the private run directory
  under Hermes state and are cleaned on exit; Kanban artifacts flow through the
  worker MCP bridge (`kanban_complete(artifacts=...)`), as for real harnesses.

## 4. Credentials

The plugin stores no keys. `credentials.py` resolves through Hermes' credential
pool (`load_pool`, `select`, `mark_exhausted_and_rotate`), single-key auth
profiles and custom providers; `inherit_credentials=True` backends receive the
pool-selected key in the child env; CLIs with their own login (Codex
`CODEX_HOME`, Qoder login) are untouched. The OpenCode credential bridge runs
through Hermes' runtime command so it imports the core classifier, not the
plugin's environment.

## 5. ChatGPT web tasks and remote dispatch

A ChatGPT conversation is a consumer client, not a worker API: remote Kanban
dispatch spawns CLI workers through Hermes profiles (or lanes once #170601
merges); a chat session does not accept dispatch automatically. Phase 1 event
subscriptions/callback adapters let a conversation opt
into future events — notification, not execution. Do not claim direct dispatch
from a ChatGPT conversation, and do not equate a consumer subscription with API
access.

## 6. Reference backend: echo

`workers_core/backends/echo.py` + `echo_runner.py` are the credential-free fake
runner: settings validation, doctor, spawn with run directory, heartbeats until
SIGTERM, artifact file and exit-trailer propagation. Contract tests:
`tests/test_backend_registration.py`, `tests/test_echo_backend.py`; end-to-end
mock-board smoke: `verification/echo_smoke.py`.

## 7. Verification

```sh
/path/to/hermes/.venv/bin/python -m pytest -q -p no:cacheprovider
python verification/echo_smoke.py
```