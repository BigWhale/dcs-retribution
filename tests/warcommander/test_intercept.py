"""Fighters that scramble against an incursion: their package, the order for it, and
that it is ordered once. Who goes when a CAP is there: `test_redirect`.

Played on a generated game of Wargames. Two bombers of red's come for the field of
blue's only fighters, seen by an AWACS (`Sky`).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from game.ato.flightplans.interception import InterceptionFlightPlan
from game.ato.flighttype import FlightType
from game.ato.starttype import StartType
from game.companionlink.snapshot import LiveSnapshot
from game.game import Game
from game.squadrons import Squadron
from game.theater import Airfield, Player
from game.theater.theatergroundobject import SamGroundObject
from game.warcommander import menu as menu_module
from game.warcommander.contacts import Incursion
from game.warcommander.decide import run_pass
from game.warcommander.menu import Menu, MenuLine, Verb, build_menu
from game.warcommander.needs import NeedKey, NeedKind
from game.warcommander.orders import RedirectPort, carry_out, read_answer
from game.warcommander.planner import Size
from game.warcommander.report import write_report
from tests.conftest import save_and_load
from tests.warcommander.test_contacts import NM, Sky, aircraft, snapshot
from tests.warcommander.test_decide import (
    PlainAto,
    assert_books_hold,
    clock,
    disband_all,
    equip,
    game,  # noqa: F401
    only,
    side,
    unblock_all,
)
from tests.warcommander.test_report import part

BLUE = Player.BLUE


@pytest.fixture(autouse=True)
def no_hurry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)


@dataclass
class Scene:
    game: Game
    fighters: Squadron
    sky: Sky

    @property
    def incursions(self) -> list[Incursion]:
        return self.sky.tracker.incursions

    def snapshot(self) -> LiveSnapshot:
        units = [*self.sky.units.values(), self.sky.awacs]
        return snapshot(self.game, self.sky.minutes, *units)

    def menu(self) -> Menu:
        now = clock(self.game, self.sky.minutes)
        shot = self.snapshot()
        return build_menu(self.game, BLUE, now, (), self.incursions, shot)

    def order(self, line: MenuLine, size: Size) -> list[str]:
        """Blue's results. No aircraft or pilot is lost."""
        orders = [{"id": line.id, "size": size.value}]
        results = carry_out(
            self.game,
            BLUE,
            clock(self.game, self.sky.minutes),
            Menu([line], 0),
            read_answer({"assessment": "", "plan": "", "orders": orders}),
            PlainAto(self.game, BLUE),
            (),
            self.snapshot(),
            self.incursions,
            cast(RedirectPort, None),  # there is no CAP
        )
        assert_books_hold(self.game)
        return results


@pytest.fixture
def scene(game: Game) -> Scene:  # noqa: F811
    """All other kinds of need are forbidden. The bombers are some 40 NM out."""
    disband_all(game)
    fighters = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if isinstance(s.location, Airfield)
        and s.primary_task is FlightType.BARCAP
        and s.aircraft.max_group_size >= 4
    )
    equip(game, fighters, 8, FlightType.BARCAP)
    only(game, NeedKind.INTERCEPT)
    base = fighters.location
    bombers = [
        aircraft(f"R-{n}", "Su-24M", base, 0, 48 + n / 10, 180, side=1)
        for n in range(2)
    ]
    sky = Sky(game, *bombers, player=BLUE)
    sky.awacs = aircraft("AWACS-1", "E-3A", base, 0, 0, 0)
    sky.fly(1)
    [incursion] = sky.tracker.incursions
    assert incursion.here and incursion.base is base
    return Scene(game, fighters, sky)


@pytest.mark.parametrize("size, count", [(Size.LIGHT, 2), (Size.HEAVY, 4)])
def test_scramble(scene: Scene, size: Size, count: int, tmp_path: Path) -> None:
    game, base = scene.game, scene.fighters.location  # noqa: F811
    for pilot in scene.fighters.available_pilots[-5:]:
        pilot.player = True  # the next to be chosen
    menu = scene.menu()
    [line] = menu.lines
    assert line.text == f"INTERCEPT X1 | by fighters from {base.name}"

    def reported() -> str:
        now = clock(game, scene.sky.minutes)
        report = write_report(
            game, BLUE, now, menu, scene.snapshot(), (), scene.incursions
        )
        [incursion] = part(report, "INCURSIONS")
        return incursion

    start = f"  X1 2 Su-24M Fencer-D | 40 NM from {base.name} | "
    assert reported() == f"{start}not intercepted"
    assert scene.order(line, size) == [f"INTERCEPT X1 {size.value}: done"]
    assert reported() == f"{start}intercepted by F1"

    [package] = game.blue.ato.packages
    assert package.need == NeedKey(NeedKind.INTERCEPT, "X1")
    assert package.target is base
    [flight] = package.flights
    assert (flight.count, flight.client_count) == (count, 0)
    assert flight.start_type is StartType.RUNWAY
    assert flight.flight_plan.startup_time() == clock(game, scene.sky.minutes)
    assert flight.intercepts == ("R",)
    plan = flight.flight_plan
    assert isinstance(plan, InterceptionFlightPlan)
    track = plan.layout.patrol_start.position
    assert base.position.distance_to_point(track) < 60 * NM
    assert plan.patrol_end_time - plan.patrol_start_time == timedelta(minutes=20)

    # Once, whatever becomes of it, after a load too. Who comes near it now is new.
    game.blue.ato.remove_package(package)
    scene.sky.units["J-1"] = replace(
        scene.sky.units["R-1"], name="J-1", group="J", type="MiG-29S"
    )
    scene.sky.fly(1 / 6)
    assert [(i.label, i.groups) for i in scene.incursions] == [
        ("X1", ("R",)),
        ("X2", ("J",)),
    ]
    assert [ln.text.split(" | ")[0] for ln in scene.menu().lines] == ["INTERCEPT X2"]
    loaded = save_and_load(game, tmp_path / "scramble.retribution")
    sky = Sky(loaded, *scene.sky.units.values(), player=BLUE)
    sky.awacs = scene.sky.awacs
    sky.fly(1 / 6)
    after = Scene(loaded, scene.fighters, sky)
    assert [i.label for i in after.incursions] == ["X1", "X2"]
    assert [ln.text.split(" | ")[0] for ln in after.menu().lines] == ["INTERCEPT X2"]


def test_drone(scene: Scene) -> None:
    """No incursion, but an order of its own, the last on the menu."""
    game, base = scene.game, scene.fighters.location  # noqa: F811
    side(game).forbidden_kinds.discard(NeedKind.DRONE)
    drone = replace(
        aircraft("D-1", "WingLoong-I", base, 0, 30, 0, side=1), group="JTAC Red Alpha"
    )
    scene.sky.units["D-1"] = drone
    assert scene.sky.look() == []
    assert [i.groups for i in scene.incursions] == [("R",)]
    unblock_all(game)
    incursion, line = scene.menu().lines
    assert incursion.verb is Verb.INTERCEPT
    assert line.text == (
        f"DRONE JTAC Red Alpha | 1 WingLoong-I, 30 NM from {base.name} | "
        f"by 2 fighters from {base.name}"
    )

    assert scene.order(line, Size.HEAVY) == ["DRONE JTAC Red Alpha: done"]
    [package] = game.blue.ato.packages
    assert package.need == NeedKey(NeedKind.DRONE, "JTAC Red Alpha")
    [flight] = package.flights
    assert (flight.count, flight.intercepts) == (2, ("JTAC Red Alpha",))
    assert [ln.verb for ln in scene.menu().lines] == [Verb.INTERCEPT, Verb.CANCEL]
    assert side(game).general.intercepted == {}
    # A pass of the staff leaves it.
    now = clock(game, scene.sky.minutes)
    run_pass(game, BLUE, now, PlainAto(game, BLUE), (), staff=True)
    assert package in game.blue.ato.packages

    # Its replacement has the same name; the package is over by then.
    game.blue.ato.remove_package(package)
    assert [ln.verb for ln in scene.menu().lines] == [Verb.INTERCEPT, Verb.DRONE]
    scene.sky.units.clear()
    assert scene.order(line, Size.LIGHT) == [
        "DRONE JTAC Red Alpha: refused, it is gone or out of reach"
    ]


def test_drone_under_air_defences(scene: Scene) -> None:
    game = scene.game  # noqa: F811
    side(game).forbidden_kinds.discard(NeedKind.DRONE)
    site = next(
        s
        for cp in game.theater.control_points_for(Player.RED)
        for s in cp.ground_objects
        if isinstance(s, SamGroundObject) and s.max_threat_range().nautical_miles > 10
    )
    drone = aircraft("D-1", "WingLoong-I", site, 0, 0, 0, side=1)
    scene.sky.units["D-1"] = replace(drone, group="JTAC Red Alpha")
    assert [ln.verb for ln in scene.menu().lines] == [Verb.INTERCEPT]


def test_scramble_comes_first(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when there is no time for anything else."""
    side(scene.game).forbidden_kinds.discard(NeedKind.CAP)
    assert [ln.verb for ln in scene.menu().lines][:2] == [Verb.INTERCEPT, Verb.PLAN]
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 0)
    menu = scene.menu()
    assert [ln.verb for ln in menu.lines] == [Verb.INTERCEPT] and menu.left_out


def few(scene: Scene) -> str:
    equip(scene.game, scene.fighters, 3, FlightType.BARCAP)
    return "NORMAL, no aircraft for HEAVY"


def little_room(scene: Scene) -> str:
    scene.game.settings.commander_limit_blue = 3
    return "NORMAL, no room under the limit for HEAVY"


def at_the_limit(scene: Scene) -> str:
    scene.game.settings.commander_limit_blue = 1
    return "refused, no room under the limit"


def none_left(scene: Scene) -> str:
    equip(scene.game, scene.fighters, 1, FlightType.BARCAP)
    return "refused, no aircraft"


def too_far(scene: Scene) -> str:
    for name, unit in scene.sky.units.items():
        scene.sky.units[name] = replace(unit, x=unit.x + 70 * NM)
    scene.sky.look()
    scene.sky.fly(1 / 6)
    [incursion] = scene.incursions
    if not incursion.here:
        return "refused, it is gone"
    return "refused, no aircraft"


def forbidden(scene: Scene) -> str:
    side(scene.game).forbidden_kinds.add(NeedKind.INTERCEPT)
    return "refused, your superior forbids it"


def lost_from_sight(scene: Scene) -> str:
    scene.sky.units.clear()
    scene.sky.fly(1)
    assert len(scene.incursions) == 1
    return "refused, it is gone"


def shot_down(scene: Scene) -> str:
    scene.game.live.dead.update(scene.sky.units)
    scene.sky.units.clear()
    scene.sky.fly(1 / 6)
    return "refused, it is gone"


@pytest.mark.parametrize(
    "change",
    [
        few,
        little_room,
        at_the_limit,
        none_left,
        too_far,
        forbidden,
        lost_from_sight,
        shot_down,
    ],
)
def test_scramble_that_cannot_be_had(scene: Scene, change: object) -> None:
    [line] = scene.menu().lines
    assert callable(change)
    became = change(scene)
    assert scene.order(line, Size.HEAVY) == [f"INTERCEPT X1 HEAVY: {became}"]
    flown = [f.count for p in scene.game.blue.ato.packages for f in p.flights]
    refused = "refused" in became
    assert flown == ([] if refused else [2])
    assert side(scene.game).general.intercepted == ({} if refused else {1: "F1"})
    if refused:
        assert scene.menu().lines == []


@pytest.mark.parametrize("staff", [True, False])
def test_fixed_order_leaves_it(scene: Scene, staff: bool) -> None:
    game = scene.game  # noqa: F811
    equip(game, scene.fighters, 2, FlightType.BARCAP)
    [line] = scene.menu().lines
    scene.order(line, Size.NORMAL)
    [package] = game.blue.ato.packages
    side(game).forbidden_kinds.clear()

    def a_pass() -> None:
        now = clock(game, scene.sky.minutes)
        run_pass(game, BLUE, now, PlainAto(game, BLUE), (), staff=staff)

    a_pass()
    assert package in game.blue.ato.packages and package.flights
    # A pinned CAP finds no other fighters.
    cap = next(s for s in side(game).statuses if s.need.key.kind is NeedKind.CAP)
    side(game).pins.append(cap.need.key)
    side(game).cooldowns.clear()
    a_pass()
    assert package in game.blue.ato.packages
