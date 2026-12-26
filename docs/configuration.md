# 配置指南：review 引擎 / coder 多模型 / 宿主

npc 的配置为 TOML 文件，按优先级分层加载：

1. `--config <path>`（CLI 显式传入；只读该文件，不参与合并）
2. `<repo_root>/.npc/config.toml`（项目级；可入 git，只放路由不放凭据）
3. `~/.config/npc/config.toml`（用户全局；provider 定义与凭据指针的家）
4. `~/task_log/config.toml`（兼容 task_log 布局）

2-4 层做**分层深合并**（v1.6+）：table 递归合并、标量/数组整体覆盖，低优先级打底、高优先级覆盖。典型分工：全局定义 `[providers.*]`，项目只写 `[coder]` 路由。

---

## Review 引擎配置

`npc review run` 默认用 `codex`，也可切到 `claude`（即 `claude -p` 非交互模式）。

完整 schema：

```toml
[review]
engine = "codex"           # codex（默认）| claude

[review.codex]
bin = "codex"              # 可省略；默认 PATH 查找

[review.claude]
bin = "claude"             # 可省略；默认 PATH 查找
model = "claude-opus-4-7"  # 可省略；省略则用 claude 默认 model
extra_args = ["--permission-mode", "default"]   # 可省略
```

### 用自定义 claude 包装（路由到 qwen / deepseek 等后端）

常见做法是用 shell alias 把 `claude` 指到不同后端，例如 `~/.zshrc` 里：

```zsh
alias claude-qwen='claude --settings ~/.claude/qwen-settings.json'
```

**alias 不能直接填进 `bin`**——npc 用 `subprocess` 起子进程，不经过 shell，看不到 `.zshrc` 里的 alias。正确做法是把 alias 拆成 `bin` + `extra_args`：

```toml
[review]
engine = "claude"

[review.claude]
bin = "claude"
extra_args = ["--settings", "/Users/you/.claude/qwen-settings.json"]
```

四个易错点：

- **`bin` 填真实可执行文件**（`claude`，PATH 上有；或写绝对路径），**不是 alias 名**。
- **alias 后面的 flag 全挪进 `extra_args`**；npc 会拼成 `claude -p --output-format text <extra_args...>`，顺序无所谓。
- **路径必须用绝对路径，`~` 不会展开**——`extra_args` 原样进 argv、不经过 shell，写 `~/...` 会被当字面量找不到文件。
- 后端模型由 settings 文件决定时，**别再设 `model`**，否则会多传一个冲突的 `--model`。

> 若 alias 里含内联环境变量（如 `FOO=bar claude ...`），`extra_args` 表达不了，需做一个真实 wrapper 脚本（如 `~/.local/bin/claude-qwen`，内部 `export` 后 `exec claude "$@"`），再把 `bin` 指向它的绝对路径。

---

## Coder 多模型配置（每工程独立选型）

v1.6+ 的 coder（implement / fix 执行体）通过 **provider 注册表**路由：全局定义一次模型与凭据，每个工程只声明"用哪个"。内置三个 provider 无需声明：`claude`（默认，走订阅）、`mimo`、`codex`。接入 kimi / qwen / deepseek 等 Anthropic 兼容端点按下面四步照做。

**第 1 步：为每个模型建一个 env 凭据文件**（全局，勿入任何 git 仓库）：

```bash
mkdir -p ~/.config/npc
cat > ~/.config/npc/kimi.env <<'EOF'
export ANTHROPIC_BASE_URL=https://api.moonshot.cn/anthropic
export ANTHROPIC_AUTH_TOKEN=sk-你的密钥
EOF
chmod 600 ~/.config/npc/kimi.env
```

`BASE_URL` 填厂商的 **Anthropic 兼容端点**（以各厂商官方文档为准；kimi 为 `https://api.moonshot.cn/anthropic`，deepseek 为 `https://api.deepseek.com/anthropic`）。支持 `export K=V` 与裸 `K=V` 两种写法，`#` 注释行会被忽略。

**第 2 步：在全局 `~/.config/npc/config.toml` 注册 provider**：

```toml
[providers.kimi]
runner = "claude-cli"                  # claude-cli（默认，可省略）| codex-cli
env_file = "~/.config/npc/kimi.env"
model = "kimi-k3"

[providers.deepseek]
env_file = "~/.config/npc/deepseek.env"
model = "deepseek-chat"

[providers.gpt-codex]
runner = "codex-cli"                   # 走 codex exec，无需 env_file（用 codex 自身登录态）
model = "gpt-5.4-codex"
```

**第 3 步：在目标工程写 `.npc/config.toml`，只做路由**（可入 git，无凭据）：

```toml
[coder]
backend = "kimi"          # 本工程 coder 默认走 kimi

[coder.phase]             # 可选：按阶段细分
implement = "kimi"
fix = "deepseek"
```

review 不用配——恒走 premium 引擎（codex / claude），这是刻意设计：第三方廉价层只许执行，不许给自己盖章（`npc verify routing` 会强制拦截 review 路由到任何带 env_file 的 provider）。

**第 4 步：验证**：

```bash
npc doctor | jq '.checks[] | select(.name=="providers")'   # 期望 status=="ok"，detail 列出在用 provider
npc verify routing                                          # 期望 {"ok":true,...}，exit 0
```

临时切换某一次执行的后端：`npc implement run --seq 1 --backend deepseek`（`--backend` 接受任意已注册 provider 名）。

---

## 隔离发布配置（`[integrate]` / `[verify].test_timeout`，v1.8.2，可选）

锁文件、生成代码等由源文件派生、多个 change 普遍会改动的文件，声明后不参与已审查补丁的一致性比对；仅这些文件冲突，或本 change 与目标分支都改动了它们时，发布流程在 change worktree 内取目标分支版本并执行重新生成命令。重新生成改动了非派生文件时中止合并，返回 `needs-resolution`（`reason=regenerate-touched-sources`）。

```toml
[integrate]
derived = ["uv.lock", "apps/web/src/api/generated/**"]   # git glob pathspec
regenerate = ["uv lock", "npm run gen:api"]             # 按序执行，shlex 切分，shell=False

[verify]
test_timeout = 1800   # 秒；超时返回码 124
```

`test_timeout` 同时作用于 `npc verify tests`、`npc integrate` 与隔离发布的测试。POSIX 平台上测试命令在独立进程组运行，结束或超时后整组回收；其它平台仅终止直接子进程。

`derived` 与 `regenerate` 必须同时声明；派生文件的正确性由组合树测试验证，不进入 review 范围。只包含派生文件改动的 change 不启用排除，其补丁仍按全量参与比对。

发布失败时 `needs-resolution` 回执的 `reason`：

| reason | 含义 |
|---|---|
| `merge-conflict` | 存在非派生文件冲突（或未声明 `[integrate]`），`conflicts` 列出冲突文件 |
| `merge-failed` | 合并或冲突处理的 git 操作失败，`detail` 给出输出 |
| `regenerate-failed` | 重新生成命令非零退出，`command` / `detail` 给出命令与输出 |
| `regenerate-touched-sources` | 重新生成改动了非派生文件，`files` 列出这些文件 |
| `regenerate-incomplete` | 冲突或双方都改动的派生文件未被重新生成改写，`files` 列出这些文件。重新生成结果恰好与目标版本（或文本合并结果）一致时同样返回该原因，此时由 agent 核对后提交；该判定按保守方向处理，避免本 change 对派生文件的改动被静默丢弃 |
| `hook-modified-worktree` | 合并提交已生成，但提交 hook 改写的文件未提交，`files` 列出这些文件 |
| `merge-would-overwrite-ignored` | 目标分支新增的受跟踪文件与 change worktree 中被忽略的本地文件同路径，合并会覆盖本地内容；未执行合并，`files` 列出这些路径 |

合并中止后若 worktree 未恢复干净，回执附带 `abort_incomplete`。

## 宿主配置（`[host]`，v1.7）

npc 默认自动探测宿主：`CLAUDECODE` env 存在 → `claude`（完整能力），否则 `generic`（session 识别退化为 by-cwd hook、`--auto` 不写授权文件）。需要显式指定或为非 Claude 宿主补 session 目录时：

```toml
[host]
name = "kimi"                              # claude | generic | 任意自定义名
session_dir = ".kimi/sessions/{proj_key}"  # 可选：相对 home 的 session 目录模板
```

---

## 单任务交接与跨机器同步配置（`[brief]`，v1.10，可选）

`npc brief`（`pack` / `record` / `inspect`）不依赖 `openspec` 或 `npc init`，默认纯本地运行（`sync_mode = "none"`，写入 `~/task_log/<proj_key>/briefs/<task_id>/`，不调用 `git`）。如果需要跨会话或跨机器共用一个独立的 Git 任务仓库，可以在配置里加上 `[brief]` 段：

```toml
[brief]
repo_path = "/path/to/tasks-repo"                   # 可选；省略则保存在本地 task_log/<proj_key>/briefs
host = "node-a"                                     # 可选；省略则取归一化后的短主机名
layout = "{host}/{yyyy_mm}/{yyyy_mm_dd}/{task_id}"  # 可选；仓内默认目录结构，本地默认 "{task_id}"
sync_mode = "none"                                  # none（默认）| rebase-push | branch-mr
remote = "origin"                                   # 可选；默认 origin
branch = "main"                                     # 可选；默认 main
mesh_file = "/path/to/mesh.json"                    # 可选；只在传了 --to 时用于判断跨机器任务
timezone = "local"                                  # 可选；local（默认）| UTC | IANA 时区（如 Asia/Shanghai）
```

| 字段 | 说明 |
|---|---|
| `repo_path` | 独立任务 Git 仓库的本地路径；省略则只写本机 `task_log` |
| `host` | 按机器名分目录时使用的短名称，会自动归一化为 `[a-z0-9._-]` |
| `layout` | 相对路径模板，禁止 `..` 和绝对路径；可用占位符：`host`、`yyyy`、`mm`、`yyyy_mm`、`yyyy_mm_dd`、`proj_key`、`task_id`（必须包含 `{task_id}`） |
| `sync_mode` | `none`：纯本地文件，不调用 git；`rebase-push`：读写前先 `fetch + pull --rebase --autostash`，写完只用 `commit --only` 提交当前任务目录并推送，标记完成并发布 `DONE` 前会检查远端分支是否已被别人更新；`branch-mr`：推独立分支 `task/<host>/<task_id>` 并生成 GitHub PR / GitLab MR 创建链接，结束后切回原分支 |
| `remote` / `branch` | 同步目标远端和分支名（禁止以 `-` 开头） |
| `mesh_file` | 可选的机器列表 JSON；只在同时传 `--to` 时用于判断目标是不是另一台机器 |
| `timezone` | 统一 `task_id`、日期目录以及 `created_at`/`recorded_at`/`DONE` 的时区，支持 `local`、`UTC` 或合法 IANA 时区名，避免不同时区的机器把任务放进不同日期目录 |

**覆盖优先级**：`CLI 参数 > NPC_BRIEF_* 环境变量 > config.toml > 内置默认`。环境变量包括：`NPC_BRIEF_REPO`、`NPC_BRIEF_HOST`、`NPC_BRIEF_LAYOUT`、`NPC_BRIEF_SYNC_MODE`、`NPC_BRIEF_REMOTE`、`NPC_BRIEF_BRANCH`、`NPC_BRIEF_MESH_FILE`、`NPC_BRIEF_TIMEZONE`（全局配置目录受 `NPC_CONFIG_HOME` 控制）。完整子命令参数与退出码说明见 [cli.md](cli.md) 末尾的 `npc brief` 章节。

---

## 经验层配置（`[experience]`，v1.8，可选）

把已归档且 review 通过的 change 轨迹提交到本机 OpenViking 抽取为可复用规则，并在下一个 change 的 implement / fix prompt 注入最相关的几条。**默认关闭**；启用前先按 [experience.md](experience.md) 安装并运行 OpenViking。这是旁路增强：server 不可用只会让 prompt 少一段，任何 phase 都不会因它失败。

```toml
[experience]
enabled = true
extraction_model_declared = "gpt-5.4"   # 与 OpenViking ov.conf 的 vlm.model 一致，doctor 用于比对
# 以下均有默认值，通常不需要写
# env_file = "~/.openviking/npc-client.env"   # 用户 key 所在 env 文件（OPENVIKING_BASE_URL / OPENVIKING_API_KEY ...）
# root_env_file = "~/.openviking/root.env"    # root key（仅 doctor 查 agent_evolution 开关）
# timeout_recall_ms = 3000                    # 召回超时；超时即无注入
# timeout_commit_ms = 5000                    # 提交超时
# inject_max_tokens_implement = 800           # implement prompt 注入预算
# inject_max_tokens_fix = 600                 # fix prompt 注入预算
# score_threshold = 0.35                      # 召回相关度阈值
# quota_experiences = 3                       # 最多召回条数
# write_gate = "verified"                     # verified：archived ∧ review blocking==0 ∧ 非 force-archive ∧ 未污染；any：仅 archived
```

| 字段 | 说明 |
|---|---|
| `enabled` | 总开关。关闭时 prompt 与 1.7 逐字节一致，不发任何网络请求 |
| `env_file` / `root_env_file` | `KEY=VALUE` 行的凭据文件，`chmod 600`，不入 git。用户 key 走数据 API；root key 只能访问管理面 |
| `write_gate` | 哪些 change 的轨迹有资格成为经验。`verified` 是不变量 1 的要求：只回收独立 review 通过的轨迹 |
| `inject_max_tokens_*` | 注入预算。服务端按预算分档，npc 对非全文档按 uri 读全文后本地按相关度整条裁剪；800 约容纳 2 条完整规则 |
| `extraction_model_declared` | 人工声明抽取模型档位（抽取属"分析"，不应低于 coder），声明缺失或尚未验证服务端实际模型和 coder 档位关系时，`npc experience doctor` 继续 warn |

验证与观测：`npc experience doctor`（连通性 / agent_evolution / 经验计数）、`npc experience status`（各 change 的提交与注入情况）、`npc experience recall --phase implement --seq N`（预览某 change 会注入什么）。

---

## 常见报错对照

| 现象 | 原因 | 处理 |
|---|---|---|
| 加载配置报 `未知 coder backend：'kimi'` (exit 2) | 路由引用了没注册的 provider | 检查全局 config.toml 的 `[providers.kimi]` 是否存在、拼写是否一致 |
| `env_file 缺失`（exit 4）| 第 1 步的 env 文件路径不对或没建 | `npc doctor` 的 providers 检查会给出期望路径 |
| `env_file 读取失败...权限`（exit 3）| 文件权限过紧且属主不对 | 确认文件属主为当前用户且 `chmod 600` |
| coder 跑完但走的还是 Claude 订阅 | env 文件里 `ANTHROPIC_BASE_URL` 拼错 / 未生效 | 检查 env 文件 key 名；provider 路由只在显式配置后启用 |
