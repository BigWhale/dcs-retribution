"""Carries out what a general answered.

`read_answer` takes the model's JSON for what it is: the schema it was given is no
guarantee. `carry_out` then does the orders one by one, each checked against the
game as it is now, not as the report said: the user, the war and the orders before
it may have changed what can be done. An order that fails leaves the others alone.

A package that cannot be had in the size ordered is planned in the next smaller one.
Who intercepts an incursion is picked again when the order is carried out
(`game.warcommander.intercept`). When a CAP's redirect cannot begin, the next in question
goes; while one fights the incursion already, nobody does. The interception is remembered from then on, whatever becomes of it
(`GeneralState.intercepted`).

Then the side's needs are as after a staff pass (`SideWar.statuses`), so the War window
is right at once.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Sequence
from datetime import datetime
from typing import Any, Optional, Protocol, TYPE_CHECKING

from game.ato.flighttype import FlightType
from game.theater import Player
from game.warcommander.contacts import Incursion
from game.warcommander.decide import AtoPort, add_package, cancel_package, in_order
from game.warcommander.general import Answer
from game.warcommander.intercept import (
    FIGHTERS,
    Prey,
    cap_on_it,
    find_cap,
    plan_scramble,
)
from game.warcommander.limit import has_begun, room_for, room_now
from game.warcommander.menu import (
    Menu,
    MenuLine,
    Verb,
    open_drones,
    package_label,
    target_names,
)
from game.warcommander.needs import (
    Need,
    NeedKey,
    NeedKind,
    drone_need,
    find_needs,
    interception_need,
)
from game.warcommander.planner import (
    PackagePlanner,
    Planned,
    Size,
    has_sizes,
    resized,
    side_name,
)
from game.warcommander.redirect import may_redirect
from game.warcommander.report import MAX_ASSESSMENT, MAX_ORDERS, MAX_PLAN
from game.warcommander.warstate import NeedStatus, Reason

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.companionlink.snapshot import LiveSnapshot

log = logging.getLogger("game.warcommander")

#: The sizes to try for each size ordered.
_TRIES = {
    Size.HEAVY: (Size.HEAVY, Size.NORMAL, Size.LIGHT),
    Size.NORMAL: (Size.NORMAL, Size.LIGHT),
    Size.LIGHT: (Size.LIGHT,),
}

#: How much of an id that is not on the menu is repeated; it can be any text.
_ID_LENGTH = 20


class RedirectPort(Protocol):
    """How a CAP in the mission gets new orders. Both begin it and return why not, if
    they do not; what comes of it later is told to the general."""

    def to_incursion(self, flight: Flight, incursion: Incursion) -> Optional[str]: ...

    def to_cap(self, flight: Flight, need: Need) -> Optional[str]: ...


def read_answer(raw: Any) -> Answer:
    """The answer in the model's JSON, its texts and orders cut to what is allowed.
    A size that does not exist is `NORMAL`. ValueError when it has another shape."""
    if not isinstance(raw, dict):
        raise ValueError("the answer is no object")
    orders = raw.get("orders")
    if not isinstance(orders, list):
        raise ValueError("the answer has no list of orders")
    return Answer(
        _text(raw, "assessment")[:MAX_ASSESSMENT],
        _text(raw, "plan")[:MAX_PLAN],
        [_order(order) for order in orders[:MAX_ORDERS]],
    )


def _order(raw: Any) -> tuple[str, Size]:
    if not isinstance(raw, dict):
        raise ValueError("an order is no object")
    try:
        size = Size(raw.get("size"))
    except ValueError:
        size = Size.NORMAL
    return _text(raw, "id"), size


def _text(raw: dict[str, Any], name: str) -> str:
    text = raw.get(name)
    if not isinstance(text, str):
        raise ValueError(f"{name} is missing or no text")
    return text


def carry_out(
    game: Game,
    player: Player,
    now: datetime,
    menu: Menu,
    answer: Answer,
    ato: AtoPort,
    launching: Collection[Flight],
    snapshot: LiveSnapshot,
    incursions: Collection[Incursion],
    port: RedirectPort,
) -> list[str]:
    """Carries out the answer to the report with this menu; one line for each order
    says what became of it. The pinned needs it left out go first, unless the user
    unpinned them since. `launching` holds the flights on their way into the mission,
    those being redirected too, `incursions` those that are not gone at the newest
    `snapshot`. Of two orders for one flight the first counts that is no refusal."""
    pins = game.war.side(player).pins
    ordered = {line_id for line_id, _ in answer.orders}
    left_out = [
        (line.id, Size.NORMAL)
        for line in menu.lines
        if line.pinned
        and line.id not in ordered
        and line.need is not None
        and line.need.key in pins
    ]
    orders = _Orders(game, player, now, ato, launching, snapshot, incursions, port)
    lines = {line.id: line for line in menu.lines}
    done: set[str] = set()
    results = []
    for line_id, size in [*left_out, *answer.orders]:
        line = lines.get(line_id)
        if line is None:
            result = f"{' '.join(line_id.split())[:_ID_LENGTH]}: not on the menu"
            log.warning(f"Commander: {side_name(player)}: order {result}")
            results.append(result)
            continue
        if line_id in done:
            became = _said("ordered already")
        else:
            became = orders.carry_out(line, size)
        done.add(line_id)
        results.append(f"{_name(line, size)}: {became}")
    update_statuses(game, player, now)
    return results


def _first_size(
    ordered: Size, sizes: Sequence[Size], plan: Callable[[Size], Planned]
) -> tuple[Optional[Package], str]:
    """The package in the first of the sizes it can be planned in, if any, and what
    became of the order."""
    failed: list[Planned] = []
    for size in sizes:
        planned = plan(size)
        if planned.package is None:
            failed.append(planned)
        elif not failed:
            return planned.package, _said(None)
        else:
            why = f"{failed[0].why_not()} for {ordered.value}"
            return planned.package, f"{size.value}, {why}"
    return None, _said(failed[-1].why_not())


class _Orders:
    def __init__(
        self,
        game: Game,
        player: Player,
        now: datetime,
        ato: AtoPort,
        launching: Collection[Flight],
        snapshot: LiveSnapshot,
        incursions: Collection[Incursion],
        port: RedirectPort,
    ) -> None:
        self.game = game
        self.player = player
        self.now = now
        self.ato = ato
        self.launching = set(launching)
        self.snapshot = snapshot
        self.incursions = incursions
        self.port = port
        self.planner = PackagePlanner(game, player, now)
        #: The bases that CAPs were redirected to here. That takes effect only once
        #: these are out of the mission.
        self.under_way: set[NeedKey] = set()

    def carry_out(self, line: MenuLine, size: Size) -> str:
        match line.verb:
            case Verb.PLAN:
                return self.plan(line, size)
            case Verb.CANCEL:
                return self.cancel(line)
            case Verb.INTERCEPT:
                return self.intercept(line, size)
            case Verb.REDIRECT:
                return self.redirect(line)
            case Verb.DRONE:
                return self.shoot_down(line)

    def plan(self, line: MenuLine, size: Size) -> str:
        need, needs, why_not = self._open_need(line)
        if why_not is not None:
            return _said(why_not)
        key = need.key
        if need.blocked_by:
            names = {other.key: other.target.name for other in needs}
            return _said(f"it is under {target_names(need.blocked_by, names)}")

        sizes = _TRIES[size] if has_sizes(key.kind) else (Size.NORMAL,)
        room = room_for(self.game, self.player, need)
        package, became = _first_size(
            size,
            sizes,
            lambda smaller: self.planner.plan_within(
                need, resized(line.proposals, smaller), room
            ),
        )
        if package is not None:
            add_package(self.game, self.player, self.ato, package, need)
        return became

    def cancel(self, line: MenuLine) -> str:
        package = line.package
        assert package is not None
        packages = self.game.coalition_for(self.player).ato.packages
        if not any(package is other for other in packages) or not package.flights:
            return _said("it is gone")
        if package.need is None:
            return _said("it is the player's now")
        if has_begun(package, self.launching):
            return _said("it has launched")
        if not cancel_package(
            self.game, self.player, self.ato, package, "the general's order"
        ):
            return _said("the player has it open")
        return _said(None)

    def intercept(self, line: MenuLine, size: Size) -> str:
        assert line.incursion is not None
        game, player, number = self.game, self.player, line.incursion.number
        side = game.war.side(player)
        incursion = next(
            (i for i in self.incursions if i.number == number and i.here), None
        )
        if incursion is None:
            return _said("it is gone")
        need = interception_need(incursion)
        if side.forbids(need.key):
            return _said("your superior forbids it")

        fighting = cap_on_it(
            game, player, incursion, self.snapshot, self.now, self.launching
        )
        if fighting is not None:
            return _said(f"{package_label(game, player, fighting)} is on it already")
        package, became = self._send_cap(incursion)
        if package is None:
            package, became = self._scramble(incursion, need, size)
            if package is None:
                return became
        side.general.intercepted[number] = package_label(game, player, package)
        return became

    def shoot_down(self, line: MenuLine) -> str:
        assert line.drone is not None
        needs = find_needs(self.game, self.player, self.now, reattack=True)
        drone = next(
            (
                d
                for d in open_drones(self.game, self.player, needs, self.snapshot)
                if d.label == line.drone.label
            ),
            None,
        )
        if drone is None:
            return _said("it is gone or out of reach")
        return self._scramble(drone, drone_need(drone), Size.NORMAL)[1]

    def _scramble(
        self, prey: Prey, need: Need, size: Size
    ) -> tuple[Optional[Package], str]:
        """The package of fighters from the ground sent against the prey, if any, and
        what became of the order."""
        room = room_now(self.game, self.player, self.now, self.launching)

        def plan(smaller: Size) -> Planned:
            if FIGHTERS[smaller] > room:
                return Planned(None, Reason.TOO_BIG)
            return plan_scramble(self.game, self.player, prey, smaller, self.now)

        # LIGHT has as many fighters as NORMAL.
        sizes = (Size.HEAVY, Size.NORMAL) if size is Size.HEAVY else (Size.NORMAL,)
        package, became = _first_size(size, sizes, plan)
        if package is not None:
            add_package(self.game, self.player, self.ato, package, need)
        return package, became

    def _send_cap(self, incursion: Incursion) -> tuple[Optional[Package], str]:
        """The CAP that intercepts, if any, and what became of the order then. One whose
        redirect cannot begin is passed over."""
        not_these = set(self.launching)
        while package := find_cap(
            self.game, self.player, incursion, self.snapshot, self.now, not_these
        ):
            label = package_label(self.game, self.player, package)
            [flight] = package.flights
            why_not = self._redirect(
                package, lambda: self.port.to_incursion(flight, incursion)
            )
            if why_not is None:
                return package, f"done, by {label}"
            not_these.add(flight)
        return None, ""

    def redirect(self, line: MenuLine) -> str:
        package = line.package
        assert package is not None
        packages = self.game.coalition_for(self.player).ato.packages
        if not any(package is other for other in packages) or not package.flights:
            return _said("it is gone")
        [flight] = package.flights
        if flight in self.launching:
            return _said("it has new orders already")
        if not may_redirect(
            self.game, self.player, package, self.snapshot, self.now, self.launching
        ):
            return _said("it cannot be redirected now")
        need, _, why_not = self._open_need(line)
        if why_not is None:
            why_not = self._redirect(package, lambda: self.port.to_cap(flight, need))
        if why_not is None:
            self.under_way.add(need.key)
        return _said(why_not)

    def _redirect(
        self, package: Package, begin: Callable[[], Optional[str]]
    ) -> Optional[str]:
        """Begins to redirect the package's CAP; why not, if it does not."""
        if not self.ato.may_change(package):
            return "the player has it open"
        why_not = begin()
        if why_not is None:
            self.launching.update(package.flights)
        return why_not

    def _open_need(self, line: MenuLine) -> tuple[Need, list[Need], Optional[str]]:
        """The need of the line as it is now, all needs, and why it gets no package."""
        assert line.need is not None
        key = line.need.key
        needs = find_needs(self.game, self.player, self.now, reattack=True)
        need = next((need for need in needs if need.key == key), None)
        if need is None:
            return line.need, needs, "it is gone"
        why_not = None
        if need.cover is not None:
            why_not = "a package is planned for it already"
        elif key in self.under_way:
            why_not = "a CAP is redirected to it already"
        elif self.game.war.side(self.player).forbids(key):
            why_not = "your superior forbids it"
        return need, needs, why_not


def update_statuses(game: Game, player: Player, now: datetime) -> None:
    """What a staff pass would now find of each need. Why there is no AWACS only a pass
    finds out."""
    side = game.war.side(player)
    before = {status.need.key: status for status in side.statuses}
    needs = find_needs(game, player, now, reattack=True)
    side.statuses = []
    for need in in_order(game, player, needs, side.pins):
        reason: Optional[Reason] = None
        missing: tuple[FlightType, ...] = ()
        if need.cover is not None:
            pass
        elif side.forbids(need.key):
            reason = Reason.FORBIDDEN
        elif need.blocked_by:
            reason = Reason.BLOCKED
        elif need.key.kind is not NeedKind.AWACS:
            reason = Reason.NOT_ORDERED
        elif need.key in before:
            reason, missing = before[need.key].reason, before[need.key].missing
        side.statuses.append(
            NeedStatus(need, need.cover, reason, need.key in side.pins, missing)
        )


def _name(line: MenuLine, size: Size) -> str:
    """The order without what the menu says about it, and its size if it has one."""
    name = line.text.split(" | ")[0]
    sized = line.verb is Verb.INTERCEPT or (
        line.need is not None and has_sizes(line.need.key.kind)
    )
    return f"{name} {size.value}" if sized else name


def _said(why_not: Optional[str]) -> str:
    return "done" if why_not is None else f"refused, {why_not}"
