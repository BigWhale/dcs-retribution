"""Who intercepts an incursion.

Of the CAPs on station the nearest within `REACH` that may be redirected (`may_redirect`)
goes. When there is none, a CAP that has the incursion within `ENEMY_WITHIN` fights it
already: it is the interception, and is left alone. Both are found by `find_cap`.
Without either, `plan_scramble` plans a flight from the nearest field within `REACH` that
has the aircraft and pilots. It starts on the runway, so that nothing has to taxi, and
knows the incursion's groups by their names in the mission (`Flight.intercepts`).
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime
from typing import Optional, TYPE_CHECKING

from game.ato.flight import Flight
from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.theater import Player
from game.utils import Distance, nautical_miles
from game.warcommander.contacts import Incursion
from game.warcommander.limit import earliest_tot
from game.warcommander.needs import NeedKind, is_main_flight, station_of
from game.warcommander.planner import (
    Planned,
    Size,
    ai_pilots_only,
    restore,
    side_name,
    squadron_books,
    take_apart,
)
from game.warcommander.redirect import ENEMY_WITHIN, may_redirect
from game.warcommander.warstate import Reason

if TYPE_CHECKING:
    from game import Game
    from game.companionlink.snapshot import LiveSnapshot
    from game.squadrons import Squadron

log = logging.getLogger("game.warcommander")

#: How many fighters each size has.
FIGHTERS = {Size.LIGHT: 2, Size.NORMAL: 2, Size.HEAVY: 4}

#: How far from the incursion a CAP or a field may be.
REACH = nautical_miles(100)


def find_cap(
    game: Game,
    player: Player,
    incursion: Incursion,
    snapshot: LiveSnapshot,
    now: datetime,
    launching: Collection[Flight],
) -> Optional[tuple[Package, bool]]:
    """The CAP that intercepts, and whether it is to be redirected for it. `launching`
    holds the flights on their way into the mission."""
    units = {u.name: u for u in snapshot.units if u.in_air}
    redirected, fighting = [], []
    for package in game.coalition_for(player).ato.packages:
        station = station_of(NeedKind.CAP, package)
        if station is None or not station[0] - station[1] <= now < station[0]:
            continue
        distances = [
            incursion.distance_to(units[name].x, units[name].y)
            for flight in package.flights
            if is_main_flight(flight, NeedKind.CAP) and flight not in launching
            for name in game.live.name_map.flight_units(flight)
            if name in units and name not in game.live.dead
        ]
        if not distances:
            continue
        distance = min(distances)
        if may_redirect(game, player, package, snapshot, now, launching):
            if distance <= REACH:
                redirected.append((distance, package))
        elif distance <= ENEMY_WITHIN:
            fighting.append((distance, package))
    found = redirected or fighting
    if not found:
        return None
    return min(found, key=lambda cap: cap[0])[1], bool(redirected)


def plan_scramble(
    game: Game, player: Player, incursion: Incursion, size: Size, now: datetime
) -> Planned:
    """Plans the package against the incursion, with AI pilots, to go at once. It is not
    in the ATO yet, its aircraft and pilots are claimed; without one the squadrons are as
    before, but for pilots recruited."""
    count = FIGHTERS[size]

    def distance(squadron: Squadron) -> Distance:
        field = squadron.location.position
        return incursion.distance_to(field.x, field.y)

    able = [
        squadron
        for squadron in game.coalition_for(player).air_wing.iter_squadrons()
        if distance(squadron) <= REACH
        and squadron.location.runway_is_operational()
        and squadron.aircraft.max_group_size >= count
        and squadron.can_auto_assign_mission(
            incursion.base, FlightType.BARCAP, count, heli=False, this_turn=True
        )
    ]
    if not able:
        return Planned(None, Reason.NO_AIRCRAFT)
    for squadron in sorted(able, key=distance):
        package = _plan(game, squadron, incursion, count, now)
        if package is not None:
            return Planned(package, None)
    return Planned(None, Reason.PLAN_FAILED)


def _plan(
    game: Game, squadron: Squadron, incursion: Incursion, count: int, now: datetime
) -> Optional[Package]:
    """The package with the squadron's fighters; None when it cannot be made."""
    books = squadron_books(squadron.coalition)
    package = Package(incursion.base, game.db.flights)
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
        flight.intercepts = incursion.groups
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
        side = side_name(squadron.player)
        why = f"Commander: {side}: no plan against {incursion.label}"
        if isinstance(ex, PlanningError):
            log.info(f"{why}: {ex}")
        else:
            log.exception(why)
        return None
