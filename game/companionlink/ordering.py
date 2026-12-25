"""The army's orders as the running mission gets them.

`due` compares what the staff wants of each battle group (`BattleGroup.wanted`) with
what the mission has confirmed (`Army.confirmed`), by DCS group, as a battle group may
be in several. `body_of` makes the request for one of them (`POST /v1/order`).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, TYPE_CHECKING

from dcs.mapping import Point

from game.companionlink.snapshot import LiveSnapshot
from game.utils import Heading
from game.warcommander.army import BattleGroup, Fire, GroupOrder, Move
from game.warcommander.ways import direction_at

if TYPE_CHECKING:
    from game import Game

#: How fast a group goes, in m/s: 40 km/h, 20 km/h and 300 km/h.
BY_ROAD = 11.1
OFF_ROAD = 5.6
IN_ORBIT = 83.3
#: The altitude of an orbit, in metres.
ORBIT_AT = 5000
#: The artillery's rounds fall this near to the point, in metres.
FIRE_WITHIN = 100
#: How far beside the first DCS group of a battle group the next one goes.
BETWEEN_PARTS = 300


def due(game: Game, snapshot: LiveSnapshot) -> list[tuple[str, GroupOrder]]:
    """The DCS groups whose order the snapshot's mission has not confirmed, each with
    that order. Those without a living unit in the snapshot are left out. Another
    mission than before has confirmed nothing."""
    army = game.war.army
    mission = (snapshot.boot, snapshot.session)
    if army.confirmed_in != mission:
        army.confirmed_in = mission
        army.confirmed = {}
    there = {
        unit.group
        for unit in snapshot.units
        if unit.name not in game.live.dead and (unit.life is None or unit.life > 0)
    }
    return [
        (name, order)
        for group in army.groups
        for name, order in _orders_of(game, group)
        if name in there and army.confirmed.get(name) != order
    ]


def body_of(name: str, order: GroupOrder) -> dict[str, Any]:
    """The hook's arguments for the order to that DCS group."""
    body: dict[str, Any]
    if isinstance(order, Move):
        body = {
            "kind": "move",
            "name": name,
            "road": order.road,
            "speed": BY_ROAD if order.road else OFF_ROAD,
            "points": [{"x": x, "y": y} for x, y in order.points],
        }
        if order.attack is not None:
            body["attack"] = order.attack
    elif isinstance(order, Fire):
        body = {
            "kind": "fire",
            "name": name,
            "x": order.x,
            "y": order.y,
            "radius": FIRE_WITHIN,
            "rounds": order.rounds,
        }
    else:
        body = {
            "kind": "orbit",
            "name": name,
            "x": order.x,
            "y": order.y,
            "alt": ORBIT_AT,
            "speed": IN_ORBIT,
        }
        if order.fac is not None:
            body["fac"] = dict(order.fac)
    return body


def _orders_of(game: Game, group: BattleGroup) -> list[tuple[str, GroupOrder]]:
    """The group's order for each of its DCS groups, side by side."""
    order = group.wanted
    if order is None:
        return []
    names = list(dict.fromkeys(unit.dcs_group for unit in group.units))
    return [
        (name, _beside(game, group, order, i * BETWEEN_PARTS))
        for i, name in enumerate(names)
    ]


def _beside(
    game: Game, group: BattleGroup, order: GroupOrder, offset: float
) -> GroupOrder:
    """The order with its points that far to the side of the front's route, where there
    is land. It depends on nothing that changes while the group drives, or it would be
    another order each minute."""
    if offset == 0 or not isinstance(order, Move):
        return order
    theater, front = game.theater, group.front
    points = []
    for x, y in order.points:
        point = Point(x, y, theater.terrain)
        along = Heading.from_degrees(0)
        if front is not None:
            along = direction_at(front, front.progress_of(point))
        for side in (along.right, along.left):
            shifted = point.point_from_heading(side.degrees, offset)
            if theater.is_on_land(shifted):
                point = shifted
                break
        points.append((point.x, point.y))
    return replace(order, points=tuple(points))
