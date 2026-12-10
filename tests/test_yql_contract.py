from __future__ import annotations

import pytest

from rooster.yql_contract import (
    YqlState,
    classify_yql_state,
    validate_yql_proxy,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("pending", YqlState.PENDING),
        ("RUNNING", YqlState.PENDING),
        ("completed", YqlState.SUCCEEDED),
        ("failed", YqlState.FAILED),
        ("aborted", YqlState.CANCELLED),
        ("future-state", YqlState.UNKNOWN),
    ],
)
def test_classify_yql_state(raw: str, expected: YqlState) -> None:
    assert classify_yql_state(raw) is expected


def test_proxy_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOSTER_YQL_ALLOWED_PROXY_SUFFIXES", ".yt.example.com")
    assert validate_yql_proxy("cluster.yt.example.com") == "cluster.yt.example.com"
    assert (
        validate_yql_proxy("custom.internal", ["custom.internal"]) == "custom.internal"
    )
    with pytest.raises(ValueError, match="untrusted"):
        validate_yql_proxy("attacker.example")
