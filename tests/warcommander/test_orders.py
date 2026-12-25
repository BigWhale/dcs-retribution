"""What becomes of a general's answer: read, then each order checked and carried
out."""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any, Optional, cast

import pytest
from dcs.planes import AV8BNA
from dcs.vehicles import AirDefence

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.data.weapons import WeaponType
from game.game import Game
from game.squadrons import Squadron
from game.theater import Player
from game.warcommander import menu as menu_module
from game.warcommander.limit import ai_aircraft, aircraft_committed
from game.warcommander.menu import Menu, MenuLine, Verb, build_menu
from game.warcommander.needs import NeedKind
from game.warcommander.orders import RedirectPort, carry_out, read_answer
from game.warcommander.planner import Size
from tests.warcommander.sites import SA_2, build_sites, lose
from tests.warcommander.test_contacts import snapshot
from tests.warcommander.test_decide import (
    PlainAto,
    assert_books_hold,
    blue_squadron,
    clock,
    disband_all,
    equip,
    game,  # noqa: F401
    let_wait,
    only,
    side,
    unblock_all,
)


@pytest.fixture(autouse=True)
def no_hurry(monkeypatch: pytest.MonkeyPatch) -> None:
    """However slow the machine is, every need is tried for the menu."""
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)


def menu_of(game: Game) -> Menu:
    return build_menu(game, Player.BLUE, clock(game, 0), launching=())


def answer(*orders: tuple[str, Any], **texts: str) -> dict[str, Any]:
    """The model's JSON."""
    listed = [{"id": line_id, "size": size} for line_id, size in orders]
    return {"assessment": "", "plan": "", **texts, "orders": listed}


def carry(
    game: Game,
    menu: Menu,
    *orders: tuple[str, Any],
    in_dialog: Collection[Package] = (),
    launching: Collection[Flight] = (),
) -> list[str]:
    """Blue's results a minute after the menu. No aircraft or pilot is lost, and the
    limit holds."""

    ato = PlainAto(game, Player.BLUE)
    ato.in_dialog = in_dialog
    results = carry_out(
        game,
        Player.BLUE,
        clock(game, 1),
        menu,
        read_answer(answer(*orders)),
        ato,
        launching,
        snapshot(game, 1),
        (),
        cast(RedirectPort, None),  # none is ordered
    )
    assert_books_hold(game)
    assert aircraft_committed(game, Player.BLUE) <= game.settings.commander_limit_blue
    return results


def planned(game: Game) -> list[str]:
    """The packages in blue's ATO."""
    return [
        f"{p.need.kind.name if p.need else 'by hand'} {p.target.name}"
        for p in game.blue.ato.packages
    ]


def caps_only(game: Game, aircraft: int) -> tuple[Squadron, Menu]:
    """Blue needs nothing but CAPs, and has so many fighters for them."""
    disband_all(game)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, aircraft, FlightType.BARCAP)
    only(game, NeedKind.CAP)
    return fighters, menu_of(game)


def cas_only(game: Game, aircraft: int) -> MenuLine:
    """The line of the only CAS, proposed with 4 aircraft; blue has so many."""
    unblock_all(game)
    disband_all(game)
    equip(game, blue_squadron(game, FlightType.STRIKE), aircraft, FlightType.CAS)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 8, FlightType.TARCAP, FlightType.SEAD_SWEEP)
    game.settings.fpa_2ship_weight = game.settings.fpa_3ship_weight = 0
    [line] = menu_of(game).lines
    return line


def cas_aircraft(game: Game) -> int:
    [package] = game.blue.ato.packages
    return sum(f.count for f in package.flights if f.flight_type is FlightType.CAS)


@pytest.mark.parametrize(
    "orders, said, flown",
    [
        ([("N2", "NORMAL"), ("N1", "NORMAL")], ["{2}: done", "{1}: done"], [2, 1]),
        ([], [], []),
        (
            [("N99", "NORMAL"), ("N1", "NORMAL")],
            ["N99: not on the menu", "{1}: done"],
            [1],
        ),
        ([("no\nid " * 9, "NORMAL")], ["no id no id no id no: not on the menu"], []),
        (
            [("N1", "NORMAL"), ("N1", "HEAVY"), ("N2", "NORMAL")],
            ["{1}: done", "{1}: refused, ordered already", "{2}: done"],
            [1, 2],
        ),
        (
            [("N1", "NORMAL"), ("N2", "NORMAL"), ("N3", "NORMAL")],
            ["{1}: done", "{2}: done", "{3}: refused, no aircraft"],
            [1, 2],
        ),
        ([("N1", "HUGE"), ("N2", None)], ["{1}: done", "{2}: done"], [1, 2]),
        (
            [("X", "NORMAL")] * 8 + [("N1", "NORMAL")],
            ["X: not on the menu"] * 8,
            [],
        ),
    ],
)
def test_every_order_has_a_result(
    game: Game, orders: list[tuple[str, Any]], said: list[str], flown: list[int]
) -> None:
    _, menu = caps_only(game, 4)
    names = ["", *(line.text for line in menu.lines)]

    results = carry(game, menu, *orders)

    assert results == [line.format(*names) for line in said]
    assert planned(game) == [names[n] for n in flown]
    for package in game.blue.ato.packages:
        assert package.need is not None
        assert side(game).packages[package.need] is package


def test_texts_are_cut_and_unknown_sizes_normal() -> None:
    read = read_answer(answer(("N1", "HUGE"), assessment="a" * 201, plan="p" * 301))

    assert read.assessment == "a" * 200
    assert read.plan == "p" * 300
    assert read.orders == [("N1", Size.NORMAL)]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "N1",
        [],
        {},
        {"assessment": "", "plan": ""},
        {"assessment": "", "plan": None, "orders": []},
        {"assessment": 1, "plan": "", "orders": []},
        {"assessment": "", "plan": "", "orders": {"id": "N1"}},
        {"assessment": "", "plan": "", "orders": ["N1"]},
        {"assessment": "", "plan": "", "orders": [{"size": "NORMAL"}]},
        {"assessment": "", "plan": "", "orders": [{"id": 1, "size": "NORMAL"}]},
    ],
)
def test_wrong_shape(raw: Any) -> None:
    with pytest.raises(ValueError):
        read_answer(raw)


def test_need_gone_since_the_report(game: Game) -> None:
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD, NeedKind.CAP)
    menu = menu_of(game)
    lines = [line for line in menu.lines if line.need]
    dead = next(n for n in lines if n.need and n.need.key.kind is NeedKind.DEAD)
    cap = next(n for n in lines if n.need and n.need.key.kind is NeedKind.CAP)
    assert dead.need is not None
    for unit in dead.need.target.strike_targets:
        unit.alive = False

    results = carry(game, menu, (dead.id, "HEAVY"), (cap.id, "NORMAL"))

    name = f"DEAD {dead.need.target.name}"
    assert results == [f"{name} HEAVY: refused, it is gone", f"{cap.text}: done"]
    assert planned(game) == [cap.text]


def forbid(game: Game, line: MenuLine) -> str:
    assert line.need is not None
    side(game).forbidden_targets.add(line.need.key.target)
    return "your superior forbids it"


def plan_it_by_hand(game: Game, line: MenuLine) -> str:
    assert line.need is not None
    striker = blue_squadron(game, FlightType.STRIKE)
    let_wait(game, line.need, striker, 2, FlightType.CAS).need = None
    return "a package is planned for it already"


def block(game: Game, line: MenuLine) -> str:
    game.settings.ownfor_autoplanner_aggressiveness = 0
    [cas] = [
        need
        for need in menu_module.find_needs(game, Player.BLUE, clock(game, 0))
        if line.need and need.key == line.need.key
    ]
    assert cas.blocked_by
    return "it is under "


@pytest.mark.parametrize("change", [forbid, plan_it_by_hand, block])
def test_refused_by_what_changed_since(
    game: Game, change: Callable[[Game, MenuLine], str]
) -> None:
    line = cas_only(game, 8)
    menu = menu_of(game)
    why = change(game, line)
    before = planned(game)

    [result] = carry(game, menu, (line.id, "LIGHT"))

    assert result.startswith(f"{line.text} LIGHT: refused, {why}")
    assert planned(game) == before


@pytest.mark.parametrize(
    "aircraft, ordered, said, flown",
    [
        (6, "HEAVY", "done", 6),
        (4, "HEAVY", "NORMAL, no aircraft for HEAVY", 4),
        (2, "HEAVY", "LIGHT, no aircraft for HEAVY", 2),
        (2, "NORMAL", "LIGHT, no aircraft for NORMAL", 2),
        (6, "LIGHT", "done", 2),
    ],
)
def test_heavy_becomes_normal(
    game: Game, aircraft: int, ordered: str, said: str, flown: int
) -> None:
    """A size that cannot be had becomes the next smaller one that can."""
    line = cas_only(game, aircraft)

    results = carry(game, menu_of(game), (line.id, ordered))

    name = line.text.split(" | ")[0]
    assert results == [f"{name} {ordered}: {said}"]
    assert cas_aircraft(game) == flown


def test_the_limit(game: Game) -> None:
    """It takes a size down, and refuses what does not fit at all."""
    line = cas_only(game, 8)
    assert carry(game, menu_of(game), (line.id, "NORMAL")) == [
        f"{line.text} NORMAL: done"
    ]
    [package] = game.blue.ato.packages
    size = ai_aircraft(package)
    game.blue.ato.packages.clear()
    for flight in list(package.flights):
        package.remove_flight(flight)

    game.settings.commander_limit_blue = size + 1
    menu = menu_of(game)
    game.settings.commander_limit_blue = 1
    [refused] = carry(game, menu, (line.id, "HEAVY"))
    game.settings.commander_limit_blue = size + 1
    [smaller] = carry(game, menu, (line.id, "HEAVY"))

    assert refused == f"{line.text} HEAVY: refused, no room under the limit"
    assert smaller == f"{line.text} HEAVY: NORMAL, no room under the limit for HEAVY"
    assert cas_aircraft(game) == 4


def test_attack_ordered_again(game: Game) -> None:
    """Its aircraft still fly home."""
    line = cas_only(game, 8)
    carry(game, menu_of(game), (line.id, "NORMAL"))
    [first] = game.blue.ato.packages
    for flight in first.flights:
        flight.launched = True
    first.attack_over = True

    assert carry(game, menu_of(game), (line.id, "LIGHT")) == [
        f"{line.text} LIGHT: done"
    ]

    assert first is game.blue.ato.packages[0] and len(planned(game)) == 2


def test_finish_off_a_crippled_site(game: Game) -> None:
    """A few attackers without anti-radar missiles, which the Harrier's load for BAI
    has, and a light escort. No DEAD on the site goes at the same time."""
    unblock_all(game)
    disband_all(game)
    game.settings.commander_limit_blue = 200
    harriers = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.aircraft.dcs_unit_type is AV8BNA
    )
    equip(
        game,
        harriers,
        12,
        FlightType.BAI,
        FlightType.DEAD,
        FlightType.SEAD_ESCORT,
        FlightType.SEAD_SWEEP,
        FlightType.SEAD,
    )
    equip(game, blue_squadron(game, FlightType.BARCAP), 4, FlightType.ESCORT)
    [site] = build_sites(game, Player.RED, SA_2)
    lose(site, AirDefence.p_19_s_125_sr)
    only(game, NeedKind.DEAD, NeedKind.FINISH)
    menu = menu_of(game)
    lines = {
        line.need.key.kind: line
        for line in menu.lines
        if line.need and line.need.target is site
    }
    finish, dead = lines[NeedKind.FINISH], lines[NeedKind.DEAD]

    results = carry(game, menu, (finish.id, "NORMAL"), (dead.id, "NORMAL"))

    assert results == [
        f"FINISH {site.name} NORMAL: done",
        f"DEAD {site.name} NORMAL: refused, a package is planned for it already",
    ]
    [package] = game.blue.ato.packages
    flights = {f.flight_type: f for f in package.flights}
    assert len(flights) == len(package.flights)
    sizes = {task: flight.count for task, flight in flights.items()}
    escort = sizes.pop(FlightType.ESCORT, 2)  # by where the site is
    assert escort == 2
    assert sizes == {FlightType.BAI: 3, FlightType.SEAD_ESCORT: 2}
    attackers = flights[FlightType.BAI]
    assert not attackers.any_member_has_weapon_of_type(WeaponType.ARM)
    for member in attackers.iter_members():
        assert any("GBU-54" in w.name for w in member.loadout.pylons.values() if w)


def cancel_menu(game: Game) -> tuple[Package, Menu]:
    """A waiting CAP that holds 2 of blue's 4 fighters, and the menu with it first."""
    fighters, _ = caps_only(game, 4)
    [cap, *_] = [s.need for s in side(game).statuses if s.need.key.kind is NeedKind.CAP]
    package = let_wait(game, cap, fighters, 2, FlightType.BARCAP)
    package.time_over_target = clock(game, 30)
    package.flights[0].recreate_flight_plan()
    menu = menu_of(game)
    assert menu.lines[0].verb is Verb.CANCEL
    assert menu.lines[0].text == f"CANCEL F1 (CAP {package.target.name})"
    return package, menu


def test_cancel_frees_aircraft(game: Game) -> None:
    package, menu = cancel_menu(game)
    cancel, first, second, *_ = menu.lines
    assert package.need is not None
    side(game).packages[package.need] = package

    results = carry(game, menu, *((n.id, "NORMAL") for n in (cancel, first, second)))

    assert results == [f"{n.text}: done" for n in (cancel, first, second)]
    assert planned(game) == [first.text, second.text]
    assert package.need not in side(game).packages


def test_cancel_open_in_a_dialog(game: Game) -> None:
    package, menu = cancel_menu(game)
    cancel, other, *_ = menu.lines

    results = carry(
        game, menu, (cancel.id, "NORMAL"), (other.id, "NORMAL"), in_dialog=[package]
    )

    assert results == [
        f"{cancel.text}: refused, the player has it open",
        f"{other.text}: done",
    ]
    assert game.blue.ato.packages[0] is package and package.flights


@pytest.mark.parametrize(
    "since, why",
    [
        ("launched", "it has launched"),
        ("launching", "it has launched"),
        ("the player's", "it is the player's now"),
        ("gone", "it is gone"),
    ],
)
def test_cancel_too_late(game: Game, since: str, why: str) -> None:
    package, menu = cancel_menu(game)
    launching: Collection[Flight] = ()
    if since == "launched":
        package.flights[0].launched = True
    elif since == "launching":
        launching = package.flights
    elif since == "the player's":
        package.need = None
    else:
        PlainAto(game, Player.BLUE).cancel(package)
    before = planned(game)

    results = carry(game, menu, (menu.lines[0].id, "NORMAL"), launching=launching)

    assert results == [f"{menu.lines[0].text}: refused, {why}"]
    assert planned(game) == before


@pytest.mark.parametrize("unpinned", [False, True])
def test_pinned_is_ordered_anyway(game: Game, unpinned: bool) -> None:
    """Before the general's own orders; not once the user has unpinned it."""
    disband_all(game)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 2, FlightType.BARCAP)
    pin = only(game, NeedKind.CAP)[-1].need
    side(game).pins.append(pin.key)
    menu = menu_of(game)
    pinned, other, *_ = menu.lines
    assert pinned.text == f"CAP {pin.target.name} | PINNED"
    if unpinned:
        side(game).pins.clear()

    results = carry(game, menu, (other.id, "NORMAL"))

    name = f"CAP {pin.target.name}"
    if unpinned:
        assert results == [f"{other.text}: done"]
        assert planned(game) == [other.text]
    else:
        assert results == [f"{name}: done", f"{other.text}: refused, no aircraft"]
        assert planned(game) == [name]
