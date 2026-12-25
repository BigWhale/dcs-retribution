"""Launches and landed planes on the same airfield, played with the window, its
launcher and a fake companion: a launch waits while a landed plane taxies in, and a
flight that blocks one makes way and launches again."""

from __future__ import annotations

import math
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

import pytest
from dcs.terrain.terrain import ParkingSlot

from game.ato.flight import Flight
from game.ato.package import Package
from game.ato.packageschedule import package_start_time
from game.ato.starttype import StartType
from game.companionlink.flightstatus import FlightStatus, status_of
from game.companionlink.livestate import LiveStateContext
from game.game import Game
from game.settings import CommanderMode
from game.theater import Airfield
from tests.conftest import FakeCommands, entry, save_and_load
from tests.test_dynamic_campaign_commander import (  # noqa: F401
    Airborne,
    airborne,
    up,
    war,
)
from tests.test_dynamic_campaign_live_gui import (  # noqa: F401
    app,
    ato_text,
    commands,
    game,
    window,
)

WAITING = "Waiting for landed aircraft to park"


def group(
    name: str,
    *at: tuple[float, float],
    speed: float = 0.0,
    in_air: bool = False,
    player: str = "",
) -> dict[str, Any]:
    """A group of planes as a snapshot has it, one at each place."""
    return {
        "name": name,
        "cat": 0,
        "side": 2,
        "units": [
            {
                "name": f"{name}-{n}",
                "type": "Plane",
                "x": x,
                "y": y,
                "spd": speed,
                "inAir": in_air,
                "player": player,
            }
            for n, (x, y) in enumerate(at, start=1)
        ],
    }


def slots(flight: Flight) -> list[ParkingSlot]:
    assert isinstance(flight.departure, Airfield)
    return flight.departure.airport.parking_slots


def off_stands(flight: Flight, slot: ParkingSlot, metres: float) -> tuple[float, float]:
    """A place so far from the slot that is on none."""
    return next(
        (x, y)
        for degrees in range(360)
        for x in [slot.position.x + metres * math.cos(math.radians(degrees))]
        for y in [slot.position.y + metres * math.sin(math.radians(degrees))]
        if all(
            math.hypot(s.position.x - x, s.position.y - y) > 16 for s in slots(flight)
        )
    )


def tick(a: Airborne, seconds: float, *groups: dict[str, Any]) -> None:
    """`Airborne.fly`, with these groups in the snapshot."""
    a.send(seconds, *groups)
    checks(a)


def checks(a: Airborne) -> None:
    for _ in range(4):
        a.launcher.check()
        a.w.wait_for(lambda: not a.launcher.launching)
        a.commander.check()
        a.w.wait_for(lambda: not a.remover.removing)


def touch_down(a: Airborne, seq: int, name: str) -> None:
    """The event log has the landing, now."""
    now = a.game.live.tick
    assert now is not None
    unit = {"name": name, "type": "Plane", "side": 2, "category": "plane"}
    a.entries(entry(seq, "land", unit=unit) | {"modelTime": now.model_time})


@pytest.mark.parametrize("then", ["parked", "gone", "never parks"])
def test_launch_waits_for_landed_plane(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    tmp_path: Path,
    then: str,
) -> None:
    waiting = airborne.cap(0, 200, start_type=StartType.COLD)
    scramble = airborne.cap(1, 200, pairs=1, start_type=StartType.RUNWAY)
    late = airborne.cap(1, 800, pairs=1, start_type=StartType.WARM)
    late.need = None  # planned by hand
    [flight, other] = waiting.flights
    assert flight.departure is scramble.flights[0].departure
    assert flight.departure is late.flights[0].departure
    overdue: list[Flight] = []
    airborne.launcher.overdue.connect(overdue.extend)
    stand = slots(flight)[0]
    x, y = off_stands(flight, stand, 40)

    # It has touched down since the snapshot.
    airborne.send(195, group("Lander", (x, y), speed=70, in_air=True))
    touch_down(airborne, 1, "Lander-1")
    airborne.send(201, group("Lander", (x, y), speed=70))
    checks(airborne)
    assert up(waiting) == [False, False] and up(scramble) == [True]
    assert ato_text(airborne.w, flight) == WAITING
    airborne.launcher.launch_now(flight)
    assert not airborne.launcher.is_busy(flight)

    for seconds in range(300, 600, 100):
        tick(airborne, seconds, group("Lander", (x + 100, y), speed=8))
    assert not any(up(waiting)) and not overdue
    now = LiveStateContext.clock().now()
    loaded = save_and_load(game, tmp_path / "waiting.retribution")
    [again] = [
        f for p in loaded.blue.ato.packages for f in p.flights if f.id == flight.id
    ]
    assert status_of(loaded, again, now) is FlightStatus.WAITING_FOR_LANDED

    clear = 600.0
    if then == "parked":
        at = stand.position.x, stand.position.y
        tick(airborne, 595, group("Lander", at, speed=5))
        assert not any(up(waiting)), "it only passes the stand"
        tick(airborne, clear, group("Lander", at))
    elif then == "gone":
        tick(airborne, clear)
    else:
        # 15 minutes after its touchdown, seen at 195.
        for seconds in (*range(600, 1100, 100), 1090):
            tick(airborne, seconds, group("Lander", (x, y)))
        assert not any(up(waiting) + up(late))
        clear = 1100.0
        tick(airborne, clear, group("Lander", (x, y)))
        assert up(late) == [True]
    assert up(waiting) == [True, True] and not overdue
    start = package_start_time(waiting)
    assert start is not None
    begun = start - game.conditions.start_time - timedelta(seconds=clear)
    assert abs(begun) < timedelta(seconds=10), "the package goes together, later"


def test_only_its_own_airfield_waits(airborne: Airborne, game: Game) -> None:
    package = airborne.cap(0, 200, pairs=1, start_type=StartType.COLD)
    [flight] = package.flights
    elsewhere = next(
        cp
        for cp in game.theater.controlpoints
        if isinstance(cp, Airfield) and cp is not flight.departure
    )
    at = elsewhere.position.x, elsewhere.position.y
    airborne.send(195, group("Lander", at, speed=70, in_air=True))
    tick(airborne, 201, group("Lander", at, speed=30))
    assert up(package) == [True]


@pytest.mark.parametrize(
    "case", ["scramble", "answer lost", "player", "launched before"]
)
def test_flight_makes_way(
    airborne: Airborne, game: Game, commands: FakeCommands, case: str
) -> None:
    """The scramble stands on the stand of a landed plane, which stops before it. It
    leaves the mission and is launched again once the plane has parked. Another does
    not, though a second plane, in the queue, stands still beside it."""
    game.settings.commander_mode_blue = CommanderMode.OFF
    blocking = airborne.cap(0, 200, pairs=1, start_type=StartType.RUNWAY)
    beside = airborne.cap(1, 200, pairs=1, start_type=StartType.RUNWAY)
    beside.need = None
    [flight], [other] = blocking.flights, beside.flights
    squadron = flight.squadron
    held = squadron.untasked_aircraft, len(squadron.available_pilots)
    stands = sorted(
        slots(flight),
        key=lambda s: math.hypot(
            s.position.x - slots(flight)[0].position.x,
            s.position.y - slots(flight)[0].position.y,
        ),
    )
    # So close that it would be on the stand, were that free (seen on lake).
    stop = stands[0].position.x + 14, stands[0].position.y
    queue = group("Second", off_stands(flight, stands[-2], 30))
    gone = False

    def standing(f: Flight, first: int, player: str = "") -> dict[str, Any]:
        names = game.live.name_map.flight_units(f)
        at = [(s.position.x, s.position.y) for s in stands[first : first + len(names)]]
        shown = group(f.live_group_name or "", *at, player=player)
        for unit, name in zip(shown["units"], names):
            unit["name"] = name
        return shown

    def seen(seconds: float, lander: dict[str, Any]) -> list[str]:
        """What has been removed after a snapshot with both flights."""
        shown = [lander]
        if case in ("scramble", "answer lost"):
            shown.append(queue)
        if flight.launched and not gone:
            shown.append(standing(flight, 0, "Viper" if case == "player" else ""))
        if other.launched:
            shown.append(standing(other, len(stands) - 2))
        commands.groups = {g["name"]: 2 for g in shown}
        tick(airborne, seconds, *shown)
        return [body["name"] for body, _ in commands.despawns]

    if case == "launched before":
        tick(airborne, 201, group("Lander", stop, speed=70, in_air=True))
    else:
        second = off_stands(flight, stands[-2], 30)
        airborne.send(
            190,
            group("Lander", stop, speed=70, in_air=True),
            group("Second", second, speed=70, in_air=True),
        )
        tick(
            airborne,
            201,
            group("Lander", (stop[0] + 200, stop[1]), speed=30),
            group("Second", (second[0] + 200, second[1]), speed=30),
        )
    assert up(blocking) == up(beside) == [True]
    name = flight.live_group_name
    commands.despawns.clear()
    assert seen(260, group("Lander", stop)) == []
    assert seen(370, group("Lander", stop)) == [], "not for two minutes yet"
    if case in ("player", "launched before"):
        assert seen(390, group("Lander", stop)) == []
        assert seen(700, group("Lander", stop)) == []
        return
    requests = len(commands.requests)
    if case == "answer lost":
        commands.despawn_refuse = 503
    assert seen(381, group("Lander", stop)) == [name]
    if case == "answer lost":
        assert up(blocking) == [True]
        gone = True
    assert seen(390, group("Lander", stop)) == [name]
    assert (up(blocking), up(beside)) == ([False], [True])
    assert game.blue.ato.packages == [blocking, beside]
    assert held == (squadron.untasked_aircraft, len(squadron.available_pilots))
    assert ato_text(airborne.w, flight) == WAITING

    at = stands[6].position.x, stands[6].position.y
    queue = group("Second", at)
    assert seen(480, group("Lander", stop, speed=5)) == [name]
    assert len(commands.requests) == requests, "though it starts on the runway"
    at = stands[4].position.x, stands[4].position.y
    assert seen(560, group("Lander", at)) == [name]
    assert up(blocking) == [True] and len(commands.requests) == requests + 1
