"""Plans the package for one need of a dynamic campaign's commander.

`PackagePlanner.plan` builds the package with Retribution's planner, outside the
ATO, its aircraft and pilots claimed; the caller adds it to the ATO or gives it
back (`take_apart`). It asks no rule of the commander: what is over a limit, and
which flights to do without then, is the caller's `trim`.

Of the SEAD flights proposed for a package only one is required, the first of
`_SEAD` that can fly now; the others come with it when aircraft are left
(`PackagePlanner.proposals`), as far as there is room (`drop_sead`), but not with a
`FINISH`, which has only the one.

The proposals are a package of size `NORMAL`; `resized` makes the others of them.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional, TYPE_CHECKING

from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.commander.missionproposals import (
    EscortType,
    ProposedFlight,
    ProposedMission,
)
from game.commander.packagefulfiller import EscortNeeds, PackageFulfiller, Refusal
from game.data.weapons import WeaponType
from game.orderedset import OrderedSet
from game.profiling import MultiEventTracer
from game.settings import AutoAtoBehavior, Settings
from game.squadrons import Pilot, Squadron
from game.theater import Player
from game.warcommander.limit import ai_aircraft, earliest_tot
from game.warcommander.needs import (
    Need,
    NeedKey,
    NeedKind,
    is_main_flight,
    propose,
)
from game.warcommander.warstate import Reason, escort_name

if TYPE_CHECKING:
    from game import Game
    from game.ato.package import Package
    from game.coalition import Coalition

log = logging.getLogger("game.warcommander")

#: The packages to try for a need, the first that can be planned is taken.
Proposals = list[list[ProposedFlight]]

#: Which SEAD flight a package must have when radar SAMs reach its route: the first
#: of these that is proposed and with which it can be planned. The SEAD escort goes
#: with the main flight from join to split and fires at any SAM near it. The sweep
#: covers only the surroundings of the target, SEAD only the target itself.
_SEAD = (FlightType.SEAD_ESCORT, FlightType.SEAD_SWEEP, FlightType.SEAD)

#: The reasons why a package could not be planned.
REFUSALS = {
    Refusal.NO_AIRCRAFT: Reason.NO_AIRCRAFT,
    Refusal.NO_ESCORT: Reason.NO_ESCORT,
    Refusal.PLAN_FAILED: Reason.PLAN_FAILED,
}


#: What `PackagePlanner.plan_within` and `plan_interception` may refuse for.
_REASONS = {
    Reason.NO_AIRCRAFT: "no aircraft",
    Reason.NO_ESCORT: "no escort",
    Reason.TOO_BIG: "no room under the limit",
    Reason.PLAN_FAILED: "no route",
}


class Size(Enum):
    """How big a package is to be (`resized`)."""

    LIGHT = "LIGHT"
    NORMAL = "NORMAL"
    HEAVY = "HEAVY"


@dataclass(frozen=True)
class Planned:
    """What came of planning a package."""

    #: Not in the ATO; its aircraft and pilots are claimed.
    package: Optional[Package]
    #: Why there is no package.
    reason: Optional[Reason]
    #: The escorts that no aircraft were found for; of the proposals tried, the
    #: fewest.
    missing: tuple[FlightType, ...] = ()

    def why_not(self) -> str:
        """Why there is no package, in a general's report."""
        if self.reason is Reason.NO_ESCORT and self.missing:
            return f"no {' and '.join(map(escort_name, self.missing))}"
        assert self.reason is not None
        return _REASONS[self.reason]


@dataclass(frozen=True)
class SquadronBook:
    """What a squadron had free at one moment."""

    squadron: Squadron
    aircraft: int
    pilots: list[Pilot]
    roster_size: int


class PackagePlanner:
    """Plans packages for the needs of one side at `now`."""

    def __init__(self, game: Game, player: Player, now: datetime) -> None:
        self.game = game
        self.player = player
        self.now = now
        self.coalition = game.coalition_for(player)
        self._proposed: dict[NeedKey, Proposals] = {}
        self._escort_needs: EscortNeeds = {}

    def proposals(self, need: Need) -> Proposals:
        """The packages to try for the need, one for each SEAD flight that may be the
        required one; the same for as long as the planner lives: some flights are of a
        random size. Those a package can do without come last. None when Retribution's
        planner fails: `plan` then says `PLAN_FAILED`."""
        if need.key not in self._proposed:
            try:
                flights = propose(need)
            except Exception:
                log.exception(self._no_plan(need))
                return []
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
                    if f.task in tasks and need.key.kind is not NeedKind.FINISH
                ]
                for tasks in optional or [set()]
            ]
        return self._proposed[need.key]

    def plan(
        self,
        need: Need,
        proposals: Proposals,
        trim: Callable[[Package], None],
        escort_needs: Optional[EscortNeeds] = None,
    ) -> Planned:
        """Plans the need's package with AI pilots and its time over target. `trim`
        may take flights off it before that time is set. `escort_needs` is for the
        `PackageFulfiller`.

        Whatever goes wrong, the settings, the purchase requests, and the free
        aircraft and pilots of the squadrons are as before; pilots recruited for
        it stay, free.
        """
        if not proposals:
            return Planned(None, Reason.PLAN_FAILED)
        settings = self.game.settings
        requests = self.coalition.procurement_requests
        books = squadron_books(self.coalition)
        fulfiller = PackageFulfiller(
            self.coalition,
            self.game.theater,
            self.game.db.flights,
            settings,
            escort_needs,
        )
        package: Optional[Package] = None
        self.coalition.procurement_requests = OrderedSet()
        try:
            with ai_pilots_only(settings):
                package, missing = self._plan_first(need, proposals, fulfiller)
            if package is None:
                assert fulfiller.refusal is not None
                return Planned(None, REFUSALS[fulfiller.refusal], missing)
            if need.key.kind is NeedKind.FINISH:
                _leave_anti_radar_missiles(package)
            trim(package)
            package.time_over_target = earliest_tot(package, self.now)
            if need.on_station_until is not None:
                package.takes_over = True
                package.time_over_target = max(
                    package.time_over_target, need.on_station_until
                )
            return Planned(package, None)
        except Exception as ex:
            if package is not None:
                take_apart(package)
            # A flight that failed while it was created is in no package, but
            # may hold aircraft.
            restore(books)
            if isinstance(ex, PlanningError):
                log.info(f"{self._no_plan(need)}: {ex}")
            else:
                log.exception(self._no_plan(need))
            return Planned(None, Reason.PLAN_FAILED)
        finally:
            self.coalition.procurement_requests = requests

    def plan_within(self, need: Need, proposals: Proposals, room: int) -> Planned:
        """As `plan`, with at most `room` aircraft: SEAD flights that the package can
        do without are dropped for it; `TOO_BIG` when that is not enough. One whose
        escorts are sure to be missing is refused before its routes are planned."""

        def fits(package: Package) -> bool:
            return ai_aircraft(package) <= room

        # Planning takes long, and at the limit no package would fit.
        if proposals and all(_least_aircraft(flights) > room for flights in proposals):
            return Planned(None, Reason.TOO_BIG)
        planned = self.plan(
            need,
            proposals,
            lambda package: drop_sead(package, fits),
            self._escort_needs,
        )
        if planned.package is not None and not fits(planned.package):
            take_apart(planned.package)
            return Planned(None, Reason.TOO_BIG)
        return planned

    def _plan_first(
        self, need: Need, proposals: Proposals, fulfiller: PackageFulfiller
    ) -> tuple[Optional[Package], tuple[FlightType, ...]]:
        """The first of the proposals that can be planned, or the escorts missing.
        None of them: as the fulfiller left it with the last, a PlanningError
        included."""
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
                return package, ()
            missing.append(fulfiller.missing_escorts)
            if fulfiller.refusal is Refusal.NO_AIRCRAFT:
                break
        return None, min(missing, key=len)

    def _no_plan(self, need: Need) -> str:
        return f"Commander: {side_name(self.player)}: no plan for {describe(need)}"


@contextmanager
def ai_pilots_only(settings: Settings) -> Iterator[None]:
    """Flights created meanwhile get no player for a pilot."""
    behavior = settings.auto_ato_behavior
    settings.auto_ato_behavior = AutoAtoBehavior.Never
    try:
        yield
    finally:
        settings.auto_ato_behavior = behavior


def has_sizes(kind: NeedKind) -> bool:
    """Whether a general's size counts for the kind; the others are `NORMAL`."""
    return kind not in (NeedKind.AWACS, NeedKind.CAP)


def resized(proposals: Proposals, size: Size) -> Proposals:
    """The packages in another size than proposed, `NORMAL`.

    The main flights are those with the task of the first that are no escorts
    (`escort_type` None). `LIGHT` keeps the first of them, with 2 aircraft at most;
    `HEAVY` has one more of 2. All other flights stay as proposed, such as the
    `SEAD_SWEEP` of a `CAS`, which has no escort type.
    """
    if size is Size.NORMAL:
        return proposals
    packages = []
    for flights in proposals:
        first = next(f for f in flights if f.escort_type is None)
        if size is Size.LIGHT:
            light = dataclasses.replace(first, num_aircraft=min(first.num_aircraft, 2))
            others = [
                f
                for f in flights
                if f.escort_type is not None or f.task is not first.task
            ]
            packages.append([light, *others])
        else:
            packages.append([*flights, dataclasses.replace(first, num_aircraft=2)])
    return packages


def drop_sead(package: Package, fits: Callable[[Package], bool]) -> None:
    """Takes the SEAD flights but the first, the required one, off the package
    until it fits."""
    sead = [f for f in package.flights if f.flight_type in _SEAD]
    for flight in reversed(sead[1:]):
        if fits(package):
            return
        package.remove_flight(flight)


def _leave_anti_radar_missiles(package: Package) -> None:
    """Takes them off the attackers of a `FINISH`: DCS never starts an attack on a radar
    that does not transmit when the flight has some aboard."""
    for flight in package.flights:
        if is_main_flight(flight, NeedKind.FINISH):
            for member in flight.iter_members():
                member.loadout = member.loadout.without(WeaponType.ARM)


def _least_aircraft(flights: list[ProposedFlight]) -> int:
    """The aircraft of the flights that the package always has."""
    return sum(
        f.num_aircraft for f in flights if f.escort_type is None and not f.optional
    )


def take_apart(package: Package) -> None:
    """Gives the aircraft and pilots of a package outside the ATO back."""
    for flight in list(package.flights):
        package.remove_flight(flight)


def squadron_books(coalition: Coalition) -> list[SquadronBook]:
    return [
        SquadronBook(
            squadron,
            squadron.untasked_aircraft,
            list(squadron.available_pilots),
            len(squadron.current_roster),
        )
        for squadron in coalition.air_wing.iter_squadrons()
    ]


def restore(books: list[SquadronBook]) -> None:
    """Puts the squadrons' free aircraft and pilots back as they were; pilots
    recruited since are free too."""
    for book in books:
        recruits = book.squadron.current_roster[book.roster_size :]
        book.squadron.untasked_aircraft = book.aircraft
        book.squadron.available_pilots = book.pilots + recruits


@contextmanager
def trial_run(coalition: Coalition) -> Iterator[None]:
    """For packages that are only tried, each taken apart again: afterwards the
    squadrons are as before, the pilots in their order and nobody recruited."""
    books = squadron_books(coalition)
    pools = [book.squadron.pilot_pool for book in books]
    try:
        yield
    finally:
        for book, pool in zip(books, pools):
            del book.squadron.current_roster[book.roster_size :]
            book.squadron.pilot_pool = pool
        restore(books)


def side_name(player: Player) -> str:
    return "blue" if player.is_blue else "red"


def describe(need: Need) -> str:
    return f"{need.key.kind.name} {need.target.name}"
