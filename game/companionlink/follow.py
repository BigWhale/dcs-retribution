"""Where a dynamic campaign's ground groups and ships are now, by the tick.

A group's movement is how far its lead has gone from its planned spot in the
newest kept snapshot of the campaign's own mission (`game.live.tick`). The
lead is the group's first unit, in Retribution's order (`tgo.units`), that
the tick has and that is not counted dead; it is found through the name map
(`game.live.name_map.theater_objects`). The movement is that unit's live
position minus its own planned position, so a spread-out group (a carrier
group) does not seem to move. Movements are vectors in map metres (x north,
y east); one under `MOVED_M` counts as none, so parked groups and DCS's
settling do not jitter the map. A group with no lead in the tick has none.

The model never moves: a moved group keeps its planned position and is only
drawn at the planned spot plus its movement (`marker_movement`), a naval
control point with its carrier group. Never change a `Point` in place: a
waypoint may hold the very `Point` of a TGO's or control point's position.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, TYPE_CHECKING
from uuid import UUID

from dcs.mapping import Point

from game.companionlink.liverecord import LiveTick
from game.sim import GameUpdateEvents
from game.theater import NavalControlPoint, TheaterGroundObject

if TYPE_CHECKING:
    from game import Game

#: A group whose lead is this far or more from its planned spot has moved.
MOVED_M: float = 200.0
#: A flight starting this soon after now, or earlier, is no longer followed.
FOLLOW_UNTIL_S: float = 60.0

#: Snapshot categories a group's lead can be.
_GROUND = frozenset({"ground", "ship"})


@dataclass(frozen=True)
class Movement:
    """How far a group is from its planned spot, in map metres."""

    x: float  # north
    y: float  # east

    def length(self) -> float:
        return math.hypot(self.x, self.y)

    def moved(self, point: Point) -> Point:
        """A new point: `point` moved by this movement."""
        return Point(point.x + self.x, point.y + self.y, point._terrain)


# The newest tick seen and its movements.
_memo: Optional[tuple[LiveTick, dict[UUID, Movement]]] = None


def movements(game: Game) -> dict[UUID, Movement]:
    """Every TGO that moved, by its id; none when the game is not a dynamic
    campaign or has no tick or name map. Worked out once per tick."""
    global _memo
    tick = game.live.tick
    name_map = game.live.name_map
    if not game.dynamic_campaign or tick is None or not name_map.theater_objects:
        return {}
    if _memo is not None and _memo[0] is tick:
        return _memo[1]
    live = {u.name: (u.x, u.y) for u in tick.snapshot().units if u.category in _GROUND}
    names = {
        id(mapping.theater_unit): name
        for name, mapping in name_map.theater_objects.items()
        if name in live and name not in game.live.dead
    }
    tgos = {
        id(mapping.theater_unit.ground_object): mapping.theater_unit.ground_object
        for mapping in name_map.theater_objects.values()
    }
    moves: dict[UUID, Movement] = {}
    for tgo in tgos.values():
        for unit in tgo.units:
            name = names.get(id(unit))
            if name is None:
                continue
            x, y = live[name]
            movement = Movement(x - unit.position.x, y - unit.position.y)
            if movement.length() >= MOVED_M:
                moves[tgo.id] = movement
            break
    _memo = (tick, moves)
    return moves


def marker_movement(target: object, moves: dict[UUID, Movement]) -> Optional[Movement]:
    """The movement a map marker is drawn with: a TGO's own, a naval control
    point's carrier group's; None for anything else or not moved."""
    if not moves:
        return None
    if isinstance(target, TheaterGroundObject):
        return moves.get(target.id)
    if isinstance(target, NavalControlPoint):
        return moves.get(target.find_main_tgo().id)
    return None


def follow_snapshot(
    game: Game, before: dict[UUID, Movement], now: Optional[datetime]
) -> GameUpdateEvents:
    """The map updates after a kept snapshot: every TGO whose movement is not
    what it was `before` (moved, moved on or back within `MOVED_M`), and the
    control point of each that is one."""
    events = GameUpdateEvents()
    after = movements(game)
    for tgo_id in before.keys() | after.keys():
        if before.get(tgo_id) == after.get(tgo_id):
            continue
        tgo = game.db.tgos.get(tgo_id)
        events.update_tgo(tgo)
        if tgo.is_control_point:
            events.update_control_point(tgo.control_point)
    return events
