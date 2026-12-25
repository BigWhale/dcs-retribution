"""What a dynamic campaign's flight is doing in the live mission, as the ATO
shows it.

A plane leaving an airfield whose runway the running mission destroyed
(`game.live.cratered`, an airfield's death) is held: it is not launched,
whatever its start type (In flight included: its aircraft are based at the
closed field), it is never due nor overdue, and from its start time on its
status is `UNABLE_TO_TAKE_OFF`. Helicopters are never held. DCS repairs the runway
after an hour (`livelosses.RUNWAY_REPAIR`), and the flight launches then, however late.
A new mission of the campaign (Continue) empties `cratered`: the flight is no longer
held, and overdue like any other.

A flight that is to start on stands of an airfield waits while a landed plane still
taxies in there (`game.companionlink.taxiin`): `WAITING_FOR_LANDED`, from its start on.

A launched flight's status (`Flight.live_status`) follows its aircraft. At the
spawn it is its start type's (`start_status`): a ground start is
`ON_THE_GROUND`, an air start `IN_FLIGHT`. Each followed snapshot then counts
the flight's living units in it (mapped in `game.live.name_map`, not in
`game.live.dead`): in the air is `IN_FLIGHT`, on the ground above
`TAXI_SPEED_MS` `TAXIING`, at or below it `ON_THE_GROUND`. The flight takes the
status more than half of those units have; a tie, no majority, or none of its
units in the snapshot keeps the status it had (`update_statuses`). A launched
flight without one (adopted by a pick-up, before a snapshot) is `IN_FLIGHT`.

A launched flight is stuck (`stuck`) when a snapshot has none of its aircraft in the
air and one on the ground that never was, and the taxiways are jammed: it has begun
to taxi and nothing has moved on the ground or taken off at its airfield for
`QUIET_AFTER` (`GroundWatch`). In a queue something always moves. One that has not
left its stand is starting up, or held there by DCS until others have passed, so it
is stuck only `STUCK_AFTER` after its spawn, as any flight still on the ground is.

It is astray (`astray`) when all of it that has not landed is in the air and more
than `ASTRAY` from the planned routes of its package and the area between them: it
does not follow its route any more, and would fly on for ever.

A CAP is going home (`Flight.going_home`) once it was due on its station and all its
living aircraft are low on fuel (`LOW_FUEL`) and nearer to its field than its racetrack
is, by more than `OFF_STATION`. It covers its base no more, whatever its flight plan says
and wherever it flies, until a redirect or Continue.

A flight with no status here shows its waiting text (`Waiting For Start At
...`) until it launches.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Optional

from shapely.geometry import LineString, MultiPoint, Point as ShapelyPoint

from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flighttype import FlightType
from game.ato.flightwaypointtype import FlightWaypointType
from game.ato.starttype import StartType
from game.companionlink.livestate import LiveStateContext
from game.companionlink.snapshot import oldest_read
from game.companionlink.taxiin import MOVED_M, field_at, waits
from game.theater.controlpoint import Airfield, ControlPoint
from game.utils import meters, nautical_miles

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit

#: A unit on the ground above this speed (m/s) is taxiing: above a walking
#: pace, below any taxi speed.
TAXI_SPEED_MS = 2.0
#: Mission time from its spawn within which a flight takes off, or is stuck.
STUCK_AFTER = timedelta(minutes=45)
#: Mission time without a movement at its airfield after which a flight that has
#: begun to taxi is stuck.
QUIET_AFTER = timedelta(minutes=5)
#: Snapshots further apart than this may have missed a movement.
MAX_GAP = timedelta(seconds=90)
#: This far from its package's routes a flight is astray. Of 81 recorded flights one flew
#: off for good; none of the others was more than 69 km away.
ASTRAY = meters(200_000)
#: A CAP with less internal fuel, as a fraction, is low on it, and off its station when it
#: is so much nearer to its field than its racetrack.
LOW_FUEL = 0.4
OFF_STATION = nautical_miles(10)


class FlightStatus(Enum):
    UNABLE_TO_TAKE_OFF = "Unable to take off"
    WAITING_FOR_LANDED = "Waiting for landed aircraft to park"
    ON_THE_GROUND = "On the ground"
    TAXIING = "Taxiing"
    IN_FLIGHT = "In Flight"


def runway_destroyed(
    game: Game, control_point: ControlPoint, now: Optional[datetime] = None
) -> bool:
    """Whether the control point is an airfield whose runway the running mission
    destroyed and DCS has not repaired yet at `now` (default: the mission's clock);
    without a time it counts as closed."""
    if not isinstance(control_point, Airfield):
        return False
    closed_until = game.live.cratered.get(control_point.name)
    if closed_until is None:
        return False
    if now is None:
        now = LiveStateContext.clock().now()
    return now is None or now < closed_until


def held(game: Game, flight: Flight, now: Optional[datetime] = None) -> bool:
    """Whether the flight is held at `now` (default: the mission's clock): a plane,
    not launched, leaving an airfield whose runway the running mission destroyed. The
    clock runs on between two calls, so what is decided together asks with one time."""
    return (
        not flight.unit_type.helicopter
        and not flight.launched
        and runway_destroyed(game, flight.departure, now)
    )


def start_status(start_type: StartType) -> FlightStatus:
    """A flight's status right after its spawn with `start_type`."""
    if start_type is StartType.IN_FLIGHT:
        return FlightStatus.IN_FLIGHT
    return FlightStatus.ON_THE_GROUND


def _unit_status(unit: LiveUnit) -> FlightStatus:
    if unit.in_air:
        return FlightStatus.IN_FLIGHT
    if unit.speed > TAXI_SPEED_MS:
        return FlightStatus.TAXIING
    return FlightStatus.ON_THE_GROUND


def update_statuses(game: Game, snapshot: LiveSnapshot) -> None:
    """Sets each launched flight's status of both ATOs from `snapshot`: the
    status more than half of its living units found in it have, or the one it
    had. Notes the units in the air (`game.live.flown`) and their packages
    (`Package.flown`), and the CAPs that have left their station low on fuel
    (`Flight.going_home`)."""
    record = game.live
    units = {u.name: u for u in snapshot.units}
    found: dict[Flight, list[LiveUnit]] = {}
    for name, mapped in record.name_map.aircraft.items():
        unit = units.get(name)
        if unit is not None and name not in record.dead:
            found.setdefault(mapped.flight, []).append(unit)
            if unit.in_air:
                record.flown.add(name)
                mapped.flight.package.flown = True
    for ato in (game.blue.ato, game.red.ato):
        for package in ato.packages:
            for flight in package.flights:
                if not flight.launched or flight not in found:
                    continue
                counts = Counter(_unit_status(u) for u in found[flight])
                status, count = counts.most_common(1)[0]
                if 2 * count > len(found[flight]):
                    flight.live_status = status
                if snapshot.abs_time is not None and not flight.going_home:
                    flight.going_home = _going_home(
                        flight, found[flight], snapshot.abs_time
                    )


def _going_home(flight: Flight, units: Sequence[LiveUnit], now: datetime) -> bool:
    """Whether the flight is a CAP that has left its station low on fuel, `units`
    being its living aircraft. DCS sends it home by a fuel of its own reckoning. One
    that is after an enemy on the way to its field is taken for one too."""
    plan = flight.flight_plan
    if flight.flight_type is not FlightType.BARCAP or not isinstance(
        plan, PatrollingFlightPlan
    ):
        return False
    if now < plan.patrol_start_time:
        return False
    start, end = plan.layout.patrol_start.position, plan.layout.patrol_end.position
    track = LineString([(start.x, start.y), (end.x, end.y)])
    field = ShapelyPoint(flight.arrival.position.x, flight.arrival.position.y)
    near = track.distance(field) - OFF_STATION.meters
    return all(
        u.fuel is not None
        and u.fuel < LOW_FUEL
        and field.distance(ShapelyPoint(u.x, u.y)) < near
        for u in units
    )


class GroundWatch:
    """When something last moved on the ground or took off at each airfield, from
    the snapshots of the followed mission, each given once (`follow`).

    Memory only: after a load, in another mission and after a gap in the snapshots
    it counts afresh."""

    def __init__(self) -> None:
        self._mission: Optional[tuple[str, int]] = None
        #: The newest snapshot's time, and the first one's since the last gap.
        self._last: Optional[datetime] = None
        self._since: Optional[datetime] = None
        #: Each aircraft's place when it last moved, and whether it was in the air.
        self._places: dict[str, tuple[float, float, bool]] = {}
        #: The aircraft that have moved on the ground.
        self._taxied: set[str] = set()
        #: The last movement at each control point.
        self._moved: dict[ControlPoint, datetime] = {}

    def follow(self, game: Game, snapshot: LiveSnapshot) -> None:
        now = snapshot.abs_time
        if now is None:
            return
        mission = snapshot.boot, snapshot.session
        if mission != self._mission:
            self._mission = mission
            self._last = None
            self._places = {}
            self._taxied = set()
            self._moved = {}
        if self._last is None or now - self._last > MAX_GAP:
            self._since = now
        self._last = now
        for u in snapshot.units:
            if u.category not in ("plane", "helicopter"):
                continue
            place = self._places.get(u.name)
            if place is None:
                self._places[u.name] = u.x, u.y, u.in_air
                continue
            x, y, was_in_air = place
            if u.in_air and was_in_air:
                continue
            if u.in_air == was_in_air:
                if math.hypot(u.x - x, u.y - y) <= MOVED_M:
                    continue
                self._taxied.add(u.name)
            self._places[u.name] = u.x, u.y, u.in_air
            # Of an aircraft that took off, the field it left.
            field = field_at(game, *((x, y) if u.in_air else (u.x, u.y)))
            if field is not None:
                self._moved[field] = now

    def taxied(self, name: str) -> bool:
        """Whether the aircraft has moved on the ground."""
        return name in self._taxied

    def quiet(self, field: ControlPoint, until: datetime) -> bool:
        """Whether nothing moved at the field in the `QUIET_AFTER` to `until`, all
        of it seen."""
        if self._since is None:
            return False
        moved = max(self._since, self._moved.get(field, self._since))
        return until - moved >= QUIET_AFTER


def stuck(
    game: Game,
    flight: Flight,
    snapshot: LiveSnapshot,
    watch: GroundWatch,
    before: bool = False,
) -> bool:
    """Whether the flight is stuck on the ground by `snapshot`, one of the followed
    mission, which `watch` has followed too. False on missing data: no time of its
    spawn or of the snapshot, records too old, or none of its aircraft in the
    snapshot. The last is no doubt for a flight that was stuck `before`: a despawn
    whose answer was lost has removed them."""
    oldest = oldest_read(snapshot)
    if not flight.launched or flight.launched_at is None or oldest is None:
        return False
    record = game.live
    names = set(record.name_map.flight_units(flight)) - record.dead
    units = [u for u in snapshot.units if u.name in names]
    if not units:
        return before
    if oldest < flight.launched_at + STUCK_AFTER and not (
        any(watch.taxied(u.name) for u in units)
        and watch.quiet(flight.departure, oldest)
    ):
        return False
    return not any(u.in_air for u in units) and any(
        u.name not in record.flown and u.name not in record.landed for u in units
    )


def astray(
    game: Game, flight: Flight, snapshot: LiveSnapshot, before: bool = False
) -> bool:
    """Whether the flight has left its route for good by `snapshot`, one of the
    followed mission. False on missing data (one of its aircraft that has not landed
    is not in the snapshot) and with a player in it. None of them there is no doubt
    for a flight that was astray `before`, as for `stuck`.

    The routes of the whole package count, since an escort goes where its flight does;
    the way to the divert field does too. So do those of the flights that have left the
    package, and all between the routes: the escort of an AWACS that is lost comes home
    straight from its station.
    """
    if not flight.launched:
        return False
    record = game.live
    names = set(record.name_map.flight_units(flight)) - record.dead
    units = [u for u in snapshot.units if u.name in names]
    if not units:
        return before
    flying = [u for u in units if u.in_air]
    if (
        not flying
        or names - record.landed - {u.name for u in flying}
        or any(u.player for u in units)
    ):
        return False
    package = flight.package
    waypoints = [w for f in package.flights for w in f.flight_plan.waypoints]
    routes = MultiPoint(
        [
            (w.position.x, w.position.y)
            for w in waypoints + package.past_waypoints
            if w.waypoint_type is not FlightWaypointType.BULLSEYE
        ]
    ).convex_hull
    return all(routes.distance(ShapelyPoint(u.x, u.y)) > ASTRAY.meters for u in flying)


def launched_as(flight: Flight, name: str, mission: tuple[str, int]) -> bool:
    """Whether the flight is still the group `name` of the mission (boot, session),
    and that still one the campaign follows."""
    verdict = flight.coalition.game.live.verdict_of(mission)
    return (
        verdict is not None
        and verdict.followed
        and flight.launched
        and flight.live_group_name == name
    )


def status_of(
    game: Game, flight: Flight, now: datetime | None
) -> Optional[FlightStatus]:
    """The flight's status at `now`: a launched flight's `live_status`, or
    `IN_FLIGHT` without one; for one whose start is at or before `now`,
    `UNABLE_TO_TAKE_OFF` when it is held and `WAITING_FOR_LANDED` when it waits for a
    plane that taxies in (`taxiin.waits`), but not on standby; otherwise none (no
    time, or a start time that cannot be computed, is none too)."""
    if flight.launched:
        return flight.live_status or FlightStatus.IN_FLIGHT
    if now is None:
        return None
    if held(game, flight, now):
        status = FlightStatus.UNABLE_TO_TAKE_OFF
    elif flight.package.standby_since is None and waits(game, flight, now):
        status = FlightStatus.WAITING_FOR_LANDED
    else:
        return None
    try:
        start = flight.flight_plan.startup_time()
    except Exception:
        return None
    return status if start <= now else None
