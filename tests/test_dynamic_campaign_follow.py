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

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dcs.mapping import Point

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.flightwaypointtype import FlightWaypointType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.follow import (
    follow_flights,
    follow_snapshot,
    marker_movement,
    movements,
)
from game.companionlink.liveunitmap import LiveUnitMap
from game.game import Game
from game.server.controlpoints.models import ControlPointJs
from game.server.tgos.models import TgoJs
from game.theater import NavalControlPoint, TheaterGroundObject
from game.theater.theatergroundobject import ShipGroundObject
from tests.conftest import generate_starting_mission, new_game, save_and_load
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

    assert (
        ships in events.updated_tgos
        and lha in events.updated_control_points
        and lha.find_main_tgo() not in events.updated_tgos
    )
    moves = movements(own)
    drawn: Any = TgoJs.for_tgo(ships, marker_movement(ships, moves)).position
    at = Point(
        ships.position.x + 3000.0, ships.position.y - 4000.0, ships.position._terrain
    ).latlng()
    assert (drawn.lat, drawn.lng) == pytest.approx((at.lat, at.lng))
    drawn = ControlPointJs.for_control_point(lha, marker_movement(lha, moves)).position
    at = Point(lha.position.x, lha.position.y + 5000.0, lha.position._terrain).latlng()
    assert (drawn.lat, drawn.lng) == pytest.approx((at.lat, at.lng))


# Strikes that follow.

TARGET_TYPES = {
    FlightWaypointType.TARGET_POINT,
    FlightWaypointType.TARGET_GROUP_LOC,
    FlightWaypointType.TARGET_SHIP,
}


def strike_target(game: Game) -> ShipGroundObject:
    """A ship group the other side's squadrons can strike: red ships for
    blue, else the blue frigates for red."""
    for side, enemy in ((game.blue, game.red), (game.red, game.blue)):
        if not any(
            s.capable_of(FlightType.ANTISHIP) and s.untasked_aircraft >= 2
            for s in side.air_wing.iter_squadrons()
        ):
            continue
        ships = [
            tgo
            for tgo in game.theater.ground_objects
            if isinstance(tgo, ShipGroundObject) and tgo.coalition is enemy
        ]
        if ships:
            return ships[0]
    raise AssertionError("no side can strike the other's ships")


def plan_strike(game: Game, target: ShipGroundObject) -> tuple[Flight, Flight]:
    """An anti-ship flight and its escort against `target`, TOT as soon as
    possible, as `plan_by_hand` plans one."""
    side = game.red if target.coalition is game.blue else game.blue
    squadrons = list(side.air_wing.iter_squadrons())
    attacker = next(
        s
        for s in squadrons
        if s.capable_of(FlightType.ANTISHIP) and s.untasked_aircraft >= 2
    )
    package = Package(target, game.db.flights, auto_asap=True)
    strike = Flight(package, attacker, 2, FlightType.ANTISHIP, StartType.COLD, None)
    package.add_flight(strike)
    strike.recreate_flight_plan()
    escorter = next(
        s
        for s in squadrons
        if s.capable_of(FlightType.ESCORT) and s.untasked_aircraft >= 2
    )
    escort = Flight(package, escorter, 2, FlightType.ESCORT, StartType.COLD, None)
    package.add_flight(escort)
    escort.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    side.ato.add_package(package)
    return strike, escort


def start(flight: Flight) -> datetime:
    return flight.flight_plan.startup_time()


def positions(flight: Flight) -> list[tuple[float, float]]:
    return [(w.position.x, w.position.y) for w in flight.flight_plan.iter_waypoints()]


def test_a_strike_follows_its_target_until_a_minute_before_its_start(
    sea: Game, sea_miz: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    own = copy(sea)
    ships = strike_target(own)
    strike, escort = plan_strike(own, ships)
    planned = {
        id(w): (w.waypoint_type, w.position.x, w.position.y)
        for f in (strike, escort)
        for w in f.flight_plan.iter_waypoints()
    }
    model = [(ships.position.x, ships.position.y)] + [
        (u.position.x, u.position.y) for u in ships.units
    ]
    tick_of(own, sea_miz, moved=moved_by(own, sea_miz, ships, 3000.0, -4000.0))

    events = follow_snapshot(own, movements(own), start(strike) - timedelta(minutes=5))

    for f in (strike, escort):
        for w in f.flight_plan.iter_waypoints():
            t, x, y = planned[id(w)]
            shifted = t.name.startswith("INGRESS_") or t in TARGET_TYPES
            want = (x + 3000.0, y - 4000.0) if shifted else (x, y)
            assert (w.position.x, w.position.y) == pytest.approx(want), t
    assert {strike, escort} <= events.updated_flights
    assert f"Follow: {strike} shifted 5000 m toward {ships.name}" in caplog.text
    # The model did not move.
    assert [(ships.position.x, ships.position.y)] + [
        (u.position.x, u.position.y) for u in ships.units
    ] == model

    # 30 s before the start, the ships sail on: the plan stays.
    tick_of(own, sea_miz, moved=moved_by(own, sea_miz, ships, 6000.0, -4000.0))
    now = start(strike) - timedelta(seconds=30)
    assert follow_flights(own, movements(own), now) == []


def test_a_reopened_save_does_not_shift_again(
    sea: Game, sea_miz: Path, tmp_path: Path
) -> None:
    own = copy(sea)
    ships = strike_target(own)
    strike, _ = plan_strike(own, ships)
    tick_of(own, sea_miz, moved=moved_by(own, sea_miz, ships, 3000.0, 0.0))
    now = start(strike) - timedelta(minutes=5)
    assert strike in follow_flights(own, movements(own), now)
    shifted = positions(strike)

    loaded = save_and_load(own, tmp_path / "follow.retribution")
    loaded.live.end_pickup()
    # The mission's next snapshot, the ships where they were.
    reloaded = loaded.db.tgos.get(ships.id)
    tick_of(loaded, sea_miz, moved=moved_by(loaded, sea_miz, reloaded, 3000.0, 0.0))
    assert loaded.live.following_own_mission
    again = loaded.db.flights.get(strike.id)

    assert follow_flights(loaded, movements(loaded), now) == []
    assert positions(again) == pytest.approx(shifted)
