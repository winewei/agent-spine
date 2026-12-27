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
    args = p.parse_args(argv)

    repo = Path(args.repo_path).resolve()
    log_path = Path(args.log)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    from . import brief as _brief

    lock_path = _brief._brief_sync_lock_path(repo)

    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"[bg-sync] start phase={args.phase} dir={args.rel_task_dir}\n")
        log.flush()
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            with lock_path.open("w", encoding="utf-8") as lock_fh:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                try:
                    _brief._ensure_on_target_branch(repo, args.branch)
                    verified = (args.verified_base_sha or "").strip() or None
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
                            log.write(f"[bg-sync] pull failed: {pull.stderr}\n")
                            return 1
                    _brief._stage_and_commit_only(
                        repo, args.rel_task_dir, args.host, args.slug, args.phase
                    )
                    if verified:
                        _brief._enforce_verified_base_unchanged(
                            repo, args.remote, args.branch, verified
                        )
                    push_refspec = f"refs/heads/{args.branch}:refs/heads/{args.branch}"
                    push = _brief._run_git(repo, "push", args.remote, push_refspec)
                    if push.returncode != 0:
                        log.write(f"[bg-sync] push failed: {push.stderr}\n")
                        return 1
                    sha = _brief._short_head(repo)
                    log.write(f"[bg-sync] ok commit={sha}\n")
                except _brief.BriefError as e:
                    log.write(f"[bg-sync] {e.code}: {e.message}\n")
                    return 1
                except Exception as e:
                    log.write(f"[bg-sync] error: {e}\n")
                    return 1
                finally:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError as e:
            log.write(f"[bg-sync] lock error: {e}\n")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())