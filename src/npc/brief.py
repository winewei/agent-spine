"""npc brief：完全可配置、无硬编码、无状态的轻量文件指针协议。

提供三个无状态子命令（不依赖 openspec / STATE_JSON / 守护进程 / 第三方库）：

- ``npc brief pack``：生成任务目录与指针信封（多形态 ``--path`` 零拷贝直传 + 按需落盘 ``BRIEF.md``）。
- ``npc brief record``：按需真实复跑 ``verify_cmd``、原子落盘 ``RESULT.json`` / ``DONE``、
  执行可选 Git 同步并自动计算 ``reply_chain`` 的 ``pop_last`` 回执。
- ``npc brief inspect``：默认输出单行 JSON 摘要；``--full`` 输出 ``RESULT.md`` 原文。

开源默认（未配置 ``[brief]``）下 ``sync_mode = "none"``，纯本地读写 ``~/task_log/<proj_key>/briefs/<task_id>/``，
零 git 调用、零外部依赖。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from . import _io, config as _config, paths as _paths


META_FILENAME = "meta.json"
BRIEF_FILENAME = "BRIEF.md"
RESULT_JSON_FILENAME = "RESULT.json"
RESULT_MD_FILENAME = "RESULT.md"
DONE_FILENAME = "DONE"
VERIFY_LOG_FILENAME = "verify.log"
SCHEMA_VERSION = 1

SUMMARY_WARN_CHARS = 250

SUPPORTED_ROLES = ("implement", "review", "triage")
SUPPORTED_STATUSES = ("DONE", "NEED_HUMAN", "BLOCKED", "FAILED")

ENV_REPO = "NPC_BRIEF_REPO"
ENV_HOST = "NPC_BRIEF_HOST"
ENV_LAYOUT = "NPC_BRIEF_LAYOUT"
ENV_SYNC_MODE = "NPC_BRIEF_SYNC_MODE"
ENV_REMOTE = "NPC_BRIEF_REMOTE"
ENV_BRANCH = "NPC_BRIEF_BRANCH"
ENV_MESH_FILE = "NPC_BRIEF_MESH_FILE"
ENV_TIMEZONE = "NPC_BRIEF_TIMEZONE"

_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HOST_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")
_SHA_SUFFIX_RE = re.compile(r"^(.+)@([0-9a-fA-F]{7,40})$")
_SCP_REMOTE_RE = re.compile(r"^(?:[^@]+@)?([^:/]+):(.+)$")


class BriefError(Exception):
    """可控业务/配置/同步错误，带稳定错误码与退出码。"""

    def __init__(self, code: str, message: str, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


@dataclass(frozen=True)
class EffectiveBriefConfig:
    """运行期合并后的 ``brief`` 生效配置（CLI > env > config.toml > 开源默认）。"""

    repo_path: Path | None
    host: str
    layout: str
    sync_mode: str
    remote: str
    branch: str
    mesh_file: Path | None
    timezone: str
    storage_root: Path
    storage_mode: str  # "repo" | "local"
    local_briefs_root: Path
    proj_root: Path
    proj_key: str
    loaded_config: _config.Config


# ============================================================
# 基础工具
# ============================================================


def _normalize_host(raw: str | None) -> str:
    """归一化短主机名：小写、去域名后缀、仅保留 ``[a-z0-9._-]``。"""
    candidate = (raw or "").strip() or socket.gethostname()
    short = candidate.split(".", 1)[0].lower()
    cleaned = _HOST_CLEAN_RE.sub("-", short).strip("._-")
    return cleaned or "host"


def _sanitize_token(raw: str | None, fallback: str = "local") -> str:
    text = (raw or "").strip().lower()
    if not text:
        return fallback
    cleaned = _HOST_CLEAN_RE.sub("-", text)
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip("._-")
    return cleaned or fallback


def _validate_slug(slug: str) -> str:
    if not slug or slug in (".", "..") or ".." in slug or not _SLUG_RE.match(slug):
        raise BriefError(
            "invalid_slug",
            f"--slug 非法：{slug!r}（需匹配 ^[A-Za-z0-9._-]{{1,64}}$ 且不得包含 '..' 或为 '.'）",
            exit_code=2,
        )
    return slug


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        Path(tmp_name).replace(path)
    except Exception:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_proj_root_no_git(start: Path | None = None) -> tuple[Path, str]:
    """纯文件系统向上查找 ``.git`` 标记（不派生任何 git 子进程）。"""
    cur = (start or Path.cwd()).resolve()
    root = cur
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            root = candidate
            break
    return root, _paths.proj_key_for(root)


def _env_opt(name: str) -> str | None:
    val = os.environ.get(name)
    if val is None:
        return None
    stripped = val.strip()
    return stripped or None


def _arg_opt(args: argparse.Namespace, name: str) -> str | None:
    val = getattr(args, name, None)
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _validate_git_repo_path(repo_path: Path | None, *, sync_mode: str | None = None) -> Path:
    if repo_path is None:
        label = f"sync_mode={sync_mode!r}" if sync_mode else "此操作"
        raise BriefError(
            "invalid_sync_config",
            f"{label} 需要配置 repo_path（--repo-path / {ENV_REPO} / [brief].repo_path）",
            exit_code=2,
        )
    if not repo_path.is_dir():
        raise BriefError(
            "invalid_sync_config",
            f"repo_path 不存在或不是目录：{repo_path}",
            exit_code=2,
        )
    chk = _run_git(repo_path, "rev-parse", "--is-inside-work-tree")
    if chk.returncode != 0 or chk.stdout.strip() != "true":
        raise BriefError(
            "invalid_sync_config",
            f"repo_path 不是有效的 git 工作树：{repo_path}",
            exit_code=2,
        )
    return repo_path


def _resolve_effective_config(args: argparse.Namespace) -> EffectiveBriefConfig:
    """按 CLI > env > config.toml > 开源默认 解析 ``brief`` 生效配置。"""
    proj_root, proj_key = _detect_proj_root_no_git(Path.cwd())

    config_override_raw = _arg_opt(args, "config")
    config_override = Path(config_override_raw).expanduser() if config_override_raw else None
    try:
        loaded = _config.load_config(proj_root, override_path=config_override)
    except _config.ConfigError as e:
        raise BriefError("invalid_config", str(e), exit_code=2) from e
    bcfg = loaded.brief

    def _pick(cli_attr: str, env_name: str, cfg_val: str | None) -> str | None:
        return _arg_opt(args, cli_attr) or _env_opt(env_name) or (cfg_val or None)

    repo_raw = _pick("repo_path", ENV_REPO, bcfg.repo_path)
    repo_path = Path(repo_raw).expanduser().resolve() if repo_raw else None

    host = _normalize_host(_pick("host", ENV_HOST, bcfg.host))

    layout_raw = _pick("layout", ENV_LAYOUT, bcfg.layout)
    if layout_raw is not None:
        try:
            layout = _config.validate_brief_layout(layout_raw, source="runtime")
        except _config.ConfigError as e:
            raise BriefError("invalid_config", str(e), exit_code=2) from e
    else:
        layout = (
            _config.DEFAULT_BRIEF_REPO_LAYOUT
            if repo_path is not None
            else _config.DEFAULT_BRIEF_LOCAL_LAYOUT
        )

    sync_mode = _pick("sync_mode", ENV_SYNC_MODE, bcfg.sync_mode) or "none"
    if sync_mode not in _config.SUPPORTED_BRIEF_SYNC_MODES:
        raise BriefError(
            "invalid_sync_config",
            f"不支持的 sync_mode：{sync_mode!r}"
            f"（合法值 = {'/'.join(_config.SUPPORTED_BRIEF_SYNC_MODES)}）",
            exit_code=2,
        )

    remote = _pick("remote", ENV_REMOTE, bcfg.remote) or "origin"
    branch = _pick("branch", ENV_BRANCH, bcfg.branch) or "main"
    if remote.startswith("-") or branch.startswith("-"):
        raise BriefError(
            "invalid_sync_config",
            f"remote/branch 不得以 '-' 开头：remote={remote!r}, branch={branch!r}",
            exit_code=2,
        )

    mesh_raw = _pick("mesh_file", ENV_MESH_FILE, bcfg.mesh_file)
    mesh_file = Path(mesh_raw).expanduser().resolve() if mesh_raw else None

    timezone_raw = _pick("timezone", ENV_TIMEZONE, bcfg.timezone) or _config.DEFAULT_BRIEF_TIMEZONE
    try:
        timezone = _config.validate_brief_timezone(timezone_raw, source="runtime")
    except _config.ConfigError as e:
        raise BriefError("invalid_config", str(e), exit_code=2) from e

    explicit_task_log = _arg_opt(args, "task_log_dir")
    if explicit_task_log:
        local_briefs_root = (Path(explicit_task_log).expanduser().resolve() / "briefs")
    else:
        local_briefs_root = (_paths.task_log_dir_for(proj_root) / "briefs").resolve()

    if repo_path is not None:
        storage_root = repo_path
        storage_mode = "repo"
    else:
        storage_root = local_briefs_root
        storage_mode = "local"

    force_sync = bool(getattr(args, "sync", False))
    if force_sync:
        if sync_mode == "none":
            raise BriefError(
                "conflicting_args",
                "--sync 不能与 sync_mode='none' 同时使用",
                exit_code=2,
            )
        if repo_path is None:
            raise BriefError(
                "invalid_sync_config",
                f"--sync 需要配置 repo_path（--repo-path / {ENV_REPO} / [brief].repo_path）",
                exit_code=2,
            )

    if sync_mode in ("rebase-push", "branch-mr"):
        _validate_git_repo_path(repo_path, sync_mode=sync_mode)
    elif sync_mode == "auto" and repo_path is not None:
        _validate_git_repo_path(repo_path, sync_mode=sync_mode)

    return EffectiveBriefConfig(
        repo_path=repo_path,
        host=host,
        layout=layout,
        sync_mode=sync_mode,
        remote=remote,
        branch=branch,
        mesh_file=mesh_file,
        timezone=timezone,
        storage_root=storage_root,
        storage_mode=storage_mode,
        local_briefs_root=local_briefs_root,
        proj_root=proj_root,
        proj_key=proj_key,
        loaded_config=loaded,
    )


# ============================================================
# Git 同步引擎
# ============================================================


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _git_err_detail(proc: subprocess.CompletedProcess[str]) -> str:
    return (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()


def _is_missing_remote_ref_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return (
        "couldn't find remote ref" in low
        or "no such ref was fetched" in low
        or "does not appear to be a git repository" not in low
        and "fatal: invalid refspec" in low
    )


def _remote_exists(repo: Path, remote: str) -> bool:
    return _run_git(repo, "remote", "get-url", remote).returncode == 0


def _remote_ref_exists(repo: Path, remote: str, branch: str) -> bool:
    proc = _run_git(repo, "ls-remote", "--exit-code", "--heads", remote, branch)
    return proc.returncode == 0


def _local_branch_exists(repo: Path, branch: str) -> bool:
    return _run_git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0


def _fetch_remote_branch(repo: Path, remote: str, branch: str) -> bool:
    """拉取远端分支并显式更新 tracking ref（兼容 ``--single-branch`` clone）；返回远端分支是否存在。"""
    refspec = f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
    proc = _run_git(repo, "fetch", remote, refspec)
    if proc.returncode == 0:
        return True
    if _remote_exists(repo, remote) and _is_missing_remote_ref_error(proc.stderr):
        return False
    raise BriefError(
        "git_sync_failed",
        f"git fetch {remote} {branch} 失败：{_git_err_detail(proc)}",
        exit_code=1,
    )


def _sync_hint(repo: Path, remote: str, branch: str) -> str:
    return f"git -C {repo} fetch {remote} {branch} && git -C {repo} pull --rebase --autostash {remote} {branch}"


def _ensure_on_target_branch(repo: Path, target_branch: str) -> None:
    """校验当前检出分支严格等于 ``target_branch``，防止旁支误 rebase/推主干。"""
    proc = _run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if proc.returncode == 0:
        cur = proc.stdout.strip()
    else:
        head_proc = _run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD")
        if head_proc.returncode == 0:
            cur = "HEAD"
        else:
            detail_proc = head_proc if (head_proc.stderr or head_proc.stdout) else proc
            raise BriefError(
                "git_sync_failed",
                f"无法读取当前检出分支：{_git_err_detail(detail_proc)}",
                exit_code=1,
            )
    if cur != target_branch:
        raise BriefError(
            "git_sync_failed",
            f"rebase-push 要求当前检出分支为 {target_branch!r}，实际为 {cur!r}",
            exit_code=1,
        )


def _is_rebase_in_progress(repo: Path) -> bool:
    for marker in ("rebase-merge", "rebase-apply"):
        p = _run_git(repo, "rev-parse", "--git-path", marker)
        if p.returncode == 0 and p.stdout.strip():
            mp = Path(p.stdout.strip())
            if not mp.is_absolute():
                mp = repo / mp
            if mp.exists():
                return True
    return False


def _abort_rebase_if_in_progress(repo: Path) -> None:
    if _is_rebase_in_progress(repo):
        _run_git(repo, "rebase", "--abort")


def _pre_sync_rebase_push(eff: EffectiveBriefConfig, *, force: bool = False) -> bool:
    """读写前强制同步：``fetch`` + ``pull --rebase --autostash``。返回远端分支是否存在。"""
    if eff.repo_path is None or (not force and eff.sync_mode != "rebase-push"):
        return False
    _ensure_on_target_branch(eff.repo_path, eff.branch)
    has_remote_branch = _fetch_remote_branch(eff.repo_path, eff.remote, eff.branch)
    if not has_remote_branch:
        return False
    pull_proc = _run_git(
        eff.repo_path, "pull", "--rebase", "--autostash", eff.remote, eff.branch
    )
    if pull_proc.returncode != 0:
        _abort_rebase_if_in_progress(eff.repo_path)
        raise BriefError(
            "git_sync_failed",
            f"git pull --rebase --autostash {eff.remote} {eff.branch} 失败：{_git_err_detail(pull_proc)}",
            exit_code=1,
        )
    return True


def _stage_and_commit_only(
    repo: Path, rel_task_dir: str, host: str, slug: str, phase: str
) -> None:
    add_proc = _run_git(repo, "add", "-A", "--", rel_task_dir)
    if add_proc.returncode != 0:
        raise BriefError(
            "git_sync_failed",
            f"git add -A -- {rel_task_dir} 失败：{_git_err_detail(add_proc)}",
            exit_code=1,
        )
    diff_proc = _run_git(repo, "diff", "--cached", "--quiet", "--", rel_task_dir)
    if diff_proc.returncode == 0:
        return
    if diff_proc.returncode != 1:
        raise BriefError(
            "git_sync_failed",
            f"git diff --cached 失败：{_git_err_detail(diff_proc)}",
            exit_code=1,
        )
    msg = f"task({host}): {slug} [{phase}]"
    commit_proc = _run_git(repo, "commit", "--only", "-m", msg, "--", rel_task_dir)
    if commit_proc.returncode != 0:
        raise BriefError(
            "git_sync_failed",
            f"git commit --only 失败：{_git_err_detail(commit_proc)}",
            exit_code=1,
        )


def _short_head(repo: Path) -> str:
    proc = _run_git(repo, "rev-parse", "--short", "HEAD")
    if proc.returncode != 0:
        raise BriefError(
            "git_sync_failed",
            f"git rev-parse --short HEAD 失败：{_git_err_detail(proc)}",
            exit_code=1,
        )
    return proc.stdout.strip()


def _post_write_rebase_push(
    eff: EffectiveBriefConfig,
    rel_task_dir: str,
    slug: str,
    phase: str,
    *,
    verified_base_sha: str | None = None,
    done_marker_path: Path | None = None,
) -> dict:
    assert eff.repo_path is not None
    repo = eff.repo_path
    _ensure_on_target_branch(repo, eff.branch)

    def _check_verified_base_unchanged(*, rollback_commit: bool) -> bool:
        has_remote = _fetch_remote_branch(repo, eff.remote, eff.branch)
        if not (has_remote and verified_base_sha):
            return has_remote
        rem_proc = _run_git(repo, "rev-parse", f"refs/remotes/{eff.remote}/{eff.branch}")
        rem_sha = rem_proc.stdout.strip() if rem_proc.returncode == 0 else ""
        if rem_sha:
            anc = _run_git(repo, "merge-base", "--is-ancestor", rem_sha, verified_base_sha)
            if anc.returncode != 0:
                if rollback_commit:
                    _run_git(repo, "reset", "--mixed", verified_base_sha)
                if done_marker_path is not None:
                    done_marker_path.unlink(missing_ok=True)
                raise BriefError(
                    "verify_base_changed",
                    f"校验后远端 {eff.remote}/{eff.branch} 已推进至未参与校验的提交 {rem_sha[:8]}（已校验 HEAD {verified_base_sha[:8]}），拒绝发布未复验的 DONE，请重新执行 record",
                    exit_code=1,
                )
        return has_remote

    if verified_base_sha:
        _check_verified_base_unchanged(rollback_commit=False)

    _stage_and_commit_only(repo, rel_task_dir, eff.host, slug, phase)

    push_refspec = f"refs/heads/{eff.branch}:refs/heads/{eff.branch}"

    last_err = ""
    for attempt in range(2):
        _ensure_on_target_branch(repo, eff.branch)
        has_remote_branch = _check_verified_base_unchanged(rollback_commit=True)
        if has_remote_branch:
            pull_proc = _run_git(
                repo, "pull", "--rebase", "--autostash", eff.remote, eff.branch
            )
            if pull_proc.returncode != 0:
                _abort_rebase_if_in_progress(repo)
                raise BriefError(
                    "git_sync_failed",
                    f"推送前 pull --rebase 失败：{_git_err_detail(pull_proc)}",
                    exit_code=1,
                )
        push_proc = _run_git(repo, "push", eff.remote, push_refspec)
        if push_proc.returncode == 0:
            sha = _short_head(repo)
            return {
                "synced": True,
                "sync_mode": eff.sync_mode,
                "sync_commit": sha,
                "sync_branch": eff.branch,
                "mr_url": None,
            }
        last_err = _git_err_detail(push_proc)
        if attempt == 0:
            continue

    raise BriefError(
        "git_sync_failed",
        f"git push {eff.remote} {push_refspec} 失败（已重试）：{last_err}",
        exit_code=1,
    )


def derive_mr_url(remote_url: str, task_branch: str) -> str | None:
    """从 Git remote URL 推导 GitHub PR / GitLab MR 创建链接；本地 bare 路径返回 ``None``。"""
    raw = (remote_url or "").strip()
    if not raw or raw.startswith(("file://", "/", "./", "../")):
        return None

    host = ""
    path = ""
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme in ("file", ""):
            return None
        host = (parsed.hostname or "").strip()
        path = parsed.path.strip("/")
    else:
        m = _SCP_REMOTE_RE.match(raw)
        if not m:
            return None
        host = m.group(1).strip()
        path = m.group(2).strip("/")

    if not host or not path:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    path = path.strip("/")
    if not path:
        return None

    if host.lower() == "github.com":
        quoted_branch = urllib.parse.quote(task_branch, safe="/")
        return f"https://github.com/{path}/pull/new/{quoted_branch}"

    encoded_branch = urllib.parse.quote(task_branch, safe="")
    return f"https://{host}/{path}/-/merge_requests/new?merge_request%5Bsource_branch%5D={encoded_branch}"


def _run_in_branch_mr(
    eff: EffectiveBriefConfig,
    *,
    task_branch: str,
    rel_task_dir: str,
    slug: str,
    phase: str,
    write_fn: Callable[[], None],
) -> dict:
    assert eff.repo_path is not None
    repo = eff.repo_path

    has_remote_base = _fetch_remote_branch(repo, eff.remote, eff.branch)
    has_remote_task = False
    if phase == "record":
        has_remote_task = _remote_ref_exists(repo, eff.remote, task_branch)
        if has_remote_task:
            _fetch_remote_branch(repo, eff.remote, task_branch)

    orig_branch_proc = _run_git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    orig_branch = orig_branch_proc.stdout.strip() if orig_branch_proc.returncode == 0 else ""
    orig_sha = ""
    if orig_branch in ("", "HEAD"):
        sha_proc = _run_git(repo, "rev-parse", "HEAD")
        if sha_proc.returncode == 0:
            orig_sha = sha_proc.stdout.strip()

    primary_exc: BaseException | None = None
    try:
        if phase == "pack":
            if has_remote_base:
                co = _run_git(
                    repo, "checkout", "-B", task_branch, f"{eff.remote}/{eff.branch}"
                )
            else:
                co = _run_git(repo, "checkout", "-B", task_branch)
        else:
            if has_remote_task and _local_branch_exists(repo, task_branch):
                local_ref = f"refs/heads/{task_branch}"
                remote_ref = f"refs/remotes/{eff.remote}/{task_branch}"
                local_behind = (
                    _run_git(repo, "merge-base", "--is-ancestor", local_ref, remote_ref).returncode == 0
                )
                if local_behind:
                    co = _run_git(
                        repo, "checkout", "-B", task_branch, f"{eff.remote}/{task_branch}"
                    )
                else:
                    local_ahead = (
                        _run_git(repo, "merge-base", "--is-ancestor", remote_ref, local_ref).returncode == 0
                    )
                    co = _run_git(repo, "checkout", task_branch)
                    if co.returncode == 0 and not local_ahead:
                        rebase_proc = _run_git(
                            repo, "pull", "--rebase", "--autostash", eff.remote, task_branch
                        )
                        if rebase_proc.returncode != 0:
                            _abort_rebase_if_in_progress(repo)
                            raise BriefError(
                                "git_sync_failed",
                                f"任务分支 {task_branch} 与远端分叉且 rebase 失败：{_git_err_detail(rebase_proc)}",
                                exit_code=1,
                            )
            elif has_remote_task:
                co = _run_git(
                    repo, "checkout", "-B", task_branch, f"{eff.remote}/{task_branch}"
                )
            elif _local_branch_exists(repo, task_branch):
                co = _run_git(repo, "checkout", task_branch)
            elif has_remote_base:
                co = _run_git(
                    repo, "checkout", "-B", task_branch, f"{eff.remote}/{eff.branch}"
                )
            else:
                co = _run_git(repo, "checkout", "-B", task_branch)

        if co.returncode != 0:
            raise BriefError(
                "git_sync_failed",
                f"切换任务分支 {task_branch} 失败：{_git_err_detail(co)}",
                exit_code=1,
            )

        write_fn()
        _stage_and_commit_only(repo, rel_task_dir, eff.host, slug, phase)

        push_proc = _run_git(repo, "push", "-u", eff.remote, task_branch)
        if push_proc.returncode != 0:
            raise BriefError(
                "git_sync_failed",
                f"git push -u {eff.remote} {task_branch} 失败：{_git_err_detail(push_proc)}",
                exit_code=1,
            )

        sha = _short_head(repo)
        url_proc = _run_git(repo, "remote", "get-url", eff.remote)
        remote_url = url_proc.stdout.strip() if url_proc.returncode == 0 else ""
        mr_url = derive_mr_url(remote_url, task_branch)
        return {
            "synced": True,
            "sync_mode": "branch-mr",
            "sync_commit": sha,
            "sync_branch": task_branch,
            "mr_url": mr_url,
        }
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        restore_err = ""
        if orig_branch and orig_branch != "HEAD":
            rest = _run_git(repo, "checkout", orig_branch)
            if rest.returncode != 0:
                restore_err = f"切回原分支 {orig_branch} 失败：{_git_err_detail(rest)}"
        elif orig_sha:
            rest = _run_git(repo, "checkout", "--detach", orig_sha)
            if rest.returncode != 0:
                restore_err = f"切回原提交 {orig_sha} 失败：{_git_err_detail(rest)}"
        if restore_err:
            if primary_exc is None:
                raise BriefError("git_sync_failed", restore_err, exit_code=1)
            if isinstance(primary_exc, BriefError):
                primary_exc.message = f"{primary_exc.message}；{restore_err}"
                primary_exc.args = (primary_exc.message,)
            else:
                primary_exc.add_note(restore_err)


# ============================================================
# 路径布局与解析
# ============================================================


def _build_task_id(
    slug: str,
    from_key: str | None,
    now: datetime,
    *,
    host_fallback: str = "local",
) -> str:
    ts = now.strftime("%Y%m%d-%H%M%S")
    fallback = _sanitize_token(host_fallback, fallback="local")
    from_part = _sanitize_token(from_key, fallback=fallback)
    rand4 = secrets.token_hex(2)
    return f"{ts}-{from_part}-{slug}-{rand4}"


def _compute_brief_pointer(
    eff: EffectiveBriefConfig,
    *,
    brief_dir: Path,
    rel_task_dir: str | None,
    brief_path: str | None,
    sync_commit: str | None,
) -> str:
    entry_name = BRIEF_FILENAME if brief_path else META_FILENAME
    if eff.storage_mode == "repo" and rel_task_dir:
        rel_file = f"{rel_task_dir.rstrip('/')}/{entry_name}"
        if sync_commit:
            return f"{rel_file}@{sync_commit}"
        return rel_file
    if brief_path:
        return str(Path(brief_path))
    return str(brief_dir / entry_name)


def _brief_has_missing_local_sha(brief_arg: str, eff: EffectiveBriefConfig) -> bool:
    if eff.repo_path is None:
        return False
    _, sha = _strip_brief_sha_suffix((brief_arg or "").strip())
    if not sha:
        return False
    chk = _run_git(eff.repo_path, "cat-file", "-e", f"{sha}^{{commit}}")
    return chk.returncode != 0


def _render_brief_dir(
    eff: EffectiveBriefConfig, task_id: str, now: datetime
) -> tuple[Path, str]:
    rel = eff.layout.format(
        host=eff.host,
        yyyy=now.strftime("%Y"),
        mm=now.strftime("%m"),
        yyyy_mm=now.strftime("%Y-%m"),
        yyyy_mm_dd=now.strftime("%Y-%m-%d"),
        proj_key=eff.proj_key,
        task_id=task_id,
    )
    root = eff.storage_root.resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root) or target == root:
        raise BriefError(
            "invalid_path",
            f"渲染后的任务目录越界存储根目录：{target}（root={root}）",
            exit_code=2,
        )
    rel_task_dir = target.relative_to(root).as_posix()
    return target, rel_task_dir


def _validate_bare_task_id(task_id: str) -> str:
    if (
        not task_id
        or task_id in (".", "..")
        or "/" in task_id
        or "\\" in task_id
        or ".." in task_id
        or "\x00" in task_id
    ):
        raise BriefError(
            "invalid_brief_id",
            f"--brief 非法 task_id（禁止路径分隔符或 '..'）：{task_id!r}",
            exit_code=2,
        )
    return task_id


def _find_task_dir_in_root(root: Path, task_id: str, preferred_host: str | None) -> Path | None:
    if not root.is_dir():
        return None
    direct = root / task_id
    if (direct / META_FILENAME).is_file():
        return direct.resolve()

    def _scan(base: Path) -> Path | None:
        if not base.is_dir():
            return None
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            if META_FILENAME not in filenames:
                continue
            dir_path = Path(dirpath)
            dir_name = dir_path.name
            if dir_name == task_id:
                return dir_path.resolve()
            if task_id in dir_name:
                try:
                    meta_obj = json.loads((dir_path / META_FILENAME).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(meta_obj, dict) and meta_obj.get("brief_id") == task_id:
                    return dir_path.resolve()
        return None

    if preferred_host:
        hit = _scan(root / preferred_host)
        if hit is not None:
            return hit

    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name == ".git" or child.name == preferred_host:
            continue
        hit = _scan(child)
        if hit is not None:
            return hit
    return None


def _now_in_timezone(tz_name: str) -> datetime:
    if tz_name == "local":
        return datetime.now().astimezone()
    return datetime.now(ZoneInfo(tz_name))


def _strip_brief_sha_suffix(raw: str) -> tuple[str, str | None]:
    """剥离可选的 ``@<sha>`` 后缀；若完整字面路径已存在则原样保留。"""
    if Path(raw).expanduser().exists():
        return raw, None
    m = _SHA_SUFFIX_RE.match(raw)
    if m:
        return m.group(1), m.group(2)
    return raw, None


def _validate_brief_candidate(
    candidate: Path, raw: str, *, boundary: Path | None = None
) -> Path:
    resolved = candidate.resolve()
    if boundary is not None and not resolved.is_relative_to(boundary):
        raise BriefError("invalid_brief_id", f"--brief 路径越界：{raw!r}", exit_code=2)
    if candidate.is_file():
        if candidate.name not in (BRIEF_FILENAME, META_FILENAME):
            raise BriefError(
                "invalid_brief_path",
                f"--brief 文件路径仅允许 {BRIEF_FILENAME} 或 {META_FILENAME}：{raw}",
                exit_code=2,
            )
        parent = resolved.parent
        if boundary is not None and not parent.is_relative_to(boundary):
            raise BriefError("invalid_brief_id", f"--brief 路径越界：{raw!r}", exit_code=2)
        if not (parent / META_FILENAME).is_file():
            raise BriefError(
                "brief_not_found",
                f"任务目录缺少 {META_FILENAME}：{parent}",
                exit_code=3,
            )
        return parent
    if candidate.is_dir():
        if (resolved / META_FILENAME).is_file():
            return resolved
        raise BriefError(
            "brief_not_found",
            f"任务目录缺少 {META_FILENAME}：{candidate}",
            exit_code=3,
        )
    raise BriefError("brief_not_found", f"未找到任务目录或文件：{raw}", exit_code=3)


def _resolve_brief_dir(brief_arg: str, eff: EffectiveBriefConfig) -> Path:
    raw = (brief_arg or "").strip()
    if not raw:
        raise BriefError("invalid_brief_id", "--brief 不能为空", exit_code=2)

    raw_path, _ = _strip_brief_sha_suffix(raw)
    if ".." in raw_path.replace("\\", "/").split("/"):
        raise BriefError(
            "invalid_brief_id",
            f"--brief 非法路径：{raw!r}",
            exit_code=2,
        )

    p = Path(raw_path).expanduser()
    if p.is_file() or p.is_dir():
        return _validate_brief_candidate(p, raw)

    # 相对路径优先按 repo_path 解析（兼容 spawn_message 直接输出的仓内相对路径与 @SHA）
    if eff.repo_path is not None and not p.is_absolute():
        repo_root = eff.repo_path.resolve()
        repo_cand = repo_root / p
        repo_resolved = repo_cand.resolve()
        if not repo_resolved.is_relative_to(repo_root):
            raise BriefError("invalid_brief_id", f"--brief 路径越界：{raw!r}", exit_code=2)
        if repo_cand.exists() or repo_cand.is_symlink():
            return _validate_brief_candidate(repo_cand, raw, boundary=repo_root)

    has_sep = os.sep in raw_path or (os.altsep is not None and os.altsep in raw_path)

    # 本地模式下含路径分隔符时，允许相对 local_briefs_root 的路径
    if eff.repo_path is None and not p.is_absolute() and has_sep:
        local_root = eff.local_briefs_root.resolve()
        local_cand = local_root / p
        local_resolved = local_cand.resolve()
        if not local_resolved.is_relative_to(local_root):
            raise BriefError("invalid_brief_id", f"--brief 路径越界：{raw!r}", exit_code=2)
        if local_cand.exists() or local_cand.is_symlink():
            return _validate_brief_candidate(local_cand, raw, boundary=local_root)

    # 若包含路径分隔符或看似显式路径但不存在，则直接报 not found（防误当 task_id）
    if has_sep or raw_path.startswith((".", "~")):
        raise BriefError("brief_not_found", f"未找到任务目录或文件：{raw}", exit_code=3)

    task_id = _validate_bare_task_id(raw_path)

    if eff.repo_path is not None:
        hit = _find_task_dir_in_root(eff.repo_path, task_id, eff.host)
        if hit is not None:
            return hit

    local_hit = _find_task_dir_in_root(eff.local_briefs_root, task_id, eff.host)
    if local_hit is not None:
        if not local_hit.is_relative_to(eff.local_briefs_root.resolve()):
            raise BriefError("invalid_brief_id", f"--brief 路径越界：{raw!r}", exit_code=2)
        return local_hit

    raise BriefError("brief_not_found", f"未找到 task_id 对应的任务：{task_id}", exit_code=3)


def _find_branch_mr_meta(
    eff: EffectiveBriefConfig, brief_arg: str
) -> tuple[str, str, str, dict] | None:
    """在 ``branch-mr`` 模式下从远端/本地任务分支定位 ``meta.json``。

    同时支持裸 ``task_id`` 与仓内显式路径（绝对路径或相对路径，含 ``BRIEF.md`` /
    ``meta.json`` 或任务目录，及可选 ``@SHA`` 后缀）。返回
    ``(task_branch, git_ref, rel_task_dir, meta_dict)``，未找到返回 ``None``。
    """
    if eff.repo_path is None or eff.sync_mode != "branch-mr":
        return None
    raw = (brief_arg or "").strip()
    if not raw:
        return None

    raw_path, _ = _strip_brief_sha_suffix(raw)
    repo = eff.repo_path
    repo_root = repo.resolve()
    is_path_form = (
        os.sep in raw_path
        or (os.altsep is not None and os.altsep in raw_path)
        or raw_path.startswith((".", "~"))
    )

    if is_path_form:
        if ".." in raw_path.replace("\\", "/").split("/"):
            raise BriefError(
                "invalid_brief_id",
                f"--brief 非法路径：{raw!r}",
                exit_code=2,
            )
        p = Path(raw_path).expanduser()
        candidate = p.resolve() if p.is_absolute() else (repo_root / p).resolve()
        if not candidate.is_relative_to(repo_root) or candidate == repo_root:
            return None
        rel_path = candidate.relative_to(repo_root).as_posix()
        rel_parts = [seg for seg in rel_path.split("/") if seg]
        if not rel_parts:
            return None
        if rel_parts[-1] in (BRIEF_FILENAME, META_FILENAME):
            rel_parts = rel_parts[:-1]
            if not rel_parts:
                return None
        target_rel_dir = "/".join(rel_parts)
        dir_hint = rel_parts[-1]

        def _branch_rank(br: str) -> tuple[int, int, str]:
            br_tail = br.rsplit("/", 1)[-1]
            if br_tail == dir_hint or (br_tail and br_tail in dir_hint):
                tier = 0 if br.startswith(f"task/{eff.host}/") else 1
                return (tier, 0, br)
            return (2, 0 if br.startswith(f"task/{eff.host}/") else 1, br)

        remote_branches: list[str] = []
        ls_rem = _run_git(repo, "ls-remote", "--heads", eff.remote, "task/*/*")
        if ls_rem.returncode == 0:
            for line in ls_rem.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                    remote_branches.append(parts[1][len("refs/heads/") :])
        remote_branches.sort(key=_branch_rank)

        local_branches: list[str] = []
        ls_loc = _run_git(
            repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/task/*/*"
        )
        if ls_loc.returncode == 0:
            local_branches = sorted(
                (ln.strip() for ln in ls_loc.stdout.splitlines() if ln.strip()),
                key=_branch_rank,
            )

        meta_rel = f"{target_rel_dir}/{META_FILENAME}"
        checked_refs: set[str] = set()

        def _try_ref(br: str, ref: str) -> tuple[str, str, str, dict] | None:
            show_proc = _run_git(repo, "show", f"{ref}:{meta_rel}")
            if show_proc.returncode != 0:
                return None
            try:
                meta = json.loads(show_proc.stdout)
            except json.JSONDecodeError:
                return None
            if not isinstance(meta, dict):
                return None
            return br, ref, target_rel_dir, meta

        # 优先检查远端匹配分支（避免命中本地陈旧分支遗漏对端更新），再回退本地匹配分支
        for br in remote_branches:
            if _branch_rank(br)[0] <= 1:
                if _fetch_remote_branch(repo, eff.remote, br):
                    ref = f"{eff.remote}/{br}"
                    if ref not in checked_refs:
                        checked_refs.add(ref)
                        hit = _try_ref(br, ref)
                        if hit is not None:
                            return hit
        for br in local_branches:
            if _branch_rank(br)[0] <= 1 and br not in checked_refs:
                checked_refs.add(br)
                hit = _try_ref(br, br)
                if hit is not None:
                    return hit
        for br in remote_branches:
            if _fetch_remote_branch(repo, eff.remote, br):
                ref = f"{eff.remote}/{br}"
                if ref not in checked_refs:
                    checked_refs.add(ref)
                    hit = _try_ref(br, ref)
                    if hit is not None:
                        return hit
        for br in local_branches:
            if br not in checked_refs:
                checked_refs.add(br)
                hit = _try_ref(br, br)
                if hit is not None:
                    return hit
        return None

    task_id = _validate_bare_task_id(raw_path)
    preferred = f"task/{eff.host}/{task_id}"

    candidates: list[tuple[str, str]] = []
    seen_refs: set[str] = set()

    ls_rem = _run_git(repo, "ls-remote", "--heads", eff.remote, f"task/*/{task_id}")
    if ls_rem.returncode == 0:
        remote_branches: list[str] = []
        for line in ls_rem.stdout.splitlines():
            parts = line.split("\t", 1)
            if len(parts) == 2 and parts[1].startswith("refs/heads/"):
                remote_branches.append(parts[1][len("refs/heads/") :])
        remote_branches.sort(key=lambda b: (0 if b == preferred else 1, b))
        for br in remote_branches:
            if _fetch_remote_branch(repo, eff.remote, br):
                ref = f"{eff.remote}/{br}"
                if ref not in seen_refs:
                    candidates.append((br, ref))
                    seen_refs.add(ref)

    ls_loc = _run_git(
        repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/task/*/{task_id}"
    )
    if ls_loc.returncode == 0:
        local_branches = sorted(
            (ln.strip() for ln in ls_loc.stdout.splitlines() if ln.strip()),
            key=lambda b: (0 if b == preferred else 1, b),
        )
        for br in local_branches:
            if br not in seen_refs:
                candidates.append((br, br))
                seen_refs.add(br)

    for br, ref in candidates:
        tree_proc = _run_git(repo, "ls-tree", "-r", "-z", "--name-only", ref)
        if tree_proc.returncode != 0:
            continue
        exact_matches: list[str] = []
        embedded_matches: list[str] = []
        for entry in tree_proc.stdout.split("\x00"):
            if not entry:
                continue
            parts = entry.split("/")
            if len(parts) < 2 or parts[-1] != META_FILENAME:
                continue
            parent_name = parts[-2]
            if parent_name == task_id:
                exact_matches.append(entry)
            elif task_id in parent_name:
                embedded_matches.append(entry)
        for meta_rel, require_brief_id in [
            *((m, False) for m in exact_matches),
            *((m, True) for m in embedded_matches),
        ]:
            show_proc = _run_git(repo, "show", f"{ref}:{meta_rel}")
            if show_proc.returncode != 0:
                continue
            try:
                meta = json.loads(show_proc.stdout)
            except json.JSONDecodeError:
                continue
            if not isinstance(meta, dict):
                continue
            if require_brief_id and meta.get("brief_id") != task_id:
                continue
            rel_task_dir = meta_rel.rsplit("/", 1)[0]
            return br, ref, rel_task_dir, meta

    return None


def _git_show_optional(repo: Path, ref: str, rel_path: str) -> str | None:
    proc = _run_git(repo, "show", f"{ref}:{rel_path}")
    if proc.returncode != 0:
        return None
    return proc.stdout


# ============================================================
# 可选 Mesh 跨主机解析与共享 Git --path 校验
# ============================================================


def _resolve_mesh_target(
    mesh_file: Path | None, to_key: str | None
) -> dict:
    empty = {
        "target_thread_id": None,
        "target_environment_id": None,
        "local_environment_id": None,
        "cross_host": False,
    }
    if not mesh_file or not to_key:
        return empty
    if not mesh_file.is_file():
        raise BriefError(
            "invalid_mesh_file",
            f"mesh 文件不存在：{mesh_file}",
            exit_code=2,
        )
    try:
        data = json.loads(mesh_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise BriefError(
            "invalid_mesh_file",
            f"mesh 文件读取或解析失败：{mesh_file}：{e}",
            exit_code=2,
        ) from e
    if not isinstance(data, dict):
        raise BriefError("invalid_mesh_file", "mesh 文件顶层必须是 JSON 对象", exit_code=2)

    local_env = data.get("environmentId") or data.get("localEnvironmentId")
    threads = data.get("threads")
    if not isinstance(threads, dict):
        return {**empty, "local_environment_id": local_env}

    entry = threads.get(to_key)
    if not isinstance(entry, dict):
        return {**empty, "local_environment_id": local_env}

    target_thread_id = entry.get("threadId")
    target_env = (
        entry.get("environmentId")
        or data.get("defaultEnvironment")
        or local_env
    )
    cross_host = bool(target_env and local_env and target_env != local_env)
    return {
        "target_thread_id": target_thread_id,
        "target_environment_id": target_env,
        "local_environment_id": local_env,
        "cross_host": cross_host,
    }


def _split_path_sha(raw: str) -> tuple[str, str | None]:
    p = Path(raw).expanduser()
    if p.exists():
        return str(p.resolve()), None
    m = _SHA_SUFFIX_RE.match(raw)
    if m:
        return m.group(1), m.group(2)
    return raw, None


def _validate_cross_host_shared_paths(raw_paths: list[str]) -> tuple[list[str], str]:
    """在 ``sync_mode == "none"`` 且跨主机场景下，校验至少一个 ``--path`` 位于已提交并推送的 Git 仓。"""
    if not raw_paths:
        raise BriefError(
            "cross_host_path_required",
            "跨主机派单（sync_mode=none）需至少提供一个已提交并推送的共享 Git 仓 --path",
            exit_code=2,
        )

    errors: list[str] = []
    updated: list[str] = []
    sync_hint = ""

    for raw in raw_paths:
        path_part, explicit_sha = _split_path_sha(raw)
        candidate = Path(path_part).expanduser()
        if not candidate.exists():
            errors.append(f"{raw}: 文件不存在")
            updated.append(raw)
            continue
        candidate_abs = candidate.resolve()
        search_dir = candidate_abs if candidate_abs.is_dir() else candidate_abs.parent
        top_proc = _run_git(search_dir, "rev-parse", "--show-toplevel")
        if top_proc.returncode != 0:
            errors.append(f"{raw}: 不在 Git 仓库内")
            updated.append(str(candidate_abs))
            continue
        repo_root = Path(top_proc.stdout.strip()).resolve()
        rel = candidate_abs.relative_to(repo_root).as_posix()

        ls_proc = _run_git(repo_root, "ls-files", "--error-unmatch", "--", rel)
        if ls_proc.returncode != 0:
            errors.append(f"{raw}: 未提交到 Git")
            updated.append(str(candidate_abs))
            continue
        st_proc = _run_git(repo_root, "status", "--porcelain", "--", rel)
        if st_proc.stdout.strip():
            errors.append(f"{raw}: 存在未提交改动")
            updated.append(str(candidate_abs))
            continue

        # 确定 commit SHA
        if explicit_sha:
            sha = explicit_sha
            cat_proc = _run_git(repo_root, "rev-parse", "--verify", f"{sha}^{{commit}}")
            if cat_proc.returncode != 0:
                errors.append(f"{raw}: commit SHA {sha} 不存在")
                updated.append(str(candidate_abs))
                continue
            obj_proc = _run_git(repo_root, "cat-file", "-e", f"{sha}:{rel}")
            if obj_proc.returncode != 0:
                errors.append(f"{raw}: 文件 {rel} 在提交 {sha} 中不存在")
                updated.append(str(candidate_abs))
                continue
        else:
            log_proc = _run_git(repo_root, "log", "-1", "--format=%h", "--", rel)
            if log_proc.returncode != 0 or not log_proc.stdout.strip():
                errors.append(f"{raw}: 无法解析提交 SHA")
                updated.append(str(candidate_abs))
                continue
            sha = log_proc.stdout.strip()

        # 校验已推送至远端跟踪分支
        upstream_proc = _run_git(
            repo_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"
        )
        if upstream_proc.returncode == 0 and upstream_proc.stdout.strip():
            upstream_ref = upstream_proc.stdout.strip()
            remote_name, _, branch_name = upstream_ref.partition("/")
        else:
            remote_proc = _run_git(repo_root, "remote")
            remotes = [r.strip() for r in remote_proc.stdout.splitlines() if r.strip()]
            if not remotes:
                errors.append(f"{raw}: 仓库未配置 remote")
                updated.append(str(candidate_abs))
                continue
            remote_name = "origin" if "origin" in remotes else remotes[0]
            br_proc = _run_git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
            branch_name = br_proc.stdout.strip() or "main"
            upstream_ref = f"{remote_name}/{branch_name}"

        anc_proc = _run_git(repo_root, "merge-base", "--is-ancestor", sha, upstream_ref)
        if anc_proc.returncode != 0:
            errors.append(f"{raw}: 提交 {sha} 尚未推送到 {upstream_ref}")
            updated.append(str(candidate_abs))
            continue

        annotated = f"{candidate_abs}@{sha}"
        updated.append(annotated)
        if not sync_hint:
            sync_hint = _sync_hint(repo_root, remote_name, branch_name)

    if not sync_hint:
        detail = "；".join(errors) if errors else "未找到已提交并推送的共享仓路径"
        raise BriefError(
            "cross_host_path_not_synced",
            f"跨主机校验失败：{detail}",
            exit_code=2,
        )
    return updated, sync_hint


# ============================================================
# 经验隔离与软召回（生成 ⊥ 验证）
# ============================================================


def _maybe_recall_experience(
    *,
    role: str,
    eff: EffectiveBriefConfig,
    brief_dir: Path,
    slug: str,
    summary: str,
) -> tuple[int, str | None, str | None]:
    """返回 ``(injected_count, skipped_reason, experience_md_path)``。"""
    if role == "review":
        return 0, "review-role-isolated", None
    if role != "implement":
        return 0, f"{role}-role-skipped", None

    exp_cfg = eff.loaded_config.experience
    if not exp_cfg.enabled:
        return 0, None, None

    try:
        from . import experience as _experience

        client = _experience.from_config(exp_cfg, eff.proj_root)
        if client is None:
            return 0, None, None
        query = f"{slug} {summary}".strip()[:200]
        result = _experience.recall(client, exp_cfg, phase="implement", query=query)
        block = _experience.render_block(
            result, max_tokens=exp_cfg.inject_max_tokens("implement")
        )
        if not block:
            return 0, None, None
        exp_path = brief_dir / "implement.experience.md"
        _atomic_write_text(exp_path, block)
        count = block.count(_experience.INJECTION_TAG)
        return count, None, str(exp_path)
    except Exception:
        return 0, None, None


# ============================================================
# 子命令：pack
# ============================================================


def _render_pointer_brief_md(
    *,
    brief_id: str,
    slug: str,
    role: str,
    host: str,
    summary: str,
    paths: list[str],
    verify_cmd: str | None,
    from_key: str | None,
    to_key: str | None,
    trace: str,
    hop: int,
    reply_chain: list[str],
    created_at: str,
) -> str:
    lines = [
        f"# {slug}",
        "",
        f"- **brief_id**: `{brief_id}`",
        f"- **role**: `{role}`",
        f"- **host**: `{host}`",
        f"- **trace**: `{trace}`",
        f"- **hop**: `{hop}/3`",
        f"- **created_at**: `{created_at}`",
    ]
    if from_key:
        lines.append(f"- **from**: `{from_key}`")
    if to_key:
        lines.append(f"- **to**: `{to_key}`")
    if reply_chain:
        lines.append(f"- **reply_chain**: `{','.join(reply_chain)}`")
    if verify_cmd:
        lines.append(f"- **verify**: `{verify_cmd}`")
    lines.extend(["", "## Summary", "", summary, ""])
    if paths:
        lines.extend(["## Paths", ""])
        for item in paths:
            lines.append(f"- `{item}`")
        lines.append("")
    return "\n".join(lines)


def _build_spawn_message(
    *,
    brief_id: str,
    summary: str,
    paths: list[str],
    trace: str,
    hop: int,
    from_key: str | None,
    to_key: str | None,
    reply_chain: list[str],
    sync_commit: str | None,
    sync_hint: str,
    mr_url: str | None,
    storage_mode: str,
    repo_path: Path | None,
) -> str:
    header_parts = [f"[DISPATCH]", f"brief={brief_id}", f"trace={trace}", f"hop={hop}/3"]
    if from_key:
        header_parts.append(f"from={from_key}")
    if to_key:
        header_parts.append(f"to={to_key}")
    if reply_chain:
        header_parts.append(f"reply_chain={','.join(reply_chain)}")

    lines = [" ".join(header_parts), f"summary: {summary}"]
    if paths:
        display_paths: list[str] = []
        for item in paths:
            if sync_commit and storage_mode == "repo" and repo_path is not None and "@" not in item:
                item_path = Path(item)
                if item_path.is_absolute() and item_path.is_relative_to(repo_path):
                    display_paths.append(f"{item_path.relative_to(repo_path).as_posix()}@{sync_commit}")
                    continue
                if not item_path.is_absolute():
                    rel_disp = _normalize_rel_posix(item)
                    if rel_disp:
                        display_paths.append(f"{rel_disp}@{sync_commit}")
                        continue
            display_paths.append(item)
        lines.append(f"paths: {', '.join(display_paths)}")
    if mr_url:
        lines.append(f"mr_url: {mr_url}")
    if sync_hint:
        lines.append(f"sync: {sync_hint}")
    return "\n".join(lines)


def _get_git_toplevel(repo: Path) -> Path:
    """解析 ``repo`` 所属 Git 工作树根目录（``.resolve()`` 后绝对路径）。"""
    proc = _run_git(repo, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise BriefError(
            "invalid_sync_config",
            f"无法确定 Git 工作树根目录：{repo}（{_git_err_detail(proc)}）",
            exit_code=2,
        )
    return Path(proc.stdout.strip()).resolve()


def _match_repo_relative_sha(
    repo_root: Path,
    p_str: str,
    explicit_sha: str,
    p_res: Path,
    *,
    wt_root: Path | None = None,
) -> str | None:
    rel_norm = _normalize_rel_posix(p_str)
    if rel_norm is None:
        return None
    wt = wt_root or _get_git_toplevel(repo_root)
    repo_cand = (repo_root / rel_norm).resolve()
    if not repo_cand.is_relative_to(wt):
        return None
    wt_rel = repo_cand.relative_to(wt).as_posix()
    in_sha = (
        _run_git(wt, "cat-file", "-e", f"{explicit_sha}:{wt_rel}").returncode
        == 0
    )
    in_repo_wt = (repo_root / rel_norm).exists() and not p_res.exists()
    if in_sha or in_repo_wt:
        return rel_norm
    return None


def _validate_git_path_entries(
    wt_root: Path,
    repo_root: Path,
    entries: list[tuple[str, str | None]],
    *,
    brief_root: Path,
    include_wt_root: bool = False,
    resolve_relative_to_repo: bool = False,
) -> None:
    """校验位于同步 Git 仓内（任务目录外）的路径引用均已干净提交到当前修订。"""
    if not entries:
        return
    wt = wt_root.resolve()
    repo = repo_root.resolve()
    brief = brief_root.resolve()
    boundary = wt if include_wt_root else repo
    has_head: bool | None = None
    errors: list[str] = []

    def _check_has_head() -> bool:
        nonlocal has_head
        if has_head is None:
            has_head = (
                _run_git(wt, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0
            )
        return has_head

    for p_str, explicit_sha in entries:
        if not p_str:
            continue
        p = Path(p_str).expanduser()
        if p.is_absolute():
            p_res = p.resolve()
        elif resolve_relative_to_repo:
            p_res = (repo / p).resolve()
        else:
            p_res = (Path.cwd() / p).resolve()

        if not p_res.is_relative_to(boundary) or p_res == boundary:
            if explicit_sha is not None and not p.is_absolute():
                matched_rel = _match_repo_relative_sha(
                    repo, p_str, explicit_sha, p_res, wt_root=wt
                )
                if matched_rel is not None:
                    p_res = (repo / matched_rel).resolve()
            if not p_res.is_relative_to(boundary) or p_res == boundary:
                continue
        if p_res.is_relative_to(brief):
            continue

        wt_rel = p_res.relative_to(wt).as_posix()
        if p_res.is_relative_to(repo) and p_res != repo:
            display_rel = p_res.relative_to(repo).as_posix()
        else:
            display_rel = wt_rel

        if explicit_sha:
            cat_proc = _run_git(wt, "cat-file", "-e", f"{explicit_sha}:{wt_rel}")
            if cat_proc.returncode != 0:
                errors.append(f"{display_rel}@{explicit_sha}: 文件在该提交中不存在")
                continue
            if not _check_has_head():
                errors.append(f"{display_rel}@{explicit_sha}: 仓库尚无 HEAD 提交，无法校验历史")
                continue
            anc_proc = _run_git(wt, "merge-base", "--is-ancestor", explicit_sha, "HEAD")
            if anc_proc.returncode != 0:
                errors.append(f"{display_rel}@{explicit_sha}: 提交不在当前同步历史中")
                continue
            continue

        if not p_res.exists():
            errors.append(f"{display_rel}: 文件不存在")
            continue
        if not _check_has_head():
            errors.append(f"{display_rel}: 仓库尚无 HEAD 提交，无法标注同步 SHA")
            continue
        head_proc = _run_git(wt, "cat-file", "-e", f"HEAD:{wt_rel}")
        if head_proc.returncode != 0:
            errors.append(f"{display_rel}: 未提交到当前同步分支，无法标注同步 SHA")
            continue
        st_proc = _run_git(wt, "status", "--porcelain", "--", wt_rel)
        if st_proc.stdout.strip():
            errors.append(f"{display_rel}: 存在未提交修改，无法标注同步 SHA")
            continue

    if errors:
        raise BriefError(
            "unsynced_repo_path",
            f"同步仓内 --path 校验失败：{'；'.join(errors)}",
            exit_code=2,
        )


def _validate_synced_repo_paths(
    eff: EffectiveBriefConfig,
    raw_paths: list[str],
    *,
    brief_dir: Path,
    enabled: bool | None = None,
) -> None:
    """在同步模式下校验位于 ``repo_path`` 内（任务目录外）的 ``--path`` 均已干净提交到当前修订。

    避免 ``_build_spawn_message`` / ``_build_callback_message`` 将未跟踪或已修改的仓内文件
    错误标注为 ``rel@<sync_commit>`` 对外发布。
    """
    is_enabled = (
        eff.sync_mode in ("rebase-push", "branch-mr")
        if enabled is None
        else enabled
    )
    if not is_enabled or eff.repo_path is None or not raw_paths:
        return
    repo_root = eff.repo_path.resolve()
    wt_root = _get_git_toplevel(repo_root)
    entries = [_split_path_sha(item) for item in raw_paths]
    _validate_git_path_entries(
        wt_root,
        repo_root,
        entries,
        brief_root=brief_dir,
        include_wt_root=False,
        resolve_relative_to_repo=False,
    )


def _pack(args: argparse.Namespace) -> dict:
    slug = _validate_slug(args.slug)
    summary = (_arg_opt(args, "summary") or _arg_opt(args, "goal") or "").strip()
    if not summary:
        raise BriefError("missing_summary", "必须提供 --summary 或 --goal", exit_code=2)

    hop = args.hop
    if hop < 1 or hop > 3:
        raise BriefError("invalid_hop", f"--hop 必须在 1..3 之间，实得 {hop}", exit_code=2)

    body_sources = sum(
        bool(x)
        for x in (
            args.body_file is not None,
            bool(args.stdin),
            args.body is not None,
        )
    )
    if body_sources > 1:
        raise BriefError(
            "conflicting_args",
            "--body-file / --stdin / --body 互斥，只能传其一",
            exit_code=2,
        )

    body_text: str | None = None
    if args.body_file is not None:
        bf = Path(args.body_file).expanduser()
        if not bf.is_file():
            raise BriefError("body_file_not_found", f"--body-file 不存在：{bf}", exit_code=3)
        body_text = bf.read_text(encoding="utf-8")
    elif args.stdin:
        body_text = sys.stdin.read()
    elif args.body is not None:
        body_text = args.body

    eff = _resolve_effective_config(args)

    # 解析可选 T3 mesh（仅当 --to 与 mesh_file 同时提供）
    mesh_info = _resolve_mesh_target(eff.mesh_file, _arg_opt(args, "to_key"))
    cross_host = bool(mesh_info["cross_host"])

    orig_path_pairs: list[tuple[str, str | None]] = []
    orig_raw_paths: list[str] = []
    for item in (getattr(args, "paths", None) or []):
        if not item:
            continue
        p_str, sha = _split_path_sha(item)
        orig_path_pairs.append((p_str, sha))
        orig_raw_paths.append(f"{p_str}@{sha}" if sha else p_str)

    will_sync_now = (eff.sync_mode == "rebase-push") or (
        eff.sync_mode == "auto"
        and eff.repo_path is not None
        and (cross_host or bool(getattr(args, "sync", False)))
    )
    validate_synced_paths = will_sync_now or eff.sync_mode == "branch-mr"

    raw_paths, meta_path_entries = _normalize_synced_repo_path_entries(
        eff, orig_path_pairs, sync_active=validate_synced_paths
    )

    sync_hint = ""
    if cross_host and (eff.sync_mode == "none" or (eff.sync_mode == "auto" and eff.repo_path is None)):
        raw_paths, sync_hint = _validate_cross_host_shared_paths(raw_paths)
        meta_path_entries = [
            {"path": p, "sha": sha}
            for p, sha in (_split_path_sha(item) for item in raw_paths)
        ]

    if will_sync_now:
        _pre_sync_rebase_push(eff, force=True)

    now = _now_in_timezone(eff.timezone)
    created_at = now.isoformat(timespec="seconds")
    from_key = _arg_opt(args, "from_key")
    to_key = _arg_opt(args, "to_key")
    reply_chain = [
        x.strip()
        for x in (getattr(args, "reply_chain", None) or "").split(",")
        if x.strip()
    ]
    trace = _arg_opt(args, "trace") or f"{now.strftime('%Y%m%d')}-{to_key or slug}-{slug}"
    task_id = _build_task_id(slug, from_key, now, host_fallback=eff.host)
    brief_dir, rel_task_dir = _render_brief_dir(eff, task_id, now)

    planned_sync_branch: str | None = None
    if eff.sync_mode == "branch-mr":
        planned_sync_branch = f"task/{eff.host}/{task_id}"
    elif eff.sync_mode == "rebase-push" or (eff.sync_mode == "auto" and eff.repo_path is not None):
        planned_sync_branch = eff.branch

    exp_injected = 0
    exp_skipped: str | None = None
    brief_path: str | None = None
    brief_sha256: str | None = None
    final_paths: list[str] = []

    def _write_pack_files() -> None:
        nonlocal exp_injected, exp_skipped, brief_path, brief_sha256, final_paths
        _validate_synced_repo_paths(
            eff, orig_raw_paths, brief_dir=brief_dir, enabled=validate_synced_paths
        )
        brief_dir.mkdir(parents=True, exist_ok=True)
        final_paths = list(raw_paths)
        final_path_entries = list(meta_path_entries)

        brief_md_file = brief_dir / BRIEF_FILENAME
        if body_text is not None:
            _atomic_write_text(brief_md_file, body_text)
            brief_path = str(brief_md_file)
            brief_sha256 = _sha256_file(brief_md_file)
            if brief_path not in final_paths:
                final_paths.append(brief_path)
                final_path_entries.append({"path": brief_path, "sha": None})
        elif eff.repo_path is not None:
            thin_md = _render_pointer_brief_md(
                brief_id=task_id,
                slug=slug,
                role=args.role,
                host=eff.host,
                summary=summary,
                paths=final_paths,
                verify_cmd=_arg_opt(args, "verify"),
                from_key=from_key,
                to_key=to_key,
                trace=trace,
                hop=hop,
                reply_chain=reply_chain,
                created_at=created_at,
            )
            _atomic_write_text(brief_md_file, thin_md)
            brief_path = str(brief_md_file)
            brief_sha256 = _sha256_file(brief_md_file)
            if brief_path not in final_paths:
                final_paths.append(brief_path)
                final_path_entries.append({"path": brief_path, "sha": None})

        exp_injected, exp_skipped, exp_path = _maybe_recall_experience(
            role=args.role,
            eff=eff,
            brief_dir=brief_dir,
            slug=slug,
            summary=summary,
        )
        if exp_path and exp_path not in final_paths:
            final_paths.append(exp_path)
            final_path_entries.append({"path": exp_path, "sha": None})

        meta = {
            "schema_version": SCHEMA_VERSION,
            "brief_id": task_id,
            "slug": slug,
            "trace": trace,
            "role": args.role,
            "summary": summary,
            "host": eff.host,
            "storage_mode": eff.storage_mode,
            "repo_path": str(eff.repo_path) if eff.repo_path else None,
            "sync_mode": eff.sync_mode,
            "sync_branch": planned_sync_branch,
            "rel_task_dir": rel_task_dir,
            "paths": final_paths,
            "path_entries": final_path_entries,
            "brief_path": brief_path,
            "brief_sha256": brief_sha256,
            "result_json_path": str(brief_dir / RESULT_JSON_FILENAME),
            "done_marker_path": str(brief_dir / DONE_FILENAME),
            "verify_cmd": _arg_opt(args, "verify"),
            "from_key": from_key,
            "to_key": to_key,
            "target_thread_id": mesh_info["target_thread_id"],
            "target_environment_id": mesh_info["target_environment_id"],
            "cross_host": cross_host,
            "hop": hop,
            "reply_chain": reply_chain,
            "proj_key": eff.proj_key,
            "cwd": str(Path.cwd().resolve()),
            "timezone": eff.timezone,
            "created_at": created_at,
        }
        _atomic_write_json(brief_dir / META_FILENAME, meta)

    sync_info = {
        "synced": False,
        "sync_mode": eff.sync_mode,
        "sync_commit": None,
        "sync_branch": planned_sync_branch,
        "mr_url": None,
    }
    if will_sync_now:
        _write_pack_files()
        sync_info = _post_write_rebase_push(eff, rel_task_dir, slug, "pack")
        if eff.repo_path is not None:
            sync_hint = _sync_hint(eff.repo_path, eff.remote, eff.branch)
    elif eff.sync_mode == "branch-mr":
        assert planned_sync_branch is not None
        sync_info = _run_in_branch_mr(
            eff,
            task_branch=planned_sync_branch,
            rel_task_dir=rel_task_dir,
            slug=slug,
            phase="pack",
            write_fn=_write_pack_files,
        )
        if eff.repo_path is not None:
            sync_hint = _sync_hint(eff.repo_path, eff.remote, planned_sync_branch)
    else:
        _write_pack_files()

    pointer = _compute_brief_pointer(
        eff,
        brief_dir=brief_dir,
        rel_task_dir=rel_task_dir,
        brief_path=brief_path,
        sync_commit=sync_info["sync_commit"],
    )

    spawn_message = _build_spawn_message(
        brief_id=task_id,
        summary=summary,
        paths=final_paths,
        trace=trace,
        hop=hop,
        from_key=from_key,
        to_key=to_key,
        reply_chain=reply_chain,
        sync_commit=sync_info["sync_commit"],
        sync_hint=sync_hint,
        mr_url=sync_info["mr_url"],
        storage_mode=eff.storage_mode,
        repo_path=eff.repo_path,
    )

    out: dict = {
        "ok": True,
        "brief_id": task_id,
        "pointer": pointer,
        "slug": slug,
        "trace": trace,
        "role": args.role,
        "summary": summary,
        "host": eff.host,
        "timezone": eff.timezone,
        "storage_mode": eff.storage_mode,
        "repo_path": str(eff.repo_path) if eff.repo_path else None,
        "brief_dir": str(brief_dir),
        "meta_json_path": str(brief_dir / META_FILENAME),
        "brief_path": brief_path,
        "brief_sha256": brief_sha256,
        "paths": final_paths,
        "cross_host": cross_host,
        "target_thread_id": mesh_info["target_thread_id"],
        "target_environment_id": mesh_info["target_environment_id"],
        "hop": hop,
        "reply_chain": reply_chain,
        "experience_injected": exp_injected,
        "spawn_message": spawn_message,
        "spawn_bytes": len(spawn_message.encode("utf-8")),
        **sync_info,
    }
    if exp_skipped is not None:
        out["experience_skipped"] = exp_skipped
    if len(summary) > SUMMARY_WARN_CHARS:
        out["warning"] = "summary_long_prefer_file"
    if sync_hint:
        out["sync_hint"] = sync_hint
    return out


# ============================================================
# 子命令：record
# ============================================================


def _split_stored_path_sha(raw: str) -> tuple[str, str | None]:
    """纯词法拆分已持久化指针中的 ``path@SHA``，不按当前工作目录解析。"""
    m = _SHA_SUFFIX_RE.match(raw)
    if m:
        return m.group(1), m.group(2)
    return raw, None


def _normalize_rel_posix(raw: str) -> str | None:
    """规范化相对 POSIX 路径，保留隐藏文件/目录前导点（如 ``.result.md``），拒绝 ``..``。"""
    s = raw.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    s = s.rstrip("/")
    parts = [seg for seg in s.split("/") if seg and seg != "."]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _normalize_synced_repo_path_entries(
    eff: EffectiveBriefConfig,
    raw_entries: list[tuple[str, str | None]],
    *,
    sync_active: bool | None = None,
) -> tuple[list[str], list[dict[str, str | None]]]:
    """在同步模式下将位于 ``repo_path`` 内的路径转为仓内相对 POSIX 路径，同时保留字面文件名与显式 SHA 区分。"""
    is_active = (
        eff.sync_mode in ("rebase-push", "branch-mr")
        if sync_active is None
        else sync_active
    )
    sync_enabled = eff.sync_mode != "none"
    repo_root = (
        eff.repo_path.resolve()
        if sync_enabled and eff.repo_path is not None
        else None
    )
    wt_root = (
        _detect_proj_root_no_git(repo_root)[0].resolve()
        if repo_root is not None
        else None
    )
    flat_out: list[str] = []
    entries_out: list[dict[str, str | None]] = []
    seen_keys: set[tuple[str, str | None]] = set()
    for p_str, explicit_sha in raw_entries:
        norm_p = p_str
        p = Path(p_str).expanduser()
        p_res = p.resolve() if p.is_absolute() else (Path.cwd() / p).resolve()
        if not sync_enabled:
            if explicit_sha is not None and not p.is_absolute():
                if p_res.exists() or p_res.parent.is_dir():
                    norm_p = str(p_res)
        elif repo_root is not None and p_res.is_relative_to(repo_root) and p_res != repo_root:
            if sync_enabled or is_active:
                norm_p = p_res.relative_to(repo_root).as_posix()
        elif not p.is_absolute() and (repo_root is not None or explicit_sha is not None):
            matched_rel = (
                _match_repo_relative_sha(repo_root, p_str, explicit_sha, p_res)
                if explicit_sha is not None and repo_root is not None
                else None
            )
            if matched_rel is not None:
                norm_p = matched_rel
            elif (
                wt_root is not None
                and p_res.is_relative_to(wt_root)
                and p_res != wt_root
            ):
                if p_res.exists() or p_res.parent.is_dir():
                    norm_p = str(p_res)
            elif p_res.exists() or p_res.parent.is_dir():
                norm_p = str(p_res)
        key = (norm_p, explicit_sha)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        entries_out.append({"path": norm_p, "sha": explicit_sha})
        flat_out.append(f"{norm_p}@{explicit_sha}" if explicit_sha else norm_p)
    return flat_out, entries_out


def _build_callback_message(
    *,
    brief_id: str,
    status: str,
    summary: str,
    paths: list[str],
    callback_target: str | None,
    remaining_reply_chain: list[str],
    mr: str | None,
    sync_commit: str | None,
    sync_hint: str,
    storage_mode: str,
    repo_path: Path | None,
) -> str:
    header_parts = ["[CALLBACK]", f"status={status}", f"brief={brief_id}"]
    if callback_target:
        header_parts.append(f"to={callback_target}")
    header_parts.append(f"reply_chain={','.join(remaining_reply_chain)}")

    lines = [" ".join(header_parts), f"summary: {summary}"]
    if paths:
        display_paths: list[str] = []
        for item in paths:
            if sync_commit and storage_mode == "repo" and repo_path is not None and "@" not in item:
                item_path = Path(item)
                if item_path.is_absolute() and item_path.is_relative_to(repo_path):
                    display_paths.append(f"{item_path.relative_to(repo_path).as_posix()}@{sync_commit}")
                    continue
                if not item_path.is_absolute():
                    rel_disp = _normalize_rel_posix(item)
                    if rel_disp:
                        display_paths.append(f"{rel_disp}@{sync_commit}")
                        continue
            display_paths.append(item)
        lines.append(f"paths: {', '.join(display_paths)}")
    if mr:
        lines.append(f"mr: {mr}")
    if sync_hint:
        lines.append(f"sync: {sync_hint}")
    return "\n".join(lines)


def _run_verify_in_group(
    argv: list[str], cwd: Path, timeout: int
) -> tuple[int, str, str, bool]:
    """在独立进程组运行验证命令，结束或超时后整组 SIGKILL 回收子进程树。"""
    if hasattr(os, "killpg"):
        from . import verify as _verify

        proc, timed_out = _verify.run_in_group(argv, cwd, float(timeout))
        rc = _verify.TEST_TIMEOUT_RETURNCODE if timed_out else proc.returncode
        return rc, proc.stdout, proc.stderr, timed_out

    try:
        proc = subprocess.run(
            argv,
            shell=False,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired as e:
        stdout_s = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        stderr_s = e.stderr.decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return 124, stdout_s, stderr_s, True


def _execute_verify_cmd(
    verify_cmd: str, verify_cwd: Path, timeout: int
) -> tuple[int, str]:
    """以 ``shlex.split`` + ``shell=False`` 在独立进程组执行 ``verify_cmd``，返回 ``(rc, log_text)``。"""
    try:
        argv = shlex.split(verify_cmd)
        if not argv:
            raise ValueError("verify_cmd 为空")
        verify_rc, stdout_s, stderr_s, timed_out = _run_verify_in_group(
            argv, verify_cwd, timeout
        )
        if timed_out:
            verify_log_text = (
                f"$ {verify_cmd}\n"
                f"cwd: {verify_cwd}\n"
                f"rc: {verify_rc} (timeout after {timeout}s; process group killed)\n"
                f"\n--- stdout ---\n{stdout_s}\n"
                f"\n--- stderr ---\n{stderr_s}\n"
            )
        else:
            verify_log_text = (
                f"$ {verify_cmd}\n"
                f"cwd: {verify_cwd}\n"
                f"rc: {verify_rc}\n"
                f"\n--- stdout ---\n{stdout_s}\n"
                f"\n--- stderr ---\n{stderr_s}\n"
            )
    except ValueError as e:
        verify_rc = 2
        verify_log_text = (
            f"$ {verify_cmd}\n"
            f"cwd: {verify_cwd}\n"
            f"rc: {verify_rc} (invalid verify_cmd: {e})\n"
        )
    except OSError as e:
        verify_rc = 127
        verify_log_text = (
            f"$ {verify_cmd}\n"
            f"cwd: {verify_cwd}\n"
            f"rc: {verify_rc} (exec error: {e})\n"
        )
    return verify_rc, verify_log_text


def _resolve_verify_cwd(meta: dict, eff: EffectiveBriefConfig) -> Path:
    """解析 ``verify_cmd`` 执行目录：若 ``meta.cwd`` 位于来源同步仓内，则重映射到当前记录仓对应目录。"""
    raw_cwd = meta.get("cwd")
    origin_repo_raw = meta.get("repo_path")
    if (
        isinstance(raw_cwd, str)
        and raw_cwd.strip()
        and isinstance(origin_repo_raw, str)
        and origin_repo_raw.strip()
        and eff.repo_path is not None
    ):
        origin_cwd = Path(raw_cwd).expanduser().resolve()
        origin_repo = Path(origin_repo_raw).expanduser().resolve()
        if origin_cwd.is_relative_to(origin_repo):
            rel_cwd = origin_cwd.relative_to(origin_repo)
            rebased = eff.repo_path.resolve() / rel_cwd
            if rebased.is_dir():
                return rebased
            return eff.repo_path.resolve()
    if isinstance(raw_cwd, str) and raw_cwd.strip() and Path(raw_cwd).is_dir():
        return Path(raw_cwd)
    return Path.cwd()


def _execute_verify_for_record(
    verify_cmd: str,
    meta: dict,
    eff: EffectiveBriefConfig,
    timeout: int,
    *,
    use_worktree: bool | None = None,
) -> tuple[int, str, str | None]:
    """执行 ``record`` 校验：若校验目录位于同步仓内，则在干净临时 worktree（``HEAD``）中执行，
    防止未提交的本地改动参与认证即将发布的修订。返回 ``(rc, log_text, verified_head_sha)``。
    """
    verify_cwd = _resolve_verify_cwd(meta, eff)
    should_use_wt = (
        eff.sync_mode in ("rebase-push", "branch-mr")
        if use_worktree is None
        else use_worktree
    )
    if (
        should_use_wt
        and eff.repo_path is not None
        and verify_cwd.resolve().is_relative_to(eff.repo_path.resolve())
    ):
        repo_root = eff.repo_path.resolve()
        rel_cwd = verify_cwd.resolve().relative_to(repo_root)
        head_proc = _run_git(repo_root, "rev-parse", "HEAD")
        verified_head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
        tmp_wt = Path(tempfile.mkdtemp(prefix="npc-brief-verify-"))
        try:
            add_proc = _run_git(repo_root, "worktree", "add", "--detach", str(tmp_wt), "HEAD")
            if add_proc.returncode != 0:
                raise BriefError(
                    "git_sync_failed",
                    f"创建干净校验 worktree 失败：{_git_err_detail(add_proc)}",
                    exit_code=1,
                )
            clean_cwd = (tmp_wt / rel_cwd) if (tmp_wt / rel_cwd).is_dir() else tmp_wt
            rc, log_text = _execute_verify_cmd(verify_cmd, clean_cwd, timeout)
            return rc, log_text, verified_head_sha
        finally:
            _run_git(repo_root, "worktree", "remove", "--force", str(tmp_wt))
            shutil.rmtree(tmp_wt, ignore_errors=True)
    rc, log_text = _execute_verify_cmd(verify_cmd, verify_cwd, timeout)
    return rc, log_text, None


def _record(args: argparse.Namespace) -> tuple[dict, int]:
    if args.run_verify and args.skip_verify_reason:
        raise BriefError(
            "conflicting_args",
            "--run-verify 与 --skip-verify-reason 互斥",
            exit_code=2,
        )

    eff = _resolve_effective_config(args)
    force_sync = bool(getattr(args, "sync", False))
    did_pre_sync = False

    # 强制前置同步：读 meta.json 前先 fetch + pull --rebase --autostash
    if eff.sync_mode == "rebase-push" or (
        eff.sync_mode == "auto"
        and eff.repo_path is not None
        and (force_sync or _brief_has_missing_local_sha(args.brief, eff))
    ):
        _pre_sync_rebase_push(eff, force=True)
        did_pre_sync = True

    branch_mr_hit: tuple[str, str, str, dict] | None = None
    try:
        brief_dir = _resolve_brief_dir(args.brief, eff)
    except BriefError as e:
        if (
            e.code == "brief_not_found"
            and eff.sync_mode == "auto"
            and eff.repo_path is not None
            and not did_pre_sync
        ):
            _pre_sync_rebase_push(eff, force=True)
            did_pre_sync = True
            brief_dir = _resolve_brief_dir(args.brief, eff)
            meta_path = brief_dir / META_FILENAME
            if not meta_path.is_file():
                raise BriefError("brief_not_found", f"缺少 meta.json：{meta_path}", exit_code=3) from e
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as parse_err:
                raise BriefError("invalid_meta", f"meta.json 解析失败：{parse_err}", exit_code=1) from parse_err
        elif e.code == "brief_not_found" and eff.sync_mode == "branch-mr":
            branch_mr_hit = _find_branch_mr_meta(eff, args.brief)
            if branch_mr_hit is None:
                raise
            assert eff.repo_path is not None
            _, _, hit_rel_dir, meta = branch_mr_hit
            brief_dir = (eff.repo_path / hit_rel_dir).resolve()
            meta_path = brief_dir / META_FILENAME
        else:
            raise
    else:
        meta_path = brief_dir / META_FILENAME
        if not meta_path.is_file():
            raise BriefError("brief_not_found", f"缺少 meta.json：{meta_path}", exit_code=3)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise BriefError("invalid_meta", f"meta.json 解析失败：{e}", exit_code=1) from e

    meta_host_raw = meta.get("host")
    is_cross_host_task = bool(meta.get("cross_host")) or bool(
        meta_host_raw and _normalize_host(str(meta_host_raw)) != eff.host
    )
    will_sync_now = (eff.sync_mode == "rebase-push") or (
        eff.sync_mode == "auto"
        and eff.repo_path is not None
        and (force_sync or is_cross_host_task)
    )
    if will_sync_now and not did_pre_sync:
        _pre_sync_rebase_push(eff, force=True)
        did_pre_sync = True
        if meta_path.is_file():
            try:
                refreshed_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                raise BriefError("invalid_meta", f"meta.json 解析失败：{e}", exit_code=1) from e
            if isinstance(refreshed_meta, dict):
                meta = refreshed_meta

    brief_id = str(meta.get("brief_id") or brief_dir.name)
    slug = str(meta.get("slug") or brief_id)
    verify_cmd = meta.get("verify_cmd")

    result_paths: list[str] = []
    result_path_pairs: list[tuple[str, str | None]] = []
    seen_pairs: set[tuple[str, str | None]] = set()
    for item in (getattr(args, "paths", None) or []):
        if item:
            p_str, sha = _split_path_sha(item)
            pair = (p_str, sha)
            if pair not in seen_pairs:
                seen_pairs.add(pair)
                result_path_pairs.append(pair)
                result_paths.append(f"{p_str}@{sha}" if sha else p_str)
    result_md_arg = _arg_opt(args, "result_md")
    if result_md_arg:
        p_str, sha = _split_path_sha(result_md_arg)
        pair = (p_str, sha)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            result_path_pairs.append(pair)
            result_paths.append(f"{p_str}@{sha}" if sha else p_str)

    # 真实校验门禁准备
    verify_rc: int | None = None
    verify_log_path: str | None = None
    verify_log_text: str | None = None
    verify_failed = False
    verify_skipped_reason: str | None = _arg_opt(args, "skip_verify_reason")
    should_verify = bool(verify_cmd) and (
        bool(args.run_verify) or (args.status == "DONE" and not verify_skipped_reason)
    )
    log_file = brief_dir / VERIFY_LOG_FILENAME

    now_iso = _now_in_timezone(eff.timezone).isoformat(timespec="seconds")
    result_json_path = brief_dir / RESULT_JSON_FILENAME
    done_marker_path = brief_dir / DONE_FILENAME

    rel_task_dir = (
        branch_mr_hit[2]
        if branch_mr_hit is not None
        else meta.get("rel_task_dir")
    )
    if not rel_task_dir and eff.repo_path is not None and brief_dir.is_relative_to(eff.repo_path):
        rel_task_dir = brief_dir.relative_to(eff.repo_path).as_posix()

    def _build_fail_payload() -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "brief_id": brief_id,
            "slug": slug,
            "status": "VERIFY_FAILED",
            "requested_status": args.status,
            "summary": args.summary,
            "host": eff.host,
            "repo_path": str(eff.repo_path) if eff.repo_path else None,
            "paths": stored_result_paths,
            "path_entries": stored_result_path_entries,
            "files": _arg_opt(args, "files"),
            "commit": _arg_opt(args, "commit"),
            "mr": _arg_opt(args, "mr"),
            "verify_cmd": verify_cmd,
            "verify_rc": verify_rc,
            "verify_log": verify_log_path,
            "recorded_at": now_iso,
        }

    def _build_result_payload() -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "brief_id": brief_id,
            "slug": slug,
            "status": args.status,
            "summary": args.summary,
            "host": eff.host,
            "repo_path": str(eff.repo_path) if eff.repo_path else None,
            "paths": stored_result_paths,
            "path_entries": stored_result_path_entries,
            "files": _arg_opt(args, "files"),
            "commit": _arg_opt(args, "commit"),
            "mr": _arg_opt(args, "mr"),
            "verify_cmd": verify_cmd,
            "verify_rc": verify_rc,
            "verify_log": verify_log_path,
            "verify_skipped_reason": verify_skipped_reason,
            "recorded_at": now_iso,
        }

    def _build_verify_failed_output(fail_sync: dict) -> dict:
        fail_pointer = _compute_brief_pointer(
            eff,
            brief_dir=brief_dir,
            rel_task_dir=rel_task_dir,
            brief_path=str(brief_dir / BRIEF_FILENAME)
            if (brief_dir / BRIEF_FILENAME).is_file() or meta.get("brief_path")
            else None,
            sync_commit=fail_sync.get("sync_commit"),
        )
        return {
            "ok": False,
            "error": "verify_failed",
            "message": f"verify_cmd 执行失败（rc={verify_rc}），拒绝标记 DONE",
            "brief_id": brief_id,
            "pointer": fail_pointer,
            "status": "VERIFY_FAILED",
            "verify_rc": verify_rc,
            "verify_log": verify_log_path,
            "result_json_path": str(result_json_path),
            **fail_sync,
        }

    stored_result_paths, stored_result_path_entries = _normalize_synced_repo_path_entries(
        eff,
        result_path_pairs,
        sync_active=(will_sync_now or eff.sync_mode == "branch-mr"),
    )
    sync_info = {
        "synced": False,
        "sync_mode": eff.sync_mode,
        "sync_commit": None,
        "sync_branch": meta.get("sync_branch"),
        "mr_url": None,
    }
    sync_hint = ""
    brief_entry_path: str | None = (
        str(brief_dir / BRIEF_FILENAME)
        if (brief_dir / BRIEF_FILENAME).is_file() or meta.get("brief_path")
        else None
    )

    if eff.sync_mode == "branch-mr" and rel_task_dir:
        task_branch = (
            branch_mr_hit[0]
            if branch_mr_hit is not None
            else (meta.get("sync_branch") or f"task/{eff.host}/{brief_id}")
        )

        def _write_branch_mr() -> None:
            nonlocal meta, brief_id, slug, verify_cmd, should_verify
            nonlocal verify_rc, verify_log_path, verify_log_text, verify_failed
            nonlocal brief_entry_path
            if meta_path.is_file():
                try:
                    refreshed = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as e:
                    raise BriefError("invalid_meta", f"meta.json 解析失败：{e}", exit_code=1) from e
                if isinstance(refreshed, dict):
                    meta = refreshed
                    brief_id = str(meta.get("brief_id") or brief_dir.name)
                    slug = str(meta.get("slug") or brief_id)
                    verify_cmd = meta.get("verify_cmd")
                    should_verify = bool(verify_cmd) and (
                        bool(args.run_verify)
                        or (args.status == "DONE" and not verify_skipped_reason)
                    )
            if (brief_dir / BRIEF_FILENAME).is_file() or meta.get("brief_path"):
                brief_entry_path = str(brief_dir / BRIEF_FILENAME)
            _validate_synced_repo_paths(
                eff, result_paths, brief_dir=brief_dir, enabled=True
            )
            if should_verify and verify_cmd:
                verify_rc, verify_log_text, _ = _execute_verify_for_record(
                    verify_cmd, meta, eff, args.verify_timeout, use_worktree=True
                )
                _atomic_write_text(log_file, verify_log_text)
                verify_log_path = str(log_file)
            if args.status == "DONE" and verify_rc is not None and verify_rc != 0:
                verify_failed = True
                _atomic_write_json(result_json_path, _build_fail_payload())
                done_marker_path.unlink(missing_ok=True)
            else:
                _atomic_write_json(result_json_path, _build_result_payload())
                _atomic_write_text(done_marker_path, f"{now_iso} {args.status}\n")

        sync_info = _run_in_branch_mr(
            eff,
            task_branch=task_branch,
            rel_task_dir=rel_task_dir,
            slug=slug,
            phase="record",
            write_fn=_write_branch_mr,
        )
        if verify_failed:
            return _build_verify_failed_output(sync_info), 1
        if eff.repo_path is not None:
            sync_hint = _sync_hint(eff.repo_path, eff.remote, task_branch)
    else:
        _validate_synced_repo_paths(
            eff, result_paths, brief_dir=brief_dir, enabled=will_sync_now
        )
        verified_base_sha: str | None = None
        if should_verify and verify_cmd:
            verify_rc, verify_log_text, verified_base_sha = _execute_verify_for_record(
                verify_cmd, meta, eff, args.verify_timeout, use_worktree=will_sync_now
            )
            _atomic_write_text(log_file, verify_log_text)
            verify_log_path = str(log_file)
        if args.status == "DONE" and verify_rc is not None and verify_rc != 0:
            fail_payload = _build_fail_payload()
            _atomic_write_json(result_json_path, fail_payload)
            done_marker_path.unlink(missing_ok=True)
            if will_sync_now and rel_task_dir:
                sync_info = _post_write_rebase_push(eff, rel_task_dir, slug, "record")
            return _build_verify_failed_output(sync_info), 1

        _atomic_write_json(result_json_path, _build_result_payload())
        _atomic_write_text(done_marker_path, f"{now_iso} {args.status}\n")
        if will_sync_now and rel_task_dir:
            sync_info = _post_write_rebase_push(
                eff,
                rel_task_dir,
                slug,
                "record",
                verified_base_sha=verified_base_sha if args.status == "DONE" else None,
                done_marker_path=done_marker_path,
            )
            if eff.repo_path is not None:
                sync_hint = _sync_hint(eff.repo_path, eff.remote, eff.branch)

    pointer = _compute_brief_pointer(
        eff,
        brief_dir=brief_dir,
        rel_task_dir=rel_task_dir,
        brief_path=brief_entry_path,
        sync_commit=sync_info["sync_commit"],
    )

    # 自动 reply_chain pop_last
    raw_chain = list(meta.get("reply_chain") or [])
    if raw_chain:
        callback_target = raw_chain[-1]
        remaining_reply_chain = raw_chain[:-1]
    else:
        callback_target = meta.get("from_key")
        remaining_reply_chain = []

    mr_display = _arg_opt(args, "mr") or sync_info["mr_url"]
    callback_message = _build_callback_message(
        brief_id=brief_id,
        status=args.status,
        summary=args.summary,
        paths=stored_result_paths,
        callback_target=callback_target,
        remaining_reply_chain=remaining_reply_chain,
        mr=mr_display,
        sync_commit=sync_info["sync_commit"],
        sync_hint=sync_hint,
        storage_mode=eff.storage_mode,
        repo_path=eff.repo_path,
    )

    out: dict = {
        "ok": True,
        "brief_id": brief_id,
        "pointer": pointer,
        "slug": slug,
        "status": args.status,
        "summary": args.summary,
        "paths": stored_result_paths,
        "verify_rc": verify_rc,
        "verify_log": verify_log_path,
        "verify_skipped_reason": verify_skipped_reason,
        "result_json_path": str(result_json_path),
        "done_marker_path": str(done_marker_path),
        "callback_target": callback_target,
        "remaining_reply_chain": remaining_reply_chain,
        "callback_message": callback_message,
        "spawn_bytes": len(callback_message.encode("utf-8")),
        **sync_info,
    }
    if len(args.summary) > SUMMARY_WARN_CHARS:
        out["warning"] = "summary_long_prefer_file"
    if sync_hint:
        out["sync_hint"] = sync_hint
    return out, 0


# ============================================================
# 子命令：inspect
# ============================================================


def _read_full_result_content(
    eff: EffectiveBriefConfig,
    *,
    brief_dir: Path,
    result_data: dict | None,
    git_ref: str | None = None,
    hit_rel_dir: str | None = None,
) -> str:
    """统一解析 ``inspect --full`` 目标文本，严格遵守记录的 ``@SHA`` 修订并兼容跨 clone 相对路径。"""
    if git_ref is not None and eff.repo_path is not None and hit_rel_dir:
        raw_md = _git_show_optional(eff.repo_path, git_ref, f"{hit_rel_dir}/{RESULT_MD_FILENAME}")
        if raw_md is not None:
            return raw_md
    else:
        local_default = brief_dir / RESULT_MD_FILENAME
        if local_default.is_file():
            return local_default.read_text(encoding="utf-8")

    if result_data:
        repo_root = eff.repo_path.resolve() if eff.repo_path is not None else None
        origin_repo_raw = result_data.get("repo_path")
        origin_repo_root = (
            Path(origin_repo_raw).expanduser().resolve()
            if isinstance(origin_repo_raw, str) and origin_repo_raw.strip()
            else None
        )
        raw_entries = result_data.get("path_entries")
        parsed_entries: list[tuple[str, str | None]] = []
        if isinstance(raw_entries, list) and raw_entries:
            for entry in raw_entries:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    sha_val = entry.get("sha")
                    parsed_entries.append(
                        (entry["path"], sha_val if isinstance(sha_val, str) and sha_val else None)
                    )
        else:
            for item in result_data.get("paths") or []:
                if isinstance(item, str):
                    parsed_entries.append(_split_stored_path_sha(item))

        def _full_rank(entry: tuple[str, str | None]) -> int:
            name = Path(entry[0]).name
            if name == RESULT_MD_FILENAME:
                return 0
            if name.lower().endswith(".md"):
                return 1
            return 2

        for p_str, explicit_sha in sorted(parsed_entries, key=_full_rank):
            p = Path(p_str).expanduser()

            rel_in_repo: str | None = None
            if not p.is_absolute():
                rel_in_repo = _normalize_rel_posix(p_str)
            else:
                p_res = p.resolve()
                if repo_root is not None and p_res.is_relative_to(repo_root) and p_res != repo_root:
                    rel_in_repo = p_res.relative_to(repo_root).as_posix()
                elif (
                    origin_repo_root is not None
                    and p_res.is_relative_to(origin_repo_root)
                    and p_res != origin_repo_root
                ):
                    rel_in_repo = p_res.relative_to(origin_repo_root).as_posix()

            # 带显式 @SHA 的指针必须严格从 Git 读取该修订，绝不静默回退到当前工作区文件
            if explicit_sha:
                if eff.repo_path is not None and rel_in_repo:
                    raw_cand = _git_show_optional(eff.repo_path, explicit_sha, rel_in_repo)
                    if raw_cand is not None:
                        return raw_cand
                if p.is_absolute():
                    p_abs = p.resolve()
                    search_dir = p_abs if p_abs.is_dir() else p_abs.parent
                    while not search_dir.is_dir() and search_dir != search_dir.parent:
                        search_dir = search_dir.parent
                    if search_dir.is_dir():
                        top_proc = _run_git(search_dir, "rev-parse", "--show-toplevel")
                        if top_proc.returncode == 0 and top_proc.stdout.strip():
                            other_repo = Path(top_proc.stdout.strip()).resolve()
                            if p_abs.is_relative_to(other_repo):
                                other_rel = p_abs.relative_to(other_repo).as_posix()
                                raw_cand = _git_show_optional(other_repo, explicit_sha, other_rel)
                                if raw_cand is not None:
                                    return raw_cand
                continue

            if git_ref is not None and eff.repo_path is not None and rel_in_repo:
                raw_cand = _git_show_optional(eff.repo_path, git_ref, rel_in_repo)
                if raw_cand is not None:
                    return raw_cand
            if eff.repo_path is not None and rel_in_repo:
                repo_file = eff.repo_path / rel_in_repo
                if repo_file.is_file():
                    return repo_file.read_text(encoding="utf-8")
            if p.is_absolute() or eff.repo_path is None:
                if p.is_file():
                    return p.read_text(encoding="utf-8")

    missing_loc = (
        f"{git_ref}:{hit_rel_dir}/{RESULT_MD_FILENAME}"
        if git_ref is not None and hit_rel_dir
        else str(brief_dir / RESULT_MD_FILENAME)
    )
    raise BriefError(
        "result_md_not_found",
        f"未找到 RESULT.md：{missing_loc}",
        exit_code=3,
    )


def _inspect(args: argparse.Namespace) -> dict | str:
    eff = _resolve_effective_config(args)
    force_sync = bool(getattr(args, "sync", False))
    did_pre_sync = False
    if eff.sync_mode == "rebase-push" or (
        eff.sync_mode == "auto"
        and eff.repo_path is not None
        and (force_sync or _brief_has_missing_local_sha(args.brief, eff))
    ):
        _pre_sync_rebase_push(eff, force=True)
        did_pre_sync = True

    branch_mr_hit: tuple[str, str, str, dict] | None = None
    try:
        brief_dir = _resolve_brief_dir(args.brief, eff)
    except BriefError as e:
        if (
            e.code == "brief_not_found"
            and eff.sync_mode == "auto"
            and eff.repo_path is not None
            and not did_pre_sync
        ):
            _pre_sync_rebase_push(eff, force=True)
            did_pre_sync = True
            brief_dir = _resolve_brief_dir(args.brief, eff)
        elif e.code == "brief_not_found" and eff.sync_mode == "branch-mr":
            branch_mr_hit = _find_branch_mr_meta(eff, args.brief)
            if branch_mr_hit is None:
                raise
        else:
            raise
    else:
        if (
            eff.sync_mode == "branch-mr"
            and eff.repo_path is not None
            and brief_dir.is_relative_to(eff.repo_path.resolve())
        ):
            rel_local = brief_dir.relative_to(eff.repo_path.resolve()).as_posix()
            st_local = _run_git(eff.repo_path, "status", "--porcelain", "--", rel_local)
            if st_local.returncode == 0 and not st_local.stdout.strip():
                remote_hit = _find_branch_mr_meta(eff, args.brief)
                if remote_hit is not None:
                    hit_br, hit_ref, _hit_rel, _hit_meta = remote_hit
                    if hit_ref.startswith(f"{eff.remote}/"):
                        cur_proc = _run_git(eff.repo_path, "rev-parse", "--abbrev-ref", "HEAD")
                        cur_br = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ""
                        anc = _run_git(eff.repo_path, "merge-base", "--is-ancestor", "HEAD", hit_ref)
                        if cur_br != hit_br or anc.returncode == 0:
                            branch_mr_hit = remote_hit

    if branch_mr_hit is not None:
        assert eff.repo_path is not None
        _, git_ref, hit_rel_dir, meta = branch_mr_hit
        brief_dir = (eff.repo_path / hit_rel_dir).resolve()
        meta_path = brief_dir / META_FILENAME
        result_json_path = brief_dir / RESULT_JSON_FILENAME

        raw_res = _git_show_optional(eff.repo_path, git_ref, f"{hit_rel_dir}/{RESULT_JSON_FILENAME}")
        result_data: dict | None = None
        if raw_res is not None:
            try:
                result_data = json.loads(raw_res)
            except json.JSONDecodeError as err:
                raise BriefError("invalid_result", f"RESULT.json 解析失败：{err}", exit_code=1) from err
        done_exists = _git_show_optional(eff.repo_path, git_ref, f"{hit_rel_dir}/{DONE_FILENAME}") is not None
        if args.full:
            return _read_full_result_content(
                eff,
                brief_dir=brief_dir,
                result_data=result_data,
                git_ref=git_ref,
                hit_rel_dir=hit_rel_dir,
            )
    else:
        meta_path = brief_dir / META_FILENAME
        if not meta_path.is_file():
            raise BriefError("brief_not_found", f"缺少 meta.json：{meta_path}", exit_code=3)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise BriefError("invalid_meta", f"meta.json 解析失败：{e}", exit_code=1) from e

        result_json_path = brief_dir / RESULT_JSON_FILENAME
        done_exists = (brief_dir / DONE_FILENAME).is_file()

        meta_host_raw = meta.get("host")
        is_cross_host_meta = bool(meta.get("cross_host")) or bool(
            meta_host_raw and _normalize_host(str(meta_host_raw)) != eff.host
        )
        if (
            eff.sync_mode == "auto"
            and eff.repo_path is not None
            and not did_pre_sync
            and not done_exists
            and is_cross_host_meta
        ):
            _pre_sync_rebase_push(eff, force=True)
            did_pre_sync = True
            if meta_path.is_file():
                try:
                    refreshed_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as e:
                    raise BriefError("invalid_meta", f"meta.json 解析失败：{e}", exit_code=1) from e
                if isinstance(refreshed_meta, dict):
                    meta = refreshed_meta
            done_exists = (brief_dir / DONE_FILENAME).is_file()

        result_data = None
        if result_json_path.is_file():
            try:
                result_data = json.loads(result_json_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as e:
                raise BriefError("invalid_result", f"RESULT.json 解析失败：{e}", exit_code=1) from e

        if args.full:
            return _read_full_result_content(
                eff,
                brief_dir=brief_dir,
                result_data=result_data,
            )

    meta_paths = list(meta.get("paths") or [])
    result_paths = list((result_data or {}).get("paths") or [])
    merged_paths: list[str] = []
    for item in [*result_paths, *meta_paths]:
        if item not in merged_paths:
            merged_paths.append(item)

    return {
        "ok": True,
        "brief_id": meta.get("brief_id") or brief_dir.name,
        "slug": meta.get("slug"),
        "role": meta.get("role"),
        "host": (result_data or {}).get("host") or meta.get("host"),
        "origin_host": meta.get("host"),
        "storage_mode": meta.get("storage_mode"),
        "sync_mode": eff.sync_mode,
        "sync_branch": meta.get("sync_branch"),
        "status": (result_data or {}).get("status") or "PENDING",
        "summary": (result_data or {}).get("summary") or meta.get("summary"),
        "paths": merged_paths,
        "result_paths": result_paths,
        "brief_paths": meta_paths,
        "verify_rc": (result_data or {}).get("verify_rc"),
        "commit": (result_data or {}).get("commit"),
        "mr": (result_data or {}).get("mr"),
        "done": done_exists,
        "brief_dir": str(brief_dir),
        "meta_json_path": str(meta_path),
        "result_json_path": str(result_json_path),
    }


# ============================================================
# 子命令：sync（定期批量变基上传本机积压 brief）
# ============================================================


def _parse_porcelain_z_paths(raw: bytes) -> list[str]:
    tokens = raw.split(b"\x00")
    paths: list[str] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path1 = entry[3:].decode("utf-8", "surrogateescape")
        if path1:
            paths.append(path1)
        if b"R" in xy or b"C" in xy:
            if i < len(tokens):
                path2 = tokens[i].decode("utf-8", "surrogateescape")
                i += 1
                if path2:
                    paths.append(path2)
    return paths


def _load_brief_meta_for_sync(
    repo: Path, rel_dir: str, *, wt_root: Path | None = None
) -> dict | None:
    repo_root = repo.resolve()
    meta_file = repo_root / rel_dir / META_FILENAME
    raw_text: str | None = None
    if meta_file.is_file():
        try:
            raw_text = meta_file.read_text(encoding="utf-8")
        except OSError:
            return None
    else:
        wt = wt_root or _get_git_toplevel(repo_root)
        wt_meta_rel = (repo_root / rel_dir / META_FILENAME).relative_to(wt).as_posix()
        raw_text = _git_show_optional(wt, "HEAD", wt_meta_rel)
    if raw_text is None:
        return None
    try:
        obj = json.loads(raw_text)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    if "brief_id" not in obj and "schema_version" not in obj:
        return None
    return obj


def _brief_dirs_from_changed_wt_paths(
    wt: Path,
    repo_root: Path,
    changed_paths: list[str],
    *,
    host: str,
    all_hosts: bool,
) -> tuple[list[str], list[str]]:
    found: dict[str, dict] = {}
    for wt_rel in changed_paths:
        abs_p = (wt / wt_rel).resolve()
        if not abs_p.is_relative_to(repo_root) or abs_p == repo_root:
            continue
        repo_rel = abs_p.relative_to(repo_root).as_posix()
        cur = Path(repo_rel).parent
        while True:
            cur_str = cur.as_posix()
            if not cur_str or cur_str == ".":
                break
            if cur_str in found:
                break
            meta = _load_brief_meta_for_sync(repo_root, cur_str, wt_root=wt)
            if meta is not None:
                found[cur_str] = meta
                break
            parent = cur.parent
            if parent == cur:
                break
            cur = parent

    pending_dirs: list[str] = []
    brief_ids: list[str] = []
    for rel_dir in sorted(found):
        meta = found[rel_dir]
        if not all_hosts:
            raw_host = meta.get("host")
            if not raw_host or _normalize_host(str(raw_host)) != host:
                continue
        pending_dirs.append(rel_dir)
        brief_ids.append(str(meta.get("brief_id") or Path(rel_dir).name))
    return pending_dirs, brief_ids


def _collect_pending_brief_dirs(
    repo: Path, *, host: str, all_hosts: bool, wt_root: Path | None = None
) -> tuple[list[str], list[str]]:
    repo_root = repo.resolve()
    wt = wt_root or _get_git_toplevel(repo_root)
    status_proc = subprocess.run(
        ["git", "-C", str(wt), "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True,
        check=False,
    )
    if status_proc.returncode != 0:
        err = (
            status_proc.stderr.decode("utf-8", "replace").strip()
            or status_proc.stdout.decode("utf-8", "replace").strip()
            or f"exit={status_proc.returncode}"
        )
        raise BriefError("git_sync_failed", f"git status 失败：{err}", exit_code=1)

    changed_paths = _parse_porcelain_z_paths(status_proc.stdout)
    return _brief_dirs_from_changed_wt_paths(
        wt, repo_root, changed_paths, host=host, all_hosts=all_hosts
    )


def _extract_obj_path_entries(
    obj: dict | None, *, repo: Path | None = None
) -> list[tuple[str, str | None]]:
    if not isinstance(obj, dict):
        return []
    raw_entries = obj.get("path_entries")
    if isinstance(raw_entries, list) and raw_entries:
        out: list[tuple[str, str | None]] = []
        for entry in raw_entries:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                sha_val = entry.get("sha")
                out.append(
                    (
                        entry["path"],
                        sha_val if isinstance(sha_val, str) and sha_val else None,
                    )
                )
        return out
    out = []
    for item in obj.get("paths") or []:
        if not isinstance(item, str) or not item:
            continue
        p = Path(item).expanduser()
        if p.is_absolute():
            if p.exists():
                out.append((item, None))
                continue
        elif repo is not None and (repo / item).exists():
            out.append((item, None))
            continue
        out.append(_split_stored_path_sha(item))
    return out


def _extract_entries_for_sync_validation(
    meta: dict | None, result_data: dict | None, *, repo: Path | None = None
) -> list[tuple[str, str | None]]:
    return [
        *_extract_obj_path_entries(meta, repo=repo),
        *_extract_obj_path_entries(result_data, repo=repo),
    ]


def _read_optional_json_dict(path: Path, error_code: str) -> dict | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise BriefError(error_code, f"{path.name} 解析失败：{e}", exit_code=1) from e
    return obj if isinstance(obj, dict) else None


def _reverify_pending_done_tasks(
    eff: EffectiveBriefConfig,
    wt_root: Path,
    repo: Path,
    pending_dirs: list[str],
    verify_timeout: int,
) -> tuple[list[str], str | None, int, bool, list[str]]:
    """在干净的 ``HEAD`` 修订上复验所有被测目录位于 ``wt_root`` 内的待发布 ``DONE`` 任务。

    返回 ``(failed_briefs, verified_head_sha, passing_verified_count, verified_unborn, touched_rel_dirs)``。
    """
    candidates: list[tuple[str, Path, dict, dict, str, Path]] = []
    for rel_dir in pending_dirs:
        brief_dir = (repo / rel_dir).resolve()
        done_file = brief_dir / DONE_FILENAME
        if not done_file.is_file():
            continue
        meta = _read_optional_json_dict(brief_dir / META_FILENAME, "invalid_meta")
        result_data = _read_optional_json_dict(
            brief_dir / RESULT_JSON_FILENAME, "invalid_result"
        )
        if not meta or not result_data:
            continue
        if result_data.get("status") != "DONE":
            continue
        verify_cmd = meta.get("verify_cmd")
        if not isinstance(verify_cmd, str) or not verify_cmd.strip():
            continue
        if result_data.get("verify_skipped_reason"):
            continue
        verify_cwd = _resolve_verify_cwd(meta, eff).resolve()
        if not verify_cwd.is_relative_to(wt_root):
            continue
        candidates.append((rel_dir, brief_dir, meta, result_data, verify_cmd, verify_cwd))

    if not candidates:
        return [], None, 0, False, []

    head_proc = _run_git(wt_root, "rev-parse", "--verify", "--quiet", "HEAD")
    has_head = head_proc.returncode == 0
    verified_head_sha = (
        _run_git(wt_root, "rev-parse", "HEAD").stdout.strip() if has_head else None
    )
    failed_briefs: list[str] = []
    touched_rel_dirs: list[str] = []
    passing_count = 0
    for rel_dir, brief_dir, meta, result_data, verify_cmd, verify_cwd in candidates:
        tmp_wt = Path(
            tempfile.mkdtemp(
                prefix="npc-brief-sync-verify-" if has_head else "npc-brief-sync-verify-empty-"
            )
        )
        try:
            if has_head:
                add_wt = _run_git(wt_root, "worktree", "add", "--detach", str(tmp_wt), "HEAD")
                if add_wt.returncode != 0:
                    raise BriefError(
                        "git_sync_failed",
                        f"创建干净复验 worktree 失败：{_git_err_detail(add_wt)}",
                        exit_code=1,
                    )
            rel_cwd = verify_cwd.relative_to(wt_root)
            clean_cwd = (tmp_wt / rel_cwd) if (tmp_wt / rel_cwd).is_dir() else tmp_wt
            rc, log_text = _execute_verify_cmd(verify_cmd, clean_cwd, verify_timeout)
            log_file = brief_dir / VERIFY_LOG_FILENAME
            _atomic_write_text(log_file, log_text)
            touched_rel_dirs.append(rel_dir)
            if rc != 0:
                fail_payload = {
                    **result_data,
                    "status": "VERIFY_FAILED",
                    "requested_status": "DONE",
                    "verify_rc": rc,
                    "verify_log": str(log_file),
                }
                _atomic_write_json(brief_dir / RESULT_JSON_FILENAME, fail_payload)
                (brief_dir / DONE_FILENAME).unlink(missing_ok=True)
                failed_briefs.append(str(meta.get("brief_id") or Path(rel_dir).name))
            else:
                updated_payload = {
                    **result_data,
                    "verify_rc": 0,
                    "verify_log": str(log_file),
                }
                _atomic_write_json(brief_dir / RESULT_JSON_FILENAME, updated_payload)
                passing_count += 1
        finally:
            if has_head:
                _run_git(wt_root, "worktree", "remove", "--force", str(tmp_wt))
            shutil.rmtree(tmp_wt, ignore_errors=True)

    verified_unborn = (not has_head) and passing_count > 0
    return failed_briefs, verified_head_sha, passing_count, verified_unborn, touched_rel_dirs


def _sync(args: argparse.Namespace) -> tuple[dict, int]:
    eff = _resolve_effective_config(args)
    repo = _validate_git_repo_path(eff.repo_path, sync_mode=eff.sync_mode).resolve()
    wt_root = _get_git_toplevel(repo)
    _ensure_on_target_branch(repo, eff.branch)

    all_hosts = bool(getattr(args, "all_hosts", False))
    dry_run = bool(getattr(args, "dry_run", False))
    verify_timeout = int(getattr(args, "verify_timeout", 300) or 300)

    if dry_run:
        pending_dirs, brief_ids = _collect_pending_brief_dirs(
            repo, host=eff.host, all_hosts=all_hosts, wt_root=wt_root
        )
        return (
            {
                "ok": True,
                "dry_run": True,
                "host": eff.host,
                "repo_path": str(repo),
                "pending_count": len(pending_dirs),
                "pending_dirs": pending_dirs,
                "pending_briefs": brief_ids,
                "synced": False,
            },
            0,
        )

    # 1. 先 fetch + pull --rebase --autostash，使本地 HEAD 先包含远端最新代码
    unpushed_dirs_after_pull: list[str] = []
    has_remote_branch = _fetch_remote_branch(repo, eff.remote, eff.branch)
    if has_remote_branch:
        rem_ref = f"refs/remotes/{eff.remote}/{eff.branch}"
        has_head_before_pull = (
            _run_git(wt_root, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0
        )
        rem_was_ancestor = True
        pre_unpushed_dirs: list[str] = []
        if has_head_before_pull:
            rem_was_ancestor = (
                _run_git(wt_root, "merge-base", "--is-ancestor", rem_ref, "HEAD").returncode
                == 0
            )
            if not rem_was_ancestor:
                diff_proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(wt_root),
                        "diff",
                        "--name-only",
                        "-z",
                        f"{rem_ref}..HEAD",
                    ],
                    capture_output=True,
                    check=False,
                )
                if diff_proc.returncode == 0 and diff_proc.stdout:
                    wt_paths = [
                        tok.decode("utf-8", "surrogateescape")
                        for tok in diff_proc.stdout.split(b"\x00")
                        if tok
                    ]
                    pre_unpushed_dirs, _ = _brief_dirs_from_changed_wt_paths(
                        wt_root,
                        repo,
                        wt_paths,
                        host=eff.host,
                        all_hosts=all_hosts,
                    )

        pull_proc = _run_git(
            wt_root, "pull", "--rebase", "--autostash", eff.remote, eff.branch
        )
        if pull_proc.returncode != 0:
            _abort_rebase_if_in_progress(wt_root)
            raise BriefError(
                "git_sync_failed",
                f"git pull --rebase --autostash {eff.remote} {eff.branch} 失败：{_git_err_detail(pull_proc)}",
                exit_code=1,
            )
        if not rem_was_ancestor and pre_unpushed_dirs:
            unpushed_dirs_after_pull = pre_unpushed_dirs

    _ensure_on_target_branch(repo, eff.branch)
    pending_dirs, brief_ids = _collect_pending_brief_dirs(
        repo, host=eff.host, all_hosts=all_hosts, wt_root=wt_root
    )

    # 2. 发布前校验 pending brief 引用的仓内外部文件均已干净提交
    for rel_dir in pending_dirs:
        brief_dir = (repo / rel_dir).resolve()
        meta = _read_optional_json_dict(brief_dir / META_FILENAME, "invalid_meta")
        result_data = _read_optional_json_dict(
            brief_dir / RESULT_JSON_FILENAME, "invalid_result"
        )
        ref_entries = _extract_entries_for_sync_validation(meta, result_data, repo=repo)
        _validate_git_path_entries(
            wt_root,
            repo,
            ref_entries,
            brief_root=brief_dir,
            include_wt_root=True,
            resolve_relative_to_repo=True,
        )

    # 3. 在干净 HEAD 修订上复验延迟 DONE 任务（含本次 pull --rebase 合入新代码的未推送 DONE）
    verify_dirs = sorted(set(pending_dirs) | set(unpushed_dirs_after_pull))
    (
        failed_briefs,
        verified_head_sha,
        passing_verified_count,
        verified_unborn,
        touched_rel_dirs,
    ) = _reverify_pending_done_tasks(eff, wt_root, repo, verify_dirs, verify_timeout)
    if touched_rel_dirs:
        pending_set = set(pending_dirs)
        for rel_dir in touched_rel_dirs:
            if rel_dir not in pending_set:
                pending_dirs.append(rel_dir)
                pending_set.add(rel_dir)
                meta = _read_optional_json_dict(repo / rel_dir / META_FILENAME, "invalid_meta")
                brief_ids.append(
                    str((meta or {}).get("brief_id") or Path(rel_dir).name)
                )
        pending_dirs.sort()

    # 4. 批量提交 pending_dirs（复验失败的任务已改写为 VERIFY_FAILED 并移除 DONE）
    created_commit = False
    if pending_dirs:
        add_proc = _run_git(repo, "add", "-A", "--", *pending_dirs)
        if add_proc.returncode != 0:
            raise BriefError(
                "git_sync_failed",
                f"git add -A 失败：{_git_err_detail(add_proc)}",
                exit_code=1,
            )
        diff_proc = _run_git(repo, "diff", "--cached", "--quiet", "--", *pending_dirs)
        if diff_proc.returncode == 1:
            msg = f"task({eff.host}): batch sync {len(pending_dirs)} brief(s)"
            commit_proc = _run_git(
                repo, "commit", "--only", "-m", msg, "--", *pending_dirs
            )
            if commit_proc.returncode != 0:
                raise BriefError(
                    "git_sync_failed",
                    f"git commit --only 失败：{_git_err_detail(commit_proc)}",
                    exit_code=1,
                )
            created_commit = True
        elif diff_proc.returncode != 0:
            raise BriefError(
                "git_sync_failed",
                f"git diff --cached 失败：{_git_err_detail(diff_proc)}",
                exit_code=1,
            )

    push_refspec = f"refs/heads/{eff.branch}:refs/heads/{eff.branch}"
    pushed = False
    last_err = ""
    for attempt in range(2):
        _ensure_on_target_branch(repo, eff.branch)
        has_remote_branch = _fetch_remote_branch(repo, eff.remote, eff.branch)
        if has_remote_branch and passing_verified_count > 0:
            if verified_unborn:
                if created_commit:
                    _run_git(wt_root, "update-ref", "-d", f"refs/heads/{eff.branch}")
                raise BriefError(
                    "verify_base_changed",
                    f"空仓复验后远端 {eff.remote}/{eff.branch} 已出现新分支，拒绝发布未基于远端复验的 DONE，请重新执行 npc brief sync",
                    exit_code=1,
                )
            if verified_head_sha:
                rem_proc = _run_git(
                    wt_root, "rev-parse", f"refs/remotes/{eff.remote}/{eff.branch}"
                )
                rem_sha = rem_proc.stdout.strip() if rem_proc.returncode == 0 else ""
                if rem_sha:
                    anc = _run_git(
                        wt_root, "merge-base", "--is-ancestor", rem_sha, verified_head_sha
                    )
                    if anc.returncode != 0:
                        if created_commit:
                            _run_git(wt_root, "reset", "--mixed", verified_head_sha)
                        raise BriefError(
                            "verify_base_changed",
                            f"复验后远端 {eff.remote}/{eff.branch} 已推进至未参与复验的提交 {rem_sha[:8]}（已复验 HEAD {verified_head_sha[:8]}），拒绝发布未复验的 DONE，请重新执行 npc brief sync",
                            exit_code=1,
                        )
        if has_remote_branch:
            pull_proc = _run_git(
                wt_root, "pull", "--rebase", "--autostash", eff.remote, eff.branch
            )
            if pull_proc.returncode != 0:
                _abort_rebase_if_in_progress(wt_root)
                raise BriefError(
                    "git_sync_failed",
                    f"git pull --rebase --autostash {eff.remote} {eff.branch} 失败：{_git_err_detail(pull_proc)}",
                    exit_code=1,
                )

        has_head = _run_git(wt_root, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0
        need_push = False
        if has_remote_branch and has_head:
            cnt_proc = _run_git(
                wt_root,
                "rev-list",
                "--count",
                f"refs/remotes/{eff.remote}/{eff.branch}..HEAD",
            )
            if cnt_proc.returncode != 0:
                raise BriefError(
                    "git_sync_failed",
                    f"git rev-list 失败：{_git_err_detail(cnt_proc)}",
                    exit_code=1,
                )
            ahead = int((cnt_proc.stdout or "0").strip() or "0")
            need_push = ahead > 0
        elif not has_remote_branch and has_head:
            need_push = True

        if not need_push:
            break

        push_proc = _run_git(wt_root, "push", eff.remote, push_refspec)
        if push_proc.returncode == 0:
            pushed = True
            break
        last_err = _git_err_detail(push_proc)
        if attempt == 0:
            continue
        raise BriefError(
            "git_sync_failed",
            f"git push {eff.remote} {push_refspec} 失败（已重试）：{last_err}",
            exit_code=1,
        )

    sha = _short_head(repo) if pushed else None
    if failed_briefs:
        return (
            {
                "ok": False,
                "error": "verify_failed",
                "message": f"{len(failed_briefs)} 个延迟 DONE 任务在干净修订上复验失败，已改写为 VERIFY_FAILED 并移除 DONE",
                "failed_briefs": failed_briefs,
                "dry_run": False,
                "host": eff.host,
                "repo_path": str(repo),
                "pulled": has_remote_branch,
                "synced": pushed,
                "pending_count": len(pending_dirs),
                "synced_briefs": brief_ids,
                "sync_commit": sha,
                "sync_branch": eff.branch,
            },
            1,
        )
    return (
        {
            "ok": True,
            "dry_run": False,
            "host": eff.host,
            "repo_path": str(repo),
            "pulled": has_remote_branch,
            "synced": pushed,
            "pending_count": len(pending_dirs),
            "synced_briefs": brief_ids,
            "sync_commit": sha,
            "sync_branch": eff.branch,
        },
        0,
    )


# ============================================================
# CLI 入口
# ============================================================


def cli_pack(args: argparse.Namespace) -> None:
    try:
        _io.emit(_pack(args))
    except BriefError as e:
        _io.emit_error(e.code, e.message, exit_code=e.exit_code)


def cli_record(args: argparse.Namespace) -> None:
    try:
        payload, code = _record(args)
        if code == 0:
            _io.emit(payload)
        else:
            sys.stdout.write(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sys.stdout.flush()
            sys.exit(code)
    except BriefError as e:
        _io.emit_error(e.code, e.message, exit_code=e.exit_code)


def cli_inspect(args: argparse.Namespace) -> None:
    try:
        res = _inspect(args)
        if isinstance(res, str):
            sys.stdout.write(res)
            sys.stdout.flush()
        else:
            _io.emit(res)
    except BriefError as e:
        _io.emit_error(e.code, e.message, exit_code=e.exit_code)


def cli_sync(args: argparse.Namespace) -> None:
    try:
        payload, code = _sync(args)
        if code == 0:
            _io.emit(payload)
        else:
            sys.stdout.write(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sys.stdout.flush()
            sys.exit(code)
    except BriefError as e:
        _io.emit_error(e.code, e.message, exit_code=e.exit_code)
