# agent-spine

**English** | [简体中文](README.zh-CN.md) · [Changelog](CHANGELOG.md)

A lightweight command-line tool (`npc`, `v1.10.0`) for AI coding tools, multi-session workspaces, and remote servers. It keeps no background process and stores no state between calls. It packs task notes into files, runs checks in a clean environment, routes reviews to a different strong model, tracks background jobs, and integrates parallel branches.

agent-spine started as a helper for `openspec/` coding workflows and grew into three clear layers with separate jobs: files and Git store long-lived information; your AI coding tool or client handles planning and judgment; `npc` — simple and predictable like a game NPC — manages task files, runs checks, calls reviewers, and merges verified code.

## Why agent-spine

- **Keep chat context short with file paths** — long-running chat threads that copy raw logs and specs back and forth grow to tens of thousands of messages, break prompt caching, and fall out of sync. With agent-spine, specs, evidence, and results live in files or a Git repo. The main session only passes a ~100-word summary and `path@SHA` file paths, and worker sessions end once a task is done.
- **Let Python check results instead of polling with a model** — asking a model to read prose replies or check status in a loop wastes tokens and mistakes “I think it’s done” for a real pass. `npc` handles everything deterministic in Python at zero token cost: exit codes (`0` ok / `1` task or check failed / `2` usage error / `3` environment error / `4` missing dependency / 5 interactive pause waiting for a human decision), single-line JSON output, real test commands, and file checks.
- **Separate coding from review and verify before marking done** — use fast, lower-cost models for everyday coding, scripts, and log triage, and have a separate strong model family review the changes (`npc verify routing` blocks self-review by the same backend). If you enable the optional OpenViking `[experience]` feature, past lessons are only passed to coding runs (`implement`/`fix`), never to review runs (`npc review run` and `npc brief pack --role review` skip loading them). When `verify_cmd` is set, `npc brief record` runs it in the verification working directory with `shlex.split` + `shell=False` in an independent POSIX process group (killing the whole group on timeout). When `sync_mode != "none"` and that directory is inside `repo_path`, it automatically runs the command in a clean temporary detached `HEAD` worktree so uncommitted edits cannot fake a pass. On failure, it records `VERIFY_FAILED` (exit code `1`) and refuses to mark the task `DONE`.
- **Built-in pause signals and external approval rules** — in interactive mode (without `--auto`), `npc change run` stops with `status=needs-decision` (exit code `5`) when a step fails, review issues do not converge, or the round limit is reached, and waits for a human decision. `npc brief record` also provides `--status NEED_HUMAN` so a worker can explicitly mark a task as needing human involvement. `spine-run --auto` and `npc integrate --prepared` fast-forward verified changes directly into the branch on which the workflow was started; they do not automatically block `main`. If merging to main, tagging a release, or writing to production must wait for human approval, run on a feature branch and enforce that through client permissions, branch or PR protection rules, or team process.
- **Stay small and avoid client lock-in** — no daemon, HTTP server, or MCP server (~30–50 ms per call); no third-party Python runtime dependencies (`dependencies = []`, Python ≥ 3.11 + `git`); no hidden files written inside your business repos (state lives under `~/task_log/` or a separate task Git repo). Even without any GUI or wrapper tool, the CLI and task files work on their own.

## Three ways to use it

Pick only what you need for the job — you don’t have to adopt the whole workflow:

### 1. Single tasks and cross-machine handoffs (`npc brief`, v1.10)

Works in any directory (no `openspec/`, no `npc init`, and no Git required in default local mode). Good for daily bug fixes, troubleshooting, data checks, research, and handing tasks between sessions or machines.

- **`npc brief pack`** — creates a task record and prints a short summary (~100 words) plus existing file references (`--path` / `path@SHA`) without duplicating file contents. Summaries over 250 characters only trigger a warning (`summary_long_prefer_file`). `--role review` skips loading past lessons (`review-role-isolated`).
- **`npc brief record`** — when `meta.json` has `verify_cmd` and you mark `DONE` (without `--skip-verify-reason`) or pass `--run-verify`, it runs the command with `shlex.split` + `shell=False` in an independent POSIX process group and cleans up child processes on timeout. When `sync_mode != "none"` and the verification directory is inside `repo_path`, it automatically uses a clean temporary detached `HEAD` worktree so uncommitted changes cannot sneak into the check. Failure records `VERIFY_FAILED` (exit `1`) and refuses `DONE`; success writes `RESULT.json` / `DONE` atomically and computes the next `reply_chain` callback target.
- **`npc brief inspect`** — prints single-line JSON by default (`status="PENDING"` before completion; `--full` prints `RESULT.md`, reading the recorded `@SHA` revision).
- **Optional Git sync (`[brief]`)** — `none` (default, local files under `~/task_log/<proj_key>/briefs/`), `rebase-push` (organized into folders by host and date; fetches/rebases before reads and writes, commits only the task folder, and checks that the remote branch hasn’t moved ahead before publishing `DONE`), or `branch-mr` (pushes `task/<host>/<task_id>` and generates a GitHub PR / GitLab MR link). Supports an IANA `timezone` so machines in different time zones agree on date folders.

### 2. Track background and remote jobs (`npc monitor` / `npc watch`, v1.9)

Checks real progress (artifact content, worktree diffs, `--probe` output, `--done` / `--alive` commands, and `--deadline-seconds`) instead of just file modification times. Raises `DONE_SIGNAL` / `EXITED_SIGNAL` / `DEADLINE` when something finishes, exits, or times out; the main session verifies the result and closes it with `finish` or `cancel`. `--format line` (v1.9.1) keeps each wake-up to one plain-text line while storing details on disk.

### 3. Parallel multi-change development (`spine-run` + `npc`, v1.0–1.8)

In a Git repo with `openspec/`, `spine-run` turns a short goal or list of changes into dependency-ordered parallel batches. Each change runs `implement → independent review → fix` in its own Git worktree (`npc change run`), keeping lower-cost coding models separate from strong review engines (`npc verify routing`). Verified work merges one at a time via `npc integrate --prepared` (with optional regeneration of lockfiles or generated files under `[integrate]`). Use `npc telemetry hotspots` / `spine-analyze` to inspect slow or flaky steps, and optionally turn on OpenViking to extract reusable lessons from verified runs (`[experience]`, off by default; see [docs/experience.md](docs/experience.md)).

## How it fits together

```text
┌─ Files & Git (long-lived memory) ─────────────────────────────────┐
│  AGENTS.md / CLAUDE.md · ~/task_log/ · optional shared task repo  │
└──────────────────────────────┬────────────────────────────────────┘
                               │  ~100-word summary + path@SHA
┌─ AI coding tool / client (planning & judgment) ───────────────────┐
│  Claude Code / Codex / T3 Code / Kimi / Qwen / OpenCode / CLI     │
│  + optional workflow files (`npc playbook install`)               │
└──────────────────────────────┬────────────────────────────────────┘
                               │  single-line JSON + exit codes
┌─ npc CLI (no state between calls, runs concrete steps) ───────────┐
│  brief · monitor / watch · verify · review run · change run ·     │
│  integrate · state · agent prompt · playbook · telemetry          │
└───────────────────────────────────────────────────────────────────┘
```

## Quick start

```bash
# 1) Install npc straight from GitHub (no clone needed)
uv tool install --force --from git+https://github.com/winewei/agent-spine.git npc
npc --version          # npc 1.10.0
```

To upgrade, pin a release tag: `uv tool install --reinstall --from git+https://github.com/winewei/agent-spine@v<version> npc`. Do **not** install the global `npc` from a local checkout (`--from .`), or unfinished edits will affect your daily CLI. For development, run `uv run npc ...` inside the repo; `npc doctor` flags a local-directory install as `install-source: warn`.

### A. Daily tasks in any directory (zero config, `npc brief`)

```bash
# 1) Pack a task with a short summary, file path, and check command
npc brief pack --slug fix-parser --summary "Fix empty-line handling in csv parser" \
  --path src/parser.py --verify "pytest tests/test_parser.py"

# 2) Run the task, then record with real verification (refuses DONE on failure)
npc brief record --brief <brief_id> --status DONE --summary "Handled trailing blank lines; tests pass"

# 3) Check single-line status (add --full to print RESULT.md)
npc brief inspect --brief <brief_id>
```

### B. Multi-change parallel pipeline (`openspec/` repos)

```bash
npc playbook install --host claude    # or --host codex / --dest <DIR>
```

Inside a Git repo with `openspec/`:

```text
/spine-run --auto --max-parallel 4                       # run active changes in parallel batches
/spine-run add rate limiting to the auth module --auto   # break goal into changes, then run
```

See [docs/usage.md](docs/usage.md) for the full setup.

### Requirements

- **Required**: Python ≥ 3.11; `git` (needed for pipeline and Git sync modes; local `npc brief` works outside Git too)
- **Optional (by stage)**: `codex` CLI (default reviewer; can switch to `claude`); `openspec` CLI (only for `npc archive run`); `jq` recommended (`portable-timeout` is set up on first `npc init`)

## Supported clients & multi-machine setups

Works with desktop multi-model apps, terminal agent CLIs (Claude Code, Codex CLI, Kimi CLI, Qwen Code, OpenCode, or any tool via `npc playbook install --dest`), and remote Linux/macOS SSH servers. Client detection (`[host]` config or `CLAUDECODE` env var) falls back to generic mode outside Claude Code, and project docs fall back from `CLAUDE.md` to `AGENTS.md`.

Across multiple machines, keep one always-on machine for coordination and run short-lived tasks on the others (`node-a`, `node-b`, …). Share an optional task Git repo via `[brief]` (`sync_mode = "rebase-push"` or `"branch-mr"`), organized into folders by host and date (`{host}/{yyyy_mm}/{yyyy_mm_dd}/{task_id}`) with a shared `timezone`. No background agent service or shared database is needed.

## Common commands

High-level commands stay short so models can do one clear thing per call:

| Command | What it does |
|---|---|
| `npc brief pack` / `record` / `inspect` | create a task record with file references / run checks (`shell=False`, process-group cleanup; clean `HEAD` worktree when synced in-repo) and record callbacks / show single-line JSON or `--full` |
| `npc monitor` / `npc watch` | check background and remote jobs using real output (`--format line` for 1-line updates) / read-only snapshot |
| `npc verify tests` / `routing` | run project tests (with process-group timeout) / check that coding and review use different backends |
| `npc init --auto` / `npc resume detect` | start or resume an `openspec/` run (`run.json` + `active.json` under `~/task_log/`) |
| `npc implement record` / `npc fix record` | check a coder’s RESULT line and record timing and status |
| `npc review run --seq N --round M` | build review scope → run reviewer (with retry) → parse → track trend → check if stale |
| `npc archive run --seq N` | precheck → `openspec validate` → `openspec archive` → git commit |
| `npc integrate` / `npc change run` | merge a verified worktree into the target branch / drive one change’s code-review-fix loop |
| `npc agent prompt render` / `spawn-prompt` | write the full sub-agent prompt to a file and return a short summary + path |
| `npc telemetry hotspots` | summarize slow steps, failures, and retries across runs |

Lower-level commands (`state`, `phase`, `review parse`, `playbook`, …) remain available for debugging and custom scripts. See [docs/cli.md](docs/cli.md) for the full contract.

## Where files are stored

Nothing is written inside your business repositories:

```text
~/task_log/<PROJ_KEY>/
├── briefs/<task_id>/               # local npc brief files (meta.json, RESULT.json, DONE, verify.log)
├── active.json                     # pointer to the current openspec run
├── index.jsonl                     # run index (one JSON line per run)
├── <run_ts>-plan-state.json        # run state (+ .md human-readable view)
└── <run_ts>/                       # per-run files (run.json, events, tasks/, 001-<change>/)
```

When `[brief].repo_path` is set, task folders move into that separate Git repo (default layout `{host}/{yyyy_mm}/{yyyy_mm_dd}/{task_id}`).

## Configuration

TOML config files. Passing `--config <path>` reads **only that single file without merging**. Otherwise, `<repo>/.npc/config.toml` > `~/.config/npc/config.toml` > `~/task_log/config.toml` are deep-merged in order (override the global config folder with `NPC_CONFIG_HOME`).

Sections cover `[review]`, `[providers.*]` / `[coder]`, `[verify]`, `[integrate]`, `[host]`, optional `[brief]` (`repo_path`, `host`, `layout`, `sync_mode`, `remote`, `branch`, `mesh_file`, `timezone`), and optional `[experience]`. See [docs/configuration.md](docs/configuration.md).

## Design principles & what we don’t do

- **Separate judgment from execution** — the model makes decisions; Python handles state, file paths, checks, and subprocesses.
- **Don’t pass large text through chat** — keep templates and long logs on disk; return short JSON or file paths.
- **Use JSON and exit codes** — branch on structured fields and `$?`, not free-form prose.
- **Coding can be cheap; review must be independent** — coding backends never approve their own work, and reviewers never receive past coding lessons.
- **What we intentionally don’t do** — no daemon/HTTP/MCP server, no third-party Python runtime dependencies, no custom workflow DSL replacing your client, no hidden files inside business repos, and no client lock-in.

See [docs/principles.md](docs/principles.md) and [docs/design.md](docs/design.md) for details.

## Release history

| Version | Highlights |
|---|---|
| `1.0–1.4` | Core CLI commands, run context discovery, telemetry, `doctor`, `verify tests / routing / manifest`, and `plan waves` |
| `1.5–1.7` | `change run`, `integrate`, `[providers.*]` backend registry, cross-client playbooks, and bilingual docs |
| `1.8` | Isolated worktree parallel runs, derived-file regeneration, delta reviews, and optional OpenViking past lessons |
| `1.9` | Unified `npc monitor` signals for background jobs and `--format line` output (`1.9.1`) |
| `1.10` | Standalone `npc brief` task files, `path@SHA` references, clean `HEAD` verification, and optional multi-host Git sync |

See [CHANGELOG.md](CHANGELOG.md) for the full version-by-version history.

## Documentation

| Doc | Contents |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | Release history and compatibility rules (Keep a Changelog) |
| [docs/usage.md](docs/usage.md) | Recommended setup: CLI + workflow files + project docs |
| [docs/cli.md](docs/cli.md) | Full `npc` contract: flags, stdout schemas, exit codes |
| [docs/configuration.md](docs/configuration.md) | Reviewers, coder providers, `[brief]`, `[host]`, `[experience]` |
| [docs/experience.md](docs/experience.md) | Optional OpenViking lessons setup and limits |
| [docs/design.md](docs/design.md) | Architecture and design decisions |
| [docs/principles.md](docs/principles.md) | Core principles and roadmap |

## Running tests

```bash
uv run pytest -q            # full suite (46 files, 1,100+ tests)
uv run pytest --cov=npc     # coverage report
```

Tests run in isolation using `tmp_path` + monkeypatch and never touch your real `~/task_log` or tool config folders; external binaries (`codex`, `openspec`) are faked in tests.

## License

MIT
