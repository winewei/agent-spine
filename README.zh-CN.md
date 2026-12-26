# agent-spine

[English](README.md) | **简体中文** · [更新日志](CHANGELOG.zh-CN.md)

面向各类 AI 编程工具、多会话工作台与远程服务器的轻量命令行工具（`npc`，`v1.10.0`）。它本身不常驻内存、不保存会话状态，专门负责把任务说明整理成文件、在干净环境里跑检查、把审查交给另一家强模型、查看后台任务进度，以及管理多分支并行开发。

agent-spine 最初是给 `openspec/` 研发流程写的辅助工具，后来发展成职责清晰的三层分工：文件和 Git 负责保存长期信息；AI 编程工具/客户端负责理解需求和做判断；`npc` 命令行工具（像游戏里的 NPC 一样简单、稳定、每次只做一件事）负责读写任务文件、运行测试、调用审查和合并代码。

## 为什么做这个工具

日常用 AI 写代码、查问题或跨机器协作时，经常会遇到下面几个痛点：

- **聊天记录太长，越聊越贵也越容易出错** — 一直不关聊天窗口、来回复制长段日志和需求，会把对话拖到上万条，缓存频繁失效，也容易出现不同会话状态对不上的情况。用 agent-spine 时，需求和证据都写成文件或放到 Git 仓库里；主会话只传一段简短摘要（约 100 字）和文件路径（带版本号 `path@SHA`），子任务做完就结束当前会话。
- **靠模型来回问“好了没”，既慢又容易误判** — 让大模型读自然语言汇报或定时轮询状态，既白花费用，也容易把口头说的“做完了”当成真通过。`npc` 把能用程序判断的事全交给 Python 直接处理：退出码（`0` 成功 / `1` 任务或检查失败 / `2` 参数用法错误 / `3` 环境错误 / `4` 外部依赖缺失 / 5 交互模式停下等待人工确认）、单行 JSON 结果、真实测试命令和文件检查，全程不消耗模型 Token。
- **写代码的模型自己审自己，容易漏问题** — 平时可以让便宜快的模型写代码、改脚本、筛日志，但代码审查要换用另一家强模型独立审查（`npc verify routing` 会直接阻止同一个模型后端自审）。如果开启了可选的 OpenViking `[experience]` 功能，历史经验只发给写代码的模型参考（`implement` / `fix`），不会发给审查模型（`npc review run` 和 `npc brief pack --role review` 会直接跳过读取）。配置了 `verify_cmd` 后，`npc brief record` 在标记 `DONE`（未传 `--skip-verify-reason`）或传了 `--run-verify` 时，默认在工作目录用 `shlex.split` + `shell=False` 和独立进程组真实跑一遍检查命令；当 `sync_mode != "none"` 且检查目录在 `repo_path` 里面时，会自动切到一个干净的临时 detached `HEAD` worktree 里跑检查，避免没提交的本地改动蒙混过关。检查失败会记为 `VERIFY_FAILED`（退出码 `1`）并拒绝标记 `DONE`。
- **工具内置暂停信号与外部审批规则** — `npc change run` 在未加 `--auto` 的交互模式下，遇到失败、问题未收敛或达到轮次上限时，会以 `status=needs-decision`（退出码 `5`）停下，等待人工决定；`npc brief record` 也提供 `--status NEED_HUMAN`，供执行方主动把任务标记为需要人工介入。`spine-run --auto` 和 `npc integrate --prepared` 会把校验通过的变更直接快进合并到启动流程时的当前分支，不会自动拦截 `main`。如果要求合并主分支、打版本标签或写生产环境前必须经过人工审批，应在特性分支上运行，并由客户端权限、分支或 PR 保护规则或团队流程来控制。
- **保持简单，不绑定特定客户端** — 没有后台常驻服务，也没有 HTTP 或 MCP 服务（每次调用约 30–50ms，跑完就退）；不依赖第三方 Python 运行时包（`dependencies = []`，只需要 Python ≥ 3.11 和 `git`）；不在你的业务代码仓库里塞隐藏文件（状态统一放在 `~/task_log/` 或独立任务 Git 仓库）；就算不用任何图形界面或外部调度工具，直接在命令行里也能照常使用。

## 三种常见用法（按需选用）

不需要一开始就把所有功能都配齐，按手头任务的大小选用即可：

### 1. 日常单任务与跨机交接（`npc brief`，v1.10）

在任意目录都能直接用（不需要 `openspec/` 或 `npc init`，默认纯本地模式甚至不需要 `git`），适合日常改代码、排查问题、核对数据、调研和跨会话/跨机器交接。

- **`npc brief pack`** — 创建任务记录，输出一段简短摘要和文件引用（约 100 字摘要 + `--path` / `path@SHA`，直接引用已有文件路径，不重复复制内容）。摘要超过 250 字时只会给出提醒（`summary_long_prefer_file`）；传 `--role review` 时会跳过读取历史经验（`review-role-isolated`）。
- **`npc brief record`** — 如果任务信息（`meta.json`）里配置了 `verify_cmd`，在标记 `DONE`（未传 `--skip-verify-reason`）或显式传 `--run-verify` 时，默认在工作目录用 `shlex.split` + `shell=False` 和独立 POSIX 进程组运行检查命令，超时会整组清理子进程；当 `sync_mode != "none"` 且检查目录位于 `repo_path` 内时，自动在干净的临时 detached `HEAD` worktree 中运行检查，防止未提交改动影响结果。检查失败记为 `VERIFY_FAILED`（退出码 `1`）并拒绝标记 `DONE`；通过后原子写入 `RESULT.json` / `DONE`，并自动算出 `reply_chain` 回调目标（弹出最后一项）。
- **`npc brief inspect`** — 默认输出一行 JSON 摘要（还没完成时 `status="PENDING"`；加 `--full` 可查看完整 `RESULT.md`，并按记录的 `@SHA` 版本读取）。
- **可选的 Git 同步（`[brief]`）** — `none`（默认纯本地，保存在 `~/task_log/<proj_key>/briefs/`）；`rebase-push`（按机器名和日期分目录存放，读写前先拉取变基，写完只提交当前任务目录并推送，发布 `DONE` 前会检查远端分支是否已被别人推进）；`branch-mr`（推送独立分支 `task/<host>/<task_id>` 并自动生成 GitHub PR / GitLab MR 创建链接）。支持用 IANA `timezone` 统一不同时区机器的日期目录。

### 2. 后台任务与远程作业进度检查（`npc monitor` / `npc watch`，v1.9）

通过真实工作成果来判断进度（比如输出文件有没有变化、worktree 有没有新改动、`--probe` 检查命令输出、`--done` / `--alive` 检查和 `--deadline-seconds` 超时限制），而不是只看日志文件更新时间。发现完成、退出或超时时发出 `DONE_SIGNAL` / `EXITED_SIGNAL` / `DEADLINE` 提醒，等主会话核实后再执行 `finish` 或 `cancel` 结束任务。加 `--format line`（v1.9.1）可以把每次提醒压缩成一行纯文本，详细内容留在文件里。

### 3. 多需求并行开发流程（`spine-run` + `npc`，v1.0–1.8）

在包含 `openspec/` 的 Git 项目里，`spine-run` 可以把一句话目标或一批变更按依赖顺序分批并行。每个变更都在独立的 Git worktree 里跑完 `写代码 → 换一家模型独立审查 → 修复问题`（`npc change run`），并强制把便宜的编码模型和强审查模型分开配置（`npc verify routing`）。校验通过后由 `npc integrate --prepared` 依次合并到目标分支（支持在 `[integrate]` 里配置自动重新生成锁文件等派生文件），用 `npc telemetry hotspots` / `spine-analyze` 统计耗时和常出问题的环节；还可以按需开启 OpenViking 从已通过的记录中提炼可复用经验（`[experience]`，默认关闭，见 [docs/experience.md](docs/experience.md)）。

## 分层协作示意图

```text
┌─ 文件与 Git（长期保存信息）───────────────────────────────────────┐
│  AGENTS.md / CLAUDE.md · ~/task_log/ · 可选的独立任务 Git 仓库    │
└──────────────────────────────┬────────────────────────────────────┘
                               │  约 100 字摘要 + path@SHA
┌─ AI 编程工具 / 客户端（理解需求与做判断）─────────────────────────┐
│  Claude Code / Codex / T3 Code / Kimi / Qwen / OpenCode / 命令行  │
│  + 可选流程文件（用 `npc playbook install` 安装到对应工具目录）   │
└──────────────────────────────┬────────────────────────────────────┘
                               │  单行 JSON + 退出码
┌─ npc 命令行工具（无状态，负责执行具体步骤）───────────────────────┐
│  brief · monitor / watch · verify · review run · change run ·     │
│  integrate · state · agent prompt · playbook · telemetry          │
└───────────────────────────────────────────────────────────────────┘
```

## 快速开始

```bash
# 1) 直接从 GitHub 安装 npc 命令（不用先 clone）
uv tool install --force --from git+https://github.com/winewei/agent-spine.git npc
npc --version          # npc 1.10.0
```

升级时建议指定版本标签：`uv tool install --reinstall --from git+https://github.com/winewei/agent-spine@v<版本> npc`。**不要**用本地开发目录（`--from .`）安装全局 `npc`，以免没写完的代码影响日常使用。平时改代码时在仓库里跑 `uv run npc ...`；`npc doctor` 会把从本地目录安装的情况标为 `install-source: warn`。

### 用法 A：任意目录的日常任务（零配置直接用 `npc brief`）

```bash
# 1) 记录任务摘要、相关文件路径和校验命令
npc brief pack --slug fix-parser --summary "修复 csv 解析器尾部空行异常" \
  --path src/parser.py --verify "pytest tests/test_parser.py"

# 2) 做完后记录结果并真实跑一遍校验（失败会拒绝标记 DONE）
npc brief record --brief <brief_id> --status DONE --summary "已处理尾部空行，单测通过"

# 3) 查看一行 JSON 摘要（加 --full 输出完整 RESULT.md）
npc brief inspect --brief <brief_id>
```

### 用法 B：多需求并行开发流程（带 `openspec/` 的仓库）

```bash
npc playbook install --host claude    # 也可以用 --host codex 或 --dest <DIR>
```

在带 `openspec/` 的 Git 工程里执行：

```text
/spine-run --auto --max-parallel 4       # 按依赖顺序分批并行处理所有未完成变更
/spine-run 给认证模块加请求限流 --auto    # 先拆成多个变更，再走同一套流程
```

完整步骤见 [docs/usage.md](docs/usage.md)。

### 运行依赖

- **必需**：Python ≥ 3.11；`git`（并行流程和 Git 同步模式需要；`npc brief` 纯本地模式在非 Git 目录也能用）
- **按需可选**：`codex` CLI（默认审查工具，可改用 `claude`）；`openspec` CLI（只有 `npc archive run` 需要）；推荐安装 `jq`（首次 `npc init` 时会自动准备 `portable-timeout`）

## 支持的客户端与多机配合

支持桌面多模型工具、常见命令行 AI 工具（Claude Code、Codex CLI、Kimi CLI、Qwen Code、OpenCode，或其他通过 `npc playbook install --dest` 安装到对应工具目录的客户端）以及远程 Linux/macOS SSH 服务器。工具类型探测（`[host]` 配置或 `CLAUDECODE` 环境变量）在非 Claude Code 环境下会自动退回通用模式，项目说明文件按 `CLAUDE.md` → `AGENTS.md` 的顺序查找。

多台机器配合时，推荐让一台常驻主机负责调度、其他机器按需执行：远程机器（如 `node-a`、`node-b`）只运行短任务，用完即退，通过 `[brief]` 共用一个独立任务 Git 仓库（`sync_mode = "rebase-push"` 或 `"branch-mr"`，默认按机器名和日期分目录 `{host}/{yyyy_mm}/{yyyy_mm_dd}/{task_id}` 存放，并用 `timezone` 统一时区），不需要后台常驻程序或共享数据库。

## 常用命令表

给模型日常调用的命令保持精简，一次调用完成一件事：

| 命令 | 作用 |
|---|---|
| `npc brief pack` / `record` / `inspect` | 创建任务记录并输出文件路径引用 / 运行校验（`shell=False` + 进程组清理；同步仓库内自动用干净 `HEAD` worktree）并写入结果与回调 / 查看单行 JSON 或 `--full` |
| `npc monitor` / `npc watch` | 按实际输出文件和检查命令查看后台或远程任务进度（`--format line` 单行输出）/ 只读查看当前活动快照 |
| `npc verify tests` / `routing` | 运行项目测试（支持进程组超时清理）/ 检查写代码和审查是不是用了不同模型 |
| `npc init --auto` / `npc resume detect` | 初始化或继续执行 `openspec/` 流程（在 `~/task_log/` 生成 `run.json` 和 `active.json`） |
| `npc implement record` / `npc fix record` | 检查编码阶段输出的 RESULT 行，记录耗时和状态 |
| `npc review run --seq N --round M` | 生成审查范围 → 调用审查模型（支持重试）→ 解析结果 → 统计趋势 → 判断是否过期 |
| `npc archive run --seq N` | 归档前检查 → `openspec validate` → `openspec archive` → Git 提交 |
| `npc integrate` / `npc change run` | 把校验通过的 worktree 合并到目标分支 / 跑单个变更的完整开发与修复流程 |
| `npc agent prompt render` / `spawn-prompt` | 把完整的子任务提示词写入文件，只返回简短摘要和文件路径 |
| `npc telemetry hotspots` | 统计多次运行的耗时、失败和重试情况 |

底层命令（`state`、`phase`、`review parse`、`playbook` 等）保留给调试和自定义脚本使用，完整说明见 [docs/cli.md](docs/cli.md)。

## 文件存放位置

不会往你的业务代码仓库里写入隐藏文件：

```text
~/task_log/<PROJ_KEY>/
├── briefs/<task_id>/               # 本地 npc brief 文件（meta.json、RESULT.json、DONE、verify.log）
├── active.json                     # 指向当前正在执行的 openspec 流程
├── index.jsonl                     # 历次运行索引（每次运行一行 JSON）
├── <run_ts>-plan-state.json        # 当前运行状态文件（附 .md 文本视图）
└── <run_ts>/                       # 单次运行中间文件（run.json、事件记录、tasks/、001-<change>/）
```

配置了 `[brief].repo_path` 后，任务文件会保存到那个独立的 Git 仓库里（默认目录结构为 `{host}/{yyyy_mm}/{yyyy_mm_dd}/{task_id}`）。

## 配置文件说明

使用 TOML 格式。传入 `--config <path>` 时**只读取指定的那一个文件，不参与合并**；不传 `--config` 时，会按 `<repo>/.npc/config.toml` > `~/.config/npc/config.toml` > `~/task_log/config.toml` 的顺序做三层深合并（可通过 `NPC_CONFIG_HOME` 修改全局配置目录）。

可配置项包括 `[review]`、`[providers.*]` / `[coder]`、`[verify]`、`[integrate]`、`[host]`、可选的 `[brief]`（`repo_path`、`host`、`layout`、`sync_mode`、`remote`、`branch`、`mesh_file`、`timezone`）以及可选的 `[experience]`。详细说明见 [docs/configuration.md](docs/configuration.md)。

## 设计原则与明确不做的事

- **判断和执行分开** — 模型负责理解问题和做决策；Python 脚本负责状态记录、文件路径引用、跑校验和调子进程。
- **不让模型搬运大段文本** — 提示词模板和长日志都保存在文件里，命令只返回简短 JSON 或文件路径。
- **靠 JSON 和退出码判断结果** — 分支逻辑只看结构化字段和退出码（`$?`），不去解析自然语言句子。
- **写代码可以用便宜模型，审查必须换一家强模型** — 禁止写代码的模型自己审自己，历史经验也只发给写代码的模型参考，不发给审查模型。
- **明确不做的事** — 不做后台常驻服务/HTTP 服务/MCP 服务；不引入第三方 Python 运行时依赖；不另造一套替代客户端的工作流语言；不往业务仓库里写隐藏文件；不绑定特定客户端。

更多说明见 [docs/principles.md](docs/principles.md) 和 [docs/design.md](docs/design.md)。

## 版本演进

| 版本 | 主要变化 |
|---|---|
| `1.0–1.4` | 基础命令化、运行上下文自动查找、统计记录、`doctor`、`verify tests / routing / manifest` 与 `plan waves` |
| `1.5–1.7` | `change run`、`integrate`、`[providers.*]` 模型后端注册表、跨客户端 playbook 与双语文档 |
| `1.8` | 独立 worktree 并行开发、派生文件重新生成、增量审查与可选 OpenViking 历史经验 |
| `1.9` | 统一的 `npc monitor` 后台作业进度检查与 `--format line` 单行输出（`1.9.1`） |
| `1.10` | 脱离 `openspec/` 的 `npc brief` 任务文件、`path@SHA` 引用、干净 `HEAD` 校验与可选多机 Git 同步 |

完整版本变更见 [CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md)。

## 文档目录

| 文档 | 内容 |
|---|---|
| [CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md) | 版本更新日志与兼容规则（Keep a Changelog） |
| [docs/usage.md](docs/usage.md) | 推荐配置：命令行工具 + 流程文件 + 项目说明 |
| [docs/cli.md](docs/cli.md) | `npc` 完整说明：参数、输出格式与退出码 |
| [docs/configuration.md](docs/configuration.md) | 审查模型、编码后端、`[brief]`、`[host]`、`[experience]` |
| [docs/experience.md](docs/experience.md) | 可选 OpenViking 经验功能配置与限制 |
| [docs/design.md](docs/design.md) | 整体设计与关键决策记录 |
| [docs/principles.md](docs/principles.md) | 核心原则与后续规划 |

## 测试命令

```bash
uv run pytest -q            # 跑全量测试（46 个文件，1,100+ 用例）
uv run pytest --cov=npc     # 查看测试覆盖率
```

所有测试都通过 `tmp_path` 和 monkeypatch 隔离运行，不会动到真实的 `~/task_log` 或工具配置目录；测试里的外部命令（如 `codex`、`openspec`）都会用模拟程序代替。

## License

MIT
