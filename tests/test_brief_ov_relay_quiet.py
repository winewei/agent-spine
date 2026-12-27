"""brief quiet / ov-relay / bg-sync hooks."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from npc import brief as brief_mod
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