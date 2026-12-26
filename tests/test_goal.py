"""npc goal 子命令的本地离线、HTTP 模式、并发锁与重初始化测试。"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from npc import goal as goal_mod
from npc.cli import _build_parser, main


def _run_cli(argv: list[str], capsys) -> tuple[int, dict]:
    code = 0
    try:
        main(argv)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    out = capsys.readouterr().out.strip()
    return code, json.loads(out)


def _start_mock_viking(
    api_key: str,
    *,
    delete_delay: float = 0.0,
) -> tuple[ThreadingHTTPServer, dict[str, str], threading.Lock, threading.Thread]:
    store: dict[str, str] = {}
    mu = threading.Lock()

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
            with mu:
                val = store.get(uri)
            if val is None:
                self._send(404, {"status": "error"})
                return
            self._send(200, {"status": "ok", "result": val})

        def do_POST(self) -> None:
            if self.headers.get("X-API-Key") != api_key:
                self._send(401, {"status": "error"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            uri, mode = body["uri"], body.get("mode")
            with mu:
                if mode == "create":
                    if uri in store:
                        self._send(409, {"status": "error", "error": "already_exists"})
                        return
                    store[uri] = body["content"]
                elif mode == "append":
                    store[uri] = store.get(uri, "") + body["content"]
                else:
                    store[uri] = body["content"]
            self._send(200, {"status": "ok", "result": {"uri": uri}})

        def do_DELETE(self) -> None:
            if self.headers.get("X-API-Key") != api_key:
                self._send(401, {"status": "error"})
                return
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/api/v1/fs":
                self._send(404, {"status": "error"})
                return
            uri = urllib.parse.parse_qs(parsed.query).get("uri", [""])[0]
            if delete_delay:
                time.sleep(delete_delay)
            with mu:
                if uri not in store:
                    self._send(404, {"status": "error"})
                    return
                del store[uri]
            self._send(200, {"status": "ok", "result": {"deleted": uri}})

        def log_message(self, format: str, *args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, store, mu, thread


def _call_concurrent(argv_list: list[list[str]], monkeypatch) -> list[tuple[int, dict]]:
    parser = _build_parser()
    tls = threading.local()

    def capture_emit(data: dict) -> None:
        tls.last = data

    monkeypatch.setattr(goal_mod._io, "emit", capture_emit)
    barrier = threading.Barrier(len(argv_list))

    def worker(argv: list[str]) -> tuple[int, dict]:
        args = parser.parse_args(argv)
        tls.last = {}
        barrier.wait()
        code = 0
        try:
            args.handler(args)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
        return code, tls.last

    with ThreadPoolExecutor(max_workers=len(argv_list)) as ex:
        return list(ex.map(worker, argv_list))


def test_local_lifecycle_and_guards(tmp_path: Path, capsys) -> None:
    local = ["--local-dir", str(tmp_path), "--project", "demo-proj"]

    code, res = _run_cli(["goal", "status", *local], capsys)
    assert code == 3 and res["error"] == "not_initialized"

    code, res = _run_cli(["goal", "status", "--local-dir", str(tmp_path), "--project", "../bad"], capsys)
    assert code == 2 and res["error"] == "invalid_project"

    code, res = _run_cli(["goal", "init", *local, "--intent", "验证流程", "--actor", "session"], capsys)
    assert code == 2 and res["error"] == "permission_denied"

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

    code, res = _run_cli(["goal", "init", *local, "--intent", "覆盖"], capsys)
    assert code == 1 and res["error"] == "already_initialized"

    code, res = _run_cli(["goal", "update", *local, "--expect-rev", "99", "--stage", "executing"], capsys)
    assert code == 1 and res["error"] == "rev_conflict" and res["current_rev"] == 1

    for extra in (["--intent", "降低目标"], ["--redline", "新约束"], ["--clear-redlines"], ["--release-hold"]):
        code, res = _run_cli(["goal", "update", *local, "--expect-rev", "1", "--actor", "calibrator", *extra], capsys)
        assert code == 2 and res["error"] == "permission_denied"

    cyc = [{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}]
    code, res = _run_cli(["goal", "dag", *local, "--json", json.dumps(cyc)], capsys)
    assert code == 2 and res["error"] == "dag_cycle"
    code, res = _run_cli(["goal", "dag", *local, "--json", json.dumps([{"id": "a", "depends_on": ["missing"]}])], capsys)
    assert code == 2 and res["error"] == "unknown_dependency"

    code, res = _run_cli(
        ["goal", "node", *local, "--id", "explore-1", "--status", "done", "--note", "已确认", "--fact", "旧接口缺少字段"],
        capsys,
    )
    assert code == 0 and res["ready"] == ["exec-old-1"] and res["facts_added"] == 1
    assert "旧接口缺少字段" in (tmp_path / "demo-proj" / "live-memory.md").read_text(encoding="utf-8")

    patch = {
        "invalidate": ["exec-old-2"],
        "add_nodes": [{"id": "exec-new", "kind": "execute", "title": "新方案", "depends_on": ["explore-1"]}],
        "rejected_path": "旧方案路径",
    }
    code, s1 = _run_cli(
        [
            "goal", "steer", *local,
            "--level", "drift_check", "--message", "假设 A1 已失效",
            "--broken-assumption", "A1", "--dag-patch", json.dumps(patch, ensure_ascii=False),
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

    code, st = _run_cli(["goal", "status", *local, "--include-memory"], capsys)
    assert code == 0 and st["next_action"] == "decide" and "旧接口缺少字段" in st["live_memory"]
    assert len(st["nodes"]) == 3 and len(st["unconsumed_signals"]) == 1

    code, res = _run_cli(["goal", "decide", *local, "--signal-id", s1["signal_id"], "--dismiss"], capsys)
    assert code == 2

    bad_patch = {"add_nodes": [{"id": "x", "depends_on": ["y"]}, {"id": "y", "depends_on": ["x"]}]}
    code, res = _run_cli(
        ["goal", "decide", *local, "--signal-id", s1["signal_id"], "--accept", "--dag-patch", json.dumps(bad_patch)],
        capsys,
    )
    assert code == 2 and res["error"] == "dag_cycle"
    assert json.loads((tmp_path / "demo-proj" / "goal.json").read_text(encoding="utf-8"))["goal_rev"] == 1

    code, res = _run_cli(
        ["goal", "decide", *local, "--signal-id", s1["signal_id"], "--accept", "--reason", "确认换方案"],
        capsys,
    )
    assert code == 0 and res["goal_rev"] == 2
    assert set(res["invalidated"]) == {"exec-old-1", "exec-old-2"}
    assert res["ready"] == ["exec-new"]
    assert json.loads((tmp_path / "demo-proj" / "goal.json").read_text(encoding="utf-8"))["rejected_paths"][0]["path"] == "旧方案路径"

    code, res = _run_cli(
        ["goal", "decide", *local, "--signal-id", s1["signal_id"], "--dismiss", "--reason", "重复"], capsys
    )
    assert code == 1 and res["error"] == "already_decided"

    code, s3 = _run_cli(["goal", "steer", *local, "--level", "drift_check", "--message", "可选建议"], capsys)
    assert code == 0
    code, res = _run_cli(["goal", "decide", *local, "--signal-id", s3["signal_id"], "--dismiss", "--reason", "暂不调整"], capsys)
    assert code == 0 and res["decision"] == "dismiss" and res["goal_rev"] == 3

    code, hold = _run_cli(["goal", "steer", *local, "--level", "hard_hold", "--message", "人类改向", "--actor", "human"], capsys)
    assert code == 0
    code, st = _run_cli(["goal", "status", *local], capsys)
    assert code == 0 and st["next_action"] == "hold"
    code, res = _run_cli(["goal", "decide", *local, "--signal-id", hold["signal_id"], "--dismiss", "--reason", "尝试绕过"], capsys)
    assert code == 2 and res["error"] == "permission_denied"
    code, res = _run_cli(
        ["goal", "update", *local, "--expect-rev", "3", "--actor", "human", "--release-hold", "--intent", "新核心目标"],
        capsys,
    )
    assert code == 0 and res["goal_rev"] == 4 and hold["signal_id"] in res["released_holds"]
    code, st = _run_cli(["goal", "status", *local], capsys)
    assert code == 0 and st["next_action"] == "advance" and st["intent"] == "新核心目标"

    code, res = _run_cli(["goal", "node", *local, "--id", "exec-new", "--status", "done"], capsys)
    assert code == 0
    code, st = _run_cli(["goal", "status", *local], capsys)
    assert code == 0 and st["next_action"] == "completed"


def test_init_force_clears_steering_and_memory(tmp_path: Path, capsys) -> None:
    local = ["--local-dir", str(tmp_path), "--project", "reset-proj"]
    code, _ = _run_cli(["goal", "init", *local, "--intent", "旧目标"], capsys)
    assert code == 0
    code, _ = _run_cli(["goal", "dag", *local, "--add-node", json.dumps({"id": "old-n", "title": "旧节点"})], capsys)
    assert code == 0
    code, _ = _run_cli(["goal", "node", *local, "--id", "old-n", "--fact", "旧周期事实"], capsys)
    assert code == 0

    code, s_drift = _run_cli(["goal", "steer", *local, "--level", "drift_check", "--message", "旧偏离"], capsys)
    assert code == 0
    code, _ = _run_cli(["goal", "decide", *local, "--signal-id", s_drift["signal_id"], "--dismiss", "--reason", "已驳回"], capsys)
    assert code == 0

    code, _ = _run_cli(["goal", "steer", *local, "--level", "hard_hold", "--message", "旧暂停", "--actor", "human"], capsys)
    assert code == 0
    code, _ = _run_cli(["goal", "update", *local, "--expect-rev", "2", "--actor", "human", "--release-hold"], capsys)
    assert code == 0

    new_dag = [{"id": "new-n", "title": "新节点"}]
    code, _ = _run_cli(["goal", "init", *local, "--intent", "新目标", "--dag-json", json.dumps(new_dag), "--force"], capsys)
    assert code == 0
    code, st = _run_cli(["goal", "status", *local, "--include-memory"], capsys)
    assert code == 0
    assert st["unconsumed_signals"] == []
    assert st["next_action"] == "advance"
    assert "旧周期事实" not in st["live_memory"]
    assert not (tmp_path / "reset-proj" / "steering.jsonl").exists()


def test_local_concurrent_update_and_steer(tmp_path: Path, monkeypatch, capsys) -> None:
    local = ["--local-dir", str(tmp_path), "--project", "conc-local"]
    code, _ = _run_cli(["goal", "init", *local, "--intent", "并发测试"], capsys)
    assert code == 0

    update_cmds = [
        ["goal", "update", *local, "--expect-rev", "1", "--stage", "executing"],
        *[["goal", "update", *local, "--expect-rev", "1", "--assumption", f"A{i}:假设{i}"] for i in range(5)],
    ]
    results = _call_concurrent(update_cmds, monkeypatch)
    ok = [r for r in results if r[0] == 0]
    conflicts = [r for r in results if r[0] == 1 and r[1].get("error") == "rev_conflict"]
    assert len(ok) == 1 and ok[0][1]["goal_rev"] == 2
    assert len(conflicts) == 5

    steer_cmds = [
        ["goal", "steer", *local, "--level", "drift_check", "--message", f"重复{i}", "--dedupe-key", "same-key"]
        for i in range(6)
    ]
    s_results = _call_concurrent(steer_cmds, monkeypatch)
    assert all(c == 0 for c, _ in s_results)
    assert sum(1 for _, d in s_results if d["deduped"] is False) == 1
    assert sum(1 for _, d in s_results if d["deduped"] is True) == 5
    assert len({d["signal_id"] for _, d in s_results}) == 1
    lines = (tmp_path / "conc-local" / "steering.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


def test_viking_http_mode_concurrency_and_non_git_cwd(tmp_path: Path, monkeypatch, capsys) -> None:
    api_key = "test-key-123"
    server, store, mu, thread = _start_mock_viking(api_key)
    port = server.server_address[1]
    try:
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
        code, res = _run_cli(["goal", "init", *base, "--intent", "错误密钥", "--api-key", "wrong", "--force"], capsys)
        assert code == 1 and res["error"] == "http_401"

        # 模拟过期锁，验证会自动清理并继续成功写入
        with mu:
            store["viking://resources/projects/http-proj/_goal_lock.json"] = json.dumps(
                {"token": "deadbeef00000001", "owner": "dead", "expires_at": time.time() - 10}
            )
        update_cmds = [
            ["goal", "update", *base, "--expect-rev", "1", "--stage", "executing"],
            *[["goal", "update", *base, "--expect-rev", "1", "--assumption", f"A{i}:假设{i}"] for i in range(5)],
        ]
        results = _call_concurrent(update_cmds, monkeypatch)
        ok = [r for r in results if r[0] == 0]
        conflicts = [r for r in results if r[0] == 1 and r[1].get("error") == "rev_conflict"]
        assert len(ok) == 1 and ok[0][1]["goal_rev"] == 2
        assert len(conflicts) == 5

        steer_cmds = [
            ["goal", "steer", *base, "--level", "drift_check", "--message", f"重复{i}", "--dedupe-key", "http-same"]
            for i in range(6)
        ]
        s_results = _call_concurrent(steer_cmds, monkeypatch)
        assert all(c == 0 for c, _ in s_results)
        assert sum(1 for _, d in s_results if d["deduped"] is False) == 1
        assert sum(1 for _, d in s_results if d["deduped"] is True) == 5
        assert len({d["signal_id"] for _, d in s_results}) == 1
        with mu:
            assert not any(
                k.endswith("/_goal_lock.json") or "/_goal_evict_" in k
                for k in store
            )
            sig_lines = store["viking://resources/projects/http-proj/steering.jsonl"].splitlines()
        assert len(sig_lines) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_viking_stale_lock_eviction_race(tmp_path: Path, monkeypatch, capsys) -> None:
    api_key = "test-key-evict"
    server, store, mu, thread = _start_mock_viking(api_key, delete_delay=0.02)
    port = server.server_address[1]
    try:
        non_git = tmp_path / "plain-evict"
        non_git.mkdir()
        monkeypatch.chdir(non_git)
        monkeypatch.delenv("NPC_GOAL_LOCAL_DIR", raising=False)
        monkeypatch.setenv("OPENVIKING_BASE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("OPENVIKING_API_KEY", api_key)

        base = ["--project", "evict-proj"]
        code, res = _run_cli(["goal", "init", *base, "--intent", "过期锁竞态"], capsys)
        assert code == 0 and res["goal_rev"] == 1

        with mu:
            store["viking://resources/projects/evict-proj/_goal_lock.json"] = json.dumps(
                {"token": "deadbeef00000002", "owner": "dead", "expires_at": time.time() - 10}
            )
        update_cmds = [
            ["goal", "update", *base, "--expect-rev", "1", "--stage", "executing"],
            *[["goal", "update", *base, "--expect-rev", "1", "--assumption", f"A{i}:假设{i}"] for i in range(5)],
        ]
        results = _call_concurrent(update_cmds, monkeypatch)
        ok = [r for r in results if r[0] == 0]
        conflicts = [r for r in results if r[0] == 1 and r[1].get("error") == "rev_conflict"]
        assert len(ok) == 1 and ok[0][1]["goal_rev"] == 2
        assert len(conflicts) == 5
        with mu:
            assert not any(
                k.endswith("/_goal_lock.json") or "/_goal_evict_" in k
                for k in store
            )
            final_goal = json.loads(store["viking://resources/projects/evict-proj/goal.json"])
        assert final_goal["goal_rev"] == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_viking_evict_gen_and_lease_guard(tmp_path: Path, monkeypatch, capsys) -> None:
    import pytest

    api_key = "test-key-lease"
    server, store, mu, thread = _start_mock_viking(api_key)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    try:
        non_git = tmp_path / "plain-lease"
        non_git.mkdir()
        monkeypatch.chdir(non_git)
        monkeypatch.delenv("NPC_GOAL_LOCAL_DIR", raising=False)
        monkeypatch.setenv("OPENVIKING_BASE_URL", base_url)
        monkeypatch.setenv("OPENVIKING_API_KEY", api_key)

        base = ["--project", "lease-proj"]
        code, _ = _run_cli(["goal", "init", *base, "--intent", "旧目标"], capsys)
        assert code == 0

        # 1. 遗留的已过期锁和 _0.json 回收凭证，应自动递增到 _1.json 恢复并清理
        with mu:
            store["viking://resources/projects/lease-proj/_goal_lock.json"] = json.dumps(
                {"token": "deadbeef00000003", "owner": "dead", "expires_at": time.time() - 10}
            )
            store["viking://resources/projects/lease-proj/_goal_evict_deadbeef00000003_0.json"] = json.dumps(
                {"by": "deadbeef00000004", "expires_at": time.time() - 5}
            )
        code, res = _run_cli(["goal", "update", *base, "--expect-rev", "1", "--stage", "executing"], capsys)
        assert code == 0 and res["goal_rev"] == 2
        with mu:
            assert not any(k.endswith("/_goal_lock.json") or "/_goal_evict_" in k for k in store)

        # 2. 短 TTL 下多步操作自动续期可成功
        vs = goal_mod.VikingStore(goal_mod.experience.Client(base_url, api_key, 50), "lease-proj")
        with vs.lock("renew-test", ttl_sec=0.3):
            time.sleep(0.18)
            vs.write_text("live-memory.md", "# renewed\n")
            with mu:
                refreshed = json.loads(store["viking://resources/projects/lease-proj/_goal_lock.json"])
            assert refreshed["expires_at"] > time.time()

        # 3. 持锁期间锁被外部替换时，写业务文件抛 lock_lost 且不覆盖新数据
        goal_uri = "viking://resources/projects/lease-proj/goal.json"
        with mu:
            before = store[goal_uri]
        with pytest.raises(goal_mod.GoalError) as exc_info:
            with vs.lock("stolen-test", ttl_sec=0.3):
                with mu:
                    store["viking://resources/projects/lease-proj/_goal_lock.json"] = json.dumps(
                        {"token": "otherholder1234", "owner": "other", "expires_at": time.time() + 30}
                    )
                vs.write_text("goal.json", '{"intent":"corrupt"}\n')
        assert exc_info.value.code == "lock_lost" and exc_info.value.exit_code == 1
        with mu:
            assert store[goal_uri] == before
            assert json.loads(store["viking://resources/projects/lease-proj/_goal_lock.json"])["token"] == "otherholder1234"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
