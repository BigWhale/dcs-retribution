"""What a dynamic campaign's flight is doing in the live mission, as the ATO
shows it.

A plane leaving an airfield whose runway the running mission destroyed
(`game.live.cratered`, an airfield's death) is held: it is not launched,
whatever its start type (In flight included: its aircraft are based at the
closed field), it is never due nor overdue, and from its start time on its
status is `UNABLE_TO_TAKE_OFF` for the rest of that mission. Helicopters are
never held. A new mission of the campaign (Continue) empties `cratered`, so the
flight is no longer held, and overdue like any other.

A launched flight's status (`Flight.live_status`) follows its aircraft. At the
spawn it is its start type's (`start_status`): a ground start is
`ON_THE_GROUND`, an air start `IN_FLIGHT`. Each followed snapshot then counts
the flight's living units in it (mapped in `game.live.name_map`, not in
`game.live.dead`): in the air is `IN_FLIGHT`, on the ground above
`TAXI_SPEED_MS` `TAXIING`, at or below it `ON_THE_GROUND`. The flight takes the
status more than half of those units have; a tie, no majority, or none of its
units in the snapshot keeps the status it had (`update_statuses`). A launched
flight without one (adopted by a pick-up, before a snapshot) is `IN_FLIGHT`.

A launched flight is stuck (`stuck`) when a snapshot from `STUCK_AFTER` after its
spawn or later has none of its aircraft in the air and one on the ground that never
was: the taxiways are jammed, most likely.

A flight with no status here shows its waiting text (`Waiting For Start At
...`) until it launches.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Optional

from game.ato.starttype import StartType
from game.theater.controlpoint import Airfield, ControlPoint

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit

#: A unit on the ground above this speed (m/s) is taxiing: above a walking
#: pace, below any taxi speed.
TAXI_SPEED_MS = 2.0
#: Mission time from its spawn within which a flight takes off, or is stuck.
STUCK_AFTER = timedelta(minutes=25)


class FlightStatus(Enum):
    UNABLE_TO_TAKE_OFF = "Unable to take off"
    ON_THE_GROUND = "On the ground"
    TAXIING = "Taxiing"
    IN_FLIGHT = "In Flight"


def runway_destroyed(game: Game, control_point: ControlPoint) -> bool:
    """Whether the control point is an airfield whose runway the running
    mission destroyed."""
    return (
        isinstance(control_point, Airfield) and control_point.name in game.live.cratered
    )


def held(game: Game, flight: Flight) -> bool:
    """Whether the flight is held: a plane, not launched, leaving an airfield
    whose runway the running mission destroyed."""
    return (
        not flight.unit_type.helicopter
        and not flight.launched
        and runway_destroyed(game, flight.departure)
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
    (`Package.flown`)."""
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


def stuck(
    game: Game, flight: Flight, snapshot: LiveSnapshot, before: bool = False
) -> bool:
    """Whether the flight is stuck on the ground by `snapshot`, one of the followed
    mission. False on missing data: no time of its spawn, a snapshot with a record
    older than `STUCK_AFTER` after it, or none of its aircraft in the snapshot. The
    last is no doubt for a flight that was stuck `before`: a despawn whose answer was
    lost has removed them."""
    if (
        not flight.launched
        or flight.launched_at is None
        or snapshot.abs_time is None
        or snapshot.abs_time
        - timedelta(seconds=snapshot.model_time - snapshot.read_since)
        < flight.launched_at + STUCK_AFTER
    ):
        return False
    record = game.live
    names = set(record.name_map.flight_units(flight)) - record.dead
    units = [u for u in snapshot.units if u.name in names]
    if not units:
        return before
    return not any(u.in_air for u in units) and any(
        u.name not in record.flown and u.name not in record.landed for u in units
    )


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
    `IN_FLIGHT` without one; `UNABLE_TO_TAKE_OFF` for a held flight whose
    start is at or before `now`; otherwise none (no time, or a start time that
    cannot be computed, is none too)."""
    if flight.launched:
        return flight.live_status or FlightStatus.IN_FLIGHT
    if now is None or not held(game, flight):
        return None
    try:
        start = flight.flight_plan.startup_time()
    except Exception:
        return None
    if start <= now:
        return FlightStatus.UNABLE_TO_TAKE_OFF
    return None
