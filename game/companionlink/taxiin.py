"""The landed planes of the running mission that have not parked yet.

DCS gives a landing aircraft its stand at its touchdown and never changes it, and nobody
can tell which it is. When a flight is spawned on that stand meanwhile, both stand
still for good. Hence two rules, for airfields:

- **Wait** (`waits`): no flight is launched onto stands (Cold, Warm) at a field where a
  landed plane is still taxiing in, from its touchdown until it stands still on a
  stand or is gone, `TAXI_IN` at most. A package goes together: while none of its
  flights is launched, all of them wait for the field of each. Runway starts do not
  wait, but for a flight that has made way once.
- **Make way** (`in_the_way`): when a landed plane has stood still off the stands for
  `STANDS_STILL`, the flight that was launched after its touchdown and stands nearest
  to it, not further than `BLOCKS_WITHIN_M`, is to leave the mission. The launcher
  launches it again under the first rule.

The numbers are from 175 recorded landings: a taxi in that nothing blocked took 10
minutes at most and had no stop of over 100 s, and in all five blocked ones the flight
in the way was the nearest, 16 to 46 m from the plane that stood still.

`follow_landings` keeps the planes (`game.live.arrivals`) from the followed snapshots,
players' too; the event log tells a touchdown before an old snapshot does (`landed`).
Helicopters do not count: they need no taxiway.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional

from game.ato.starttype import StartType
from game.companionlink.parking import SPARE_MAX_SPEED, stands_on_slot
from game.companionlink.snapshot import oldest_read
from game.theater.controlpoint import Airfield, ControlPoint

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.companionlink.eventlog import LogPos
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit

#: Mission time from its touchdown after which a plane that has not parked keeps no
#: flight waiting any more: it may be broken down.
TAXI_IN = timedelta(minutes=15)
#: Mission time a landed plane stands still off the stands before a flight makes way.
STANDS_STILL = timedelta(minutes=2)
#: A flight further than this (m) from a plane that stands still is not in its way.
BLOCKS_WITHIN_M = 100.0
#: An aircraft on the ground this far (m) from where it stood has moved.
MOVED_M = 5.0
#: An aircraft on the ground within this (m) of an airfield is at that field.
FIELD_RADIUS_M = 5000.0


@dataclass
class Arrival:
    """A plane in the air, or landed and not parked yet."""

    #: Where it is; on the ground, where it was when it last moved.
    x: float
    y: float
    #: Its touchdown; None in the air.
    landed_at: Optional[datetime] = None
    #: On the ground: since when it stands there, or a flight last made way for it.
    still_since: Optional[datetime] = None


def follow_landings(game: Game, snapshot: LiveSnapshot) -> None:
    """Notes what the followed snapshot shows of the planes in the air and those
    landed."""
    now, read = snapshot.abs_time, oldest_read(snapshot)
    if now is None or read is None:
        return
    arrivals = game.live.arrivals
    planes = {u.name: u for u in snapshot.units if u.category == "plane"}
    for name in [n for n in arrivals if n not in planes or n in game.live.dead]:
        del arrivals[name]
    for name, u in planes.items():
        arrival = arrivals.get(name)
        if u.in_air:
            if arrival is None or arrival.landed_at is None or read > arrival.landed_at:
                arrivals[name] = Arrival(u.x, u.y)
            continue
        if arrival is None:
            continue
        if arrival.landed_at is None:
            arrival.landed_at = now
        field = field_at(game, u.x, u.y)
        if field is not None and _parked(field, u):
            del arrivals[name]
        elif (
            arrival.still_since is None
            or math.hypot(u.x - arrival.x, u.y - arrival.y) > MOVED_M
        ):
            arrival.x, arrival.y, arrival.still_since = u.x, u.y, now


def landed(
    game: Game, name: str, at: Optional[datetime], pos: Optional[LogPos]
) -> None:
    """The event log has the touchdown of a plane that the snapshots have in the
    air."""
    arrival = game.live.arrivals.get(name)
    if arrival is None or arrival.landed_at is not None or at is None:
        return
    arrival.landed_at = at
    if pos is not None:
        arrival.x, arrival.y = pos.x, pos.y


def waits(game: Game, flight: Flight, now: datetime) -> list[str]:
    """The planes still taxiing in that the flight, not launched, waits for."""
    package = [flight]
    if not any(f.launched for f in flight.package.flights):
        package = flight.package.flights
    fields = {f.departure for f in package if _takes_a_stand(f)}
    return [name for name, _, field in _taxiing_in(game, now) if field in fields]


def in_the_way(game: Game, snapshot: LiveSnapshot) -> Optional[tuple[Flight, str]]:
    """A flight that is to make way by the newest snapshot, and the landed plane it
    blocks; none twice, none with a player, and one at most each `STANDS_STILL` at a
    field."""
    now, read = snapshot.abs_time, oldest_read(snapshot)
    if now is None or read is None:
        return None
    units = {u.name: u for u in snapshot.units}
    for name, arrival, field in _taxiing_in(game, now):
        if arrival.still_since is None or read - arrival.still_since < STANDS_STILL:
            continue
        near = [
            (distance, flight)
            for flight in _launched_from(game, field)
            if flight.launched_at is not None
            and arrival.landed_at is not None
            and flight.launched_at > arrival.landed_at
            and (distance := _off(game, flight, field, units, arrival)) is not None
        ]
        if near:
            # Those that queue behind it, or beside it, get their turn after it.
            for _, other, there in _taxiing_in(game, now):
                if there is field:
                    other.still_since = now
            return min(near, key=lambda found: found[0])[1], name
    return None


def field_at(game: Game, x: float, y: float) -> Optional[Airfield]:
    """The airfield nearest to the place, if it is close enough."""
    distance, field = min(
        (
            (math.hypot(cp.position.x - x, cp.position.y - y), cp)
            for cp in game.theater.controlpoints
            if isinstance(cp, Airfield)
        ),
        key=lambda found: found[0],
        default=(math.inf, None),
    )
    return field if distance <= FIELD_RADIUS_M else None


def _taxiing_in(game: Game, now: datetime) -> Iterator[tuple[str, Arrival, Airfield]]:
    for name, arrival in game.live.arrivals.items():
        if arrival.landed_at is None or now - arrival.landed_at >= TAXI_IN:
            continue
        field = field_at(game, arrival.x, arrival.y)
        if field is not None:
            yield name, arrival, field


def _takes_a_stand(flight: Flight) -> bool:
    return (
        not flight.launched
        and not flight.unit_type.helicopter
        and isinstance(flight.departure, Airfield)
        and (flight.start_type in (StartType.COLD, StartType.WARM) or flight.made_way)
    )


def _parked(field: Airfield, u: LiveUnit) -> bool:
    return u.speed < SPARE_MAX_SPEED and stands_on_slot(field.airport, u)


def _launched_from(game: Game, field: ControlPoint) -> Iterator[Flight]:
    for ato in (game.blue.ato, game.red.ato):
        for package in ato.packages:
            for flight in package.flights:
                if flight.launched and flight.departure is field:
                    yield flight


def _off(
    game: Game,
    flight: Flight,
    field: Airfield,
    units: dict[str, LiveUnit],
    arrival: Arrival,
) -> Optional[float]:
    """How far the flight stands from the plane; None for one that is not to make way:
    it did before, has a player, or is not whole on its stands, or is too far off."""
    record = game.live
    names = record.name_map.flight_units(flight)
    if flight.made_way or flight.client_count or not names:
        return None
    distances = []
    for name in names:
        u = units.get(name)
        if (
            u is None
            or u.in_air
            or u.player
            or name in record.dead
            or name in record.flown
            or not _parked(field, u)
        ):
            return None
        distances.append(math.hypot(u.x - arrival.x, u.y - arrival.y))
    nearest = min(distances)
    return nearest if nearest <= BLOCKS_WITHIN_M else None
