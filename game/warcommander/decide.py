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
push out the commander's lowest-ranked waiting offence package that helps, and
are tried once more. It helps when, with its aircraft back, the need's flights
can find squadrons to fly them (`_helps`); if none does, nothing is cancelled. A
package of a need ranked above the one that pushes, which only a pin can bring
about, stays.

A package that is to take over a station counts towards neither the queue nor a
share, so its need never finds the queue full, and is refused for the share only
when more than that is in use already.

Packages planned by hand (`Package.need` is None) are counted and cover needs,
but are never changed; neither is a package with a flight launched or on its
way.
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

from game.ato.flightplans.planningerror import PlanningError
from game.commander.missionproposals import ProposedFlight, ProposedMission
from game.commander.packagefulfiller import PackageFulfiller, Refusal
from game.orderedset import OrderedSet
from game.profiling import MultiEventTracer
from game.settings import AutoAtoBehavior
from game.squadrons import Squadron
from game.theater import Airfield, ControlPoint, MissionTarget, OffMapSpawn, Player
from game.warcommander.limit import (
    Share,
    ai_aircraft,
    aircraft_planned,
    earliest_tot,
    has_begun,
    limit_of,
    share_of,
)
from game.warcommander.needs import (
    Need,
    NeedKey,
    NeedKind,
    covers,
    find_needs,
    propose,
    relieves,
)
from game.warcommander.warstate import NeedStatus, Reason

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

_STATIONS = frozenset({NeedKind.AWACS, NeedKind.CAP})

#: The kinds that may push out a waiting offence package, as pinned needs may.
_PUSHING = _STATIONS | {NeedKind.CAS}

_REFUSALS = {
    Refusal.NO_AIRCRAFT: Reason.NO_AIRCRAFT,
    Refusal.NO_ESCORT: Reason.NO_ESCORT,
    Refusal.PLAN_FAILED: Reason.PLAN_FAILED,
}

#: The kinds' place in the fixed order. `DEAD` on a site that blocks nothing
#: comes last (`_in_order`).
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

    def cancel(self, package: Package) -> bool:
        """Removes the package; False when it is left alone (open in a
        dialog)."""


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
) -> PassResult:
    """Plans for the side's needs at `now`. `launching` holds the flights on
    their way into the mission."""
    started = time.perf_counter()
    decision = _Pass(game, player, now, ato, launching)
    decision.run()
    ms = (time.perf_counter() - started) * 1000
    result = decision.result
    states = Counter(_state(status) for status in decision.side.statuses)
    log.info(
        f"Commander: {_name(player)} pass, {len(decision.needs)} needs "
        f"({', '.join(f'{count} {state}' for state, count in states.items())}), "
        f"{len(result.added)} added, {len(result.cancelled)} cancelled, {ms:.0f} ms"
    )
    return result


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
        self._proposals: dict[NeedKey, list[ProposedFlight]] = {}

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
        """The needs whose package has left the ATO wait; those whose wait is
        over are forgotten."""
        side = self.side
        for key, until in list(side.cooldowns.items()):
            if until <= self.now:
                del side.cooldowns[key]
        in_ato = {id(package) for package in self.packages}
        for key, package in list(side.packages.items()):
            if id(package) in in_ato:
                continue
            del side.packages[key]
            if key.kind not in _STATIONS or not package.came_home:
                side.cooldowns[key] = self.now + COOLDOWN

    def _end_handovers(self) -> None:
        """Packages planned to take over a station no longer do once nobody is
        there to relieve."""
        for package in self.packages:
            if package.takes_over:
                package.takes_over = any(
                    relieves(package, need, self.packages, self.now)
                    for need in self.needs
                    if need.key.kind in _STATIONS and covers(package, need)
                )

    def _decide(self, need: Need) -> NeedStatus:
        """The need's status, its package planned and in the ATO if it may have
        one."""
        pinned = need.key in self.side.pins
        if need.cover is not None:
            return NeedStatus(need, need.cover, None, pinned)

        reason = self._refused_unplanned(need)
        if reason is None and len(self.result.added) >= MAX_ADDED:
            reason = Reason.QUEUE if self._queue_full_for(need) else None
            return NeedStatus(need, None, reason, pinned)
        if reason is not None:
            return NeedStatus(need, None, reason, pinned)

        may_push = pinned or need.key.kind in _PUSHING
        package, reason = self._attempt(need, pinned)
        if reason in (Reason.QUEUE, Reason.NO_AIRCRAFT) and may_push:
            if self._push_out(need, reason):
                package, reason = self._attempt(need, pinned)
        if reason in _REFUSALS.values():
            self.side.cooldowns[need.key] = self.now + COOLDOWN
        if package is not None:
            self._add(package, need)
        return NeedStatus(need, package, reason, pinned)

    def _refused_unplanned(self, need: Need) -> Optional[Reason]:
        """The first of the rules that no change to the ATO in this pass can
        satisfy."""
        side = self.side
        if (
            need.key.kind in side.forbidden_kinds
            or need.key.target in side.forbidden_targets
        ):
            return Reason.FORBIDDEN
        if need.key in side.cooldowns:
            return Reason.COOLDOWN
        if need.blocked_by:
            return Reason.BLOCKED
        return None

    def _attempt(
        self, need: Need, pinned: bool
    ) -> tuple[Optional[Package], Optional[Reason]]:
        """The need's package, not in the ATO yet, or why there is none; then
        none of its aircraft stay claimed."""
        if self._queue_full_for(need):
            return None, Reason.QUEUE
        package, reason = self._plan(need)
        if package is None:
            return None, reason

        size = ai_aircraft(package)
        share = share_of(need.key.kind)
        if size > self.limit:
            reason = Reason.TOO_BIG
        elif share is not None and not pinned:
            held = aircraft_planned(self.game, self.player, share)
            if not package.takes_over:
                held += size
            if 100 * held > share.value * self.limit:
                reason = Reason.SHARE
        if reason is not None:
            _take_apart(package)
            return None, reason
        return package, None

    def _plan(self, need: Need) -> tuple[Optional[Package], Optional[Reason]]:
        """Plans the need's package with AI pilots and its time over target.

        Whatever goes wrong, the settings, the purchase requests, and the
        aircraft and pilots of the squadrons are as before.
        """
        settings = self.game.settings
        behavior = settings.auto_ato_behavior
        requests = self.coalition.procurement_requests
        squadrons = [
            (squadron, squadron.untasked_aircraft, list(squadron.available_pilots))
            for squadron in self.coalition.air_wing.iter_squadrons()
        ]
        fulfiller = PackageFulfiller(
            self.coalition, self.game.theater, self.game.db.flights, settings
        )
        package: Optional[Package] = None
        settings.auto_ato_behavior = AutoAtoBehavior.Never
        self.coalition.procurement_requests = OrderedSet()
        try:
            package = fulfiller.plan_mission(
                ProposedMission(need.target, self._proposal(need)),
                purchase_multiplier=1,
                now=self.now,
                tracer=MultiEventTracer(),
            )
            if package is None:
                assert fulfiller.refusal is not None
                return None, _REFUSALS[fulfiller.refusal]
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
            for squadron, untasked, pilots in squadrons:
                squadron.untasked_aircraft = untasked
                squadron.available_pilots = pilots
            what = f"Commander: {_name(self.player)}: no plan for {_describe(need)}"
            if isinstance(ex, PlanningError):
                log.info(f"{what}: {ex}")
            else:
                log.exception(what)
            return None, Reason.PLAN_FAILED
        finally:
            settings.auto_ato_behavior = behavior
            self.coalition.procurement_requests = requests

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

    def _proposal(self, need: Need) -> list[ProposedFlight]:
        """The flights proposed for the need, the same for the whole pass: some
        are of a random size."""
        if need.key not in self._proposals:
            self._proposals[need.key] = propose(need)
        return self._proposals[need.key]

    def _push_out(self, need: Need, reason: Reason) -> bool:
        """Cancels the lowest-ranked waiting offence package that is ranked below
        the need and helps it. Its own need is open again."""
        waiting = {package.need: package for package in self._waiting()}
        for other in reversed(self.needs):
            if other is need:
                return False
            package = waiting.get(other.key)
            if package is None or share_of(other.key.kind) is not Share.OFFENCE:
                continue
            if not self._helps(package, need, reason):
                continue
            if self._cancel(package, f"makes room for {_describe(need)}"):
                other.cover = next((p for p in self.packages if covers(p, other)), None)
                return True
        return False

    def _helps(self, package: Package, need: Need, reason: Reason) -> bool:
        """Whether the need, refused for `reason`, may be planned once the
        package is cancelled.

        With the package's aircraft back, each main flight must have a squadron
        that can fly it, as the planner judges squadrons; one refused for want of
        aircraft must get some for a main flight. An estimate: each flight is
        looked at on its own.
        """
        held = Counter[Squadron]()
        for flight in package.flights:
            held[flight.squadron] += flight.count

        frees_aircraft = False
        for proposed in self._proposal(need):
            if proposed.escort_type is not None:
                continue  # left out when it is not needed
            able = [
                squadron
                for squadron in self.coalition.air_wing.iter_squadrons()
                if squadron.can_auto_assign_mission(
                    need.target,
                    proposed.task,
                    # Of these it must have as many free, with their pilots.
                    size=max(0, proposed.num_aircraft - held[squadron]),
                    heli=False,
                    this_turn=True,
                )
            ]
            if not able:
                return False
            frees_aircraft |= any(held[squadron] for squadron in able)
        return frees_aircraft or reason is Reason.QUEUE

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
    if status.reason is not None:
        return status.reason.name
    return "open"
