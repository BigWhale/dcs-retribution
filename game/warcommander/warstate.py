"""What a dynamic campaign's commanders keep from one pass to the next.

It is saved with the game (`Game.war`): the user's pins and forbids, the needs
that wait, the packages the commander planned, what became of each need in the
newest pass, the state of the general (`general.py`), how far the replacements of lost
aircraft (`supply.py`) and the repairs (`repairs.py`) are, what industry and how many
fronts the side had (`industry.py`), and the battle groups of both sides (`army.py`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Optional, TYPE_CHECKING

from game.ato.flighttype import FlightType
from game.theater.player import Player
from game.warcommander.army import Army
from game.warcommander.general import GeneralState
from game.warcommander.industry import Industry
from game.warcommander.repairs import Repairs
from game.warcommander.supply import Replacements

if TYPE_CHECKING:
    from game.ato.flight import Flight
    from game.ato.loadouts import Loadout
    from game.ato.package import Package
    from game.warcommander.needs import Need, NeedKey, NeedKind


class Reason(Enum):
    """Why a need has no package."""

    #: The user forbids its target or its kind.
    FORBIDDEN = auto()
    #: It waits (`SideWar.cooldowns`).
    COOLDOWN = auto()
    #: Air defences reach its target (`Need.blocked_by`).
    BLOCKED = auto()
    #: Defence or offence has its share of the limit.
    SHARE = auto()
    #: Enough of the commander's packages wait already.
    QUEUE = auto()
    #: Its package alone is over the limit; a general's, with all that waits and flies.
    TOO_BIG = auto()
    #: As `game.commander.packagefulfiller.Refusal`.
    NO_AIRCRAFT = auto()
    NO_ESCORT = auto()
    PLAN_FAILED = auto()
    #: Only the general orders it, and has not.
    NOT_ORDERED = auto()


@dataclass
class NeedStatus:
    need: Need
    #: The package that covers it, of any origin.
    package: Optional[Package]
    #: Why it has none; None as well when the pass had planned its number of
    #: packages before it came to this need.
    reason: Optional[Reason]
    pinned: bool
    #: With `NO_ESCORT`, the tasks of the escorts there are no aircraft for.
    missing: tuple[FlightType, ...] = ()


def escort_name(task: FlightType) -> str:
    """The escort of that task, as the log and the War window call it."""
    return "fighter escort" if task is FlightType.ESCORT else task.value


@dataclass
class SideWar:
    #: The needs the user wants first, the oldest pin first.
    pins: list[NeedKey] = field(default_factory=list)
    #: The targets the user forbids (`NeedKey.target`), for every kind.
    forbidden_targets: set[str] = field(default_factory=set)
    forbidden_kinds: set[NeedKind] = field(default_factory=set)
    #: Until when a need waits.
    cooldowns: dict[NeedKey, datetime] = field(default_factory=dict)
    #: When offence last began to hold places for a big package.
    holding_since: Optional[datetime] = None
    #: The commander's newest package for a need, until the pass that finds it
    #: gone from the ATO. One the user took over stays here too.
    packages: dict[NeedKey, Package] = field(default_factory=dict)
    #: The needs of the newest pass, in the order they were decided in.
    statuses: list[NeedStatus] = field(default_factory=list)
    #: What the side's general knows and does.
    general: GeneralState = field(default_factory=GeneralState)
    #: How far the side's next replacement of a lost aircraft is.
    replacements: Replacements = field(default_factory=Replacements)
    #: How far the side's repairs are.
    repairs: Repairs = field(default_factory=Repairs)
    #: The side's working targets of each kind when it was first counted (`note_start`).
    industry_at_start: Optional[dict[Industry, int]] = None
    #: The side's fronts then; a base with two counts twice.
    fronts_at_start: Optional[int] = None

    def forbids(self, need: NeedKey) -> bool:
        """Whether the user forbids the need's target or its kind."""
        return need.kind in self.forbidden_kinds or need.target in (
            self.forbidden_targets
        )


class WarState:
    def __init__(self) -> None:
        self._blue = SideWar()
        self._red = SideWar()
        #: The battle groups of both sides.
        self.army = Army()

    def side(self, player: Player) -> SideWar:
        return self._blue if player.is_blue else self._red


def edit_signature(package: Package) -> tuple[object, ...]:
    """What the user can edit of a package: its time over target, and each flight's
    task, size, times, pilots, loadouts and route. Two of them, taken in one session,
    are equal when nothing was edited in between."""
    return package.time_over_target, *(_flight_signature(f) for f in package.flights)


def _flight_signature(flight: Flight) -> tuple[object, ...]:
    plan = flight.flight_plan
    return (
        flight.id,
        flight.flight_type,
        flight.count,
        flight.start_type,
        flight.fuel,
        plan.tot_offset,
        # Pilots of one name are equal, so by identity.
        tuple(
            (id(m.pilot), m.is_player, _loadout_signature(m.loadout))
            for m in flight.iter_members()
        ),
        tuple(
            (w.waypoint_type, w.position.x, w.position.y, w.alt.meters)
            for w in plan.iter_waypoints()
        ),
    )


def _loadout_signature(loadout: Loadout) -> tuple[object, ...]:
    weapons = {n: w.clsid for n, w in loadout.pylons.items() if w is not None}
    settings = {n: s for n, s in loadout.pylon_settings.items() if s}
    return tuple(sorted(weapons.items())), repr(sorted(settings.items()))
