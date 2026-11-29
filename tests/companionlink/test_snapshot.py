"""A snapshot envelope as DCS Companion serves it, parsed."""

from __future__ import annotations

import json
from typing import Any

from game.companionlink.snapshot import parse_snapshot


def envelope(**extra: Any) -> str:
    return json.dumps(
        {
            "minute": 40,
            "boot": "b1",
            "session": 1,
            "modelTime": 2400.0,
            "takenAt": "2026-11-29T20:50:00Z",
            "state": {"groups": [], "statics": [], "airbases": []},
        }
        | extra
    )


def test_read_since_from_the_envelope() -> None:
    snapshot = parse_snapshot(envelope(readSince=2341.0))

    assert snapshot.model_time == 2400.0
    assert snapshot.read_since == 2341.0


def test_read_since_is_model_time_when_absent() -> None:
    snapshot = parse_snapshot(envelope())

    assert snapshot.read_since == 2400.0
