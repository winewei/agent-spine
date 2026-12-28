"""Regression tests for Grok-4.7 review + three-machine friction fixes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from npc import brief as brief_mod
from npc import brief_bg_sync
from npc import monitor as monitor_mod
from npc.brief_ov import experience as exp_mod
from npc.patrol import scan_snapshot


def test_extract_ov_brief_id_rejects_traversal():
    for raw in ("../evil", "../../a/b", "foo/..", "x/.", "a/../b/c"):
        with pytest.raises(brief_mod.BriefError) as ei:
            brief_mod._extract_ov_brief_id(raw)
        assert ei.value.code == "invalid_brief_id"
        assert ei.value.exit_code == 2


def test_monitor_run_broken_pipe_before_oserror(monkeypatch):
    monkeypatch.setattr(
        monitor_mod,
        "_scope",
        lambda _args: (Path("/tmp/npc-monitor-tick"), None, "run"),
    )
    monkeypatch.setattr(
        monitor_mod,
        "_tick",
        lambda _d, _r, _a: {"actions": [], "stopped": True},
    )

    def _raise_broken_pipe(*_a, **_k):
        raise BrokenPipeError()

    monkeypatch.setattr(monitor_mod, "_output", _raise_broken_pipe)
    errors: list = []
    monkeypatch.setattr(monitor_mod._io, "emit_error", lambda *a, **k: errors.append((a, k)))
    monitor_mod.run(SimpleNamespace(monitor_cmd="tick", format="json", owner=None))
    assert errors == []


def test_execute_verify_for_record_explicit_worktree_overrides_sync_mode(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "m").write_text("1", encoding="utf-8")
    subprocess.run(["git", "add", "m"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)

    eff = MagicMock()
    eff.sync_mode = "off"
    eff.repo_path = repo
    meta = {"cwd": str(repo)}
    added: list[str] = []
    real_run_git = brief_mod._run_git

    def track_run_git(r, *cmd):
        if len(cmd) >= 3 and cmd[0] == "worktree" and cmd[1] == "add":
            added.append(cmd[2])
            return real_run_git(r, *cmd)
        return real_run_git(r, *cmd)

    monkeypatch.setattr(brief_mod, "_run_git", track_run_git)
    monkeypatch.setattr(brief_mod, "_execute_verify_cmd", lambda _c, _d, _t: (0, "ok"))

    brief_mod._execute_verify_for_record("true", meta, eff, 30, use_worktree=True)
    assert added, "bg_sync / rebase-push 路径应启用干净 worktree 校验"


def test_bg_sync_push_failure_removes_done_and_resets_commit(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    rel = "briefs/t1"
    task = repo / rel
    task.mkdir(parents=True)
    (task / "meta.json").write_text("{}", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True)
    head_before = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    done = task / "DONE"
    done.write_text("2026-01-01 DONE\n", encoding="utf-8")
    (task / "RESULT.json").write_text('{"ok": true}', encoding="utf-8")

    real_run_git = brief_mod._run_git

    def fail_push(r, *cmd):
        if cmd and cmd[0] == "push":
            return MagicMock(returncode=1, stderr="push denied", stdout="")
        return real_run_git(r, *cmd)

    monkeypatch.setattr(brief_mod, "_run_git", fail_push)
    monkeypatch.setattr(brief_mod, "_fetch_remote_branch", lambda *a, **k: False)
    monkeypatch.setattr(brief_mod, "_ensure_on_target_branch", lambda *a, **k: None)

    rc = brief_bg_sync.main(
        [
            "--repo-path",
            str(repo),
            "--remote",
            "origin",
            "--branch",
            "main",
            "--rel-task-dir",
            rel,
            "--host",
            "h",
            "--slug",
            "s",
            "--phase",
            "record",
            "--log",
            str(task / "bg_sync.log"),
            "--done-marker-path",
            str(done),
        ]
    )
    assert rc == 1
    assert not done.is_file()
    head_after = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
    ).strip()
    assert head_after == head_before


def test_local_brief_dest_dir_rejects_escape(tmp_path: Path):
    root = tmp_path / "briefs"
    root.mkdir()
    eff = MagicMock()
    eff.local_briefs_root = root
    with pytest.raises(brief_mod.BriefError):
        brief_mod._local_brief_dest_dir("..", eff)


def test_cross_proj_brief_resolve(tmp_path: Path, monkeypatch):
    task_log = tmp_path / "task_log"
    proj_a = task_log / "proj_a" / "briefs" / "tid-1"
    proj_a.mkdir(parents=True)
    (proj_a / "meta.json").write_text(json.dumps({"brief_id": "tid-1"}), encoding="utf-8")
    eff = MagicMock()
    eff.repo_path = None
    eff.host = "h"
    eff.local_briefs_root = task_log / "proj_b" / "briefs"
    eff.local_briefs_root.mkdir(parents=True)
    hit = brief_mod._resolve_brief_dir("tid-1", eff)
    assert hit == proj_a.resolve()


def test_ov_relay_upload_explicit_result_md(tmp_path: Path):
    md = tmp_path / "sc5-b-hop1-RESULT.md"
    md.write_text("# report\n", encoding="utf-8")
    client = MagicMock()
    with patch.object(brief_mod, "brief_ov") as mock_ov:
        mock_ov.open_client.return_value = client
        mock_ov.brief_uri.side_effect = lambda bid, name: f"viking://{bid}/{name}"
        brief_mod._ov_relay_upload_record(
            "bid",
            tmp_path,
            tmp_path / "RESULT.json",
            [],
            config_path=None,
            explicit_result_md=md,
        )
        calls = [c.args[1] for c in mock_ov.write_text.call_args_list]
        assert any(str(c).endswith("/RESULT.md") or "RESULT.md" in str(c) for c in calls)


def test_validate_attachment_rejects_dotdot():
    with pytest.raises(brief_mod.BriefError):
        brief_mod._validate_safe_attachment_basename("../x")


def test_inspect_ov_relay_invalid_brief_id():
    args = brief_mod.argparse.Namespace(
        brief="../../x",
        full=False,
        ov_relay=True,
        materialize=None,
        pull_dir=None,
        doc="auto",
        config=None,
    )
    with pytest.raises(brief_mod.BriefError):
        brief_mod._inspect_ov_relay(args)


def test_cli_inspect_experience_error_structured(capsys):
    args = brief_mod.argparse.Namespace(brief="x", ov_relay=True, full=False, config=None)
    with patch.object(brief_mod, "_inspect", side_effect=exp_mod.ExperienceError("unreachable", "down")):
        with pytest.raises(SystemExit) as ei:
            brief_mod.cli_inspect(args)
        assert ei.value.code == 1
    err = json.loads(capsys.readouterr().out)
    assert err["error"] == "unreachable"


def test_patrol_stall_when_fingerprint_unchanged():
    old = "2020-01-01T00:00:00Z"
    snap = {
        "threads": [
            {"id": "t1", "host": "h", "status": "running", "updated_at": old, "summary": "x"}
        ]
    }
    _, wm, _ = scan_snapshot(snap, watermark=None, prior_alerts=None)
    alerts2, _, _ = scan_snapshot(snap, watermark=wm, prior_alerts=[])
    assert any(a["kind"] == "stall" for a in alerts2)


def test_slim_read_stdin_invalid_utf8():
    import io

    from npc.slim import _read_input

    buf_stdin = MagicMock()
    buf_stdin.buffer = io.BytesIO(b"\xff\xfeok")
    with patch("npc.slim.sys.stdin", buf_stdin):
        text, _ = _read_input(None)
        assert "ok" in text or "\ufffd" in text