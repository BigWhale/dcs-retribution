"""What is sent to the running mission for a repair.

Played on the generated game of `test_decide`; its red air-defence sites have known
units (`build_sites`), and a building is made one of the map's where a test needs it.
"""

from __future__ import annotations

import json
import logging
import math
from types import SimpleNamespace
from typing import Any, Optional, cast

import pytest
from dcs.triggers import TriggerZone
from dcs.vehicles import AirDefence

from game.companionlink.commands import RepairRequest
from game.companionlink.flightspawn import IdAllocator
from game.companionlink.livelosses import REBUILT
from game.companionlink.repairing import request_for
from game.companionlink.snapshot import LiveSnapshot
from game.game import Game
from game.point_with_heading import PointWithHeading
from game.theater import Player
from game.theater.theatergroundobject import TheaterGroundObject
from game.theater.theatergroup import SceneryUnit, TheaterGroup
from game.warcommander.repairs import Order
from tests.warcommander.sites import HAWK, SA_2, build_sites, lose
from tests.warcommander.test_decide import game  # noqa: F401

BLUE, RED = Player.BLUE, Player.RED


def snapshot(*groups: TheaterGroup) -> LiveSnapshot:
    """The mission with these groups: ids 700 and up, their units' 900 and up; the
    dead ones are not in it."""
    living = [u.unit_name for g in groups for u in g.units if u.alive]
    return LiveSnapshot(
        minute=3,
        boot="b1",
        session=1,
        model_time=180.0,
        units=(),
        size=0,
        max_group_id=799,
        max_unit_id=999,
        group_ids={g.group_name: 700 + n for n, g in enumerate(groups)},
        unit_ids={name: 900 + n for n, name in enumerate(living)},
    )


def asked(
    game: Game, order: Order, shot: Optional[LiveSnapshot] = None  # noqa: F811
) -> RepairRequest:
    request = request_for(game, order, shot or snapshot(), IdAllocator())
    assert request is not None
    json.dumps(request.table)
    return request


def building(game: Game, category: str) -> TheaterGroundObject:  # noqa: F811
    """A factory of red's, of that kind now."""
    found = next(
        tgo
        for cp in game.theater.control_points_for(RED)
        for tgo in cp.connected_objectives
        if tgo.category == "factory"
    )
    found.category = category
    return found


@pytest.mark.parametrize(
    "category, in_skynet",
    [("factory", False), ("power", True), ("comms", True), ("commandcenter", True)],
)
def test_building(game: Game, category: str, in_skynet: bool) -> None:  # noqa: F811
    unit = next(iter(building(game, category).units))
    unit.alive = False

    request = asked(game, Order((unit,), None))

    assert (request.kind, request.name) == ("static", f"{unit.unit_name} object")
    assert request.country == game.red.faction.country.id
    assert request.skynet == (unit.unit_name if in_skynet else None)
    table = request.table
    assert (table["name"], table["type"]) == (request.name, unit.type.id)
    assert (table["x"], table["y"]) == (unit.position.x, unit.position.y)
    assert math.degrees(table["heading"]) == pytest.approx(
        unit.position.heading.degrees
    )
    assert table["unitId"] > 999 and not table.get("dead")


@pytest.mark.parametrize(
    "category, dcs_type",
    [
        ("factory", "Tech combine"),
        ("power", "GeneratorF"),
        ("comms", "Comms tower M"),
        ("commandcenter", ".Command Center"),
        ("ammo", ".Ammunition depot"),
        ("fuel", "Chemical tank A"),
        ("oil", "Chemical tank A"),
        ("derrick", "Oil derrick"),
    ],
)
def test_building_on_rubble(
    game: Game, category: str, dcs_type: str  # noqa: F811
) -> None:
    target = building(game, category)
    old = next(iter(target.units))
    unit = SceneryUnit(old.id, "tank_01", old.type, old.position, target, alive=False)
    unit.zone = cast(TriggerZone, SimpleNamespace(name="Tank farm 1"))
    target.groups[0].units[0] = unit

    request = asked(game, Order((unit,), None))

    assert request.name == request.table["name"] == f"{REBUILT}Tank farm 1"
    assert request.table["type"] == dcs_type
    assert (request.table["x"], request.table["y"]) == (old.position.x, old.position.y)
    in_skynet = category in ("power", "comms", "commandcenter")
    assert request.skynet == (unit.unit_name if in_skynet else None)


def eplrs_ids(table: dict[str, Any]) -> list[int]:
    [point] = table["route"]["points"].values()
    actions = [
        task["params"]["action"]
        for task in point["task"]["params"]["tasks"].values()
        if task["id"] == "WrappedAction"
    ]
    return [a["params"]["groupId"] for a in actions if a["id"] == "EPLRS"]


def test_group(game: Game) -> None:  # noqa: F811
    [site] = build_sites(game, RED, HAWK)
    lose(site, AirDefence.Hawk_ln, 3)
    group = site.groups[0]
    for unit in group.units:
        place = unit.position.point_from_heading(0, unit.id % 100 * 10)
        unit.position = PointWithHeading.from_point(place, unit.position.heading)
    back = next(u for u in group.units if u.type is AirDefence.Hawk_ln)
    shot = snapshot(site.groups[1], group)
    living = [u for u in group.units if u.alive]

    request = asked(game, Order((back,), group), shot)

    assert (request.kind, request.name) == ("group", group.group_name)
    assert (request.country, request.skynet) == (game.red.faction.country.id, None)
    assert request.revived == (back.unit_name,)
    assert request.table["groupId"] == 701
    datalink = eplrs_ids(request.table)
    assert datalink and set(datalink) == {701}
    units = list(request.table["units"].values())
    expected = [u for u in group.units if u.alive or u is back]
    assert [(u["name"], u["type"], u["x"], u["y"]) for u in units] == [
        (u.unit_name, u.type.id, u.position.x, u.position.y) for u in expected
    ]
    ids = {u["name"]: u["unitId"] for u in units}
    assert ids.pop(back.unit_name) > 999
    assert ids == {u.unit_name: shot.unit_ids[u.unit_name] for u in living}


def test_group_gone(game: Game, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    [site] = build_sites(game, RED, SA_2)
    lose(site, AirDefence.S_75M_Volhov, 1)
    back = next(u for u in site.units if not u.alive)
    caplog.set_level(logging.INFO, logger="game.companionlink")

    order = Order((back,), site.groups[0])
    assert request_for(game, order, snapshot(), IdAllocator()) is None

    assert f"{site.groups[0].group_name!r} is not in the mission" in caplog.text
