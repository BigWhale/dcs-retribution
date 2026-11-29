"""A dynamic campaign's map follows its ground groups and ships.

Each kept snapshot of the campaign's own mission (the tick) tells where every
group's lead is: its first unit in Retribution's order that the tick still
has. A group whose lead is 200 m or more from its planned spot has moved by
that much; its marker, and a naval control point's with its carrier group, is
drawn at the planned spot plus the movement. The model never moves. The
groups whose movement changed go out with the live units of that snapshot.

The games are generated headless from a campaign shipped with Retribution,
created as the new game wizard does: the flag first, then `begin_turn_0`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from dcs.mapping import Point

from game.companionlink.follow import follow_snapshot, marker_movement, movements
from game.companionlink.liveunitmap import LiveUnitMap
from game.game import Game
from game.server.controlpoints.models import ControlPointJs
from game.server.tgos.models import TgoJs
from game.theater import NavalControlPoint, TheaterGroundObject
from tests.conftest import generate_starting_mission, new_game
from tests.test_dynamic_campaign_restore import (
    SEA,
    copy,
    frigates,
    miz_units,
    tick_of,
)


@pytest.fixture(scope="module")
def sea_miz(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Where the sea campaign's Begin Campaign mission is written."""
    return tmp_path_factory.mktemp("sea") / "start.miz"


@pytest.fixture(scope="module")
def sea(saved_games: Path, sea_miz: Path) -> Game:
    """Begin Campaign's game of the sea campaign, its mission running, blue
    played by a faction with an LHA and no carrier (pydcs cannot read a
    carrier's ACLS back): blue frigates and an LHA group."""
    game = new_game(
        dynamic=True,
        squadrons_start_full=True,
        campaign_file=SEA,
        player_faction="Australia 2009",
    )
    game.pass_turn(no_action=True)
    game.live.new_marker()
    sim = generate_starting_mission(game, sea_miz.parent)
    assert sim.unit_map is not None
    game.live.written(LiveUnitMap.from_generation(sim.unit_map, game))
    tick_of(game, sea_miz)
    return game


def moved_by(
    game: Game, miz: Path, tgo: TheaterGroundObject, dx: float, dy: float
) -> dict[str, tuple[float, float, float]]:
    """`tick_of`'s `moved` for every unit of `tgo`, moved by (dx, dy) from
    where the mission put it, its heading kept."""
    start = miz_units(miz)
    return {
        name: (start[name]["x"] + dx, start[name]["y"] + dy, start[name]["hdg"])
        for name in (u.unit_name for u in tgo.units)
    }


def test_moved_groups_and_the_carrier_are_drawn_where_they_sailed(
    sea: Game, sea_miz: Path
) -> None:
    own = copy(sea)
    ships = frigates(own)
    lha = next(
        cp
        for cp in own.theater.controlpoints
        if isinstance(cp, NavalControlPoint) and cp.captured.is_blue
    )
    before = movements(own)  # Begin's tick: nothing moved
    tick_of(
        own,
        sea_miz,
        moved=moved_by(own, sea_miz, ships, 3000.0, -4000.0)
        | moved_by(own, sea_miz, lha.find_main_tgo(), 0.0, 5000.0),
    )

    events = follow_snapshot(own, before, None)

    assert ships in events.updated_tgos and lha in events.updated_control_points
    moves = movements(own)
    drawn: Any = TgoJs.for_tgo(ships, marker_movement(ships, moves)).position
    at = Point(
        ships.position.x + 3000.0, ships.position.y - 4000.0, ships.position._terrain
    ).latlng()
    assert (drawn.lat, drawn.lng) == pytest.approx((at.lat, at.lng))
    drawn = ControlPointJs.for_control_point(lha, marker_movement(lha, moves)).position
    at = Point(lha.position.x, lha.position.y + 5000.0, lha.position._terrain).latlng()
    assert (drawn.lat, drawn.lng) == pytest.approx((at.lat, at.lng))
