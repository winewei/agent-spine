"""动态目标依赖图与三级校准信号（纯标准库，支持本地目录与远程 OpenViking HTTP）。"""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import os
import re
import secrets
import sys
import time
from collections import deque
from pathlib import Path
from typing import Callable, Iterator

from . import _io, config as _config, experience, locks as _locks, paths as _paths
from .state import _atomic_write_text

PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
LOCK_TOKEN_RE = re.compile(r"^[0-9a-fA-F_-]{1,64}$")
GOAL_FILE, GOAL_MD_FILE, DAG_FILE = "goal.json", "goal.md", "dag.json"
STEERING_FILE, MEMORY_FILE, LOCK_FILE = "steering.jsonl", "live-memory.md", "_goal_lock.json"
NODE_KINDS = ("explore", "execute", "verify")
NODE_STATUSES = ("pending", "active", "done", "invalidated", "blocked")
LOCAL_DIR_ENV = "NPC_GOAL_LOCAL_DIR"


class GoalError(Exception):
    """目标管理命令的业务或运行错误。"""

    def __init__(self, code: str, message: str, exit_code: int = 1, extra: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.exit_code, self.extra = code, message, exit_code, extra or {}


class LocalStore:
    """本地目录存储（用于离线使用和单元测试）。"""

    def __init__(self, root: Path, project: str) -> None:
        self.dir = root / project

    def read_text(self, filename: str) -> str | None:
        try:
            return (self.dir / filename).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as e:
            raise GoalError("io_error", f"读取 {filename} 失败：{e}") from e

    def write_text(self, filename: str, content: str) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(self.dir / filename, content)
        except OSError as e:
            raise GoalError("io_error", f"写入 {filename} 失败：{e}") from e

    def append_text(self, filename: str, content: str) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with (self.dir / filename).open("a", encoding="utf-8") as f:
                f.write(content)
        except OSError as e:
            raise GoalError("io_error", f"追加 {filename} 失败：{e}") from e

    def delete_file(self, filename: str) -> None:
        try:
            (self.dir / filename).unlink(missing_ok=True)
        except OSError as e:
            raise GoalError("io_error", f"删除 {filename} 失败：{e}") from e

    @contextlib.contextmanager
    def lock(self, owner: str, wait_sec: float = 10.0) -> Iterator[None]:
        try:
            with _locks.held(self.dir / LOCK_FILE, owner=owner, wait_sec=wait_sec):
                yield
        except _locks.LockBusy as e:
            raise GoalError("lock_busy", str(e), 1) from e


def _is_expired(doc: dict | None) -> bool:
    exp = doc.get("expires_at") if doc else None
    return isinstance(exp, (int, float)) and not isinstance(exp, bool) and time.time() > exp


class VikingStore:
    """远程 OpenViking HTTP 存储（仅复用 experience.Client）。"""

    def __init__(self, client: experience.Client, project: str) -> None:
        self.client = client
        self.prefix = f"viking://resources/projects/{project}"
        self._held_lock: dict | None = None

    def _is_meta(self, filename: str) -> bool:
        return filename == LOCK_FILE or filename.startswith("_goal_evict_")

    def _ensure_lease(self) -> None:
        held = self._held_lock
        if held is None:
            return
        now_m = time.monotonic()
        cur = _load_json(self, LOCK_FILE) if now_m < held["exp_mono"] else None
        if not cur or cur.get("token") != held["token"]:
            raise GoalError("lock_lost", "项目远程锁已失效，放弃写入", 1)
        if now_m >= held["renew_at_mono"]:
            lease = held["lease_sec"]
            payload = {"token": held["token"], "owner": held["owner"], "expires_at": time.time() + lease}
            self._write(LOCK_FILE, json.dumps(payload) + "\n", "replace")
            now_m = time.monotonic()
            held["renew_at_mono"], held["exp_mono"] = now_m + lease * 0.5, now_m + lease * 0.9

    def read_text(self, filename: str) -> str | None:
        uri = f"{self.prefix}/{filename}"
        try:
            resp = self.client.get("/api/v1/content/read", params={"uri": uri, "offset": 0, "limit": -1, "raw": "true"})
        except experience.ExperienceError as e:
            if e.code == "http_404":
                return None
            raise GoalError(e.code, e.message) from e
        result = resp.get("result")
        return result if isinstance(result, str) else None

    def _write(self, filename: str, content: str, mode: str) -> None:
        if not self._is_meta(filename):
            self._ensure_lease()
        try:
            self.client.post("/api/v1/content/write", {"uri": f"{self.prefix}/{filename}", "content": content, "mode": mode, "wait": False})
        except experience.ExperienceError as e:
            raise GoalError(e.code, e.message) from e

    def write_text(self, filename: str, content: str) -> None:
        self._write(filename, content, "replace")

    def append_text(self, filename: str, content: str) -> None:
        self._write(filename, content, "append")

    def delete_file(self, filename: str) -> None:
        if not self._is_meta(filename):
            self._ensure_lease()
        try:
            self.client.delete("/api/v1/fs", params={"uri": f"{self.prefix}/{filename}", "recursive": "false", "wait": "false"})
        except experience.ExperienceError as e:
            if e.code != "http_404":
                raise GoalError(e.code, e.message) from e

    def _try_create(self, filename: str, payload: dict) -> bool:
        body = {"uri": f"{self.prefix}/{filename}", "content": json.dumps(payload) + "\n", "mode": "create", "wait": False}
        try:
            self.client.post("/api/v1/content/write", body)
            return True
        except experience.ExperienceError as e:
            if e.code == "http_409":
                return False
            raise GoalError(e.code, e.message) from e

    @contextlib.contextmanager
    def lock(self, owner: str, wait_sec: float = 10.0, ttl_sec: float = 30.0) -> Iterator[None]:
        token = secrets.token_hex(8)
        lease_sec = max(ttl_sec, (self.client.timeout_ms / 1000.0) * 4.0)
        deadline = time.monotonic() + max(0.0, wait_sec)
        acquired = False
        evict_files: list[str] = []
        try:
            while True:
                if self._try_create(LOCK_FILE, {"token": token, "owner": owner, "expires_at": time.time() + lease_sec}):
                    now_m = time.monotonic()
                    self._held_lock = {
                        "token": token, "owner": owner, "lease_sec": lease_sec,
                        "renew_at_mono": now_m + lease_sec * 0.5, "exp_mono": now_m + lease_sec * 0.9,
                    }
                    acquired = True
                    break
                cur = None
                with contextlib.suppress(GoalError):
                    cur = _load_json(self, LOCK_FILE)
                stale_tok = cur.get("token") if cur else None
                evicted = False
                if _is_expired(cur) and isinstance(stale_tok, str) and LOCK_TOKEN_RE.fullmatch(stale_tok):
                    gen, stale_evicts = 0, []
                    while time.monotonic() < deadline:
                        evict_name = f"_goal_evict_{stale_tok}_{gen}.json"
                        if self._try_create(evict_name, {"by": token, "expires_at": time.time() + lease_sec}):
                            evict_exp_mono = time.monotonic() + lease_sec * 0.8
                            evict_files.extend(stale_evicts)
                            evict_files.append(evict_name)
                            recheck = None
                            with contextlib.suppress(GoalError):
                                recheck = _load_json(self, LOCK_FILE)
                            if time.monotonic() < evict_exp_mono and recheck and recheck.get("token") == stale_tok:
                                self.delete_file(LOCK_FILE)
                            evicted = True
                            break
                        ev_cur = None
                        with contextlib.suppress(GoalError):
                            ev_cur = _load_json(self, evict_name)
                        if _is_expired(ev_cur):
                            stale_evicts.append(evict_name)
                            gen += 1
                            continue
                        break
                if evicted:
                    continue
                if time.monotonic() >= deadline:
                    raise GoalError("lock_busy", "项目远程锁繁忙，请稍后重试", 1)
                time.sleep(0.05)
            yield
        finally:
            self._held_lock = None
            if acquired:
                with contextlib.suppress(GoalError):
                    cur = _load_json(self, LOCK_FILE)
                    if cur and cur.get("token") == token:
                        self.delete_file(LOCK_FILE)
            for ef in evict_files:
                with contextlib.suppress(GoalError):
                    self.delete_file(ef)


def open_store(
    project: str,
    *,
    local_dir: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout_ms: int = 5000,
    config_path: str | None = None,
) -> tuple[str, LocalStore | VikingStore]:
    """打开项目目标存储（优先本地目录，否则按配置与环境变量连接远程 OpenViking）。"""
    if not PROJECT_RE.fullmatch(project or ""):
        raise GoalError("invalid_project", f"项目名不合法：{project!r}", 2)
    resolved_local = local_dir if local_dir is not None else os.environ.get(LOCAL_DIR_ENV)
    if resolved_local:
        return project, LocalStore(Path(resolved_local).expanduser(), project)
    try:
        if config_path:
            exp_cfg = _config.load_config(Path.cwd(), override_path=Path(config_path)).experience
        else:
            try:
                exp_cfg = _config.load_config(_paths.detect_repo_root()).experience
            except _paths.PathsError:
                exp_cfg = _config.ExperienceConfig()
    except _config.ConfigError as e:
        raise GoalError("config_error", str(e), 2) from e
    env = experience.parse_env_file(experience.expand_path(exp_cfg.env_file))
    resolved_url = (
        base_url
        or os.environ.get(experience.BASE_URL_ENV)
        or exp_cfg.base_url
        or env.get(experience.BASE_URL_ENV)
        or experience.DEFAULT_BASE_URL
    )
    resolved_key = api_key if api_key is not None else (
        os.environ.get(exp_cfg.api_key_env)
        or os.environ.get("OPENVIKING_API_KEY")
        or env.get(exp_cfg.api_key_env)
        or env.get("OPENVIKING_API_KEY")
        or ""
    )
    return project, VikingStore(experience.Client(resolved_url, resolved_key, timeout_ms), project)


def _open_store(args: argparse.Namespace) -> tuple[str, LocalStore | VikingStore]:
    return open_store(
        args.project,
        local_dir=args.local_dir,
        base_url=args.base_url,
        api_key=args.api_key,
        timeout_ms=args.timeout_ms,
        config_path=args.config,
    )


def _load_json(store: LocalStore | VikingStore, filename: str) -> dict | None:
    raw = store.read_text(filename)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise GoalError("bad_json", f"{filename} JSON 解析失败：{e}") from e
    if not isinstance(data, dict):
        raise GoalError("bad_json", f"{filename} 顶层必须是 JSON 对象")
    return data


def _require_goal(store: LocalStore | VikingStore, project: str) -> dict:
    goal = _load_json(store, GOAL_FILE)
    if goal is None:
        raise GoalError("not_initialized", f"项目 {project} 尚未初始化，请先运行 npc goal init", 3)
    return goal


def _load_dag_nodes(store: LocalStore | VikingStore) -> list[dict]:
    data = _load_json(store, DAG_FILE)
    return data["nodes"] if data and isinstance(data.get("nodes"), list) else []


def _write_dag(store: LocalStore | VikingStore, nodes: list[dict]) -> None:
    store.write_text(DAG_FILE, json.dumps({"nodes": nodes, "updated_at": _io.now_iso()}, ensure_ascii=False, indent=2) + "\n")


def _load_signals(store: LocalStore | VikingStore) -> list[dict]:
    out: list[dict] = []
    for line in (store.read_text(STEERING_FILE) or "").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as e:
            raise GoalError("bad_json", f"{STEERING_FILE} 存在损坏行：{e}") from e
        if isinstance(item, dict):
            out.append(item)
    return out


def render_goal_md(goal: dict) -> str:
    """把 goal.json 渲染为易读的 Markdown 视图。"""
    redlines = [f"- {r}" for r in goal.get("redlines", [])] or ["- （无）"]
    assumptions = [
        f"- **{a['id']}**：{a['text']}" + (f"（停止条件：{a['stop_if']}）" if a.get("stop_if") else "")
        for a in goal.get("assumptions", [])
    ] or ["- （无）"]
    rejected = [f"- [v{r['at_rev']}] `{r['path']}`：{r.get('reason') or '（无原因）'}" for r in goal.get("rejected_paths", [])] or ["- （无）"]
    lines = [
        f"# 目标：{goal['project']}", "", f"- 版本：v{goal['goal_rev']}", f"- 阶段：{goal['stage']}",
        f"- 更新时间：{goal['updated_at']}", f"- 更新者：{goal['updated_by']}", "",
        "## 核心目标", goal["intent"], "", "## 边界约束", *redlines, "",
        "## 前置假设", *assumptions, "", "## 已放弃路线", *rejected,
    ]
    return "\n".join(lines) + "\n"


def _write_goal(store: LocalStore | VikingStore, goal: dict) -> None:
    store.write_text(GOAL_FILE, json.dumps(goal, ensure_ascii=False, indent=2) + "\n")
    store.write_text(GOAL_MD_FILE, render_goal_md(goal))


def _record_decision(goal: dict, signal_id: str, action: str, reason: str, actor: str, rev: int, ts: str) -> None:
    goal.setdefault("consumed_signals", []).append(signal_id)
    goal.setdefault("decisions", []).append(
        {"signal_id": signal_id, "action": action, "reason": reason, "actor": actor, "at_rev": rev, "ts": ts}
    )


def _parse_json_arg(raw: str | None, path: str | None, label: str):
    if raw is not None and path is not None:
        raise GoalError("invalid_args", f"{label} 的文本参数和文件参数只能传一个", 2)
    if path is not None:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError as e:
            raise GoalError("invalid_args", f"读取 {path} 失败：{e}", 2) from e
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise GoalError("invalid_json", f"{label} JSON 解析失败：{e}", 2) from e


def _norm_assumption(obj: object) -> dict:
    if not isinstance(obj, dict) or not str(obj.get("id", "")).strip():
        raise GoalError("invalid_assumption", "假设对象必须包含非空 id", 2)
    return {"id": str(obj["id"]).strip(), "text": str(obj.get("text", "")).strip(), "stop_if": str(obj.get("stop_if", "")).strip()}


def _parse_assumption(raw: str) -> dict:
    s = raw.strip()
    if s.startswith("{"):
        return _norm_assumption(_parse_json_arg(s, None, "assumption"))
    aid, sep, rest = s.partition(":")
    if not sep or not aid.strip():
        raise GoalError("invalid_assumption", f"assumption 格式应为 JSON 或 ID:描述|停止条件：{raw!r}", 2)
    desc, _, stop_if = rest.partition("|")
    return {"id": aid.strip(), "text": desc.strip(), "stop_if": stop_if.strip()}


def _parse_assumptions_json(raw: str) -> list[dict]:
    data = _parse_json_arg(raw, None, "assumptions-json")
    if not isinstance(data, list):
        raise GoalError("invalid_assumption", "assumptions-json 必须是数组", 2)
    return [_norm_assumption(item) for item in data]


def _normalize_node(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise GoalError("invalid_node", "节点必须是 JSON 对象", 2)
    nid = str(raw.get("id", "")).strip()
    kind, status = str(raw.get("kind", "execute")), str(raw.get("status", "pending"))
    deps, assumes = raw.get("depends_on", []), raw.get("assumes", [])
    if not nid or kind not in NODE_KINDS or status not in NODE_STATUSES:
        raise GoalError("invalid_node", f"节点 {nid!r} 的 id/kind/status 非法", 2)
    if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
        raise GoalError("invalid_node", f"节点 {nid} 的 depends_on 必须是字符串数组", 2)
    if not isinstance(assumes, list) or not all(isinstance(a, str) for a in assumes):
        raise GoalError("invalid_node", f"节点 {nid} 的 assumes 必须是字符串数组", 2)
    return {
        "id": nid, "kind": kind, "title": str(raw.get("title", nid)),
        "depends_on": list(deps), "assumes": list(assumes), "status": status,
        "note": None if raw.get("note") is None else str(raw.get("note")),
    }


def _extract_node_list(data: object) -> list[dict]:
    raw_nodes = data.get("nodes") if isinstance(data, dict) else data
    if not isinstance(raw_nodes, list):
        raise GoalError("invalid_dag", "DAG 数据必须是节点数组或含 nodes 数组的对象", 2)
    return [_normalize_node(item) for item in raw_nodes]


def _validate_dag(nodes: list[dict]) -> list[dict]:
    norm = [_normalize_node(n) for n in nodes]
    seen: set[str] = set()
    for n in norm:
        if n["id"] in seen:
            raise GoalError("duplicate_node", f"存在重复节点 id：{n['id']}", 2)
        seen.add(n["id"])
    indeg, children = {nid: 0 for nid in seen}, {nid: [] for nid in seen}
    for n in norm:
        for dep in n["depends_on"]:
            if dep not in seen:
                raise GoalError("unknown_dependency", f"节点 {n['id']} 依赖不存在的节点：{dep}", 2)
            indeg[n["id"]] += 1
            children[dep].append(n["id"])
    queue, visited = deque(nid for nid, deg in indeg.items() if deg == 0), 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in children[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if visited != len(norm):
        raise GoalError("dag_cycle", "依赖图存在有向环", 2)
    return norm


def _upsert_by_id(items: list[dict], incoming: list[dict]) -> list[dict]:
    out = [dict(x) for x in items]
    idx = {x["id"]: i for i, x in enumerate(out)}
    for item in incoming:
        if item["id"] in idx:
            out[idx[item["id"]]] = item
        else:
            idx[item["id"]] = len(out)
            out.append(item)
    return out


def compute_ready(nodes: list[dict]) -> list[str]:
    """返回 status=pending 且前置依赖全部为 done 的节点 id 列表。"""
    status_by_id = {n["id"]: n.get("status") for n in nodes}
    return [n["id"] for n in nodes if n.get("status") == "pending" and all(status_by_id.get(d) == "done" for d in n.get("depends_on", []))]


_DECIDE_CLI_DAG_KEYS = frozenset({"invalidate", "add_nodes", "nodes"})


def _validate_dag_patch(patch: object) -> dict:
    if not isinstance(patch, dict):
        raise GoalError("invalid_dag_patch", "dag_patch 必须是 JSON 对象", 2)
    for key in ("invalidate", "add_nodes", "update_nodes"):
        if patch.get(key) is not None and not isinstance(patch[key], list):
            raise GoalError("invalid_dag_patch", f"dag_patch.{key} 必须是数组", 2)
    return patch


def _validate_decide_cli_dag_patch(patch: object) -> dict:
    if not isinstance(patch, dict):
        raise GoalError("invalid_dag_patch", "dag_patch 必须是 JSON 对象", 2)
    unknown = sorted(set(patch.keys()) - _DECIDE_CLI_DAG_KEYS)
    if unknown:
        allowed = ", ".join(sorted(_DECIDE_CLI_DAG_KEYS))
        raise GoalError(
            "invalid_dag_patch",
            f"dag_patch 含未知键 {unknown}；允许：{allowed}",
            2,
        )
    for key in ("invalidate", "add_nodes", "nodes"):
        if patch.get(key) is not None and not isinstance(patch[key], list):
            raise GoalError("invalid_dag_patch", f"dag_patch.{key} 必须是数组", 2)
    return patch


def _endpoint(fn: Callable[[argparse.Namespace], dict]) -> Callable[[argparse.Namespace], None]:
    def wrapper(args: argparse.Namespace) -> None:
        try:
            _io.emit(fn(args))
        except GoalError as e:
            _io.emit({"ok": False, "error": e.code, "message": e.message, **e.extra})
            sys.exit(e.exit_code)
    return wrapper


@_endpoint
def cli_init(a: argparse.Namespace) -> dict:
    if a.actor != "human":
        raise GoalError("permission_denied", "仅 human 可初始化目标", 2)
    intent = a.intent.strip()
    if not intent:
        raise GoalError("invalid_args", "intent 不能为空", 2)
    assumptions = _parse_assumptions_json(a.assumptions_json) if a.assumptions_json is not None else []
    for raw in a.assumption:
        assumptions = _upsert_by_id(assumptions, [_parse_assumption(raw)])
    dag_raw = _parse_json_arg(a.dag_json, a.dag_file, "dag")
    nodes = _validate_dag(_extract_node_list(dag_raw)) if dag_raw is not None else []
    project, store = _open_store(a)
    with store.lock("init"):
        if _load_json(store, GOAL_FILE) is not None and not a.force:
            raise GoalError("already_initialized", f"项目 {project} 已初始化，如需覆盖请传 --force")
        goal = {
            "project": project, "goal_rev": 1, "stage": a.stage, "intent": intent,
            "redlines": list(a.redline), "assumptions": assumptions, "rejected_paths": [],
            "consumed_signals": [], "decisions": [], "updated_at": _io.now_iso(), "updated_by": a.actor,
        }
        _write_goal(store, goal)
        _write_dag(store, nodes)
        if a.force:
            store.delete_file(STEERING_FILE)
            store.write_text(MEMORY_FILE, f"# Live Memory: {project}\n")
        elif store.read_text(MEMORY_FILE) is None:
            store.write_text(MEMORY_FILE, f"# Live Memory: {project}\n")
    return {"ok": True, "project": project, "goal_rev": 1, "stage": a.stage, "ready": compute_ready(nodes)}


@_endpoint
def cli_update(a: argparse.Namespace) -> dict:
    touches_l1 = a.intent is not None or a.redline is not None or a.clear_redlines or a.release_hold
    if touches_l1 and a.actor != "human":
        raise GoalError("permission_denied", "仅 human 可修改核心目标、边界约束或解除硬暂停", 2)
    if not (touches_l1 or a.assumption or any(x is not None for x in (a.stage, a.assumptions_json, a.reject_path))):
        raise GoalError("missing_update", "至少需要提供一项更新内容", 2)
    if a.intent is not None and not a.intent.strip():
        raise GoalError("invalid_args", "intent 不能为空", 2)
    project, store = _open_store(a)
    with store.lock("update"):
        goal = _require_goal(store, project)
        if goal["goal_rev"] != a.expect_rev:
            raise GoalError("rev_conflict", f"版本冲突：当前 v{goal['goal_rev']}，期望 v{a.expect_rev}", 1, {"current_rev": goal["goal_rev"], "expected_rev": a.expect_rev})
        new_rev, ts = goal["goal_rev"] + 1, _io.now_iso()
        goal.update(goal_rev=new_rev, updated_at=ts, updated_by=a.actor)
        if a.intent is not None:
            goal["intent"] = a.intent.strip()
        if a.clear_redlines:
            goal["redlines"] = []
        elif a.redline is not None:
            goal["redlines"] = list(a.redline)
        if a.stage is not None:
            goal["stage"] = a.stage
        if a.assumptions_json is not None:
            goal["assumptions"] = _parse_assumptions_json(a.assumptions_json)
        for raw in a.assumption:
            goal["assumptions"] = _upsert_by_id(goal.get("assumptions", []), [_parse_assumption(raw)])
        if a.reject_path is not None:
            goal.setdefault("rejected_paths", []).append({"path": a.reject_path, "reason": a.reject_reason or "", "signal_id": None, "at_rev": new_rev, "ts": ts})
        released: list[str] = []
        if a.release_hold:
            consumed = set(goal.get("consumed_signals", []))
            for sig in _load_signals(store):
                sid = sig.get("signal_id")
                if sid and sid not in consumed and sig.get("level") == "hard_hold":
                    consumed.add(sid)
                    released.append(sid)
                    _record_decision(goal, sid, "release_hold", a.reject_reason or "人工解除暂停", a.actor, new_rev, ts)
        _write_goal(store, goal)
    return {"ok": True, "project": project, "goal_rev": new_rev, "stage": goal["stage"], "released_holds": released}


@_endpoint
def cli_dag(a: argparse.Namespace) -> dict:
    project, store = _open_store(a)
    if not (a.dag_json is not None or a.dag_file is not None or a.add_nodes or a.invalidate_ids):
        _require_goal(store, project)
        nodes = _load_dag_nodes(store)
        return {"ok": True, "project": project, "nodes": nodes, "ready": compute_ready(nodes)}
    with store.lock("dag"):
        _require_goal(store, project)
        nodes = _load_dag_nodes(store)
        raw = _parse_json_arg(a.dag_json, a.dag_file, "dag")
        if raw is not None:
            incoming = _extract_node_list(raw)
            nodes = _upsert_by_id(nodes, incoming) if a.merge else incoming
        for item in a.add_nodes:
            nodes = _upsert_by_id(nodes, [_normalize_node(_parse_json_arg(item, None, "add-node"))])
        if a.invalidate_ids:
            by_id = {n["id"]: n for n in nodes}
            for nid in a.invalidate_ids:
                if nid not in by_id:
                    raise GoalError("node_not_found", f"节点不存在：{nid}", 3)
                by_id[nid]["status"] = "invalidated"
        nodes = _validate_dag(nodes)
        _write_dag(store, nodes)
    return {"ok": True, "project": project, "nodes": nodes, "ready": compute_ready(nodes)}


@_endpoint
def cli_node(a: argparse.Namespace) -> dict:
    facts = [f.strip() for f in a.facts if f.strip()]
    note_val = a.note
    if a.status is None and note_val is None and not facts:
        raise GoalError("missing_update", "至少需要提供 --status、--note/--summary 或 --fact 之一", 2)
    project, store = _open_store(a)
    with store.lock("node"):
        _require_goal(store, project)
        nodes = _load_dag_nodes(store)
        target = next((n for n in nodes if n.get("id") == a.node_id), None)
        if target is None:
            raise GoalError("node_not_found", f"节点不存在：{a.node_id}", 3)
        if a.status is not None or note_val is not None:
            if a.status is not None:
                target["status"] = a.status
            if note_val is not None:
                target["note"] = note_val
            _write_dag(store, nodes)
        if facts:
            ts = _io.now_iso()
            store.append_text(MEMORY_FILE, "".join(f"- [{ts}] [{a.node_id}] {f}\n" for f in facts))
    return {"ok": True, "project": project, "node": target, "ready": compute_ready(nodes), "facts_added": len(facts)}


@_endpoint
def cli_steer(a: argparse.Namespace) -> dict:
    msg = (a.message or "").strip()
    if not msg:
        raise GoalError("invalid_args", "信号内容不能为空", 2)
    patch_raw = _parse_json_arg(a.dag_patch, a.dag_patch_file, "dag-patch")
    patch = _validate_dag_patch(patch_raw) if patch_raw is not None else None
    project, store = _open_store(a)
    with store.lock("steer"):
        goal = _require_goal(store, project)
        consumed = set(goal.get("consumed_signals", []))
        if a.dedupe_key:
            for existing in _load_signals(store):
                if existing.get("signal_id") not in consumed and existing.get("dedupe_key") == a.dedupe_key:
                    return {"ok": True, "project": project, "deduped": True, "signal_id": existing["signal_id"], "level": existing["level"]}
        signal_id = f"sig-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
        entry = {"signal_id": signal_id, "level": a.level, "message": msg, "actor": a.actor, "broken_assumption": a.broken_assumption, "dag_patch": patch, "dedupe_key": a.dedupe_key, "ts": _io.now_iso()}
        store.append_text(STEERING_FILE, json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n")
    return {"ok": True, "project": project, "deduped": False, "signal_id": signal_id, "level": a.level}


def _compute_next_action(nodes: list[dict], unconsumed: list[dict], ready: list[str]) -> str:
    levels = {s.get("level") for s in unconsumed}
    if "hard_hold" in levels:
        return "hold"
    if "drift_check" in levels:
        return "decide"
    if ready:
        return "advance"
    if nodes and all(n.get("status") in {"done", "invalidated"} for n in nodes):
        return "completed"
    return "idle"


def load_goal_context(store: LocalStore | VikingStore, project: str) -> dict:
    """读取项目当前目标卡、依赖图节点、未处理信号与下一步动作。"""
    goal = _require_goal(store, project)
    nodes = _load_dag_nodes(store)
    consumed = set(goal.get("consumed_signals", []))
    unconsumed = [s for s in _load_signals(store) if s.get("signal_id") not in consumed]
    ready = compute_ready(nodes)
    next_action = _compute_next_action(nodes, unconsumed, ready)
    return {
        "goal": goal,
        "nodes": nodes,
        "ready": ready,
        "unconsumed_signals": unconsumed,
        "next_action": next_action,
    }


def prepare_brief_goal(
    store: LocalStore | VikingStore,
    project: str,
    *,
    node_id: str | None = None,
) -> dict:
    """为 brief pack 做只读预检：读取目标上下文、拦截 hard_hold 并校验节点存在（不修改 dag.json）。"""
    ctx = load_goal_context(store, project)
    if ctx["next_action"] == "hold":
        raise GoalError(
            "goal_on_hold",
            f"项目 {project} 当前处于 hard_hold 暂停状态，请先由人工处理后再派发新任务",
            1,
        )
    target: dict | None = None
    if node_id:
        target = next((n for n in ctx["nodes"] if n.get("id") == node_id), None)
        if target is None:
            raise GoalError("node_not_found", f"节点不存在：{node_id}", 3)
    return {
        **ctx,
        "node": target,
    }


def activate_brief_goal_node(store: LocalStore | VikingStore, project: str, node_id: str) -> dict:
    """校验节点存在，并在原状态为 pending 时更新为 active（加锁执行）。"""
    with store.lock("brief-pack"):
        goal = _require_goal(store, project)
        nodes = _load_dag_nodes(store)
        target = next((n for n in nodes if n.get("id") == node_id), None)
        if target is None:
            raise GoalError("node_not_found", f"节点不存在：{node_id}", 3)
        changed = False
        if target.get("status") == "pending":
            target["status"] = "active"
            _write_dag(store, nodes)
            changed = True
        return {
            "goal_rev": goal["goal_rev"],
            "node": target,
            "activated": changed,
        }


def mark_node_active(store: LocalStore | VikingStore, project: str, node_id: str) -> dict:
    """兼容别名：将仍为 pending 的节点更新为 active。"""
    return activate_brief_goal_node(store, project, node_id)


def sync_from_brief_record(
    store: LocalStore | VikingStore,
    project: str,
    *,
    brief_id: str,
    status: str,
    summary: str,
    node_id: str | None = None,
    packed_goal_rev: int | None = None,
    facts: list[str] | None = None,
) -> dict:
    """在 brief record 成功后同步目标版本对比、现场事实、节点状态与偏离提醒信号。"""
    clean_facts = [str(f).strip() for f in (facts or []) if str(f).strip()]
    with store.lock("brief-record"):
        goal = _require_goal(store, project)
        current_rev = goal["goal_rev"]
        goal_stale = bool(packed_goal_rev is not None and current_rev != packed_goal_rev)

        ts = _io.now_iso()
        if clean_facts:
            source_tag = node_id or brief_id
            store.append_text(
                MEMORY_FILE,
                "".join(f"- [{ts}] [{source_tag}] {fact}\n" for fact in clean_facts),
            )

        updated_node_status: str | None = None
        node_invalidated = False
        if node_id:
            nodes = _load_dag_nodes(store)
            target = next((n for n in nodes if n.get("id") == node_id), None)
            if target is not None:
                if target.get("status") == "invalidated":
                    # 已被主会话作废的节点不再被迟到的子代理回写覆盖，避免误放行下游依赖
                    node_invalidated = True
                    updated_node_status = "invalidated"
                else:
                    mapped = (
                        "done"
                        if status == "DONE"
                        else "blocked"
                        if status in ("BLOCKED", "FAILED", "NEED_HUMAN")
                        else None
                    )
                    if mapped is not None and target.get("status") != mapped:
                        target["status"] = mapped
                        _write_dag(store, nodes)
                    updated_node_status = target.get("status")

        drift_signal_id: str | None = None
        drift_deduped: bool | None = None
        if status == "BLOCKED" and clean_facts and not node_invalidated:
            dedupe_key = f"brief-blocked-{brief_id}"
            existing = next(
                (s for s in _load_signals(store) if s.get("dedupe_key") == dedupe_key),
                None,
            )
            if existing is not None:
                drift_signal_id = existing.get("signal_id")
                drift_deduped = True
            else:
                drift_signal_id = f"sig-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
                drift_deduped = False
                msg = f"{summary} | 现场事实：{'；'.join(clean_facts)}"
                entry = {
                    "signal_id": drift_signal_id,
                    "level": "drift_check",
                    "source": "subagent",
                    "message": msg,
                    "actor": "subagent",
                    "broken_assumption": None,
                    "dag_patch": None,
                    "dedupe_key": dedupe_key,
                    "brief_id": brief_id,
                    "node_id": node_id,
                    "ts": ts,
                }
                store.append_text(
                    STEERING_FILE,
                    json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n",
                )

    out: dict = {
        "goal_synced": True,
        "project": project,
        "node_id": node_id,
        "packed_goal_rev": packed_goal_rev,
        "current_goal_rev": current_rev,
        "goal_stale": goal_stale,
        "facts_added": len(clean_facts),
        "node_status": updated_node_status,
    }
    if drift_signal_id is not None:
        out["drift_signal_id"] = drift_signal_id
        out["drift_signal_deduped"] = drift_deduped
    return out


@_endpoint
def cli_status(a: argparse.Namespace) -> dict:
    project, store = _open_store(a)
    ctx = load_goal_context(store, project)
    goal = ctx["goal"]
    out = {
        "ok": True, "project": project, "goal_rev": goal["goal_rev"], "stage": goal["stage"],
        "intent": goal["intent"], "redlines": goal.get("redlines", []), "assumptions": goal.get("assumptions", []),
        "rejected_paths": goal.get("rejected_paths", []), "nodes": ctx["nodes"], "ready": ctx["ready"],
        "unconsumed_signals": ctx["unconsumed_signals"], "next_action": ctx["next_action"],
    }
    if a.include_memory:
        out["live_memory"] = store.read_text(MEMORY_FILE) or ""
    return out


@_endpoint
def cli_decide(a: argparse.Namespace) -> dict:
    reason = (a.reason or "").strip()
    if a.dismiss and not reason:
        raise GoalError("invalid_args", "驳回信号时必须填写 --reason", 2)
    cli_patch_raw = _parse_json_arg(a.dag_patch, a.dag_patch_file, "dag-patch")
    cli_patch = (
        _validate_decide_cli_dag_patch(cli_patch_raw) if cli_patch_raw is not None else None
    )
    project, store = _open_store(a)
    with store.lock("decide"):
        goal = _require_goal(store, project)
        sig = next((s for s in _load_signals(store) if s.get("signal_id") == a.signal_id), None)
        if sig is None:
            raise GoalError("signal_not_found", f"信号不存在：{a.signal_id}", 3)
        if a.signal_id in set(goal.get("consumed_signals", [])):
            raise GoalError("already_decided", f"信号已处理：{a.signal_id}")
        if sig.get("level") == "hard_hold" and a.actor != "human":
            raise GoalError("permission_denied", "仅 human 可处理 hard_hold 信号", 2)
        nodes = _load_dag_nodes(store)
        new_rev, ts = goal["goal_rev"] + 1, _io.now_iso()
        goal.update(goal_rev=new_rev, updated_at=ts, updated_by=a.actor)
        if a.dismiss:
            _record_decision(goal, a.signal_id, "dismiss", reason, a.actor, new_rev, ts)
            _write_goal(store, goal)
            return {"ok": True, "project": project, "signal_id": a.signal_id, "decision": "dismiss", "goal_rev": new_rev, "ready": compute_ready(nodes)}
        patch = cli_patch if cli_patch is not None else _validate_dag_patch(sig.get("dag_patch") or {})
        updated_nodes = copy.deepcopy(nodes)
        invalidate_ids, broken, invalidated = set(patch.get("invalidate") or []), sig.get("broken_assumption"), []
        for n in updated_nodes:
            if n.get("status") not in {"done", "invalidated"} and (n["id"] in invalidate_ids or (broken and broken in n.get("assumes", []))):
                n["status"] = "invalidated"
                invalidated.append(n["id"])
        by_id = {n["id"]: n for n in updated_nodes}
        node_updates = list(patch.get("update_nodes") or []) + list(patch.get("nodes") or [])
        for upd in node_updates:
            if not isinstance(upd, dict) or not upd.get("id"):
                raise GoalError("invalid_dag_patch", "nodes/update_nodes 每项必须包含 id", 2)
            if upd["id"] not in by_id:
                raise GoalError("node_not_found", f"节点不存在：{upd['id']}", 3)
            for key in ("kind", "title", "depends_on", "assumes", "status", "note"):
                if key in upd:
                    by_id[upd["id"]][key] = upd[key]
        if patch.get("add_nodes"):
            updated_nodes = _upsert_by_id(updated_nodes, [_normalize_node(item) for item in patch["add_nodes"]])
        updated_nodes = _validate_dag(updated_nodes)
        if invalidated or patch.get("rejected_path"):
            goal.setdefault("rejected_paths", []).append({
                "path": patch.get("rejected_path") or ",".join(invalidated),
                "reason": reason or sig.get("message", ""), "signal_id": a.signal_id, "at_rev": new_rev, "ts": ts,
            })
        _record_decision(goal, a.signal_id, "accept", reason, a.actor, new_rev, ts)
        _write_dag(store, updated_nodes)
        _write_goal(store, goal)
        return {"ok": True, "project": project, "signal_id": a.signal_id, "decision": "accept", "goal_rev": new_rev, "invalidated": invalidated, "ready": compute_ready(updated_nodes)}
