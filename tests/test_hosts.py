"""hosts 模块单元测试（v1.7 宿主抽象）。"""

from __future__ import annotations

from pathlib import Path

from npc import hosts


def test_resolve_default_is_generic_without_env():
    h = hosts.resolve_host(env={})
    assert h.name == "generic"
    assert h.source == "default"
    assert h.session_dir_template is None
    assert h.settings_grant is False


def test_resolve_env_detects_claude():
    h = hosts.resolve_host(env={"CLAUDECODE": "1"})
    assert h.name == "claude"
    assert h.source == "env"
    assert h.settings_grant is True
    assert h.session_dir_template == hosts.CLAUDE_SESSION_DIR_TEMPLATE


def test_config_name_overrides_env():
    h = hosts.resolve_host("generic", env={"CLAUDECODE": "1"})
    assert h.name == "generic"
    assert h.source == "config"
    assert h.settings_grant is False


def test_unknown_host_name_gets_generic_capabilities():
    h = hosts.resolve_host("kimi", env={})
    assert h.name == "kimi"
    assert h.settings_grant is False
    assert h.session_dir_template is None


def test_custom_session_dir_enables_mtime_scan(tmp_path: Path):
    h = hosts.resolve_host("kimi", ".kimi/sessions/{proj_key}", env={})
    d = h.session_dir(tmp_path, "-proj-x")
    assert d == tmp_path / ".kimi" / "sessions" / "-proj-x"


def test_claude_session_dir_layout(tmp_path: Path):
    h = hosts.resolve_host("claude", env={})
    assert h.session_dir(tmp_path, "-p") == tmp_path / ".claude" / "projects" / "-p"


def test_generic_session_dir_is_none(tmp_path: Path):
    h = hosts.resolve_host("generic", env={})
    assert h.session_dir(tmp_path, "-p") is None


def test_session_dir_override_on_claude(tmp_path: Path):
    h = hosts.resolve_host("claude", "custom/{proj_key}", env={})
    assert h.session_dir(tmp_path, "-p") == tmp_path / "custom" / "-p"


def test_resolve_from_config(tmp_path: Path):
    from npc import config as _config

    (tmp_path / ".npc").mkdir()
    (tmp_path / ".npc" / "config.toml").write_text(
        '[host]\nname = "kimi"\nsession_dir = ".kimi/s/{proj_key}"\n', encoding="utf-8"
    )
    cfg = _config.load_config(tmp_path, home=tmp_path / "home")
    h = hosts.resolve_host_from_config(cfg, env={})
    assert h.name == "kimi"
    assert h.session_dir_template == ".kimi/s/{proj_key}"


def test_claude_config_dir_redirects_session_dir(tmp_path: Path):
    h = hosts.resolve_host(env={"CLAUDECODE": "1", "CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")})
    assert h.session_dir(Path("/home/u"), "-k") == tmp_path / "cfg" / "projects" / "-k"
    assert h.subagent_root(Path("/home/u"), "-k") == tmp_path / "cfg" / "projects" / "-k"
    assert h.subagent_layout == hosts.LAYOUT_CLAUDE


def test_codex_builtin_host():
    h = hosts.resolve_host("codex", env={})
    assert h.name == "codex"
    assert h.settings_grant is False
    assert h.session_dir_template is None
    assert h.subagent_layout == hosts.LAYOUT_CODEX
    assert h.subagent_root(Path("/home/u"), "-k") == Path("/home/u/.codex/sessions")


def test_generic_has_no_subagent_layout():
    assert hosts.resolve_host(env={}).subagent_layout is None


def test_env_detection_all_supported_hosts():
    cases = [
        ({"T3_ACP_MCP_ENDPOINT": "http://127.0.0.1:9"}, "t3"),
        ({"T3_ACP_MCP_NODE": "/usr/bin/node"}, "t3"),
        ({"T3_ACP_MCP_CALL": "/tmp/call"}, "t3"),
        ({"ORCA_SESSION_ID": "s-1"}, "orca"),
        ({"ORCA_WORKSPACE": "/ws"}, "orca"),
        ({"ORCA_AGENT": "orca-agent"}, "orca"),
        ({"ORCA_MCP_URL": "http://127.0.0.1:8"}, "orca"),
        ({"CLAUDECODE": "1"}, "claude"),
        ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, "claude"),
        ({"CODEX_THREAD_ID": "t-1"}, "codex"),
        ({"CODEX_SANDBOX": "seatbelt"}, "codex"),
        ({"CODEX_MANAGED_BY_NPM": "1"}, "codex"),
        ({"CODEX_CI": "1"}, "codex"),
        ({"PI_CODING_AGENT_DIR": "/tmp/pi"}, "pi"),
        ({"PI_AGENT": "1"}, "pi"),
        ({"PI_SESSION_ID": "ps-1"}, "pi"),
        ({"CURSOR_AGENT": "1"}, "cursor"),
        ({"CURSOR_TRACE_ID": "tr-1"}, "cursor"),
        ({"ANTIGRAVITY_AGENT": "1"}, "antigravity"),
        ({"GEMINI_CLI": "1"}, "antigravity"),
        ({"OPENCODE": "1"}, "opencode"),
        ({"OPENCODE_DIR": "/tmp/oc"}, "opencode"),
        ({"UNKNOWN_VAR": "1"}, "generic"),
        ({"T3_ACP_MCP_ENDPOINT": "   ", "CLAUDECODE": " "}, "generic"),
    ]
    for env, expected in cases:
        h = hosts.resolve_host(env=env)
        assert h.name == expected, f"env={env} got {h.name}, expected {expected}"
        assert h.source == ("default" if expected == "generic" else "env")


def test_t3_takes_priority_over_provider_envs():
    env = {
        "T3_ACP_MCP_ENDPOINT": "http://127.0.0.1:9999",
        "ORCA_SESSION_ID": "o-1",
        "CLAUDECODE": "1",
        "CODEX_THREAD_ID": "c-1",
        "ANTIGRAVITY_AGENT": "1",
        "CURSOR_AGENT": "1",
    }
    assert hosts.resolve_host(env=env).name == "t3"


def test_dispatch_hint_for_host_covers_all_hosts_and_roles():
    assert "delegate_task" in hosts.dispatch_hint_for_host("t3", "implement")
    assert "target" in hosts.dispatch_hint_for_host("t3", "review")
    assert "Orca" in hosts.dispatch_hint_for_host("orca")
    assert "Agent" in hosts.dispatch_hint_for_host("claude", "implement")
    assert "只读" in hosts.dispatch_hint_for_host("claude", "review")
    assert "spawn_agent" in hosts.dispatch_hint_for_host("codex")
    assert "Pi" in hosts.dispatch_hint_for_host("pi")
    assert "Cursor" in hosts.dispatch_hint_for_host("cursor")
    assert "invoke_subagent" in hosts.dispatch_hint_for_host("antigravity")
    assert "OpenCode" in hosts.dispatch_hint_for_host("opencode")
    assert "git worktree" in hosts.dispatch_hint_for_host("generic")
    assert "git worktree" in hosts.dispatch_hint_for_host("brand-new-cli")
