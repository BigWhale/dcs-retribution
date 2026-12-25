"""The menu of a general: the orders that can be carried out now.

`INTERCEPT` is for the incursions seen on the side's side now that were not intercepted
before (`GeneralState.intercepted`), when a CAP or fighters on the ground can go
(`game.warcommander.intercept`), but not while a CAP fights them already. `DRONE` sends
fighters from the ground against a drone over a front that the side sees, that no air
defence covers and that no package is out for. `REDIRECT` sends a CAP that is in the air and
`may_redirect` to a base whose `CAP` is open, `REDIRECT_LINES` at most, each base's
nearest first. `CANCEL` is for the commander's packages that wait. `PLAN` is for the
needs that are open: not covered, forbidden or blocked. `AWACS` is the staff's and stands
in none.

Each `PLAN` line, each `DRONE` and each `INTERCEPT` by fighters on the ground, was tried: its package
was planned within the limit (`room_for`, for fighters `room_now`) and taken apart again.
A `PLAN` that can be had only in size `LIGHT` says so. The new plan of each `REDIRECT` was
made too. The incursions are tried first, all of them, and the CAPs for other bases. Then
the needs in this order: the pinned ones; the first 3 of each kind; more of the kinds that
have fewer than 3 lines yet; the rest. That ends when the menu is full (`MENU_LINES`) or
`MENU_BUDGET_S` after the CAPs; neither holds for pinned needs, which are always tried.
Those not tried by then are only counted (`Menu.left_out`). A target attacked before that
has no line is told all the same, with the reason (`Menu.missing`).

The lines stand in this order: incursions, pinned needs, packages to cancel, CAPs to other
bases, the other needs, drones; the needs in the fixed order (`in_order`), whatever the
order of trying.
"""

from __future__ import annotations

import dataclasses
import math
import time
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Optional, TYPE_CHECKING

from game.theater import Player
from game.theater.theatergroundobject import (
    IadsGroundObject,
    NavalGroundObject,
    TheaterGroundObject,
)
from game.warcommander.condition import what_is_left, what_is_missing
from game.warcommander.contacts import Drone, Incursion, known_drones, types_of_units
from game.warcommander.decide import in_order
from game.warcommander.intercept import (
    FIGHTERS,
    Prey,
    cap_on_it,
    find_cap,
    plan_scramble,
)
from game.warcommander.limit import has_begun, room_for, room_now
from game.warcommander.needs import (
    SITES,
    Need,
    NeedKey,
    NeedKind,
    describe_package,
    drone_need,
    find_needs,
    interception_need,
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

from game.warcommander.redirect import RedirectRefused, may_redirect, plan_to_base

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.companionlink.snapshot import LiveSnapshot

#: The most lines of a menu, unless pinned needs take it past them.
MENU_LINES = 40
#: How many lines each kind gets, if it has as many, before one gets more.
KIND_LINES = 3
#: The most lines that send CAPs in the air to other bases.
REDIRECT_LINES = 6
#: How long needs are tried, in seconds.
MENU_BUDGET_S = 0.7


class Verb(Enum):
    PLAN = auto()
    CANCEL = auto()
    INTERCEPT = auto()
    REDIRECT = auto()
    DRONE = auto()


@dataclass(frozen=True)
class MenuLine:
    """One whole order."""

    #: "N1", "N2", ... in the menu's order.
    id: str
    verb: Verb
    #: What stands after the id.
    text: str
    #: What a `PLAN` is for, and the CAP a `REDIRECT` is to fly.
    need: Optional[Need] = None
    #: Those a `PLAN` was tried with, in size `NORMAL`: some sizes are random.
    proposals: Proposals = field(default_factory=list)
    #: What a `CANCEL` cancels, and the CAP that is redirected.
    package: Optional[Package] = None
    pinned: bool = False
    #: What an `INTERCEPT` is against, as the report had it.
    incursion: Optional[Incursion] = None
    #: What a `DRONE` is against, as the report had it.
    drone: Optional[Drone] = None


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
    incursions: Sequence[Incursion] = (),
    snapshot: Optional[LiveSnapshot] = None,
) -> Menu:
    """The side's menu at `now`. `launching` holds the flights on their way into the
    mission, those being redirected too, `incursions` those that are not gone, `snapshot`
    is the newest of the followed mission; without it no CAP gets new orders. Changes
    nothing in the game but the numbers of packages named for the first time
    (`package_label`)."""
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
        interceptions = [
            MenuLine("", Verb.INTERCEPT, text, incursion=incursion)
            for incursion in incursions
            if incursion.here
            and incursion.number not in side.general.intercepted
            and not side.forbids(interception_need(incursion).key)
            and (text := _intercept(game, player, now, incursion, snapshot, launching))
        ]
        drones = [
            MenuLine("", Verb.DRONE, text, drone=drone)
            for drone in open_drones(game, player, needs, snapshot)
            if (text := _shoot_down(game, player, now, drone, launching))
        ]
    cancels = [
        MenuLine("", Verb.CANCEL, _cancel_text(game, player, package), package=package)
        for package in game.coalition_for(player).ato.packages
        if package.need is not None
        and package.need.kind is not NeedKind.AWACS
        and package.flights
        and not has_begun(package, launching)
    ][: max(0, MENU_LINES - len(interceptions) - len(drones))]
    lines = MENU_LINES - len(interceptions) - len(drones) - len(cancels)
    to_bases = _redirects(
        game,
        player,
        now,
        snapshot,
        launching,
        [need for need in open_needs if need.key.kind is NeedKind.CAP],
        min(REDIRECT_LINES, lines),
    )

    lines -= len(to_bases)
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
                [*interceptions, *pinned, *cancels, *to_bases, *others, *drones],
                start=1,
            )
        ],
        left_out=len(open_needs) - len(trials.tried),
        missing=_missing(game, player, needs, trials),
    )


def open_drones(
    game: Game,
    player: Player,
    needs: Collection[Need],
    snapshot: Optional[LiveSnapshot],
) -> list[Drone]:
    """The enemy's drones that fighters may be sent against now, `needs` being all the
    side has."""
    if snapshot is None:
        return []
    sites = [
        need.target
        for need in needs
        if need.key.kind in SITES
        and isinstance(need.target, (IadsGroundObject, NavalGroundObject))
    ]
    out = {p.need for p in game.coalition_for(player).ato.packages if p.flights}
    drones = []
    for drone in known_drones(game, player, snapshot):
        key = drone_need(drone).key
        place = drone.base.position.new_in_same_map(drone.unit.x, drone.unit.y)
        if (
            key not in out
            and not game.war.side(player).forbids(key)
            and not any(reaches(game, player, site, place) for site in sites)
        ):
            drones.append(drone)
    return drones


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


def cap_label(game: Game, player: Player, package: Package) -> str:
    """The package with a CAP, as in "F5 (CAP Gori)"."""
    return f"{package_label(game, player, package)} (CAP {package.target.name})"


def _intercept(
    game: Game,
    player: Player,
    now: datetime,
    incursion: Incursion,
    snapshot: Optional[LiveSnapshot],
    launching: Collection[Flight],
) -> Optional[str]:
    """The line to intercept the incursion, None when nobody can. A scramble is planned
    as a trial."""
    order = f"INTERCEPT {incursion.label} | "
    if snapshot is not None:
        if cap_on_it(game, player, incursion, snapshot, now, launching):
            return None
        cap = find_cap(game, player, incursion, snapshot, now, launching)
        if cap is not None:
            return f"{order}by {cap_label(game, player, cap)}"
    field = _scrambles_from(game, player, now, incursion, launching)
    return f"{order}by fighters from {field}" if field else None


def _shoot_down(
    game: Game,
    player: Player,
    now: datetime,
    drone: Drone,
    launching: Collection[Flight],
) -> Optional[str]:
    """The line to shoot the drone down, None when nobody can."""
    field = _scrambles_from(game, player, now, drone, launching)
    if field is None:
        return None
    unit, base = drone.unit, drone.base
    miles = drone.distance_to(base.position.x, base.position.y).nautical_miles
    return (
        f"DRONE {drone.label} | {types_of_units(game, player, [unit])}, {miles:.0f} NM "
        f"from {base.name} | by {FIGHTERS[Size.NORMAL]} fighters from {field}"
    )


def _scrambles_from(
    game: Game,
    player: Player,
    now: datetime,
    prey: Prey,
    launching: Collection[Flight],
) -> Optional[str]:
    """The field that fighters scramble from against the prey, None when none can;
    planned as a trial."""
    if room_now(game, player, now, launching) < FIGHTERS[Size.NORMAL]:
        return None
    package = plan_scramble(game, player, prey, Size.NORMAL, now).package
    if package is None:
        return None
    field = package.flights[0].departure.name
    take_apart(package)
    return field


def _redirects(
    game: Game,
    player: Player,
    now: datetime,
    snapshot: Optional[LiveSnapshot],
    launching: Collection[Flight],
    needs: Sequence[Need],
    most: int,
) -> list[MenuLine]:
    """The lines that send the side's CAPs in the air to other bases, whose open needs
    for one `needs` are."""
    if snapshot is None:
        return []
    units = {u.name: u for u in snapshot.units}
    caps: list[tuple[Package, tuple[float, float]]] = []
    for package in game.coalition_for(player).ato.packages:
        if may_redirect(game, player, package, snapshot, now, launching):
            names = game.live.name_map.flight_units(package.flights[0])
            lead = next(units[name] for name in names if name in units)
            caps.append((package, (lead.x, lead.y)))

    def by_distance(need: Need) -> list[Package]:
        place = need.target.position.x, need.target.position.y
        return [p for p, _ in sorted(caps, key=lambda cap: math.dist(cap[1], place))]

    nearest = [by_distance(need) for need in needs]
    lines: list[MenuLine] = []
    for rank in range(len(caps)):
        for need, packages in zip(needs, nearest):
            if len(lines) >= most:
                return lines
            package = packages[rank]
            if package.need == need.key:
                continue  # its own station
            try:
                plan_to_base(game, package.flights[0], need, snapshot, now)
            except RedirectRefused:
                continue
            text = f"REDIRECT {cap_label(game, player, package)} to CAP "
            text += need.target.name
            lines.append(MenuLine("", Verb.REDIRECT, text, need=need, package=package))
    return lines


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
    if need.key.kind in SITES:
        # Never blocked, so nothing else says what reaches it.
        others = [
            other.target.name
            for other in needs
            if other is not need
            and other.key.kind in SITES
            and isinstance(other.target, (IadsGroundObject, NavalGroundObject))
            and reaches(game, player, other.target, need.target.position)
        ]
        if others:
            parts.append(f"also under {', '.join(others)}")
    if need.key.kind in (NeedKind.DEAD, NeedKind.FINISH) and isinstance(
        need.target, TheaterGroundObject
    ):
        condition = what_is_missing(need.target), what_is_left(need.target)
        parts += [part for part in condition if part]
    attempts = game.war.side(player).general.attempts.get(need.key, [])
    parts += [f"tried {attempt}" for attempt in attempts]
    if size is Size.LIGHT:
        parts.append("LIGHT only")
    return " | ".join(parts)


def _cancel_text(game: Game, player: Player, package: Package) -> str:
    assert package.need is not None
    label = package_label(game, player, package)
    return f"CANCEL {label} ({describe_package(package, package.need)})"
