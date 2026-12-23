"""One pass of a dynamic campaign's commander for one side.

A pass (`run_pass`) looks at what the side needs and plans packages for it, at
most `MAX_ADDED`. It changes the ATO only through an `AtoPort`, and at once: a
package it cancels frees its aircraft before the next need is tried. It does not
ask whether the side's commander is switched on; its caller does.

First the needs whose package has left the ATO start to wait (`COOLDOWN`), and
the commander's waiting packages whose need is gone are cancelled. Then each
need that no package covers goes through the rules, in the fixed order
(`_in_order`): forbidden, waiting, blocked, queue full; then its package is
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

Of the SEAD flights proposed for a package only one is required, the first of
`_SEAD` that can fly now; the others come with it when aircraft are left, as far as
the limit and the share have room. An `AWACS` flies without its escort when no
fighters are left for it, or when it would take those of a `CAP` that is due
(`_spare_fighters`).

Packages planned by hand (`Package.need` is None) are counted and cover needs,
but are never changed; neither is a package with a flight launched or on its
way.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Protocol, TYPE_CHECKING

from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.ato.packageschedule import package_start_time
from game.commander.missionproposals import (
    EscortType,
    ProposedFlight,
    ProposedMission,
)
from game.commander.packagefulfiller import PackageFulfiller, Refusal
from game.orderedset import OrderedSet
from game.profiling import MultiEventTracer
from game.settings import AutoAtoBehavior
from game.squadrons import Pilot, Squadron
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
    Need,
    NeedKey,
    NeedKind,
    covers,
    find_needs,
    propose,
    relieves,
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

_STATIONS = frozenset({NeedKind.AWACS, NeedKind.CAP})

#: The kinds that may push out a waiting offence package, as pinned needs may.
_PUSHING = _STATIONS | {NeedKind.CAS}

#: Which SEAD flight a package must have when radar SAMs reach its route: the first
#: of these that is proposed and with which it can be planned. The SEAD escort goes
#: with the main flight from join to split and fires at any SAM near it. The sweep
#: covers only the surroundings of the target, SEAD only the target itself.
_SEAD = (FlightType.SEAD_ESCORT, FlightType.SEAD_SWEEP, FlightType.SEAD)

_REFUSALS = {
    Refusal.NO_AIRCRAFT: Reason.NO_AIRCRAFT,
    Refusal.NO_ESCORT: Reason.NO_ESCORT,
    Refusal.PLAN_FAILED: Reason.PLAN_FAILED,
}

#: The kinds' place in the fixed order. `DEAD` on a site that blocks nothing
#: comes last, `ANTISHIP` on ships that block something with the `DEAD`s that do
#: (`_in_order`).
_RANKS = {
    NeedKind.AWACS: 1,
    NeedKind.CAP: 2,
    NeedKind.CAS: 3,
    NeedKind.CONVOY: 4,
    NeedKind.SHIPPING: 4,
    NeedKind.DEAD: 5,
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
) -> PassResult:
    """Plans for the side's needs at `now`. `launching` holds the flights on
    their way into the mission; `why` says in the log why there is a pass."""
    started = time.perf_counter()
    decision = _Pass(game, player, now, ato, launching)
    decision.run()
    ms = (time.perf_counter() - started) * 1000
    result = decision.result
    states = Counter(_state(status) for status in decision.side.statuses)
    log.info(
        f"Commander: {_name(player)} pass ({why}), {len(decision.needs)} needs "
        f"({', '.join(f'{count} {state}' for state, count in states.items())}), "
        f"{len(result.added)} added, {len(result.cancelled)} cancelled, {ms:.0f} ms"
    )
    return result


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
        f"Commander: {_name(player)}: {key.kind.name} {package.target.name} is the "
        "user's now: they edited it"
    )


@dataclass(frozen=True)
class _SquadronBook:
    """What a squadron had free at one moment."""

    squadron: Squadron
    aircraft: int
    pilots: list[Pilot]
    roster_size: int


class _Pass:
    def __init__(
        self,
        game: Game,
        player: Player,
        now: datetime,
        ato: AtoPort,
        launching: Collection[Flight],
    ) -> None:
        self.game = game
        self.player = player
        self.now = now
        self.ato = ato
        self.launching = launching
        self.coalition = game.coalition_for(player)
        self.side = game.war.side(player)
        self.limit = limit_of(game, player)
        self.result = PassResult()
        #: In the fixed order.
        self.needs: list[Need] = []
        self._proposed: dict[NeedKey, list[list[ProposedFlight]]] = {}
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
        found = find_needs(self.game, self.player, self.now)
        self.needs = _in_order(self.game, self.player, found, self.side.pins)
        self._end_handovers()
        keys = {need.key for need in self.needs}
        for package in self._waiting():
            if package.need not in keys:
                self._cancel(package, "its need is gone")
        self.side.statuses = [self._decide(need) for need in self.needs]

    def _start_cooldowns(self) -> None:
        """The needs whose package has left the ATO, or has no flight left (the user
        cancelled them all), wait; those whose wait is over are forgotten."""
        side = self.side
        for key, until in list(side.cooldowns.items()):
            if until <= self.now:
                del side.cooldowns[key]
        in_ato = {id(package) for package in self.packages}
        for key, package in list(side.packages.items()):
            if package.flights and id(package) in in_ato:
                continue
            del side.packages[key]
            if key.kind not in _STATIONS or not package.came_home:
                side.cooldowns[key] = self.now + COOLDOWN

    def _end_handovers(self) -> None:
        """Packages planned to take over a station no longer do once nobody is
        there to relieve. When that one was lost early, a waiting package of the
        commander goes at once instead of at the time it would have left. One that
        may not be changed now is left to a later pass."""
        for package in self.packages:
            if not package.takes_over or not self.ato.may_change(package):
                continue
            package.takes_over = any(
                relieves(package, need, self.packages, self.now)
                for need in self.needs
                if need.key.kind in _STATIONS and covers(package, need)
            )
            if package.takes_over or package.need is None:
                continue
            if not has_begun(package, self.launching):
                planned = package.time_over_target
                package.time_over_target = min(planned, earliest_tot(package, self.now))
                if package.time_over_target < planned:
                    log.info(
                        f"Commander: {_name(self.player)}: {package.need.kind.name} "
                        f"{package.target.name} goes at once, the one before it is "
                        f"gone: TOT {package.time_over_target:%H:%M:%S}"
                    )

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
        if pinned or need.key.kind in _PUSHING:
            package, reason = self._plan_pushing(need, pinned)
        elif self._queue_full_for(need):
            package, reason = None, Reason.QUEUE
        else:
            package, reason = self._attempt(need, pinned)
        if reason in _REFUSALS.values():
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
        if need.key in side.cooldowns:
            return Reason.COOLDOWN
        if need.blocked_by:
            return Reason.BLOCKED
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

        books = self._squadron_books()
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
                    _restore(books)
                elif self._replace([other], package, need, books):
                    return package, None
        return None, Reason.QUEUE if queue_full else reason

    def _replace(
        self,
        waiting: list[Package],
        package: Package,
        need: Need,
        books: list[_SquadronBook],
    ) -> bool:
        """Cancels the first of the waiting packages that is not left alone, in
        favour of the need's package. When all are, that one is taken apart and
        False returned.

        The squadrons go back to `books`, as they were before it was planned, so
        that the cancelled package gives back its aircraft and pilots, lent or
        not, exactly once; then the new one claims what it holds.
        """
        _restore(books)
        for other in waiting:
            if self._cancel(other, f"makes room for {_describe(need)}"):
                _claim_aircraft(package)
                for uncovered in self.needs:
                    if uncovered.cover is other:
                        uncovered.cover = next(
                            (p for p in self.packages if covers(p, uncovered)), None
                        )
                return True
        _take_apart(package)
        _restore(books)
        return False

    def _has_use_for(self, need: Need, package: Package) -> bool:
        """Whether a squadron of the package flies any task proposed for the
        need. Planning finds out the rest."""
        return any(
            flight.squadron.can_auto_assign(proposed.task)
            for flight in package.flights
            for proposed in self._proposals(need)[0]
        )

    def _attempt(
        self, need: Need, pinned: bool
    ) -> tuple[Optional[Package], Optional[Reason]]:
        """The need's package, not in the ATO yet, or why there is none; then
        none of its aircraft stay claimed."""
        package, reason = self._plan(need, pinned)
        if package is not None:
            size = ai_aircraft(package)
            reason = self._over(need, size, pinned)
            if reason is Reason.SHARE:
                self._hold_places(need, size)
            if reason is not None:
                _take_apart(package)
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

    def _plan(
        self, need: Need, pinned: bool
    ) -> tuple[Optional[Package], Optional[Reason]]:
        """Plans the need's package with AI pilots and its time over target.

        Whatever goes wrong, the settings, the purchase requests, and the free
        aircraft and pilots of the squadrons are as before; pilots recruited for
        it stay, free.
        """
        settings = self.game.settings
        behavior = settings.auto_ato_behavior
        requests = self.coalition.procurement_requests
        books = self._squadron_books()
        fulfiller = PackageFulfiller(
            self.coalition, self.game.theater, self.game.db.flights, settings
        )
        package: Optional[Package] = None
        settings.auto_ato_behavior = AutoAtoBehavior.Never
        self.coalition.procurement_requests = OrderedSet()
        try:
            package = self._plan_first(need, fulfiller)
            if package is None:
                assert fulfiller.refusal is not None
                return None, _REFUSALS[fulfiller.refusal]
            if need.key.kind is NeedKind.AWACS:
                self._spare_fighters(package)
            else:
                self._drop_sead(package, need, pinned)
            package.time_over_target = earliest_tot(package, self.now)
            if need.on_station_until is not None:
                package.takes_over = True
                package.time_over_target = max(
                    package.time_over_target, need.on_station_until
                )
            return package, None
        except Exception as ex:
            if package is not None:
                _take_apart(package)
            # A flight that failed while it was created is in no package, but
            # may hold aircraft.
            _restore(books)
            what = f"Commander: {_name(self.player)}: no plan for {_describe(need)}"
            if isinstance(ex, PlanningError):
                log.info(f"{what}: {ex}")
            else:
                log.exception(what)
            return None, Reason.PLAN_FAILED
        finally:
            settings.auto_ato_behavior = behavior
            self.coalition.procurement_requests = requests

    def _plan_first(self, need: Need, fulfiller: PackageFulfiller) -> Optional[Package]:
        """The first of the need's proposals that can be planned. None of them: as the
        fulfiller left it with the last, a PlanningError included."""
        proposals = self._proposals(need)
        missing: list[tuple[FlightType, ...]] = []
        for flights in proposals:
            try:
                package = fulfiller.plan_mission(
                    ProposedMission(need.target, flights),
                    purchase_multiplier=1,
                    now=self.now,
                    tracer=MultiEventTracer(),
                )
            except PlanningError:
                if flights is proposals[-1]:
                    raise
                continue
            if package is not None:
                return package
            missing.append(fulfiller.missing_escorts)
            if fulfiller.refusal is Refusal.NO_AIRCRAFT:
                break
        self._missing.setdefault(need.key, min(missing, key=len))
        return None

    def _drop_sead(self, package: Package, need: Need, pinned: bool) -> None:
        """Takes the SEAD flights but the first, the required one, off the package
        until it fits the limit and the share."""
        sead = [f for f in package.flights if f.flight_type in _SEAD]
        for flight in reversed(sead[1:]):
            if self._over(need, ai_aircraft(package), pinned) is None:
                return
            package.remove_flight(flight)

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
        package.need = need.key
        self.ato.add(package)
        self.side.packages[need.key] = package
        self.result.added.append(package)
        flights = ", ".join(
            f"{f.flight_type} {f.count} x {f.unit_type}" for f in package.flights
        )
        log.info(
            f"Commander: {_name(self.player)}: added {_describe(need)}: {flights}, "
            f"TOT {package.time_over_target:%H:%M:%S}"
        )

    def _cancel(self, package: Package, why: str) -> bool:
        """Cancels a waiting package of the commander, so its need does not
        wait; False when it is left alone."""
        key = package.need
        assert key is not None
        if not self.ato.cancel(package):
            return False
        if self.side.packages.get(key) is package:
            del self.side.packages[key]
        self.result.cancelled.append(package)
        log.info(
            f"Commander: {_name(self.player)}: cancelled {key.kind.name} "
            f"{package.target.name}: {why}"
        )
        return True

    def _squadron_books(self) -> list[_SquadronBook]:
        return [
            _SquadronBook(
                squadron,
                squadron.untasked_aircraft,
                list(squadron.available_pilots),
                len(squadron.current_roster),
            )
            for squadron in self.coalition.air_wing.iter_squadrons()
        ]

    def _proposals(self, need: Need) -> list[list[ProposedFlight]]:
        """The packages to try for the need, one for each SEAD flight that may be the
        required one; the same for the whole pass: some flights are of a random size.
        Those a package can do without come last."""
        if need.key not in self._proposed:
            flights = propose(need)
            if need.key.kind is NeedKind.AWACS:
                optional = [{FlightType.ESCORT}]
            else:
                sead = {f.task for f in flights if f.escort_type is EscortType.Sead}
                optional = [
                    sead - {task}
                    for task in _SEAD
                    if task in sead and self.coalition.air_wing.can_auto_plan(task)
                ]
            self._proposed[need.key] = [
                [f for f in flights if f.task not in tasks]
                + [
                    dataclasses.replace(f, optional=True)
                    for f in flights
                    if f.task in tasks
                ]
                for tasks in optional or [set()]
            ]
        return self._proposed[need.key]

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


def _restore(books: list[_SquadronBook]) -> None:
    """Puts the squadrons' free aircraft and pilots back as they were; pilots
    recruited since are free too."""
    for book in books:
        recruits = book.squadron.current_roster[book.roster_size :]
        book.squadron.untasked_aircraft = book.aircraft
        book.squadron.available_pilots = book.pilots + recruits


def _lend_aircraft(package: Package) -> None:
    """Frees the aircraft and pilots of a package that keeps them, until
    `_restore`."""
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


def _take_apart(package: Package) -> None:
    """Gives the aircraft and pilots of a package outside the ATO back."""
    for flight in list(package.flights):
        package.remove_flight(flight)


def _in_order(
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
        elif kind is NeedKind.DEAD:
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


def _name(player: Player) -> str:
    return "blue" if player.is_blue else "red"


def _describe(need: Need) -> str:
    return f"{need.key.kind.name} {need.target.name}"


def _state(status: NeedStatus) -> str:
    if status.package is not None:
        return "covered"
    if status.reason is Reason.NO_ESCORT:
        return f"NO_ESCORT ({' and '.join(map(escort_name, status.missing))})"
    if status.reason is not None:
        return status.reason.name
    return "open"
