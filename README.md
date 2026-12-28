# Workers for Hermes

Workers connects Hermes Kanban to external coding CLIs. Hermes keeps ownership
of task claiming, dependencies, workspaces, review transitions, timeouts and
retry policy; Workers only replaces the worker-launch callback and adapts the
resolved launch inputs to each CLI.

## Backends

| Backend | Model picker | Reasoning / variant source | Execution |
| --- | --- | --- | --- |
| Hermes Native | Hermes native settings | Hermes native settings | Original Hermes launcher |
| Claude Code | Hermes SDK model menu | Configured CLI's `--help` | Native Claude loop; direct Anthropic routes or the local protocol bridge |
| OpenCode | Hermes SDK model menu | Selected provider/model's CLI `variants` | Native OpenCode loop; Hermes credential overlays |
| Codex | Codex `model/list` | Selected model's advertised reasoning efforts | `codex exec --json`; failures are recorded, not rotated or fallen back |
| Qoder Worker | Qoder CLI `--list-models` | Qoder CLI reasoning levels (`auto` … `ultracode`) | `qoderclicn --print` headless; Qoder CN login, Kanban MCP over stdio |
| Antigravity | Models that the signed-in account offers | Selected model's reasoning levels | Unmodified `agy acp`; Antigravity login, Hermes tools over loopback HTTP |

## Features

- One routing, context and settings structure across backends.
- Shared Kanban protocol, task context, profile/workspace scope, SOUL,
  personality, memory, project rules, Skills, MCP and Hermes tools.
- Claude Code capability detection from the installed CLI's `--help`: unsupported
  switches are disabled and saved values are normalized before saving.
- Backend-specific option sources instead of one universal effort list.
- Hermes-owned credential pool and provider resolution; no provider aliases or
  endpoint tables in the plugin.
- Shared Hermes fallback chain for Claude Code and OpenCode. Codex, Qoder and
  Antigravity keep their own login and fallback behavior.
- Labeled environment checks that never save the draft or run a model task.
- Per-assignee routing through `routes_by_assignee`; the settings page edits one
  external backend at a time.

## Requirements

- Hermes `>=0.22.5` (declared in `plugin.yaml`).
- macOS or Linux.
- At least one external CLI for external workers:
  - Claude Code: a current CLI; optional flags are detected at runtime.
  - OpenCode: a current CLI.
  - Codex CLI `0.165+` for `exec --json`.
  - Qoder CN CLI (`qoderclicn`) with a completed `qoderclicn login`; the
    international `qoder` binary is also recognized. Install it from
    <https://docs.qoder.cn/cli/installation>.
  - Antigravity CLI (`agy`) `1.6+` with a completed `agy login`, and
    `"toolPermission": "always-proceed"` in
    `~/.gemini/antigravity-cli/settings.json`.
- Provider credentials configured in Hermes (credential pool or model config).
  The plugin does not store API keys in this repository.

## Installation

Install from GitHub:

```sh
hermes plugins install KaiyuWang99/hermes-workers --enable
```

The installer labels this as a custom (unreviewed) source and runs its security
scan; the current release scans as safe. Because the plugin integrates with
private Hermes APIs, pin a compatible Hermes version and check
[UPGRADE_CHECKLIST.md](UPGRADE_CHECKLIST.md) after upgrades.

As a fallback (offline install, or a Hermes build that refuses custom sources):

```sh
mkdir -p ~/.hermes/plugins
git clone https://github.com/KaiyuWang99/hermes-workers.git ~/.hermes/plugins/workers
hermes plugins enable workers
```

To update an existing checkout:

```sh
git -C ~/.hermes/plugins/workers pull
```

Restart the gateway after installing or updating, and reload Hermes Desktop so
the settings bundle is refreshed. Then open **Settings → Plugins → Workers**.

The plugin declares `requires_hermes: ">=0.22.5"`.

## Configuration

Workers stores its configuration in native Hermes plugin settings at
`plugins.entries.workers.settings.configuration` (`workers-config-v1`). The legacy
`configs/workers.json` migration remains a compatibility path; there is no second
active configuration store.

### Routing and inheritance

- Enable one external backend on the settings page. Enabling a different backend
  turns the previous external backend off; disabling it returns new tasks to
  Hermes Native.
- `routes_by_assignee` can pin an assignee profile to a backend. It is a
  configuration-file setting for multi-profile boards.
- The inheritance section controls what new external workers receive: identity,
  memory, project rules, Skills, MCP, Hermes tools and supported fallback models.
  A card's task and Kanban protocol are always included.

### Configuration-file-only settings

These adapter settings have no control on the settings page. They are read from
the stored `workers.<backend>` entry and validated by that backend:

| Backend | Settings page | Configuration file only |
| --- | --- | --- |
| Claude Code | model, reasoning, native MCP, native Skills, settings sources, permission mode, hook sync, block writes outside workspace | `binary`, `no_session_persistence`, `tools`, `disallowed_tools`, `silent_timeout_seconds`, `pin_model_aliases`, `pin_subagent_model` |
| OpenCode | model, variant, user/project configuration inheritance | `binary`, `agent` |
| Codex | model, reasoning, fast tier, user configuration | `binary`, `codex_home`, `sandbox`, `network_access`, `ephemeral` |
| Qoder Worker | model, reasoning | `binary`, `permission_mode` |
| Antigravity | model, reasoning | `binary` |
| Hermes Native | none (uses Hermes profile settings) | none |

Empty `tools: []` is passed as `--tools ""`, which Claude Code documents as
"disable all tools". An empty OpenCode `agent` omits `--agent` and lets OpenCode
use its own default agent; a named agent must exist in the OpenCode configuration.

## Execution details

### Claude Code routes

Claude Code uses the Hermes resolver's `api_mode`:

- `anthropic_messages` → direct connection to the provider's Anthropic endpoint.
- `chat_completions`, `responses`, `codex_responses` → a loopback
  `BuiltinClaudeProxy` converts Anthropic Messages to the provider protocol.

Every fallback entry is routed independently. The bridge is created per attempt
and reused across goal-mode resume turns.

The optional `block_writes_outside_working_directories` switch adds Claude's
`permissions.blockWritesOutsideWorkingDirectories` to the per-run `--settings`
fragment. It constrains `Write`, `Edit` and `NotebookEdit` in every permission
mode; Bash commands and MCP tools are not covered.

### Codex

Codex runs `codex exec --json` and records `turn.failed`/`error` events to the
worker log and `<worker log>.status.json`. It does not rotate credentials or
switch models; Codex keeps its own login and fallback chain. Its generated MCP
servers use `default_tools_approval_mode="approve"` because an unattended worker
cannot answer an approval prompt under `approval_policy=never`; the Codex
sandbox and network settings still apply to shell commands.

### Qoder Worker

Qoder runs in headless print mode with `--mcp-config` and
`--strict-mcp-config`, so only the task bridge and inherited Hermes MCP servers
are visible. The default `auto` permission mode needs no operator: safe reads,
workspace edits and shell commands run, while risky actions are rejected instead
of waiting for an approval prompt. `mcp__hermes-worker__*` is explicitly allowed
so Kanban state changes never depend on a classifier decision.

The model and reasoning controls map to `--model` and `--reasoning-effort`;
leaving reasoning empty keeps the CLI default. The adapter strips Qoder's
`QODER_AGENT_SDK_*`, `QODER_SDK_*` and `QODER_SESSION_TYPE` markers from the
child environment. Without that, a CLI
launched from inside a Qoder session rejects headless mode with
`sdk_worker_removed`. Qoder authenticates through its own `qoderclicn login`;
Workers never reads or stores that credential.

### Antigravity

Antigravity runs the unmodified `agy acp` server with its own login, system
prompt, tools and project rules. Workers sends the Hermes context as the first
user prompt and never reads the login.

- **Choices:** the card's model and reasoning level win over the settings. A level
  that the model lacks becomes the nearest weaker one, or the model's weakest one
  if there is none, so `none` can still run at `low`. A model that the account
  lacks blocks the card and lists the available models.
- **Tools:** the runner starts the `hermes-worker` MCP server before `agy`, on a
  loopback port with a token for that run, because `agy` drops a server that needs
  more than about six seconds to start. Hermes' terminal, file and code tools are
  left out: `agy` has its own, and its hooks only see those. `agy` shows only the
  start and the end of a tool result above 10 KB, so the server saves a longer one
  in the run's private folder and tells the worker to read it there.
- **Approvals:** nobody can answer an approval request, so the runner rejects any
  that `always-proceed` still lets through, such as an explicit `ask` rule.
- **Limits:** `agy` silently cuts a prompt near 192,000 bytes, so Workers refuses a
  longer one before launch. Goal-mode cards are refused.
- **Long cards:** `agy` summarizes a long conversation, and the summary can cut the
  end of a long first prompt. `/context` in `agy` shows at how many tokens that
  happens. `AGY_CLI_AUTO_COMPACT_OVERRIDE` in the gateway's environment changes it.
- **Failures:** a quota or provider outage requeues the card without counting a
  failure. A 403 can mean a suspended account, so it blocks that card and every
  other running Antigravity card under the same Hermes root.
  `state/antigravity-denied.txt` in that root then prevents every later start until
  you have checked the account and deleted the file.
- **Stored prompts:** `agy` keeps each conversation under `~/.gemini/antigravity-cli`,
  with the whole worker prompt in it, such as SOUL, memory and Skills.

Google's terms apply to your login. Read them before you run unattended workers on
a personal account.

## Adding another backend

Backend identity is static and explicit; there is no dynamic discovery layer.
A new external backend is a small module plus one registry entry. See
[ADDING_A_BACKEND.md](ADDING_A_BACKEND.md) for the contract, a minimal skeleton
and the validation checklist. Existing UI panels render new backends from the
registry metadata when they use the same `model_source` and `option_kind`.

## Development

Use an existing Hermes development environment with pytest:

```sh
/path/to/hermes/.venv/bin/python -m pytest -q -p no:cacheprovider
node --check desktop/plugin.js
node --experimental-vm-modules tests/test_ui_settings.mjs
node verification/desktop.mjs
```

`tests/conftest.py` resolves the Hermes source from `HERMES_SOURCE` when set and
otherwise from `~/.hermes/hermes-agent`. The profile-history integration test is
skipped unless `HERMES_LIVE_PROFILE_TEST=1` is set, because it reexecutes into a
separate Hermes runtime.

Component tests use host stubs; they do not prove visual correctness in the live
desktop. CLI and MCP probes are separate from real provider tasks.

## Architecture and upgrades

- [ARCHITECTURE.md](ARCHITECTURE.md) — responsibility boundaries, backend
  interface, model/option flow and error boundary.
- [UPGRADE_CHECKLIST.md](UPGRADE_CHECKLIST.md) — private Hermes integration points
  to verify after an upstream upgrade.

## License

MIT. See [LICENSE](LICENSE).
