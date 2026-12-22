"""What a dynamic campaign's commanders keep from one pass to the next.

It is saved with the game (`Game.war`): the user's pins and forbids, the needs
that wait, the packages the commander planned, and what became of each need in
the newest pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Optional, TYPE_CHECKING

from game.theater.player import Player

if TYPE_CHECKING:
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
    #: Its package alone is over the limit.
    TOO_BIG = auto()
    #: As `game.commander.packagefulfiller.Refusal`.
    NO_AIRCRAFT = auto()
    NO_ESCORT = auto()
    PLAN_FAILED = auto()


@dataclass
class NeedStatus:
    need: Need
    #: The package that covers it, of any origin.
    package: Optional[Package]
    #: Why it has none; None as well when the pass had planned its number of
    #: packages before it came to this need.
    reason: Optional[Reason]
    pinned: bool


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


class WarState:
    def __init__(self) -> None:
        self._blue = SideWar()
        self._red = SideWar()

    def side(self, player: Player) -> SideWar:
        return self._blue if player.is_blue else self._red
