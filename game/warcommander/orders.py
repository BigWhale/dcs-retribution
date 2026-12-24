"""Carries out what a general answered.

`read_answer` takes the model's JSON for what it is: the schema it was given is no
guarantee. `carry_out` then does the orders one by one, each checked against the
game as it is now, not as the report said: the user, the war and the orders before
it may have changed what can be done. An order that fails leaves the others alone.

A package that cannot be had in the size ordered is planned in the next smaller one.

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
from game.warcommander.contacts import Raid
from game.warcommander.decide import AtoPort, add_package, cancel_package, in_order
from game.warcommander.general import Answer
from game.warcommander.intercept import FIGHTERS, interception_need, plan_interception
from game.warcommander.limit import has_begun, room_for
from game.warcommander.menu import Menu, MenuLine, Verb, target_names
from game.warcommander.needs import Need, NeedKey, NeedKind, find_needs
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

#: The orders carried out here; `act` does the others.
_PACKAGE_VERBS = frozenset({Verb.PLAN, Verb.CANCEL})

#: How a result begins that says why nothing became of the order.
_REFUSED = "refused, "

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

    def to_raid(self, flight: Flight, raid: Raid) -> Optional[str]: ...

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
    act: Callable[[MenuLine, Size], str],
) -> list[str]:
    """Carries out the answer to the report with this menu; one line for each order
    says what became of it. The pinned needs it left out go first, unless the user
    unpinned them since. `launching` holds the flights on their way into the mission.
    `act` carries out the lines about raids and those that redirect a CAP, and says what
    became of them, such as "done" (`intercept`, `redirect`). Of two orders for one
    flight the first counts that is no refusal."""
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
    orders = _Orders(game, player, now, ato, launching)
    lines = {line.id: line for line in menu.lines}
    done: set[str] = set()
    # The CAPs that got new orders here, and the bases they go to. That takes effect
    # only once they are out of the mission.
    redirected: list[Package] = []
    under_way: set[NeedKey] = set()
    results = []
    for line_id, size in [*left_out, *answer.orders]:
        line = lines.get(line_id)
        if line is None:
            result = f"{' '.join(line_id.split())[:_ID_LENGTH]}: not on the menu"
            log.warning(f"Commander: {side_name(player)}: order {result}")
            results.append(result)
            continue
        if line_id in done:
            became = "refused, ordered already"
        elif any(line.package is package for package in redirected):
            became = _said("it has new orders already")
        elif line.need is not None and line.need.key in under_way:
            became = _said("a CAP is redirected to it already")
        elif line.verb not in _PACKAGE_VERBS:
            became = act(line, size)
            if line.package is not None and not became.startswith(_REFUSED):
                redirected.append(line.package)
                if line.need is not None:
                    under_way.add(line.need.key)
        elif line.verb is Verb.PLAN:
            became = orders.plan(line, size)
        else:
            became = orders.cancel(line)
        done.add(line_id)
        results.append(f"{_name(line, size)}: {became}")
    orders.update_statuses()
    return results


def intercept(
    game: Game,
    player: Player,
    now: datetime,
    raid: Raid,
    size: Size,
    ato: AtoPort,
    raids: Collection[Raid],
) -> str:
    """Scrambles fighters against the raid, one of a menu line, and says what became of
    the order. `raids` are those that are not over now. That the raid is met already
    since the menu is no reason against it."""
    if raid not in raids:
        return _said("the raid is over")
    need = interception_need(raid)
    if game.war.side(player).forbids(need.key):
        return _said("your superior forbids it")
    room = room_for(game, player, need)

    def plan(smaller: Size) -> Planned:
        if FIGHTERS[smaller] > room:
            return Planned(None, Reason.TOO_BIG)
        return plan_interception(game, player, raid, smaller, now)

    # LIGHT has as many fighters as NORMAL.
    sizes = (Size.HEAVY, Size.NORMAL) if size is Size.HEAVY else (Size.NORMAL,)
    package, became = _first_size(size, sizes, plan)
    if package is not None:
        add_package(game, player, ato, package, need)
    return became


def redirect(
    game: Game,
    player: Player,
    now: datetime,
    line: MenuLine,
    snapshot: LiveSnapshot,
    ato: AtoPort,
    raids: Collection[Raid],
    port: RedirectPort,
) -> str:
    """Has the CAP of the menu line redirected, and says what became of the order.
    `snapshot` is the newest, `raids` are those that are not over now."""
    package = line.package
    assert package is not None
    packages = game.coalition_for(player).ato.packages
    if not any(package is other for other in packages) or not package.flights:
        return _said("it is gone")
    if not ato.may_change(package):
        return _said("the player has it open")
    if not may_redirect(game, player, package, snapshot, now):
        return _said("it cannot be redirected now")
    [flight] = package.flights
    side = game.war.side(player)
    if line.raid is not None:
        if line.raid not in raids:
            return _said("the raid is over")
        if side.forbids(interception_need(line.raid).key):
            return _said("your superior forbids it")
        return _said(port.to_raid(flight, line.raid))

    assert line.need is not None
    key = line.need.key
    needs = find_needs(game, player, now, reattack=True)
    need = next((need for need in needs if need.key == key), None)
    if need is None:
        return _said("the base needs none")
    if need.cover is not None:
        return _said("a package is planned for it already")
    if side.forbids(key):
        return _said("your superior forbids it")
    return _said(port.to_cap(flight, need))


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
    ) -> None:
        self.game = game
        self.player = player
        self.now = now
        self.ato = ato
        self.launching = launching
        self.planner = PackagePlanner(game, player, now)

    def plan(self, line: MenuLine, size: Size) -> str:
        assert line.need is not None
        key = line.need.key
        needs = find_needs(self.game, self.player, self.now, reattack=True)
        need = next((need for need in needs if need.key == key), None)
        if need is None:
            return _said("it is gone")
        if need.cover is not None:
            return _said("a package is planned for it already")
        if self.game.war.side(self.player).forbids(key):
            return _said("your superior forbids it")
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

    def update_statuses(self) -> None:
        """What a staff pass would now find of each need. Why there is no AWACS only
        a pass finds out."""
        side = self.game.war.side(self.player)
        before = {status.need.key: status for status in side.statuses}
        needs = find_needs(self.game, self.player, self.now, reattack=True)
        side.statuses = []
        for need in in_order(self.game, self.player, needs, side.pins):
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
    return "done" if why_not is None else f"{_REFUSED}{why_not}"
