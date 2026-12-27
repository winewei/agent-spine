"""Deterministic log/diff/table compressor (stdlib, no LLM)."""

from __future__ import annotations

import argparse
import csv
import io
import re
import sys
from pathlib import Path

_LOG_TS = re.compile(
    r"^\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}|^\d{2}:\d{2}:\d{2}"
)
_LOG_LEVEL = re.compile(r"\b(INFO|WARN|WARNING|ERROR|FATAL|DEBUG|TRACE)\b")
_DIFF_GIT = re.compile(r"^diff --git ")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.I)
_NUM = re.compile(r"\b\d+(?:\.\d+)?\b")
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def _read_input(path: str | None) -> tuple[str, list[str]]:
    if not path or path == "-":
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            text = buf.read().decode("utf-8", errors="replace")
        else:
            text = sys.stdin.read().encode("utf-8", errors="replace").decode("utf-8", errors="replace")
    else:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    return text, lines


def _norm_template(line: str) -> str:
    s = _LOG_TS.sub("<TS>", line)
    s = _HEX.sub("<HEX>", s)
    s = _IP.sub("<IP>", s)
    s = _NUM.sub("<N>", s)
    return s


def detect_mode(lines: list[str]) -> str:
    head = lines[:200]
    diff_hits = sum(1 for ln in head if _DIFF_GIT.match(ln) or ln.startswith("--- a/"))
    if diff_hits >= 2:
        return "diff"
    log_hits = sum(
        1
        for ln in head
        if _LOG_TS.match(ln) or _LOG_LEVEL.search(ln) or "Traceback" in ln or "Exception" in ln
    )
    if log_hits >= max(3, len(head) // 20):
        return "log"
    if head:
        for sep in (",", "\t"):
            parts = [p for p in head[0].split(sep) if p]
            if len(parts) >= 2 and all(sep in ln or len(ln.split(sep)) >= 2 for ln in head[1:6] if ln.strip()):
                return "table"
    return "log"


def _line_ts(line: str) -> str:
    ts_m = _LOG_TS.search(line) or re.search(r"\d{2}:\d{2}:\d{2}Z?", line)
    return ts_m.group(0) if ts_m else ""


def _is_stack_continuation(line: str) -> bool:
    if line.startswith(" ") or line.startswith("\t"):
        return True
    if "Caused by" in line:
        return True
    if "\tat " in line:
        return True
    if re.search(r"\bERROR\s+at\s+", line):
        return True
    return False


def slim_log(lines: list[str], max_lines: int) -> list[str]:
    errors: list[tuple[str, list[str], int, str, str]] = []
    warn_meta: dict[str, dict[str, object]] = {}
    info_meta: dict[str, dict[str, object]] = {}
    i = 0
    while i < len(lines):
        ln = lines[i]
        if any(k in ln for k in ("Traceback", "Caused by:", "ERROR", "FATAL")) or re.search(
            r"\bERROR\b|\bFATAL\b", ln
        ):
            block = [ln]
            j = i + 1
            while j < len(lines) and _is_stack_continuation(lines[j]):
                block.append(lines[j])
                j += 1
            tmpl = _norm_template(block[0])
            first_ts = _line_ts(ln)
            last_ts = _line_ts(block[-1]) or first_ts
            errors.append((tmpl, block, 1, first_ts, last_ts))
            i = j
            continue
        lvl = _LOG_LEVEL.search(ln)
        if lvl and lvl.group(1) in ("WARN", "WARNING"):
            key = _norm_template(ln)
            ts = _line_ts(ln)
            rec = warn_meta.get(key)
            if rec is None:
                warn_meta[key] = {"cnt": 1, "first_ts": ts, "last_ts": ts, "last_raw": ln}
            else:
                rec["cnt"] = int(rec["cnt"]) + 1
                rec["last_ts"] = ts or rec["last_ts"]
                rec["last_raw"] = ln
        elif lvl and lvl.group(1) == "INFO":
            key = _norm_template(ln)
            rec = info_meta.get(key)
            if rec is None:
                info_meta[key] = {"cnt": 1, "last_raw": ln}
            else:
                rec["cnt"] = int(rec["cnt"]) + 1
                rec["last_raw"] = ln
        i += 1

    err_merged: dict[str, tuple[list[str], int, str, str]] = {}
    for tmpl, block, _c, fts, lts in errors:
        if tmpl in err_merged:
            prev = err_merged[tmpl]
            err_merged[tmpl] = (prev[0], prev[1] + 1, prev[2], lts)
        else:
            err_merged[tmpl] = (block, 1, fts, lts)

    out: list[str] = []
    for _tmpl, (block, cnt, fts, lts) in err_merged.items():
        out.append(f"--- ERROR block (x{cnt}, first={fts}, last={lts}) ---")
        out.extend(block[: min(len(block), 40)])
        out.append("")

    warn_sorted = sorted(warn_meta.items(), key=lambda kv: int(kv[1]["cnt"]), reverse=True)
    for _key, rec in warn_sorted[:30]:
        cnt = int(rec["cnt"])
        fts = rec["first_ts"]
        lts = rec["last_ts"]
        raw = str(rec["last_raw"])
        out.append(f"WARN x{cnt} (first={fts}, last={lts}): {raw[:240]}")

    if info_meta:
        out.append("--- INFO timeline (deduped) ---")
        info_sorted = sorted(info_meta.items(), key=lambda kv: int(kv[1]["cnt"]), reverse=True)
        for _key, rec in info_sorted[:10]:
            cnt = int(rec["cnt"])
            raw = str(rec["last_raw"])
            out.append(f"INFO x{cnt}: {raw[:200]}")

    return out[:max_lines]


def slim_diff(lines: list[str], max_lines: int) -> list[str]:
    out: list[str] = []
    file_stats: list[str] = []
    i = 0
    while i < len(lines):
        if _DIFF_GIT.match(lines[i]):
            header = lines[i]
            plus = minus = 0
            i += 1
            hunk_heads: list[str] = []
            while i < len(lines) and not _DIFF_GIT.match(lines[i]):
                if lines[i].startswith("@@"):
                    hunk_heads.append(lines[i])
                if lines[i].startswith("+") and not lines[i].startswith("+++"):
                    plus += 1
                elif lines[i].startswith("-") and not lines[i].startswith("---"):
                    minus += 1
                i += 1
            file_stats.append(f"{header}  (+{plus}/-{minus})")
            out.append(header)
            out.append(f"  lines: +{plus} -{minus}")
            for hh in hunk_heads[:12]:
                out.append(hh)
            out.append("")
            continue
        i += 1
    if file_stats and len(out) < 4:
        out = file_stats + out
    return out[:max_lines] if out else lines[:max_lines]


def _parse_float(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


def slim_table(lines: list[str], max_lines: int) -> list[str]:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return []
    sep = "\t" if non_empty[0].count("\t") >= non_empty[0].count(",") else ","
    reader = csv.reader(io.StringIO("\n".join(non_empty)), delimiter=sep)
    rows = list(reader)
    if not rows:
        return non_empty[:max_lines]
    header = rows[0]
    ncol = len(header)
    data = rows[1:]
    out = [sep.join(header), f"[npc slim table] rows={len(data)} cols={ncol}"]
    for idx, col in enumerate(header):
        nums = [_parse_float(r[idx]) for r in data if idx < len(r)]
        nums = [n for n in nums if n is not None]
        if nums:
            out.append(f"  {col}: min={min(nums)} max={max(nums)} sum={sum(nums):.4g}")
    for r in data[:5]:
        out.append(sep.join(r))
    if len(data) > 10:
        out.append("...")
    for r in data[-5:]:
        out.append(sep.join(r))
    return out[:max_lines]


def compress(
    text: str,
    lines: list[str],
    *,
    mode: str = "auto",
    max_lines: int = 120,
) -> str:
    use_mode = detect_mode(lines) if mode == "auto" else mode
    if use_mode == "diff":
        body = slim_diff(lines, max_lines)
    elif use_mode == "table":
        body = slim_table(lines, max_lines)
    else:
        body = slim_log(lines, max_lines)
    hdr = (
        f"[npc slim: {len(lines)} lines / {len(text.encode('utf-8'))} bytes -> "
        f"{len(body)} lines, mode={use_mode}]"
    )
    return hdr + "\n" + "\n".join(body) + "\n"


def cli_main(args: argparse.Namespace) -> None:
    text, lines = _read_input(args.file)
    out = compress(text, lines, mode=args.mode, max_lines=args.max_lines)
    sys.stdout.write(out)
    sys.stdout.flush()