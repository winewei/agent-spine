"""goal CLI UX: --summary alias and strict decide dag-patch keys."""

from __future__ import annotations

import json
from pathlib import Path

from npc.cli import main


def _run(argv: list[str], capsys, tmp_path: Path) -> tuple[int, dict]:
    local = ["--project", "ux-proj", "--local-dir", str(tmp_path)]
    code = 0
    try:
        main(["goal", "init", *local, "--intent", "test"])
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    capsys.readouterr()
    try:
        main(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    out = capsys.readouterr().out.strip()
    return code, json.loads(out)


def test_goal_node_summary_alias(tmp_path: Path, capsys) -> None:
    local = ["--project", "ux-proj", "--local-dir", str(tmp_path)]
    main(["goal", "init", *local, "--intent", "test", "--dag-json", json.dumps([{"id": "n1"}])])
    capsys.readouterr()
    try:
        main(["goal", "node", *local, "--id", "n1", "--summary", "via summary"])
    except SystemExit:
        pass
    out = json.loads(capsys.readouterr().out)
    assert out["node"]["note"] == "via summary"


def test_decide_rejects_unknown_dag_patch_keys(tmp_path: Path, capsys) -> None:
    local = ["--project", "ux-proj", "--local-dir", str(tmp_path)]
    try:
        main(["goal", "init", *local, "--intent", "test"])
    except SystemExit:
        pass
    capsys.readouterr()
    try:
        main(["goal", "steer", *local, "--level", "drift_check", "--message", "m"])
    except SystemExit:
        pass
    capsys.readouterr()
    try:
        main(["goal", "status", *local])
    except SystemExit:
        pass
    status = json.loads(capsys.readouterr().out)
    sid = status["unconsumed_signals"][0]["signal_id"]
    code = 0
    try:
        main(
            [
                "goal",
                "decide",
                *local,
                "--signal-id",
                sid,
                "--accept",
                "--dag-patch",
                json.dumps({"upsert_nodes": []}),
            ]
        )
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    err = json.loads(capsys.readouterr().out)
    assert code == 2
    assert err["error"] == "invalid_dag_patch"
    assert "upsert_nodes" in err["message"] or "允许" in err["message"]