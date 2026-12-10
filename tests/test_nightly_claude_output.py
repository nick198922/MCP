"""The launcher waits for claude only, not for whatever claude left behind holding its stdout (10.12: killed by the
alarm at 00:16, the `| tee` pipeline ended at 03:35)."""

import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NIGHTLY = (ROOT / "scripts" / "nightly_agents.sh").read_text(encoding="utf-8")


def _launch_block() -> str:
    lines = NIGHTLY.splitlines()
    start = lines.index('U0="$(usage_now)"') + 1
    end = lines.index('cat "$SUMMARY"')
    return "\n".join(lines[start : end + 1])


def test_leftover_child_does_not_hold_the_launcher(tmp_path):
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/bash\nsleep 30 &\necho done-line\nexit 7\n")
    fake.chmod(0o755)
    script = (
        "set -euo pipefail\nKEEP_AWAKE=() ALLOWED=(a) DENIED=(b) PROMPT=p CACHE_DIR=.\n"
        f"SUMMARY=summary.md CLAUDE_BIN={fake}\n: >$SUMMARY\n{_launch_block()}\necho rc=$rc\n"
    )
    t0 = time.monotonic()
    # stdout goes to a file, as in the launcher (its log), so only the launcher's own wait is measured
    with (tmp_path / "log").open("w") as log:
        subprocess.run(["bash", "-c", script], cwd=tmp_path, stdout=log, check=True, timeout=60)
    assert time.monotonic() - t0 < 20
    assert (tmp_path / "log").read_text() == "done-line\nrc=7\n"
