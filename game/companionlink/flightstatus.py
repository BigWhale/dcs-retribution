"""What a dynamic campaign's flight is doing in the live mission, as the ATO
shows it.

A plane leaving an airfield whose runway the running mission destroyed
(`game.live.cratered`, an airfield's death) is held: it is not launched,
whatever its start type (In flight included: its aircraft are based at the
closed field), it is never due nor overdue, and from its start time on its
status is `UNABLE_TO_TAKE_OFF` for the rest of that mission. Helicopters are
never held. A new mission of the campaign (Continue) empties `cratered`, so the
flight is no longer held, and overdue like any other.

A flight with no status here shows its waiting text (`Waiting For Start At
...`) until it launches.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import TYPE_CHECKING, Optional

from game.theater.controlpoint import Airfield

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight


class FlightStatus(Enum):
    UNABLE_TO_TAKE_OFF = "Unable to take off"
    ON_THE_GROUND = "On the ground"
    TAXIING = "Taxiing"
    IN_FLIGHT = "In Flight"


def held(game: Game, flight: Flight) -> bool:
    """Whether the flight is held: a plane, not launched, leaving an airfield
    whose runway the running mission destroyed."""
    departure = flight.departure
    return (
        not flight.unit_type.helicopter
        and not flight.launched
        and isinstance(departure, Airfield)
        and departure.name in game.live.cratered
    )


def status_of(
    game: Game, flight: Flight, now: datetime | None
) -> Optional[FlightStatus]:
    """The flight's status at `now`: `UNABLE_TO_TAKE_OFF` for a held flight
    whose start is at or before `now`, otherwise none (no time, or a start
    time that cannot be computed, is none too)."""
    if now is None or not held(game, flight):
        return None
    try:
        start = flight.flight_plan.startup_time()
    except Exception:
        return None
    if start <= now:
        return FlightStatus.UNABLE_TO_TAKE_OFF
    return None
