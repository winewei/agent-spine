"""config.py 测试：候选路径优先级、TOML 解析、错误处理。"""

from __future__ import annotations

from pathlib import Path

import pytest

from npc import config as _config


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_load_config_defaults_when_no_file(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    cfg = _config.load_config(repo, home=home)
    assert cfg.review.engine == "codex"
    assert cfg.review.codex_bin is None
    assert cfg.review.claude_bin is None
    assert cfg.review.claude_model is None
    assert cfg.review.claude_extra_args == ()
    assert cfg.source == "<default>"


def test_load_config_project_local_wins(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".npc" / "config.toml",
        '[review]\nengine = "claude"\n[review.claude]\nbin = "/proj/claude"\n',
    )
    _write(
        home / ".config" / "npc" / "config.toml",
        '[review]\nengine = "codex"\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.review.engine == "claude"
    assert cfg.review.claude_bin == "/proj/claude"
    # 分层合并后 source 列出全部命中层，高优先级在前
    assert cfg.source.startswith(str(repo / ".npc" / "config.toml"))
    assert str(home / ".config" / "npc" / "config.toml") in cfg.source


def test_load_config_user_global_fallback(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        home / ".config" / "npc" / "config.toml",
        '[review]\nengine = "claude"\n[review.claude]\nmodel = "claude-opus-4-7"\n'
        'extra_args = ["--permission-mode", "default"]\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.review.engine == "claude"
    assert cfg.review.claude_model == "claude-opus-4-7"
    assert cfg.review.claude_extra_args == ("--permission-mode", "default")


def test_load_config_task_log_fallback(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        home / "task_log" / "config.toml",
        '[review]\nengine = "codex"\n[review.codex]\nbin = "/opt/codex"\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.review.codex_bin == "/opt/codex"


def test_load_config_override_path(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    explicit = tmp_path / "other.toml"
    _write(explicit, '[review]\nengine = "claude"\n')
    cfg = _config.load_config(repo, override_path=explicit)
    assert cfg.review.engine == "claude"
    assert cfg.source == str(explicit)


def test_load_config_override_missing_raises(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(_config.ConfigError, match="不存在"):
        _config.load_config(repo, override_path=tmp_path / "nope.toml")


def test_load_config_invalid_engine_rejected(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".npc" / "config.toml", '[review]\nengine = "gemini"\n')
    with pytest.raises(_config.ConfigError, match="未知 review engine"):
        _config.load_config(repo, home=home)


def test_load_config_invalid_extra_args_type(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".npc" / "config.toml",
        '[review.claude]\nextra_args = [1, 2]\n',
    )
    with pytest.raises(_config.ConfigError, match="extra_args"):
        _config.load_config(repo, home=home)


def test_load_config_invalid_toml_syntax(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".npc" / "config.toml", "[review\nengine = ?\n")
    with pytest.raises(_config.ConfigError, match="TOML 解析失败"):
        _config.load_config(repo, home=home)


# ============================================================
# [coder] backend + per-phase 路由（MiMo 默认关，按需开）
# ============================================================


def _write_cfg(tmp_path, body: str):
    import pathlib
    d = pathlib.Path(tmp_path) / ".npc"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.toml").write_text(body, encoding="utf-8")
    return pathlib.Path(tmp_path)


def test_coder_backend_default_none(tmp_path):
    from npc.config import load_config
    cfg = load_config(tmp_path)  # 无配置文件
    assert cfg.coder.backend is None
    assert cfg.coder.effective_backend == "claude"
    assert cfg.coder.phase_backends == ()


def test_coder_phase_backends_parsed(tmp_path):
    from npc.config import load_config
    repo = _write_cfg(tmp_path, '[coder]\nbackend="claude"\n[coder.phase]\nfix="mimo"\n')
    cfg = load_config(repo)
    assert cfg.coder.backend == "claude"
    assert cfg.coder.backend_for_phase("fix") == "mimo"
    assert cfg.coder.backend_for_phase("implement") == "claude"


def test_coder_phase_unknown_backend_rejected(tmp_path):
    from npc.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[coder.phase]\nfix="gpt5"\n')
    with pytest.raises(ConfigError):
        load_config(repo)


def test_coder_unknown_backend_rejected(tmp_path):
    from npc.config import load_config, ConfigError
    repo = _write_cfg(tmp_path, '[coder]\nbackend="gpt5"\n')
    with pytest.raises(ConfigError):
        load_config(repo)


# ============================================================
# [providers.*]：自定义 provider 注册表 + 跨层合并
# ============================================================


def test_builtin_providers_present_by_default(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    cfg = _config.load_config(repo, home=home)
    assert {p.name for p in cfg.providers} == {"claude", "mimo", "codex"}
    mimo = cfg.provider("mimo")
    assert mimo.runner == "claude-cli"
    assert mimo.env_file == _config.DEFAULT_MIMO_ENV_FILE
    assert mimo.model == _config.DEFAULT_MIMO_MODEL
    assert cfg.provider("codex").runner == "codex-cli"
    assert cfg.provider("nope") is None


def test_custom_provider_parsed_and_routable(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".npc" / "config.toml",
        '[providers.kimi]\nenv_file = "~/.config/npc/kimi.env"\nmodel = "kimi-k3"\n'
        '[coder]\nbackend = "kimi"\n',
    )
    cfg = _config.load_config(repo, home=home)
    kimi = cfg.provider("kimi")
    assert kimi.runner == "claude-cli"  # 默认 runner
    assert kimi.model == "kimi-k3"
    assert cfg.coder.backend == "kimi"


def test_provider_unknown_runner_rejected(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".npc" / "config.toml", '[providers.x]\nrunner = "gemini-cli"\n')
    with pytest.raises(_config.ConfigError, match="runner"):
        _config.load_config(repo, home=home)


def test_global_providers_project_routing_merge(tmp_path: Path):
    """核心场景：全局定义 provider（凭据层），项目只写路由。"""
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        home / ".config" / "npc" / "config.toml",
        '[providers.deepseek]\nenv_file = "~/.config/npc/deepseek.env"\nmodel = "deepseek-chat"\n'
        '[providers.qwen]\nenv_file = "~/.config/npc/qwen.env"\nmodel = "qwen3-coder-plus"\n',
    )
    _write(
        repo / ".npc" / "config.toml",
        '[coder]\nbackend = "deepseek"\n[coder.phase]\nfix = "qwen"\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.coder.backend == "deepseek"
    assert cfg.coder.backend_for_phase("fix") == "qwen"
    assert cfg.provider("deepseek").model == "deepseek-chat"
    assert cfg.provider("qwen").model == "qwen3-coder-plus"


def test_project_routing_to_undefined_provider_rejected(tmp_path: Path):
    """项目路由引用了任何层都没定义的 provider → 加载期报错，不留到运行期。"""
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".npc" / "config.toml", '[coder]\nbackend = "kimi"\n')
    with pytest.raises(_config.ConfigError, match="kimi"):
        _config.load_config(repo, home=home)


def test_project_overrides_builtin_provider(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".npc" / "config.toml",
        '[providers.mimo]\nenv_file = "/custom/mimo.env"\nmodel = "mimo-next"\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.provider("mimo").env_file == "/custom/mimo.env"
    assert cfg.provider("mimo").model == "mimo-next"


def test_legacy_coder_mimo_env_file_flows_into_provider(tmp_path: Path):
    """旧字段 [coder.mimo].env_file 覆盖内置 mimo provider 的 env_file（兼容通道）。"""
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".npc" / "config.toml",
        '[coder]\nbackend = "mimo"\n[coder.mimo]\nenv_file = "/legacy/mimo.env"\n',
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.coder.mimo_env_file == "/legacy/mimo.env"
    assert cfg.provider("mimo").env_file == "/legacy/mimo.env"


# ============================================================
# v1.7 [host] 配置
# ============================================================


def test_host_section_defaults_to_none(tmp_path):
    cfg = _config.load_config(tmp_path, home=tmp_path / "home")
    assert cfg.host.name is None
    assert cfg.host.session_dir is None


def test_host_section_parsed(tmp_path):
    (tmp_path / ".npc").mkdir()
    (tmp_path / ".npc" / "config.toml").write_text(
        '[host]\nname = "kimi"\nsession_dir = ".kimi/s/{proj_key}"\n',
        encoding="utf-8",
    )
    cfg = _config.load_config(tmp_path, home=tmp_path / "home")
    assert cfg.host.name == "kimi"
    assert cfg.host.session_dir == ".kimi/s/{proj_key}"


def test_host_session_dir_rejects_unknown_placeholder(tmp_path):
    (tmp_path / ".npc").mkdir()
    (tmp_path / ".npc" / "config.toml").write_text(
        '[host]\nsession_dir = ".kimi/{project}"\n', encoding="utf-8"
    )
    with pytest.raises(_config.ConfigError, match="不支持的占位符"):
        _config.load_config(tmp_path, home=tmp_path / "home")


def test_host_session_dir_rejects_malformed_template(tmp_path):
    (tmp_path / ".npc").mkdir()
    (tmp_path / ".npc" / "config.toml").write_text(
        '[host]\nsession_dir = ".kimi/{proj_key"\n', encoding="utf-8"
    )
    with pytest.raises(_config.ConfigError, match="模板语法错误"):
        _config.load_config(tmp_path, home=tmp_path / "home")


def test_host_session_dir_allows_literal_without_placeholder(tmp_path):
    (tmp_path / ".npc").mkdir()
    (tmp_path / ".npc" / "config.toml").write_text(
        '[host]\nsession_dir = ".kimi/sessions"\n', encoding="utf-8"
    )
    cfg = _config.load_config(tmp_path, home=tmp_path / "home")
    assert cfg.host.session_dir == ".kimi/sessions"


def test_host_section_must_be_table(tmp_path):
    (tmp_path / ".npc").mkdir()
    (tmp_path / ".npc" / "config.toml").write_text('host = "kimi"\n', encoding="utf-8")
    with pytest.raises(_config.ConfigError):
        _config.load_config(tmp_path, home=tmp_path / "home")


# ============================================================
# [experience]（v1.8 经验层）
# ============================================================


def _write_exp_cfg(tmp_path, body: str):
    (tmp_path / ".npc").mkdir(exist_ok=True)
    (tmp_path / ".npc" / "config.toml").write_text(body, encoding="utf-8")
    return _config.load_config(tmp_path, home=tmp_path / "home")


def test_experience_defaults_are_off():
    exp = _config.Config().experience
    assert exp.enabled is False
    assert exp.env_file == "~/.openviking/npc-client.env"
    assert exp.base_url is None
    assert exp.api_key_env == "OPENVIKING_API_KEY"
    assert exp.root_env_file == "~/.openviking/root.env"
    assert (exp.timeout_recall_ms, exp.timeout_commit_ms) == (3000, 5000)
    assert (exp.inject_max_tokens_implement, exp.inject_max_tokens_fix) == (800, 600)
    assert exp.score_threshold == 0.35
    assert exp.quota_experiences == 3
    assert exp.session_prefix == "npc"
    assert exp.write_gate == "verified"
    assert exp.extraction_model_declared is None


def test_experience_absent_section_keeps_defaults(tmp_path):
    cfg = _write_exp_cfg(tmp_path, '[review]\nengine = "codex"\n')
    assert cfg.experience == _config.ExperienceConfig()


def test_experience_explicit_values(tmp_path):
    cfg = _write_exp_cfg(
        tmp_path,
        """
[experience]
enabled = true
env_file = "~/x/client.env"
base_url = "http://127.0.0.1:2000"
api_key_env = "OV_KEY"
root_env_file = "~/x/root.env"
timeout_recall_ms = 1500
timeout_commit_ms = 9000
inject_max_tokens_implement = 1200
inject_max_tokens_fix = 400
score_threshold = 0.5
quota_experiences = 5
session_prefix = "spine"
write_gate = "any"
extraction_model_declared = "gpt-5.4"
""",
    )
    exp = cfg.experience
    assert exp.enabled is True
    assert exp.env_file == "~/x/client.env"
    assert exp.base_url == "http://127.0.0.1:2000"
    assert exp.api_key_env == "OV_KEY"
    assert exp.root_env_file == "~/x/root.env"
    assert (exp.timeout_recall_ms, exp.timeout_commit_ms) == (1500, 9000)
    assert exp.inject_max_tokens("implement") == 1200
    assert exp.inject_max_tokens("fix") == 400
    assert exp.score_threshold == 0.5
    assert exp.quota_experiences == 5
    assert exp.session_prefix == "spine"
    assert exp.write_gate == "any"
    assert exp.extraction_model_declared == "gpt-5.4"


def test_experience_rejects_unknown_write_gate(tmp_path):
    with pytest.raises(_config.ConfigError, match="write_gate"):
        _write_exp_cfg(tmp_path, '[experience]\nwrite_gate = "always"\n')


def test_experience_rejects_non_int_timeout(tmp_path):
    with pytest.raises(_config.ConfigError, match="必须是整数"):
        _write_exp_cfg(tmp_path, '[experience]\ntimeout_recall_ms = "3s"\n')


def test_experience_rejects_non_positive_quota(tmp_path):
    with pytest.raises(_config.ConfigError, match="正整数"):
        _write_exp_cfg(tmp_path, "[experience]\nquota_experiences = 0\n")


def test_experience_rejects_non_bool_enabled(tmp_path):
    with pytest.raises(_config.ConfigError, match="必须是布尔值"):
        _write_exp_cfg(tmp_path, '[experience]\nenabled = "yes"\n')


def test_experience_section_must_be_table(tmp_path):
    with pytest.raises(_config.ConfigError, match=r"\[experience\] 节必须是 table"):
        _write_exp_cfg(tmp_path, 'experience = "on"\n')


def test_integrate_and_test_timeout_parsed(tmp_path: Path):
    cfg_dir = tmp_path / ".npc"
    cfg_dir.mkdir()
    (cfg_dir / "config.toml").write_text(
        '[verify]\ntest_timeout = 600\n'
        '[integrate]\nderived = ["uv.lock", "**/generated/**"]\nregenerate = ["uv lock"]\n')
    cfg = _config.load_config(tmp_path, home=tmp_path / "home")
    assert cfg.verify.test_timeout == 600
    assert cfg.integrate.derived == ("uv.lock", "**/generated/**")
    assert cfg.integrate.regenerate == ("uv lock",)


@pytest.mark.parametrize("body", [
    '[integrate]\nregenerate = ["uv lock"]\n',
    '[integrate]\nderived = ["uv.lock"]\n',
    '[integrate]\nderived = "uv.lock"\n',
    '[integrate]\nderived = [""]\n',
])
def test_integrate_config_rejects_invalid(tmp_path: Path, body: str):
    cfg_dir = tmp_path / ".npc"
    cfg_dir.mkdir()
    (cfg_dir / "config.toml").write_text(body)
    with pytest.raises(_config.ConfigError):
        _config.load_config(tmp_path, home=tmp_path / "home")


# ============================================================
# [brief] 配置与 NPC_CONFIG_HOME 隔离
# ============================================================


def test_default_config_home_honors_env(tmp_path: Path, monkeypatch):
    cfg_home = tmp_path / "custom-home"
    _write(
        cfg_home / ".config" / "npc" / "config.toml",
        '[brief]\nrepo_path = "/tmp/example-repo"\nsync_mode = "rebase-push"\nhost = "node-x"\n',
    )
    monkeypatch.setenv("NPC_CONFIG_HOME", str(cfg_home))
    assert _config.default_config_home() == cfg_home
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = _config.load_config(repo)
    assert cfg.brief.repo_path == "/tmp/example-repo"
    assert cfg.brief.sync_mode == "rebase-push"
    assert cfg.brief.host == "node-x"

    # 显式 home 参数优先于 NPC_CONFIG_HOME
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    cfg_explicit = _config.load_config(repo, home=other_home)
    assert cfg_explicit.brief.sync_mode == "none"
    assert cfg_explicit.brief.repo_path is None


def test_brief_defaults_are_local_none(tmp_path: Path):
    cfg = _config.load_config(tmp_path, home=tmp_path / "home")
    assert cfg.brief.repo_path is None
    assert cfg.brief.host is None
    assert cfg.brief.layout is None
    assert cfg.brief.sync_mode == "none"
    assert cfg.brief.remote == "origin"
    assert cfg.brief.branch == "main"
    assert cfg.brief.mesh_file is None
    assert cfg.brief.timezone == "local"


def test_brief_custom_table_parsed(tmp_path: Path):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(
        repo / ".npc" / "config.toml",
        """
[brief]
repo_path = "/srv/tasks"
host = "worker-1"
layout = "{host}/{yyyy_mm}/{yyyy_mm_dd}/{task_id}"
sync_mode = "branch-mr"
remote = "upstream"
branch = "develop"
mesh_file = "/srv/mesh.json"
timezone = "Asia/Shanghai"
""",
    )
    cfg = _config.load_config(repo, home=home)
    assert cfg.brief == _config.BriefConfig(
        repo_path="/srv/tasks",
        host="worker-1",
        layout="{host}/{yyyy_mm}/{yyyy_mm_dd}/{task_id}",
        sync_mode="branch-mr",
        remote="upstream",
        branch="develop",
        mesh_file="/srv/mesh.json",
        timezone="Asia/Shanghai",
    )


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ('brief = "on"\n', r"\[brief\] 节必须是 table"),
        ('[brief]\nunknown_key = "x"\n', "未知字段"),
        ('[brief]\nsync_mode = "rsync"\n', "sync_mode"),
        ('[brief]\nsync_mode = ""\n', "不能为空"),
        ('[brief]\nrepo_path = 123\n', "必须是字符串"),
        ('[brief]\nremote = "-origin"\n', "remote"),
        ('[brief]\nbranch = "-main"\n', "branch"),
        ('[brief]\nlayout = "{host}/{task_id}/../escape"\n', "路径穿越"),
        ('[brief]\nlayout = "/abs/{task_id}"\n', "相对路径"),
        ('[brief]\nlayout = "{host}/{unknown}/{task_id}"\n', "不支持的占位符"),
        ('[brief]\nlayout = "{host}/{yyyy_mm}"\n', "task_id"),
        ('[brief]\nlayout = "{task_id"\n', "模板语法错误"),
        ('[brief]\ntimezone = "Mars/Olympus"\n', "timezone"),
        ('[brief]\ntimezone = "../UTC"\n', "timezone"),
        ('[brief]\ntimezone = "/etc/localtime"\n', "timezone"),
        ('[brief]\ntimezone = ""\n', "不能为空"),
        ('[brief]\ntimezone = "   "\n', "不能为空"),
        ('[brief]\ntimezone = 123\n', "必须是字符串"),
    ],
)
def test_brief_config_rejects_invalid(tmp_path: Path, body: str, match: str):
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".npc" / "config.toml", body)
    with pytest.raises(_config.ConfigError, match=match):
        _config.load_config(repo, home=home)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("local", "local"),
        ("LOCAL", "local"),
        ("UTC", "UTC"),
        ("Asia/Shanghai", "Asia/Shanghai"),
    ],
)
def test_brief_timezone_valid_values(raw: str, expected: str):
    assert _config.validate_brief_timezone(raw) == expected
    assert _config.BriefConfig(timezone=raw).timezone == expected


@pytest.mark.parametrize("raw", ["Mars/Olympus", "../UTC", "/UTC", "UTC\\foo", "  "])
def test_brief_timezone_invalid_values(raw: str):
    with pytest.raises(_config.ConfigError, match="timezone"):
        _config.BriefConfig(timezone=raw)


def test_brief_sync_mode_auto_supported(tmp_path: Path):
    assert _config.SUPPORTED_BRIEF_SYNC_MODES == ("none", "auto", "rebase-push", "branch-mr")
    assert _config.BriefConfig().sync_mode == "none"
    assert _config.BriefConfig(sync_mode="auto").sync_mode == "auto"
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    _write(repo / ".npc" / "config.toml", '[brief]\nsync_mode = "auto"\n')
    cfg = _config.load_config(repo, home=home)
    assert cfg.brief.sync_mode == "auto"
