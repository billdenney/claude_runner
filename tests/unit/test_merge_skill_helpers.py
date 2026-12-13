"""The helper that starts the merge skill's scripts in tests."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_a_script_started_from_a_background_job_still_gets_sigint(tmp_path: Path) -> None:
    """A suite launched with ``cmd &`` has SIGINT ignored, and every child would inherit that: a
    script that traps INT would never see it. The helper that starts the scripts resets it."""
    tests_dir = Path(__file__).resolve().parent.parent
    out = tmp_path / "mask.txt"
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "import signal\n"
        "from unit._merge_skill_repo import run\n"
        "ignored_here = signal.getsignal(signal.SIGINT) == signal.SIG_IGN\n"
        "mask = run('bash', '-c', 'grep SigIgn /proc/self/status').stdout.split()[-1]\n"
        "print(ignored_here, mask)\n"
    )
    job = f'"{sys.executable}" -c "$CODE" "{tests_dir}" > "{out}" & wait'
    proc = subprocess.run(
        ["bash", "-c", job],
        env={**os.environ, "CODE": code},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    ignored_here, mask = out.read_text().split()
    assert ignored_here == "True", "the background job did not start with SIGINT ignored"
    assert int(mask, 16) & 0x2 == 0, f"the script inherited SIGINT ignored (SigIgn {mask})"
