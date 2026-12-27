"""Detached worker: git pull --rebase --autostash + commit + push for brief dirs."""

from __future__ import annotations

import argparse
import fcntl
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="npc-brief-bg-sync")
    p.add_argument("--repo-path", required=True)
    p.add_argument("--remote", required=True)
    p.add_argument("--branch", required=True)
    p.add_argument("--rel-task-dir", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--slug", required=True)
    p.add_argument("--phase", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--verified-base-sha", default=None)
    p.add_argument("--done-marker-path", default=None)
    args = p.parse_args(argv)

    repo = Path(args.repo_path).resolve()
    log_path = Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    done_marker_path = (
        Path(args.done_marker_path) if (args.done_marker_path or "").strip() else None
    )

    from . import brief as _brief

    lock_path = _brief._brief_sync_lock_path(repo)
    verified = (args.verified_base_sha or "").strip() or None
    head_before_commit: str | None = None
    made_commit = False

    def _fail(log_line: str, *, rollback_git: bool) -> int:
        log.write(log_line if log_line.endswith("\n") else log_line + "\n")
        log.flush()
        if rollback_git:
            _brief._rollback_failed_brief_git_sync(
                repo,
                verified_base_sha=verified,
                head_before_commit=head_before_commit,
                done_marker_path=done_marker_path,
            )
        elif done_marker_path is not None:
            done_marker_path.unlink(missing_ok=True)
        return 1

    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"[bg-sync] start phase={args.phase} dir={args.rel_task_dir}\n")
        log.flush()
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("w", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    _brief._ensure_on_target_branch(repo, args.branch)
                    if verified:
                        _brief._enforce_verified_base_unchanged(
                            repo, args.remote, args.branch, verified
                        )
                    has_remote = _brief._fetch_remote_branch(repo, args.remote, args.branch)
                    if has_remote:
                        if verified:
                            _brief._enforce_verified_base_unchanged(
                                repo, args.remote, args.branch, verified
                            )
                        pull = _brief._run_git(
                            repo, "pull", "--rebase", "--autostash", args.remote, args.branch
                        )
                        if pull.returncode != 0:
                            _brief._abort_rebase_if_in_progress(repo)
                            return _fail(f"[bg-sync] pull failed: {pull.stderr}", rollback_git=False)
                    head_proc = _brief._run_git(repo, "rev-parse", "HEAD")
                    head_before_commit = (
                        head_proc.stdout.strip() if head_proc.returncode == 0 else None
                    )
                    _brief._stage_and_commit_only(
                        repo, args.rel_task_dir, args.host, args.slug, args.phase
                    )
                    head_after_proc = _brief._run_git(repo, "rev-parse", "HEAD")
                    head_after = (
                        head_after_proc.stdout.strip()
                        if head_after_proc.returncode == 0
                        else head_before_commit
                    )
                    made_commit = bool(
                        head_before_commit
                        and head_after
                        and head_before_commit != head_after
                    )
                    if verified:
                        _brief._enforce_verified_base_unchanged(
                            repo,
                            args.remote,
                            args.branch,
                            verified,
                            rollback_commit=True,
                            done_marker_path=done_marker_path,
                        )
                    push_refspec = f"refs/heads/{args.branch}:refs/heads/{args.branch}"
                    push = _brief._run_git(repo, "push", args.remote, push_refspec)
                    if push.returncode != 0:
                        return _fail(
                            f"[bg-sync] push failed: {push.stderr}",
                            rollback_git=made_commit,
                        )
                    sha = _brief._short_head(repo)
                    log.write(f"[bg-sync] ok commit={sha}\n")
                except _brief.BriefError as e:
                    rolled = e.code == "verify_base_changed"
                    if rolled:
                        return _fail(f"[bg-sync] {e.code}: {e.message}", rollback_git=False)
                    return _fail(
                        f"[bg-sync] {e.code}: {e.message}",
                        rollback_git=made_commit,
                    )
                except Exception as e:
                    return _fail(f"[bg-sync] error: {e}", rollback_git=made_commit)
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError as e:
            log.write(f"[bg-sync] lock error: {e}\n")
            if done_marker_path is not None:
                done_marker_path.unlink(missing_ok=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())