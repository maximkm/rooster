import json
import os
import time
from dataclasses import replace

import pytest

from rooster.backend import worker_up
from rooster.settings import Settings


@pytest.mark.parametrize(
    "source,timestamp,pid",
    [
        ("old/source.py", None, os.getpid()),
        ("new/source.py", float("inf"), os.getpid()),
        ("new/source.py", time.time() + 86400, os.getpid()),
        ("new/source.py", None, 99999999),
    ],
)
def test_worker_health_rejects_stale_release_invalid_time_or_dead_pid(
    tmp_path, source, timestamp, pid
):
    new = tmp_path / "new"
    new.mkdir()
    (tmp_path / "current").symlink_to(new)
    heartbeat = tmp_path / "heartbeat.json"
    heartbeat.write_text(
        json.dumps(
            {
                "timestamp": time.time() if timestamp is None else timestamp,
                "pid": pid,
                "runtime_source": str(tmp_path / source),
            }
        )
    )
    settings = replace(
        Settings.from_env(), data_dir=tmp_path, worker_heartbeat=heartbeat
    )
    assert worker_up(settings) is False
