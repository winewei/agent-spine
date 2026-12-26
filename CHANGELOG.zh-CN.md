# 更新日志

[English](CHANGELOG.md) | **简体中文**

本文件记录 `agent-spine`（`npc`）的重要变更。

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)兼容规则：命令改名、参数语义变化或移除 JSON 字段升主版本号；新增子命令或字段升次版本号，保持向后兼容。

已打标签的发布版本链接到 GitHub compare 或 release tag 页面；未打标签的中间小版本链接到对应的真实 commit。

## [1.10.0] - 2026-12-25

标签 `v1.10.0` · PR [#28](https://github.com/winewei/agent-spine/pull/28)、[#29](https://github.com/winewei/agent-spine/pull/29)、[#30](https://github.com/winewei/agent-spine/pull/30)

### 新增

- `npc brief`（`pack` / `record` / `inspect`）单任务记录与跨机器文件交接命令，脱离 `openspec/` 与 `npc init` 独立可用；默认 `sync_mode="none"` 纯本地保存，可选通过 `[brief]` 配置连接独立 Git 任务仓库（支持 `rebase-push` 按机器名和日期分目录同步、`branch-mr` 推送独立分支并自动生成 GitHub PR / GitLab MR 创建链接）。
- `path@SHA` 版本路径引用（支持 `pack --path`、`record --brief`、`inspect --brief` 与 `--full` 按记录的提交版本读取）、结构化 `path_entries` 区分字面含 `@hex` 的文件名、`[brief].timezone`（支持 `local`、`UTC` 与 IANA 时区）统一跨时区机器的日期目录，以及 `--role review` 跳过读取 OpenViking 历史经验。
- `npc brief record` 真实执行 `verify_cmd` 校验机制（`shlex.split` + `shell=False`、独立 POSIX 进程组超时清理；当 `sync_mode != "none"` 且校验目录位于 `repo_path` 内时自动切入干净临时 detached `HEAD` worktree 校验；`rebase-push` 在发布 `DONE` 前检查远端分支是否已被他人推进；校验失败记录 `VERIFY_FAILED` 并拒绝标记 `DONE`）。

### 修复

- `src/npc/verify.py` 在缺失 `os.waitid` 的平台（如 macOS Python 3.13）下运行测试命令时，改用临时文件输出配合进程组清理安全回收后台子进程，消除挂起问题。

## [1.9.1] - 2026-09-26

提交 [`af0e772`](https://github.com/winewei/agent-spine/commit/af0e77298199e6ea7e7653b628db7d8b40a91536) · PR [#26](https://github.com/winewei/agent-spine/pull/26)

### 新增

- `npc monitor tick` 与 `follow` 支持 `--format line` 单行纯文本输出（默认仍保持 `--format json`）。
- `npc playbook show` 新增 `--section` 按需读取分节，`playbook list` 新增 `sections` 字段，将 `spine-run` 常驻提示词从约 32 KB 精简至约 20 KB。

## [1.9.0] - 2026-09-24

标签 `v1.9.0` · PR [#25](https://github.com/winewei/agent-spine/pull/25)

### 新增

- `npc monitor` 统一支持子任务与后台作业跟踪（`--kind job`、`--probe`、`--done`、`--alive`、`--deadline-seconds`），新增完成/退出/超时信号（`DONE_SIGNAL` / `EXITED_SIGNAL` / `DEADLINE`）与无进展提醒（`STALL`）。
- 新增 `list` / `cancel` 子命令、`finish --result`、`ack --deadline-seconds` 与 `--owner` 跨会话作用域。

### 变更

- 持续有产出变化的任务询问间隔放宽至 1800 秒。
- `follow` 仅在新事项或到期提醒时输出。
- 进度检查命令移出状态锁并在独立进程组运行；历史记录独立写入 `monitor.history.jsonl`。

## [1.8.2] - 2026-09-24

标签 `v1.8.2` · PR [#24](https://github.com/winewei/agent-spine/pull/24)

### 新增

- `[integrate]` 配置（`derived` + `regenerate`）支持在合并时自动重新生成锁文件或生成代码。
- 新增 `[verify].test_timeout` 测试超时与进程组清理。
- 目标分支前进后支持仅审查合并增量补丁（`round-N.integration-delta.diff`）。

### 变更

- 补丁一致性比对改用 `git patch-id --verbatim`（忽略单纯行号偏移）。
- `needs-resolution` 返回 `reason` / `conflicts` / `files` 明细。
- 交互模式下连续 3 轮未清空问题时触发 `stale` 人工确认点。

## [1.8.1] - 2026-09-20

标签 `v1.8.1` · PR [#23](https://github.com/winewei/agent-spine/pull/23)

### 新增

- `npc change run --isolated [--handoff]` 支持每个变更在独立 Git worktree 中跑完编码、审查与修复全流程，由 `npc integrate --prepared` 依次合并发布。
- 初版 `npc monitor`（基于 worktree diff 与已登记的输出文件判断进度）。
- `npc plan ready` 新增 `file_policy="isolated"`，不再因共用文件自动串行阻塞。

### 变更

- `npc init` 记录启动分支完整引用与起始提交，合并前强校验分支身份并保留完整提交链。

## [1.8.0] - 2026-09-20

标签 `v1.8.0` · PR [#19](https://github.com/winewei/agent-spine/pull/19)–[#22](https://github.com/winewei/agent-spine/pull/22)

### 新增

- 可选 OpenViking 历史经验功能（`[experience]` 配置、`npc experience doctor / status / recall` 及上传前凭据脱敏），从已审查通过并归档的变更中提炼可复用经验注入编码提示词，审查阶段跳过注入。

### 变更

- `new-plan-changes-v4` 并入 `spine-run` 作为统一入口（兼容一句话目标、指定变更或全部活跃变更，`v4` 保留为兼容别名）。

### 修复

- `npc doctor` 将本地源码目录安装的全局 CLI 统一标记为 `install-source: warn`（[#19](https://github.com/winewei/agent-spine/pull/19)）。

## [1.7.1] - 2026-09-05

标签 `v1.7.1` · PR [#17](https://github.com/winewei/agent-spine/pull/17)、[#18](https://github.com/winewei/agent-spine/pull/18)

### 新增

- `[verify].test_baseline = "strict|diff"`，允许 `npc integrate` 对比合并前后的失败用例集合（适配存在既有失败用例的仓库）。

### 修复

- `npc archive run` 识别 `openspec archive` 打印 `Aborted` 却返回退出码 `0` 的静默中止情况。
- `npc verify manifest` 对 `action=delete` 条目改为检查文件已删除（[#17](https://github.com/winewei/agent-spine/pull/17)）。

## [1.7.0] - 2026-07-19

标签 `v1.7.0` · PR [#11](https://github.com/winewei/agent-spine/pull/11)–[#16](https://github.com/winewei/agent-spine/pull/16)

### 新增

- 跨客户端支持（Claude Code / Kimi CLI / Qwen Code / Codex / OpenCode）。
- 新增 `npc playbook list / show / install`、`[host]` 客户端探测、`CLAUDE.md` → `AGENTS.md` 项目说明回退与 `doctor` `host` 检查。
- 新增中英文双语 `README` 与独立 `docs/configuration.md`。

### 移除

- 移除 Claude Code 专属 plugin 打包清单，`npc` 成为唯一安装包。

## [1.6.0] - 2026-07-18

提交 [`20f0b04`](https://github.com/winewei/agent-spine/commit/20f0b0478bd7cea2ccceed9017b8540186c9a653) · PR [#8](https://github.com/winewei/agent-spine/pull/8)

### 新增

- `[providers.*]` 模型后端注册表（支持通过 `env_file` 接入任意 Anthropic 兼容接口如 Kimi / Qwen / DeepSeek / MiMo，以及 `codex exec`）。
- 配置文件改为三层深合并。
- `npc verify routing` 扩展为禁止任何带 `env_file` 的第三方编码后端兼任审查，`doctor` 新增 `providers` 检查。

## [1.5.0] - 2026-07-18

提交 [`9145915`](https://github.com/winewei/agent-spine/commit/9145915e3d3bd1449b657ab194839971349a4bd4)、[`c80176e`](https://github.com/winewei/agent-spine/commit/c80176ed8658cbbfc2be9152e6b3f37a71c5971d) · PR [#3](https://github.com/winewei/agent-spine/pull/3)、[#6](https://github.com/winewei/agent-spine/pull/6)

### 新增

- `npc change run`（一条命令跑完单个变更的编码、审查、修复与归档）、`npc integrate`、`npc status --brief`、`npc state note`、`npc verify tasks`、`state init-run --goal` 与 `deviation` 记录于 2026-07-14 随 PR #3（`9145915`）合入 `main`。

### 变更

- 2026-07-18，PR #6（`c80176e`）将 `pyproject.toml` 版本号同步为 `1.5.0`。

## [1.4.0] - 2026-07-03

标签 v1.4.0（2026-07-03）· 于 2026-07-14 经 PR #3（9145915）合入 main

### 新增

- `npc plan waves`（按依赖先后顺序划分并行批次）。
- `npc verify manifest`（产出文件与哈希校验）。
- `npc notify`（Webhook 通知）、`npc task` / `npc watch` 任务观测命令及全命令 `--help` 示例说明。

## [1.3.0] - 2026-06-23

提交 [`85dc028`](https://github.com/winewei/agent-spine/commit/85dc028efb6c52edc1b33fdf1531b9bdf5f711c4)、[`a77a904`](https://github.com/winewei/agent-spine/commit/a77a904b3af7fcea4dab163801d3c34acd84dd47) · PR [#1](https://github.com/winewei/agent-spine/pull/1)、[#2](https://github.com/winewei/agent-spine/pull/2)

### 新增

- `npc doctor` 环境体检、`npc verify tests` 与 `npc verify routing`。
- `npc implement run` / `npc fix run`，以及 `[coder]` 与 `[verify]` 配置段。
- Claude Code 下 `npc init --auto` 自动写入 `.claude/settings.json` 权限白名单。

## [1.2.0] - 2026-06-01

提交 [`9c1ed32`](https://github.com/winewei/agent-spine/commit/9c1ed321a20c99c386c8925b38b3d924d50a10d5)

### 新增

- `npc telemetry` 统计子命令族（`emit` / `tail` / `agg` / `hotspots` / `estimate-tokens`）及阶段自动记录钩子，跨次运行数据保存在 `~/task_log/_telemetry/events.ndjson`。

## [1.1.0] - 2026-05-29

标签 `v1.1.0` · 含 `0.1`–`1.0` 初始能力

### 新增

- 首个公开版本。包含基础状态与审查解析命令（`0.1`）、基于 `run.json` + `active.json` 的运行上下文自动查找（`0.2`）、高层流程命令 `review run` / `archive run` / `implement record` / `fix record`（`0.3`），以及把子任务提示词写入文件并返回简短路径引用的 `agent prompt render` / `spawn-prompt`（`1.0`）。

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
