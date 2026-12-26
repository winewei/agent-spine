"""npc brief 全面测试：零硬编码守护、零配置本地模式、rebase-push、branch-mr、跨主机 mesh 与校验门禁。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from npc import brief as _brief, cli as _cli, config as _config


def _run_cli(
    argv: list[str],
    *,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    try:
        _cli.main(argv)
        code = 0
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 1
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _run_json(
    argv: list[str],
    *,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict]:
    code, out, _ = _run_cli(argv, capsys=capsys)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected single-line JSON, got: {out!r}"
    return code, json.loads(lines[0])


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_bare_and_clones(tmp_path: Path, names: tuple[str, ...] = ("host-a", "host-b")) -> tuple[Path, dict[str, Path]]:
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True, text=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True, text=True)
    _git(seed, "config", "user.email", "seed@test.local")
    _git(seed, "config", "user.name", "Seed")
    _git(seed, "checkout", "-B", "main")
    (seed / "README.md").write_text("# tasks\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "push", "-u", "origin", "main")

    clones: dict[str, Path] = {}
    for name in names:
        c = tmp_path / name
        subprocess.run(["git", "clone", "-b", "main", str(bare), str(c)], check=True, capture_output=True, text=True)
        _git(c, "config", "user.email", f"{name}@test.local")
        _git(c, "config", "user.name", name)
        clones[name] = c
    return bare, clones


# ============================================================
# 1. 静态零硬编码守护测试
# ============================================================


def test_src_npc_no_personal_hardcoded_literals():
    src_dir = Path(__file__).resolve().parent.parent / "src" / "npc"
    forbidden = (
        "/Users/" + "alpha",
        "agent-" + "tasks",
        "mbp-" + "m3",
        "mac-" + "mini",
        ".t3/" + "thread-mesh.json",
    )
    for target in (src_dir / "brief.py", src_dir / "config.py", src_dir / "cli.py"):
        text = target.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in text, f"发现禁止的个人硬编码 {needle!r} 于 {target}"


# ============================================================
# 2. 开源零配置默认（sync_mode="none"，非 git、非 openspec、零 git 调用）
# ============================================================


def test_zero_config_local_mode_no_git_calls(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "plain-dir"
    work.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(fake_home))

    called_cmds: list[object] = []
    real_run = subprocess.run

    def _spy(cmd, *args, **kwargs):
        called_cmds.append(cmd)
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            raise AssertionError(f"sync_mode=none 不应调用 git: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "plain-task",
            "--summary",
            "在无 openspec、非 git 目录下零配置打包",
            "--body",
            "# Detailed Body\nhello\n",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["ok"] is True
    assert pack_out["storage_mode"] == "local"
    assert pack_out["sync_mode"] == "none"
    assert pack_out["synced"] is False
    expected_root = fake_home / "task_log" / str(work.resolve()).replace("/", "-") / "briefs"
    assert Path(pack_out["brief_dir"]).is_relative_to(expected_root)
    assert (Path(pack_out["brief_dir"]) / "meta.json").is_file()
    assert (Path(pack_out["brief_dir"]) / "BRIEF.md").is_file()
    assert called_cmds == []

    code, insp = _run_json(["brief", "inspect", "--brief", pack_out["brief_id"]], capsys=capsys)
    assert code == 0
    assert insp["status"] == "PENDING"
    assert insp["done"] is False
    assert called_cmds == []


def test_task_log_dir_global_override(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "work"
    work.mkdir()
    custom_log = tmp_path / "custom-log"
    monkeypatch.chdir(work)

    code, out = _run_json(
        [
            "--task-log-dir",
            str(custom_log),
            "brief",
            "pack",
            "--slug",
            "override-dir",
            "--goal",
            "验证全局 --task-log-dir 覆盖",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert Path(out["brief_dir"]).is_relative_to(custom_log.resolve() / "briefs")


# ============================================================
# 3. 多形态 --path 免拷贝直传 + 长摘要仅告警不报错
# ============================================================


def test_multi_path_zero_copy_and_long_summary_warning(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    existing = tmp_path / "existing-spec.md"
    existing.write_text("do not copy me into BRIEF.md\n", encoding="utf-8")
    existing_ref = tmp_path / "other.md"
    existing_ref.write_text("second file\n", encoding="utf-8")

    long_summary = "长摘要测试-" + ("非常重要" * 80)  # 远超 250 字符 & 320B
    assert len(long_summary) > 250

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "zero-copy",
            "--summary",
            long_summary,
            "--path",
            str(existing),
            "--ref",
            str(existing_ref),
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["ok"] is True
    assert pack_out["warning"] == "summary_long_prefer_file"
    assert pack_out["spawn_bytes"] > 320
    assert str(existing.resolve()) in pack_out["paths"]
    assert str(existing_ref.resolve()) in pack_out["paths"]
    # 无 --body 且无 repo_path 时不拷贝已有文件也不强写 BRIEF.md
    assert pack_out["brief_path"] is None

    code, rec_out = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "record",
            "--brief",
            pack_out["brief_id"],
            "--status",
            "DONE",
            "--summary",
            long_summary,
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["warning"] == "summary_long_prefer_file"
    assert rec_out["spawn_bytes"] > 220


# ============================================================
# 4. rebase-push 双主机端到端（含脏文件隔离）
# ============================================================


def test_rebase_push_two_hosts_end_to_end(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]

    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.chdir(work)

    # 在 host-a 制造无关脏改动、暂存改动与未跟踪文件，确保 commit --only 不夹带
    (repo_a / "README.md").write_text("# dirty tracked\n", encoding="utf-8")
    (repo_a / "unrelated-staged.txt").write_text("staged\n", encoding="utf-8")
    _git(repo_a, "add", "unrelated-staged.txt")
    (repo_a / "untracked.tmp").write_text("leave me alone\n", encoding="utf-8")

    # host-a pack
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "cross-sync",
            "--summary",
            "host-a 发起跨机任务",
            "--body",
            "# Task\nDo cross-host work.\n",
            "--from",
            "lead-a",
            "--to",
            "worker-b",
            "--reply-chain",
            "root-inbox,lead-a",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["synced"] is True
    assert pack_out["sync_mode"] == "rebase-push"
    assert pack_out["sync_commit"]
    assert pack_out["sync_branch"] == "main"
    assert f"@{pack_out['sync_commit']}" in pack_out["spawn_message"]
    assert "pull --rebase --autostash" in pack_out["spawn_message"]
    brief_id = pack_out["brief_id"]
    rel_dir = Path(pack_out["brief_dir"]).relative_to(repo_a)
    assert rel_dir.parts[0] == "host-a"

    # 无关脏文件未被提交进远端
    committed_files = _git(repo_a, "show", "--name-only", "--format=", "HEAD").stdout.splitlines()
    assert all(f.startswith("host-a/") for f in committed_files)
    assert "unrelated-staged.txt" not in committed_files
    assert "README.md" not in committed_files
    assert (repo_a / "untracked.tmp").is_file()

    # host-b 无需预先手拉，inspect 触发 pre-read fetch+rebase 并跨主机桶定位 host-a 的任务
    code, insp_b = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            brief_id,
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_b["status"] == "PENDING"
    assert insp_b["origin_host"] == "host-a"
    assert (repo_b / rel_dir / "BRIEF.md").is_file()

    # host-b 写入 RESULT.md 并 record
    result_md = repo_b / rel_dir / "RESULT.md"
    result_md.write_text("# Result\nCompleted on host-b.\n", encoding="utf-8")
    code, rec_b = _run_json(
        [
            "brief",
            "record",
            "--brief",
            brief_id,
            "--status",
            "DONE",
            "--summary",
            "host-b 执行完成",
            "--path",
            str(result_md),
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_b["synced"] is True
    assert rec_b["sync_commit"]
    assert rec_b["callback_target"] == "lead-a"
    assert rec_b["remaining_reply_chain"] == ["root-inbox"]
    assert "[CALLBACK]" in rec_b["callback_message"]
    assert f"@{rec_b['sync_commit']}" in rec_b["callback_message"]

    # host-a inspect 拉取 host-b 回执
    code, insp_a = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            brief_id,
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_a["status"] == "DONE"
    assert insp_a["done"] is True
    assert insp_a["host"] == "host-b"
    assert insp_a["origin_host"] == "host-a"

    # --full 输出 RESULT.md 原文
    code, full_out, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            brief_id,
            "--full",
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert "Completed on host-b." in full_out


# ============================================================
# 5. branch-mr 模式与 MR/PR URL 推导
# ============================================================


@pytest.mark.parametrize(
    ("remote_url", "branch", "expected"),
    [
        (
            "git@github.com:org/repo.git",
            "task/node-a/123",
            "https://github.com/org/repo/pull/new/task/node-a/123",
        ),
        (
            "https://github.com/org/repo.git",
            "task/node-a/123",
            "https://github.com/org/repo/pull/new/task/node-a/123",
        ),
        (
            "git@gitlab.example.com:group/sub/repo.git",
            "task/node-a/123",
            "https://gitlab.example.com/group/sub/repo/-/merge_requests/new?merge_request%5Bsource_branch%5D=task%2Fnode-a%2F123",
        ),
        (
            "https://gitlab.example.com/group/repo",
            "task/node-a/123",
            "https://gitlab.example.com/group/repo/-/merge_requests/new?merge_request%5Bsource_branch%5D=task%2Fnode-a%2F123",
        ),
        (
            "ssh://git@gitlab.internal:2222/team/tasks.git",
            "task/node-a/123",
            "https://gitlab.internal/team/tasks/-/merge_requests/new?merge_request%5Bsource_branch%5D=task%2Fnode-a%2F123",
        ),
        ("/tmp/some/bare.git", "task/node-a/123", None),
        ("file:///tmp/some/bare.git", "task/node-a/123", None),
    ],
)
def test_derive_mr_url(remote_url: str, branch: str, expected: str | None):
    assert _brief.derive_mr_url(remote_url, branch) == expected


def test_branch_mr_mode_end_to_end(tmp_path: Path, monkeypatch, capsys):
    bare, clones = _init_bare_and_clones(tmp_path, ("node-a",))
    repo = clones["node-a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    main_before = _git(bare, "rev-parse", "main").stdout.strip()

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "mr-flow",
            "--summary",
            "走独立分支推送",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["synced"] is True
    assert pack_out["sync_mode"] == "branch-mr"
    task_branch = f"task/node-a/{pack_out['brief_id']}"
    assert pack_out["sync_branch"] == task_branch
    assert pack_out["mr_url"] is None  # 本地 bare 路径

    # 工作树已切回 main，远端 main 未被修改，任务分支已推至远端
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert _git(bare, "rev-parse", "main").stdout.strip() == main_before
    assert _git(bare, "show-ref", "--verify", f"refs/heads/{task_branch}").returncode == 0

    # record 复用任务分支提交结果并切回 main
    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "MR 分支已更新结果",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["synced"] is True
    assert rec_out["sync_branch"] == task_branch
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"

    # inspect 在 main 上可无副作用读取任务分支上的 DONE 结果
    code, insp_out = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            pack_out["brief_id"],
            "--repo-path",
            str(repo),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_out["status"] == "DONE"
    assert insp_out["done"] is True
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"


# ============================================================
# 6. 可选 T3 mesh 跨主机校验
# ============================================================


def test_cross_host_mesh_with_sync_none_shared_git_path(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("shared",))
    shared_repo = clones["shared"]
    doc = shared_repo / "plan.md"
    doc.write_text("# Shared Plan\n", encoding="utf-8")
    _git(shared_repo, "add", "plan.md")
    _git(shared_repo, "commit", "-m", "add plan")
    # 尚未 push，应拒绝
    mesh = tmp_path / "mesh.json"
    mesh.write_text(
        json.dumps(
            {
                "environmentId": "env-a",
                "threads": {
                    "remote-worker": {"threadId": "t-123", "environmentId": "env-b"},
                    "local-worker": {"threadId": "t-456", "environmentId": "env-a"},
                },
            }
        ),
        encoding="utf-8",
    )

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, err = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "mesh-unpushed",
            "--summary",
            "跨机但共享文档未推送",
            "--to",
            "remote-worker",
            "--mesh-file",
            str(mesh),
            "--path",
            str(doc),
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "cross_host_path_not_synced"

    # 推送后通过，自动附 @SHA 和 sync hint
    _git(shared_repo, "push", "origin", "main")
    sha = _git(shared_repo, "rev-parse", "--short", "HEAD").stdout.strip()
    code, ok_out = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "mesh-pushed",
            "--summary",
            "跨机且共享文档已推送",
            "--to",
            "remote-worker",
            "--mesh-file",
            str(mesh),
            "--path",
            str(doc),
        ],
        capsys=capsys,
    )
    assert code == 0
    assert ok_out["cross_host"] is True
    assert ok_out["target_thread_id"] == "t-123"
    assert any(p.endswith(f"@{sha}") for p in ok_out["paths"])
    assert "pull --rebase --autostash" in ok_out["spawn_message"]


def test_cross_host_mesh_with_rebase_push_auto_syncs(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    repo = clones["host-a"]
    mesh = tmp_path / "mesh.json"
    mesh.write_text(
        json.dumps(
            {
                "environmentId": "env-a",
                "threads": {"remote-worker": {"threadId": "t-9", "environmentId": "env-b"}},
            }
        ),
        encoding="utf-8",
    )
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "mesh-repo",
            "--summary",
            "跨机自动同步分布式仓",
            "--to",
            "remote-worker",
            "--mesh-file",
            str(mesh),
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert out["cross_host"] is True
    assert out["synced"] is True
    assert f"@{out['sync_commit']}" in out["spawn_message"]
    assert "pull --rebase --autostash" in out["spawn_message"]


# ============================================================
# 7. review 物理经验隔离 vs implement 软召回
# ============================================================


def test_role_review_isolated_and_implement_soft_recall(tmp_path: Path, monkeypatch, capsys):
    from npc import experience as _experience

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    cfg_file = tmp_path / "cfg.toml"
    cfg_file.write_text("[experience]\nenabled = true\n", encoding="utf-8")

    recall_calls: list[str] = []

    def _fake_from_config(exp_cfg, repo_root):
        return object()

    def _fake_recall(client, exp_cfg, *, phase, query, exclude_uris=()):
        recall_calls.append(query)
        return _experience.RecallResult(
            entries=({"uri": "viking://exp/1", "score": 0.9, "text": "keep it simple", "detail": "full"},),
            tokens=10,
            query=query,
        )

    monkeypatch.setattr(_experience, "from_config", _fake_from_config)
    monkeypatch.setattr(_experience, "recall", _fake_recall)

    # review 物理跳过
    code, rev = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "rev-task",
            "--summary",
            "独立评审任务",
            "--role",
            "review",
            "--config",
            str(cfg_file),
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rev["experience_injected"] == 0
    assert rev["experience_skipped"] == "review-role-isolated"
    assert recall_calls == []

    # implement 软召回并落盘 implement.experience.md
    code, impl = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "impl-task",
            "--summary",
            "实施任务",
            "--role",
            "implement",
            "--config",
            str(cfg_file),
        ],
        capsys=capsys,
    )
    assert code == 0
    assert impl["experience_injected"] == 1
    assert len(recall_calls) == 1
    exp_md = Path(impl["brief_dir"]) / "implement.experience.md"
    assert exp_md.is_file()
    assert str(exp_md) in impl["paths"]


# ============================================================
# 8. verify_cmd 真实门禁、skip-verify-reason、路径穿越拦截
# ============================================================


def test_record_verify_gate_blocks_fake_done_and_skip_allows(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "pack",
            "--slug",
            "verify-fail",
            "--summary",
            "失败校验应拦截 DONE",
            "--verify",
            "python3 -c 'import sys; sys.exit(7)'",
            "--from",
            "lead",
            "--reply-chain",
            "inbox,lead",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, rec_fail = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "record",
            "--brief",
            pack_out["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "试图假完成",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_fail["ok"] is False
    assert rec_fail["error"] == "verify_failed"
    assert rec_fail["verify_rc"] == 7
    assert not (Path(pack_out["brief_dir"]) / "DONE").exists()
    saved = json.loads((Path(pack_out["brief_dir"]) / "RESULT.json").read_text(encoding="utf-8"))
    assert saved["status"] == "VERIFY_FAILED"
    assert Path(rec_fail["verify_log"]).is_file()

    # --skip-verify-reason 显式跳过并放行
    code, rec_skip = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "record",
            "--brief",
            pack_out["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "人工确认跳过校验",
            "--skip-verify-reason",
            "env unavailable",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_skip["verify_skipped_reason"] == "env unavailable"
    assert rec_skip["callback_target"] == "lead"
    assert rec_skip["remaining_reply_chain"] == ["inbox"]
    assert (Path(pack_out["brief_dir"]) / "DONE").is_file()


def test_invalid_sync_config_and_path_traversal_rejected(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # sync_mode != none 但未配置 repo_path -> exit 2
    code, err = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "no-repo",
            "--summary",
            "missing repo",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "invalid_sync_config"

    # 路径穿越 task_id 拦截
    code, err2 = _run_json(
        ["brief", "inspect", "--brief", "../etc/passwd"],
        capsys=capsys,
    )
    assert code == 2
    assert err2["error"] == "invalid_brief_id"

    code, err3 = _run_json(
        ["brief", "inspect", "--brief", "missing-task-id"],
        capsys=capsys,
    )
    assert code == 3
    assert err3["error"] == "brief_not_found"


def test_config_file_isolation_respects_npc_config_home(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("repo-tasks",))
    repo = clones["repo-tasks"]
    cfg_home = tmp_path / "npc-home"
    cfg_dir = cfg_home / ".config" / "npc"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.toml").write_text(
        f'[brief]\nrepo_path = "{repo}"\nhost = "cfg-host"\nsync_mode = "rebase-push"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("NPC_CONFIG_HOME", str(cfg_home))

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, out = _run_json(
        ["brief", "pack", "--slug", "from-cfg", "--summary", "从配置文件读取 brief"],
        capsys=capsys,
    )
    assert code == 0
    assert out["host"] == "cfg-host"
    assert out["synced"] is True
    assert Path(out["brief_dir"]).relative_to(repo).parts[0] == "cfg-host"


# ============================================================
# 9. Review Findings 回归测试（5 项 Blocking + 配置优先级）
# ============================================================


def test_brief_rejects_arbitrary_existing_file(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    random_file = tmp_path / "notes.txt"
    random_file.write_text("not a brief\n", encoding="utf-8")

    code, err = _run_json(
        [
            "brief",
            "record",
            "--brief",
            str(random_file),
            "--status",
            "DONE",
            "--summary",
            "不应写入任意目录",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "invalid_brief_path"
    assert not (tmp_path / "RESULT.json").exists()
    assert not (tmp_path / "DONE").exists()

    # 名为 BRIEF.md 但目录缺 meta.json 同样拒绝
    lone_brief = tmp_path / "lone" / "BRIEF.md"
    lone_brief.parent.mkdir()
    lone_brief.write_text("# orphan\n", encoding="utf-8")
    code2, err2 = _run_json(
        ["brief", "inspect", "--brief", str(lone_brief)],
        capsys=capsys,
    )
    assert code2 == 3
    assert err2["error"] == "brief_not_found"


def test_rebase_push_rejects_wrong_branch(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    repo = clones["host-a"]
    _git(repo, "checkout", "-b", "feature/side")
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, err = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "wrong-branch",
            "--summary",
            "旁支禁止 rebase-push 到 main",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
            "--branch",
            "main",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert err["error"] == "git_sync_failed"
    assert "feature/side" in err["message"]


def test_rebase_push_conflict_aborts_cleanly(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]

    # host-b 推一次 README.md 改动
    (repo_b / "README.md").write_text("# remote change\n", encoding="utf-8")
    _git(repo_b, "add", "README.md")
    _git(repo_b, "commit", "-m", "remote edit")
    _git(repo_b, "push", "origin", "main")

    # host-a 在同一行做冲突提交（未推送）
    (repo_a / "README.md").write_text("# local conflict\n", encoding="utf-8")
    _git(repo_a, "add", "README.md")
    _git(repo_a, "commit", "-m", "local conflict")

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, err = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "conflict-case",
            "--summary",
            "冲突应自动 rebase --abort",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert err["error"] == "git_sync_failed"
    assert not _brief._is_rebase_in_progress(repo_a)
    assert _git(repo_a, "status", "--porcelain").stdout.strip() == ""
    assert _git(repo_a, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"


def test_branch_mr_restore_branch_failure_reported(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("node-a",))
    repo = clones["node-a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    real_run_git = _brief._run_git

    def _fail_restore(r: Path, *args: str):
        if args == ("checkout", "main"):
            return subprocess.CompletedProcess(
                ["git", "-C", str(r), *args], 1, "", "simulated restore failure"
            )
        return real_run_git(r, *args)

    monkeypatch.setattr(_brief, "_run_git", _fail_restore)

    code, err = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "restore-fail",
            "--summary",
            "切回原分支失败须显式报错",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert err["error"] == "git_sync_failed"
    assert "切回原分支 main 失败" in err["message"]


def test_verify_cmd_runs_without_shell_injection(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"
    marker = tmp_path / "pwned"

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "pack",
            "--slug",
            "no-shell",
            "--summary",
            "verify_cmd 必须 shell=False",
            "--verify",
            f"python3 -V; touch {marker}",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, rec_out = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "record",
            "--brief",
            pack_out["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "尝试注入",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_out["error"] == "verify_failed"
    assert rec_out["verify_rc"] != 0
    assert not marker.exists()


def test_config_priority_cli_over_env_over_file(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("repo-cfg", "repo-env", "repo-cli"))
    cfg_home = tmp_path / "npc-home"
    cfg_dir = cfg_home / ".config" / "npc"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.toml").write_text(
        f'[brief]\nrepo_path = "{clones["repo-cfg"]}"\nhost = "file-host"\nsync_mode = "none"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("NPC_CONFIG_HOME", str(cfg_home))

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # 1) 仅 config.toml
    code, out_file = _run_json(
        ["brief", "pack", "--slug", "prio-file", "--summary", "config.toml 生效"],
        capsys=capsys,
    )
    assert code == 0
    assert out_file["host"] == "file-host"
    assert out_file["repo_path"] == str(clones["repo-cfg"].resolve())

    # 2) env 覆盖 config.toml
    monkeypatch.setenv("NPC_BRIEF_HOST", "env-host")
    monkeypatch.setenv("NPC_BRIEF_REPO", str(clones["repo-env"]))
    code, out_env = _run_json(
        ["brief", "pack", "--slug", "prio-env", "--summary", "env 覆盖 file"],
        capsys=capsys,
    )
    assert code == 0
    assert out_env["host"] == "env-host"
    assert out_env["repo_path"] == str(clones["repo-env"].resolve())

    # 3) CLI 覆盖 env 与 config.toml
    code, out_cli = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "prio-cli",
            "--summary",
            "cli 覆盖 env 和 file",
            "--host",
            "cli-host",
            "--repo-path",
            str(clones["repo-cli"]),
        ],
        capsys=capsys,
    )
    assert code == 0
    assert out_cli["host"] == "cli-host"
    assert out_cli["repo_path"] == str(clones["repo-cli"].resolve())


# ============================================================
# 10. PR #28 Review Findings (P2) 回归测试
# ============================================================


@pytest.mark.parametrize("layout", ["{host}/{task_id}", "prefix-{task_id}"])
def test_local_mode_custom_and_embedded_layout_roundtrip(
    tmp_path: Path, monkeypatch, capsys, layout: str
):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "pack",
            "--slug",
            "custom-layout",
            "--summary",
            f"本地自定义 layout={layout}",
            "--host",
            "local-node",
            "--layout",
            layout,
        ],
        capsys=capsys,
    )
    assert code == 0
    brief_id = pack_out["brief_id"]
    if layout == "prefix-{task_id}":
        assert Path(pack_out["brief_dir"]).name == f"prefix-{brief_id}"
    else:
        assert Path(pack_out["brief_dir"]).parent.name == "local-node"

    code, rec_out = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "record",
            "--brief",
            brief_id,
            "--status",
            "DONE",
            "--summary",
            "按 layout 命中记录",
            "--host",
            "local-node",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["status"] == "DONE"

    code, insp_out = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "inspect",
            "--brief",
            brief_id,
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_out["brief_id"] == brief_id
    assert insp_out["status"] == "DONE"
    assert insp_out["done"] is True


def test_branch_mr_embedded_layout_roundtrip(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("node-a",))
    repo = clones["node-a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "mr-embed",
            "--summary",
            "branch-mr 嵌入 layout",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--layout",
            "{host}/prefix-{task_id}",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    brief_id = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            brief_id,
            "--status",
            "DONE",
            "--summary",
            "嵌入 layout record 完成",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["synced"] is True

    code, insp_out = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            brief_id,
            "--repo-path",
            str(repo),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_out["brief_id"] == brief_id
    assert insp_out["status"] == "DONE"
    assert insp_out["done"] is True


@pytest.mark.parametrize("mode", ["none", "branch-mr"])
def test_verify_failed_clears_stale_done_marker(tmp_path: Path, monkeypatch, capsys, mode: str):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"
    extra_args: list[str] = []
    if mode == "branch-mr":
        _, clones = _init_bare_and_clones(tmp_path, ("node-a",))
        repo = clones["node-a"]
        extra_args = [
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ]
    base_prefix = ["--task-log-dir", str(log_dir)] if mode == "none" else []

    code, pack_out = _run_json(
        [
            *base_prefix,
            "brief",
            "pack",
            "--slug",
            f"stale-done-{mode}",
            "--summary",
            "验证失败应清除残留 DONE",
            "--verify",
            "python3 -c 'import sys; sys.exit(5)'",
            *extra_args,
        ],
        capsys=capsys,
    )
    assert code == 0
    brief_id = pack_out["brief_id"]

    # 先以 --skip-verify-reason 标 DONE 生成 DONE 标记
    code, done_out = _run_json(
        [
            *base_prefix,
            "brief",
            "record",
            "--brief",
            brief_id,
            "--status",
            "DONE",
            "--summary",
            "先跳过校验",
            "--skip-verify-reason",
            "initial skip",
            *extra_args,
        ],
        capsys=capsys,
    )
    assert code == 0
    if mode == "none":
        assert (Path(pack_out["brief_dir"]) / "DONE").is_file()

    insp_args = [*base_prefix, "brief", "inspect", "--brief", brief_id]
    if mode == "branch-mr":
        insp_args.extend(["--repo-path", str(repo), "--sync-mode", "branch-mr"])
    code, insp_done = _run_json(insp_args, capsys=capsys)
    assert code == 0
    assert insp_done["status"] == "DONE"
    assert insp_done["done"] is True

    # 再次 record --status DONE 触发 VERIFY_FAILED，应删除旧 DONE
    code, fail_out = _run_json(
        [
            *base_prefix,
            "brief",
            "record",
            "--brief",
            brief_id,
            "--status",
            "DONE",
            "--summary",
            "复跑校验失败",
            *extra_args,
        ],
        capsys=capsys,
    )
    assert code == 1
    assert fail_out["status"] == "VERIFY_FAILED"
    if mode == "none":
        assert not (Path(pack_out["brief_dir"]) / "DONE").exists()
    else:
        assert fail_out["synced"] is True

    code, insp_fail = _run_json(insp_args, capsys=capsys)
    assert code == 0
    assert insp_fail["status"] == "VERIFY_FAILED"
    assert insp_fail["done"] is False


def test_rebase_push_verify_failed_syncs_and_clears_done_across_hosts(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "rp-verify-fail",
            "--summary",
            "双主机 rebase-push 失败产物同步",
            "--verify",
            "python3 -c 'import sys; sys.exit(9)'",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    brief_id = pack_out["brief_id"]

    # host-b 先跳过校验标 DONE 并推至远端
    code, done_b = _run_json(
        [
            "brief",
            "record",
            "--brief",
            brief_id,
            "--status",
            "DONE",
            "--summary",
            "先跳过校验",
            "--skip-verify-reason",
            "temp skip",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert done_b["synced"] is True

    # host-b 再执行会失败的 verify，触发 VERIFY_FAILED 并同步删除 DONE 与推送失败产物
    code, fail_b = _run_json(
        [
            "brief",
            "record",
            "--brief",
            brief_id,
            "--status",
            "DONE",
            "--summary",
            "校验失败须推送",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert fail_b["error"] == "verify_failed"
    assert fail_b["status"] == "VERIFY_FAILED"
    assert fail_b["synced"] is True
    assert fail_b["sync_mode"] == "rebase-push"
    assert fail_b["sync_commit"]
    assert fail_b["sync_branch"] == "main"
    assert _git(repo_b, "status", "--porcelain").stdout.strip() == ""

    # host-a inspect 直接拉取并看到 VERIFY_FAILED 与 done=False
    code, insp_a = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            brief_id,
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_a["status"] == "VERIFY_FAILED"
    assert insp_a["done"] is False
    assert insp_a["verify_rc"] == 9


# ============================================================
# 11. PR #28 第 2 轮 P2 回归测试
# ============================================================


def test_branch_mr_accepts_explicit_pack_paths_and_rejects_unrelated(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("node-a",))
    repo = clones["node-a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "mr-explicit-paths",
            "--summary",
            "branch-mr 显式路径回查与记录",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"

    brief_dir = Path(pack_out["brief_dir"])
    brief_path = Path(pack_out["brief_path"])
    meta_path = Path(pack_out["meta_json_path"])
    rel_brief = brief_path.relative_to(repo.resolve()).as_posix()

    for arg in (str(brief_dir), str(brief_path), str(meta_path), rel_brief):
        code, insp = _run_json(
            [
                "brief",
                "inspect",
                "--brief",
                arg,
                "--repo-path",
                str(repo),
                "--sync-mode",
                "branch-mr",
            ],
            capsys=capsys,
        )
        assert code == 0, f"inspect failed for {arg}: {insp}"
        assert insp["brief_id"] == pack_out["brief_id"]

    for idx, arg in enumerate((str(brief_dir), str(brief_path), str(meta_path), rel_brief)):
        code, rec = _run_json(
            [
                "brief",
                "record",
                "--brief",
                arg,
                "--status",
                "DONE",
                "--summary",
                f"update-{idx}",
                "--repo-path",
                str(repo),
                "--host",
                "node-a",
                "--sync-mode",
                "branch-mr",
            ],
            capsys=capsys,
        )
        assert code == 0, f"record failed for {arg}: {rec}"
        assert rec["synced"] is True
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"

    code, insp_done = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            rel_brief,
            "--repo-path",
            str(repo),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_done["status"] == "DONE"
    assert insp_done["summary"] == "update-3"

    # 无关文件（README.md）仍被拒绝
    code, err = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            str(repo / "README.md"),
            "--repo-path",
            str(repo),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "invalid_brief_path"


def test_cross_host_explicit_sha_must_contain_file(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("shared",))
    shared_repo = clones["shared"]
    early_sha = _git(shared_repo, "rev-parse", "--short", "HEAD").stdout.strip()

    new_file = shared_repo / "new_file.md"
    new_file.write_text("# Created later\n", encoding="utf-8")
    _git(shared_repo, "add", "new_file.md")
    _git(shared_repo, "commit", "-m", "add new_file")
    _git(shared_repo, "push", "origin", "main")
    containing_sha = _git(shared_repo, "rev-parse", "--short", "HEAD").stdout.strip()

    mesh = tmp_path / "mesh.json"
    mesh.write_text(
        json.dumps(
            {
                "environmentId": "env-a",
                "threads": {"remote-worker": {"threadId": "t-1", "environmentId": "env-b"}},
            }
        ),
        encoding="utf-8",
    )

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # 传创建前的已推送旧 SHA -> 必须拒绝 exit 2
    code, err = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "old-sha",
            "--summary",
            "旧 SHA 不含该文件",
            "--to",
            "remote-worker",
            "--mesh-file",
            str(mesh),
            "--path",
            f"{new_file}@{early_sha}",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "cross_host_path_not_synced"
    assert "不存在" in err["message"]

    # 改传包含该文件的已推送 SHA -> 通过 exit 0
    code, ok_out = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "good-sha",
            "--summary",
            "新 SHA 包含该文件",
            "--to",
            "remote-worker",
            "--mesh-file",
            str(mesh),
            "--path",
            f"{new_file}@{containing_sha}",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert ok_out["cross_host"] is True
    assert any(p.endswith(f"@{containing_sha}") for p in ok_out["paths"])


def test_branch_mr_inspect_refreshes_remote_when_checked_out_locally(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """branch-mr 下 host-a 检出任务分支后，host-b 推送 DONE；host-a inspect 应拉取远端结果且不破坏本地工作区。"""
    _, clones = _init_bare_and_clones(tmp_path, ("host_a", "host_b"))
    repo_a = clones["host_a"]
    repo_b = clones["host_b"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # 1. host-a pack
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "checkedout",
            "--summary",
            "host-a 打包并留在任务分支",
            "--body",
            "正文",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]
    task_branch = pack_out["sync_branch"]
    brief_dir_a = Path(pack_out["brief_dir"])

    # host-a 手动检出任务分支（目录存在于本地工作区，且有一个无关未跟踪文件）
    _git(repo_a, "checkout", task_branch)
    assert brief_dir_a.is_dir()
    unrelated = repo_a / "scratch.txt"
    unrelated.write_text("keep-me\n", encoding="utf-8")

    # 2. host-b record DONE 并推送到远端任务分支
    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "host-b 已完成并推送",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0

    # 3. host-a 即使当前检出在陈旧任务分支，inspect --brief <brief_dir> 仍能看到远端 DONE，且不丢本地文件
    code, insp_out = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            str(brief_dir_a),
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_out["status"] == "DONE"
    assert insp_out["done"] is True
    assert insp_out["summary"] == "host-b 已完成并推送"
    assert unrelated.read_text(encoding="utf-8") == "keep-me\n"
    assert _git(repo_a, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == task_branch

    # 4. 若 host-a 在任务目录内有未提交本地修改，inspect 保留本地视角且不丢改动
    local_result = brief_dir_a / "RESULT.json"
    local_result.write_text(
        json.dumps({"status": "BLOCKED", "summary": "本地未提交草稿"}),
        encoding="utf-8",
    )
    code, local_insp = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            str(brief_dir_a),
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert local_insp["status"] == "BLOCKED"
    assert local_insp["summary"] == "本地未提交草稿"
    assert local_result.is_file()


# ============================================================
# 12. PR #28 第 4 轮 P1 + 2×P2 回归测试
# ============================================================


def test_branch_mr_record_preserves_unpushed_local_commits(
    tmp_path: Path, monkeypatch, capsys
):
    bare, clones = _init_bare_and_clones(tmp_path, ("node-a",))
    repo = clones["node-a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "keep-local",
            "--summary",
            "branch-mr 保留本地未推送提交",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]
    task_branch = pack_out["sync_branch"]

    # 在本地任务分支新增一个未推送提交 extra.txt
    _git(repo, "checkout", task_branch)
    (repo / "extra.txt").write_text("unpushed local work\n", encoding="utf-8")
    _git(repo, "add", "extra.txt")
    _git(repo, "commit", "-m", "local unpushed commit")

    # 切回 main 后执行 record DONE，应保留 extra.txt 并一并推到远端
    _git(repo, "checkout", "main")
    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "记录完成后不应丢失 extra.txt",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["synced"] is True
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"
    assert _git(repo, "show", f"{task_branch}:extra.txt").stdout == "unpushed local work\n"
    assert _git(bare, "show", f"{task_branch}:extra.txt").stdout == "unpushed local work\n"


def test_branch_mr_verify_runs_on_task_branch_not_main(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("node-a",))
    repo = clones["node-a"]

    # main 分支上的 check.py 返回 0
    (repo / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    _git(repo, "add", "check.py")
    _git(repo, "commit", "-m", "add passing check on main")
    _git(repo, "push", "origin", "main")

    # repo_path 与项目 cwd 为同一仓库
    monkeypatch.chdir(repo)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "verify-on-branch",
            "--summary",
            "校验必须在任务分支上运行",
            "--verify",
            "python3 check.py",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]
    task_branch = pack_out["sync_branch"]

    # 任务分支上的 check.py 返回 9 并推送至远端
    _git(repo, "checkout", task_branch)
    (repo / "check.py").write_text("import sys; sys.exit(9)\n", encoding="utf-8")
    _git(repo, "add", "check.py")
    _git(repo, "commit", "-m", "make check fail on task branch")
    _git(repo, "push", "origin", task_branch)
    _git(repo, "checkout", "main")

    # 从 main 执行 record DONE，必须切到 task_branch 后再跑 verify_cmd -> rc=9 拦截
    code, rec_fail = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "尝试标记完成",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_fail["error"] == "verify_failed"
    assert rec_fail["status"] == "VERIFY_FAILED"
    assert rec_fail["verify_rc"] == 9
    assert rec_fail["synced"] is True
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"


def test_branch_mr_inspect_full_follows_external_result_md_pointer(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("node-a",))
    repo = clones["node-a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    ext_dir = tmp_path / "external"
    ext_dir.mkdir()
    ext_md = ext_dir / "RESULT.md"
    ext_md.write_text("# External Result\nPointer content works.\n", encoding="utf-8")

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "ext-full",
            "--summary",
            "外部结果文件指针展开",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "已记录外部结果文件",
            "--result-md",
            str(ext_md),
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"

    code, full_out, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            bid,
            "--full",
            "--repo-path",
            str(repo),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert "Pointer content works." in full_out


def test_record_verify_timeout_kills_child_tree(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """verify_cmd 超时或结束时须整组 SIGKILL 回收派生子进程树，避免超时后仍改写工作区。"""
    import os
    import shlex
    import sys
    import time

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    marker = work / "leaked.txt"
    pidfile = work / "child.pid"
    child_script = work / "child.py"
    child_script.write_text(
        "import pathlib, time\n"
        "time.sleep(1.2)\n"
        f"pathlib.Path({str(marker)!r}).write_text('leaked', encoding='utf-8')\n",
        encoding="utf-8",
    )
    script = work / "spawn_child.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "pack",
            "--slug",
            "proc-tree",
            "--summary",
            "验证子进程树超时回收",
            "--verify",
            f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "--task-log-dir",
            str(tmp_path / "log"),
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "超时应整组回收",
            "--verify-timeout",
            "1",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_out["error"] == "verify_failed"
    assert rec_out["verify_rc"] == 124

    # 等待超过子进程写入窗口，确认已被 SIGKILL（允许容器内 PID 1 未回收的 Z 态僵尸）且未污染工作区
    time.sleep(1.5)
    assert not marker.exists()
    if pidfile.is_file():
        child_pid = int(pidfile.read_text(encoding="utf-8").strip())
        alive = True
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
        if alive:
            proc_stat = Path(f"/proc/{child_pid}/stat")
            if proc_stat.is_file():
                stat_text = proc_stat.read_text(encoding="utf-8", errors="replace")
                rparen = stat_text.rfind(")")
                state = stat_text[rparen + 2 : rparen + 3] if rparen != -1 else ""
                if state == "Z":
                    alive = False
            else:
                ps_out = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(child_pid)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if ps_out.returncode != 0 or ps_out.stdout.strip().startswith("Z"):
                    alive = False
        assert not alive, f"child process {child_pid} still running after verify timeout"


def test_pack_slug_and_from_consecutive_dots_consistent(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """--slug 含 '..' 应在 pack 阶段拒绝；--from 含 '..' 应清洗为合法 ID 且可正常 record/inspect。"""
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    tlog = str(tmp_path / "log")

    code, err = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "pack",
            "--slug",
            "version..fix",
            "--summary",
            "含连续点的 slug",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "invalid_slug"

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "pack",
            "--slug",
            "clean-slug",
            "--from",
            "agent..v2",
            "--summary",
            "from 含连续点应清洗",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]
    assert ".." not in bid

    code, rec_out = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "可正常回写",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["status"] == "DONE"

    code, insp_out = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "inspect",
            "--brief",
            bid,
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_out["status"] == "DONE"


def test_synced_mode_rejects_untracked_or_modified_repo_paths(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """rebase-push / branch-mr 模式下，同步仓内未提交或已修改的 --path 不得被标注为 @sync_commit 发布。"""
    _, clones = _init_bare_and_clones(tmp_path, ("host_a",))
    repo = clones["host_a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # 1. 未跟踪文件在 repo 内 -> pack 必须拒绝 exit 2
    untracked = repo / "instructions.md"
    untracked.write_text("# Untracked\n", encoding="utf-8")
    code, err = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "untracked-ref",
            "--summary",
            "仓内未跟踪文件不能发同步指针",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
            "--path",
            str(untracked),
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "unsynced_repo_path"

    # 2. 已跟踪但存在未提交修改的文件 -> pack 必须拒绝 exit 2
    readme = repo / "README.md"
    orig_readme = readme.read_text(encoding="utf-8")
    readme.write_text(orig_readme + "\ndirty line\n", encoding="utf-8")
    code, err2 = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "dirty-ref",
            "--summary",
            "仓内脏文件不能发同步指针",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
            "--path",
            str(readme),
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err2["error"] == "unsynced_repo_path"

    # 恢复 README 干净 -> pack 通过
    readme.write_text(orig_readme, encoding="utf-8")
    code, ok_pack = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "clean-ref",
            "--summary",
            "仓内干净已提交文件允许发同步指针",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
            "--path",
            str(readme),
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = ok_pack["brief_id"]
    assert f"README.md@{ok_pack['sync_commit']}" in ok_pack["spawn_message"]

    # 3. record 传入仓内未跟踪文件 -> 同样拒绝 exit 2
    code, err3 = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "record 也不允许发未提交仓内指针",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
            "--path",
            str(untracked),
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err3["error"] == "unsynced_repo_path"


def test_rebase_push_inspect_full_honors_recorded_historical_sha(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """rebase-push 模式下记录 RESULT.md@<old_sha> 后，inspect --full 须读取历史修订而非当前工作区内容。"""
    _, clones = _init_bare_and_clones(tmp_path, ("host_a",))
    repo = clones["host_a"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    res_file = repo / "RESULT.md"
    res_file.write_text("OLD RESULT\n", encoding="utf-8")
    _git(repo, "add", "RESULT.md")
    _git(repo, "commit", "-m", "add old result")
    old_sha = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()

    res_file.write_text("NEW RESULT\n", encoding="utf-8")
    _git(repo, "add", "RESULT.md")
    _git(repo, "commit", "-m", "update result")
    _git(repo, "push", "origin", "main")

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "hist-sha",
            "--summary",
            "测试历史 SHA 检视",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "记录历史版本 RESULT.md",
            "--result-md",
            f"{res_file}@{old_sha}",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert f"RESULT.md@{old_sha}" in rec_out["paths"]

    code, full_out, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            bid,
            "--full",
            "--repo-path",
            str(repo),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_out == "OLD RESULT\n"


def test_branch_mr_inspect_full_resolves_committed_result_across_clones(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """branch-mr 下 clone-a 记录仓内已提交 RESULT.md 后，不同路径的 clone-b 仍可通过 inspect --full 读取。"""
    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    res_a = repo_a / "RESULT.md"
    res_a.write_text("Cross-clone result body.\n", encoding="utf-8")
    _git(repo_a, "add", "RESULT.md")
    _git(repo_a, "commit", "-m", "commit result file")
    _git(repo_a, "push", "origin", "main")

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "xclone-full",
            "--summary",
            "跨 clone 结果指针测试",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "指向仓内已提交 RESULT.md",
            "--result-md",
            str(res_a),
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert "RESULT.md" in rec_out["paths"]

    # 即使检视进程当前工作目录存在同名无关 RESULT.md，inspect --full 仍须返回仓内已提交内容
    unrelated_cwd_result = work / "RESULT.md"
    unrelated_cwd_result.write_text("UNRELATED CWD FILE\n", encoding="utf-8")

    code, full_out, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            bid,
            "--full",
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_out == "Cross-clone result body.\n"


def test_dot_prefixed_result_paths_preserved_in_callback_and_inspect(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """隐藏文件/目录（如 .result.md / .reports/RESULT.md）在 callback 与跨 clone inspect --full 中须保留前导点。"""
    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    dot_res = repo_a / ".result.md"
    dot_res.write_text("Hidden dot result.\n", encoding="utf-8")
    _git(repo_a, "add", ".result.md")
    _git(repo_a, "commit", "-m", "commit hidden result")
    _git(repo_a, "push", "origin", "main")

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "dot-res",
            "--summary",
            "测试前导点结果路径",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "记录隐藏结果文件",
            "--result-md",
            str(dot_res),
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert ".result.md" in rec_out["paths"]
    assert f".result.md@{rec_out['sync_commit']}" in rec_out["callback_message"]

    code, full_out, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            bid,
            "--full",
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_out == "Hidden dot result.\n"


def test_literal_filename_with_sha_like_suffix_inspect_full(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """字面文件名形如 report.md@deadbeef 时，record 与 inspect --full 须将其保留为字面文件而非修订号。"""
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    tlog = str(tmp_path / "log")

    literal_file = work / "report.md@deadbeef"
    literal_file.write_text("Literal filename body.\n", encoding="utf-8")

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "pack",
            "--slug",
            "lit-sha",
            "--summary",
            "字面含 @hex 后缀文件名测试",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "记录字面文件名",
            "--result-md",
            str(literal_file),
        ],
        capsys=capsys,
    )
    assert code == 0

    code, full_out, _ = _run_cli(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "inspect",
            "--brief",
            bid,
            "--full",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_out == "Literal filename body.\n"


def test_branch_mr_record_rebases_verify_cwd_onto_recording_clone(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """在 clone-a pack 并在 clone-b record（branch-mr）时，verify_cmd 必须在 clone-b 的任务分支内执行。"""
    import shlex
    import sys

    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]

    (repo_a / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    _git(repo_a, "add", "check.py")
    _git(repo_a, "commit", "-m", "add passing check on main")
    _git(repo_a, "push", "origin", "main")
    _git(repo_b, "pull", "--rebase", "origin", "main")

    # 在 clone-a 目录下 pack（meta.cwd = clone_a）
    monkeypatch.chdir(repo_a)
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "rebased-cwd",
            "--summary",
            "测试跨 clone verify_cwd 重映射",
            "--verify",
            f"{shlex.quote(sys.executable)} check.py",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]
    task_branch = pack_out["sync_branch"]

    # 在 clone-b 的任务分支上把 check.py 改为退出码 9 并推送（clone-a 的 check.py 仍是 0）
    _git(repo_b, "fetch", "origin", task_branch)
    _git(repo_b, "checkout", "-B", task_branch, f"origin/{task_branch}")
    (repo_b / "check.py").write_text("import sys; sys.exit(9)\n", encoding="utf-8")
    _git(repo_b, "add", "check.py")
    _git(repo_b, "commit", "-m", "failing check on task branch")
    _git(repo_b, "push", "origin", task_branch)
    _git(repo_b, "checkout", "main")

    # clone-b 执行 record：即使 clone-a 仍可访问，verify_cmd 必须运行在 clone-b 任务分支并拦截 rc=9
    monkeypatch.chdir(repo_b)
    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "应在 clone-b 任务分支失败",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_out["error"] == "verify_failed"
    assert rec_out["verify_rc"] == 9


def test_branch_mr_record_reloads_updated_meta_after_sync(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """branch-mr 下 clone-a 停留在陈旧任务分支而 clone-b 更新并推送了 meta.json，clone-a record 须重载新 meta。"""
    import shlex
    import sys

    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # 1. clone-a pack（初始 verify_cmd 退出 0）并留在任务分支
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "stale-meta",
            "--summary",
            "验证同步后重载 meta.json",
            "--verify",
            f"{shlex.quote(sys.executable)} -c 'import sys; sys.exit(0)'",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]
    task_branch = pack_out["sync_branch"]
    rel_meta = Path(pack_out["meta_json_path"]).relative_to(repo_a)
    _git(repo_a, "checkout", task_branch)

    # 2. clone-b 把远端任务分支上的 meta.json 改为 verify_cmd 退出 9 并更新 reply_chain
    _git(repo_b, "fetch", "origin", task_branch)
    _git(repo_b, "checkout", "-B", task_branch, f"origin/{task_branch}")
    meta_b_path = repo_b / rel_meta
    meta_b = json.loads(meta_b_path.read_text(encoding="utf-8"))
    meta_b["verify_cmd"] = f"{shlex.quote(sys.executable)} -c 'import sys; sys.exit(9)'"
    meta_b["reply_chain"] = ["new-lead"]
    meta_b_path.write_text(json.dumps(meta_b, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _git(repo_b, "add", str(rel_meta))
    _git(repo_b, "commit", "-m", "update verify_cmd and reply_chain")
    _git(repo_b, "push", "origin", task_branch)

    # 3. clone-a 在陈旧任务分支上 record：必须同步后重载新 meta.json 并拦截 rc=9
    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            str(repo_a / rel_meta),
            "--status",
            "DONE",
            "--summary",
            "应执行新 verify_cmd 并失败",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_out["error"] == "verify_failed"
    assert rec_out["verify_rc"] == 9

    # 4. 跳过校验记录时，callback_target 也来自刷新后的 reply_chain=["new-lead"]
    code, skip_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            str(repo_a / rel_meta),
            "--status",
            "BLOCKED",
            "--summary",
            "验证路由也已刷新",
            "--skip-verify-reason",
            "test-routing",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert skip_out["callback_target"] == "new-lead"


def test_branch_mr_verify_ignores_uncommitted_repo_edits(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """当 repo_path 同时是工程目录时，未提交的本地修改不得让 verify_cmd 伪造通过。"""
    import shlex
    import sys

    _, clones = _init_bare_and_clones(tmp_path, ("proj",))
    repo = clones["proj"]

    # main 上提交一个退出 9 的 check.py
    check_py = repo / "check.py"
    check_py.write_text("import sys; sys.exit(9)\n", encoding="utf-8")
    _git(repo, "add", "check.py")
    _git(repo, "commit", "-m", "add failing check")
    _git(repo, "push", "origin", "main")

    monkeypatch.chdir(repo)
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "dirty-verify",
            "--summary",
            "未提交修改不得污染验证",
            "--verify",
            f"{shlex.quote(sys.executable)} check.py",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    # 在工作区做未提交修改让 check.py 返回 0（已提交的 HEAD 仍是退出 9）
    check_py.write_text("import sys; sys.exit(0)\n", encoding="utf-8")

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "未提交修改不应通过验证",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_out["error"] == "verify_failed"
    assert rec_out["verify_rc"] == 9
    # 且用户的未提交修改仍完好保留
    assert "sys.exit(0)" in check_py.read_text(encoding="utf-8")


def test_local_mode_relative_revision_result_md_inspect_full(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """无 repo_path 的本地模式下，传相对路径 RESULT.md@<sha> 记录后，跨目录 inspect --full 仍能读取对应历史修订。"""
    _, clones = _init_bare_and_clones(tmp_path, ("local_repo",))
    repo = clones["local_repo"]
    tlog = str(tmp_path / "log")

    res_file = repo / "RESULT.md"
    res_file.write_text("LOCAL OLD REV\n", encoding="utf-8")
    _git(repo, "add", "RESULT.md")
    _git(repo, "commit", "-m", "old local rev")
    old_sha = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()

    res_file.write_text("LOCAL NEW REV\n", encoding="utf-8")
    _git(repo, "add", "RESULT.md")
    _git(repo, "commit", "-m", "new local rev")

    monkeypatch.chdir(repo)
    code, pack_out = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "pack",
            "--slug",
            "loc-rel-sha",
            "--summary",
            "本地相对路径带 SHA 测试",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, rec_out = _run_json(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "相对路径记录旧修订",
            "--result-md",
            f"RESULT.md@{old_sha}",
        ],
        capsys=capsys,
    )
    assert code == 0

    # 切到无关目录再 inspect --full，须精确读出 old_sha 修订内容
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)
    code, full_out, _ = _run_cli(
        [
            "--task-log-dir",
            tlog,
            "brief",
            "inspect",
            "--brief",
            bid,
            "--full",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_out == "LOCAL OLD REV\n"


def test_branch_mr_single_branch_clone_fetches_task_ref(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """git clone --single-branch -b main 克隆仓在 branch-mr 下应能显式更新远端 tracking ref 并完成 inspect/record。"""
    bare, clones = _init_bare_and_clones(tmp_path, ("normal",))
    repo_normal = clones["normal"]
    repo_single = tmp_path / "single_clone"
    subprocess.run(
        ["git", "clone", "-q", "--single-branch", "-b", "main", str(bare), str(repo_single)],
        check=True,
    )
    _git(repo_single, "config", "user.email", "test@local")
    _git(repo_single, "config", "user.name", "Test")

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "single-br",
            "--summary",
            "测试 single-branch 克隆读取任务分支",
            "--body",
            "正文",
            "--repo-path",
            str(repo_normal),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    # single-branch 克隆默认 refspec 不含 task/*，inspect 与 record 仍须成功
    code, insp_out = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            bid,
            "--repo-path",
            str(repo_single),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_out["brief_id"] == bid
    assert insp_out["status"] == "PENDING"

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "single-branch 克隆完成记录",
            "--repo-path",
            str(repo_single),
            "--host",
            "host-b",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["status"] == "DONE"


def test_branch_mr_unicode_layout_bare_task_id(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """branch-mr 下使用含中文的 layout（如 任务/{task_id}）时，按裸 task_id 执行 inspect 与 record 均须命中。"""
    _, clones = _init_bare_and_clones(tmp_path, ("repo",))
    repo = clones["repo"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "uni-task",
            "--summary",
            "中文目录布局测试",
            "--body",
            "内容",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--layout",
            "任务/{task_id}",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    code, insp_out = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            bid,
            "--repo-path",
            str(repo),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_out["brief_id"] == bid
    assert insp_out["status"] == "PENDING"

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "中文布局记录通过",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["status"] == "DONE"


def test_rebase_push_rejects_done_when_remote_changes_during_verify(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """rebase-push 下若校验期间另一克隆向远端推送了新代码，须拒绝直接 rebase 发布未复验的 DONE。"""
    import shlex
    import sys

    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]

    pusher = tmp_path / "verify_with_concurrent_push.py"
    pusher.write_text(
        "import pathlib, subprocess\n"
        f"rb = pathlib.Path({str(repo_b)!r})\n"
        "(rb / 'check.py').write_text('import sys; sys.exit(9)\\n', encoding='utf-8')\n"
        "subprocess.run(['git', '-C', str(rb), 'add', 'check.py'], check=True)\n"
        "subprocess.run(['git', '-C', str(rb), 'commit', '-q', '-m', 'break check concurrently'], check=True)\n"
        "subprocess.run(['git', '-C', str(rb), 'push', '-q', 'origin', 'main'], check=True)\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(repo_a)
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "concurrent-base",
            "--summary",
            "测试校验期间远端基线变更拦截",
            "--verify",
            f"{shlex.quote(sys.executable)} {shlex.quote(str(pusher))}",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]
    _git(repo_b, "pull", "--rebase", "origin", "main")

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "远端变更后不应发布 DONE",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert rec_out["error"] == "verify_base_changed"
    assert not (Path(pack_out["brief_dir"]) / "DONE").exists()


def test_rebase_push_allows_unpushed_local_commits_when_remote_unchanged(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """rebase-push 下若本地已有未推送实现提交且远端未推进，校验通过后应正常发布 DONE 并一并推送。"""
    import shlex
    import sys

    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]

    (repo_a / "check.py").write_text("import sys; sys.exit(9)\n", encoding="utf-8")
    _git(repo_a, "add", "check.py")
    _git(repo_a, "commit", "-m", "initial failing check")
    _git(repo_a, "push", "origin", "main")

    monkeypatch.chdir(repo_a)
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "local-impl",
            "--summary",
            "本地提交实现后直接 record 应成功发布",
            "--verify",
            f"{shlex.quote(sys.executable)} check.py",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    bid = pack_out["brief_id"]

    # 在本地提交修复（尚未 push 到 origin/main），此时 origin/main 仍是本地 HEAD 的祖先
    (repo_a / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    _git(repo_a, "add", "check.py")
    _git(repo_a, "commit", "-m", "fix check locally without pushing")

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            bid,
            "--status",
            "DONE",
            "--summary",
            "本地实现提交已校验通过",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["status"] == "DONE"
    assert rec_out["synced"] is True

    # clone-b inspect 应看到 DONE 且同步拉到已修复的 check.py
    code, insp_b = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            bid,
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_b["status"] == "DONE"
    assert "sys.exit(0)" in (repo_b / "check.py").read_text(encoding="utf-8")


# ============================================================
# 11. V2 Polish: path@SHA 直传 & 可配置 timezone
# ============================================================


def test_brief_accepts_path_sha_suffix_rebase_push(tmp_path: Path, monkeypatch, capsys) -> None:
    """rebase-push 下 inspect/record --brief 直接支持仓内相对与绝对 path@SHA 指针。"""
    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "sha-rebase",
            "--summary",
            "测试 path@SHA 直传",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    sha = pack_out["sync_commit"]
    assert sha
    rel_dir = Path(pack_out["brief_dir"]).relative_to(repo_a.resolve()).as_posix()
    abs_brief = pack_out["brief_path"]
    assert f"{rel_dir}/BRIEF.md@{sha}" in pack_out["spawn_message"]

    # clone_b 上先通过三种相对形态 + 绝对形态 inspect
    candidates_b = [
        f"{rel_dir}/BRIEF.md@{sha}",
        f"{rel_dir}/meta.json@{sha}",
        f"{rel_dir}@{sha}",
        f"{repo_b.resolve() / rel_dir / 'BRIEF.md'}@{sha}",
    ]
    for target in candidates_b:
        code, insp = _run_json(
            [
                "brief",
                "inspect",
                "--brief",
                target,
                "--repo-path",
                str(repo_b),
                "--sync-mode",
                "rebase-push",
            ],
            capsys=capsys,
        )
        assert code == 0, f"inspect failed for {target}: {insp}"
        assert insp["brief_id"] == pack_out["brief_id"]
        assert insp["status"] == "PENDING"

    # 每种形态均应支持 record（含绝对路径来自 clone_a）
    for idx, target in enumerate(
        [
            f"{rel_dir}/BRIEF.md@{sha}",
            f"{rel_dir}/meta.json@{sha}",
            f"{rel_dir}@{sha}",
            f"{abs_brief}@{sha}",
        ]
    ):
        code, rec = _run_json(
            [
                "brief",
                "record",
                "--brief",
                target,
                "--status",
                "DONE",
                "--summary",
                f"ok-{idx}",
                "--repo-path",
                str(repo_a),
                "--host",
                "host-a",
                "--sync-mode",
                "rebase-push",
            ],
            capsys=capsys,
        )
        assert code == 0, f"record failed for {target}: {rec}"
        assert rec["status"] == "DONE"
        assert rec["brief_id"] == pack_out["brief_id"]

    # 安全负向测试：README.md@SHA、/abs/notes.txt@SHA、../etc/passwd@SHA 必须被拒绝
    notes = tmp_path / "notes.txt"
    notes.write_text("not a brief\n", encoding="utf-8")
    for bad, allowed_codes in [
        (f"README.md@{sha}", {2, 3}),
        (f"{notes}@{sha}", {2}),
        (f"../etc/passwd@{sha}", {2}),
    ]:
        code, err = _run_json(
            [
                "brief",
                "inspect",
                "--brief",
                bad,
                "--repo-path",
                str(repo_a),
                "--sync-mode",
                "rebase-push",
            ],
            capsys=capsys,
        )
        assert code in allowed_codes, f"expected rejection for {bad}, got {code}: {err}"
        assert err["ok"] is False


def test_brief_accepts_path_sha_suffix_branch_mr_and_local(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """branch-mr 与本地模式同样支持 path@SHA 直传，并拒绝非法文件。"""
    _, clones = _init_bare_and_clones(tmp_path, ("clone_a", "clone_b"))
    repo_a = clones["clone_a"]
    repo_b = clones["clone_b"]

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # branch-mr
    code, pack_mr = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "sha-bmr",
            "--summary",
            "branch-mr path@SHA",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    sha = pack_mr["sync_commit"]
    rel_dir = Path(pack_mr["brief_dir"]).relative_to(repo_a.resolve()).as_posix()
    rel_brief_sha = f"{rel_dir}/BRIEF.md@{sha}"
    abs_brief_sha = f"{repo_b.resolve() / rel_dir / 'BRIEF.md'}@{sha}"

    code, insp = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            rel_brief_sha,
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp["brief_id"] == pack_mr["brief_id"]

    code, rec = _run_json(
        [
            "brief",
            "record",
            "--brief",
            rel_brief_sha,
            "--status",
            "DONE",
            "--summary",
            "bmr-sha-ok",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec["status"] == "DONE"

    code, insp2 = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            abs_brief_sha,
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp2["status"] == "DONE"

    # branch-mr 负向安全测试
    code, err = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            f"README.md@{sha}",
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "branch-mr",
        ],
        capsys=capsys,
    )
    assert code in (2, 3)
    assert err["ok"] is False

    # local 模式：/abs/.../BRIEF.md@<sha> 与相对 local_briefs_root 的 <tid>/BRIEF.md@<sha>
    local_log = tmp_path / "local-log"
    code, pack_loc = _run_json(
        [
            "--task-log-dir",
            str(local_log),
            "brief",
            "pack",
            "--slug",
            "sha-local",
            "--summary",
            "local path@SHA",
            "--body",
            "# local body\n",
        ],
        capsys=capsys,
    )
    assert code == 0
    local_brief_sha = f"{pack_loc['brief_path']}@deadbeef"
    local_rel_sha = f"{pack_loc['brief_id']}/BRIEF.md@deadbeef"
    for target in (local_brief_sha, local_rel_sha):
        code, insp_loc = _run_json(
            [
                "--task-log-dir",
                str(local_log),
                "brief",
                "inspect",
                "--brief",
                target,
            ],
            capsys=capsys,
        )
        assert code == 0
        assert insp_loc["brief_id"] == pack_loc["brief_id"]

    code, rec_loc = _run_json(
        [
            "--task-log-dir",
            str(local_log),
            "brief",
            "record",
            "--brief",
            local_brief_sha,
            "--status",
            "DONE",
            "--summary",
            "local-done",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_loc["status"] == "DONE"

    # local 模式负向：相对路径越界
    code, err_trav = _run_json(
        [
            "--task-log-dir",
            str(local_log),
            "brief",
            "inspect",
            "--brief",
            "../escape/BRIEF.md@deadbeef",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err_trav["error"] == "invalid_brief_id"


def test_brief_timezone_buckets_offsets_and_priority(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """跨零点时刻验证 UTC / Asia/Shanghai / America/Los_Angeles 分桶与偏移，以及覆盖优先级。"""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    fixed_utc = datetime(2026, 12, 25, 17, 0, 0, tzinfo=timezone.utc)

    def _fake_now(tz_name: str) -> datetime:
        if tz_name == "local":
            return fixed_utc.astimezone()
        return fixed_utc.astimezone(ZoneInfo(tz_name))

    monkeypatch.setattr(_brief, "_now_in_timezone", _fake_now)

    repo = tmp_path / "tasks"
    repo.mkdir()
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    cases = [
        ("UTC", "2026-12/2026-12-25", "+00:00", "20261225-"),
        ("Asia/Shanghai", "2026-12/2026-12-26", "+08:00", "20261226-"),
        ("America/Los_Angeles", "2026-12/2026-12-25", "-08:00", "20261225-"),
    ]
    for tz_name, expected_bucket, expected_offset, expected_prefix in cases:
        code, pack_out = _run_json(
            [
                "brief",
                "pack",
                "--slug",
                f"tz-{tz_name.lower().replace('/', '-')}",
                "--summary",
                f"tz={tz_name}",
                "--repo-path",
                str(repo),
                "--host",
                "node-tz",
                "--timezone",
                tz_name,
            ],
            capsys=capsys,
        )
        assert code == 0, pack_out
        assert pack_out["timezone"] == tz_name
        assert expected_bucket in pack_out["brief_dir"]
        assert pack_out["brief_id"].startswith(expected_prefix)
        assert pack_out["trace"].startswith(expected_prefix)
        meta = json.loads(Path(pack_out["meta_json_path"]).read_text(encoding="utf-8"))
        assert meta["timezone"] == tz_name
        assert meta["created_at"].endswith(expected_offset)

        code, rec_out = _run_json(
            [
                "brief",
                "record",
                "--brief",
                pack_out["brief_id"],
                "--status",
                "DONE",
                "--summary",
                "tz-done",
                "--repo-path",
                str(repo),
                "--host",
                "node-tz",
                "--timezone",
                tz_name,
            ],
            capsys=capsys,
        )
        assert code == 0, rec_out
        res = json.loads(Path(rec_out["result_json_path"]).read_text(encoding="utf-8"))
        assert res["recorded_at"].endswith(expected_offset)
        done_txt = Path(rec_out["done_marker_path"]).read_text(encoding="utf-8")
        assert expected_offset in done_txt

    # 优先级测试：CLI --timezone > NPC_BRIEF_TIMEZONE > [brief].timezone > "local"
    cfg_home = tmp_path / "npc-home"
    cfg_dir = cfg_home / ".config" / "npc"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("NPC_CONFIG_HOME", str(cfg_home))

    # 无配置 -> local
    code, out_def = _run_json(
        ["brief", "pack", "--slug", "tz-def", "--summary", "default local", "--repo-path", str(repo)],
        capsys=capsys,
    )
    assert code == 0
    assert out_def["timezone"] == "local"

    # config.toml
    (cfg_dir / "config.toml").write_text('[brief]\ntimezone = "UTC"\n', encoding="utf-8")
    code, out_cfg = _run_json(
        ["brief", "pack", "--slug", "tz-cfg", "--summary", "from cfg", "--repo-path", str(repo)],
        capsys=capsys,
    )
    assert code == 0
    assert out_cfg["timezone"] == "UTC"

    # env 覆盖 config.toml
    monkeypatch.setenv("NPC_BRIEF_TIMEZONE", "Asia/Shanghai")
    code, out_env = _run_json(
        ["brief", "pack", "--slug", "tz-env", "--summary", "from env", "--repo-path", str(repo)],
        capsys=capsys,
    )
    assert code == 0
    assert out_env["timezone"] == "Asia/Shanghai"

    # CLI 覆盖 env 与 config.toml
    code, out_cli = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "tz-cli",
            "--summary",
            "from cli",
            "--repo-path",
            str(repo),
            "--timezone",
            "America/Los_Angeles",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert out_cli["timezone"] == "America/Los_Angeles"

    # 非法 CLI / env timezone -> exit 2 invalid_config
    code, err_cli = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "tz-bad-cli",
            "--summary",
            "bad cli tz",
            "--timezone",
            "Mars/Olympus",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err_cli["error"] == "invalid_config"

    monkeypatch.setenv("NPC_BRIEF_TIMEZONE", "../UTC")
    code, err_env = _run_json(
        ["brief", "pack", "--slug", "tz-bad-env", "--summary", "bad env tz"],
        capsys=capsys,
    )
    assert code == 2
    assert err_env["error"] == "invalid_config"


# ============================================================
# sync_mode="auto" / --sync / pointer / host fallback / npc brief sync
# ============================================================


def test_sync_flag_conflicts_and_missing_repo(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"

    # --sync with sync_mode="none" -> conflicting_args exit 2
    for argv in (
        ["--task-log-dir", str(log_dir), "brief", "pack", "--slug", "c1", "--summary", "s", "--sync"],
        ["--task-log-dir", str(log_dir), "brief", "record", "--brief", "missing", "--status", "DONE", "--summary", "s", "--sync"],
        ["--task-log-dir", str(log_dir), "brief", "inspect", "--brief", "missing", "--sync"],
    ):
        code, err = _run_json(argv, capsys=capsys)
        assert code == 2
        assert err["error"] == "conflicting_args"

    # --sync with sync_mode="auto" and no repo_path -> invalid_sync_config exit 2
    for argv in (
        ["--task-log-dir", str(log_dir), "brief", "pack", "--slug", "c2", "--summary", "s", "--sync-mode", "auto", "--sync"],
        ["--task-log-dir", str(log_dir), "brief", "record", "--brief", "missing", "--status", "DONE", "--summary", "s", "--sync-mode", "auto", "--sync"],
        ["--task-log-dir", str(log_dir), "brief", "inspect", "--brief", "missing", "--sync-mode", "auto", "--sync"],
    ):
        code, err = _run_json(argv, capsys=capsys)
        assert code == 2
        assert err["error"] == "invalid_sync_config"

    # sync_mode="auto" with non-git repo_path -> invalid_sync_config exit 2
    plain_repo = tmp_path / "not-a-git-repo"
    plain_repo.mkdir()
    code, err = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "c3",
            "--summary",
            "s",
            "--sync-mode",
            "auto",
            "--repo-path",
            str(plain_repo),
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "invalid_sync_config"


def test_auto_mode_without_repo_degrades_to_local_and_pointer(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"

    code, pack_out = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "pack",
            "--slug",
            "auto-local",
            "--summary",
            "auto without repo",
            "--host",
            "dev-box",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["storage_mode"] == "local"
    assert pack_out["sync_mode"] == "auto"
    assert pack_out["synced"] is False
    assert pack_out["sync_commit"] is None
    assert pack_out["sync_branch"] is None
    # brief_id uses configured host fallback when --from omitted
    assert "-dev-box-auto-local-" in pack_out["brief_id"]
    assert Path(pack_out["pointer"]).is_absolute()
    assert Path(pack_out["pointer"]).name == "meta.json"

    code, insp = _run_json(
        ["--task-log-dir", str(log_dir), "brief", "inspect", "--brief", pack_out["pointer"], "--sync-mode", "auto"],
        capsys=capsys,
    )
    assert code == 0
    assert insp["brief_id"] == pack_out["brief_id"]

    code, rec = _run_json(
        [
            "--task-log-dir",
            str(log_dir),
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "done locally",
            "--host",
            "dev-box",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec["sync_mode"] == "auto"
    assert rec["synced"] is False
    assert Path(rec["pointer"]).is_absolute()


def test_auto_mode_same_host_zero_git_network_and_pointer(tmp_path: Path, monkeypatch, capsys):
    # Pure local git init repo with NO remote configured
    repo = tmp_path / "local-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "local@test.local")
    _git(repo, "config", "user.name", "Local")
    (repo / "README.md").write_text("# local\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # Spy on git subprocess calls to ensure 0 fetch/pull/push/worktree calls
    forbidden_git_ops = {"fetch", "pull", "push", "worktree", "ls-remote"}
    real_run = subprocess.run

    def _spy(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            for arg in cmd[1:]:
                if arg in forbidden_git_ops:
                    raise AssertionError(f"auto 同机热路径不应执行 git {arg}: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _spy)

    # Tracked-free untracked file inside repo should NOT fail pack when will_sync_now=False
    dirty_note = repo / "scratch.txt"
    dirty_note.write_text("untracked\n", encoding="utf-8")

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "same-host",
            "--summary",
            "auto 同机免推",
            "--verify",
            "python3 -c 'import pathlib; assert pathlib.Path(\"scratch.txt\").exists()'",
            "--path",
            str(dirty_note),
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["sync_mode"] == "auto"
    assert pack_out["synced"] is False
    assert pack_out["sync_commit"] is None
    assert pack_out["sync_branch"] == "main"
    assert "-node-a-same-host-" in pack_out["brief_id"]
    assert pack_out["pointer"].endswith("/BRIEF.md")
    assert "@" not in pack_out["pointer"]
    assert not Path(pack_out["pointer"]).is_absolute()

    # inspect using pointer directly (set NPC_BRIEF_HOST so eff.host matches meta.host)
    monkeypatch.setenv("NPC_BRIEF_HOST", "node-a")
    code, insp1 = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            pack_out["pointer"],
            "--repo-path",
            str(repo),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp1["status"] == "PENDING"

    # Also test --from overrides host_fallback in brief_id
    code, pack_from = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "from-override",
            "--summary",
            "explicit from wins",
            "--from",
            "custom-sender",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert "-custom-sender-from-override-" in pack_from["brief_id"]

    # record using pointer directly; verify_cmd runs directly in cwd (no worktree needed)
    # Wait: verify_cwd is work (meta.cwd), let's pack one from inside repo to confirm no worktree
    monkeypatch.chdir(repo)
    code, pack_in_repo = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "in-repo-verify",
            "--summary",
            "同机仓内直接 verify 不建 worktree",
            "--verify",
            "python3 -c 'import pathlib; assert pathlib.Path(\"scratch.txt\").exists()'",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_in_repo["pointer"],
            "--status",
            "DONE",
            "--summary",
            "同机完成",
            "--repo-path",
            str(repo),
            "--host",
            "node-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["synced"] is False
    assert rec_out["sync_mode"] == "auto"
    assert rec_out["sync_commit"] is None
    assert rec_out["verify_rc"] == 0
    assert rec_out["pointer"] == pack_in_repo["pointer"]

    # inspect DONE using pointer directly
    code, insp2 = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            rec_out["pointer"],
            "--repo-path",
            str(repo),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp2["status"] == "DONE"
    assert insp2["done"] is True


def test_auto_mode_cross_host_and_explicit_sync(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]
    mesh = tmp_path / "mesh.json"
    mesh.write_text(
        json.dumps(
            {
                "environmentId": "env-a",
                "threads": {"remote-b": {"threadId": "t-b", "environmentId": "env-b"}},
            }
        ),
        encoding="utf-8",
    )

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # 1. mesh cross_host=True triggers immediate push in auto mode
    code, pack_cross = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "auto-cross",
            "--summary",
            "auto 跨机自动推",
            "--to",
            "remote-b",
            "--mesh-file",
            str(mesh),
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_cross["cross_host"] is True
    assert pack_cross["sync_mode"] == "auto"
    assert pack_cross["synced"] is True
    assert pack_cross["sync_commit"]
    assert pack_cross["pointer"].endswith(f"@{pack_cross['sync_commit']}")

    # 2. explicit --sync on same-host task also triggers immediate push
    code, pack_explicit = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "auto-force",
            "--summary",
            "auto --sync 强制推",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_explicit["sync_mode"] == "auto"
    assert pack_explicit["synced"] is True
    assert pack_explicit["sync_commit"]
    assert pack_explicit["pointer"].endswith(f"@{pack_explicit['sync_commit']}")

    # 3. host-b does NOT have pack_cross yet; record auto-pulls (missing local brief / @SHA) & pushes DONE
    code, rec_b = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_cross["pointer"],
            "--status",
            "DONE",
            "--summary",
            "host-b 异机完成",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_b["sync_mode"] == "auto"
    assert rec_b["synced"] is True
    assert rec_b["sync_commit"]
    assert rec_b["pointer"].endswith(f"@{rec_b['sync_commit']}")

    # 4. host-a inspect on cross-host incomplete local task auto-pulls DONE from remote
    monkeypatch.setenv("NPC_BRIEF_HOST", "host-a")
    code, insp_a = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            pack_cross["brief_id"],
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_a["status"] == "DONE"
    assert insp_a["done"] is True
    assert insp_a["host"] == "host-b"

    # 5. host-b inspects pack_explicit (not yet pulled locally) -> brief_not_found auto-pulls
    monkeypatch.setenv("NPC_BRIEF_HOST", "host-b")
    code, insp_b_missing = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            pack_explicit["brief_id"],
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_b_missing["brief_id"] == pack_explicit["brief_id"]

    # 6. host-b records on pack_explicit (meta.host == host-a != host-b) -> auto pushes DONE back
    code, rec_b2 = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_explicit["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "异机 meta.host 不同也自动推回",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_b2["sync_mode"] == "auto"
    assert rec_b2["synced"] is True

    # host-a inspect sees DONE on pack_explicit (since meta.host == host-a, not cross_host, --sync pulls it!)
    monkeypatch.setenv("NPC_BRIEF_HOST", "host-a")
    code, insp_a2 = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            pack_explicit["brief_id"],
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_a2["status"] == "DONE"
    assert insp_a2["done"] is True


def test_brief_sync_batch_chinese_verify_failed_isolation_and_retry(tmp_path: Path, monkeypatch, capsys):
    bare, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # First create & sync a tracked brief that has DONE, then fail verify to delete DONE
    code, p_tracked = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "tracked-done",
            "--summary",
            "先成功再 verify 失败删 DONE",
            "--verify",
            "python3 -c 'import pathlib; assert pathlib.Path(\"ok.flag\").exists()'",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 0
    # Create ok.flag in work so first record passes
    (work / "ok.flag").write_text("ok\n", encoding="utf-8")
    code, r_ok = _run_json(
        [
            "brief",
            "record",
            "--brief",
            p_tracked["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "首次通过",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert (Path(p_tracked["brief_dir"]) / "DONE").is_file()

    # Now remove ok.flag and re-record in auto mode (deferred) -> VERIFY_FAILED deletes DONE
    (work / "ok.flag").unlink()
    code, r_fail = _run_json(
        [
            "brief",
            "record",
            "--brief",
            p_tracked["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "二次失败删 DONE",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert r_fail["status"] == "VERIFY_FAILED"
    assert not (Path(p_tracked["brief_dir"]) / "DONE").exists()

    # Add a pending brief with Chinese layout dir
    code, p_zh = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "zh-batch",
            "--summary",
            "含中文路径的积压任务",
            "--layout",
            "{host}/任务归档/{yyyy_mm_dd}/{task_id}",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert "任务归档" in p_zh["brief_dir"]

    # Add another host's pending brief & unrelated untracked file
    code, p_other = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "other-host",
            "--summary",
            "他机目录不应被默认同步",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-b",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    unrelated = repo_a / "unrelated-note.txt"
    unrelated.write_text("do not commit\n", encoding="utf-8")

    # dry-run previews only host-a briefs without committing or pushing
    head_before = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
    code, dry = _run_json(
        [
            "brief",
            "sync",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--dry-run",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert dry["dry_run"] is True
    assert dry["synced"] is False
    assert dry["pending_count"] == 2
    assert set(dry["pending_briefs"]) == {p_tracked["brief_id"], p_zh["brief_id"]}
    assert p_other["brief_id"] not in dry["pending_briefs"]
    assert _git(repo_a, "rev-parse", "HEAD").stdout.strip() == head_before

    # Real batch sync
    code, synced = _run_json(
        [
            "brief",
            "sync",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert synced["dry_run"] is False
    assert synced["pulled"] is True
    assert synced["synced"] is True
    assert synced["pending_count"] == 2
    assert set(synced["synced_briefs"]) == {p_tracked["brief_id"], p_zh["brief_id"]}
    assert synced["sync_commit"]
    assert synced["sync_branch"] == "main"

    # Verify committed files excluded unrelated and host-b dir
    committed = _git(repo_a, "show", "--name-only", "--format=", "HEAD").stdout.splitlines()
    assert "unrelated-note.txt" not in committed
    assert not any(p.startswith("host-b/") for p in committed)
    assert unrelated.is_file()

    # host-b inspects synced repo and sees deleted DONE + Chinese brief
    monkeypatch.setenv("NPC_BRIEF_HOST", "host-b")
    code, insp_fail = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            p_tracked["brief_id"],
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_fail["status"] == "VERIFY_FAILED"
    assert insp_fail["done"] is False
    assert any("任务归档" in str(p) for p in (repo_b / "host-a").rglob("*"))

    # --all-hosts picks up host-b's pending dir left on repo_a
    code, sync_all = _run_json(
        [
            "brief",
            "sync",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--all-hosts",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert sync_all["synced"] is True
    assert sync_all["synced_briefs"] == [p_other["brief_id"]]

    # Simulate push failure after pull+commit succeeded -> next sync (pending_count=0) pushes!
    code, p_offline = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "offline-recovery",
            "--summary",
            "commit 后 push 失败再补推",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    real_run = subprocess.run

    def _fail_push(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "push" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "simulated push failure")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _fail_push)
    code, offline_err = _run_json(
        [
            "brief",
            "sync",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
        ],
        capsys=capsys,
    )
    assert code == 1
    assert offline_err["error"] == "git_sync_failed"

    # Restore push; now pending_count==0 but ahead==1 -> sync auto-pushes!
    monkeypatch.setattr(subprocess, "run", real_run)
    code, recovered = _run_json(
        [
            "brief",
            "sync",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert recovered["pending_count"] == 0
    assert recovered["synced"] is True
    assert recovered["sync_commit"]
    assert _git(repo_a, "rev-parse", "HEAD").stdout.strip() == _git(bare, "rev-parse", "main").stdout.strip()


def test_brief_sync_error_guards(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # No repo_path -> exit 2
    code, err = _run_json(["brief", "sync"], capsys=capsys)
    assert code == 2
    assert err["error"] == "invalid_sync_config"

    # Non-git dir -> exit 2
    not_git = tmp_path / "plain"
    not_git.mkdir()
    code, err = _run_json(["brief", "sync", "--repo-path", str(not_git)], capsys=capsys)
    assert code == 2
    assert err["error"] == "invalid_sync_config"

    # Wrong branch -> exit 1
    _, clones = _init_bare_and_clones(tmp_path, ("node",))
    repo = clones["node"]
    _git(repo, "checkout", "-b", "feature/other")
    code, err = _run_json(["brief", "sync", "--repo-path", str(repo), "--branch", "main"], capsys=capsys)
    assert code == 1
    assert err["error"] == "git_sync_failed"


def test_brief_sync_empty_unborn_repo_and_empty_remote_retry(tmp_path: Path, monkeypatch, capsys):
    # Empty bare remote (no main branch yet)
    bare = tmp_path / "empty-remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True, text=True)

    # Empty local repo with unborn HEAD on main
    repo = tmp_path / "unborn-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "unborn@test.local")
    _git(repo, "config", "user.name", "Unborn")
    _git(repo, "remote", "add", "origin", str(bare))

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # 1. --dry-run on empty unborn repo succeeds with pending_count=0
    code, dry = _run_json(
        ["brief", "sync", "--repo-path", str(repo), "--host", "host-u", "--dry-run"],
        capsys=capsys,
    )
    assert code == 0
    assert dry["dry_run"] is True
    assert dry["pending_count"] == 0
    assert dry["synced"] is False

    # 2. empty sync on unborn repo succeeds cleanly with sync_commit=None
    code, empty_sync = _run_json(
        ["brief", "sync", "--repo-path", str(repo), "--host", "host-u"],
        capsys=capsys,
    )
    assert code == 0
    assert empty_sync["synced"] is False
    assert empty_sync["pending_count"] == 0
    assert empty_sync["sync_commit"] is None
    assert empty_sync["pulled"] is False

    # 3. detached HEAD after commit is still rejected as branch mismatch
    # (first pack a brief in auto mode on unborn main, commit via unreachable remote -> local commit created)
    code, p1 = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "first-unborn",
            "--summary",
            "空仓首个提交",
            "--repo-path",
            str(repo),
            "--host",
            "host-u",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert p1["synced"] is False

    # Simulate push failure during first sync: creates initial commit locally, then push fails
    real_run = subprocess.run

    def _fail_push(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "push" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "simulated push failure")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _fail_push)
    code, err = _run_json(
        ["brief", "sync", "--repo-path", str(repo), "--host", "host-u"],
        capsys=capsys,
    )
    assert code == 1
    assert err["error"] == "git_sync_failed"
    local_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert local_head

    # Restore push (remote still has NO main branch!); second sync with pending_count=0 MUST push & create remote main
    monkeypatch.setattr(subprocess, "run", real_run)
    code, recovered = _run_json(
        ["brief", "sync", "--repo-path", str(repo), "--host", "host-u"],
        capsys=capsys,
    )
    assert code == 0
    assert recovered["pending_count"] == 0
    assert recovered["pulled"] is False
    assert recovered["synced"] is True
    assert recovered["sync_commit"]
    assert _git(bare, "rev-parse", "main").stdout.strip() == local_head


def test_record_outside_cwd_relative_result_md_sha_anchors_to_repo(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    repo = clones["host-a"]

    # Commit historical RESULT.md at repo root
    repo_result = repo / "RESULT.md"
    repo_result.write_text("# Historical Repo Result v1\n", encoding="utf-8")
    _git(repo, "add", "RESULT.md")
    _git(repo, "commit", "-m", "add RESULT.md v1")
    v1_sha = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    _git(repo, "push", "origin", "main")

    # Mutate working tree version so only @v1_sha has v1 text
    repo_result.write_text("# Repo Result v2 (dirty)\n", encoding="utf-8")

    # Run from an outside cwd that also has a same-named RESULT.md trap file
    outside = tmp_path / "outside-cwd"
    outside.mkdir()
    (outside / "RESULT.md").write_text("# WRONG OUTSIDE CWD FILE\n", encoding="utf-8")
    monkeypatch.chdir(outside)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "outside-rel-sha",
            "--summary",
            "仓外 cwd 传 RESULT.md@SHA",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "引用仓内历史 RESULT.md@SHA",
            "--result-md",
            f"RESULT.md@{v1_sha}",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["paths"] == [f"RESULT.md@{v1_sha}"]

    monkeypatch.setenv("NPC_BRIEF_HOST", "host-a")
    code, full_text, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            rec_out["pointer"],
            "--full",
            "--repo-path",
            str(repo),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_text == "# Historical Repo Result v1\n"


def test_outside_cwd_relative_side_branch_sha_rejected_when_syncing(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    repo = clones["host-a"]

    # Create a side-branch commit NOT merged into main
    _git(repo, "checkout", "-b", "side-only")
    (repo / "RESULT.md").write_text("# Unmerged Side Branch Result\n", encoding="utf-8")
    _git(repo, "add", "RESULT.md")
    _git(repo, "commit", "-m", "side-only result")
    side_sha = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
    _git(repo, "checkout", "main")

    outside = tmp_path / "outside-cwd"
    outside.mkdir()
    monkeypatch.chdir(outside)

    # pack --sync with relative RESULT.md@<side_sha> from outside cwd -> rejected
    code, err_pack = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "side-sha-pack",
            "--summary",
            "旁支未合入 SHA 校验",
            "--path",
            f"RESULT.md@{side_sha}",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err_pack["error"] == "unsynced_repo_path"

    # First pack cleanly, then record --sync with relative RESULT.md@<side_sha> -> rejected
    code, pack_ok = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "side-sha-rec",
            "--summary",
            "record 旁支未合入 SHA 校验",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, err_rec = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_ok["pointer"],
            "--status",
            "DONE",
            "--summary",
            "试图引用旁支 SHA",
            "--result-md",
            f"RESULT.md@{side_sha}",
            "--repo-path",
            str(repo),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err_rec["error"] == "unsynced_repo_path"


def test_auto_inspect_missing_local_sha_pulls_updated_done(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    # host-a packs and records initial DONE (synced via --sync)
    code, pack_a = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "sha-refresh",
            "--summary",
            "测试 inspect 缺 @SHA 自动拉取",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, rec_old = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_a["pointer"],
            "--status",
            "DONE",
            "--summary",
            "old cached summary",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
            "--sync",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_old["synced"] is True

    # host-b updates DONE with a newer summary (meta.host != host-b -> auto-pushes)
    code, rec_new = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_a["brief_id"],
            "--status",
            "DONE",
            "--summary",
            "updated remote summary",
            "--repo-path",
            str(repo_b),
            "--host",
            "host-b",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_new["synced"] is True
    assert rec_new["sync_commit"] != rec_old["sync_commit"]

    # host-a has old DONE cached locally; inspect --brief <rel>@<new_sha> WITHOUT --sync must auto-pull
    monkeypatch.setenv("NPC_BRIEF_HOST", "host-a")
    code, insp_new = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            rec_new["pointer"],
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert insp_new["status"] == "DONE"
    assert insp_new["done"] is True
    assert insp_new["summary"] == "updated remote summary"


def test_brief_sync_repo_path_is_worktree_subdir(tmp_path: Path, monkeypatch, capsys):
    bare, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    wt_a = clones["host-a"]
    nested_a = wt_a / "nested" / "briefs"
    nested_a.mkdir(parents=True)
    _git(wt_a, "add", ".")
    # Add a placeholder file so nested dir exists on remote too
    (nested_a / ".keep").write_text("", encoding="utf-8")
    _git(wt_a, "add", "nested/briefs/.keep")
    _git(wt_a, "commit", "-m", "add nested briefs dir")
    _git(wt_a, "push", "origin", "main")

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "subdir-sync",
            "--summary",
            "repo_path 指向工作树子目录",
            "--repo-path",
            str(nested_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["synced"] is False

    code, dry = _run_json(
        ["brief", "sync", "--repo-path", str(nested_a), "--host", "host-a", "--dry-run"],
        capsys=capsys,
    )
    assert code == 0
    assert dry["pending_count"] == 1
    assert dry["pending_briefs"] == [pack_out["brief_id"]]

    code, synced = _run_json(
        ["brief", "sync", "--repo-path", str(nested_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 0
    assert synced["synced"] is True
    assert synced["pending_count"] == 1
    assert synced["synced_briefs"] == [pack_out["brief_id"]]
    assert _git(wt_a, "rev-parse", "HEAD").stdout.strip() == _git(bare, "rev-parse", "main").stdout.strip()


def test_brief_sync_rejects_uncommitted_ref_and_keeps_cross_clone_relative(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]

    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    report = repo_a / "report.md"
    report.write_text("# Cross Clone Report\n", encoding="utf-8")

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "ref-check",
            "--summary",
            "测试延迟发布引用校验与跨 clone 相对路径",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "引用仓内未提交 report.md",
            "--result-md",
            str(report),
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["paths"] == ["report.md"]

    # report.md is untracked -> sync must reject with unsynced_repo_path (exit 2)
    code, err = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "unsynced_repo_path"

    # Commit report.md -> sync succeeds, and remote clone inspect --full reads it!
    _git(repo_a, "add", "report.md")
    _git(repo_a, "commit", "-m", "commit report.md")

    code, synced = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 0
    assert synced["synced"] is True

    monkeypatch.setenv("NPC_BRIEF_HOST", "host-b")
    code, full_text, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            pack_out["brief_id"],
            "--full",
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_text == "# Cross Clone Report\n"


def test_brief_sync_reverifies_deferred_done_on_clean_head(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]

    # Committed state is broken
    code_file = repo_a / "code.txt"
    code_file.write_text("broken", encoding="utf-8")
    _git(repo_a, "add", "code.txt")
    _git(repo_a, "commit", "-m", "broken code")
    _git(repo_a, "push", "origin", "main")

    # Uncommitted edit makes local test pass
    code_file.write_text("fixed", encoding="utf-8")
    monkeypatch.chdir(repo_a)

    verify_cmd = "python3 -c 'import pathlib; assert pathlib.Path(\"code.txt\").read_text() == \"fixed\"'"
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "reverify-clean",
            "--summary",
            "测试 sync 干净修订复验延迟 DONE",
            "--verify",
            verify_cmd,
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    # Local auto record passes using uncommitted 'fixed'
    code, rec_local = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "借未提交改动通过",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert (Path(pack_out["brief_dir"]) / "DONE").is_file()

    # sync re-verifies on clean HEAD ('broken') -> exit 1, VERIFY_FAILED pushed, DONE removed
    code, sync_fail = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 1
    assert sync_fail["ok"] is False
    assert sync_fail["error"] == "verify_failed"
    assert sync_fail["failed_briefs"] == [pack_out["brief_id"]]
    assert sync_fail["synced"] is True
    assert not (Path(pack_out["brief_dir"]) / "DONE").exists()
    local_res = json.loads((Path(pack_out["brief_dir"]) / "RESULT.json").read_text(encoding="utf-8"))
    assert local_res["status"] == "VERIFY_FAILED"

    monkeypatch.setenv("NPC_BRIEF_HOST", "host-b")
    code, remote_fail = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            pack_out["brief_id"],
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert remote_fail["status"] == "VERIFY_FAILED"
    assert remote_fail["done"] is False

    # Now actually commit code.txt='fixed', re-record DONE, sync -> exit 0 and DONE pushed!
    _git(repo_a, "add", "code.txt")
    _git(repo_a, "commit", "-m", "fix code.txt")

    code, rec_ok = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "已提交修复后重录 DONE",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, sync_ok = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 0
    assert sync_ok["ok"] is True
    assert sync_ok["synced"] is True

    code, remote_ok = _run_json(
        [
            "brief",
            "inspect",
            "--brief",
            pack_out["brief_id"],
            "--repo-path",
            str(repo_b),
            "--sync-mode",
            "rebase-push",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert remote_ok["status"] == "DONE"
    assert remote_ok["done"] is True


def test_auto_outside_cwd_relative_paths_sync_and_inspect_full(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    repo_a = clones["host-a"]

    outside_work = tmp_path / "outside-work"
    outside_work.mkdir()
    (outside_work / "local_note.txt").write_text("note in outside cwd\n", encoding="utf-8")
    (outside_work / "local_out.md").write_text("# Outside Output\nok\n", encoding="utf-8")
    monkeypatch.chdir(outside_work)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "outside-rel-plain",
            "--summary",
            "仓外相对路径不应被 sync 误杀",
            "--path",
            "local_note.txt",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert str((outside_work / "local_note.txt").resolve()) in pack_out["paths"]

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "仓外相对 RESULT 输出",
            "--result-md",
            "local_out.md",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["paths"] == [str((outside_work / "local_out.md").resolve())]

    # sync succeeds (does NOT mis-resolve local_note.txt / local_out.md inside repo_a)
    code, synced = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 0
    assert synced["synced"] is True

    # inspect --full from a completely different directory still reads local_out.md
    another_dir = tmp_path / "another-dir"
    another_dir.mkdir()
    monkeypatch.chdir(another_dir)
    monkeypatch.setenv("NPC_BRIEF_HOST", "host-a")
    code, full_text, _ = _run_cli(
        [
            "brief",
            "inspect",
            "--brief",
            pack_out["brief_id"],
            "--full",
            "--repo-path",
            str(repo_a),
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert full_text == "# Outside Output\nok\n"


def test_brief_sync_reverifies_unpushed_done_after_pull_rebase(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a = clones["host-a"]
    repo_b = clones["host-b"]

    # Initial committed state passes verify
    (repo_a / "code.txt").write_text("good", encoding="utf-8")
    _git(repo_a, "add", "code.txt")
    _git(repo_a, "commit", "-m", "good code")
    _git(repo_a, "push", "origin", "main")
    monkeypatch.chdir(repo_a)

    verify_cmd = "python3 -c 'import pathlib; assert pathlib.Path(\"code.txt\").read_text() == \"good\"'"
    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "rebase-reverify",
            "--summary",
            "断网已 commit 后远端变基破坏需复验",
            "--verify",
            verify_cmd,
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, _ = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "本地通过",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    # First sync commits locally, then push fails
    real_run = subprocess.run

    def _fail_push(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and "push" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "simulated push failure")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _fail_push)
    code, err1 = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 1
    assert err1["error"] == "git_sync_failed"

    # Meanwhile host-b pushes a commit that breaks code.txt on remote
    monkeypatch.setattr(subprocess, "run", real_run)
    _git(repo_b, "pull", "origin", "main")
    (repo_b / "code.txt").write_text("broken", encoding="utf-8")
    _git(repo_b, "add", "code.txt")
    _git(repo_b, "commit", "-m", "break code on remote")
    _git(repo_b, "push", "origin", "main")

    # Second sync pulls remote's breaking commit, re-verifies unpushed DONE -> VERIFY_FAILED (exit 1)
    code, sync2 = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 1
    assert sync2["ok"] is False
    assert sync2["error"] == "verify_failed"
    assert sync2["failed_briefs"] == [pack_out["brief_id"]]
    assert sync2["synced"] is True
    assert not (Path(pack_out["brief_dir"]) / "DONE").exists()
    res_local = json.loads((Path(pack_out["brief_dir"]) / "RESULT.json").read_text(encoding="utf-8"))
    assert res_local["status"] == "VERIFY_FAILED"


def test_brief_sync_reverify_isolates_worktrees_between_tasks(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    repo_a = clones["host-a"]
    (repo_a / "code.txt").write_text("broken", encoding="utf-8")
    _git(repo_a, "add", "code.txt")
    _git(repo_a, "commit", "-m", "broken code")
    _git(repo_a, "push", "origin", "main")
    monkeypatch.chdir(repo_a)

    # Task 1 mutates code.txt in its cwd to 'good' and exits 0
    cmd1 = "python3 -c 'import pathlib; pathlib.Path(\"code.txt\").write_text(\"good\")'"
    # Task 2 expects code.txt to be 'good' (would falsely pass if worktree were shared!)
    cmd2 = "python3 -c 'import pathlib; assert pathlib.Path(\"code.txt\").read_text() == \"good\"'"

    code, p1 = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "wt-iso-1",
            "--summary",
            "task 1 mutates worktree",
            "--verify",
            cmd1,
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, p2 = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "wt-iso-2",
            "--summary",
            "task 2 must not see task 1 mutation",
            "--verify",
            cmd2,
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, _ = _run_json(
        [
            "brief",
            "record",
            "--brief",
            p1["pointer"],
            "--status",
            "DONE",
            "--summary",
            "task 1 done",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, _ = _run_json(
        [
            "brief",
            "record",
            "--brief",
            p2["pointer"],
            "--status",
            "DONE",
            "--summary",
            "task 2 falsely done via shared mutation",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    code, sync_res = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 1
    assert sync_res["error"] == "verify_failed"
    assert sync_res["failed_briefs"] == [p2["brief_id"]]
    assert (Path(p1["brief_dir"]) / "DONE").is_file()
    assert not (Path(p2["brief_dir"]) / "DONE").exists()
    res2 = json.loads((Path(p2["brief_dir"]) / "RESULT.json").read_text(encoding="utf-8"))
    assert res2["status"] == "VERIFY_FAILED"


def test_pack_parent_dir_missing_repo_path_rejected_when_syncing(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("repo",))
    repo = clones["repo"]
    monkeypatch.chdir(tmp_path)

    for extra_args in (
        ["--sync-mode", "rebase-push"],
        ["--sync-mode", "auto", "--sync"],
    ):
        code, err = _run_json(
            [
                "brief",
                "pack",
                "--slug",
                "missing-in-repo",
                "--summary",
                "父目录传仓内不存在文件",
                "--path",
                "repo/missing.txt",
                "--repo-path",
                str(repo),
                "--host",
                "host-a",
                *extra_args,
            ],
            capsys=capsys,
        )
        assert code == 2
        assert err["error"] == "unsynced_repo_path"


def test_sync_mode_none_with_non_git_repo_path_zero_git_calls(
    tmp_path: Path, monkeypatch, capsys
):
    # cwd is a source git repo; --repo-path is a plain NON-git directory
    src_repo = tmp_path / "src-repo"
    src_repo.mkdir()
    _git(src_repo, "init", "-b", "main")
    _git(src_repo, "config", "user.email", "src@test.local")
    _git(src_repo, "config", "user.name", "Src")
    (src_repo / "report.md").write_text("# Source Report\n", encoding="utf-8")
    _git(src_repo, "add", "report.md")
    _git(src_repo, "commit", "-m", "add report")
    commit_sha = _git(src_repo, "rev-parse", "--short", "HEAD").stdout.strip()

    plain_dir = tmp_path / "plain-non-git-dir"
    plain_dir.mkdir()
    monkeypatch.chdir(src_repo)

    real_run = subprocess.run

    def _no_git(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            raise AssertionError(f"sync_mode=none 不应调用 git: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _no_git)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "none-plain-repo",
            "--summary",
            "none 模式非 git repo_path 零 git 调用",
            "--path",
            f"report.md@{commit_sha}",
            "--repo-path",
            str(plain_dir),
            "--sync-mode",
            "none",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert pack_out["ok"] is True

    code, rec_out = _run_json(
        [
            "brief",
            "record",
            "--brief",
            pack_out["pointer"],
            "--status",
            "DONE",
            "--summary",
            "record 同样零 git 调用",
            "--result-md",
            f"report.md@{commit_sha}",
            "--repo-path",
            str(plain_dir),
            "--sync-mode",
            "none",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert rec_out["ok"] is True


def test_pack_meta_path_entries_preserves_literal_at_hex_in_sync(
    tmp_path: Path, monkeypatch, capsys
):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    repo_a = clones["host-a"]
    literal_file = repo_a / "input@deadbeef"
    literal_file.write_text("literal filename content\n", encoding="utf-8")
    _git(repo_a, "add", "input@deadbeef")
    _git(repo_a, "commit", "-m", "add literal input@deadbeef")
    _git(repo_a, "push", "origin", "main")
    monkeypatch.chdir(repo_a)

    code, pack_out = _run_json(
        [
            "brief",
            "pack",
            "--slug",
            "literal-hex-meta",
            "--summary",
            "meta.json path_entries 保留字面 input@deadbeef",
            "--path",
            "input@deadbeef",
            "--repo-path",
            str(repo_a),
            "--host",
            "host-a",
            "--sync-mode",
            "auto",
        ],
        capsys=capsys,
    )
    assert code == 0

    meta = json.loads((Path(pack_out["brief_dir"]) / "meta.json").read_text(encoding="utf-8"))
    assert {"path": "input@deadbeef", "sha": None} in meta["path_entries"]

    code, synced = _run_json(
        ["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"],
        capsys=capsys,
    )
    assert code == 0
    assert synced["synced"] is True
