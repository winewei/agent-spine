"""Zero-intrusion multi-host thread progress scanner (Stage-0 watermark)."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import _io

DEFAULT_STALL_SEC = 900
CONTEXT_BLOAT_ITEMS = 1500


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _thread_fingerprint(thread: dict) -> str:
    payload = json.dumps(
        {
            "id": thread.get("id"),
            "updated_at": thread.get("updated_at"),
            "status": thread.get("status"),
            "last_message_at": thread.get("last_message_at"),
            "ci_state": thread.get("ci_state"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"无法读取 {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("snapshot 顶层必须是对象")
    return data


def scan_snapshot(
    snap: dict,
    *,
    watermark: dict | None,
    prior_alerts: list[dict] | None,
) -> tuple[list[dict], dict, list[dict]]:
    """返回 (alerts, new_watermark, board_rows)。"""
    now = datetime.now(timezone.utc)
    threads = snap.get("threads") or []
    if not isinstance(threads, list):
        threads = []
    isolated_hosts = set(snap.get("isolated_hosts") or [])
    prior_keys = {
        (a.get("thread_id"), a.get("kind"))
        for a in (prior_alerts or [])
        if isinstance(a, dict)
    }

    wm_threads: dict[str, str] = {}
    if watermark:
        wm_threads = dict(watermark.get("threads") or {})

    alerts: list[dict] = []
    rows: list[dict] = []

    for th in threads:
        if not isinstance(th, dict):
            continue
        tid = str(th.get("id") or "")
        if not tid:
            continue
        host = str(th.get("host") or snap.get("host") or "?")
        fp = _thread_fingerprint(th)
        prev_fp = wm_threads.get(tid)
        fingerprint_unchanged = prev_fp == fp

        team = str(th.get("team") or "")
        if team == "isolated" or host in isolated_hosts:
            wm_threads[tid] = fp
            continue

        status = str(th.get("status") or "")
        updated = _parse_ts(str(th.get("updated_at") or ""))
        age_sec = int((now - updated).total_seconds()) if updated else None

        def _emit(kind: str, detail: str) -> None:
            key = (tid, kind)
            if key in prior_keys:
                return
            alerts.append(
                {"thread_id": tid, "host": host, "kind": kind, "detail": detail, "ts": _io.now_utc_iso()}
            )

        if fingerprint_unchanged:
            if age_sec is not None and age_sec > DEFAULT_STALL_SEC and status in ("working", "running"):
                _emit("stall", f"no update {age_sec}s")
            continue

        if th.get("host_online") is False:
            _emit("offline_host", f"host {host} offline")
        if th.get("ci_failed"):
            _emit("ci_failure", str(th.get("ci_failed")))
        if age_sec is not None and age_sec > DEFAULT_STALL_SEC and status not in ("done", "closed", "finished"):
            _emit("stall", f"no update {age_sec}s")
        if th.get("tool_loop"):
            _emit("tool_loop", str(th.get("tool_loop")))
        items = th.get("context_items")
        if isinstance(items, int) and items > CONTEXT_BLOAT_ITEMS:
            _emit("context_bloat", f"context_items={items}")
        if th.get("redline_violation"):
            _emit("unauthorized_redline", str(th.get("redline_violation")))

        rows.append(
            {
                "thread_id": tid,
                "host": host,
                "status": status,
                "summary": str(th.get("summary") or "")[:120],
                "age_sec": age_sec,
            }
        )
        wm_threads[tid] = fp

    new_wm = {"threads": wm_threads, "generated_at": _io.now_utc_iso()}
    return alerts, new_wm, rows


def render_board(rows: list[dict], alerts: list[dict], *, hosts: list[str] | None = None) -> str:
    lines = ["# npc patrol board", ""]
    if hosts:
        lines.append(f"Hosts: {', '.join(hosts)}")
        lines.append("")
    if alerts:
        lines.append("## Alerts")
        for a in alerts:
            lines.append(f"- **{a['kind']}** `{a['thread_id']}` @ {a['host']}: {a['detail']}")
        lines.append("")
    lines.append("## Threads")
    if not rows:
        lines.append("- (no changes since watermark)")
    else:
        lines.append("| thread | host | status | age(s) | summary |")
        lines.append("|---|---|---|---:|---|")
        for r in rows:
            lines.append(
                f"| `{r['thread_id'][:12]}…` | {r['host']} | {r['status']} | "
                f"{r.get('age_sec', '')} | {r.get('summary', '')} |"
            )
    lines.append("")
    return "\n".join(lines)


def cli_scan(args: argparse.Namespace) -> None:
    snap_path = Path(args.input).expanduser()
    snap = _load_json(snap_path)
    wm: dict | None = None
    prior: list[dict] | None = None
    if args.watermark_file:
        wp = Path(args.watermark_file).expanduser()
        if wp.is_file():
            try:
                wm = json.loads(wp.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                wm = None
            prior = wm.get("prior_alerts") if isinstance(wm, dict) else None
    alerts, new_wm, rows = scan_snapshot(snap, watermark=wm, prior_alerts=prior)
    if args.watermark_file:
        out_wm = dict(new_wm)
        out_wm["prior_alerts"] = (prior or []) + alerts
        Path(args.watermark_file).expanduser().write_text(
            json.dumps(out_wm, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.out_board:
        board = render_board(rows, alerts, hosts=snap.get("hosts") if isinstance(snap.get("hosts"), list) else None)
        Path(args.out_board).expanduser().write_text(board, encoding="utf-8")
    payload: dict[str, Any] = {"ok": True, "alert_count": len(alerts), "alerts": alerts, "threads": rows}
    if args.json:
        _io.emit(payload)
    else:
        sys.stdout.write(render_board(rows, alerts))
        sys.stdout.flush()