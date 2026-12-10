import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "child,input_size",
    [
        ("import time; time.sleep(3)", 1024 * 1024),
        ("import os,time; os.close(1); os.close(2); time.sleep(3)", 0),
    ],
)
def test_timeout_covers_stdin_backpressure_and_process_exit(child, input_size):
    # Outer watchdog keeps a regression from hanging the test runner.
    script = (
        "import sys,time\nfrom rooster.process import run_capped_process\n"
        f'r=run_capped_process([sys.executable,"-c",{child!r}], '
        f'input_bytes=b"x"*{input_size},timeout_sec=0.1)\n'
        "assert r.timed_out\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, timeout=2
    )
    assert result.returncode == 0, result.stderr.decode()
