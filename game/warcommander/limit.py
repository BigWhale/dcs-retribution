"""How many aircraft a side of a dynamic campaign has in use.

The limit (`commander_limit_blue`, `commander_limit_red`) is on a side's AI
aircraft in the air (`aircraft_up`). A package counts from the launch of its first
flight, its flights still to come too; an aircraft counts until it is dead or its
flight leaves the ATO (`Flight.aircraft_in_use`), so one that landed counts until its
whole flight is over. The launcher asks `may_begin` for
each flight that is due. A package of the commander that does not fit goes on
standby as a whole (`Package.standby_since`): its flights are neither due nor
overdue. Once it fits, `release` lets it go at the earliest time from then on.
One on standby for `STANDBY` is `expired`, an interception at once: the commander
gives it up. Packages planned by hand, and those with a flight launched or on its
way, are never refused.

The shares are on what it has planned: waiting, on standby and flying, packages
planned by hand included (`aircraft_planned`). Defence is CAP, CAS and
interceptions, AWACS has no share, all else is offence; escorts count with their
package. A package that is to take over a station counts once the one before it
has left. The same packages without the split are what the side is committed to
(`aircraft_committed`).

`earliest_tot` is the time over target of a package that is to go at once.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional, TYPE_CHECKING

from game.ato.flighttype import FlightType
from game.ato.packageschedule import package_start_time
from game.companionlink.launching import OVERDUE_S
from game.settings import CommanderMode
from game.theater.player import Player
from game.warcommander.needs import SCRAMBLED, NeedKind, describe_package

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.warcommander.needs import Need

log = logging.getLogger("game.warcommander")

#: How long a package may be on standby.
STANDBY = timedelta(minutes=20)


class Share(Enum):
    """What may hold how much of a side's limit, in percent."""

    DEFENCE = 50
    OFFENCE = 60


_DEFENCE_TASKS = frozenset(
    {
        FlightType.BARCAP,
        FlightType.TARCAP,
        FlightType.INTERCEPTION,
        FlightType.CAS,
    }
)


def limit_of(game: Game, player: Player) -> int:
    if player.is_blue:
        return game.settings.commander_limit_blue
    return game.settings.commander_limit_red


def mode_of(game: Game, player: Player) -> CommanderMode:
    """Who commands the side."""
    if player.is_blue:
        return game.settings.commander_mode_blue
    return game.settings.commander_mode_red


def aircraft_up(game: Game, player: Player, launching: Collection[Flight]) -> int:
    """The side's AI aircraft in the air or about to be. `launching` holds the
    flights on their way into the mission."""
    return sum(
        ai_aircraft(package)
        for package in game.coalition_for(player).ato.packages
        if has_begun(package, launching)
    )


def may_begin(
    game: Game, flight: Flight, now: datetime, launching: Collection[Flight]
) -> bool:
    """Whether the flight, due at `now`, may be launched. If not, its package is
    on standby from now on."""
    package = flight.package
    if _is_exempt(package, launching):
        return True
    player = flight.blue
    up = aircraft_up(game, player, launching)
    size, limit = ai_aircraft(package), limit_of(game, player)
    if up + size <= limit:
        return True
    if package.standby_since is None:
        package.standby_since = now
        log.info(
            f"Commander: {_describe(package)} on standby: its {size} aircraft and "
            f"the {up} in the air are over the limit of {limit}"
        )
    return False


def release(
    game: Game,
    player: Player,
    now: datetime,
    launching: Collection[Flight],
    left_alone: Collection[Package] = (),
    retrying: Collection[Flight] = (),
) -> list[Package]:
    """Ends the standby of the side's packages that fit under the limit now, in
    the fixed order (that of the newest pass), but for those `left_alone`.

    A package released is due at once, but launched only at the launcher's next
    checks: until then its aircraft are counted here as those of every package
    that is due, or that has a flight in `retrying` (its launch failed and is to
    be tried again).
    """
    packages = game.coalition_for(player).ato.packages
    standby = [
        p
        for p in packages
        if p.standby_since is not None and not any(p is other for other in left_alone)
    ]
    if not standby:
        return []
    ranks = {s.need.key: n for n, s in enumerate(game.war.side(player).statuses)}

    def rank(package: Package) -> int:
        return ranks[package.need] if package.need in ranks else len(ranks)

    standby.sort(key=rank)
    limit = limit_of(game, player)
    up = _up_or_due(game, player, now, launching, retrying)
    released = []
    for package in standby:
        size = ai_aircraft(package)
        if not _is_exempt(package, launching) and up + size > limit:
            continue
        if not has_begun(package, launching):
            up += size
        why = f"with its {size} aircraft {up} of {limit} are in the air"
        end_standby(package, now, why)
        released.append(package)
    return released


def room_now(
    game: Game, player: Player, now: datetime, launching: Collection[Flight]
) -> int:
    """How many aircraft the side may launch at once."""
    return limit_of(game, player) - _up_or_due(game, player, now, launching)


def _up_or_due(
    game: Game,
    player: Player,
    now: datetime,
    launching: Collection[Flight],
    retrying: Collection[Flight] = (),
) -> int:
    """The side's AI aircraft in the air or launched next (`release`)."""
    return aircraft_up(game, player, launching) + sum(
        ai_aircraft(p)
        for p in game.coalition_for(player).ato.packages
        if not has_begun(p, launching)
        and p.standby_since is None
        and (_is_due(p, now) or any(f in retrying for f in p.flights))
    )


def expired(game: Game, player: Player, now: datetime) -> list[Package]:
    """The side's packages of the commander that have been on standby for
    `STANDBY`, and those of `SCRAMBLED` kinds on standby."""
    return [
        package
        for package in game.coalition_for(player).ato.packages
        if package.standby_since is not None
        and package.need is not None
        and not has_begun(package, ())
        and (package.need.kind in SCRAMBLED or package.standby_since + STANDBY <= now)
    ]


def end_standby(package: Package, now: datetime, why: str) -> None:
    """The package goes as early as it can from `now` on."""
    package.time_over_target = earliest_tot(package, now)
    package.standby_since = None
    log.info(
        f"Commander: {_describe(package)} released: {why}: TOT "
        f"{package.time_over_target:%H:%M:%S}"
    )


def aircraft_planned(game: Game, player: Player, share: Share) -> int:
    """The side's AI aircraft that count towards the share."""
    return sum(
        ai_aircraft(package)
        for package in game.coalition_for(player).ato.packages
        if not package.takes_over and _package_share(package) is share
    )


def aircraft_committed(game: Game, player: Player) -> int:
    """The side's AI aircraft that wait, are on standby or fly, those of packages
    planned by hand too."""
    return sum(
        ai_aircraft(package)
        for package in game.coalition_for(player).ato.packages
        if not package.takes_over
    )


def room_for(game: Game, player: Player, need: Need) -> int:
    """How many aircraft a package for the need may have under a general, whose
    waiting packages count too. One that is to take over a station counts only once
    the one before it has left."""
    limit = limit_of(game, player)
    committed = aircraft_committed(game, player)
    if need.on_station_until is None:
        return limit - committed
    return limit if committed <= limit else 0


def has_begun(package: Package, launching: Collection[Flight]) -> bool:
    """Whether a flight of the package is launched, or on its way, or was
    launched before it left the ATO."""
    return package.begun or any(f.launched or f in launching for f in package.flights)


def ai_aircraft(package: Package) -> int:
    """The package's AI aircraft, without the dead ones of its launched flights."""
    return sum(f.aircraft_in_use(ai_only=True) for f in package.flights)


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
    if kind in SCRAMBLED or kind in (NeedKind.CAP, NeedKind.CAS):
        return Share.DEFENCE
    return Share.OFFENCE


def _is_exempt(package: Package, launching: Collection[Flight]) -> bool:
    """Whether the package goes whatever the limit says."""
    return package.need is None or has_begun(package, launching)


def _is_due(package: Package, now: datetime) -> bool:
    """Whether the launcher is about to launch the package's first flight."""
    start = package_start_time(package)
    return start is not None and timedelta() <= now - start <= timedelta(
        seconds=OVERDUE_S
    )


def _describe(package: Package) -> str:
    side = "blue" if package.flights[0].blue.is_blue else "red"
    if package.need is not None:
        return f"{side}: {describe_package(package, package.need)}"
    return f"{side}: {package.package_description} {package.target.name}"


def _package_share(package: Package) -> Optional[Share]:
    if package.need is not None:
        return share_of(package.need.kind)
    task = package.primary_task
    if task is FlightType.AEWC:
        return None
    return Share.DEFENCE if task in _DEFENCE_TASKS else Share.OFFENCE
