"""npc slim compressor tests."""

from __future__ import annotations

from npc.slim import compress, detect_mode, slim_log


def test_detect_log_mode():
    lines = ["2026-01-01 10:00:00 INFO boot", "2026-01-01 10:00:01 ERROR boom"]
    assert detect_mode(lines) == "log"


def test_detect_diff_mode():
    text = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n"
    assert detect_mode(text.splitlines()) == "diff"


def test_compress_header_and_shrink():
    lines = []
    for i in range(50):
        lines.append(f"2026-01-01 10:00:{i:02d} INFO worker idle {i}")
    lines.append("2026-01-01 10:01:00 ERROR Traceback (most recent call last):")
    lines.append('  File "x.py", line 1, in <module>')
    text = "\n".join(lines) + "\n"
    out = compress(text, lines, mode="log", max_lines=120)
    assert out.startswith("[npc slim:")
    assert "ERROR" in out
    assert out.count("INFO worker idle") < 50


def test_slim_merges_trino_timestamp_stack_lines():
    lines = [
        "08:11:40Z ERROR java.lang.RuntimeException: fail",
        "08:11:41Z ERROR \tat io.trino.server.PluginManager.load(PluginManager.java:100)",
        "08:11:42Z ERROR \tat io.trino.server.Server.main(Server.java:200)",
        "08:11:43Z ERROR \tat sun.reflect.NativeMethodAccessorImpl.invoke0(Native Method)",
    ]
    out = slim_log(lines, 120)
    joined = "\n".join(out)
    assert joined.count("--- ERROR block") == 1
    assert "x1" in joined
    assert "io.trino.server.PluginManager" in joined


def test_slim_warn_uses_last_raw_with_numeric_values():
    lines = [
        "2026-01-01 10:00:00 WARN memory used 398.4 / 400.0 GiB",
        "2026-01-01 10:00:01 WARN memory used 399.0 / 400.0 GiB",
    ]
    out = slim_log(lines, 120)
    joined = "\n".join(out)
    assert "WARN x2" in joined
    assert "398.4" in joined or "399.0" in joined
    assert "<N> / <N> GiB" not in joined


def test_slim_info_counter_dedup_top10():
    lines = []
    for _ in range(5):
        lines.append("2026-01-01 10:00:00 INFO scd2_concurrency=11")
    for _ in range(3):
        lines.append("2026-01-01 10:00:01 INFO other=ok")
    out = slim_log(lines, 120)
    joined = "\n".join(out)
    assert "INFO x5" in joined
    assert "scd2_concurrency=11" in joined
    assert joined.count("INFO x") <= 10