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
# sync_mode="auto" / --sync / pointer / host fallback / sync
# ============================================================


def test_sync_flag_conflicts_and_missing_repo(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"
    for argv in (
        ["--task-log-dir", str(log_dir), "brief", "pack", "--slug", "c1", "--summary", "s", "--sync"],
        ["--task-log-dir", str(log_dir), "brief", "record", "--brief", "x", "--status", "DONE", "--summary", "s", "--sync"],
        ["--task-log-dir", str(log_dir), "brief", "inspect", "--brief", "x", "--sync"],
    ):
        code, err = _run_json(argv, capsys=capsys)
        assert code == 2 and err["error"] == "conflicting_args"
    code, err = _run_json(
        ["--task-log-dir", str(log_dir), "brief", "pack", "--slug", "c2", "--summary", "s", "--sync-mode", "auto", "--sync"],
        capsys=capsys,
    )
    assert code == 2 and err["error"] == "invalid_sync_config"


def test_auto_same_host_no_remote_and_pointer_host_fallback(tmp_path: Path, monkeypatch, capsys):
    repo = tmp_path / "local-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "local@test.local")
    _git(repo, "config", "user.name", "Local")
    (repo / "README.md").write_text("# local\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("NPC_BRIEF_HOST", "node-a")

    real_run = subprocess.run

    def _no_net(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            assert not (set(cmd[1:]) & {"fetch", "pull", "push", "worktree", "ls-remote"}), f"unexpected {cmd}"
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _no_net)

    code, pack_out = _run_json(
        [
            "brief", "pack", "--slug", "same-host", "--summary", "同机免推",
            "--verify", "python3 -c 'import pathlib; assert pathlib.Path(\"README.md\").exists()'",
            "--repo-path", str(repo), "--host", "node-a", "--sync-mode", "auto",
        ],
        capsys=capsys,
    )
    assert code == 0 and pack_out["sync_mode"] == "auto" and pack_out["synced"] is False
    assert "-node-a-same-host-" in pack_out["brief_id"]
    assert pack_out["pointer"].endswith("/BRIEF.md") and "@" not in pack_out["pointer"]

    code, insp1 = _run_json(["brief", "inspect", "--brief", pack_out["pointer"], "--repo-path", str(repo), "--sync-mode", "auto"], capsys=capsys)
    assert code == 0 and insp1["status"] == "PENDING"

    code, rec = _run_json(
        [
            "brief", "record", "--brief", pack_out["pointer"], "--status", "DONE", "--summary", "完成",
            "--repo-path", str(repo), "--host", "node-a", "--sync-mode", "auto",
        ],
        capsys=capsys,
    )
    assert code == 0 and rec["synced"] is False and rec["verify_rc"] == 0 and rec["pointer"] == pack_out["pointer"]

    code, insp2 = _run_json(["brief", "inspect", "--brief", rec["pointer"], "--repo-path", str(repo), "--sync-mode", "auto"], capsys=capsys)
    assert code == 0 and insp2["status"] == "DONE" and insp2["done"] is True


def test_auto_cross_host_explicit_sync_and_missing_sha(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a, repo_b = clones["host-a"], clones["host-b"]
    mesh = tmp_path / "mesh.json"
    mesh.write_text(
        json.dumps({"environmentId": "env-a", "threads": {"remote-b": {"threadId": "t-b", "environmentId": "env-b"}}}),
        encoding="utf-8",
    )
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, p_cross = _run_json(
        [
            "brief", "pack", "--slug", "cross", "--summary", "跨机自动推",
            "--to", "remote-b", "--mesh-file", str(mesh),
            "--repo-path", str(repo_a), "--host", "host-a", "--sync-mode", "auto",
        ],
        capsys=capsys,
    )
    assert code == 0 and p_cross["synced"] is True and p_cross["sync_mode"] == "auto"
    assert p_cross["pointer"].endswith(f"@{p_cross['sync_commit']}")

    code, p_force = _run_json(
        [
            "brief", "pack", "--slug", "force", "--summary", "强制推",
            "--repo-path", str(repo_a), "--host", "host-a", "--sync-mode", "auto", "--sync",
        ],
        capsys=capsys,
    )
    assert code == 0 and p_force["synced"] is True and p_force["sync_mode"] == "auto"

    # host-b 异机 record 自动拉取并立即推回 DONE
    code, rec_b = _run_json(
        [
            "brief", "record", "--brief", p_cross["pointer"], "--status", "DONE", "--summary", "v1",
            "--repo-path", str(repo_b), "--host", "host-b", "--sync-mode", "auto",
        ],
        capsys=capsys,
    )
    assert code == 0 and rec_b["synced"] is True and rec_b["sync_mode"] == "auto"

    # host-a inspect 跨机未完成任务自动拉取远端 DONE
    monkeypatch.setenv("NPC_BRIEF_HOST", "host-a")
    code, insp_a = _run_json(
        ["brief", "inspect", "--brief", p_cross["brief_id"], "--repo-path", str(repo_a), "--sync-mode", "auto"],
        capsys=capsys,
    )
    assert code == 0 and insp_a["status"] == "DONE" and insp_a["summary"] == "v1"

    # host-b 更新结果后，host-a 本地虽已有 DONE，传新 @SHA 仍自动拉取
    code, rec_b2 = _run_json(
        [
            "brief", "record", "--brief", p_cross["brief_id"], "--status", "DONE", "--summary", "v2",
            "--repo-path", str(repo_b), "--host", "host-b", "--sync-mode", "auto",
        ],
        capsys=capsys,
    )
    assert code == 0 and rec_b2["synced"] is True
    code, insp_a2 = _run_json(
        ["brief", "inspect", "--brief", rec_b2["pointer"], "--repo-path", str(repo_a), "--sync-mode", "auto"],
        capsys=capsys,
    )
    assert code == 0 and insp_a2["summary"] == "v2"


def test_brief_sync_batch_dry_run_isolation_and_retry(tmp_path: Path, monkeypatch, capsys):
    bare, clones = _init_bare_and_clones(tmp_path, ("host-a", "host-b"))
    repo_a, repo_b = clones["host-a"], clones["host-b"]
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, p1 = _run_json(
        [
            "brief", "pack", "--slug", "zh-task", "--summary", "中文路径批量",
            "--layout", "{host}/任务/{yyyy_mm_dd}/{task_id}",
            "--repo-path", str(repo_a), "--host", "host-a", "--sync-mode", "auto",
        ],
        capsys=capsys,
    )
    code, p_other = _run_json(
        [
            "brief", "pack", "--slug", "other", "--summary", "他机忽略",
            "--repo-path", str(repo_a), "--host", "host-b", "--sync-mode", "auto",
        ],
        capsys=capsys,
    )
    assert code == 0
    (repo_a / "unrelated.txt").write_text("leave me\n", encoding="utf-8")

    # --dry-run 只预览本机
    code, dry = _run_json(["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a", "--dry-run"], capsys=capsys)
    assert code == 0 and dry["dry_run"] is True and dry["synced"] is False
    assert dry["pending_briefs"] == [p1["brief_id"]]

    # 正式 sync：不误提杂项与他机目录
    code, synced = _run_json(["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"], capsys=capsys)
    assert code == 0 and synced["synced"] is True and synced["synced_briefs"] == [p1["brief_id"]]
    committed = _git(repo_a, "show", "--name-only", "--format=", "HEAD").stdout.splitlines()
    assert "unrelated.txt" not in committed and not any(x.startswith("host-b/") for x in committed)
    assert any("任务" in str(x) for x in (repo_b / "host-a").rglob("*")) or _git(repo_b, "pull", "origin", "main").returncode == 0
    assert any("任务" in str(x) for x in (repo_b / "host-a").rglob("*"))

    # --all-hosts 补推他机，且模拟断网后无新脏文件自动补推
    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, *a, **kw: subprocess.CompletedProcess(cmd, 1, "", "offline")
        if isinstance(cmd, (list, tuple)) and "push" in cmd else real_run(cmd, *a, **kw),
    )
    code, offline = _run_json(["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a", "--all-hosts"], capsys=capsys)
    assert code == 1 and offline["error"] == "git_sync_failed"

    monkeypatch.setattr(subprocess, "run", real_run)
    code, recovered = _run_json(["brief", "sync", "--repo-path", str(repo_a), "--host", "host-a"], capsys=capsys)
    assert code == 0 and recovered["pending_count"] == 0 and recovered["synced"] is True
    assert _git(repo_a, "rev-parse", "HEAD").stdout.strip() == _git(bare, "rev-parse", "main").stdout.strip()


def test_brief_sync_empty_unborn_repo_and_subdir(tmp_path: Path, monkeypatch, capsys):
    bare = tmp_path / "empty.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True, text=True)
    wt = tmp_path / "unborn"
    sub = wt / "briefs"
    sub.mkdir(parents=True)
    _git(wt, "init", "-b", "main")
    _git(wt, "config", "user.email", "u@test.local")
    _git(wt, "config", "user.name", "U")
    _git(wt, "remote", "add", "origin", str(bare))
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)

    code, empty_sync = _run_json(["brief", "sync", "--repo-path", str(sub), "--host", "h1"], capsys=capsys)
    assert code == 0 and empty_sync["synced"] is False and empty_sync["sync_commit"] is None

    code, p = _run_json(
        ["brief", "pack", "--slug", "first", "--summary", "空仓子目录首个提交", "--repo-path", str(sub), "--host", "h1", "--sync-mode", "auto"],
        capsys=capsys,
    )
    assert code == 0
    code, first_sync = _run_json(["brief", "sync", "--repo-path", str(sub), "--host", "h1"], capsys=capsys)
    assert code == 0 and first_sync["synced"] is True and first_sync["pending_count"] == 1
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == _git(bare, "rev-parse", "main").stdout.strip()


# ============================================================
# 跨 Harness 探测 + brief <-> goal 动态联动
# ============================================================


def test_brief_pack_detects_harness_and_mode_rules(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"
    monkeypatch.setenv("T3_ACP_MCP_ENDPOINT", "http://127.0.0.1:9999")
    monkeypatch.setenv("CLAUDECODE", "1")

    # 1. t3 环境变量优先于 CLAUDECODE；显式 --mode subagent 无 [DISPATCH] 头且默认生成 BRIEF.md
    code, out_t3 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "t3-sub", "--summary", "子代理任务",
            "--mode", "subagent",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert out_t3["mode"] == "subagent"
    assert out_t3["detected_host"] == "t3"
    assert "delegate_task" in out_t3["dispatch_hint"]
    assert "[DISPATCH]" not in out_t3["spawn_message"]
    assert out_t3["brief_path"] and Path(out_t3["brief_path"]).is_file()
    assert "--status BLOCKED --fact" in out_t3["spawn_message"]
    assert "--status DONE" in out_t3["spawn_message"]

    # 2. --harness 覆盖环境变量
    code, out_orca = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "orca-sub", "--summary", "显式指定 Orca",
            "--mode", "subagent", "--harness", "orca",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert out_orca["detected_host"] == "orca"
    assert "Orca" in out_orca["dispatch_hint"]

    # 3. 显式 --to 时保持 thread 模式与 [DISPATCH] 兼容
    code, out_thread = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "thr", "--summary", "跨顶层线程",
            "--to", "peer-a",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert out_thread["mode"] == "thread"
    assert out_thread["spawn_message"].startswith("[DISPATCH]")

    # 4. --node 单独使用无 --project 报错 exit 2
    code, err = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "bad-node", "--summary", "缺 project",
            "--node", "explore-1",
        ],
        capsys=capsys,
    )
    assert code == 2
    assert err["error"] == "invalid_args"

    # 5. subagent 模式在未显式传 --sync / --sync-mode 时，即使配置了 rebase-push 也默认本地写不调用 git
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    cfg_file = cfg_dir / "config.toml"
    cfg_file.write_text(
        f'[brief]\nrepo_path = "{tmp_path / "not-even-a-git-repo"}"\nsync_mode = "rebase-push"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("NPC_BRIEF_SYNC_MODE", raising=False)
    real_run = subprocess.run

    def _no_git(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            raise AssertionError(f"subagent 默认本地写不应调用 git: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _no_git)
    code, out_local = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "no-push", "--summary", "免推送",
            "--mode", "subagent", "--config", str(cfg_file),
        ],
        capsys=capsys,
    )
    assert code == 0
    assert out_local["sync_mode"] == "none"
    assert out_local["synced"] is False


def test_brief_goal_local_lifecycle_hold_stale_and_drift_check(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    goal_root = tmp_path / "goals"
    log_dir = tmp_path / "log"
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-xyz")

    dag = [
        {"id": "explore-1", "kind": "explore", "title": "排查索引", "assumes": ["A1"]},
        {"id": "exec-1", "kind": "execute", "title": "修复脚本", "depends_on": ["explore-1"]},
    ]
    code, init_out = _run_json(
        [
            "goal", "init", "--local-dir", str(goal_root), "--project", "proj-a",
            "--intent", "定位并修复慢查询",
            "--redline", "禁止直接改生产表",
            "--assumption", "A1:单表索引缺失|若索引正常则停止并上报",
            "--assumption", "A2:仅影响离线报表|若影响线上接口则停止",
            "--dag-json", json.dumps(dag, ensure_ascii=False),
        ],
        capsys=capsys,
    )
    assert code == 0 and init_out["goal_rev"] == 1

    # 1. 不存在的 --node 报错并阻断
    code, err = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "missing-node", "--summary", "测试不存在节点",
            "--project", "proj-a", "--node", "nope", "--local-goal-dir", str(goal_root),
        ],
        capsys=capsys,
    )
    assert code == 3 and err["error"] == "node_not_found"

    # 2. 正常 pack --project --node 自动走 subagent、注入目标头块、把节点置 active
    code, p1 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "exp-1", "--summary", "检查慢查询根因",
            "--project", "proj-a", "--node", "explore-1", "--local-goal-dir", str(goal_root),
            "--verify", "python3 -c 'import sys; sys.exit(0)'",
            "--body", "## 执行步骤\n排查索引和参数。\n",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert p1["mode"] == "subagent"
    assert p1["detected_host"] == "codex"
    assert "spawn_agent" in p1["dispatch_hint"]
    assert p1["project"] == "proj-a" and p1["node_id"] == "explore-1" and p1["goal_rev"] == 1
    assert "[DISPATCH]" not in p1["spawn_message"]
    brief_md = Path(p1["brief_path"]).read_text(encoding="utf-8")
    assert brief_md.startswith("## 项目目标与停步条件")
    assert "定位并修复慢查询" in brief_md
    assert "禁止直接改生产表" in brief_md
    assert "[节点关联] `A1`" in brief_md
    assert "若索引正常则停止并上报" in brief_md
    assert "`A2`" in brief_md
    meta = json.loads(Path(p1["meta_json_path"]).read_text(encoding="utf-8"))
    assert meta["project"] == "proj-a"
    assert meta["node_id"] == "explore-1"
    assert meta["packed_goal_rev"] == 1
    assert meta["mode"] == "subagent"
    assert meta["detected_host"] == "codex"
    code, st = _run_json(["goal", "status", "--local-dir", str(goal_root), "--project", "proj-a"], capsys=capsys)
    assert code == 0 and next(n for n in st["nodes"] if n["id"] == "explore-1")["status"] == "active"

    # 3. 升版目标后，record --status BLOCKED --fact 返回 goal_stale=True、写 live-memory、节点置 blocked、生成幂等 drift_check
    code, _ = _run_json(
        [
            "goal", "update", "--local-dir", str(goal_root), "--project", "proj-a",
            "--expect-rev", "1", "--stage", "executing",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, r1 = _run_json(
        [
            "brief", "record", "--brief", p1["brief_path"], "--status", "BLOCKED",
            "--summary", "单表索引正常，前提不成立",
            "--fact", "实测单表索引正常，系上游批量参数漏传",
        ],
        capsys=capsys,
    )
    assert code == 0
    assert r1["goal_synced"] is True
    assert r1["goal_stale"] is True and r1["current_goal_rev"] == 2
    assert r1["node_status"] == "blocked"
    assert r1["facts_added"] == 1
    assert r1["drift_signal_id"] and r1["drift_signal_deduped"] is False

    # 重复 record 同一 brief_id，drift_check 幂等去重
    code, r1_dup = _run_json(
        [
            "brief", "record", "--brief", p1["brief_path"], "--status", "BLOCKED",
            "--summary", "重复上报", "--fact", "实测单表索引正常，系上游批量参数漏传",
        ],
        capsys=capsys,
    )
    assert code == 0 and r1_dup["drift_signal_deduped"] is True and r1_dup["drift_signal_id"] == r1["drift_signal_id"]

    code, st2 = _run_json(
        ["goal", "status", "--local-dir", str(goal_root), "--project", "proj-a", "--include-memory"],
        capsys=capsys,
    )
    assert code == 0 and st2["next_action"] == "decide"
    assert "实测单表索引正常，系上游批量参数漏传" in st2["live_memory"]
    sig = st2["unconsumed_signals"][0]
    assert sig["level"] == "drift_check"
    assert sig["source"] == "subagent"
    assert sig["dedupe_key"] == f"brief-blocked-{p1['brief_id']}"

    # 4. hard_hold 期间拒绝 pack
    code, hold_sig = _run_json(
        [
            "goal", "steer", "--local-dir", str(goal_root), "--project", "proj-a",
            "--level", "hard_hold", "--message", "人工暂停", "--actor", "human",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, hold_err = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "blocked-pack", "--summary", "暂停期间派单",
            "--project", "proj-a", "--node", "exec-1", "--local-goal-dir", str(goal_root),
        ],
        capsys=capsys,
    )
    assert code == 1 and hold_err["error"] == "goal_on_hold"
    assert not any("blocked-pack" in p.name for p in log_dir.rglob("*") if p.is_dir())

    # 解除暂停并驳回 drift_check
    code, _ = _run_json(
        [
            "goal", "update", "--local-dir", str(goal_root), "--project", "proj-a",
            "--expect-rev", "2", "--actor", "human", "--release-hold",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, _ = _run_json(
        [
            "goal", "decide", "--local-dir", str(goal_root), "--project", "proj-a",
            "--signal-id", sig["signal_id"], "--dismiss", "--reason", "已记录新任务",
        ],
        capsys=capsys,
    )
    assert code == 0

    # 5. verify_cmd 失败时不推进节点状态为 done；通过后推进为 done 且 goal_stale=False
    code, p_fail = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "exec-verify", "--summary", "校验失败保护",
            "--project", "proj-a", "--node", "exec-1", "--local-goal-dir", str(goal_root),
            "--verify", "python3 -c 'import sys; sys.exit(1)'",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, rf = _run_json(
        ["brief", "record", "--brief", p_fail["brief_path"], "--status", "DONE", "--summary", "假完成", "--fact", "不应写入"],
        capsys=capsys,
    )
    assert code == 1 and rf["error"] == "verify_failed"
    code, st3 = _run_json(
        ["goal", "status", "--local-dir", str(goal_root), "--project", "proj-a", "--include-memory"],
        capsys=capsys,
    )
    assert next(n for n in st3["nodes"] if n["id"] == "exec-1")["status"] == "active"
    assert "不应写入" not in st3["live_memory"]

    code, p_ok = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "exec-ok", "--summary", "真完成",
            "--project", "proj-a", "--node", "exec-1", "--local-goal-dir", str(goal_root),
            "--verify", "python3 -c 'import sys; sys.exit(0)'",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, rok = _run_json(
        ["brief", "record", "--brief", p_ok["brief_path"], "--status", "DONE", "--summary", "已修复", "--fact", "参数已补全"],
        capsys=capsys,
    )
    assert code == 0 and rok["goal_synced"] is True and rok["goal_stale"] is False and rok["node_status"] == "done"


def test_brief_goal_http_end_to_end_and_soft_degrade(tmp_path: Path, monkeypatch, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "test_goal_helper", Path(__file__).with_name("test_goal.py")
    )
    assert spec and spec.loader
    tg_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tg_mod)
    _start_mock_viking = tg_mod._start_mock_viking

    api_key = "brief-goal-key"
    server, store, mu, thread = _start_mock_viking(api_key)
    port = server.server_address[1]
    work = tmp_path / "plain"
    work.mkdir()
    log_dir = tmp_path / "log"
    monkeypatch.chdir(work)
    monkeypatch.delenv("NPC_GOAL_LOCAL_DIR", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("OPENVIKING_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("OPENVIKING_API_KEY", api_key)
    monkeypatch.setenv("PI_AGENT", "1")

    try:
        dag = [{"id": "explore-1", "kind": "explore", "title": "排查现状"}]
        code, _ = _run_json(
            [
                "goal", "init", "--project", "http-bg", "--intent", "验证 HTTP 联动",
                "--dag-json", json.dumps(dag, ensure_ascii=False),
            ],
            capsys=capsys,
        )
        assert code == 0

        code, p1 = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "pack", "--slug", "h-exp", "--summary", "远程探索",
                "--project", "http-bg", "--node", "explore-1",
            ],
            capsys=capsys,
        )
        assert code == 0 and p1["detected_host"] == "pi" and p1["mode"] == "subagent"

        code, r1 = _run_json(
            [
                "brief", "record", "--brief", p1["brief_path"], "--status", "BLOCKED",
                "--summary", "撞上反证", "--fact", "假设已推翻",
            ],
            capsys=capsys,
        )
        assert code == 0 and r1["goal_synced"] is True and r1["node_status"] == "blocked"

        code, st = _run_json(["goal", "status", "--project", "http-bg"], capsys=capsys)
        assert code == 0 and st["next_action"] == "decide"
        sig_id = st["unconsumed_signals"][0]["signal_id"]

        patch = {"invalidate": ["explore-1"], "add_nodes": [{"id": "fix-new", "kind": "execute", "title": "新方案"}]}
        code, _ = _run_json(
            [
                "goal", "decide", "--project", "http-bg", "--signal-id", sig_id,
                "--accept", "--dag-patch", json.dumps(patch, ensure_ascii=False),
            ],
            capsys=capsys,
        )
        assert code == 0

        code, p2 = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "pack", "--slug", "h-fix", "--summary", "执行新方案",
                "--project", "http-bg", "--node", "fix-new",
                "--verify", "python3 -c 'import sys; sys.exit(0)'",
            ],
            capsys=capsys,
        )
        assert code == 0 and p2["goal_rev"] == 2

        code, r2 = _run_json(
            ["brief", "record", "--brief", p2["brief_path"], "--status", "DONE", "--summary", "新方案完成"],
            capsys=capsys,
        )
        assert code == 0 and r2["goal_synced"] is True and r2["node_status"] == "done" and r2["goal_stale"] is False

        # 再打一个包，然后停掉 mock OpenViking，验证 record 软降级仍返回 ok=True
        code, p3 = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "pack", "--slug", "h-offline", "--summary", "离线降级验证",
                "--project", "http-bg", "--node", "fix-new",
            ],
            capsys=capsys,
        )
        assert code == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    code, r_deg = _run_json(
        [
            "brief", "record", "--brief", p3["brief_path"], "--status", "DONE",
            "--summary", "远端挂了也能交", "--fact", "离线保留现场事实",
        ],
        capsys=capsys,
    )
    assert code == 0 and r_deg["ok"] is True
    assert r_deg["goal_synced"] is False
    assert r_deg.get("goal_sync_warning")
    assert r_deg["facts"] == ["离线保留现场事实"]
    deg_result_json = json.loads(Path(r_deg["result_json_path"]).read_text(encoding="utf-8"))
    assert deg_result_json["facts"] == ["离线保留现场事实"]


def test_verify_cwd_uses_linked_worktree_for_subagent_and_thread(tmp_path: Path, monkeypatch, capsys):
    repo = tmp_path / "main-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "u@test.local")
    _git(repo, "config", "user.name", "U")
    (repo / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    _git(repo, "add", "check.py")
    _git(repo, "commit", "-m", "init")

    wt = tmp_path / "linked-wt"
    _git(repo, "worktree", "add", "-b", "feat/wt-check", str(wt))
    (wt / "check.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")

    log_dir = tmp_path / "log"
    for mode in ("subagent", "thread"):
        monkeypatch.chdir(repo)
        code, packed = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "pack", "--slug", f"wt-{mode}", "--summary", "worktree 校验",
                "--mode", mode, "--verify", "python3 check.py",
            ],
            capsys=capsys,
        )
        assert code == 0

        # 在 linked worktree 中执行 record：必须校验 worktree 里返回 1 的 check.py 而非主仓里的 0
        target_brief = packed["brief_path"] or packed["brief_id"]
        monkeypatch.chdir(wt)
        (wt / "check.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")
        code, fail_rec = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "record", "--brief", target_brief,
                "--status", "DONE", "--summary", "未修复",
            ],
            capsys=capsys,
        )
        assert code == 1 and fail_rec["error"] == "verify_failed"

        # 修好 worktree 内 check.py 返回 0 后再 record 才能通过
        (wt / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        code, ok_rec = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "record", "--brief", target_brief,
                "--status", "DONE", "--summary", "已修复",
            ],
            capsys=capsys,
        )
        assert code == 0 and ok_rec["status"] == "DONE" and ok_rec["verify_rc"] == 0


def test_verify_cwd_maps_subdir_into_linked_worktree(tmp_path: Path, monkeypatch, capsys):
    repo = tmp_path / "main-repo"
    pkg = repo / "pkg"
    pkg.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "u@test.local")
    _git(repo, "config", "user.name", "U")
    (pkg / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    _git(repo, "add", "pkg/check.py")
    _git(repo, "commit", "-m", "init subdir")

    wt = tmp_path / "linked-wt"
    _git(repo, "worktree", "add", "-b", "feat/wt-subdir", str(wt))
    wt_pkg = wt / "pkg"
    log_dir = tmp_path / "log"

    for mode in ("subagent", "thread"):
        monkeypatch.chdir(pkg)
        code, packed = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "pack", "--slug", f"wt-sub-{mode}", "--summary", "子目录 worktree 映射",
                "--mode", mode, "--verify", "python3 check.py",
            ],
            capsys=capsys,
        )
        assert code == 0
        target_brief = packed["brief_path"] or packed["brief_id"]

        # 在 linked worktree 根目录执行 record：必须映射至 wt/pkg 而非 repo/pkg 或 wt 根
        monkeypatch.chdir(wt)
        (wt_pkg / "check.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")
        code, fail_rec = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "record", "--brief", target_brief,
                "--status", "DONE", "--summary", "未修复",
            ],
            capsys=capsys,
        )
        assert code == 1 and fail_rec["error"] == "verify_failed" and fail_rec["verify_rc"] == 1

        (wt_pkg / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
        code, ok_rec = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "record", "--brief", target_brief,
                "--status", "DONE", "--summary", "已修复",
            ],
            capsys=capsys,
        )
        assert code == 0 and ok_rec["status"] == "DONE" and ok_rec["verify_rc"] == 0


def test_subagent_record_inherits_sync_mode_none_under_rebase_push_config(tmp_path: Path, monkeypatch, capsys):
    _, clones = _init_bare_and_clones(tmp_path, ("host-a",))
    tasks_repo = clones["host-a"]
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f'[brief]\nrepo_path = "{tasks_repo}"\nhost = "host-a"\nsync_mode = "rebase-push"\n',
        encoding="utf-8",
    )
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.delenv("NPC_BRIEF_SYNC_MODE", raising=False)

    real_run = subprocess.run

    def _forbid_net_git(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            sub = set(cmd[1:])
            assert not (sub & {"fetch", "pull", "push", "ls-remote"}), f"subagent 不应触发远端 git: {cmd}"
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", _forbid_net_git)

    code, pack_out = _run_json(
        [
            "brief", "pack", "--slug", "sub-no-push", "--summary", "subagent 免推",
            "--mode", "subagent", "--config", str(cfg_file),
        ],
        capsys=capsys,
    )
    assert code == 0 and pack_out["sync_mode"] == "none" and pack_out["synced"] is False

    # 用 BRIEF.md 路径 record：必须继承 meta.json 的 sync_mode=none，不触发远端 fetch/pull/push
    code, rec_by_path = _run_json(
        [
            "brief", "record", "--brief", pack_out["brief_path"],
            "--status", "DONE", "--summary", "本地完成", "--config", str(cfg_file),
        ],
        capsys=capsys,
    )
    assert code == 0 and rec_by_path["sync_mode"] == "none" and rec_by_path["synced"] is False

    # 用裸 brief_id record：同样继承 sync_mode=none
    code, rec_by_id = _run_json(
        [
            "brief", "record", "--brief", pack_out["brief_id"],
            "--status", "DONE", "--summary", "本地再次记录", "--config", str(cfg_file),
        ],
        capsys=capsys,
    )
    assert code == 0 and rec_by_id["sync_mode"] == "none" and rec_by_id["synced"] is False


def test_verify_cmd_rejects_bare_shell_operators(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    log_dir = tmp_path / "log"

    # true && false 原先在 shell=False 下会被 /usr/bin/true 忽略参数误判 rc=0，必须拦截
    code, p1 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "bare-and", "--summary", "裸连接符拦截",
            "--verify", "true && false",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, r1 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "record", "--brief", p1["brief_id"],
            "--status", "DONE", "--summary", "尝试假通过",
        ],
        capsys=capsys,
    )
    assert code == 1 and r1["error"] == "verify_failed" and r1["verify_rc"] == 2
    assert "sh -c" in Path(r1["verify_log"]).read_text(encoding="utf-8")

    # 显式 sh -c 'true && false' 正常执行并返回 false 的退出码 1
    code, p2 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "sh-c-and", "--summary", "显式 sh -c",
            "--verify", "sh -c 'true && false'",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, r2 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "record", "--brief", p2["brief_id"],
            "--status", "DONE", "--summary", "显式执行失败",
        ],
        capsys=capsys,
    )
    assert code == 1 and r2["error"] == "verify_failed" and r2["verify_rc"] == 1

    # 引号内的 && 字符串（如 python3 -c）不误拦
    code, p3 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "quoted-and", "--summary", "引号内不误拦",
            "--verify", "python3 -c 'print(\"a && b\")'",
        ],
        capsys=capsys,
    )
    assert code == 0
    code, r3 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "record", "--brief", p3["brief_id"],
            "--status", "DONE", "--summary", "正常通过",
        ],
        capsys=capsys,
    )
    assert code == 0 and r3["verify_rc"] == 0


def test_late_brief_record_does_not_overwrite_invalidated_node(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    goal_root = tmp_path / "goals"
    log_dir = tmp_path / "log"

    dag = [
        {"id": "old-step", "kind": "execute", "title": "旧步骤"},
        {"id": "old-down", "kind": "execute", "title": "旧下游", "depends_on": ["old-step"]},
    ]
    code, _ = _run_json(
        [
            "goal", "init", "--local-dir", str(goal_root), "--project", "inv-proj",
            "--intent", "防止迟到回写覆盖作废节点",
            "--dag-json", json.dumps(dag, ensure_ascii=False),
        ],
        capsys=capsys,
    )
    assert code == 0

    code, p1 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "late-done", "--summary", "旧步骤任务",
            "--project", "inv-proj", "--node", "old-step", "--local-goal-dir", str(goal_root),
        ],
        capsys=capsys,
    )
    assert code == 0
    code, p2 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "late-blk", "--summary", "另一旧步骤任务",
            "--project", "inv-proj", "--node", "old-step", "--local-goal-dir", str(goal_root),
        ],
        capsys=capsys,
    )
    assert code == 0

    # 主会话作废 old-step
    code, _ = _run_json(
        [
            "goal", "dag", "--local-dir", str(goal_root), "--project", "inv-proj",
            "--invalidate", "old-step",
        ],
        capsys=capsys,
    )
    assert code == 0

    # 迟到的 DONE 不得把 invalidated 改回 done，old-down 绝不能进入 ready
    code, r_done = _run_json(
        [
            "brief", "record", "--brief", p1["brief_path"], "--status", "DONE",
            "--summary", "迟到完成", "--fact", "旧路径记录事实",
        ],
        capsys=capsys,
    )
    assert code == 0 and r_done["goal_synced"] is True and r_done["node_status"] == "invalidated"

    # 迟到的 BLOCKED + --fact 不得覆盖 invalidated，也不得产生过期 drift_check
    code, r_blk = _run_json(
        [
            "brief", "record", "--brief", p2["brief_path"], "--status", "BLOCKED",
            "--summary", "迟到阻塞", "--fact", "过期反证",
        ],
        capsys=capsys,
    )
    assert code == 0 and r_blk["goal_synced"] is True and r_blk["node_status"] == "invalidated"
    assert "drift_signal_id" not in r_blk

    code, st = _run_json(
        ["goal", "status", "--local-dir", str(goal_root), "--project", "inv-proj", "--include-memory"],
        capsys=capsys,
    )
    assert code == 0
    assert next(n for n in st["nodes"] if n["id"] == "old-step")["status"] == "invalidated"
    assert "old-down" not in st["ready"]
    assert st["unconsumed_signals"] == []
    assert "旧路径记录事实" in st["live_memory"]
    assert "过期反证" in st["live_memory"]


def test_brief_pack_failure_leaves_goal_node_pending(tmp_path: Path, monkeypatch, capsys):
    work = tmp_path / "ws"
    work.mkdir()
    monkeypatch.chdir(work)
    goal_root = tmp_path / "goals"
    log_dir = tmp_path / "log"

    dag = [{"id": "step-1", "kind": "execute", "title": "待执行节点"}]
    code, _ = _run_json(
        [
            "goal", "init", "--local-dir", str(goal_root), "--project", "pend-proj",
            "--intent", "pack 失败不得激活节点",
            "--dag-json", json.dumps(dag, ensure_ascii=False),
        ],
        capsys=capsys,
    )
    assert code == 0

    # 1. 不存在的 --mesh-file 导致 pack 在预检后失败
    code, err1 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "bad-mesh", "--summary", "失败打包",
            "--project", "pend-proj", "--node", "step-1", "--local-goal-dir", str(goal_root),
            "--to", "foo", "--mesh-file", str(tmp_path / "nonexistent" / "mesh.json"),
        ],
        capsys=capsys,
    )
    assert code == 2 and err1["error"] == "invalid_mesh_file"

    # 2. 不存在的 --body-file 导致 pack 失败
    code, err2 = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "bad-body", "--summary", "缺正文文件",
            "--project", "pend-proj", "--node", "step-1", "--local-goal-dir", str(goal_root),
            "--body-file", str(tmp_path / "missing-body.md"),
        ],
        capsys=capsys,
    )
    assert code == 3 and err2["error"] == "body_file_not_found"

    code, st = _run_json(
        ["goal", "status", "--local-dir", str(goal_root), "--project", "pend-proj"],
        capsys=capsys,
    )
    assert code == 0
    assert next(n for n in st["nodes"] if n["id"] == "step-1")["status"] == "pending"
    assert st["ready"] == ["step-1"]


def test_brief_pack_persists_non_secret_goal_config_for_record(tmp_path: Path, monkeypatch, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "test_goal_helper_cfg", Path(__file__).with_name("test_goal.py")
    )
    assert spec and spec.loader
    tg_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tg_mod)
    _start_mock_viking = tg_mod._start_mock_viking

    api_key = "secret-key-not-in-meta"
    server_a, store_a, mu_a, thread_a = _start_mock_viking(api_key)
    port_a = server_a.server_address[1]
    env_file = tmp_path / "ov.env"
    env_file.write_text(f"OPENVIKING_API_KEY={api_key}\n", encoding="utf-8")
    custom_cfg = tmp_path / "custom.toml"
    custom_cfg.write_text(
        f'[experience]\nbase_url = "http://127.0.0.1:{port_a}"\nenv_file = "{env_file}"\n',
        encoding="utf-8",
    )
    work = tmp_path / "plain"
    work.mkdir()
    log_dir = tmp_path / "log"
    monkeypatch.chdir(work)
    monkeypatch.delenv("NPC_GOAL_LOCAL_DIR", raising=False)
    monkeypatch.delenv("OPENVIKING_BASE_URL", raising=False)
    monkeypatch.delenv("OPENVIKING_API_KEY", raising=False)

    try:
        dag = [{"id": "n-cfg", "kind": "execute", "title": "配置复用节点"}]
        code, _ = _run_json(
            [
                "goal", "init", "--project", "cfg-proj", "--intent", "验证配置复用",
                "--config", str(custom_cfg), "--base-url", f"http://127.0.0.1:{port_a}",
                "--api-key", api_key, "--dag-json", json.dumps(dag, ensure_ascii=False),
            ],
            capsys=capsys,
        )
        assert code == 0

        code, packed = _run_json(
            [
                "--task-log-dir", str(log_dir),
                "brief", "pack", "--slug", "cfg-reuse", "--summary", "带 config 打包",
                "--project", "cfg-proj", "--node", "n-cfg", "--config", str(custom_cfg),
            ],
            capsys=capsys,
        )
        assert code == 0
        meta_text = Path(packed["meta_json_path"]).read_text(encoding="utf-8")
        assert api_key not in meta_text
        meta = json.loads(meta_text)
        assert meta["goal_config_path"] == str(custom_cfg.resolve())
        assert meta["goal_base_url"] == f"http://127.0.0.1:{port_a}"

        # record 不传 --config，且环境变量指向不可达端口与错误密钥，仍须复用 meta 中的非敏感配置成功回写服务 A
        code, rec = _run_json(
            [
                "brief", "record", "--brief", packed["brief_path"],
                "--status", "DONE", "--summary", "自动命中服务 A",
            ],
            capsys=capsys,
        )
        assert code == 0 and rec["goal_synced"] is True and rec["node_status"] == "done"

        code, st = _run_json(
            [
                "goal", "status", "--project", "cfg-proj",
                "--base-url", f"http://127.0.0.1:{port_a}", "--api-key", api_key,
            ],
            capsys=capsys,
        )
        assert code == 0 and next(n for n in st["nodes"] if n["id"] == "n-cfg")["status"] == "done"
    finally:
        server_a.shutdown()
        server_a.server_close()
        thread_a.join(timeout=2)


def test_brief_pack_persists_resolved_relative_local_goal_dir_env(tmp_path: Path, monkeypatch, capsys):
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    log_dir = tmp_path / "log"
    monkeypatch.setenv("NPC_GOAL_LOCAL_DIR", "./goals")
    monkeypatch.chdir(dir_a)

    dag = [{"id": "step-rel", "kind": "execute", "title": "相对路径目标"}]
    code, _ = _run_json(
        [
            "goal", "init", "--project", "rel-proj", "--intent", "验证相对目录持久化",
            "--dag-json", json.dumps(dag, ensure_ascii=False),
        ],
        capsys=capsys,
    )
    assert code == 0

    code, packed = _run_json(
        [
            "--task-log-dir", str(log_dir),
            "brief", "pack", "--slug", "rel-env", "--summary", "相对目录打包",
            "--project", "rel-proj", "--node", "step-rel",
        ],
        capsys=capsys,
    )
    assert code == 0
    meta = json.loads(Path(packed["meta_json_path"]).read_text(encoding="utf-8"))
    assert meta["local_goal_dir"] == str((dir_a / "goals").resolve())

    # 切换到全新目录 dir_b（仍保留相对路径环境变量 NPC_GOAL_LOCAL_DIR=./goals），record 必须回写 dir_a/goals/rel-proj
    monkeypatch.chdir(dir_b)
    code, rec = _run_json(
        [
            "brief", "record", "--brief", packed["brief_path"],
            "--status", "DONE", "--summary", "跨目录回写完成",
        ],
        capsys=capsys,
    )
    assert code == 0 and rec["goal_synced"] is True and rec["node_status"] == "done"
    assert not (dir_b / "goals").exists()

    monkeypatch.chdir(dir_a)
    code, st = _run_json(["goal", "status", "--project", "rel-proj"], capsys=capsys)
    assert code == 0 and next(n for n in st["nodes"] if n["id"] == "step-rel")["status"] == "done"


