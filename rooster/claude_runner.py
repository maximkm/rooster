"""Detached runner that resumes one Claude Code session headlessly.

It exists only to enter the original workspace before exec: Claude Code tools
run in the process cwd, so resuming from the worker's private runtime directory
would act on the wrong tree.
"""

from __future__ import annotations

import json
import os
import sys

from .ids import validate_claude_session_id


def _fail(detail: str) -> None:
    print(json.dumps({"type": "runner_error", "detail": detail}), flush=True)
    raise SystemExit(1)


def main() -> None:
    try:
        request = json.load(sys.stdin)
    except json.JSONDecodeError:
        _fail("runner stdin must be one JSON object")
    if not isinstance(request, dict) or request.get("schema_version") != 1:
        _fail("runner request schema_version must be 1")
    values = {}
    for key in ("claude_bin", "session_id", "workspace_cwd", "prompt"):
        item = request.get(key)
        if not isinstance(item, str) or not item:
            _fail(f"runner request {key} must be a non-empty string")
        values[key] = item
    try:
        session_id = validate_claude_session_id(values["session_id"])
    except ValueError as exc:
        _fail(str(exc))
    if not os.path.isabs(values["workspace_cwd"]):
        _fail("workspace_cwd must be absolute")
    try:
        os.chdir(values["workspace_cwd"])
    except OSError as exc:
        _fail(f"cannot enter workspace: {exc}")
    # No permission or model overrides: the resumed session keeps its own
    # settings, and approval prompts are denied because -p has no operator.
    command = [
        values["claude_bin"],
        "-p",
        "--resume",
        session_id,
        "--output-format",
        "stream-json",
        "--verbose",
        "--",
        values["prompt"],
    ]
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        _fail(f"cannot exec claude: {exc}")


if __name__ == "__main__":
    main()
