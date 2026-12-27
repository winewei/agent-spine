"""npc slim compressor tests."""

from __future__ import annotations

from npc.slim import compress, detect_mode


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
    lines.append("  File \"x.py\", line 1, in <module>")
    text = "\n".join(lines) + "\n"
    out = compress(text, lines, mode="log", max_lines=120)
    assert out.startswith("[npc slim:")
    assert "ERROR" in out
    assert out.count("INFO worker idle") < 50