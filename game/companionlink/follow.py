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

Flight plans do move (`follow_flights`): a flight not launched has its attack
waypoints follow its package's target, and its takeoff, landing and divert
waypoints the ship it departs from, lands at or diverts to, until a minute
before its start. A supply convoy's place does move, with its group: its attackers
follow it from where it was when their route was made.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING
from uuid import UUID

from dcs.mapping import Point

from game.ato.flightwaypointtype import FlightWaypointType
from game.companionlink.liverecord import LiveTick
from game.sim import GameUpdateEvents
from game.theater import NavalControlPoint, TheaterGroundObject
from game.warcommander.convoys import SupplyConvoy

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.companionlink.snapshot import LiveSnapshot

log = logging.getLogger(__name__)

#: A group whose lead is this far or more from its planned spot has moved.
MOVED_M: float = 200.0
#: A flight starting this soon after now, or earlier, is no longer followed.
FOLLOW_UNTIL_S: float = 60.0

#: Snapshot categories a group's lead can be.
_GROUND = frozenset({"ground", "ship"})

#: The waypoint types each role's movement shifts.
_ROLE_TYPES: dict[str, frozenset[FlightWaypointType]] = {
    "target": frozenset(
        {t for t in FlightWaypointType if t.name.startswith("INGRESS_")}
        | {
            FlightWaypointType.TARGET_POINT,
            FlightWaypointType.TARGET_GROUP_LOC,
            FlightWaypointType.TARGET_SHIP,
        }
    ),
    "departure": frozenset({FlightWaypointType.TAKEOFF}),
    "arrival": frozenset({FlightWaypointType.LANDING_POINT}),
    "divert": frozenset({FlightWaypointType.DIVERT}),
}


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


#: No movement.
_STILL = Movement(0.0, 0.0)


# The newest tick seen and its movements.
_memo: Optional[tuple[LiveTick, dict[UUID, Movement]]] = None


def movements(
    game: Game, snapshot: Optional[LiveSnapshot] = None
) -> dict[UUID, Movement]:
    """Every TGO that moved, by its id; none when the game is not a dynamic
    campaign or has no tick or name map. Worked out once per tick, from
    `snapshot` when that is the tick's, else the tick is parsed again."""
    global _memo
    if not game.dynamic_campaign:
        return {}
    tick = game.live.tick
    name_map = game.live.name_map
    if tick is None or not name_map.theater_objects:
        return {}
    if _memo is not None and _memo[0] is tick:
        return _memo[1]
    if snapshot is None or snapshot.packed is not tick.packed:
        snapshot = tick.snapshot()
    live = {u.name: (u.x, u.y) for u in snapshot.units if u.category in _GROUND}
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
    game: Game,
    before: dict[UUID, Movement],
    now: Optional[datetime],
    snapshot: Optional[LiveSnapshot] = None,
) -> GameUpdateEvents:
    """The map updates after `snapshot` was kept: every TGO whose movement is not
    what it was `before` (moved, moved on or back within `MOVED_M`), or its
    control point instead when it is one (the map draws a carrier group as
    its control point only)."""
    events = GameUpdateEvents()
    after = movements(game, snapshot)
    for tgo_id in before.keys() | after.keys():
        if before.get(tgo_id) == after.get(tgo_id):
            continue
        tgo = game.db.tgos.get(tgo_id)
        if tgo.is_control_point:
            events.update_control_point(tgo.control_point)
        else:
            events.update_tgo(tgo)
    for flight in follow_flights(game, after, now):
        events.update_flight(flight)
    return events


def follow_flights(
    game: Game, moves: dict[UUID, Movement], now: Optional[datetime]
) -> list[Flight]:
    """Shifts the waypoints of the flights not launched that start more than
    `FOLLOW_UNTIL_S` after `now` by how far their groups moved since the
    last shift, and returns the flights shifted. None while `now` is unknown,
    the game is not a dynamic campaign or its own mission is not followed.

    Each role (the package's target, the ship the flight departs from, lands
    at or diverts to) shifts its own waypoint types by the difference between
    the group's movement (none under `MOVED_M`; a supply convoy's since the
    route was made) and the movement the plan has (`FlightPlan.followed`),
    once that difference is `MOVED_M` or more: a group back at its planned
    spot shifts the plan back. A flight whose start time cannot be computed is
    skipped."""
    if now is None or not game.dynamic_campaign:
        return []
    if not game.live.following_own_mission:
        return []
    until = now + timedelta(seconds=FOLLOW_UNTIL_S)
    shifted: list[Flight] = []
    for coalition in (game.blue, game.red):
        for package in coalition.ato.packages:
            for flight in package.flights:
                if flight.launched:
                    continue
                try:
                    start = flight.flight_plan.startup_time()
                except Exception:
                    continue
                if start > until and _follow(flight, moves):
                    shifted.append(flight)
    return shifted


def _follow(flight: Flight, moves: dict[UUID, Movement]) -> bool:
    """Shifts `flight`'s waypoints role by role; whether any moved."""
    plan = flight.flight_plan
    groups = {
        "target": flight.package.target,
        "departure": flight.departure,
        "arrival": flight.arrival,
        "divert": flight.divert,
    }
    moved = False
    for role, group in groups.items():
        if group is None:
            continue
        if isinstance(group, SupplyConvoy):
            was_at = plan.target_was_at
            wanted = Movement(group.position.x - was_at.x, group.position.y - was_at.y)
        else:
            wanted = marker_movement(group, moves) or _STILL
        applied = plan.followed.get(role, _STILL)
        dx, dy = wanted.x - applied.x, wanted.y - applied.y
        metres = math.hypot(dx, dy)
        if metres < MOVED_M:
            continue
        for waypoint in plan.iter_waypoints():
            if waypoint.waypoint_type in _ROLE_TYPES[role]:
                p = waypoint.position
                waypoint.position = Point(p.x + dx, p.y + dy, p._terrain)
        plan.followed[role] = wanted
        log.info("Follow: %s shifted %.0f m toward %s", flight, metres, group.name)
        moved = True
    return moved
