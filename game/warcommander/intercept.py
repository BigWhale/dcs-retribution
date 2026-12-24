"""Fighters that scramble from the ground against a raid.

`plan_interception` plans the package, one flight of `FIGHTERS`: of the squadrons that
can fly a CAP now, the one that is first at its meeting point with the raid. The flight
starts on the runway, so that nothing has to taxi, and knows the raid's groups by their
names in the mission (`Flight.intercepts`).

A raid is taken to fly straight on to its goal at its present speed. One whose course is
unclear is taken to fly to the nearest base; as it may never get there, no fighters are
too late for it: those that would be hold at that base.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING

from dcs.mapping import Point

from game.ato.flight import Flight
from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.ato.traveltime import GroundSpeed
from game.theater import Player
from game.utils import Speed
from game.warcommander.contacts import Raid, place_of
from game.warcommander.limit import earliest_tot
from game.warcommander.needs import Need, NeedKey, NeedKind
from game.warcommander.planner import (
    Planned,
    Size,
    ai_pilots_only,
    restore,
    side_name,
    squadron_books,
    take_apart,
)
from game.warcommander.warstate import Reason

if TYPE_CHECKING:
    from game import Game
    from game.squadrons import Squadron

log = logging.getLogger("game.warcommander")

#: How many fighters each size has.
FIGHTERS = {Size.LIGHT: 2, Size.NORMAL: 2, Size.HEAVY: 4}

#: From the order until the fighters are off the ground.
READY = timedelta(minutes=1)


def interception_need(raid: Raid) -> Need:
    """What a package against the raid is planned for; no pass finds it."""
    key = NeedKey(NeedKind.INTERCEPT, raid.label)
    return Need(key, raid.target, (), (), cover=None, on_station_until=None)


def meeting_point(
    raid: Raid, start: Point, speed: Speed, ready: timedelta
) -> Optional[Point]:
    """Where fighters at `start` that fly off after `ready` first meet the raid. None
    when it is at its goal before them; without a goal that is the base instead."""
    units = [c.unit for c in raid.units if c.seen_at == raid.last_seen]
    x, y = place_of(units)
    end = raid.target.position
    length = math.hypot(end.x - x, end.y - y)
    ours = speed.meters_per_second
    theirs = sum(u.speed for u in units) / len(units)
    if length:
        vx, vy = theirs * (end.x - x) / length, theirs * (end.y - y) / length
    else:
        vx = vy = 0.0

    # They meet at the first t from `wait` on with |raid(t) - start| = ours (t - wait).
    wait = ready.total_seconds()
    dx, dy = x - start.x, y - start.y
    t = _first_root(
        vx * vx + vy * vy - ours * ours,
        2 * (dx * vx + dy * vy + ours * ours * wait),
        dx * dx + dy * dy - (ours * wait) ** 2,
        wait,
    )
    if t is not None and theirs * t <= length:
        return start.new_in_same_map(x + vx * t, y + vy * t)
    if raid.goal is not None:
        return None
    return start.new_in_same_map(end.x, end.y)


def plan_interception(
    game: Game, player: Player, raid: Raid, size: Size, now: datetime
) -> Planned:
    """Plans the package against the raid, with AI pilots, to go at once. It is not in
    the ATO yet, its aircraft and pilots are claimed; without one the squadrons are as
    before, but for pilots recruited."""
    count = FIGHTERS[size]
    able = [
        squadron
        for squadron in game.coalition_for(player).air_wing.iter_squadrons()
        if squadron.location.runway_is_operational()
        and squadron.aircraft.max_group_size >= count
        and squadron.can_auto_assign_mission(
            raid.target, FlightType.BARCAP, count, heli=False, this_turn=True
        )
    ]
    if not able:
        return Planned(None, Reason.NO_AIRCRAFT)

    in_time: list[tuple[float, Squadron, Point]] = []
    for squadron in able:
        aircraft, field = squadron.aircraft, squadron.location.position
        speed = GroundSpeed.for_aircraft(aircraft, aircraft.preferred_patrol_altitude)
        place = meeting_point(raid, field, speed, READY)
        if place is not None:
            seconds = field.distance_to_point(place) / speed.meters_per_second
            in_time.append((seconds, squadron, place))
    if not in_time:
        return Planned(None, Reason.TOO_LATE)

    for _, squadron, place in sorted(in_time, key=lambda found: found[0]):
        package = _plan(game, squadron, raid, count, place, now)
        if package is not None:
            return Planned(package, None)
    return Planned(None, Reason.PLAN_FAILED)


def _plan(
    game: Game, squadron: Squadron, raid: Raid, count: int, place: Point, now: datetime
) -> Optional[Package]:
    """The package with the squadron's fighters; None when it cannot be made."""
    books = squadron_books(squadron.coalition)
    package = Package(raid.target, game.db.flights)
    try:
        with ai_pilots_only(game.settings):
            flight = Flight(
                package,
                squadron,
                count,
                FlightType.INTERCEPTION,
                squadron.location.required_aircraft_start_type or StartType.RUNWAY,
                divert=None,
            )
        flight.intercepts = raid.groups
        flight.intercept_at = place
        package.add_flight(flight)
        if flight.missing_pilots:
            raise PlanningError(f"{squadron} has too few AI pilots")
        flight.recreate_flight_plan()
        package.time_over_target = earliest_tot(package, now)
        return package
    except Exception as ex:
        take_apart(package)
        # A flight that failed while it was created is in no package, but may hold
        # aircraft.
        restore(books)
        why = f"Commander: {side_name(squadron.player)}: no plan against {raid.label}"
        if isinstance(ex, PlanningError):
            log.info(f"{why}: {ex}")
        else:
            log.exception(why)
        return None


def _first_root(a: float, b: float, c: float, least: float) -> Optional[float]:
    """The smallest t from `least` on with a t² + b t + c = 0."""
    if abs(a) < 1e-6:  # both are equally fast
        roots = [-c / b] if b else []
    else:
        under = b * b - 4 * a * c
        if under < 0:
            return None
        root = math.sqrt(under)
        roots = [(-b - root) / (2 * a), (-b + root) / (2 * a)]
    return min((t for t in roots if t >= least), default=None)
