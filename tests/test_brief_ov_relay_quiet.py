"""brief quiet / ov-relay / bg-sync hooks."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from npc import brief as brief_mod
from npc import brief_ov as npc_brief_ov_real
from npc.brief_ov import ov_spawn_message, record_quiet_line
from npc.cli import main


def test_ov_spawn_message_mentions_inspect():
    msg = ov_spawn_message("task-abc", "do thing")
    assert "task-abc" in msg
    assert "--ov-relay" in msg


def test_record_quiet_done_line():
    line = record_quiet_line(
        brief_id="b1",
        status="DONE",
        verify_rc=0,
        pointer="ptr",
        callback_message="[CALLBACK] x",
    )
    assert line == "DONE b1 verify_rc=0 ptr"


def test_pack_quiet_stdout(fake_repo: Path, capsys, monkeypatch) -> None:
    monkeypatch.chdir(fake_repo)
    try:
        main(
            [
                "brief",
                "pack",
                "--slug",
                "q",
                "--summary",
                "hi",
                "--body",
                "hello",
                "--quiet",
            ]
        )
    except SystemExit:
        pass
    out = capsys.readouterr().out.strip()
    assert out and not out.startswith("{")


@patch.object(brief_mod, "brief_ov")
def test_pack_ov_relay_spawn(mock_ov: MagicMock, fake_repo: Path, monkeypatch) -> None:
    monkeypatch.chdir(fake_repo)
    mock_ov.open_client.return_value = MagicMock()
    mock_ov.ov_spawn_message.return_value = "short ov msg"
    args = brief_mod.argparse.Namespace(
        slug="ov",
        role="implement",
        summary="sum",
        goal=None,
        paths=[],
        body="x",
        body_file=None,
        stdin=False,
        verify=None,
        project=None,
        node=None,
        from_key=None,
        to_key=None,
        hop=1,
        reply_chain=None,
        trace=None,
        repo_path=None,
        host=None,
        layout=None,
        sync_mode=None,
        sync=False,
        remote=None,
        branch=None,
        mesh_file=None,
        timezone=None,
        config=None,
        ov_relay=True,
        bg_sync=False,
        quiet=False,
    )
    out = brief_mod._pack(args)
    assert out.get("ov_relay") is True
    assert out["spawn_message"] == "short ov msg"
    mock_ov.open_client.assert_called()


@patch.object(brief_mod, "brief_ov")
def test_inspect_ov_relay_full_auto_falls_back_to_brief(mock_ov: MagicMock) -> None:
    client = MagicMock()
    mock_ov.open_client.return_value = client

    def read_side(_client, uri: str) -> str | None:
        if uri.endswith("/RESULT.md"):
            return None
        if uri.endswith("/BRIEF.md"):
            return "# task body\n"
        if uri.endswith("/meta.json"):
            return json.dumps({"brief_id": "bid", "summary": "s", "paths": []})
        return None

    mock_ov.read_text.side_effect = read_side
    mock_ov.brief_uri.side_effect = npc_brief_ov_real.brief_uri
    args = brief_mod.argparse.Namespace(
        brief="bid",
        full=True,
        ov_relay=True,
        materialize=None,
        pull_dir=None,
        doc="auto",
        config=None,
    )
    text = brief_mod._inspect_ov_relay(args)
    assert text == "# task body\n"


@patch.object(brief_mod, "brief_ov")
def test_inspect_ov_relay_materialize_downloads_attachments(mock_ov: MagicMock, tmp_path: Path) -> None:
    client = MagicMock()
    mock_ov.open_client.return_value = client
    meta = {"brief_id": "bid", "paths": ["/tmp/upstream/RESULT.md@abc"]}
    result = {"paths": ["patch/foo.patch"]}

    def read_side(_client, uri: str) -> str | None:
        if uri.endswith("/meta.json"):
            return json.dumps(meta)
        if uri.endswith("/RESULT.json"):
            return json.dumps(result)
        if uri.endswith("/attachments/RESULT.md"):
            return "result text"
        if uri.endswith("/attachments/foo.patch"):
            return "patch body"
        return "x"

    mock_ov.read_text.side_effect = read_side
    mock_ov.brief_uri.side_effect = npc_brief_ov_real.brief_uri
    dest = tmp_path / "mat"
    args = brief_mod.argparse.Namespace(
        brief="bid",
        full=False,
        ov_relay=True,
        materialize=str(dest),
        pull_dir=None,
        doc="auto",
        config=None,
    )
    payload = brief_mod._inspect_ov_relay(args)
    assert payload["attachments"] == ["RESULT.md", "foo.patch"]
    assert (dest / "attachments" / "RESULT.md").read_text() == "result text"
    assert (dest / "attachments" / "foo.patch").read_text() == "patch body"


@patch.object(brief_mod, "_ov_materialize_brief_from_relay")
@patch.object(brief_mod, "_pre_sync_rebase_push")
def test_record_ov_relay_skips_pre_sync_and_materializes(
    mock_pre: MagicMock,
    mock_mat: MagicMock,
    fake_repo: Path,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(fake_repo)
    brief_dir = tmp_path / "local-brief"
    brief_dir.mkdir()
    (brief_dir / "meta.json").write_text(
        json.dumps(
            {
                "brief_id": "remote-bid",
                "slug": "remote-bid",
                "summary": "s",
                "verify_cmd": None,
            }
        ),
        encoding="utf-8",
    )
    mock_mat.return_value = brief_dir
    args = brief_mod.argparse.Namespace(
        brief="remote-bid",
        ov_relay=True,
        sync=False,
        bg_sync=False,
        run_verify=False,
        skip_verify_reason=None,
        status="PENDING",
        summary="done",
        paths=[],
        result_md=None,
        facts=[],
        repo_path=None,
        sync_mode="auto",
        config=None,
    )
    with patch.object(brief_mod, "_resolve_effective_config") as mock_eff:
        eff = MagicMock()
        eff.sync_mode = "auto"
        eff.repo_path = fake_repo
        eff.host = "local"
        eff.timezone = "UTC"
        eff.local_briefs_root = tmp_path
        mock_eff.return_value = eff
        with patch.object(brief_mod, "_resolve_brief_dir", side_effect=brief_mod.BriefError("brief_not_found", "x")):
            with patch.object(brief_mod, "_ov_relay_upload_record"):
                with patch.object(brief_mod, "_atomic_write_json"):
                    payload, code = brief_mod._record(args)
    mock_pre.assert_not_called()
    mock_mat.assert_called_once()
    assert code == 0
    assert payload.get("brief_id") == "remote-bid"