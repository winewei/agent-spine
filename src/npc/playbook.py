"""Playbook 分发：宿主中立的 harness 工作流文档，随 npc 包发行。

v1.7 起本仓库不再以 Claude Code plugin 形态发布。原 plugin 的 commands / skills /
agents 内容以宿主中立措辞收编到包资源 ``src/npc/playbooks/``，npc 成为唯一分发
物：任何 agent CLI 宿主通过 ``npc playbook`` 取用：

- ``npc playbook list``：枚举全部 playbook（JSON）
- ``npc playbook show <name> [--section S]``：**raw markdown 到 stdout**（唯一的非
  JSON stdout 例外，方便任意宿主把 playbook 直接拉进 context）

按需分节（1.9.1）：``<file 去后缀>/<section>.md`` 下的文件是低频分支（恢复、
发布回执、monitor 事件……）。它们不安装进宿主、不常驻 context，由常驻正文在
触发条件出现时用 ``--section`` 取用，内容始终与已安装的 npc 版本一致。
- ``npc playbook install --host claude|codex | --dest DIR``：安装到宿主的
  命令/技能目录（写盘副作用；结果 JSON 列出写入路径）

安装目标（--host 预置）：

- ``claude``：command → ``~/.claude/commands/``，skill →
  ``~/.claude/skills/<name>/SKILL.md``，agent → ``~/.claude/agents/``
- ``codex``：spine-run → ``~/.codex/skills/spine-run/SKILL.md``，其它旧入口保留
  ``~/.codex/prompts/``；agent 跳过并记入 skipped
- ``--dest DIR``：全部平铺为 ``DIR/<name>.md``（任意其它宿主按各自机制挂载）
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from . import _io


SUPPORTED_INSTALL_HOSTS = (
    "claude",
    "codex",
    "agents",
    "gemini",
    "t3",
    "antigravity",
    "cursor",
    "pi",
    "opencode",
    "orca",
    "auto",
)

# 宿主别名归一化（均安装到同一共享目录）
_HOST_ALIASES: dict[str, str] = {
    "t3": "gemini",
    "antigravity": "gemini",
}

# --host auto 探测已安装宿主时检查的配置根目录（不新建未安装宿主的目录）
_AUTO_HOST_ROOTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("claude", (".claude",)),
    ("codex", (".codex",)),
    ("gemini", (".gemini", "config")),
    ("cursor", (".cursor",)),
    ("pi", (".pi",)),
    ("opencode", (".config", "opencode")),
    ("orca", (".orca",)),
)

# kind：command（显式触发的工作流）| skill（可自动触发）| agent（coder 执行体定义）
_KINDS = ("command", "skill", "agent")


@dataclass(frozen=True)
class Playbook:
    name: str
    kind: str
    file: str  # 包资源内相对路径
    summary: str


PLAYBOOKS: tuple[Playbook, ...] = (
    Playbook(
        name="spine-goal",
        kind="skill",
        file="spine-goal.md",
        summary="面向日常多步骤开发、排障与分析的轻量目标工作流（npc goal + npc brief）",
    ),
    Playbook(
        name="spine-run",
        kind="command",
        file="spine-run.md",
        summary="自主 harness：worktree 并行 implement/review/fix → 验证发布到启动分支；全角色进展 monitor",
    ),
    Playbook(
        name="spine-analyze",
        kind="command",
        file="spine-analyze.md",
        summary="读跨 run telemetry 指标，产出 harness 自迭代优化建议（只读）",
    ),
    Playbook(
        name="new-plan-changes-v2",
        kind="command",
        file="new-plan-changes-v2.md",
        summary="串行批量推进 OpenSpec active changes（DAG 排序 + npc 底座）",
    ),
    Playbook(
        name="new-plan-changes-v3",
        kind="skill",
        file="new-plan-changes-v3.md",
        summary="波次并行推进 OpenSpec changes（worktree 隔离 + cherry-pick 整合）",
    ),
    Playbook(
        name="new-plan-changes-v4",
        kind="skill",
        file="new-plan-changes-v4.md",
        summary="已并入 spine-run（兼容别名，内容为转向说明）",
    ),
    Playbook(
        name="spine-coder",
        kind="agent",
        file="agents/spine-coder.md",
        summary="coder 执行体定义（Claude Code subagent 格式；其它宿主作 persona prompt）",
    ),
)


class PlaybookError(Exception):
    """未知 playbook 名 / host 等用法错误。CLI 层转 emit_error exit 2。"""


def _root():
    return resources.files("npc").joinpath("playbooks")


def get(name: str) -> Playbook:
    for pb in PLAYBOOKS:
        if pb.name == name:
            return pb
    raise PlaybookError(
        f"未知 playbook：{name!r}（可选：{', '.join(p.name for p in PLAYBOOKS)}）"
    )


def read_text(pb: Playbook) -> str:
    return _root().joinpath(pb.file).read_text(encoding="utf-8")


def _section_dir(pb: Playbook):
    return _root().joinpath(pb.file.rsplit(".", 1)[0])


def sections(pb: Playbook) -> list[str]:
    """按需分节名（排序）；没有分节目录返回空列表。"""
    d = _section_dir(pb)
    if not d.is_dir():
        return []
    return sorted(f.name[:-3] for f in d.iterdir() if f.name.endswith(".md"))


def read_section(pb: Playbook, section: str) -> str:
    names = sections(pb)
    if section not in names:
        raise PlaybookError(
            f"{pb.name} 无分节 {section!r}（可选：{', '.join(names) or '无'}）"
        )
    return _section_dir(pb).joinpath(f"{section}.md").read_text(encoding="utf-8")


def list_playbooks() -> list[dict]:
    out = []
    for pb in PLAYBOOKS:
        text = read_text(pb)
        out.append(
            {
                "name": pb.name,
                "kind": pb.kind,
                "summary": pb.summary,
                "bytes": len(text.encode("utf-8")),
                "sections": {
                    s: len(read_section(pb, s).encode("utf-8")) for s in sections(pb)
                },
            }
        )
    return out


def _install_target(pb: Playbook, host: str | None, dest: Path | None, home: Path) -> Path | None:
    """单个 playbook 的安装目标路径；该宿主无对应机制返回 None（记 skipped）。"""
    if dest is not None:
        return dest / f"{pb.name}.md"
    norm_host = _HOST_ALIASES.get(host, host) if host else None
    if norm_host == "claude":
        if pb.kind == "command":
            return home / ".claude" / "commands" / f"{pb.name}.md"
        if pb.kind == "skill":
            return home / ".claude" / "skills" / pb.name / "SKILL.md"
        return home / ".claude" / "agents" / f"{pb.name}.md"
    if norm_host == "codex":
        if pb.kind == "agent":
            return None  # Codex CLI 无自定义 subagent 文件机制
        if pb.name in ("spine-run", "spine-goal"):
            return home / ".codex" / "skills" / pb.name / "SKILL.md"
        return home / ".codex" / "prompts" / f"{pb.name}.md"
    if norm_host == "agents":
        if pb.kind == "agent":
            return None
        return home / ".agents" / "skills" / pb.name / "SKILL.md"
    if norm_host == "gemini":
        if pb.kind == "agent":
            return None
        return home / ".gemini" / "config" / "skills" / pb.name / "SKILL.md"
    if norm_host == "cursor":
        if pb.kind == "agent":
            return None
        return home / ".cursor" / "skills" / pb.name / "SKILL.md"
    if norm_host == "pi":
        if pb.kind == "agent":
            return None
        return home / ".pi" / "agent" / "skills" / pb.name / "SKILL.md"
    if norm_host == "opencode":
        if pb.kind == "agent":
            return None
        return home / ".config" / "opencode" / "skills" / pb.name / "SKILL.md"
    if norm_host == "orca":
        if pb.kind == "agent":
            return None
        return home / ".orca" / "skills" / pb.name / "SKILL.md"
    raise PlaybookError(
        f"未知 install host：{host!r}（可选 {'/'.join(SUPPORTED_INSTALL_HOSTS)}，或改用 --dest DIR）"
    )


def _write_playbook_file(target: Path, content: str, *, written_real: set[Path] | None = None) -> tuple[bool, bool]:
    """安全写入 playbook 文件。返回 ``(replaced, reused_symlink)``。

    - 若 ``target``（或其上级目录）是指向同源物理文件的符号链接，且本次已写入该物理文件，
      则直接复用符号链接，不做自覆盖或破坏链接。
    - 若 ``target`` 本身是符号链接且尚未写入对应物理文件，则原子写入其解析后的真实路径，
      保留符号链接本身。
    """
    resolved = target.resolve()
    if written_real is not None and resolved in written_real:
        return True, True
    existed = target.exists() or target.is_symlink()
    write_path = resolved if target.is_symlink() else target
    write_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = write_path.with_suffix(write_path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, write_path)
    if written_real is not None:
        written_real.add(resolved)
    return existed, False


def _install_for_host(
    selected: list[Playbook],
    host: str,
    home: Path,
    *,
    written_real: set[Path] | None = None,
    include_host: bool = False,
) -> tuple[list[dict], list[dict]]:
    installed: list[dict] = []
    skipped: list[dict] = []
    for pb in selected:
        target = _install_target(pb, host, None, home)
        if target is None:
            item: dict = {"name": pb.name, "reason": f"host {host} 无 {pb.kind} 机制"}
            if include_host:
                item["host"] = host
            skipped.append(item)
            continue
        existed, reused_symlink = _write_playbook_file(
            target, read_text(pb), written_real=written_real
        )
        entry: dict = {
            "name": pb.name,
            "kind": pb.kind,
            "path": str(target),
            "replaced": existed,
        }
        if include_host:
            entry["host"] = host
        if reused_symlink:
            entry["reused_symlink"] = True
        installed.append(entry)
    return installed, skipped


def install(
    names: list[str] | None,
    *,
    host: str | None,
    dest: Path | None,
    home: Path | None = None,
) -> dict:
    """将 playbooks 安装到宿主目录。返回 ``{ok, host|dest, installed[], skipped[]}``。

    幂等：目标已存在则覆盖（内容以 npc 包内版本为准，升级 npc 后重跑 install 即同步）。
    ``host="auto"`` 时始终安装到 ``~/.agents/skills/``，并仅同步家目录下已存在的宿主配置目录。
    """
    if (host is None) == (dest is None):
        raise PlaybookError("--host 与 --dest 必须二选一")
    h = home or Path.home()
    selected = [get(n) for n in names] if names else [
        pb for pb in PLAYBOOKS if pb.name != "new-plan-changes-v4"
    ]

    installed: list[dict] = []
    skipped: list[dict] = []
    detected_hosts: list[str] = []

    if dest is not None:
        for pb in selected:
            target = _install_target(pb, None, dest, h)
            assert target is not None
            existed, _ = _write_playbook_file(target, read_text(pb))
            installed.append(
                {"name": pb.name, "kind": pb.kind, "path": str(target), "replaced": existed}
            )
    elif host == "auto":
        written_real: set[Path] = set()
        detected_hosts.append("agents")
        ins, skp = _install_for_host(
            selected, "agents", h, written_real=written_real, include_host=True
        )
        installed.extend(ins)
        skipped.extend(skp)
        for cand_host, parts in _AUTO_HOST_ROOTS:
            if not h.joinpath(*parts).is_dir():
                continue
            detected_hosts.append(cand_host)
            ins, skp = _install_for_host(
                selected, cand_host, h, written_real=written_real, include_host=True
            )
            installed.extend(ins)
            skipped.extend(skp)
    else:
        assert host is not None
        ins, skp = _install_for_host(selected, host, h)
        installed.extend(ins)
        skipped.extend(skp)

    result: dict = {"ok": True, "installed": installed, "skipped": skipped}
    if host:
        result["host"] = host
    if host == "auto":
        result["detected_hosts"] = detected_hosts
    if dest:
        result["dest"] = str(dest)
    return result


# ============================================================
# CLI handlers
# ============================================================


def cli_list(args: argparse.Namespace) -> None:
    _io.emit({"ok": True, "playbooks": list_playbooks()})


def cli_show(args: argparse.Namespace) -> None:
    section = getattr(args, "section", None)
    try:
        pb = get(args.name)
        text = read_section(pb, section) if section else read_text(pb)
    except PlaybookError as e:
        _io.emit_error("invalid_args", str(e), exit_code=2)
        return
    # 唯一的 raw stdout 例外：playbook 正文直接进宿主 context，不包 JSON
    import sys

    sys.stdout.write(text)


def cli_install(args: argparse.Namespace) -> None:
    raw_names = [
        *(getattr(args, "positional_names", None) or []),
        *(getattr(args, "names", None) or []),
    ]
    merged_names = list(dict.fromkeys(raw_names)) or None
    try:
        result = install(
            merged_names,
            host=args.host,
            dest=Path(args.dest).expanduser() if args.dest else None,
        )
    except PlaybookError as e:
        _io.emit_error("invalid_args", str(e), exit_code=2)
        return
    except OSError as e:
        _io.emit_error("env_error", f"playbook 安装写盘失败：{e}", exit_code=3)
        return
    _io.emit(result)
