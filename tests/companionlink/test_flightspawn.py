"""A flight's group made ready for the live mission.

The table is a real pydcs group (`Group.dict()`) of a fresh Persian Gulf
mission, as Retribution's generator writes one: an F-16C pair named in
Retribution's pattern, one unit a Client, a waypoint with an ETA and an orbit
that stops at a mission time, and attack tasks on groups of the generated
mission.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace
from typing import Any, Optional
from unittest.mock import Mock

import pytest
from dcs import Mission, task
from dcs.countries import USA
from dcs.mapping import Point
from dcs.planes import F_16C_50
from dcs.terrain import PersianGulf
from dcs.unit import Skill

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.companionlink.flightspawn import (
    Generated,
    GeneratedGroup,
    IdAllocator,
    TargetGone,
    prepare_spawn,
    reserve_package,
    unit_names,
)
from game.companionlink.snapshot import LiveSnapshot, LiveUnit

NAME = "Uzi 1|2|1|F-16C_50|"
FISH = "0005 | FISH (SHORAD)"
SAILFISH = "0002 | SAILFISH (SAM)"


def make_table(
    targets: tuple[int, ...] = (311,),
    intercepts: tuple[str, ...] = (),
    attack_altitude: Optional[int] = None,
    bombed: Optional[tuple[int, int]] = None,
) -> Generated:
    """The flight attacking `targets`, ids of the generated mission, and the place
    `bombed`, from `attack_altitude`, or sent against the groups `intercepts`."""
    mission = Mission(terrain=PersianGulf())
    group = mission.flight_group(
        country=mission.country(USA.name),
        name=NAME,
        aircraft_type=F_16C_50,
        airport=None,
        position=Point(0, 0, mission.terrain),
        altitude=6000,
        group_size=2,
    )
    group.units[0].skill = Skill.Client
    hold = group.add_waypoint(Point(20000, 0, mission.terrain), 6000)
    hold.ETA = 120
    orbit = task.ControlledTask(task.OrbitAction(6000, 500))
    orbit.stop_after_time(900)
    hold.tasks.append(orbit)
    strike = group.add_waypoint(Point(40000, 0, mission.terrain), 6000)
    for target in targets:
        strike.tasks.append(task.AttackGroup(target, altitude=attack_altitude))
    if bombed is not None:
        place = Point(*bombed, mission.terrain)
        strike.tasks.append(task.Bombing(place, altitude=attack_altitude))
    flight = Mock(spec=Flight, launched=False, reservation=None)
    flight.flight_type = FlightType.INTERCEPTION if intercepts else FlightType.STRIKE
    flight.intercepts = intercepts
    flight.package = SimpleNamespace(flights=[flight], primary_flight=flight, flag="f1")
    names = tuple(str(u.name) for u in group.units)
    return Generated(
        table=group.dict(),
        country=2,
        category="plane",
        groups={group.id: NAME, 311: FISH, 312: SAILFISH},
        units={u.id: str(u.name) for u in group.units},
        package={flight: GeneratedGroup(group.id, NAME, names)},
    )


def snapshot(
    max_group_id: int = 466,
    max_unit_id: int = 809,
    names: frozenset[str] = frozenset(),
    group_ids: Mapping[str, int] = MappingProxyType({FISH: 42}),
) -> LiveSnapshot:
    return LiveSnapshot(
        minute=3,
        boot="boot-1",
        session=1,
        model_time=180.0,
        units=(),
        size=0,
        max_group_id=max_group_id,
        max_unit_id=max_unit_id,
        names=names,
        group_ids=group_ids,
    )


def spawn(
    generated: Generated,
    snap: LiveSnapshot,
    ids: IdAllocator,
    sent: set[str],
    model_time: float = 1000.0,
    held: frozenset[str] = frozenset(),
) -> Any:
    """The request for the flight, its group id and name reserved first; the
    name joins `sent`."""
    [flight] = generated.package
    reserve_package(
        flight.package,
        generated,
        mission=(snap.boot, snap.session),
        snapshot=snap,
        ids=ids,
        taken={*snap.names, *sent, *held},
    )
    request = prepare_spawn(
        generated, flight=flight, snapshot=snap, ids=ids, model_time=model_time
    )
    sent.add(request.name)
    return request


def units(group: dict[str, Any]) -> list[dict[str, Any]]:
    u = group["units"]
    return list(u.values()) if isinstance(u, dict) else list(u)


def points(group: dict[str, Any]) -> list[dict[str, Any]]:
    p = group["route"]["points"]
    return list(p.values()) if isinstance(p, dict) else list(p)


def tasks(point: dict[str, Any]) -> list[dict[str, Any]]:
    t = point["task"]["params"]["tasks"]
    return list(t.values()) if isinstance(t, dict) else list(t)


def test_an_orbit_that_ends_by_a_condition_keeps_it() -> None:
    """A SEAD flight's wait near a site has no time to end at."""
    generated = make_table()
    waiting = task.ControlledTask(task.OrbitAction(6000, 500))
    waiting.stop_if_lua_predicate("return over")
    at_strike = points(generated.table)[2]["task"]["params"]["tasks"]
    at_strike[len(at_strike) + 1] = {**waiting.dict(), "number": len(at_strike) + 1}

    group = spawn(generated, snapshot(), IdAllocator(), set()).group

    [*_, orbit] = tasks(points(group)[2])
    assert orbit["params"]["stopCondition"] == {"condition": "return over"}


def test_ids_above_snapshot_and_gap() -> None:
    request = spawn(make_table(), snapshot(), IdAllocator(), set())

    assert request.group["groupId"] >= 1466
    unit_ids = [u["unitId"] for u in units(request.group)]
    assert all(i >= 1809 for i in unit_ids)
    assert len(set(unit_ids)) == 2


def test_ids_never_repeat_within_a_mission() -> None:
    ids, sent, snap = IdAllocator(), set[str](), snapshot()
    first = spawn(make_table(), snap, ids, sent)
    second = spawn(make_table(), snap, ids, sent)

    assert first.group["groupId"] != second.group["groupId"]
    first_units = {u["unitId"] for u in units(first.group)}
    second_units = {u["unitId"] for u in units(second.group)}
    assert not first_units & second_units


def test_self_references_follow_new_ids() -> None:
    request = spawn(make_table(), snapshot(), IdAllocator(), set())
    group = request.group

    eplrs = [
        t["params"]["action"]["params"]
        for p in points(group)
        for t in tasks(p)
        if t["id"] == "WrappedAction" and t["params"]["action"]["id"] == "EPLRS"
    ]
    assert eplrs and all(e["groupId"] == group["groupId"] for e in eplrs)


def attacked(group: dict[str, Any]) -> list[int]:
    return [
        t["params"]["groupId"]
        for p in points(group)
        for t in tasks(p)
        if t["id"] == "AttackGroup"
    ]


def test_attack_task_names_the_live_group() -> None:
    request = spawn(make_table(), snapshot(group_ids={FISH: 42}), IdAllocator(), set())

    assert attacked(request.group) == [42]


def on_the_ground(group: str, alt: float) -> LiveUnit:
    return LiveUnit(
        name=f"{group} at {alt}",
        group=group,
        category="ground",
        type="Osa 9A33 ln",
        side=1,
        x=0,
        y=0,
        alt=alt,
        heading=0,
        speed=0,
        in_air=False,
        player=None,
    )


@pytest.mark.parametrize(
    "ground, ordered",
    [
        pytest.param(400, 1799, id="above the target's ground"),
        pytest.param(2150, 152, id="no lower than 500 ft where the ground is high"),
    ],
)
def test_attack_altitude_counts_from_the_ground_at_the_target(
    ground: float, ordered: int
) -> None:
    """DCS adds the target's ground to an attack's altitude, which Retribution
    plans above sea level: a flight meant to be below the clouds climbs into them."""
    here = (on_the_ground(FISH, ground - 30), on_the_ground(FISH, ground))
    snap = replace(snapshot(), units=(*here, on_the_ground(SAILFISH, 3000)))
    request = spawn(make_table(attack_altitude=2199), snap, IdAllocator(), set())

    route = points(request.group)
    [attack] = [t["params"] for t in tasks(route[2]) if t["id"] == "AttackGroup"]
    assert attack["altitude"] == pytest.approx(ordered, abs=1)
    assert route[2]["alt"] == 6000  # the way there stays above sea level


@pytest.mark.parametrize(
    "bombed, ordered",
    [
        pytest.param((40020, 0), 1799, id="above the building's ground"),
        pytest.param((90000, 0), 2199, id="as planned where nothing tells the ground"),
    ],
)
def test_strike_altitude_counts_from_the_ground_at_the_target(
    bombed: tuple[int, int], ordered: int
) -> None:
    building = replace(
        on_the_ground("", 400), name="0007 | WAREHOUSE", category="static", x=40000
    )
    hill = replace(building, name="0008 | TOWER", alt=900, x=40500)
    jet = replace(building, name="Uzi 9", category="plane", alt=5000, x=40020)
    snap = replace(snapshot(), units=(jet, hill, building))
    generated = make_table(targets=(), attack_altitude=2199, bombed=bombed)
    request = spawn(generated, snap, IdAllocator(), set())

    route = points(request.group)
    [strike] = [t["params"] for t in tasks(route[2]) if t["id"] == "Bombing"]
    assert strike["altitude"] == pytest.approx(ordered, abs=1)


def test_target_gone() -> None:
    with pytest.raises(TargetGone, match="its target is not in the mission"):
        spawn(make_table(), snapshot(group_ids={}), IdAllocator(), set())


def test_one_of_two_targets_gone() -> None:
    request = spawn(
        make_table(targets=(312, 311)),
        snapshot(group_ids={FISH: 42}),
        IdAllocator(),
        set(),
    )

    assert attacked(request.group) == [42]
    left = points(request.group)[2]["task"]["params"]["tasks"]
    assert list(left) == list(range(1, len(left) + 1))
    assert [t["number"] for t in left.values()] == list(left)


def test_spawn_names_the_groups_to_intercept() -> None:
    """Those that are there, by the running mission's ids: at the start, and at the
    first waypoint, where the orbit is, ahead of that. One of the ids is the attacked
    site's in the generated mission."""
    them = ("Strike 1", "Strike 2", "Strike 3")
    snap = snapshot(group_ids={"Strike 1": 311, "Strike 3": 77})
    request = spawn(make_table((), them), snap, IdAllocator(), set())

    route = points(request.group)
    assert [[t["id"] for t in tasks(p)].count("EngageGroup") for p in route] == [
        2,
        2,
        0,
    ]
    first, second, *rest = tasks(route[1])
    assert [t["params"]["groupId"] for t in (first, second)] == [311, 77]
    assert first["params"]["visible"] is True
    assert "ControlledTask" in [t["id"] for t in rest]
    assert [t["number"] for t in tasks(route[1])] == list(range(1, len(rest) + 3))

    with pytest.raises(TargetGone):
        spawn(make_table((), them), snapshot(), IdAllocator(), set())


def test_name_taken_picks_next_number() -> None:
    ids, sent = IdAllocator(), set[str]()
    snap = snapshot(names=frozenset({NAME}))

    request = spawn(make_table(), snap, ids, sent)

    assert request.name == "Uzi 1|2|2|F-16C_50|"
    assert request.group["name"] == request.name
    assert [u["name"] for u in units(request.group)] == [
        "Uzi 1|2|2|F-16C_50| Pilot #1",
        "Uzi 1|2|2|F-16C_50| Pilot #2",
    ]
    assert spawn(make_table(), snap, ids, sent).name == "Uzi 1|2|3|F-16C_50|"


def test_unit_names_follow_the_rename() -> None:
    request = spawn(
        make_table(), snapshot(names=frozenset({NAME})), IdAllocator(), set()
    )

    assert unit_names(request) == [
        "Uzi 1|2|2|F-16C_50| Pilot #1",
        "Uzi 1|2|2|F-16C_50| Pilot #2",
    ]


def test_name_held_by_the_companion_picks_next_number() -> None:
    """A name the companion's spawns hold is taken, though not in the snapshot."""
    request = spawn(
        make_table(), snapshot(), IdAllocator(), set(), held=frozenset({NAME})
    )

    assert request.name == "Uzi 1|2|2|F-16C_50|"
    assert request.group["name"] == request.name


def test_skill_and_times() -> None:
    request = spawn(make_table(), snapshot(), IdAllocator(), set(), model_time=1000)
    group = request.group

    assert all(u["skill"] not in ("Client", "Player") for u in units(group))
    hold = points(group)[1]
    assert hold["ETA"] == 1120
    orbits = [t for t in tasks(hold) if t["id"] == "ControlledTask"]
    assert [t["params"]["stopCondition"]["time"] for t in orbits] == [1900]


def test_body_is_json() -> None:
    request = spawn(make_table(), snapshot(), IdAllocator(), set())

    body = json.loads(request.body())
    assert body["group"]["name"] == request.name
    assert body["country"] == 2 and body["category"] == "plane"
