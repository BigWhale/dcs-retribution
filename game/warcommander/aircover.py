"""CAS and drones go with the front lines, after the staff's look (`staff.follow`).

When a line has moved `PLANNED_AGAIN_AFTER` since they were last planned
(`FrontState.cas_at`), the CAS packages of both sides that wait are planned again and
the drones over the front get a new orbit. A package that has to be left alone then has
its turn at a later look (`FrontState.cas_left`). Nothing is sent here.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterator
from copy import copy
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING
from uuid import UUID

from dcs.mapping import Point

from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.ato.packageschedule import package_start_time
from game.utils import nautical_miles
from game.warcommander.army import DroneOrder, Orbit
from game.warcommander.limit import has_begun
from game.warcommander.ways import direction_at, point_at

if TYPE_CHECKING:
    from game import Game
    from game.ato.package import Package
    from game.companionlink.snapshot import LiveSnapshot
    from game.theater import FrontLine
    from game.theater.player import Player
    from game.unitmap import DroneInfo

log = logging.getLogger("game.warcommander")

#: CAS and drones are planned again when the line has moved this far.
PLANNED_AGAIN_AFTER = 5000
#: Red's drones stay this far behind the line.
RED_DRONE_BEHIND = nautical_miles(10)
#: A drone farther than this from its orbit is not flying it, and is ordered there again
#: so long after the last time.
OFF_ITS_ORBIT = 15000
ORDERED_AGAIN_AFTER = timedelta(minutes=10)


def move_air(
    game: Game,
    snapshot: LiveSnapshot,
    now: datetime,
    left_alone: Collection[Package] = (),
) -> tuple[list[Package], list[tuple[str, Orbit]]]:
    """The CAS packages that were planned again, none of those `left_alone`, and the
    drones to order, each by its DCS group with its orbit."""
    replanned = []
    for front in game.theater.conflicts():
        state = game.war.army.fronts[_key(front)]
        moved = abs(state.line - state.cas_at) >= PLANNED_AGAIN_AFTER
        if moved:
            state.cas_at = state.line
        left, state.cas_left = state.cas_left, []
        for package in _waiting_cas(game, front) if moved or left else ():
            if not moved and not _is_in(package, left):
                continue
            if _is_in(package, left_alone):
                state.cas_left.append(package)
            elif _plan_again(package, now):
                replanned.append(package)
    try:
        drones = _drones_to_order(game, snapshot, now)
    except Exception:
        # The packages planned again have to be shown all the same.
        log.exception("Army: the drones were not ordered")
        drones = []
    return replanned, drones


def _is_in(package: Package, packages: Collection[Package]) -> bool:
    return any(package is other for other in packages)


def _key(front: FrontLine) -> tuple[UUID, UUID]:
    return front.blue_cp.id, front.red_cp.id


# CAS.


def _waiting_cas(game: Game, front: FrontLine) -> Iterator[Package]:
    """Both sides' CAS packages for the front without a launched flight, but for those
    whose waypoints the user has set."""
    for coalition in (game.blue, game.red):
        for package in coalition.ato.packages:
            if (
                package.target == front
                and package.primary_task is FlightType.CAS
                and not has_begun(package, ())
                and not any(f.flight_plan.is_custom for f in package.flights)
            ):
                yield package


def _plan_again(package: Package, now: datetime) -> bool:
    """Plans all flights of the package for where the line is now, its time over target
    kept. When that fails, or it would have had to start already, it stays as it was."""
    waypoints = package.waypoints
    # A builder holds the plan it made.
    builders = [(f, copy(f._flight_plan_builder)) for f in package.flights]
    try:
        package.waypoints = None
        for flight in package.flights:
            flight.recreate_flight_plan()
        start = package_start_time(package)
        # One that should have started before now could be deleted as overdue. One on
        # standby gets another time when it is released.
        if package.standby_since is not None or start is None or start >= now:
            return True
        log.info(f"Army: CAS {package.target.name} is about to start and stays")
    except Exception as ex:
        what = f"Army: CAS {package.target.name} was not planned again"
        if isinstance(ex, PlanningError):
            log.warning(f"{what}: {ex}")
        else:
            log.exception(what)
    package.waypoints = waypoints
    for flight, builder in builders:
        flight._flight_plan_builder = builder
    return False


# The drones.


def _drones_to_order(
    game: Game, snapshot: LiveSnapshot, now: datetime
) -> list[tuple[str, Orbit]]:
    """A drone is ordered when its orbit moved, until the mission has confirmed that,
    and when it is far from there."""
    drones = game.live.name_map.drones
    army = game.war.army
    # Not by `game.live.dead`: one that `drones.lua` brought back has its old name.
    places = {
        unit.group: Point(unit.x, unit.y, game.theater.terrain)
        for unit in snapshot.units
        if unit.group in drones and (unit.life is None or unit.life > 0)
    }
    for name in drones:
        if name not in places:
            # Back again, it flies the mission file's orbit.
            army.confirmed.pop(name, None)

    due = []
    for name, front in _fronts_of_drones(game, places).items():
        orbit = _orbit_of(front, game.war.army.fronts[_key(front)].cas_at, drones[name])
        far = places[name].distance_to_point(_center(game, orbit)) > OFF_ITS_ORBIT
        last = army.drones.get(name)
        if last is None or last.since is None:
            # It flies the mission file's.
            order = far or (last is not None and last.orbit != orbit)
        elif last.orbit != orbit or army.confirmed.get(name) != orbit:
            order = True
        else:
            order = far and now - last.since >= ORDERED_AGAIN_AFTER
        if order:
            due.append((name, orbit))
            army.drones[name] = DroneOrder(_key(front), orbit, now)
        elif last is None:
            army.drones[name] = DroneOrder(_key(front), orbit, None)
    return due


def _fronts_of_drones(game: Game, living: Collection[str]) -> dict[str, FrontLine]:
    """The front of each living drone: its own, or when that is gone the one it was sent
    to, or the side's first without a drone. One for which there is none is left out."""
    fronts = {_key(front): front for front in game.theater.conflicts()}
    found: dict[str, FrontLine] = {}
    taken: set[tuple[Player, tuple[UUID, UUID]]] = set()
    drones = {n: d for n, d in game.live.name_map.drones.items() if n in living}
    orders = game.war.army.drones

    def give(name: str, key: Optional[tuple[UUID, UUID]]) -> None:
        if key in fronts and (drones[name].player, key) not in taken:
            found[name] = fronts[key]
            taken.add((drones[name].player, key))

    for name, drone in drones.items():
        give(name, (drone.blue_cp.id, drone.red_cp.id))
    for name in drones:
        if name not in found and name in orders:
            give(name, orders[name].front)
    for name, drone in drones.items():
        if name not in found:
            free = (key for key in fronts if (drone.player, key) not in taken)
            give(name, next(free, None))
    return found


def _orbit_of(front: FrontLine, line: float, drone: DroneInfo) -> Orbit:
    at = point_at(front, line)
    if not drone.player.is_blue:
        towards_red = direction_at(front, line).degrees
        at = at.point_from_heading(towards_red, RED_DRONE_BEHIND.meters)
    return Orbit(at.x, at.y, drone.fac)


def _center(game: Game, orbit: Orbit) -> Point:
    return Point(orbit.x, orbit.y, game.theater.terrain)
