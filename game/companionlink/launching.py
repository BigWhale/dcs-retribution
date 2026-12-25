"""When a flight of the ATO is due in the live mission.

A dynamic campaign launches each flight of the blue and red ATO into the
running mission at its flight plan's Start time, when it enters the mission
and starts up (`FlightPlan.startup_time()`). The launcher asks every second; this module
answers which flights are due, from the ATO as it stands at that moment. A
flight whose start passed more than `OVERDUE_S` ago while nobody launched it is
overdue instead: it is never launched, and the campaign deletes it. A flight
held at a runway the running mission destroyed (`flightstatus.held`) is
neither due nor overdue: it stays in the ATO, not launched. So are the flights
of a commander's package on standby (`game.warcommander.limit`). A flight that had to
wait for a landed plane to park (`Flight.waited`, `game.companionlink.taxiin`), or
was held past its start until DCS had repaired the runway, stays
due from its start on, however late, and is never overdue.
"""

from __future__ import annotations

import logging
import weakref
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Iterator

from game.companionlink.flightstatus import held

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight

#: How long after its start a flight not launched is still due, in seconds.
OVERDUE_S = 120.0

#: Flights whose start time could not be computed, already logged once.
_untimed: weakref.WeakSet[Flight] = weakref.WeakSet()


def due_flights(
    game: Game,
    now: datetime | None,
    receiving: bool,
    in_progress: set[Flight],
    failed: set[Flight],
) -> list[Flight]:
    """The flights to launch at `now`, in start-time order.

    None unless the campaign is dynamic, the link is receiving, the running
    mission is the campaign's own (`game.live.following_own_mission`) and the
    mission's time is known. Otherwise every flight of both ATOs that is not
    launched, not being launched (`in_progress`), not failed, not held and not
    on standby, whose start time is `now` or earlier and at most `OVERDUE_S`
    before it, unless the flight had to wait. A flight whose start time cannot be computed is skipped.
    """
    if not game.dynamic_campaign or not receiving or now is None:
        return []
    if not game.live.following_own_mission:
        return []
    earliest = now - timedelta(seconds=OVERDUE_S)
    due: list[tuple[datetime, Flight]] = []
    for flight in _waiting(game, now, in_progress, failed):
        start = _start(flight)
        if start is None or start > now:
            continue
        if start >= earliest or flight.waited:
            due.append((start, flight))
    due.sort(key=lambda entry: entry[0])
    return [flight for _, flight in due]


def overdue_flights(
    game: Game,
    now: datetime | None,
    in_progress: set[Flight],
    failed: set[Flight],
) -> list[Flight]:
    """The flights whose start passed more than `OVERDUE_S` before `now`.

    Every flight of both ATOs, in ATO order, that is not launched, not being
    launched (`in_progress`), not failed, not held and not on standby. None
    unless the campaign is dynamic and the mission's time is known. A flight
    whose start time cannot be computed is skipped.
    """
    if not game.dynamic_campaign or now is None:
        return []
    earliest = now - timedelta(seconds=OVERDUE_S)
    overdue: list[Flight] = []
    for flight in _waiting(game, now, in_progress, failed):
        start = _start(flight)
        if start is not None and start < earliest and not flight.waited:
            overdue.append(flight)
    return overdue


def _waiting(
    game: Game, now: datetime, in_progress: set[Flight], failed: set[Flight]
) -> Iterator[Flight]:
    """The flights not launched, not being launched, not failed, not held at a
    destroyed runway at `now` and not of a package on standby."""
    for flight in _flights(game):
        if flight.launched or flight in in_progress or flight in failed:
            continue
        if not held(game, flight, now):
            yield flight


def _flights(game: Game) -> Iterator[Flight]:
    """The flights of both ATOs whose package is not on standby."""
    for coalition in (game.blue, game.red):
        for package in coalition.ato.packages:
            if package.standby_since is None:
                yield from package.flights


def _start(flight: Flight) -> datetime | None:
    try:
        return flight.flight_plan.startup_time()
    except Exception:
        if flight not in _untimed:
            _untimed.add(flight)
            logging.exception(f"No start time for {flight}; it is not launched")
        return None
