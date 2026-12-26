"""npc goal 子命令的本地离线与 HTTP 模式测试。"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from npc.cli import main


def _run_cli(argv: list[str], capsys) -> tuple[int, dict]:
    code = 0
    try:
        main(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    out = capsys.readouterr().out.strip()
    return code, json.loads(out)


def test_local_lifecycle_and_guards(tmp_path: Path, capsys) -> None:
    local = ["--local-dir", str(tmp_path), "--project", "demo-proj"]

    # 未初始化
    code, res = _run_cli(["goal", "status", *local], capsys)
    assert code == 3 and res["error"] == "not_initialized"

    # 非法项目名
    code, res = _run_cli(["goal", "status", "--local-dir", str(tmp_path), "--project", "../bad"], capsys)
    assert code == 2 and res["error"] == "invalid_project"

    # 非 human 初始化被拒
    code, res = _run_cli(
        ["goal", "init", *local, "--intent", "验证流程", "--actor", "session"], capsys
    )
    assert code == 2 and res["error"] == "permission_denied"

    # 初始化目标与 DAG
    dag = [
        {"id": "explore-1", "kind": "explore", "title": "排查现状"},
        {"id": "exec-old-1", "kind": "execute", "title": "旧方案一", "depends_on": ["explore-1"], "assumes": ["A1"]},
        {"id": "exec-old-2", "kind": "execute", "title": "旧方案二", "depends_on": ["exec-old-1"]},
    ]
    code, res = _run_cli(
        [
            "goal", "init", *local,
            "--intent", "完成任务改造",
            "--redline", "不动生产库",
            "--assumption", "A1:接口兼容|出现字段变更时停止",
            "--dag-json", json.dumps(dag, ensure_ascii=False),
        ],
        capsys,
    )
    assert code == 0 and res["goal_rev"] == 1 and res["ready"] == ["explore-1"]
    assert (tmp_path / "demo-proj" / "goal.md").is_file()
    assert (tmp_path / "demo-proj" / "live-memory.md").is_file()

    # 重复初始化需 --force
    code, res = _run_cli(["goal", "init", *local, "--intent", "覆盖"], capsys)
    assert code == 1 and res["error"] == "already_initialized"

    # 乐观锁冲突
    code, res = _run_cli(
        ["goal", "update", *local, "--expect-rev", "99", "--stage", "executing"], capsys
    )
    assert code == 1 and res["error"] == "rev_conflict" and res["current_rev"] == 1

    # 非 human 改第 1 层被拒
    for extra in (["--intent", "降低目标"], ["--redline", "新约束"], ["--clear-redlines"], ["--release-hold"]):
        code, res = _run_cli(
            ["goal", "update", *local, "--expect-rev", "1", "--actor", "calibrator", *extra], capsys
        )
        assert code == 2 and res["error"] == "permission_denied"

    # DAG 环检测与未知依赖
    cyc = [{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}]
    code, res = _run_cli(["goal", "dag", *local, "--json", json.dumps(cyc)], capsys)
    assert code == 2 and res["error"] == "dag_cycle"
    code, res = _run_cli(
        ["goal", "dag", *local, "--json", json.dumps([{"id": "a", "depends_on": ["missing"]}])], capsys
    )
    assert code == 2 and res["error"] == "unknown_dependency"

    # 完成 explore-1 并写事实
    code, res = _run_cli(
        ["goal", "node", *local, "--id", "explore-1", "--status", "done", "--note", "已确认", "--fact", "旧接口缺少字段"],
        capsys,
    )
    assert code == 0 and res["ready"] == ["exec-old-1"] and res["facts_added"] == 1
    assert "旧接口缺少字段" in (tmp_path / "demo-proj" / "live-memory.md").read_text(encoding="utf-8")

    # L2 信号投递与去重
    patch = {
        "invalidate": ["exec-old-2"],
        "add_nodes": [{"id": "exec-new", "kind": "execute", "title": "新方案", "depends_on": ["explore-1"]}],
        "rejected_path": "旧方案路径",
    }
    code, s1 = _run_cli(
        [
            "goal", "steer", *local,
            "--level", "drift_check",
            "--message", "假设 A1 已失效",
            "--broken-assumption", "A1",
            "--dag-patch", json.dumps(patch, ensure_ascii=False),
            "--dedupe-key", "k-a1",
        ],
        capsys,
    )
    assert code == 0 and s1["deduped"] is False
    code, s2 = _run_cli(
        ["goal", "steer", *local, "--level", "drift_check", "--summary", "重复投递", "--dedupe-key", "k-a1"],
        capsys,
    )
    assert code == 0 and s2["deduped"] is True and s2["signal_id"] == s1["signal_id"]

    # status 应提示 decide
    code, st = _run_cli(["goal", "status", *local, "--include-memory"], capsys)
    assert code == 0 and st["next_action"] == "decide" and "旧接口缺少字段" in st["live_memory"]
    assert len(st["nodes"]) == 3 and len(st["unconsumed_signals"]) == 1

    # 驳回时缺 reason 被拒
    code, res = _run_cli(["goal", "decide", *local, "--signal-id", s1["signal_id"], "--dismiss"], capsys)
    assert code == 2

    # 采纳后校验失败不污染原文件
    bad_patch = {"add_nodes": [{"id": "x", "depends_on": ["y"]}, {"id": "y", "depends_on": ["x"]}]}
    code, res = _run_cli(
        [
            "goal", "decide", *local, "--signal-id", s1["signal_id"],
            "--accept", "--dag-patch", json.dumps(bad_patch),
        ],
        capsys,
    )
    assert code == 2 and res["error"] == "dag_cycle"
    assert json.loads((tmp_path / "demo-proj" / "goal.json").read_text(encoding="utf-8"))["goal_rev"] == 1

    # 正式采纳
    code, res = _run_cli(
        ["goal", "decide", *local, "--signal-id", s1["signal_id"], "--accept", "--reason", "确认换方案"],
        capsys,
    )
    assert code == 0 and res["goal_rev"] == 2
    assert set(res["invalidated"]) == {"exec-old-1", "exec-old-2"}
    assert res["ready"] == ["exec-new"]
    goal_doc = json.loads((tmp_path / "demo-proj" / "goal.json").read_text(encoding="utf-8"))
    assert goal_doc["rejected_paths"][0]["path"] == "旧方案路径"

    # 重复裁决被拒
    code, res = _run_cli(
        ["goal", "decide", *local, "--signal-id", s1["signal_id"], "--dismiss", "--reason", "重复"], capsys
    )
    assert code == 1 and res["error"] == "already_decided"

    # 投递 L2 再驳回
    code, s3 = _run_cli(
        ["goal", "steer", *local, "--level", "drift_check", "--message", "可选建议"], capsys
    )
    assert code == 0
    code, res = _run_cli(
        ["goal", "decide", *local, "--signal-id", s3["signal_id"], "--dismiss", "--reason", "暂不调整"], capsys
    )
    assert code == 0 and res["decision"] == "dismiss" and res["goal_rev"] == 3

    # hard_hold 抢占，仅 human 可解除
    code, hold = _run_cli(
        ["goal", "steer", *local, "--level", "hard_hold", "--message", "人类改向", "--actor", "human"], capsys
    )
    assert code == 0
    code, st = _run_cli(["goal", "status", *local], capsys)
    assert code == 0 and st["next_action"] == "hold"
    code, res = _run_cli(
        ["goal", "decide", *local, "--signal-id", hold["signal_id"], "--dismiss", "--reason", "尝试绕过"], capsys
    )
    assert code == 2 and res["error"] == "permission_denied"
    code, res = _run_cli(
        ["goal", "update", *local, "--expect-rev", "3", "--actor", "human", "--release-hold", "--intent", "新核心目标"],
        capsys,
    )
    assert code == 0 and res["goal_rev"] == 4 and hold["signal_id"] in res["released_holds"]
    code, st = _run_cli(["goal", "status", *local], capsys)
    assert code == 0 and st["next_action"] == "advance" and st["intent"] == "新核心目标"

    # 完成全部有效节点 -> completed
    code, res = _run_cli(["goal", "node", *local, "--id", "exec-new", "--status", "done"], capsys)
    assert code == 0
    code, st = _run_cli(["goal", "status", *local], capsys)
    assert code == 0 and st["next_action"] == "completed"


def test_viking_http_mode_and_non_git_cwd(tmp_path: Path, monkeypatch, capsys) -> None:
    store: dict[str, str] = {}
    api_key = "test-key-123"

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.headers.get("X-API-Key") != api_key:
                self._send(401, {"status": "error"})
                return
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/api/v1/content/read":
                self._send(404, {"status": "error"})
                return
            uri = urllib.parse.parse_qs(parsed.query).get("uri", [""])[0]
            if uri not in store:
                self._send(404, {"status": "error"})
                return
            self._send(200, {"status": "ok", "result": store[uri]})

        def do_POST(self) -> None:
            if self.headers.get("X-API-Key") != api_key:
                self._send(401, {"status": "error"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            uri = body["uri"]
            if body.get("mode") == "append":
                store[uri] = store.get(uri, "") + body["content"]
            else:
                store[uri] = body["content"]
            self._send(200, {"status": "ok", "result": {"uri": uri}})

        def log_message(self, format: str, *args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 切到非 git 目录验证不报错
        non_git = tmp_path / "plain"
        non_git.mkdir()
        monkeypatch.chdir(non_git)
        monkeypatch.delenv("NPC_GOAL_LOCAL_DIR", raising=False)
        monkeypatch.setenv("OPENVIKING_BASE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("OPENVIKING_API_KEY", api_key)

        base = ["--project", "http-proj"]
        code, res = _run_cli(["goal", "init", *base, "--intent", "HTTP 验证"], capsys)
        assert code == 0 and res["goal_rev"] == 1
        code, res = _run_cli(["goal", "dag", *base, "--add-node", json.dumps({"id": "n1", "title": "节点1"})], capsys)
        assert code == 0 and res["ready"] == ["n1"]
        code, res = _run_cli(["goal", "node", *base, "--id", "n1", "--fact", "第一条事实"], capsys)
        assert code == 0 and res["facts_added"] == 1
        code, res = _run_cli(["goal", "status", *base, "--include-memory"], capsys)
        assert code == 0 and res["next_action"] == "advance" and "第一条事实" in res["live_memory"]
        code, res = _run_cli(
            ["goal", "init", *base, "--intent", "错误密钥", "--api-key", "wrong", "--force"], capsys
        )
        assert code == 1 and res["error"] == "http_401"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
