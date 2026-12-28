"""npc patrol scan tests."""

from __future__ import annotations

import json
from pathlib import Path

from npc.patrol import scan_snapshot


def test_watermark_skips_unchanged_threads():
    snap = {
        "threads": [
            {
                "id": "t1",
                "host": "mbp",
                "status": "running",
                "updated_at": "2026-01-01T00:00:00Z",
                "summary": "work",
            }
        ]
    }
    alerts1, wm1, rows1 = scan_snapshot(snap, watermark=None, prior_alerts=None)
    assert len(rows1) == 1
    alerts2, wm2, rows2 = scan_snapshot(snap, watermark=wm1, prior_alerts=alerts1)
    assert rows2 == [] and alerts2 == []


def test_stall_and_prior_alerts(tmp_path: Path):
    old = "2020-01-01T00:00:00Z"
    snap = {
        "threads": [
            {"id": "t-stall", "host": "mini", "status": "running", "updated_at": old, "summary": "stuck"}
        ]
    }
    alerts, wm, _ = scan_snapshot(snap, watermark=None, prior_alerts=None)
    assert any(a["kind"] == "stall" for a in alerts)
    alerts2, _, _ = scan_snapshot(snap, watermark=wm, prior_alerts=alerts)
    assert not any(a["kind"] == "stall" for a in alerts2)


def test_cli_scan_json(tmp_path: Path, capsys) -> None:
    snap = tmp_path / "snap.json"
    snap.write_text(
        json.dumps({"threads": [{"id": "a", "host": "h", "updated_at": "2026-01-01T00:00:00Z"}]}),
        encoding="utf-8",
    )
    from npc.cli import main

    try:
        main(["patrol", "scan", "--input", str(snap), "--json"])
    except SystemExit:
        pass
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True