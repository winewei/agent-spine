---
name: spine-goal
description: 面向日常多步骤开发、排障、数据迁移与分析的轻量目标工作流。用 npc goal 维护项目目标与依赖图，用 npc brief 把任务书放到代码仓外并按文件路径交给子代理，子代理跑完真实校验后把结果与现场新事实写回项目记录。
---

# spine-goal：轻量目标驱动工作流

适用于绝大多数跨步骤的日常开发、排障、数据检查与方案实施任务，不依赖 `openspec`，也不启动后台守护进程。

## 一、什么时候启用

| 任务类型 | 做法 |
|---|---|
| 2 分钟内能答完的简单问答、单文件小修改 | 直接回答或直接完成，不必创建目标图 |
| 超过 2 步、需要「写代码 + 独立审查」、或原因尚不明确的动态任务 | 启用下面的四步 `npc goal` + `npc brief` 循环 |

## 二、四步标准循环

### 1. 读取或初始化项目目标

已有项目先看当前状态：

```bash
npc goal status --project <proj>
```

根据 `next_action` 决定下一步：
- `hold`：人工叫停中，立即停手等待人类处理，不要继续派发新任务。
- `decide`：有待处理的偏离提醒，先看 `unconsumed_signals`，再决定用 `npc goal decide` 采纳调整或驳回。
- `advance`：从 `ready` 列表中选可执行节点进入第 2 步。
- `completed`：全部节点已完成或作废，汇总结果交给用户。

新项目初始化：

```bash
npc goal init --project <proj> --intent "<真实目标>" \
  --redline "<硬约束>" \
  --assumption "A1:<假设内容>|<停步条件>" \
  --dag-json '[{"id":"explore-1","kind":"explore","title":"排查现状"}]'
```

### 2. 打包任务文件并按文件路径派子代理

```bash
npc brief pack --project <proj> --node <node_id> --slug <slug> \
  --role implement --summary "<一句话任务>" \
  --body-file <任务详情文件> --verify "pytest -q"
```

- `--verify` 不经 shell 解析，直接执行单条命令；如需串联多条命令，请改用 `sh -c '...'`。
- 命令会读取最新目标（遇到 `hard_hold` 会直接拒绝），把目标、硬红线、前提假设与停步条件写入代码仓外的 `BRIEF.md` 顶部。
- 未显式传 `--sync` 或 `--sync-mode` 时默认本地写入，不触发远端 Git 推送。
- `--role implement` 按需附加历史经验文件；`--role review` 自动跳过历史经验，保证写代码和代码审查分开。
- 返回 JSON 中直接取 `spawn_message`（短指令与绝对路径），按 `detected_host` 和 `dispatch_hint` 启动子代理，不要把长任务正文贴进参数里。

### 3. 子代理按路径阅读并校验回写

子代理读取 `BRIEF.md` 顶部目标与停步条件后动手执行：

- 发现现场事实推翻前提假设时，立刻停手并运行：
  ```bash
  npc brief record --brief <brief_path> --status BLOCKED \
    --fact "<客观事实>" --summary "<停步原因>"
  ```
  远程节点会标为 `blocked`，并自动写入一条 `drift_check` 偏离提醒。

- 正常完成后必须跑真实校验并回写：
  ```bash
  npc brief record --brief <brief_path> --status DONE \
    --summary "<简明结论>" --fact "<新发现的关键事实>"
  ```
  校验命令未通过时不会标记完成；远程服务暂不可达时保留本地成功结果并在输出里附带 `goal_sync_warning`。

### 4. 主会话校准下一跳

每个子代理完成后，主会话运行 `npc goal status --project <proj>`：
- 若返回 `goal_stale: true`，说明执行期间目标已升版，先复核结果是否仍适用。
- 若返回 `next_action: decide`，根据新事实调用 `npc goal decide --project <proj> --signal-id <id> --accept --dag-patch '{"invalidate":["旧节点"],"add_nodes":[{"id":"新节点","kind":"execute","title":"..."}]}'` 动态调整后续节点，或 `--dismiss --reason "<原因>"`。
- 确认无偏离后继续派发下一个 `ready` 节点。

## 三、不同宿主的子代理启动对照

| 宿主 (`detected_host`) | 子代理启动方式 |
|---|---|
| `t3` | 调用 `delegate_task(isolation="worktree", target=<模型>, task=<spawn_message>)`，不要省略 `target` |
| `claude` | 调用 `Agent(isolation="worktree", prompt=<spawn_message>)`，省略 `model` 保留完整上下文 |
| `codex` | 调用 `spawn_agent` 传入 `spawn_message`，或在独立 `git worktree` 中启动 CLI 子进程 |
| `orca` | 调用 Orca 原生子任务 / worktree 任务接口，传入 `spawn_message` |
| `pi` | 已加载 subagent 扩展时传入 `spawn_message`，否则在独立 `git worktree` 中用 CLI 子进程执行 |
| `cursor` | 调用 Cursor 子代理任务工具传入 `spawn_message`，或退回 CLI 子进程 |
| `antigravity` | 调用 `invoke_subagent`，把 `spawn_message` 填入 `Prompt` |
| `opencode` | 调用 OpenCode `subagent` / `task` 工具传入 `spawn_message` |
| `generic` | 使用当前宿主子代理工具，或在独立 `git worktree` 中用 CLI 读取 `BRIEF.md` 执行 |

## 四、常驻规则片段

如需把精简约定写入全局 `AGENTS.md` 或 `CLAUDE.md`，执行：

```bash
npc playbook show spine-goal --section rules
```

## 五、一键安装到当前机器已装宿主

```bash
npc playbook install spine-goal --host auto
```
