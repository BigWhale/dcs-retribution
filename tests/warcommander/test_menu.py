"""The general's menu: what stands on it, in what order, and that trying it leaves
nothing behind."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest
from dcs.vehicles import AirDefence

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.companionlink.snapshot import LiveSnapshot
from game.game import Game
from game.theater import Player
from game.warcommander import menu as menu_module
from game.warcommander.limit import ai_aircraft, aircraft_committed
from game.warcommander.menu import Menu, MenuLine, Verb, build_menu, target_names
from game.warcommander.needs import NeedKey, NeedKind, find_needs
from game.warcommander.planner import (
    PackagePlanner,
    Size,
    drop_sead,
    resized,
    take_apart,
)
from game.warcommander.report import write_report
from tests.conftest import plan_by_hand, squadrons
from tests.warcommander.sites import SA_2, build_sites, lose
from tests.warcommander.test_decide import (
    blue_squadron,
    clock,
    disband_all,
    equip,
    game,  # noqa: F401
    kill_blocking_sites,
    let_wait,
    only,
    side,
    unblock_all,
)


@pytest.fixture(autouse=True)
def no_hurry(monkeypatch: pytest.MonkeyPatch) -> None:
    """However slow the machine is, everything is tried."""
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)


def menu_of(game: Game) -> Menu:
    """Blue's menu. Nothing in the game has changed after it."""
    before = books(game)
    menu = build_menu(game, Player.BLUE, clock(game, 0), launching=())
    assert books(game) == before
    assert [line.id for line in menu.lines] == [
        f"N{n}" for n in range(1, len(menu.lines) + 1)
    ]
    return menu


def books(game: Game) -> list[Any]:
    """The squadrons' aircraft and pilots, these in their order; the flights; the
    packages."""
    return [
        [
            (
                squadron.untasked_aircraft,
                [id(pilot) for pilot in squadron.available_pilots],
                [id(pilot) for pilot in squadron.current_roster],
                [id(pilot) for pilot in squadron.pilot_pool],
            )
            for squadron in squadrons(game)
        ],
        set(game.db.flights.objects),
        [(id(p), list(p.flights)) for p in game.blue.ato.packages],
        list(game.blue.procurement_requests),
    ]


def plans(menu: Menu) -> list[MenuLine]:
    return [line for line in menu.lines if line.verb is Verb.PLAN]


def kinds(menu: Menu) -> list[NeedKind]:
    return [line.need.key.kind for line in plans(menu) if line.need]


def size_when_planned(game: Game, line: MenuLine) -> int:
    """Plans the line's package on its own, within the limit; its aircraft."""
    assert line.need is not None
    room = game.settings.commander_limit_blue - aircraft_committed(game, Player.BLUE)
    size = Size.LIGHT if line.text.endswith("LIGHT only") else Size.NORMAL
    planner = PackagePlanner(game, Player.BLUE, clock(game, 0))
    package = planner.plan(
        line.need,
        resized(line.proposals, size),
        lambda p: drop_sead(p, lambda q: ai_aircraft(q) <= room),
    ).package
    assert package is not None, line.text
    count = ai_aircraft(package)
    take_apart(package)
    assert count <= room
    return count


def test_menu_holds_only_what_can_be_done(game: Game) -> None:
    game.settings.commander_limit_blue = 60
    # Every pilot of a trial is a recruit.
    game.settings.enable_squadron_pilot_limits = False
    for squadron in squadrons(game):
        squadron.current_roster.clear()
        squadron.available_pilots.clear()
    caps = [s.need for s in only(game, NeedKind.CAP)]
    side(game).forbidden_kinds = {NeedKind.ARMOR}
    side(game).forbidden_targets = {caps[0].key.target}
    fighters = blue_squadron(game, FlightType.BARCAP)
    covering = let_wait(game, caps[1], fighters, 2, FlightType.BARCAP)
    covering.time_over_target = clock(game, 30)
    covering.flights[0].recreate_flight_plan()

    menu = menu_of(game)

    needs = {n.key: n for n in find_needs(game, Player.BLUE, clock(game, 0))}
    assert plans(menu) and any(need.blocked_by for need in needs.values())
    for line in plans(menu):
        assert line.need is not None
        need = needs[line.need.key]
        assert need.key.kind not in (NeedKind.AWACS, NeedKind.ARMOR)
        assert need.key not in (caps[0].key, caps[1].key)
        assert not need.blocked_by
        size_when_planned(game, line)


def test_menu_without_aircraft(game: Game) -> None:
    disband_all(game)
    assert menu_of(game) == Menu([], 0)


def test_menu_light_only(game: Game) -> None:
    unblock_all(game)
    disband_all(game)
    equip(game, blue_squadron(game, FlightType.STRIKE), 2, FlightType.CAS)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 8, FlightType.TARCAP, FlightType.SEAD_SWEEP)
    # A CAS is proposed with 4 aircraft.
    game.settings.fpa_2ship_weight = game.settings.fpa_3ship_weight = 0

    [line] = menu_of(game).lines

    assert line.need and line.need.key.kind is NeedKind.CAS
    assert line.text == f"CAS {line.need.target.name} | LIGHT only"
    assert line.proposals[0][0].num_aircraft == 4
    size_when_planned(game, line)


def test_menu_at_the_limit(game: Game) -> None:
    cap, *_ = [s.need for s in only(game, NeedKind.CAP)]
    side(game).forbidden_kinds.clear()
    fighters = blue_squadron(game, FlightType.BARCAP)
    let_wait(game, cap, fighters, 2, FlightType.BARCAP)
    game.settings.commander_limit_blue = 4

    menu = menu_of(game)

    assert NeedKind.CAP in kinds(menu)
    assert all(size_when_planned(game, line) <= 2 for line in plans(menu))

    game.settings.commander_limit_blue = 3
    assert plans(menu_of(game)) == []


def test_menu_is_short(game: Game, monkeypatch: pytest.MonkeyPatch) -> None:
    unblock_all(game)
    game.settings.commander_limit_blue = 200
    with monkeypatch.context() as patch:
        patch.setattr(menu_module, "MENU_LINES", 1000)
        everything = menu_of(game)
    assert everything.left_out == 0

    menu = menu_of(game)

    assert len(menu.lines) == 40
    assert menu.left_out >= len(everything.lines) - 40 > 0
    possible, offered = Counter(kinds(everything)), Counter(kinds(menu))
    for kind, count in possible.items():
        assert offered[kind] >= min(3, count), kind


def test_menu_order_and_marks(game: Game) -> None:
    game.settings.commander_limit_blue = 200
    needs = [s.need for s in only(game, NeedKind.CAP, NeedKind.STRIKE)]
    cap = needs[0]
    strikes = [n for n in needs if n.key.kind is NeedKind.STRIKE]
    pin = min(strikes, key=lambda need: len(need.blocked_by))
    kill_blocking_sites(game, pin)
    side(game).pins.append(pin.key)
    side(game).forbidden_kinds.clear()
    fighters = blue_squadron(game, FlightType.BARCAP)
    plan_by_hand(game, 1, fighters)
    let_wait(game, cap, fighters, 2, FlightType.BARCAP)
    let_wait(game, needs[1], fighters, 2, FlightType.BARCAP).flights[0].launched = True
    found = {n.key: n for n in find_needs(game, Player.BLUE, clock(game, 0))}
    dead = next(
        line.need
        for line in menu_of(game).lines
        if line.need and line.need.key.kind is NeedKind.DEAD and line.need.opens
    )
    tried = ["13:10: not destroyed, 2 of 4 lost", "14:12: not destroyed, all lost"]
    side(game).general.attempts[dead.key] = tried

    menu = menu_of(game)

    first, second, *others = menu.lines
    assert first.pinned and first.need and first.need.key == pin.key
    assert first.text == f"STRIKE {pin.target.name} | PINNED"
    assert second.verb is Verb.CANCEL
    assert second.package is game.blue.ato.packages[1]
    assert second.text == f"CANCEL F1 (CAP {cap.target.name})"
    assert all(line.verb is Verb.PLAN and not line.pinned for line in others)
    order = [kind for kind in kinds(menu)[1:] if kind is not NeedKind.DEAD]
    assert order == sorted(order, key=lambda kind: kind.value)

    [line] = [line for line in others if line.need and line.need.key == dead.key]
    head, opens, *rest = line.text.split(" | ")
    assert head == f"DEAD {dead.target.name}"
    assert opens.startswith("opens ")
    for key in dead.opens:
        if key.kind is not NeedKind.ARMOR:
            assert found[key].target.name in opens
    assert [part for part in rest if part.startswith("tried")] == [
        f"tried {attempt}" for attempt in tried
    ]


def test_menu_names_what_else_reaches_a_site(game: Game) -> None:
    """Two sites on one spot are each under the other."""
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD)
    first, second = [
        line.need
        for line in menu_of(game).lines
        if line.need and line.need.key.kind is NeedKind.DEAD and line.need.opens
    ][:2]
    second.target.position = first.target.position

    texts = [line.text for line in menu_of(game).lines]

    for one, other in ((first, second), (second, first)):
        [text] = [t for t in texts if t.startswith(f"DEAD {one.target.name} ")]
        [under] = [p for p in text.split(" | ") if p.startswith("also under ")]
        assert other.target.name in under and one.target.name not in under


def test_menu_tells_a_sites_condition(game: Game) -> None:
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD)
    damaged, whole = build_sites(game, Player.RED, SA_2, SA_2)
    lose(damaged, AirDefence.p_19_s_125_sr)
    lose(damaged, AirDefence.S_75M_Volhov, 4)
    key = NeedKey(NeedKind.DEAD, str(damaged.id))
    side(game).general.attempts[key] = ["13:10: not destroyed, 2 of 4 lost"]

    lines = [line.text.split(" | ") for line in menu_of(game).lines]

    [parts] = [line for line in lines if line[0] == f"DEAD {damaged.name}"]
    start = parts.index("no search radar")
    assert parts[start + 1 : start + 3] == [
        "left: 1 of 1 track radar, 2 of 6 launchers, 5 of 10 units",
        "tried 13:10: not destroyed, 2 of 4 lost",
    ]
    [parts] = [line for line in lines if line[0] == f"DEAD {whole.name}"]
    assert not [p for p in parts if p.startswith(("no ", "left:"))]


def test_menu_finishes_off_a_crippled_site(game: Game) -> None:
    """Beside its `DEAD`, each with the attempts of its own kind."""
    unblock_all(game)
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD, NeedKind.FINISH)
    crippled, _ = build_sites(game, Player.RED, SA_2, SA_2)
    lose(crippled, AirDefence.p_19_s_125_sr)
    lose(crippled, AirDefence.S_75M_Volhov, 4)
    attempts = side(game).general.attempts
    for kind in (NeedKind.DEAD, NeedKind.FINISH):
        attempts[NeedKey(kind, str(crippled.id))] = [f"13:10: {kind.name} failed"]

    texts = [line.text for line in menu_of(game).lines]

    [finish] = [text for text in texts if text.startswith("FINISH ")]
    condition = (
        "no search radar | left: 1 of 1 track radar, 2 of 6 launchers, 5 of 10 units"
    )
    name = crippled.name
    assert finish == f"FINISH {name} | {condition} | tried 13:10: FINISH failed"
    dead = f"DEAD {name} | {condition} | tried 13:10: DEAD failed"
    assert texts[texts.index(finish) - 1] == dead


def test_menu_stops_trying(game: Game, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not so for pinned needs, which go past the last line too."""
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 0)
    monkeypatch.setattr(menu_module, "MENU_LINES", 1)
    cap, *_, pin = [s.need for s in only(game, NeedKind.CAP)]
    side(game).pins.append(pin.key)
    fighters = blue_squadron(game, FlightType.BARCAP)
    waiting = let_wait(game, cap, fighters, 2, FlightType.BARCAP)
    open_caps = [
        need
        for need in find_needs(game, Player.BLUE, clock(game, 0))
        if need.key.kind is NeedKind.CAP and need.cover is None
    ]

    menu = menu_of(game)

    pinned, cancel = menu.lines
    assert pinned.need and pinned.need.key == pin.key
    assert cancel.package is waiting
    assert menu.left_out == len(open_caps) - 1 > 0


def test_menu_says_why_an_attack_cannot_be_repeated(
    game: Game, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    needs = [s.need for s in only(game, NeedKind.DEAD, NeedKind.STRIKE)]
    dead = next(n for n in needs if n.key.kind is NeedKind.DEAD and n.opens)
    under = next(n for n in needs if n.blocked_by)
    general = side(game).general
    for need in (dead, under):
        general.attempts[need.key] = ["13:10: not destroyed, none lost"]
    names = {need.key: need.target.name for need in needs}
    blocked = f"STRIKE {under.target.name}: under "
    blocked += target_names(under.blocked_by, names)
    failed = f"DEAD {dead.target.name}: "

    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 0)
    assert menu_of(game).missing == [failed + "not tried", blocked]
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)
    disband_all(game)
    menu = menu_of(game)
    assert menu.missing == [failed + "no aircraft", blocked]
    now = clock(game, 0)
    snapshot = LiveSnapshot(0, "b1", 1, 0, (), 0, abs_time=now)
    report = write_report(game, Player.BLUE, now, menu, snapshot, ())
    last = report.splitlines()[-1]
    assert last == f"  Attacked before, no order now: {' | '.join(menu.missing)}"


def test_hopeless_attacks_cost_no_route(
    game: Game, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The bombers are there, but no fighters for the escort that the targets near the
    enemy's fields need: no route is planned to find that out, and nothing is left out
    that the whole planner finds."""
    game.settings.commander_limit_blue = 200
    disband_all(game)
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 12, FlightType.DEAD, FlightType.SEAD_ESCORT)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 1, FlightType.ESCORT)
    needs = [s.need for s in only(game, NeedKind.DEAD)]
    zone = game.red.threat_zone
    deep = [n for n in needs if zone.threatened_by_aircraft(n.target)]
    assert deep
    planned: list[Any] = []
    recreate = Flight.recreate_flight_plan

    def count(flight: Flight, *args: Any, **kwargs: Any) -> None:
        planned.append(flight.package.target)
        recreate(flight, *args, **kwargs)

    monkeypatch.setattr(Flight, "recreate_flight_plan", count)
    menu = menu_of(game)
    assert menu.left_out == 0
    assert not [n for n in deep if any(n.target is target for target in planned)]

    planner = PackagePlanner(game, Player.BLUE, clock(game, 0))
    possible = set()
    for need in needs:
        for size in (Size.NORMAL, Size.LIGHT):
            proposals = resized(planner.proposals(need), size)
            package = planner.plan(need, proposals, lambda _: None).package
            if package is not None:
                possible.add(need.key)
                take_apart(package)
    assert {line.need.key for line in plans(menu) if line.need} == possible
