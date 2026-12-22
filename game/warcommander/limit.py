"""How many aircraft a side of a dynamic campaign has in use.

The limit (`commander_limit_blue`, `commander_limit_red`) is on a side's AI
aircraft in the air: whole packages, from the launch of their first flight until
each flight leaves the ATO (`aircraft_up`).

The shares are on what it has planned: waiting, on standby and flying, packages
planned by hand included (`aircraft_planned`). Defence is CAP and CAS, AWACS has
no share, all else is offence; escorts count with their package. A package that
is to take over a station counts once the one before it has left.

`earliest_tot` is the time over target of a package that is to go at once.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional, TYPE_CHECKING

from game.ato.flighttype import FlightType
from game.theater.player import Player
from game.warcommander.needs import NeedKind

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package


class Share(Enum):
    """What may hold how much of a side's limit, in percent."""

    DEFENCE = 50
    OFFENCE = 60


_DEFENCE_TASKS = frozenset({FlightType.BARCAP, FlightType.TARCAP, FlightType.CAS})


def limit_of(game: Game, player: Player) -> int:
    if player.is_blue:
        return game.settings.commander_limit_blue
    return game.settings.commander_limit_red


def aircraft_up(game: Game, player: Player, launching: Collection[Flight]) -> int:
    """The side's AI aircraft in the air or about to be. `launching` holds the
    flights on their way into the mission."""
    return sum(
        ai_aircraft(package)
        for package in game.coalition_for(player).ato.packages
        if has_begun(package, launching)
    )


def aircraft_planned(game: Game, player: Player, share: Share) -> int:
    """The side's AI aircraft that count towards the share."""
    return sum(
        ai_aircraft(package)
        for package in game.coalition_for(player).ato.packages
        if not package.takes_over and _package_share(package) is share
    )


def has_begun(package: Package, launching: Collection[Flight]) -> bool:
    """Whether a flight of the package is launched, or on its way."""
    return any(f.launched or f in launching for f in package.flights)


def ai_aircraft(package: Package) -> int:
    return sum(f.count - f.client_count for f in package.flights)


def earliest_tot(package: Package, now: datetime) -> datetime:
    """The earliest time over target with which no flight has to start before
    `now`.

    `Package.set_tot_asap` leaves out that some flights (SEAD sweeps, TARCAPs)
    are to be there minutes before the package: their start would have passed
    already, and they would soon be overdue and deleted.
    """
    package.set_tot_asap(now)
    start = min(flight.flight_plan.startup_time() for flight in package.flights)
    return package.time_over_target + max(now - start, timedelta())


def share_of(kind: NeedKind) -> Optional[Share]:
    """The share the kind's packages count towards; None for `AWACS`."""
    if kind is NeedKind.AWACS:
        return None
    if kind in (NeedKind.CAP, NeedKind.CAS):
        return Share.DEFENCE
    return Share.OFFENCE


def _package_share(package: Package) -> Optional[Share]:
    if package.need is not None:
        return share_of(package.need.kind)
    task = package.primary_task
    if task is FlightType.AEWC:
        return None
    return Share.DEFENCE if task in _DEFENCE_TASKS else Share.OFFENCE
