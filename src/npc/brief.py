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

from . import _io, brief_ov, config as _config, experience, goal as _goal, hosts as _hosts, paths as _paths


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
        raise BriefError("invalid_sync_config", f"sync_mode={sync_mode!r} 需要配置 repo_path", exit_code=2)
    if not repo_path.is_dir():
        raise BriefError("invalid_sync_config", f"repo_path 不存在或不是目录：{repo_path}", exit_code=2)
    chk = _run_git(repo_path, "rev-parse", "--is-inside-work-tree")
    if chk.returncode != 0 or chk.stdout.strip() != "true":
        raise BriefError("invalid_sync_config", f"repo_path 不是有效的 git 工作树：{repo_path}", exit_code=2)
    return repo_path


def _resolve_effective_config(
    args: argparse.Namespace, *, inherit_subagent_sync: bool = False
) -> EffectiveBriefConfig:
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

    explicit_task_log = _arg_opt(args, "task_log_dir")
    if explicit_task_log:
        local_briefs_root = (Path(explicit_task_log).expanduser().resolve() / "briefs")
    else:
        local_briefs_root = (_paths.task_log_dir_for(proj_root) / "briefs").resolve()

    raw_mode = _arg_opt(args, "mode")
    is_subagent_pack = (
        raw_mode == "subagent"
        or (raw_mode == "auto" and not _arg_opt(args, "to_key") and bool(_arg_opt(args, "project")))
    )
    explicit_sync_choice = (
        _arg_opt(args, "sync_mode") is not None
        or _env_opt(ENV_SYNC_MODE) is not None
        or bool(getattr(args, "sync", False))
    )
    inherited_subagent_none = False
    if inherit_subagent_sync and not explicit_sync_choice:
        peeked = _peek_local_meta_for_record(
            _arg_opt(args, "brief") or "",
            repo_path=repo_path,
            local_briefs_root=local_briefs_root,
            preferred_host=host,
        )
        if peeked and peeked.get("mode") == "subagent" and peeked.get("sync_mode") == "none":
            inherited_subagent_none = True

    if (is_subagent_pack and not explicit_sync_choice) or inherited_subagent_none:
        sync_mode = "none"
    else:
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

    if repo_path is not None:
        storage_root = repo_path
        storage_mode = "repo"
    else:
        storage_root = local_briefs_root
        storage_mode = "local"

    if getattr(args, "sync", False):
        if sync_mode == "none":
            raise BriefError("conflicting_args", "--sync 不能与 sync_mode='none' 同时使用", exit_code=2)
        if repo_path is None:
            raise BriefError("invalid_sync_config", "--sync 需要配置 repo_path", exit_code=2)

    if sync_mode in ("rebase-push", "branch-mr") or (sync_mode == "auto" and repo_path is not None):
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
    """校验当前检出分支严格等于 ``target_branch``（兼容空仓 unborn HEAD）。"""
    proc = _run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    if proc.returncode == 0:
        cur = proc.stdout.strip()
    elif _run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0:
        cur = "HEAD"
    else:
        raise BriefError("git_sync_failed", f"无法读取当前检出分支：{_git_err_detail(proc)}", exit_code=1)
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


def _enforce_verified_base_unchanged(
    repo: Path,
    remote: str,
    branch: str,
    verified_base_sha: str,
    *,
    rollback_commit: bool = False,
    done_marker_path: Path | None = None,
) -> bool:
    """校验远端分支 tip 仍是 ``verified_base_sha`` 的祖先；返回是否存在远端分支。"""
    has_remote = _fetch_remote_branch(repo, remote, branch)
    if not (has_remote and verified_base_sha):
        return has_remote
    rem_proc = _run_git(repo, "rev-parse", f"refs/remotes/{remote}/{branch}")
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
                f"校验后远端 {remote}/{branch} 已推进至未参与校验的提交 {rem_sha[:8]}（已校验 HEAD {verified_base_sha[:8]}），拒绝发布未复验的 DONE，请重新执行 record",
                exit_code=1,
            )
    return has_remote


def _brief_sync_lock_path(repo: Path) -> Path:
    try:
        info = _git_worktree_info(repo)
        if info is not None:
            return info[1] / "npc-brief-sync.lock"
    except Exception:
        pass
    try:
        proc = _run_git(repo, "rev-parse", "--git-common-dir")
        if proc.returncode == 0 and proc.stdout.strip():
            common_raw = Path(proc.stdout.strip())
            common_dir = (
                common_raw.resolve()
                if common_raw.is_absolute()
                else (repo / common_raw).resolve()
            )
            return common_dir / "npc-brief-sync.lock"
    except Exception:
        pass
    return Path(tempfile.gettempdir()) / f"npc-brief-sync-{hash(repo)!s}.lock"


def _rollback_failed_brief_git_sync(
    repo: Path,
    *,
    verified_base_sha: str | None = None,
    head_before_commit: str | None = None,
    done_marker_path: Path | None = None,
) -> None:
    """与 ``_post_write_rebase_push`` 失败路径一致：回滚本次同步提交并移除 DONE。"""
    reset_to = (verified_base_sha or "").strip() or (head_before_commit or "").strip() or None
    if reset_to:
        _run_git(repo, "reset", "--mixed", reset_to)
    if done_marker_path is not None:
        done_marker_path.unlink(missing_ok=True)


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
        if not verified_base_sha:
            return _fetch_remote_branch(repo, eff.remote, eff.branch)
        return _enforce_verified_base_unchanged(
            repo,
            eff.remote,
            eff.branch,
            verified_base_sha,
            rollback_commit=rollback_commit,
            done_marker_path=done_marker_path,
        )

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


def _build_task_id(slug: str, from_key: str | None, now: datetime, *, host_fallback: str = "local") -> str:
    ts = now.strftime("%Y%m%d-%H%M%S")
    from_part = _sanitize_token(from_key, fallback=_sanitize_token(host_fallback, fallback="local"))
    rand4 = secrets.token_hex(2)
    return f"{ts}-{from_part}-{slug}-{rand4}"


def _compute_brief_pointer(
    eff: EffectiveBriefConfig, brief_dir: Path, rel_task_dir: str | None, brief_path: str | None, sync_commit: str | None
) -> str:
    entry = BRIEF_FILENAME if brief_path else META_FILENAME
    if eff.storage_mode == "repo" and rel_task_dir:
        rel = f"{rel_task_dir.rstrip('/')}/{entry}"
        return f"{rel}@{sync_commit}" if sync_commit else rel
    return str(Path(brief_path) if brief_path else (brief_dir / entry))


def _brief_has_missing_local_sha(brief_arg: str, eff: EffectiveBriefConfig) -> bool:
    if eff.repo_path is None:
        return False
    _, sha = _strip_brief_sha_suffix((brief_arg or "").strip())
    return bool(sha) and _run_git(eff.repo_path, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0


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


def _extract_ov_brief_id(brief_arg: str) -> str:
    raw = (brief_arg or "").strip()
    if not raw:
        raise BriefError("invalid_brief_id", "--brief 不能为空", exit_code=2)
    norm = raw.replace("\\", "/")
    if any(seg == ".." for seg in norm.split("/")):
        raise BriefError(
            "invalid_brief_id",
            f"--brief 非法路径（禁止 '..' 段）：{raw!r}",
            exit_code=2,
        )
    if norm.endswith("/."):
        raise BriefError(
            "invalid_brief_id",
            f"--brief 非法路径：{raw!r}",
            exit_code=2,
        )
    brief_id = raw.split("@", 1)[0].strip()
    if "/" in brief_id or brief_id.endswith(".json") or brief_id.endswith(".md"):
        brief_id = Path(brief_arg).parent.name
    return _validate_bare_task_id(brief_id)


def _local_brief_dest_dir(brief_id: str, eff: EffectiveBriefConfig) -> Path:
    validated = _validate_bare_task_id(brief_id)
    root = eff.local_briefs_root.resolve()
    dest = (eff.local_briefs_root / validated).resolve()
    if not dest.is_relative_to(root):
        raise BriefError("invalid_brief_id", f"--brief 路径越界：{brief_id!r}", exit_code=2)
    return dest


def _find_cross_proj_brief_dir(local_briefs_root: Path, task_id: str) -> Path | None:
    try:
        bare = _validate_bare_task_id(task_id)
    except BriefError:
        return None
    root_parent = local_briefs_root.parent.parent
    if not root_parent.is_dir():
        return None
    for cand in sorted(root_parent.glob(f"*/briefs/{bare}")):
        if (cand / META_FILENAME).is_file():
            resolved = cand.resolve()
            try:
                if resolved.is_relative_to(root_parent.resolve()):
                    return resolved
            except ValueError:
                continue
    return None


def _validate_safe_attachment_basename(name: str) -> str:
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or ".." in name
    ):
        raise BriefError(
            "invalid_attachment_name",
            f"非法附件名：{name!r}",
            exit_code=2,
        )
    return name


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

    cross_hit = _find_cross_proj_brief_dir(eff.local_briefs_root, task_id)
    if cross_hit is not None:
        return cross_hit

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
            display_paths.append(item)
        lines.append(f"paths: {', '.join(display_paths)}")
    if mr_url:
        lines.append(f"mr_url: {mr_url}")
    if sync_hint:
        lines.append(f"sync: {sync_hint}")
    return "\n".join(lines)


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
    active = eff.sync_mode in ("rebase-push", "branch-mr") if enabled is None else enabled
    if not active or eff.repo_path is None or not raw_paths:
        return
    repo_root = eff.repo_path.resolve()
    brief_root = brief_dir.resolve()
    errors: list[str] = []

    for item in raw_paths:
        p_str, explicit_sha = _split_path_sha(item)
        p = Path(p_str).expanduser()
        p_res = p.resolve() if p.is_absolute() else (Path.cwd() / p).resolve()
        if not p_res.is_relative_to(repo_root) or p_res == repo_root:
            continue
        if p_res.is_relative_to(brief_root):
            continue

        rel = p_res.relative_to(repo_root).as_posix()
        if explicit_sha:
            cat_proc = _run_git(repo_root, "cat-file", "-e", f"{explicit_sha}:{rel}")
            if cat_proc.returncode != 0:
                errors.append(f"{rel}@{explicit_sha}: 文件在该提交中不存在")
                continue
            anc_proc = _run_git(repo_root, "merge-base", "--is-ancestor", explicit_sha, "HEAD")
            if anc_proc.returncode != 0:
                errors.append(f"{rel}@{explicit_sha}: 提交不在当前同步历史中")
                continue
            continue

        if not p_res.exists():
            errors.append(f"{rel}: 文件不存在")
            continue
        head_proc = _run_git(repo_root, "cat-file", "-e", f"HEAD:{rel}")
        if head_proc.returncode != 0:
            errors.append(f"{rel}: 未提交到当前同步分支，无法标注同步 SHA")
            continue
        st_proc = _run_git(repo_root, "status", "--porcelain", "--", rel)
        if st_proc.stdout.strip():
            errors.append(f"{rel}: 存在未提交修改，无法标注同步 SHA")
            continue

    if errors:
        raise BriefError(
            "unsynced_repo_path",
            f"同步仓内 --path 校验失败：{'；'.join(errors)}",
            exit_code=2,
        )


def _resolve_pack_mode(args: argparse.Namespace) -> str:
    raw_mode = _arg_opt(args, "mode") or "auto"
    if raw_mode not in ("auto", "subagent", "thread"):
        raise BriefError(
            "invalid_mode",
            f"不支持的 --mode：{raw_mode!r}（可选 auto/subagent/thread）",
            exit_code=2,
        )
    if raw_mode != "auto":
        return raw_mode
    if _arg_opt(args, "to_key"):
        return "thread"
    if _arg_opt(args, "project"):
        return "subagent"
    return "thread"


def _render_goal_header_md(goal: dict, node: dict | None) -> str:
    """把项目目标、硬红线、前提假设与停步条件渲染到 BRIEF.md 顶部。"""
    redlines = [f"  - {r}" for r in (goal.get("redlines") or [])] or ["  - （无）"]
    node_assumes = set((node or {}).get("assumes") or [])
    assumption_lines: list[str] = []
    seen_ids: set[str] = set()
    all_assumptions = list(goal.get("assumptions") or [])
    ordered = [a for a in all_assumptions if a.get("id") in node_assumes] + [
        a for a in all_assumptions if a.get("id") not in node_assumes
    ]
    for item in ordered:
        aid = str(item.get("id") or "")
        seen_ids.add(aid)
        tag = "[节点关联] " if aid in node_assumes else ""
        text = str(item.get("text") or "").strip()
        stop_if = str(item.get("stop_if") or "").strip()
        suffix = f"（停步条件：{stop_if}）" if stop_if else ""
        assumption_lines.append(f"  - {tag}`{aid}`：{text}{suffix}")
    for aid in sorted(node_assumes - seen_ids):
        assumption_lines.append(f"  - [节点关联] `{aid}`：（目标卡未定义详情）")
    if not assumption_lines:
        assumption_lines.append("  - （无）")

    lines = [
        "## 项目目标与停步条件",
        "",
        f"- **项目**：`{goal.get('project')}`",
        f"- **目标版本**：`v{goal.get('goal_rev')}`",
    ]
    if node:
        lines.append(f"- **节点**：`{node.get('id')}`（{node.get('title') or node.get('id')}）")
    lines.extend(
        [
            f"- **核心目标**：{goal.get('intent') or ''}",
            "- **硬红线**：",
            *redlines,
            "- **前提假设与停步条件**：",
            *assumption_lines,
            "",
        ]
    )
    return "\n".join(lines)


def _build_subagent_spawn_message(
    *,
    brief_id: str,
    summary: str,
    brief_path: str | None,
    exp_path: str | None,
    extra_paths: list[str],
    project: str | None,
    node_id: str | None,
    goal_rev: int | None,
    role: str,
) -> str:
    """生成给无父会话历史子代理使用的自包含中文短指令（不含 [DISPATCH] 头）。"""
    title = f"任务：{summary}"
    if project:
        tag = f"项目 {project}"
        if node_id:
            tag += f" / 节点 {node_id}"
        if goal_rev is not None:
            tag += f" / 目标 v{goal_rev}"
        title += f"（{tag}）"

    read_items: list[str] = []
    if brief_path:
        read_items.append(brief_path)
    if exp_path and role == "implement":
        read_items.append(exp_path)
    for item in extra_paths:
        if item not in read_items:
            read_items.append(item)

    lines = [title]
    if read_items:
        lines.append("必读文件：" + "、".join(read_items))
    target_ref = shlex.quote(brief_path or brief_id)
    lines.append(
        "若现场事实与 BRIEF.md 顶部「前提假设与停步条件」冲突，立即停手并运行："
        f'npc brief record --brief {target_ref} --status BLOCKED --fact "<客观事实>" --summary "<原因>"'
    )
    lines.append(
        "完成后运行："
        f'npc brief record --brief {target_ref} --status DONE --summary "<简明结论>" [--fact "<关键事实>"]，'
        "通过校验后仅返回单段结果摘要与产物路径。"
    )
    return "\n".join(lines)


def _pack(args: argparse.Namespace) -> dict:
    slug = _validate_slug(args.slug)
    summary = (_arg_opt(args, "summary") or _arg_opt(args, "goal") or "").strip()
    if not summary:
        raise BriefError("missing_summary", "必须提供 --summary 或 --goal", exit_code=2)

    effective_mode = _resolve_pack_mode(args)
    project = _arg_opt(args, "project")
    node_id = _arg_opt(args, "node")
    if node_id and not project:
        raise BriefError("invalid_args", "--node 需要与 --project 一起使用", exit_code=2)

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

    # 解析当前宿主与子代理启动提示（CLI --harness > [host].name > 环境变量 > generic）
    harness_override = _arg_opt(args, "harness")
    if harness_override and harness_override.lower() == "auto":
        harness_override = None
    cfg_host = eff.loaded_config.host
    resolved_host = _hosts.resolve_host(
        harness_override or cfg_host.name,
        cfg_host.session_dir,
    )
    detected_host = resolved_host.name
    dispatch_hint = _hosts.dispatch_hint_for_host(detected_host, role=args.role)

    # 若绑定项目目标，读取目标上下文、拦截 hard_hold，并校验/激活节点
    local_goal_dir_raw = _arg_opt(args, "local_goal_dir")
    local_goal_dir_resolved = (
        str(Path(local_goal_dir_raw).expanduser().resolve())
        if local_goal_dir_raw
        else None
    )
    packed_goal_rev: int | None = None
    goal_header_md: str = ""
    goal_store: _goal.LocalStore | _goal.VikingStore | None = None
    goal_config_raw = _arg_opt(args, "config") or _env_opt("NPC_CONFIG")
    goal_config_path: str | None = None
    goal_base_url: str | None = None
    if project:
        goal_config_path = (
            str(Path(goal_config_raw).expanduser().resolve())
            if goal_config_raw
            else None
        )
        try:
            proj_name, goal_store = _goal.open_store(
                project,
                local_dir=local_goal_dir_resolved,
                config_path=goal_config_path,
            )
            goal_ctx = _goal.prepare_brief_goal(goal_store, proj_name, node_id=node_id)
        except _goal.GoalError as e:
            raise BriefError(e.code, e.message, exit_code=e.exit_code) from e
        project = proj_name
        packed_goal_rev = goal_ctx["goal"]["goal_rev"]
        goal_header_md = _render_goal_header_md(goal_ctx["goal"], goal_ctx["node"])
        if isinstance(goal_store, _goal.LocalStore):
            # 无论来自 --local-goal-dir 还是相对路径 NPC_GOAL_LOCAL_DIR，均保存绝对根路径
            local_goal_dir_resolved = str(goal_store.dir.parent.resolve())
        elif isinstance(goal_store, _goal.VikingStore):
            goal_base_url = goal_store.client.base_url

    # 解析可选 T3 mesh（仅当 --to 与 mesh_file 同时提供）
    mesh_info = _resolve_mesh_target(eff.mesh_file, _arg_opt(args, "to_key"))
    cross_host = bool(mesh_info["cross_host"])

    raw_paths: list[str] = []
    for item in (getattr(args, "paths", None) or []):
        if item:
            p_str, sha = _split_path_sha(item)
            raw_paths.append(f"{p_str}@{sha}" if sha else p_str)

    sync_hint = ""
    if cross_host and (eff.sync_mode == "none" or (eff.sync_mode == "auto" and eff.repo_path is None)):
        raw_paths, sync_hint = _validate_cross_host_shared_paths(raw_paths)

    ov_relay = bool(getattr(args, "ov_relay", False))
    bg_sync = bool(getattr(args, "bg_sync", False))
    will_sync_now = (
        not ov_relay
        and (
            eff.sync_mode == "rebase-push"
            or (
                eff.sync_mode == "auto"
                and eff.repo_path is not None
                and (cross_host or bool(getattr(args, "sync", False)))
            )
        )
    )
    if will_sync_now and not bg_sync:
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
    exp_path_out: str | None = None
    brief_path: str | None = None
    brief_sha256: str | None = None
    final_paths: list[str] = []

    def _write_pack_files() -> None:
        nonlocal exp_injected, exp_skipped, exp_path_out, brief_path, brief_sha256, final_paths
        _validate_synced_repo_paths(
            eff, raw_paths, brief_dir=brief_dir, enabled=(will_sync_now or eff.sync_mode == "branch-mr")
        )
        brief_dir.mkdir(parents=True, exist_ok=True)
        final_paths = list(raw_paths)

        brief_md_file = brief_dir / BRIEF_FILENAME
        if body_text is not None:
            content = f"{goal_header_md}\n{body_text}" if goal_header_md else body_text
            _atomic_write_text(brief_md_file, content)
            brief_path = str(brief_md_file)
            brief_sha256 = _sha256_file(brief_md_file)
            if brief_path not in final_paths:
                final_paths.append(brief_path)
        elif eff.repo_path is not None or project is not None or effective_mode == "subagent":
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
            content = f"{goal_header_md}\n{thin_md}" if goal_header_md else thin_md
            _atomic_write_text(brief_md_file, content)
            brief_path = str(brief_md_file)
            brief_sha256 = _sha256_file(brief_md_file)
            if brief_path not in final_paths:
                final_paths.append(brief_path)

        exp_injected, exp_skipped, exp_path = _maybe_recall_experience(
            role=args.role,
            eff=eff,
            brief_dir=brief_dir,
            slug=slug,
            summary=summary,
        )
        exp_path_out = exp_path
        if exp_path and exp_path not in final_paths:
            final_paths.append(exp_path)

        meta = {
            "schema_version": SCHEMA_VERSION,
            "brief_id": task_id,
            "slug": slug,
            "trace": trace,
            "role": args.role,
            "mode": effective_mode,
            "detected_host": detected_host,
            "project": project,
            "node_id": node_id,
            "packed_goal_rev": packed_goal_rev,
            "local_goal_dir": local_goal_dir_resolved,
            "goal_config_path": goal_config_path,
            "goal_base_url": goal_base_url,
            "summary": summary,
            "host": eff.host,
            "storage_mode": eff.storage_mode,
            "repo_path": str(eff.repo_path) if eff.repo_path else None,
            "sync_mode": eff.sync_mode,
            "sync_branch": planned_sync_branch,
            "rel_task_dir": rel_task_dir,
            "paths": final_paths,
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
    if will_sync_now or bg_sync:
        _write_pack_files()
        if will_sync_now and not bg_sync:
            sync_info = _post_write_rebase_push(eff, rel_task_dir, slug, "pack")
            if eff.repo_path is not None:
                sync_hint = _sync_hint(eff.repo_path, eff.remote, eff.branch)
        elif bg_sync and eff.repo_path is not None:
            _spawn_background_brief_sync(eff, brief_dir, rel_task_dir, slug, "pack")
            sync_info["bg_sync"] = True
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

    # 仅在全部校验、文件写入与必要的同步完成后，才将 pending 节点置为 active
    if project and node_id and goal_store is not None:
        try:
            _goal.activate_brief_goal_node(goal_store, project, node_id)
        except _goal.GoalError as e:
            raise BriefError(e.code, e.message, exit_code=e.exit_code) from e

    pointer = _compute_brief_pointer(eff, brief_dir, rel_task_dir, brief_path, sync_info["sync_commit"])

    if effective_mode == "subagent":
        spawn_message = _build_subagent_spawn_message(
            brief_id=task_id,
            summary=summary,
            brief_path=brief_path,
            exp_path=exp_path_out,
            extra_paths=raw_paths,
            project=project,
            node_id=node_id,
            goal_rev=packed_goal_rev,
            role=args.role,
        )
    else:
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
        "mode": effective_mode,
        "detected_host": detected_host,
        "dispatch_hint": dispatch_hint,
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
    if project:
        out["project"] = project
        out["goal_rev"] = packed_goal_rev
        out["node_id"] = node_id
    if exp_skipped is not None:
        out["experience_skipped"] = exp_skipped
    if len(summary) > SUMMARY_WARN_CHARS:
        out["warning"] = "summary_long_prefer_file"
    if sync_hint:
        out["sync_hint"] = sync_hint
    if ov_relay:
        _ov_relay_upload_pack(
            task_id,
            brief_dir,
            final_paths,
            summary,
            config_path=_arg_opt(args, "config"),
        )
        spawn_message = brief_ov.ov_spawn_message(task_id, summary)
        out["spawn_message"] = spawn_message
        out["spawn_bytes"] = len(spawn_message.encode("utf-8"))
        out["ov_relay"] = True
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
    active = eff.sync_mode in ("rebase-push", "branch-mr") if sync_active is None else sync_active
    repo_root = (
        eff.repo_path.resolve()
        if active and eff.repo_path is not None
        else None
    )
    flat_out: list[str] = []
    entries_out: list[dict[str, str | None]] = []
    seen_keys: set[tuple[str, str | None]] = set()
    for p_str, explicit_sha in raw_entries:
        norm_p = p_str
        p = Path(p_str).expanduser()
        p_res = p.resolve() if p.is_absolute() else (Path.cwd() / p).resolve()
        if repo_root is not None and p_res.is_relative_to(repo_root) and p_res != repo_root:
            norm_p = p_res.relative_to(repo_root).as_posix()
        elif explicit_sha is not None and not p.is_absolute():
            if p_res.exists() or p_res.parent.is_dir():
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


_SHELL_CONTROL_TOKENS = frozenset({"&&", "||", "|", ";", "&"})
_SHELL_BASENAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})


def _is_explicit_shell_c(argv: list[str]) -> bool:
    if len(argv) < 3:
        return False
    exe = Path(argv[0]).name.lower()
    if exe not in _SHELL_BASENAMES:
        return False
    return any(
        tok in ("-c", "-lc", "-ec") or (tok.startswith("-") and "c" in tok[1:])
        for tok in argv[1:-1]
    )


def _peek_local_meta_for_record(
    brief_arg: str,
    *,
    repo_path: Path | None,
    local_briefs_root: Path,
    preferred_host: str | None,
) -> dict | None:
    """纯本地读取 ``brief_arg`` 对应的 ``meta.json``（零 git 调用），仅用于继承 subagent 免推送约定。"""
    raw = (brief_arg or "").strip()
    if not raw:
        return None
    raw_path, _ = _strip_brief_sha_suffix(raw)
    if ".." in raw_path.replace("\\", "/").split("/"):
        return None
    p = Path(raw_path).expanduser()
    meta_file: Path | None = None
    if p.is_file() and p.name in (BRIEF_FILENAME, META_FILENAME):
        cand = p.resolve().parent / META_FILENAME
        if cand.is_file():
            meta_file = cand
    elif p.is_dir():
        cand = p.resolve() / META_FILENAME
        if cand.is_file():
            meta_file = cand
    elif repo_path is not None and not p.is_absolute():
        cand_dir = (repo_path.resolve() / p).resolve()
        if cand_dir.is_relative_to(repo_path.resolve()):
            target_dir = cand_dir.parent if cand_dir.is_file() and cand_dir.name in (BRIEF_FILENAME, META_FILENAME) else cand_dir
            cand = target_dir / META_FILENAME
            if cand.is_file():
                meta_file = cand
    if meta_file is None:
        has_sep = os.sep in raw_path or (os.altsep is not None and os.altsep in raw_path)
        if not has_sep and not raw_path.startswith((".", "~")):
            hit: Path | None = None
            if repo_path is not None and repo_path.is_dir():
                hit = _find_task_dir_in_root(repo_path, raw_path, preferred_host)
            if hit is None:
                hit = _find_task_dir_in_root(local_briefs_root, raw_path, preferred_host)
            if hit is None:
                hit = _find_cross_proj_brief_dir(local_briefs_root, raw_path)
            if hit is not None and (hit / META_FILENAME).is_file():
                meta_file = hit / META_FILENAME
    if meta_file is None:
        return None
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _git_worktree_info(path: Path) -> tuple[Path, Path] | None:
    """若 ``path`` 位于 Git 工作树内，返回 ``(toplevel, common_git_dir)``；否则返回 ``None``。"""
    cur = path.resolve()
    if not any((cand / ".git").exists() for cand in (cur, *cur.parents)):
        return None
    proc = _run_git(cur, "rev-parse", "--show-toplevel", "--git-common-dir")
    if proc.returncode != 0:
        return None
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    toplevel = Path(lines[0]).resolve()
    common_raw = Path(lines[1])
    # git rev-parse --git-common-dir 在子目录下返回相对 cur 的路径，而非相对 toplevel
    common_dir = common_raw.resolve() if common_raw.is_absolute() else (cur / common_raw).resolve()
    return toplevel, common_dir


def _execute_verify_cmd(
    verify_cmd: str, verify_cwd: Path, timeout: int
) -> tuple[int, str]:
    """以 ``shlex.split`` + ``shell=False`` 在独立进程组执行 ``verify_cmd``，返回 ``(rc, log_text)``。"""
    try:
        argv = shlex.split(verify_cmd)
        if not argv:
            raise ValueError("verify_cmd 为空")
        if not _is_explicit_shell_c(argv):
            bad_ops = [tok for tok in argv if tok in _SHELL_CONTROL_TOKENS]
            if bad_ops:
                ops_str = ", ".join(dict.fromkeys(bad_ops))
                verify_rc = 2
                verify_log_text = (
                    f"$ {verify_cmd}\n"
                    f"cwd: {verify_cwd}\n"
                    f"rc: {verify_rc} (invalid verify_cmd: 检测到未包在 shell 中的控制符 {ops_str}；"
                    "verify_cmd 以 shell=False 直接执行单条命令，多步命令请写入脚本或用 sh -c '...')\n"
                )
                return verify_rc, verify_log_text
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
    """解析 ``verify_cmd`` 执行目录。

    优先级：
    1. 来源同步仓内相对目录重映射到当前 ``eff.repo_path``（跨 clone 校验兼容）；
    2. ``mode == "subagent"`` 时优先使用调用 ``record`` 的当前工作目录（避免误验主仓）；
    3. 当前目录与 ``meta.cwd`` 属于同一 Git 仓库的不同 worktree 时，重映射到当前 worktree；
    4. 回退 ``meta.cwd``（若存在）或当前目录。
    """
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
    cur_cwd = Path.cwd().resolve()
    if isinstance(raw_cwd, str) and raw_cwd.strip() and Path(raw_cwd).is_dir():
        orig_cwd = Path(raw_cwd).expanduser().resolve()
        if orig_cwd != cur_cwd:
            orig_wt = _git_worktree_info(orig_cwd)
            cur_wt = _git_worktree_info(cur_cwd)
            if orig_wt is not None and cur_wt is not None and orig_wt[1] == cur_wt[1] and orig_wt[0] != cur_wt[0]:
                try:
                    rel_sub = orig_cwd.relative_to(orig_wt[0])
                except ValueError:
                    return cur_wt[0]
                rebased = cur_wt[0] / rel_sub
                return rebased if rebased.is_dir() else cur_wt[0]
        if meta.get("mode") == "subagent" and cur_cwd.is_dir():
            return cur_cwd
        return Path(raw_cwd)
    return cur_cwd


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
    active = eff.sync_mode in ("rebase-push", "branch-mr") if use_worktree is None else use_worktree
    if (
        active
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


def _ov_materialize_brief_from_relay(
    brief_id: str,
    eff: EffectiveBriefConfig,
    *,
    config_path: str | None,
) -> Path:
    bare_id = _extract_ov_brief_id(brief_id)
    client = brief_ov.open_client(config_path=config_path)
    dest = _local_brief_dest_dir(bare_id, eff)
    dest.mkdir(parents=True, exist_ok=True)
    for name in (META_FILENAME, BRIEF_FILENAME):
        raw = brief_ov.read_text(client, brief_ov.brief_uri(bare_id, name))
        if raw is not None:
            (dest / name).write_text(raw, encoding="utf-8")
    if not (dest / META_FILENAME).is_file():
        raise BriefError(
            "brief_not_found",
            f"OpenViking 无 meta.json：{bare_id}",
            exit_code=3,
        )
    return dest


def _ov_download_attachment_paths(
    client: experience.Client,
    brief_id: str,
    path_refs: list[str],
    dest_dir: Path,
    *,
    attachments_subdir: bool,
) -> list[str]:
    saved: list[str] = []
    seen: set[str] = set()
    target_root = dest_dir.resolve()
    for item in path_refs:
        if not isinstance(item, str) or not item.strip():
            continue
        name = _validate_safe_attachment_basename(Path(item.split("@", 1)[0]).name)
        if name in seen:
            continue
        seen.add(name)
        raw = brief_ov.read_text(client, brief_ov.brief_uri(brief_id, f"attachments/{name}"))
        if raw is None:
            continue
        if attachments_subdir:
            att_root = dest_dir / "attachments"
            att_root.mkdir(parents=True, exist_ok=True)
            target = att_root / name
        else:
            target = dest_dir / name
        dest_file = target.resolve()
        if not dest_file.is_relative_to(target_root):
            raise BriefError(
                "invalid_attachment_name",
                f"附件落盘路径越界：{name!r}",
                exit_code=2,
            )
        target.write_text(raw, encoding="utf-8")
        saved.append(name)
    return saved


def _record(args: argparse.Namespace) -> tuple[dict, int]:
    if args.run_verify and args.skip_verify_reason:
        raise BriefError(
            "conflicting_args",
            "--run-verify 与 --skip-verify-reason 互斥",
            exit_code=2,
        )

    ov_relay = bool(getattr(args, "ov_relay", False))
    eff = _resolve_effective_config(args, inherit_subagent_sync=True)
    force_sync = bool(getattr(args, "sync", False))
    did_pre_sync = False

    if not ov_relay and (
        eff.sync_mode == "rebase-push"
        or (
            eff.sync_mode == "auto"
            and eff.repo_path is not None
            and (force_sync or _brief_has_missing_local_sha(args.brief, eff))
        )
    ):
        _pre_sync_rebase_push(eff, force=True)
        did_pre_sync = True

    branch_mr_hit: tuple[str, str, str, dict] | None = None
    try:
        brief_dir = _resolve_brief_dir(args.brief, eff)
    except BriefError as e:
        if e.code == "brief_not_found" and ov_relay:
            brief_ov_id = _extract_ov_brief_id(args.brief)
            brief_dir = _ov_materialize_brief_from_relay(
                brief_ov_id, eff, config_path=_arg_opt(args, "config")
            )
            meta_path = brief_dir / META_FILENAME
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        elif e.code == "brief_not_found" and eff.sync_mode == "auto" and eff.repo_path is not None and not did_pre_sync:
            _pre_sync_rebase_push(eff, force=True)
            did_pre_sync = True
            brief_dir = _resolve_brief_dir(args.brief, eff)
            meta_path = brief_dir / META_FILENAME
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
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

    is_cross_host = bool(meta.get("cross_host")) or bool(
        meta.get("host") and _normalize_host(str(meta["host"])) != eff.host
    )
    bg_sync = bool(getattr(args, "bg_sync", False))
    will_sync_now = (
        not ov_relay
        and (
            eff.sync_mode == "rebase-push"
            or (eff.sync_mode == "auto" and eff.repo_path is not None and (force_sync or is_cross_host))
        )
    )
    if will_sync_now and not did_pre_sync and not bg_sync:
        _pre_sync_rebase_push(eff, force=True)
        did_pre_sync = True
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))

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
    clean_facts = [
        str(f).strip() for f in (getattr(args, "facts", None) or []) if str(f).strip()
    ]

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
            "facts": clean_facts,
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
            "facts": clean_facts,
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

    brief_entry_path = (
        str(brief_dir / BRIEF_FILENAME)
        if (brief_dir / BRIEF_FILENAME).is_file() or meta.get("brief_path")
        else None
    )

    def _build_verify_failed_output(fail_sync: dict) -> dict:
        return {
            "ok": False,
            "error": "verify_failed",
            "message": f"verify_cmd 执行失败（rc={verify_rc}），拒绝标记 DONE",
            "brief_id": brief_id,
            "pointer": _compute_brief_pointer(eff, brief_dir, rel_task_dir, brief_entry_path, fail_sync.get("sync_commit")),
            "status": "VERIFY_FAILED",
            "facts": clean_facts,
            "verify_rc": verify_rc,
            "verify_log": verify_log_path,
            "result_json_path": str(result_json_path),
            **fail_sync,
        }

    stored_result_paths, stored_result_path_entries = _normalize_synced_repo_path_entries(
        eff, result_path_pairs, sync_active=(will_sync_now or eff.sync_mode == "branch-mr")
    )
    sync_info = {
        "synced": False,
        "sync_mode": eff.sync_mode,
        "sync_commit": None,
        "sync_branch": meta.get("sync_branch"),
        "mr_url": None,
    }
    sync_hint = ""

    if eff.sync_mode == "branch-mr" and rel_task_dir:
        task_branch = (
            branch_mr_hit[0]
            if branch_mr_hit is not None
            else (meta.get("sync_branch") or f"task/{eff.host}/{brief_id}")
        )

        def _write_branch_mr() -> None:
            nonlocal meta, brief_id, slug, verify_cmd, should_verify
            nonlocal verify_rc, verify_log_path, verify_log_text, verify_failed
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
            _validate_synced_repo_paths(eff, result_paths, brief_dir=brief_dir)
            if should_verify and verify_cmd:
                verify_rc, verify_log_text, _ = _execute_verify_for_record(
                    verify_cmd, meta, eff, args.verify_timeout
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
        _validate_synced_repo_paths(eff, result_paths, brief_dir=brief_dir, enabled=will_sync_now)
        verified_base_sha: str | None = None
        if should_verify and verify_cmd:
            verify_rc, verify_log_text, verified_base_sha = _execute_verify_for_record(
                verify_cmd,
                meta,
                eff,
                args.verify_timeout,
                use_worktree=will_sync_now or bg_sync,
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
        if (will_sync_now or bg_sync) and rel_task_dir:
            if will_sync_now and not bg_sync:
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
            elif bg_sync and eff.repo_path is not None:
                _spawn_background_brief_sync(
                    eff,
                    brief_dir,
                    rel_task_dir,
                    slug,
                    "record",
                    verified_base_sha=verified_base_sha if args.status == "DONE" else None,
                    done_marker_path=done_marker_path,
                )
                sync_info["bg_sync"] = True

    pointer = _compute_brief_pointer(eff, brief_dir, rel_task_dir, brief_entry_path, sync_info["sync_commit"])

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
        "facts": clean_facts,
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
    meta_project = meta.get("project")
    if meta_project:
        local_goal_dir = _arg_opt(args, "local_goal_dir") or meta.get("local_goal_dir")
        explicit_goal_config = _arg_opt(args, "config")
        resolved_goal_config = explicit_goal_config or meta.get("goal_config_path")
        resolved_goal_base_url = None if explicit_goal_config else meta.get("goal_base_url")
        try:
            proj_name, goal_store = _goal.open_store(
                str(meta_project),
                local_dir=str(local_goal_dir) if local_goal_dir else None,
                base_url=str(resolved_goal_base_url) if resolved_goal_base_url else None,
                config_path=str(resolved_goal_config) if resolved_goal_config else None,
            )
            goal_sync = _goal.sync_from_brief_record(
                goal_store,
                proj_name,
                brief_id=brief_id,
                status=args.status,
                summary=args.summary,
                node_id=meta.get("node_id"),
                packed_goal_rev=meta.get("packed_goal_rev"),
                facts=clean_facts,
            )
            out.update(goal_sync)
        except Exception as exc:
            out["goal_synced"] = False
            out["goal_sync_warning"] = str(exc)
    if len(args.summary) > SUMMARY_WARN_CHARS:
        out["warning"] = "summary_long_prefer_file"
    if sync_hint:
        out["sync_hint"] = sync_hint
    if ov_relay:
        explicit_result_md: Path | None = None
        if result_md_arg:
            p_md = Path(_split_path_sha(result_md_arg)[0]).expanduser()
            if p_md.is_file():
                explicit_result_md = p_md
        _ov_relay_upload_record(
            brief_id,
            brief_dir,
            result_json_path,
            result_path_pairs,
            config_path=_arg_opt(args, "config"),
            explicit_result_md=explicit_result_md,
        )
        out["ov_relay"] = True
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
    if bool(getattr(args, "ov_relay", False)):
        return _inspect_ov_relay(args)
    eff = _resolve_effective_config(args)
    did_pre_sync = False
    if eff.sync_mode == "rebase-push" or (
        eff.sync_mode == "auto" and eff.repo_path is not None
        and (bool(getattr(args, "sync", False)) or _brief_has_missing_local_sha(args.brief, eff))
    ):
        _pre_sync_rebase_push(eff, force=True)
        did_pre_sync = True

    branch_mr_hit: tuple[str, str, str, dict] | None = None
    try:
        brief_dir = _resolve_brief_dir(args.brief, eff)
    except BriefError as e:
        if e.code == "brief_not_found" and eff.sync_mode == "auto" and eff.repo_path is not None and not did_pre_sync:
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
        is_cross_host = bool(meta.get("cross_host")) or bool(
            meta.get("host") and _normalize_host(str(meta["host"])) != eff.host
        )
        if eff.sync_mode == "auto" and eff.repo_path is not None and not did_pre_sync and not done_exists and is_cross_host:
            _pre_sync_rebase_push(eff, force=True)
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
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
# 子命令：sync（定期批量提交并推送本机积压 brief）
# ============================================================


def _collect_pending_brief_dirs(repo: Path, *, host: str, all_hosts: bool) -> tuple[list[str], list[str]]:
    top = _run_git(repo, "rev-parse", "--show-toplevel")
    wt = Path(top.stdout.strip()).resolve() if top.returncode == 0 and top.stdout.strip() else repo
    st = subprocess.run(
        ["git", "-C", str(wt), "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True,
        check=False,
    )
    if st.returncode != 0:
        raise BriefError("git_sync_failed", f"git status 失败：{st.stderr.decode('utf-8', 'replace').strip()}", exit_code=1)

    tokens, i, changed = st.stdout.split(b"\x00"), 0, []
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) >= 4:
            changed.append(entry[3:].decode("utf-8", "surrogateescape"))
            if (b"R" in entry[:2] or b"C" in entry[:2]) and i < len(tokens):
                changed.append(tokens[i].decode("utf-8", "surrogateescape"))
                i += 1

    found: dict[str, dict] = {}
    for wt_rel in changed:
        abs_p = (wt / wt_rel).resolve()
        if not abs_p.is_relative_to(repo) or abs_p == repo:
            continue
        cur = Path(abs_p.relative_to(repo).as_posix()).parent
        while cur.as_posix() not in ("", ".") and cur.as_posix() not in found:
            meta_file = repo / cur / META_FILENAME
            raw = (
                meta_file.read_text(encoding="utf-8")
                if meta_file.is_file()
                else _git_show_optional(wt, "HEAD", (repo / cur / META_FILENAME).relative_to(wt).as_posix())
            )
            if raw is not None:
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict) and ("brief_id" in obj or "schema_version" in obj):
                    found[cur.as_posix()] = obj
                    break
            if cur.parent == cur:
                break
            cur = cur.parent

    pending_dirs, brief_ids = [], []
    for rel_dir in sorted(found):
        meta = found[rel_dir]
        if not all_hosts and (not meta.get("host") or _normalize_host(str(meta["host"])) != host):
            continue
        pending_dirs.append(rel_dir)
        brief_ids.append(str(meta.get("brief_id") or Path(rel_dir).name))
    return pending_dirs, brief_ids


def _sync(args: argparse.Namespace) -> dict:
    eff = _resolve_effective_config(args)
    repo = _validate_git_repo_path(eff.repo_path, sync_mode=eff.sync_mode).resolve()
    _ensure_on_target_branch(repo, eff.branch)
    pending_dirs, brief_ids = _collect_pending_brief_dirs(
        repo, host=eff.host, all_hosts=bool(getattr(args, "all_hosts", False))
    )
    if getattr(args, "dry_run", False):
        return {
            "ok": True, "dry_run": True, "host": eff.host, "repo_path": str(repo),
            "pending_count": len(pending_dirs), "pending_dirs": pending_dirs,
            "pending_briefs": brief_ids, "synced": False,
        }

    if pending_dirs:
        add_proc = _run_git(repo, "add", "-A", "--", *pending_dirs)
        if add_proc.returncode != 0:
            raise BriefError("git_sync_failed", f"git add 失败：{_git_err_detail(add_proc)}", exit_code=1)
        diff_proc = _run_git(repo, "diff", "--cached", "--quiet", "--", *pending_dirs)
        if diff_proc.returncode == 1:
            msg = f"task({eff.host}): batch sync {len(pending_dirs)} brief(s)"
            commit_proc = _run_git(repo, "commit", "--only", "-m", msg, "--", *pending_dirs)
            if commit_proc.returncode != 0:
                raise BriefError("git_sync_failed", f"git commit --only 失败：{_git_err_detail(commit_proc)}", exit_code=1)
        elif diff_proc.returncode != 0:
            raise BriefError("git_sync_failed", f"git diff --cached 失败：{_git_err_detail(diff_proc)}", exit_code=1)

    push_refspec = f"refs/heads/{eff.branch}:refs/heads/{eff.branch}"
    has_remote_branch, pushed, last_err = False, False, ""
    for attempt in range(2):
        _ensure_on_target_branch(repo, eff.branch)
        has_remote_branch = _fetch_remote_branch(repo, eff.remote, eff.branch)
        if has_remote_branch:
            pull_proc = _run_git(repo, "pull", "--rebase", "--autostash", eff.remote, eff.branch)
            if pull_proc.returncode != 0:
                _abort_rebase_if_in_progress(repo)
                raise BriefError("git_sync_failed", f"git pull --rebase 失败：{_git_err_detail(pull_proc)}", exit_code=1)
        has_head = _run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD").returncode == 0
        if has_remote_branch and has_head:
            cnt = _run_git(repo, "rev-list", "--count", f"refs/remotes/{eff.remote}/{eff.branch}..HEAD")
            need_push = cnt.returncode == 0 and int((cnt.stdout or "0").strip() or "0") > 0
        else:
            need_push = (not has_remote_branch) and has_head
        if not need_push:
            break
        push_proc = _run_git(repo, "push", eff.remote, push_refspec)
        if push_proc.returncode == 0:
            pushed = True
            break
        last_err = _git_err_detail(push_proc)
        if attempt == 1:
            raise BriefError("git_sync_failed", f"git push 失败（已重试）：{last_err}", exit_code=1)

    return {
        "ok": True, "dry_run": False, "host": eff.host, "repo_path": str(repo),
        "pulled": has_remote_branch, "synced": pushed, "pending_count": len(pending_dirs),
        "synced_briefs": brief_ids, "sync_commit": _short_head(repo) if pushed else None,
        "sync_branch": eff.branch,
    }


def _spawn_background_brief_sync(
    eff: EffectiveBriefConfig,
    brief_dir: Path,
    rel_task_dir: str,
    slug: str,
    phase: str,
    *,
    verified_base_sha: str | None = None,
    done_marker_path: Path | None = None,
) -> None:
    if eff.repo_path is None:
        return
    log_path = brief_dir / "bg_sync.log"
    cmd = [
        sys.executable,
        "-m",
        "npc.brief_bg_sync",
        "--repo-path",
        str(eff.repo_path),
        "--remote",
        eff.remote,
        "--branch",
        eff.branch,
        "--rel-task-dir",
        rel_task_dir,
        "--host",
        eff.host,
        "--slug",
        slug,
        "--phase",
        phase,
        "--log",
        str(log_path),
    ]
    if verified_base_sha:
        cmd.extend(["--verified-base-sha", verified_base_sha])
    if done_marker_path is not None:
        cmd.extend(["--done-marker-path", str(done_marker_path)])
    subprocess.Popen(
        cmd,
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(eff.repo_path),
    )


def _ov_attach_small_paths(
    client: experience.Client,
    brief_id: str,
    paths: list[str],
) -> None:
    for p_str in paths:
        p = Path(p_str.split("@", 1)[0]).expanduser()
        if not p.is_file():
            continue
        try:
            brief_ov.upload_local_file(client, brief_id, p)
        except (OSError, ValueError, brief_ov.experience.ExperienceError):
            continue


def _ov_relay_upload_pack(
    brief_id: str,
    brief_dir: Path,
    paths: list[str],
    summary: str,
    *,
    config_path: str | None,
) -> None:
    client = brief_ov.open_client(config_path=config_path)
    meta_p = brief_dir / META_FILENAME
    brief_p = brief_dir / BRIEF_FILENAME
    if meta_p.is_file():
        brief_ov.write_text(client, brief_ov.brief_uri(brief_id, META_FILENAME), meta_p.read_text(encoding="utf-8"))
    if brief_p.is_file():
        brief_ov.write_text(client, brief_ov.brief_uri(brief_id, BRIEF_FILENAME), brief_p.read_text(encoding="utf-8"))
    _ov_attach_small_paths(client, brief_id, paths)


def _ov_relay_upload_record(
    brief_id: str,
    brief_dir: Path,
    result_json_path: Path,
    path_pairs: list[tuple[str, str | None]],
    *,
    config_path: str | None,
    explicit_result_md: Path | None = None,
) -> None:
    client = brief_ov.open_client(config_path=config_path)
    if result_json_path.is_file():
        brief_ov.write_text(
            client,
            brief_ov.brief_uri(brief_id, RESULT_JSON_FILENAME),
            result_json_path.read_text(encoding="utf-8"),
        )
    if explicit_result_md is not None and explicit_result_md.is_file():
        brief_ov.write_text(
            client,
            brief_ov.brief_uri(brief_id, RESULT_MD_FILENAME),
            explicit_result_md.read_text(encoding="utf-8"),
        )
    for p_str, _ in path_pairs:
        p = Path(p_str.split("@", 1)[0]).expanduser()
        name = p.name
        if name == RESULT_MD_FILENAME and p.is_file():
            brief_ov.write_text(
                client,
                brief_ov.brief_uri(brief_id, RESULT_MD_FILENAME),
                p.read_text(encoding="utf-8"),
            )
    flat = [f"{a}@{b}" if b else a for a, b in path_pairs]
    _ov_attach_small_paths(client, brief_id, flat)


def _inspect_ov_relay_full_doc(
    client: experience.Client,
    brief_id: str,
    doc_mode: str,
) -> str:
    result_raw = brief_ov.read_text(client, brief_ov.brief_uri(brief_id, RESULT_MD_FILENAME))
    brief_raw = brief_ov.read_text(client, brief_ov.brief_uri(brief_id, BRIEF_FILENAME))
    mode = (doc_mode or "auto").lower()
    if mode == "result":
        if result_raw is None:
            raise BriefError("result_md_not_found", f"OpenViking 无 RESULT.md：{brief_id}", exit_code=3)
        return result_raw
    if mode == "brief":
        if brief_raw is None:
            raise BriefError("brief_not_found", f"OpenViking 无 BRIEF.md：{brief_id}", exit_code=3)
        return brief_raw
    if result_raw is not None:
        return result_raw
    if brief_raw is not None:
        return brief_raw
    raise BriefError("result_md_not_found", f"OpenViking 无 RESULT.md / BRIEF.md：{brief_id}", exit_code=3)


def _inspect_ov_relay(args: argparse.Namespace) -> dict | str:
    brief_id = _extract_ov_brief_id(args.brief)
    client = brief_ov.open_client(config_path=_arg_opt(args, "config"))
    materialize = getattr(args, "materialize", None)
    pull_dir = getattr(args, "pull_dir", None)
    doc_mode = getattr(args, "doc", "auto") or "auto"
    meta_raw = brief_ov.read_text(client, brief_ov.brief_uri(brief_id, META_FILENAME))
    result_raw = brief_ov.read_text(client, brief_ov.brief_uri(brief_id, RESULT_JSON_FILENAME))
    meta = json.loads(meta_raw) if meta_raw else {}
    result_data = json.loads(result_raw) if result_raw else None
    path_refs: list[str] = []
    for src in (meta.get("paths"), (result_data or {}).get("paths")):
        if isinstance(src, list):
            path_refs.extend(str(p) for p in src if p)
    attachments_saved: list[str] = []
    if materialize:
        dest = Path(materialize).expanduser()
        dest.mkdir(parents=True, exist_ok=True)
        for name in (META_FILENAME, BRIEF_FILENAME, RESULT_JSON_FILENAME, RESULT_MD_FILENAME):
            raw = brief_ov.read_text(client, brief_ov.brief_uri(brief_id, name))
            if raw is not None:
                (dest / name).write_text(raw, encoding="utf-8")
        attachments_saved = _ov_download_attachment_paths(
            client, brief_id, path_refs, dest, attachments_subdir=True
        )
        out_dir = dest
    elif pull_dir:
        out_dir = Path(pull_dir).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        attachments_saved = _ov_download_attachment_paths(
            client, brief_id, path_refs, out_dir, attachments_subdir=False
        )
    else:
        out_dir = None
    if args.full:
        return _inspect_ov_relay_full_doc(client, brief_id, doc_mode)
    payload: dict = {
        "ok": True,
        "brief_id": brief_id,
        "ov_relay": True,
        "summary": (result_data or {}).get("summary") or meta.get("summary"),
        "status": (result_data or {}).get("status") or "PENDING",
        "done": result_data is not None,
        "materialized": str(out_dir) if materialize else None,
    }
    if attachments_saved:
        payload["attachments"] = attachments_saved
    return payload


# ============================================================
# CLI 入口
# ============================================================


def cli_pack(args: argparse.Namespace) -> None:
    try:
        out = _pack(args)
        if getattr(args, "quiet", False):
            sys.stdout.write(out.get("spawn_message", "") + "\n")
            sys.stdout.flush()
        else:
            _io.emit(out)
    except BriefError as e:
        _io.emit_error(e.code, e.message, exit_code=e.exit_code)
    except brief_ov.experience.ExperienceError as e:
        _io.emit_error(e.code, e.message, exit_code=1)


def cli_record(args: argparse.Namespace) -> None:
    try:
        payload, code = _record(args)
        if code == 0:
            if getattr(args, "quiet", False):
                line = brief_ov.record_quiet_line(
                    brief_id=str(payload.get("brief_id", "")),
                    status=str(payload.get("status", "")),
                    verify_rc=payload.get("verify_rc"),
                    pointer=str(payload.get("pointer", "")),
                    callback_message=str(payload.get("callback_message", "")),
                )
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            else:
                _io.emit(payload)
        else:
            sys.stdout.write(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            sys.stdout.flush()
            sys.exit(code)
    except BriefError as e:
        _io.emit_error(e.code, e.message, exit_code=e.exit_code)
    except brief_ov.experience.ExperienceError as e:
        _io.emit_error(e.code, e.message, exit_code=1)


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
    except brief_ov.experience.ExperienceError as e:
        _io.emit_error(e.code, e.message, exit_code=1)


def cli_sync(args: argparse.Namespace) -> None:
    try:
        _io.emit(_sync(args))
    except BriefError as e:
        _io.emit_error(e.code, e.message, exit_code=e.exit_code)
