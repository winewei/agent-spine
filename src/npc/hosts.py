"""宿主（host agent CLI）抽象。

npc 总是被某个 agent CLI（宿主）在其 shell 工具里调用。v1.7 起 npc 不再假设宿主
是 Claude Code：宿主差异收敛到本模块，其余模块只消费 :class:`ResolvedHost`。

宿主差异只有三件事：

1. **session 目录**：宿主是否有 per-project transcript 目录可供 mtime 启发识别
   session（Claude Code：``~/.claude/projects/<PROJ_KEY>/*.jsonl``）。没有的宿主
   session 识别退化为 by-cwd hook 索引（宿主中立，任何 CLI 的 SessionStart hook
   均可写 ``~/task_log/.session-cache/by-cwd/``）。
2. **auto 授权写入**：``npc init --auto`` 是否会写宿主的项目级权限配置
   （Claude Code：``<repo>/.claude/settings.json``）。其他宿主跳过（各 CLI 权限
   模型不同，由用户按宿主文档自行放行）。
3. **项目上下文文件**：与宿主无关，统一为 ``CLAUDE.md`` → ``AGENTS.md`` fallback
   （见 focus.load_project_context），不进本抽象。

内置宿主：

- ``claude``：Claude Code（session 目录 + settings 授权 + sub-agent 转录布局）。
  session 目录随 ``CLAUDE_CONFIG_DIR`` 迁移（未设则 ``~/.claude``）。
- ``codex``：Codex CLI（无 per-project session 目录；sub-agent 转录布局为
  ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl``，首行 session_meta 标 parent）
- ``generic``：任意其他 CLI（kimi / qwen / …）；无 session 目录扫描、
  无授权写入。可用 ``[host].session_dir`` 补一个 session 目录模板升级识别能力。

第四件宿主差异（1.9+）：**sub-agent 转录布局**（``subagent_layout``）。宿主 spawn
的 sub-agent 每次模型回合都会 append 自己的转录文件，文件 mtime 即真实心跳，
``npc watch`` 据此派生 implementer 存活状态，不要求 sub-agent 显式上报。npc 只读
首行元数据、mtime 与末行时间戳，不依赖转录正文格式。

选择顺序：``[host].name`` 显式配置 > env 探测（``CLAUDECODE=1`` → claude）>
``generic``。探测放在 env 而非二进制，因为 npc 跑在宿主的子 shell 里，宿主二进制
是否在 PATH 与"当前谁在调用我"无关。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


HOST_T3 = "t3"
HOST_ORCA = "orca"
HOST_CLAUDE = "claude"
HOST_CODEX = "codex"
HOST_PI = "pi"
HOST_CURSOR = "cursor"
HOST_ANTIGRAVITY = "antigravity"
HOST_OPENCODE = "opencode"
HOST_GENERIC = "generic"

# 按优先级自动识别宿主：t3 必须排在最前，避免被底层 provider 环境变量抢占
ENV_DETECTION_ORDER: tuple[tuple[str, tuple[str, ...]], ...] = (
    (HOST_T3, ("T3_ACP_MCP_ENDPOINT", "T3_ACP_MCP_NODE", "T3_ACP_MCP_CALL")),
    (HOST_ORCA, ("ORCA_SESSION_ID", "ORCA_WORKSPACE", "ORCA_AGENT", "ORCA_MCP_URL")),
    (HOST_CLAUDE, ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")),
    (HOST_CODEX, ("CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_MANAGED_BY_NPM", "CODEX_CI")),
    (HOST_PI, ("PI_CODING_AGENT_DIR", "PI_AGENT", "PI_SESSION_ID")),
    (HOST_CURSOR, ("CURSOR_AGENT", "CURSOR_TRACE_ID")),
    (HOST_ANTIGRAVITY, ("ANTIGRAVITY_AGENT", "GEMINI_CLI")),
    (HOST_OPENCODE, ("OPENCODE", "OPENCODE_DIR")),
)

# Claude Code 配置目录重定向（session 目录随之迁移）
_CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"

CLAUDE_SESSION_DIR_TEMPLATE = ".claude/projects/{proj_key}"
CODEX_SESSIONS_DIR = ".codex/sessions"

# sub-agent 转录布局标识（subagents.py 按此分派扫描器）
LAYOUT_CLAUDE = "claude"
LAYOUT_CODEX = "codex"


@dataclass(frozen=True)
class ResolvedHost:
    """一次运行解析出的宿主能力面。

    - ``session_dir_template``：相对 home 的目录模板，``{proj_key}`` 占位；
      None = 该宿主无 per-project session 目录（mtime 启发不可用）。
    - ``settings_grant``：``npc init --auto`` 是否写宿主项目级权限配置。
    - ``source``：``config`` / ``env`` / ``default``，标注宿主是怎么定下来的。
    """

    name: str
    session_dir_template: str | None = None
    settings_grant: bool = False
    source: str = "default"
    subagent_layout: str | None = None

    def session_dir(self, home: Path, proj_key: str) -> Path | None:
        """该宿主的 session 目录（绝对路径）；宿主无此能力返回 None。

        模板为绝对路径时（``CLAUDE_CONFIG_DIR`` 重定向）``home /`` 拼接自动让位。
        """
        if not self.session_dir_template:
            return None
        return home / self.session_dir_template.format(proj_key=proj_key)

    def subagent_root(self, home: Path, proj_key: str) -> Path | None:
        """sub-agent 转录扫描根目录；宿主无转录布局返回 None。"""
        if self.subagent_layout == LAYOUT_CLAUDE:
            return self.session_dir(home, proj_key)
        if self.subagent_layout == LAYOUT_CODEX:
            return home / CODEX_SESSIONS_DIR
        return None


def _claude_session_template(env: dict[str, str]) -> str:
    config_dir = env.get(_CLAUDE_CONFIG_DIR_ENV)
    if config_dir:
        return str(Path(config_dir).expanduser() / "projects" / "{proj_key}")
    return CLAUDE_SESSION_DIR_TEMPLATE


def _builtin(
    name: str,
    source: str,
    session_dir_override: str | None,
    env: dict[str, str] | None = None,
) -> ResolvedHost:
    e = env or {}
    if name == HOST_CLAUDE:
        return ResolvedHost(
            name=HOST_CLAUDE,
            session_dir_template=session_dir_override or _claude_session_template(e),
            settings_grant=True,
            source=source,
            subagent_layout=LAYOUT_CLAUDE,
        )
    if name == HOST_CODEX:
        return ResolvedHost(
            name=HOST_CODEX,
            session_dir_template=session_dir_override,
            settings_grant=False,
            source=source,
            subagent_layout=LAYOUT_CODEX,
        )
    # generic 或任意自定义名：能力面一致（session 目录仅在显式配置时可用）
    return ResolvedHost(
        name=name,
        session_dir_template=session_dir_override,
        settings_grant=False,
        source=source,
    )


def resolve_host(
    name: str | None = None,
    session_dir: str | None = None,
    *,
    env: dict[str, str] | None = None,
) -> ResolvedHost:
    """解析当前宿主。

    - ``name`` / ``session_dir``：来自 ``[host]`` 配置（None = 未配置）。
    - ``env``：注入点，默认 ``os.environ``。

    ``name`` 不做枚举校验：未知名字按 generic 能力面处理（宿主生态随时冒新 CLI，
    npc 不做守门员），但 ``session_dir`` 配置了就生效。
    """
    e = env if env is not None else dict(os.environ)
    if name:
        return _builtin(name, "config", session_dir, e)
    for host_name, markers in ENV_DETECTION_ORDER:
        if any((e.get(marker) or "").strip() for marker in markers):
            return _builtin(host_name, "env", session_dir, e)
    return _builtin(HOST_GENERIC, "default", session_dir, e)


def dispatch_hint_for_host(host_name: str, role: str = "implement") -> str:
    """按宿主类型和任务角色返回简洁的子代理启动方式提示（纯函数）。"""
    key = (host_name or "").strip().lower()
    is_review = (role or "").strip().lower() == "review"
    if key == HOST_T3:
        if is_review:
            return (
                '调用 delegate_task(isolation="worktree", role="review", '
                "target=<不同模型系列的审查模型>, task=<spawn_message>)，"
                "不要省略 target，也不要让同一模型自审。"
            )
        return (
            '调用 delegate_task(isolation="worktree", target=<低成本执行模型>, '
            "task=<spawn_message>)，不要省略 target；独立审查时改换不同模型系列。"
        )
    if key == HOST_ORCA:
        return (
            "调用 Orca 原生子任务或 worktree 任务接口，"
            "把 spawn_message 作为子任务初始指令传入（隔离工作区与模型由 Orca 管理）。"
        )
    if key == HOST_CLAUDE:
        if is_review:
            return (
                '调用 Agent(isolation="worktree", prompt=<spawn_message>)，'
                "审查任务保持只读并省略 model 参数以保留完整上下文。"
            )
        return (
            '调用 Agent(isolation="worktree", prompt=<spawn_message>)，'
            "省略 model 参数以保留完整上下文。"
        )
    if key == HOST_CODEX:
        return (
            "调用 spawn_agent 并传入 spawn_message 等待完成，"
            "或在独立 git worktree 中启动后台 CLI 子进程读取 BRIEF.md。"
        )
    if key == HOST_PI:
        return (
            "若已加载 Pi subagent 扩展则传入 spawn_message；"
            "否则在独立 git worktree 中用后台 CLI 子进程读取 BRIEF.md 执行。"
        )
    if key == HOST_CURSOR:
        return (
            "调用 Cursor 子代理任务工具传入 spawn_message；"
            "若无该工具，则在独立 git worktree 中用 CLI 子进程读取 BRIEF.md 执行。"
        )
    if key == HOST_ANTIGRAVITY:
        return "调用 invoke_subagent，把 spawn_message 填入 Prompt 参数。"
    if key == HOST_OPENCODE:
        return "调用 OpenCode subagent 或 task 工具传入 spawn_message。"
    return (
        "把 spawn_message 交给当前宿主工具的子代理能力，"
        "或直接在独立 git worktree 中用无界面 CLI 读取 BRIEF.md 执行。"
    )


def resolve_host_from_config(cfg, *, env: dict[str, str] | None = None) -> ResolvedHost:
    """从 :class:`npc.config.Config` 解析宿主（薄封装，供 init/doctor 复用）。"""
    return resolve_host(cfg.host.name, cfg.host.session_dir, env=env)
