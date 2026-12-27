"""Regression tests for Grok-4.7 review + three-machine friction fixes."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from npc import brief as brief_mod
from npc.brief_ov import experience as exp_mod
from npc.patrol import scan_snapshot


def test_extract_ov_brief_id_rejects_traversal():
    with pytest.raises(brief_mod.BriefError) as ei:
        brief_mod._extract_ov_brief_id("../evil")
    assert ei.value.code == "invalid_brief_id"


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