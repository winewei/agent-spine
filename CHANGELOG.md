# Changelog

**English** | [简体中文](CHANGELOG.zh-CN.md)

All notable changes to `agent-spine` (`npc`) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html): renaming commands, changing argument semantics, or removing JSON output fields increments the major version; adding subcommands or fields increments the minor version while keeping backward compatibility.

For tagged releases, footer links point to GitHub compare views or release tags; for intermediate versions without a tag, footer links point to the corresponding commit.

## [1.10.0] - 2026-12-25

Tag `v1.10.0` · PRs [#28](https://github.com/winewei/agent-spine/pull/28), [#29](https://github.com/winewei/agent-spine/pull/29), [#30](https://github.com/winewei/agent-spine/pull/30)

### Added

- `npc brief` (`pack` / `record` / `inspect`) for single-task records and cross-machine file handoffs, usable anywhere without `openspec/` or `npc init`. Defaults to `sync_mode="none"` for local-only storage; optional `[brief]` config connects a separate Git task repository with `rebase-push` (directories grouped by host and date) or `branch-mr` (pushes a task branch and prints a GitHub PR / GitLab MR creation link).
- `path@SHA` revision-pinned path references across `pack --path`, `record --brief`, and `inspect --brief` (including reading recorded revisions with `--full`), structured `path_entries` to distinguish filenames containing literal `@hex` suffixes, `[brief].timezone` (`local`, `UTC`, or an IANA timezone) so hosts in different time zones share date directories, and `--role review` to skip reading OpenViking past lessons.
- Real `verify_cmd` execution in `npc brief record` using `shlex.split` with `shell=False` and an independent POSIX process group with timeout cleanup. When `sync_mode != "none"` and the verification directory is inside `repo_path`, checks run in a clean temporary detached `HEAD` worktree. `rebase-push` checks whether the remote branch moved ahead before publishing `DONE`. Failed checks record `VERIFY_FAILED` and refuse to mark the task `DONE`.

### Fixed

- `src/npc/verify.py`: on platforms without `os.waitid` (such as macOS Python 3.13), run test commands using temporary file output combined with process-group cleanup to reap background child processes safely and avoid hangs.

## [1.9.1] - 2026-09-26

Commit [`af0e772`](https://github.com/winewei/agent-spine/commit/af0e77298199e6ea7e7653b628db7d8b40a91536) · PR [#26](https://github.com/winewei/agent-spine/pull/26)

### Added

- `--format line` single-line plain-text output for `npc monitor tick` and `follow` (default remains `--format json`).
- `npc playbook show --section` for reading individual sections on demand and a `sections` field in `playbook list`, shrinking the resident `spine-run` prompt from roughly 32 KB to roughly 20 KB.

## [1.9.0] - 2026-09-24

Tag `v1.9.0` · PR [#25](https://github.com/winewei/agent-spine/pull/25)

### Added

- Unified subtask and background-job tracking in `npc monitor` (`--kind job`, `--probe`, `--done`, `--alive`, `--deadline-seconds`), terminal and timeout signals (`DONE_SIGNAL` / `EXITED_SIGNAL` / `DEADLINE`), and no-progress reminders (`STALL`).
- `list` and `cancel` subcommands, `finish --result`, `ack --deadline-seconds`, and `--owner` cross-session scoping.

### Changed

- Relaxed the check-in interval to 1800 seconds for tasks producing ongoing output changes.
- `follow` now prints only on new items or due reminders.
- Probe commands run outside the state lock in their own process group, and history is written separately to `monitor.history.jsonl`.

## [1.8.2] - 2026-09-24

Tag `v1.8.2` · PR [#24](https://github.com/winewei/agent-spine/pull/24)

### Added

- `[integrate]` configuration (`derived` + `regenerate`) to regenerate lockfiles or generated code during integration.
- `[verify].test_timeout` with process-group cleanup.
- Delta review patches (`round-N.integration-delta.diff`) after the target branch advances.

### Changed

- Patch identity comparison switched to `git patch-id --verbatim` so pure line-number shifts do not invalidate a match.
- `needs-resolution` returns `reason` / `conflicts` / `files` details.
- Interactive mode raises a `stale` confirmation point after 3 consecutive rounds without clearing open issues.

## [1.8.1] - 2026-09-20

Tag `v1.8.1` · PR [#23](https://github.com/winewei/agent-spine/pull/23)

### Added

- `npc change run --isolated [--handoff]` to execute coding, review, and fixes for each change in its own Git worktree, followed by sequential merging via `npc integrate --prepared`.
- Initial `npc monitor` implementation tracking progress from worktree diffs and registered artifacts.
- `file_policy="isolated"` in `npc plan ready` so shared files no longer force automatic serialization.

### Changed

- `npc init` records the starting branch full ref and base commit, verifies branch identity before merging, and preserves the full commit chain.

## [1.8.0] - 2026-09-20

Tag `v1.8.0` · PRs [#19](https://github.com/winewei/agent-spine/pull/19)–[#22](https://github.com/winewei/agent-spine/pull/22)

### Added

- Optional OpenViking past-lessons support (`[experience]` config, `npc experience doctor / status / recall`, and credential redaction before upload), extracting reusable lessons from verified and archived changes for coding prompts while skipping them during review.

### Changed

- Merged `new-plan-changes-v4` into `spine-run` as the single entry point supporting a one-line goal, selected changes, or all active changes (`v4` remains as a compatibility alias).

### Fixed

- `npc doctor` reports global CLIs installed from a local source directory as `install-source: warn` ([#19](https://github.com/winewei/agent-spine/pull/19)).

## [1.7.1] - 2026-09-05

Tag `v1.7.1` · PRs [#17](https://github.com/winewei/agent-spine/pull/17), [#18](https://github.com/winewei/agent-spine/pull/18)

### Added

- `[verify].test_baseline = "strict|diff"`, allowing `npc integrate` to compare the failing test set before and after merging for repositories with pre-existing failures.

### Fixed

- `npc archive run` detects when `openspec archive` prints `Aborted` while exiting with status `0`.
- `npc verify manifest` checks that `action=delete` entries no longer exist ([#17](https://github.com/winewei/agent-spine/pull/17)).

## [1.7.0] - 2026-07-19

Tag `v1.7.0` · PRs [#11](https://github.com/winewei/agent-spine/pull/11)–[#16](https://github.com/winewei/agent-spine/pull/16)

### Added

- Cross-client support for Claude Code, Kimi CLI, Qwen Code, Codex, and OpenCode.
- `npc playbook list / show / install`, `[host]` client detection, `CLAUDE.md` → `AGENTS.md` project-doc fallback, and the `host` check in `npc doctor`.
- Bilingual `README.md` / `README.zh-CN.md` and standalone `docs/configuration.md`.

### Removed

- Removed the Claude Code-specific plugin packaging manifest so `npc` is the single installed package.

## [1.6.0] - 2026-07-18

Commit [`20f0b04`](https://github.com/winewei/agent-spine/commit/20f0b0478bd7cea2ccceed9017b8540186c9a653) · PR [#8](https://github.com/winewei/agent-spine/pull/8)

### Added

- `[providers.*]` model backend registry supporting any Anthropic-compatible endpoint via `env_file` (such as Kimi, Qwen, DeepSeek, or MiMo) as well as `codex exec`.
- Three-layer deep merging for TOML configuration files.
- Extended `npc verify routing` to block any third-party coding backend configured with `env_file` from also acting as reviewer, and added the `providers` check to `npc doctor`.

## [1.5.0] - 2026-07-18

Commits [`9145915`](https://github.com/winewei/agent-spine/commit/9145915e3d3bd1449b657ab194839971349a4bd4), [`c80176e`](https://github.com/winewei/agent-spine/commit/c80176ed8658cbbfc2be9152e6b3f37a71c5971d) · PRs [#3](https://github.com/winewei/agent-spine/pull/3), [#6](https://github.com/winewei/agent-spine/pull/6)

### Added

- `npc change run` to run coding, review, fix, and archiving for a single change in one command, `npc integrate`, `npc status --brief`, `npc state note`, `npc verify tasks`, `state init-run --goal`, and `deviation` event recording were merged to `main` on 2026-07-14 via PR #3 (`9145915`).

### Changed

- On 2026-07-18, PR #6 (`c80176e`) synchronized the `pyproject.toml` version to `1.5.0`.

## [1.4.0] - 2026-07-03

Tag v1.4.0 (2026-07-03) · merged to main on 2026-07-14 via PR #3 (9145915)

### Added

- `npc plan waves` to group changes into dependency-ordered parallel batches.
- `npc verify manifest` for output file and hash verification.
- `npc notify` for webhook notifications, `npc task` / `npc watch` inspection commands, and `--help` usage examples across commands.

## [1.3.0] - 2026-06-23

Commits [`85dc028`](https://github.com/winewei/agent-spine/commit/85dc028efb6c52edc1b33fdf1531b9bdf5f711c4), [`a77a904`](https://github.com/winewei/agent-spine/commit/a77a904b3af7fcea4dab163801d3c34acd84dd47) · PRs [#1](https://github.com/winewei/agent-spine/pull/1), [#2](https://github.com/winewei/agent-spine/pull/2)

### Added

- `npc doctor` environment checks, `npc verify tests`, and `npc verify routing`.
- `npc implement run` / `npc fix run`, plus `[coder]` and `[verify]` configuration sections.
- `npc init --auto` to write `.claude/settings.json` permission allowlists under Claude Code.

## [1.2.0] - 2026-06-01

Commit [`9c1ed32`](https://github.com/winewei/agent-spine/commit/9c1ed321a20c99c386c8925b38b3d924d50a10d5)

### Added

- `npc telemetry` subcommands (`emit` / `tail` / `agg` / `hotspots` / `estimate-tokens`) and automatic stage-recording hooks storing cross-run events in `~/task_log/_telemetry/events.ndjson`.

## [1.1.0] - 2026-05-29

Tag `v1.1.0` · includes initial `0.1`–`1.0` capabilities

### Added

- First public release, covering basic state and review-parsing commands (`0.1`), automatic run-context discovery via `run.json` + `active.json` (`0.2`), high-level workflow commands `review run` / `archive run` / `implement record` / `fix record` (`0.3`), and `agent prompt render` / `spawn-prompt` to write sub-agent prompts to disk and return short path references (`1.0`).

[1.10.0]: https://github.com/winewei/agent-spine/compare/v1.9.0...v1.10.0
[1.9.1]: https://github.com/winewei/agent-spine/commit/af0e77298199e6ea7e7653b628db7d8b40a91536
[1.9.0]: https://github.com/winewei/agent-spine/compare/v1.8.2...v1.9.0
[1.8.2]: https://github.com/winewei/agent-spine/compare/v1.8.1...v1.8.2
[1.8.1]: https://github.com/winewei/agent-spine/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/winewei/agent-spine/compare/v1.7.1...v1.8.0
[1.7.1]: https://github.com/winewei/agent-spine/compare/v1.7.0...v1.7.1
[1.7.0]: https://github.com/winewei/agent-spine/compare/v1.4.0...v1.7.0
[1.6.0]: https://github.com/winewei/agent-spine/commit/20f0b0478bd7cea2ccceed9017b8540186c9a653
[1.5.0]: https://github.com/winewei/agent-spine/commit/c80176ed8658cbbfc2be9152e6b3f37a71c5971d
[1.4.0]: https://github.com/winewei/agent-spine/compare/v1.1.0...v1.4.0
[1.3.0]: https://github.com/winewei/agent-spine/commit/85dc028efb6c52edc1b33fdf1531b9bdf5f711c4
[1.2.0]: https://github.com/winewei/agent-spine/commit/9c1ed321a20c99c386c8925b38b3d924d50a10d5
[1.1.0]: https://github.com/winewei/agent-spine/releases/tag/v1.1.0
