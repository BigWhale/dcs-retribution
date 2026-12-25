"""One pass of a dynamic campaign's commander for one side.

A pass (`run_pass`) looks at what the side needs and plans packages for it, at
most `MAX_ADDED`. It changes the ATO only through an `AtoPort`, and at once: a
package it cancels frees its aircraft before the next need is tried. It does not
ask whether the side's commander is switched on; its caller does.

First the needs whose package has left the ATO start to wait (`COOLDOWN`), and
the commander's waiting packages whose need is gone are cancelled. Then each
need that no package covers goes through the rules, in the fixed order
(`in_order`): forbidden, waiting, blocked, queue full; then its package is
planned; then its size is held against the limit and the share. The first rule
that fails is the need's reason. A package refused after it was planned gives
its aircraft back.

`CAP`, `AWACS`, `CAS` and pinned needs that find the queue full or no aircraft
may push out one of the commander's waiting offence packages, the lowest-ranked
that will do: its aircraft and pilots are lent to the plan (`_plan_pushing`), and
it is cancelled only once the need's package is planned and within the limit and
the share. A package of a need ranked above the one that pushes, which only a pin
can bring about, stays.

A package that is to take over a station counts towards neither the queue nor a
share, so its need never finds the queue full, and is refused for the share only
when more than that is in use already.

An offence need that is refused for the share, though its package fits an empty
one, holds the places that come free: no need below it is planned, or small
packages would take each place before there are enough. The side holds places for
`HOLD`, whichever needs that helps, then lets go for as long.

Packages are planned by `PackagePlanner`. SEAD flights that a package can do without
stay as far as the limit and the share have room. An `AWACS` flies without its
escort when no fighters are left for it, or when it would take those of a `CAP` that
is due (`_spare_fighters`).

A staff pass is for a side whose general gives the orders. It cancels the waiting
packages whose need is gone, ends the handovers of reliefs that have nobody to
relieve, and plans `AWACS`; every other open need is `NOT_ORDERED`. No need waits for
it, none starts to, and it pushes no package out. An attack that is over covers its
need no more (`Package.attack_over`).

Packages planned by hand (`Package.need` is None) are counted and cover needs,
but are never changed; neither is a package with a flight launched or on its
way. A pass leaves a general's interceptions alone too, for which it finds
no need. The fixed order knows no `FINISH`: it plans none, and of those a general left
waiting it pushes none out, but cancels one whose site is crippled no more or gone.
"""

from __future__ import annotations

import logging
import math
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Protocol, TYPE_CHECKING

from game.ato.flighttype import FlightType
from game.ato.packageschedule import package_start_time
from game.squadrons import Pilot
from game.theater import Airfield, ControlPoint, MissionTarget, OffMapSpawn, Player
from game.warcommander.limit import (
    Share,
    ai_aircraft,
    aircraft_planned,
    earliest_tot,
    end_standby,
    has_begun,
    limit_of,
    share_of,
)
from game.warcommander.needs import (
    CAP_SIZE,
    SCRAMBLED,
    STATIONS,
    Need,
    NeedKey,
    NeedKind,
    covers,
    describe_package,
    find_needs,
    relieves,
)
from game.warcommander.planner import (
    REFUSALS,
    PackagePlanner,
    SquadronBook,
    describe,
    drop_sead,
    restore,
    side_name,
    squadron_books,
    take_apart,
)
from game.warcommander.warstate import NeedStatus, Reason, escort_name

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package

log = logging.getLogger("game.warcommander")

#: The most packages one pass adds.
MAX_ADDED = 4
#: The most packages of the commander that wait at a time, those that take over
#: a station not counted.
QUEUE_SIZE = 4
#: How long a need waits after its package is over or could not be planned.
COOLDOWN = timedelta(minutes=10)
#: How long offence holds its free places for a big package, and how long it then
#: does not.
HOLD = timedelta(minutes=30)

#: The kinds that may push out a waiting offence package, as pinned needs may.
_PUSHING = STATIONS | {NeedKind.CAS}

#: The kinds' place in the fixed order. `DEAD` on a site that blocks nothing comes last
#: (`in_order`), and a site's `FINISH` stands beside its `DEAD`; `ANTISHIP` keeps its
#: place, whether the ships block something or not.
_RANKS = {
    NeedKind.AWACS: 1,
    NeedKind.CAP: 2,
    NeedKind.CAS: 3,
    NeedKind.CONVOY: 4,
    NeedKind.SHIPPING: 4,
    NeedKind.DEAD: 5,
    NeedKind.FINISH: 5,
    NeedKind.ARMOR: 6,
    NeedKind.RUNWAY: 7,
    NeedKind.STRIKE: 8,
    NeedKind.ANTISHIP: 9,
}
_LAST_RANK = 10


class AtoPort(Protocol):
    """How a pass changes the side's ATO."""

    def add(self, package: Package) -> None: ...

    def may_change(self, package: Package) -> bool:
        """Whether the package's time may be moved now; False while it is open in
        a dialog."""

    def cancel(self, package: Package) -> bool:
        """Removes the package, its aircraft and pilots free in their squadrons
        again; False when it is left alone (open in a dialog).

        It may be called while another package has its aircraft but is not in the
        ATO yet. So give back what the cancelled package held, no more, and do not
        recount the squadrons from the ATO.
        """


@dataclass(frozen=True)
class PassResult:
    added: list[Package] = field(default_factory=list)
    cancelled: list[Package] = field(default_factory=list)


def run_pass(
    game: Game,
    player: Player,
    now: datetime,
    ato: AtoPort,
    launching: Collection[Flight],
    why: str = "regular",
    staff: bool = False,
) -> PassResult:
    """Plans for the side's needs at `now`. `launching` holds the flights on
    their way into the mission; `why` says in the log why there is a pass. With
    `staff` it is a staff pass, under a general."""
    started = time.perf_counter()
    decision = _Pass(game, player, now, ato, launching, staff)
    decision.run()
    ms = (time.perf_counter() - started) * 1000
    result = decision.result
    states = Counter(_state(status) for status in decision.side.statuses)
    log.info(
        f"Commander: {side_name(player)} {'staff ' if staff else ''}pass ({why}), "
        f"{len(decision.needs)} needs "
        f"({', '.join(f'{count} {state}' for state, count in states.items())}), "
        f"{len(result.added)} added, {len(result.cancelled)} cancelled, {ms:.0f} ms"
    )
    return result


def add_package(
    game: Game, player: Player, ato: AtoPort, package: Package, need: Need
) -> None:
    """Puts the package planned for the need into the ATO, as the commander's."""
    package.need = need.key
    ato.add(package)
    game.war.side(player).packages[need.key] = package
    flights = ", ".join(
        f"{f.flight_type} {f.count} x {f.unit_type}" for f in package.flights
    )
    log.info(
        f"Commander: {side_name(player)}: added "
        f"{describe_package(package, need.key)}: {flights}, "
        f"TOT {package.time_over_target:%H:%M:%S}"
    )


def end_handovers(
    game: Game,
    player: Player,
    now: datetime,
    ato: AtoPort,
    needs: Collection[Need],
    launching: Collection[Flight],
) -> None:
    """Packages planned to take over a station no longer do once nobody is there to
    relieve. When that one was lost early or sent elsewhere, a waiting package of the
    commander goes at once instead of at the time it would have left. One that may not
    be changed now is left to a later pass."""
    packages = game.coalition_for(player).ato.packages
    for package in packages:
        if not package.takes_over or not ato.may_change(package):
            continue
        package.takes_over = any(
            relieves(package, need, packages, now)
            for need in needs
            if need.key.kind in STATIONS and covers(package, need)
        )
        if package.takes_over or package.need is None:
            continue
        if not has_begun(package, launching):
            planned = package.time_over_target
            package.time_over_target = min(planned, earliest_tot(package, now))
            if package.time_over_target < planned:
                log.info(
                    f"Commander: {side_name(player)}: {package.need.kind.name} "
                    f"{package.target.name} goes at once, the one before it is "
                    f"gone: TOT {package.time_over_target:%H:%M:%S}"
                )


def cancel_package(
    game: Game, player: Player, ato: AtoPort, package: Package, why: str
) -> bool:
    """Cancels a waiting package of the commander, so its need does not wait; False
    when it is left alone."""
    key = package.need
    assert key is not None
    if not ato.cancel(package):
        return False
    packages = game.war.side(player).packages
    if packages.get(key) is package:
        del packages[key]
    log.info(
        f"Commander: {side_name(player)}: cancelled "
        f"{describe_package(package, key)}: {why}"
    )
    return True


def hand_over(player: Player, package: Package, now: datetime) -> None:
    """The commander's package is the user's, who edited it, from now on: as one
    planned by hand, it is neither cancelled nor held to the limit any more.

    On standby, it goes at the time the user gave it, or at once if its start has
    passed. It stays in `SideWar.packages`, so that its need waits once it has left
    the ATO.
    """
    key = package.need
    if key is None:
        return
    if package.standby_since is not None:
        start = package_start_time(package)
        if start is not None and start < now:
            end_standby(package, now, "the user edited it")
        package.standby_since = None
    package.need = None
    log.info(
        f"Commander: {side_name(player)}: {describe_package(package, key)} is the "
        "user's now: they edited it"
    )


class _Pass:
    def __init__(
        self,
        game: Game,
        player: Player,
        now: datetime,
        ato: AtoPort,
        launching: Collection[Flight],
        staff: bool,
    ) -> None:
        self.game = game
        self.player = player
        self.now = now
        self.ato = ato
        self.launching = launching
        self.staff = staff
        self.coalition = game.coalition_for(player)
        self.side = game.war.side(player)
        self.limit = limit_of(game, player)
        self.result = PassResult()
        #: In the fixed order.
        self.needs: list[Need] = []
        self.planner = PackagePlanner(game, player, now)
        #: The escorts that the first plan of a need found no aircraft for; of its
        #: tries with one SEAD flight or another, the fewest.
        self._missing: dict[NeedKey, tuple[FlightType, ...]] = {}
        #: The needs still to come are refused: places are held for one above.
        #: They are all offence, not pinned, by the fixed order.
        self._holding = False

    @property
    def packages(self) -> list[Package]:
        return self.coalition.ato.packages

    def run(self) -> None:
        self._start_cooldowns()
        found = find_needs(self.game, self.player, self.now, reattack=self.staff)
        keys = {need.key for need in found}
        if not self.staff:
            found = [need for need in found if need.key.kind is not NeedKind.FINISH]
        self.needs = in_order(self.game, self.player, found, self.side.pins)
        end_handovers(
            self.game, self.player, self.now, self.ato, self.needs, self.launching
        )
        for package in self._waiting():
            assert package.need is not None
            if package.need not in keys and package.need.kind not in SCRAMBLED:
                self._cancel(package, "its need is gone")
        self.side.statuses = [self._decide(need) for need in self.needs]

    def _start_cooldowns(self) -> None:
        """The needs whose package has left the ATO, or has no flight left (the user
        cancelled them all), wait, but not in a staff pass; those whose wait is over
        are forgotten."""
        side = self.side
        for key, until in list(side.cooldowns.items()):
            if until <= self.now:
                del side.cooldowns[key]
        in_ato = {id(package) for package in self.packages}
        for key, package in list(side.packages.items()):
            if package.flights and id(package) in in_ato:
                continue
            del side.packages[key]
            if self.staff:
                continue
            if key.kind not in STATIONS or not package.came_home:
                side.cooldowns[key] = self.now + COOLDOWN

    def _decide(self, need: Need) -> NeedStatus:
        """The need's status, its package planned and in the ATO if it may have
        one."""
        pinned = need.key in self.side.pins
        if need.cover is not None:
            return NeedStatus(need, need.cover, None, pinned)

        reason = self._refused_unplanned(need)
        if reason is None and self._holding:
            reason = Reason.SHARE
        if reason is None and len(self.result.added) >= MAX_ADDED:
            reason = Reason.QUEUE if self._queue_full_for(need) else None
            return NeedStatus(need, None, reason, pinned)
        if reason is not None:
            return NeedStatus(need, None, reason, pinned)

        package: Optional[Package]
        if self.staff:
            package, reason = self._attempt(need, pinned)
        elif pinned or need.key.kind in _PUSHING:
            package, reason = self._plan_pushing(need, pinned)
        elif self._queue_full_for(need):
            package, reason = None, Reason.QUEUE
        else:
            package, reason = self._attempt(need, pinned)
        if reason in REFUSALS.values() and not self.staff:
            self.side.cooldowns[need.key] = self.now + COOLDOWN
        if package is not None:
            self._add(package, need)
        missing = self._missing[need.key] if reason is Reason.NO_ESCORT else ()
        return NeedStatus(need, package, reason, pinned, missing)

    def _refused_unplanned(self, need: Need) -> Optional[Reason]:
        """The first of the rules that no change to the ATO in this pass can
        satisfy."""
        side = self.side
        if side.forbids(need.key):
            return Reason.FORBIDDEN
        if need.key in side.cooldowns and not self.staff:
            return Reason.COOLDOWN
        if need.blocked_by:
            return Reason.BLOCKED
        if self.staff and need.key.kind is not NeedKind.AWACS:
            return Reason.NOT_ORDERED
        return None

    def _plan_pushing(
        self, need: Need, pinned: bool
    ) -> tuple[Optional[Package], Optional[Reason]]:
        """As `_attempt`, for a need that may push out a waiting package.

        One that found the queue full and pushed nothing out is refused for
        that, whatever its planning said.
        """
        queue_full = self._queue_full_for(need)
        below = self._below(need)
        if queue_full and not below:
            return None, Reason.QUEUE

        books = squadron_books(self.coalition)
        package, reason = self._attempt(need, pinned)
        if package is not None:
            if not queue_full or self._replace(below, package, need, books):
                return package, None
        elif reason is Reason.NO_AIRCRAFT or (
            queue_full and reason is Reason.NO_ESCORT
        ):
            for other in below:
                if not self._has_use_for(need, other):
                    continue
                _lend_aircraft(other)
                package, _ = self._attempt(need, pinned)
                if package is None:
                    restore(books)
                elif self._replace([other], package, need, books):
                    return package, None
        return None, Reason.QUEUE if queue_full else reason

    def _replace(
        self,
        waiting: list[Package],
        package: Package,
        need: Need,
        books: list[SquadronBook],
    ) -> bool:
        """Cancels the first of the waiting packages that is not left alone, in
        favour of the need's package. When all are, that one is taken apart and
        False returned.

        The squadrons go back to `books`, as they were before it was planned, so
        that the cancelled package gives back its aircraft and pilots, lent or
        not, exactly once; then the new one claims what it holds.
        """
        restore(books)
        for other in waiting:
            if self._cancel(other, f"makes room for {describe(need)}"):
                _claim_aircraft(package)
                for uncovered in self.needs:
                    if uncovered.cover is other:
                        uncovered.cover = next(
                            (p for p in self.packages if covers(p, uncovered)), None
                        )
                return True
        take_apart(package)
        restore(books)
        return False

    def _has_use_for(self, need: Need, package: Package) -> bool:
        """Whether a squadron of the package flies any task proposed for the
        need. Planning finds out the rest."""
        return any(
            flight.squadron.can_auto_assign(proposed.task)
            for flight in package.flights
            for proposed in self.planner.proposals(need)[0]
        )

    def _attempt(
        self, need: Need, pinned: bool
    ) -> tuple[Optional[Package], Optional[Reason]]:
        """The need's package, not in the ATO yet, or why there is none; then
        none of its aircraft stay claimed."""

        def trim(package: Package) -> None:
            if need.key.kind is NeedKind.AWACS:
                self._spare_fighters(package)
            else:
                drop_sead(
                    package,
                    lambda p: self._over(need, ai_aircraft(p), pinned) is None,
                )

        planned = self.planner.plan(need, self.planner.proposals(need), trim)
        package, reason = planned.package, planned.reason
        if package is None:
            self._missing.setdefault(need.key, planned.missing)
        else:
            size = ai_aircraft(package)
            reason = self._over(need, size, pinned)
            if reason is Reason.SHARE:
                self._hold_places(need, size)
            if reason is not None:
                take_apart(package)
                package = None
        return package, reason

    def _over(
        self, need: Need, size: int, pinned: bool, ahead: int = 0
    ) -> Optional[Reason]:
        """Whether a package of so many aircraft is over the limit, or puts the
        need's share over, with so many `ahead` of it that are not planned yet."""
        if size > self.limit:
            return Reason.TOO_BIG
        share = share_of(need.key.kind)
        if share is None or pinned:
            return None
        held = aircraft_planned(self.game, self.player, share) + ahead
        if need.on_station_until is None:
            held += size
        if 100 * held <= share.value * self.limit:
            return None
        return Reason.SHARE

    def _hold_places(self, need: Need, size: int) -> None:
        """Offence holds its free places for a package that fits its empty share."""
        share = share_of(need.key.kind)
        if share is Share.OFFENCE and 100 * size <= share.value * self.limit:
            self._holding = self._may_hold()

    def _may_hold(self) -> bool:
        """Whether places may be held now; starts the time when none runs."""
        since = self.side.holding_since
        if since is None or self.now >= since + 2 * HOLD:
            since = self.side.holding_since = self.now
        return self.now < since + HOLD

    def _spare_fighters(self, package: Package) -> None:
        """Takes the escort off an AWACS's package when fighters are short: its
        squadron flies CAPs too, and fewer pairs are left than there are CAPs due.

        A CAP is due while nothing covers it and defence has a place for it after those
        before it, also one that waits because no aircraft were found or its last
        package was lost.
        """
        planned = {added.need for added in self.result.added}
        due = ahead = 0
        for need in self.needs:
            if (
                need.key.kind is NeedKind.CAP
                and need.cover is None
                and need.key not in planned
                and not self.side.forbids(need.key)
                and self._over(need, CAP_SIZE, need.key in self.side.pins, ahead)
                is None
            ):
                due += 1
                if need.on_station_until is None:
                    ahead += CAP_SIZE
        pairs = sum(
            squadron.untasked_aircraft // CAP_SIZE
            for squadron in self.coalition.air_wing.iter_squadrons()
            if squadron.can_auto_assign(FlightType.BARCAP)
        )
        if pairs >= due:
            return
        for flight in list(package.flights):
            if flight.flight_type is FlightType.ESCORT and (
                flight.squadron.can_auto_assign(FlightType.BARCAP)
            ):
                package.remove_flight(flight)

    def _add(self, package: Package, need: Need) -> None:
        add_package(self.game, self.player, self.ato, package, need)
        self.result.added.append(package)

    def _cancel(self, package: Package, why: str) -> bool:
        if not cancel_package(self.game, self.player, self.ato, package, why):
            return False
        self.result.cancelled.append(package)
        return True

    def _below(self, need: Need) -> list[Package]:
        """The waiting offence packages ranked below the need, the lowest
        first."""
        ranks = {n.key: rank for rank, n in enumerate(self.needs)}
        below = [
            (ranks[package.need], package)
            for package in self._waiting()
            if package.need in ranks
            and ranks[package.need] > ranks[need.key]
            and share_of(package.need.kind) is Share.OFFENCE
        ]
        below.sort(key=lambda entry: entry[0], reverse=True)
        return [package for _, package in below]

    def _waiting(self) -> list[Package]:
        """The commander's packages of which no flight is launched or on its
        way; those on standby too."""
        return [
            package
            for package in self.packages
            if package.need is not None and not has_begun(package, self.launching)
        ]

    def _queue_full_for(self, need: Need) -> bool:
        """Whether the queue has no place for the need's package; one that will
        take over a station needs none."""
        if need.on_station_until is not None:
            return False
        waiting = sum(not package.takes_over for package in self._waiting())
        return waiting >= QUEUE_SIZE


def _lend_aircraft(package: Package) -> None:
    """Frees the aircraft and pilots of a package that keeps them, until
    `restore`."""
    for flight in package.flights:
        flight.squadron.claim_inventory(-flight.count)
        flight.squadron.return_pilots(_pilots(flight))


def _claim_aircraft(package: Package) -> None:
    """Has the squadrons count the package's aircraft and pilots as taken."""
    for flight in package.flights:
        flight.squadron.claim_inventory(flight.count)
        # By identity: pilots of one name are equal.
        taken = {id(pilot) for pilot in _pilots(flight)}
        flight.squadron.available_pilots = [
            pilot
            for pilot in flight.squadron.available_pilots
            if id(pilot) not in taken
        ]


def _pilots(flight: Flight) -> list[Pilot]:
    return [pilot for pilot in flight.roster.iter_pilots() if pilot is not None]


def in_order(
    game: Game, player: Player, needs: list[Need], pins: list[NeedKey]
) -> list[Need]:
    """The needs in the fixed order: the pinned ones, the oldest pin first, then
    by kind. Within a kind the carriers' `CAP` and the `DEAD` that opens most
    needs come first; then the need nearest to a friendly base (a base's `CAP`:
    to an enemy airfield), then by name."""
    bases = [
        cp
        for cp in game.theater.control_points_for(player)
        if not isinstance(cp, OffMapSpawn)
    ]
    enemy_airfields: list[ControlPoint] = [
        cp
        for cp in game.theater.control_points_for(player.opponent)
        if isinstance(cp, Airfield)
    ]
    pinned = {key: place for place, key in enumerate(pins)}

    def place(need: Need) -> tuple[int, int, float, str]:
        kind, target = need.key.kind, need.target
        rank, first, near = _RANKS[kind], 0, bases
        if kind is NeedKind.CAP and not _is_fleet(target):
            first, near = 1, enemy_airfields
        elif kind in (NeedKind.DEAD, NeedKind.FINISH):
            first = -len(need.opens)
            if not need.opens:
                rank = _LAST_RANK
        if need.key in pinned:
            rank, first = 0, pinned[need.key]
        distance = min((target.distance_to(cp) for cp in near), default=math.inf)
        return rank, first, distance, target.name

    return sorted(needs, key=place)


def _is_fleet(target: MissionTarget) -> bool:
    return isinstance(target, ControlPoint) and target.is_fleet


def _state(status: NeedStatus) -> str:
    if status.package is not None:
        return "covered"
    if status.reason is Reason.NO_ESCORT:
        return f"NO_ESCORT ({' and '.join(map(escort_name, status.missing))})"
    if status.reason is not None:
        return status.reason.name
    return "open"
