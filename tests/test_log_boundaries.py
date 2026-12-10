import json
import subprocess
import sys
from pathlib import Path

ADAPTER = Path(__file__).resolve().parents[1] / "templates/log_regex.py"


def observe(root, cursor=None):
    result = subprocess.run(
        [sys.executable, str(ADAPTER)],
        input=json.dumps(
            {
                "protocol": "codex-monitor/v1",
                "phase": "observe",
                "workspace_cwd": str(root),
                "config": {"file": "run.log", "success_patterns": ["COMPLETE"]},
                "cursor": cursor or {},
            }
        ),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_log_match_split_between_observations(tmp_path):
    file = tmp_path / "run.log"
    file.write_text("COMP")
    first = observe(tmp_path)
    with file.open("a") as stream:
        stream.write("LETE")
    assert observe(tmp_path, first["cursor"])["status"] == "terminal"


def test_log_match_split_at_read_limit(tmp_path):
    (tmp_path / "run.log").write_text("x" * (1024 * 1024 - 4) + "COMPLETE")
    first = observe(tmp_path)
    assert first["status"] == "pending"
    assert observe(tmp_path, first["cursor"])["status"] == "terminal"


def test_larger_rotated_log_resets_cursor(tmp_path):
    file = tmp_path / "run.log"
    file.write_text("x" * 3000)
    first = observe(tmp_path)
    file.rename(tmp_path / "previous.log")
    file.write_text("COMPLETE" + "y" * 4000)
    assert observe(tmp_path, first["cursor"])["status"] == "terminal"
