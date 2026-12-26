"""共享 fixtures。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from npc import paths as _paths


@pytest.fixture(autouse=True)
def _isolate_host_env(monkeypatch, tmp_path: Path):
    """屏蔽开发机宿主环境：CLAUDE_CONFIG_DIR 会把 session 目录重定向到真实配置目录，
    NPC_SESSION_ID 会让 sub-agent 扫描按真实 session 过滤，NPC_CONFIG_HOME 与
    NPC_BRIEF_* 会让宿主全局 config.toml / brief 配置污染单测。"""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("NPC_SESSION_ID", raising=False)
    monkeypatch.setenv("NPC_CONFIG_HOME", str(tmp_path / "_npc_config_home"))
    for var in (
        "NPC_BRIEF_REPO",
        "NPC_BRIEF_HOST",
        "NPC_BRIEF_LAYOUT",
        "NPC_BRIEF_SYNC_MODE",
        "NPC_BRIEF_REMOTE",
        "NPC_BRIEF_BRANCH",
        "NPC_BRIEF_MESH_FILE",
        "NPC_BRIEF_TIMEZONE",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """创建一个临时 git 仓库。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("# fake\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


@pytest.fixture
def fake_home(tmp_path: Path) -> Path:
    """提供独立的 fake HOME 目录，避免污染真实 ~/task_log。"""
    home = tmp_path / "home"
    home.mkdir()
    return home


@pytest.fixture
def computed_paths(fake_repo: Path, fake_home: Path) -> _paths.Paths:
    """基于 fake_repo + fake_home 计算的 Paths（固定 run_ts 便于断言）。"""
    p = _paths.compute_paths(fake_repo, run_ts="2026-05-22-1545", home=fake_home)
    _paths.ensure_dirs(p)
    return p


@pytest.fixture
def env_setup(computed_paths: _paths.Paths, monkeypatch) -> _paths.Paths:
    """把 NPC_* 环境变量注入，模拟 init --shell-exports 后的状态。"""
    for k, v in computed_paths.to_env().items():
        monkeypatch.setenv(k, v)
    # session 字段默认空
    monkeypatch.setenv("NPC_SESSION_ID", "")
    monkeypatch.setenv("NPC_TRANSCRIPT_PATH", "")
    monkeypatch.setenv("NPC_SESSION_SOURCE", "test")
    monkeypatch.setenv("NPC_MODE", "interactive")
    monkeypatch.setenv("NPC_FRESH", "false")
    return computed_paths


@pytest.fixture
def make_args():
    """工厂 fixture：构造 argparse.Namespace，便于直接调用 handler。"""
    import argparse

    def _factory(**kwargs):
        ns = argparse.Namespace(state_json=None, run_ts=None, task_log_dir=None)
        for k, v in kwargs.items():
            setattr(ns, k, v)
        return ns

    return _factory


@pytest.fixture(autouse=True)
def pin_host_env(monkeypatch) -> None:
    """固定宿主探测 env：先清掉所有真实宿主标记，再默认按 claude 宿主跑
    （既有测试语义），避免在 T3/Codex/Pi/Orca 内跑 pytest 时被父进程环境变量干扰。"""
    from npc import hosts as _hosts

    for _host_name, markers in _hosts.ENV_DETECTION_ORDER:
        for marker in markers:
            monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")


@pytest.fixture(autouse=True)
def isolate_telemetry(tmp_path: Path, monkeypatch) -> Path:
    """把 NPC_TELEMETRY_ROOT 隔离到 tmp，避免污染真实 ~/task_log/_telemetry。"""
    tel_root = tmp_path / "_telemetry"
    monkeypatch.setenv("NPC_TELEMETRY_ROOT", str(tel_root))
    return tel_root
