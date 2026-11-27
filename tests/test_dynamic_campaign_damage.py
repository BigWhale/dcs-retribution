"""A dynamic campaign's restored mission gets its damage back.

DCS cannot spawn a unit damaged, so a restore keeps, for each ground unit and
static it places where the tick saw it, the restored unit's name and the life
the tick had for it (`game.live.damage`). Once the restored mission is
followed, the list goes to the companion (`POST /v1/damage`;
`test_dynamic_campaign_live_gui.py`). The list is in memory only.

A ground unit is kept when the tick has it below 0.98 of its initial life; a
static whenever the tick gives its life (statics have no initial life there);
either only above life 1. Ships, aircraft and helicopters never; nor an
entry the companion would refuse (a life above 1,000,000, a name over 128
bytes), which would cost its whole chunk.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from dcs.mission import Mission

from game.companionlink.damage import DamageEntry
from game.companionlink.eventlog import LogEntry, LogPos, LogRef
from game.companionlink.livelosses import apply_entries
from game.companionlink.restore import write_restore
from game.game import Game
from tests.test_dynamic_campaign_restore import (  # noqa: F401
    copy,
    miz_objects,
    read_miz,
    restored_units,
    sea,
    sea_miz,
    tick_of,
)


def test_restore_keeps_the_damage(
    sea: Game, sea_miz: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = copy(sea)
    name_map = own.live.name_map
    groups, statics = miz_objects(sea_miz)
    ground = [
        u
        for g in groups
        if g["cat"] == 2
        for u in g["units"]
        if u["name"] in name_map.theater_objects
    ]
    ship = next(
        u
        for g in groups
        if g["cat"] == 3
        for u in g["units"]
        if u["name"] in name_map.theater_objects
    )
    buildings = [s for s in statics if s["name"] in name_map.theater_objects]
    damaged, nearly_full, long_named = ground[0], ground[1], ground[2]
    static, dead, huge = buildings[0], buildings[-1], buildings[1]
    # Its restored name is over 128 bytes.
    name_map.theater_objects[long_named["name"]].theater_unit.name = "x" * 130
    apply_entries(
        own,
        [
            LogEntry(
                1,
                "dead",
                "b1",
                1,
                unit=LogRef(dead["name"], dead["type"], dead["side"], "static"),
                pos=LogPos(dead["x"], dead["y"], 0.0),
            )
        ],
    )
    assert not name_map.theater_objects[dead["name"]].theater_unit.alive
    tick_of(
        own,
        sea_miz,
        life={
            damaged["name"]: {"life": 2.0, "life0": 4.0},
            nearly_full["name"]: {"life": 3.96, "life0": 4.0},
            long_named["name"]: {"life": 2.0, "life0": 4.0},
            ship["name"]: {"life": 1000.0, "life0": 2000.0},
            static["name"]: {"life": 400.0},
            dead["name"]: {"life": 300.0},
            huge["name"]: {"life": 2_000_000.0},
        },
    )
    earlier = [DamageEntry("Earlier 1-1", 3.0)]
    own.live.damage = list(earlier)

    # A failed write leaves the earlier list.
    def disk_full(mission: Mission, filename: Any = None) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(Mission, "save", disk_full)
        with pytest.raises(OSError, match="disk full"):
            write_restore(own, tmp_path / "failed.miz")
    assert own.live.damage == earlier

    result = write_restore(own, tmp_path / "retribution_dynamic.miz")

    units = restored_units(read_miz(result.path))
    assert sorted(own.live.damage, key=lambda e: e.name) == sorted(
        [DamageEntry(damaged["name"], 2.0), DamageEntry(static["name"], 400.0)],
        key=lambda e: e.name,
    )
    assert all(e.name in units for e in own.live.damage), "the restored names"
    assert result.damaged == 2

    # Memory only: a save (a pickle round trip) does not carry it.
    assert copy(own).live.damage == []

    # Begin's new marker clears it.
    own.live.new_marker()
    assert own.live.damage == []
