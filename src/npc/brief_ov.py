"""OpenViking HTTP relay for npc brief (stdlib only, reuses experience.Client)."""

from __future__ import annotations

import os
from pathlib import Path

from . import config as _config, experience, paths as _paths

OV_BRIEF_ROOT = "viking://resources/npc-briefs"
ATTACH_MAX_BYTES = 256 * 1024


def brief_uri(brief_id: str, rel: str) -> str:
    rel = rel.lstrip("/")
    return f"{OV_BRIEF_ROOT}/{brief_id}/{rel}"


def open_client(*, config_path: str | None = None, timeout_ms: int = 5000) -> experience.Client:
    try:
        if config_path:
            exp_cfg = _config.load_config(Path.cwd(), override_path=Path(config_path)).experience
        else:
            try:
                exp_cfg = _config.load_config(_paths.detect_repo_root()).experience
            except _paths.PathsError:
                exp_cfg = _config.ExperienceConfig()
    except _config.ConfigError:
        exp_cfg = _config.ExperienceConfig()
    env = experience.parse_env_file(experience.expand_path(exp_cfg.env_file))
    base_url = (
        os.environ.get(experience.BASE_URL_ENV)
        or exp_cfg.base_url
        or env.get(experience.BASE_URL_ENV)
        or experience.DEFAULT_BASE_URL
    )
    api_key = (
        os.environ.get(exp_cfg.api_key_env)
        or os.environ.get("OPENVIKING_API_KEY")
        or env.get(exp_cfg.api_key_env)
        or env.get("OPENVIKING_API_KEY")
        or ""
    )
    return experience.Client(base_url, api_key, timeout_ms)


def write_text(client: experience.Client, uri: str, content: str, *, mode: str = "replace") -> None:
    client.post(
        "/api/v1/content/write",
        {"uri": uri, "content": content, "mode": mode, "wait": False},
    )


def read_text(client: experience.Client, uri: str) -> str | None:
    try:
        resp = client.get(
            "/api/v1/content/read",
            params={"uri": uri, "offset": 0, "limit": -1, "raw": "true"},
        )
    except experience.ExperienceError as e:
        if e.code == "http_404":
            return None
        raise
    result = resp.get("result")
    return result if isinstance(result, str) else None


def upload_local_file(
    client: experience.Client,
    brief_id: str,
    local_path: Path,
    *,
    remote_name: str | None = None,
) -> None:
    data = local_path.read_bytes()
    if len(data) > ATTACH_MAX_BYTES:
        raise ValueError(f"attachment too large: {local_path} ({len(data)} bytes)")
    name = remote_name or local_path.name
    if name.startswith("attachments/"):
        rel = name
    else:
        rel = f"attachments/{name}"
    write_text(client, brief_uri(brief_id, rel), data.decode("utf-8", errors="replace"))


def ov_spawn_message(brief_id: str, summary: str, *, materialize: bool = False) -> str:
    inspect = f"npc brief inspect --brief {brief_id} --ov-relay"
    if materialize:
        return (
            f"任务 {brief_id}：{summary}\n"
            f"请先 materialize：npc brief inspect --brief {brief_id} --ov-relay --materialize <dir>\n"
            f"或全文：{inspect} --full"
        )
    return (
        f"任务 {brief_id}：{summary}\n"
        f"读取：{inspect} --full ；落盘：{inspect} --materialize <dir>"
    )


def record_quiet_line(
    *,
    brief_id: str,
    status: str,
    verify_rc: int | None,
    pointer: str,
    callback_message: str,
) -> str:
    if status == "DONE" and verify_rc is not None:
        return f"DONE {brief_id} verify_rc={verify_rc} {pointer}"
    first = callback_message.split("\n", 1)[0].strip()
    return first