"""The menu of a general: the orders that can be carried out now.

`build_menu` offers three kinds of order. `INTERCEPT` is for the raids the side was told
of that nothing meets yet (`met_by`) and that fighters reach in time. `CANCEL` is for
the commander's packages that wait. `PLAN` is for the needs that are open: not covered,
forbidden or blocked. `AWACS` is the staff's and stands in none.

Each `INTERCEPT` and `PLAN` line was tried: its package was planned within the limit
(`room_for`) and taken apart again. A `PLAN` that can be had only in size `LIGHT` says
so. The interceptions are tried first, all of them. Then the needs in this order: the
pinned ones; the first 3 of each kind; more of the kinds that have fewer than 3 lines
yet; the rest. That ends when the menu is full (`MENU_LINES`) or `MENU_BUDGET_S` after
the interceptions; neither holds for pinned needs, which are always tried. Those not tried by then are only
counted (`Menu.left_out`). A target attacked before that has no line is told all the
same, with the reason (`Menu.missing`).

The lines stand in this order: raids, pinned needs, packages to cancel, the other needs;
the needs in the fixed order (`in_order`), whatever the order of trying.
"""

from __future__ import annotations

import dataclasses
import time
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Optional, TYPE_CHECKING

from game.theater import Player
from game.theater.theatergroundobject import IadsGroundObject, NavalGroundObject
from game.warcommander.contacts import Raid, met_by
from game.warcommander.decide import in_order
from game.warcommander.intercept import FIGHTERS, interception_need, plan_interception
from game.warcommander.limit import has_begun, room_for
from game.warcommander.needs import (
    Need,
    NeedKey,
    NeedKind,
    describe_package,
    find_needs,
    reaches,
)
from game.warcommander.planner import (
    PackagePlanner,
    Proposals,
    Size,
    has_sizes,
    resized,
    take_apart,
    trial_run,
)

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package

#: The most lines of a menu, unless pinned needs take it past them.
MENU_LINES = 40
#: How many lines each kind gets, if it has as many, before one gets more.
KIND_LINES = 3
#: How long needs are tried, in seconds.
MENU_BUDGET_S = 0.7


class Verb(Enum):
    PLAN = auto()
    CANCEL = auto()
    INTERCEPT = auto()


@dataclass(frozen=True)
class MenuLine:
    """One whole order."""

    #: "N1", "N2", ... in the menu's order.
    id: str
    verb: Verb
    #: What stands after the id.
    text: str
    #: What a `PLAN` is for.
    need: Optional[Need] = None
    #: Those a `PLAN` was tried with, in size `NORMAL`: some sizes are random.
    proposals: Proposals = field(default_factory=list)
    #: What a `CANCEL` cancels.
    package: Optional[Package] = None
    pinned: bool = False
    #: What an `INTERCEPT` is against.
    raid: Optional[Raid] = None


@dataclass(frozen=True)
class Menu:
    lines: list[MenuLine]
    #: How many open needs were not tried.
    left_out: int
    #: The targets attacked before that are no order now, each with the reason.
    missing: list[str] = field(default_factory=list)


def build_menu(
    game: Game,
    player: Player,
    now: datetime,
    launching: Collection[Flight],
    raids: Sequence[Raid] = (),
) -> Menu:
    """The side's menu at `now`. `launching` holds the flights on their way into the
    mission, `raids` those the side sees. Changes nothing in the game but the numbers of
    packages named for the first time (`package_label`)."""
    side = game.war.side(player)
    needs = in_order(
        game, player, find_needs(game, player, now, reattack=True), side.pins
    )
    open_needs = [
        need
        for need in needs
        if need.key.kind is not NeedKind.AWACS
        and need.cover is None
        and not need.blocked_by
        and not side.forbids(need.key)
    ]
    with trial_run(game.coalition_for(player)):
        intercepts = [
            line
            for raid in raids
            if (line := _intercept(game, player, now, raid)) is not None
        ]
    cancels = [
        MenuLine("", Verb.CANCEL, _cancel_text(game, player, package), package=package)
        for package in game.coalition_for(player).ato.packages
        if package.need is not None
        and package.need.kind is not NeedKind.AWACS
        and package.flights
        and not has_begun(package, launching)
    ][: max(0, MENU_LINES - len(intercepts))]

    lines = MENU_LINES - len(intercepts) - len(cancels)
    trials = _Trials(game, player, now, lines)
    with trial_run(game.coalition_for(player)):
        trials.run(open_needs, side.pins)

    pinned: list[MenuLine] = []
    others: list[MenuLine] = []
    for need in open_needs:
        size = trials.sizes.get(need.key)
        if size is None:
            continue
        is_pinned = need.key in side.pins
        line = MenuLine(
            "",
            Verb.PLAN,
            _plan_text(game, player, need, needs, size, is_pinned),
            need=need,
            proposals=trials.planner.proposals(need),
            pinned=is_pinned,
        )
        (pinned if is_pinned else others).append(line)
    return Menu(
        [
            dataclasses.replace(line, id=f"N{number}")
            for number, line in enumerate(
                [*intercepts, *pinned, *cancels, *others], start=1
            )
        ],
        left_out=len(open_needs) - len(trials.tried),
        missing=_missing(game, player, needs, trials),
    )


def package_label(game: Game, player: Player, package: Package) -> str:
    """What the side's reports and menus call the package: "F" and a number. The
    package gets the next one the first time it is named, and keeps it; no other
    package of the side ever has it."""
    if package.number is None:
        general = game.war.side(player).general
        general.last_number += 1
        package.number = general.last_number
    return f"F{package.number}"


def target_names(keys: Collection[NeedKey], names: dict[NeedKey, str]) -> str:
    """The targets of the needs, each once; battle positions are only counted."""
    listed = {names[key]: None for key in keys if key.kind is not NeedKind.ARMOR}
    parts = list(listed)
    positions = len({key for key in keys if key.kind is NeedKind.ARMOR})
    if positions:
        parts.append(f"{positions} battle position{'s' if positions > 1 else ''}")
    return ", ".join(parts)


class _Trials:
    """Finds out which needs a package can be planned for, one at a time."""

    def __init__(self, game: Game, player: Player, now: datetime, lines: int) -> None:
        self.game = game
        self.player = player
        self.planner = PackagePlanner(game, player, now)
        self.lines = lines
        self.tried: set[NeedKey] = set()
        #: The needs with a package, and its size: `NORMAL`, else `LIGHT`.
        self.sizes: dict[NeedKey, Size] = {}
        #: Why those tried without success have none.
        self.why_not: dict[NeedKey, str] = {}
        self._of_kind: Counter[NeedKind] = Counter()
        self._started = time.perf_counter()

    def run(self, needs: list[Need], pins: Collection[NeedKey]) -> None:
        """Tries the needs, which come in the fixed order."""
        kinds: dict[NeedKind, list[Need]] = {}
        for need in needs:
            if need.key in pins:
                self._try(need, pinned=True)
            else:
                kinds.setdefault(need.key.kind, []).append(need)
        for of_kind in kinds.values():
            for need in of_kind[:KIND_LINES]:
                self._try(need)
        for kind, of_kind in kinds.items():
            for need in of_kind[KIND_LINES:]:
                if self._of_kind[kind] >= KIND_LINES:
                    break
                self._try(need)
        for need in needs:
            self._try(need)

    def _try(self, need: Need, pinned: bool = False) -> None:
        if need.key in self.tried:
            return
        if not pinned and (
            len(self.sizes) >= self.lines
            or time.perf_counter() - self._started >= MENU_BUDGET_S
        ):
            return
        self.tried.add(need.key)
        normal = self.planner.proposals(need)
        light = resized(normal, Size.LIGHT) if has_sizes(need.key.kind) else normal
        if self._can_plan(need, normal):
            self.sizes[need.key] = Size.NORMAL
        elif light != normal and self._can_plan(need, light):
            self.sizes[need.key] = Size.LIGHT
        else:
            return
        self._of_kind[need.key.kind] += 1

    def _can_plan(self, need: Need, proposals: Proposals) -> bool:
        room = room_for(self.game, self.player, need)
        planned = self.planner.plan_within(need, proposals, room)
        if planned.package is None:
            self.why_not[need.key] = planned.why_not()
            return False
        take_apart(planned.package)
        return True


def _intercept(
    game: Game, player: Player, now: datetime, raid: Raid
) -> Optional[MenuLine]:
    """The line to scramble fighters against the raid, None when that cannot be done or
    need not. Planned as a trial."""
    need = interception_need(raid)
    side = game.war.side(player)
    if (
        not raid.announced
        or side.forbids(need.key)
        # It could not be launched just now.
        or side.cooldowns.get(need.key, now) > now
        or room_for(game, player, need) < FIGHTERS[Size.NORMAL]
        or met_by(game, player, raid)
    ):
        return None
    package = plan_interception(game, player, raid, Size.NORMAL, now).package
    if package is None:
        return None
    minutes = (package.time_over_target - now).total_seconds() / 60
    field = package.flights[0].departure.name
    take_apart(package)
    text = f"INTERCEPT {raid.label} | {field}, there in {minutes:.0f} min"
    return MenuLine("", Verb.INTERCEPT, text, raid=raid)


def _missing(
    game: Game, player: Player, needs: list[Need], trials: _Trials
) -> list[str]:
    """The needs without a package that have attempts and no line, each with the
    reason."""
    side = game.war.side(player)
    names = {need.key: need.target.name for need in needs}
    missing = []
    for need in needs:
        key = need.key
        if need.cover or key in trials.sizes or not side.general.attempts.get(key):
            continue
        if side.forbids(key):
            why = "your superior forbids it"
        elif need.blocked_by:
            why = f"under {target_names(need.blocked_by, names)}"
        else:
            why = trials.why_not.get(key, "not tried")
        missing.append(f"{key.kind.name} {need.target.name}: {why}")
    return missing


def _plan_text(
    game: Game,
    player: Player,
    need: Need,
    needs: list[Need],
    size: Size,
    pinned: bool,
) -> str:
    parts = [f"{need.key.kind.name} {need.target.name}"]
    if pinned:
        parts.append("PINNED")
    if need.opens:
        names = {other.key: other.target.name for other in needs}
        parts.append(f"opens {target_names(need.opens, names)}")
    if need.key.kind in (NeedKind.DEAD, NeedKind.ANTISHIP):
        # Never blocked, so nothing else says what reaches it.
        others = [
            other.target.name
            for other in needs
            if other is not need
            and isinstance(other.target, (IadsGroundObject, NavalGroundObject))
            and reaches(game, player, other.target, need.target.position)
        ]
        if others:
            parts.append(f"also under {', '.join(others)}")
    attempts = game.war.side(player).general.attempts.get(need.key, [])
    parts += [f"tried {attempt}" for attempt in attempts]
    if size is Size.LIGHT:
        parts.append("LIGHT only")
    return " | ".join(parts)


def _cancel_text(game: Game, player: Player, package: Package) -> str:
    assert package.need is not None
    label = package_label(game, player, package)
    return f"CANCEL {label} ({describe_package(package, package.need)})"
