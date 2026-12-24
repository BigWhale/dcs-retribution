"""Fighters that scramble against a raid: where they meet it, their package, the order
for it, and what becomes of it.

Played on a generated game of Wargames. Two bombers of red's come for the field of
blue's only fighters, seen by an AWACS (`Sky`).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

from game.ato.flight import Flight
from game.ato.flightplans.interception import InterceptionFlightPlan
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.launching import due_flights
from game.game import Game
from game.squadrons import Squadron
from game.theater import Airfield, ControlPoint, Player
from game.utils import Speed, knots, meters, nautical_miles
from game.warcommander import menu as menu_module
from game.warcommander.contacts import Contact, Raid, met_by
from game.warcommander.decide import run_pass
from game.warcommander.general import GeneralEvent
from game.warcommander.intercept import meeting_point, plan_interception
from game.warcommander.menu import Menu, MenuLine, Verb, build_menu
from game.warcommander.needs import NeedKey, NeedKind
from game.warcommander.orders import carry_out, intercept, read_answer
from game.warcommander.planner import Size, take_apart
from game.warcommander.report import write_report
from game.warcommander.watch import WarWatch
from tests.conftest import save_and_load
from tests.warcommander.test_contacts import NM, SPEED, Sky, aircraft, bases, snapshot
from tests.warcommander.test_decide import (
    PlainAto,
    assert_books_hold,
    clock,
    disband_all,
    equip,
    game,  # noqa: F401
    only,
    side,
)
from tests.warcommander.test_report import part
from tests.warcommander.test_watch import launch

BLUE = Player.BLUE


@pytest.fixture(autouse=True)
def no_hurry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)


@dataclass
class Raided:
    game: Game
    fighters: Squadron
    sky: Sky
    raid: Raid

    @property
    def field(self) -> ControlPoint:
        return self.fighters.location

    @property
    def minutes(self) -> float:
        return self.sky.minutes

    def menu(self) -> Menu:
        now = clock(self.game, self.minutes)
        return build_menu(self.game, BLUE, now, (), self.sky.tracker.raids)

    def order(self, line: MenuLine, size: Size) -> list[str]:
        """Blue's results. No aircraft or pilot is lost."""
        now, ato = clock(self.game, self.minutes), PlainAto(self.game, BLUE)

        def act(line: MenuLine, size: Size) -> str:
            assert line.verb is Verb.INTERCEPT and line.raid is not None
            raids = self.sky.tracker.raids
            return intercept(self.game, BLUE, now, line.raid, size, ato, raids)

        orders = [{"id": line.id, "size": size.value}]
        answer = read_answer({"assessment": "", "plan": "", "orders": orders})
        results = carry_out(self.game, BLUE, now, Menu([line], 0), answer, ato, (), act)
        assert_books_hold(self.game)
        return results

    def scramble(self) -> Package:
        [line, *_] = self.menu().lines
        assert self.order(line, Size.NORMAL) == ["INTERCEPT X1 NORMAL: done"]
        return self.game.blue.ato.packages[-1]


@pytest.fixture
def raided(game: Game) -> Raided:  # noqa: F811
    """All other kinds of need are forbidden. The raid is told of, some 70 NM out."""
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
    raiders = [
        aircraft(f"R-{n}", "Su-24M", base, 0, 80 + n / 10, 180, side=1)
        for n in range(2)
    ]
    sky = Sky(game, *raiders, player=BLUE)
    sky.awacs = aircraft("AWACS-1", "E-3A", base, 0, 0, 0)
    sky.fly(1.5)
    [raid] = sky.tracker.raids
    assert raid.announced
    return Raided(game, fighters, sky, raid)


def test_meeting_point(game: Game) -> None:  # noqa: F811
    base = bases(game)[0]
    fast = knots(480)  # as the raid

    def raid(miles: float, clear: bool = True) -> Raid:
        unit = aircraft("R-1", "Su-24M", base, 90, miles, 270, side=1)
        contact = Contact(unit, clock(game, 0))
        goal = base if clear else None
        return Raid(1, [contact], goal, base, nautical_miles(miles), None)

    def meet(
        raid: Raid, north: float, speed: Speed, ready: float
    ) -> tuple[float, float] | None:
        """NM north and east of the base, for fighters so far north of it."""
        start = base.position.point_from_heading(0, north * NM)
        place = meeting_point(raid, start, speed, timedelta(minutes=ready))
        if place is None:
            return None
        return (
            (place.x - base.position.x) / NM,
            (place.y - base.position.y) / NM,
        )

    # Head on: it comes 8 NM nearer before they are off.
    assert meet(raid(80), 0, fast, 1) == pytest.approx((0, 36), abs=0.01)
    # From the side: 30 NM north, both there at the same time.
    place = meet(raid(80), 30, fast, 1)
    assert place is not None
    north, east = place
    assert north == pytest.approx(0, abs=0.01) and 0 < east < 80
    flown = ((north - 30) ** 2 + east**2) ** 0.5
    assert flown / 8 + 1 == pytest.approx((80 - east) / 8, abs=0.01)
    # Slower and faster fighters.
    slow, quick = (meet(raid(80), 0, knots(kt), 1) for kt in (240, 960))
    assert slow == pytest.approx((0, 24), abs=0.01)
    assert quick == pytest.approx((0, 48), abs=0.01)

    assert meet(raid(8), 0, fast, 2) is None
    assert meet(raid(80), 200, fast, 1) is None
    assert meet(raid(8, clear=False), 0, fast, 2) == pytest.approx((0, 0), abs=0.01)


def test_interception_plan(raided: Raided, tmp_path: Path) -> None:
    game, raid = raided.game, raided.raid  # noqa: F811
    now = clock(game, raided.minutes)
    for pilot in raided.fighters.available_pilots[-3:]:
        pilot.player = True  # the next to be chosen
    planned = plan_interception(game, BLUE, raid, Size.NORMAL, now)
    package = planned.package
    assert package is not None and package.target is raid.target
    [flight] = package.flights
    assert flight.squadron is raided.fighters
    assert (flight.count, flight.client_count) == (2, 0)
    assert flight.intercepts == ("R",)
    assert package.primary_task is FlightType.INTERCEPTION

    plan = flight.flight_plan
    assert isinstance(plan, InterceptionFlightPlan)
    start, end = plan.layout.patrol_start, plan.layout.patrol_end
    assert start.position == flight.intercept_at
    [lead, _] = raided.sky.units.values()
    out = raided.field.position.distance_to_point(start.position)
    assert 0 < out < abs(lead.x - raided.field.position.x)
    assert start.position.distance_to_point(end.position) > 5 * NM
    assert plan.patrol_end_time - plan.patrol_start_time == timedelta(minutes=20)
    assert plan.engagement_distance >= nautical_miles(20)

    game.blue.ato.add_package(package)
    loaded = save_and_load(game, tmp_path / "scramble.retribution")
    [again] = loaded.blue.ato.packages[0].flights
    assert again.intercepts == ("R",) and again.intercept_at == flight.intercept_at
    again.recreate_flight_plan()
    assert again.flight_plan.waypoints[2].position == plan.waypoints[2].position


@pytest.mark.parametrize("size, fighters", [(Size.LIGHT, 2), (Size.HEAVY, 4)])
def test_scramble_line_and_order(raided: Raided, size: Size, fighters: int) -> None:
    game, raid = raided.game, raided.raid  # noqa: F811
    menu = raided.menu()
    [line] = menu.lines
    assert line.id == "N1" and line.verb is Verb.INTERCEPT and line.raid is raid
    assert line.text.startswith(f"INTERCEPT X1 | {raided.field.name}, there in ")

    assert raided.order(line, size) == [f"INTERCEPT X1 {size.value}: done"]
    [package] = game.blue.ato.packages
    assert package.need == NeedKey(NeedKind.INTERCEPT, "X1")
    [flight] = package.flights
    assert (flight.count, flight.start_type) == (fighters, StartType.RUNWAY)
    now = clock(game, raided.minutes)
    assert flight.flight_plan.startup_time() == now

    # Met now, though it still waits. Only its own line is left.
    assert met_by(game, BLUE, raid) == [flight]
    assert [line.text for line in raided.menu().lines] == ["CANCEL F1 (INTERCEPT X1)"]
    last = snapshot(game, raided.minutes)
    report = write_report(game, BLUE, now, menu, last, (), raided.sky.tracker)
    assert part(report, "RAIDS")[0].endswith("| met by F1")
    assert part(report, "OUR FLIGHTS")[0].startswith("  F1 INTERCEPT X1, ")
    # A second order against it is no mistake.
    assert raided.order(line, Size.NORMAL) == ["INTERCEPT X1 NORMAL: done"]
    assert len(met_by(game, BLUE, raid)) == 2


def test_scramble_comes_first(raided: Raided, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when there is no time for anything else."""
    side(raided.game).forbidden_kinds.discard(NeedKind.CAP)
    assert [line.verb for line in raided.menu().lines][:2] == [
        Verb.INTERCEPT,
        Verb.PLAN,
    ]
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 0)
    menu = raided.menu()
    assert [line.verb for line in menu.lines] == [Verb.INTERCEPT] and menu.left_out


def test_scramble_that_failed_waits(raided: Raided) -> None:
    game = raided.game  # noqa: F811
    key = NeedKey(NeedKind.INTERCEPT, "X1")
    side(game).cooldowns[key] = clock(game, raided.minutes + 1)
    assert raided.menu().lines == []
    raided.sky.fly(1)
    assert [line.verb for line in raided.menu().lines] == [Verb.INTERCEPT]


def few(raided: Raided) -> str:
    equip(raided.game, raided.fighters, 3, FlightType.BARCAP)
    return "NORMAL, no aircraft for HEAVY"


def little_room(raided: Raided) -> str:
    raided.game.settings.commander_limit_blue = 3
    return "NORMAL, no room under the limit for HEAVY"


def at_the_limit(raided: Raided) -> str:
    raided.game.settings.commander_limit_blue = 1
    return "refused, no room under the limit"


def none_left(raided: Raided) -> str:
    equip(raided.game, raided.fighters, 1, FlightType.BARCAP)
    return "refused, no aircraft"


def forbidden(raided: Raided) -> str:
    side(raided.game).forbidden_kinds.add(NeedKind.INTERCEPT)
    return "refused, your superior forbids it"


def too_late(raided: Raided) -> str:
    raided.sky.fly(8)
    assert raided.raid in raided.sky.tracker.raids
    return "refused, too late"


def over(raided: Raided) -> str:
    raided.game.live.dead.update(raided.sky.units)
    raided.sky.units.clear()
    raided.sky.fly(1 / 6)
    return "refused, the raid is over"


@pytest.mark.parametrize(
    "change", [few, little_room, at_the_limit, none_left, forbidden, too_late, over]
)
def test_scramble_that_cannot_be_had(raided: Raided, change: object) -> None:
    [line] = raided.menu().lines
    assert callable(change)
    became = change(raided)
    assert raided.order(line, Size.HEAVY) == [f"INTERCEPT X1 HEAVY: {became}"]
    flown = [f.count for p in raided.game.blue.ato.packages for f in p.flights]
    assert flown == ([] if "refused" in became else [2])
    if "refused" in became:
        assert raided.menu().lines == []


@pytest.mark.parametrize("staff", [True, False])
def test_fixed_order_leaves_it(raided: Raided, staff: bool) -> None:
    game = raided.game  # noqa: F811
    equip(game, raided.fighters, 2, FlightType.BARCAP)
    package = raided.scramble()
    side(game).forbidden_kinds.clear()

    def a_pass() -> None:
        now = clock(game, raided.minutes)
        run_pass(game, BLUE, now, PlainAto(game, BLUE), (), staff=staff)

    a_pass()
    assert package in game.blue.ato.packages and package.flights
    # A pinned CAP finds no other fighters.
    cap = next(s for s in side(game).statuses if s.need.key.kind is NeedKind.CAP)
    side(game).pins.append(cap.need.key)
    side(game).cooldowns.clear()
    a_pass()
    assert package in game.blue.ato.packages


@pytest.mark.parametrize("end", ["dead", "going home", "out of the ATO", "removed"])
def test_interception_ended(raided: Raided, end: str) -> None:
    game, sky = raided.game, raided.sky  # noqa: F811
    watch = WarWatch(BLUE)
    watch.tracker = sky.tracker
    # It flies on for as long as the test takes.
    minutes = raided.minutes

    def look(at: Sequence[object] = ()) -> list[GeneralEvent]:
        nonlocal minutes
        minutes += 0.1
        units = [*sky.units.values(), sky.awacs]
        shot = snapshot(game, minutes, *units)
        return watch.look(game, clock(game, minutes), shot)

    look()
    package = raided.scramble()
    [flight] = package.flights
    assert look() == []
    launch(game, flight, "I")
    assert look() == []

    game.live.dead.add("I-1")
    assert look() == [], "the other goes on"
    lost = "1 of 2 lost"
    if end == "dead":
        game.live.dead.add("I-2")
        lost = "all lost"
    elif end == "going home":
        package.time_over_target -= timedelta(hours=1)
    else:
        flight.taken_away = end == "removed"
        game.blue.ato.packages.remove(package)
    events = look()
    if end == "removed":
        assert events == []
    else:
        [event] = events
        assert event.urgent
        assert event.text.startswith(
            f"F1 INTERCEPT X1 is over, {lost}; the raid flies on: goal "
        )
    assert look() == [], "told once"


def test_raid_numbers_go_on_after_a_load(raided: Raided, tmp_path: Path) -> None:
    loaded = save_and_load(raided.game, tmp_path / "raid.retribution")
    sky = Sky(loaded, *raided.sky.units.values(), player=BLUE)
    sky.awacs = raided.sky.awacs
    sky.fly(1.5)
    assert [raid.label for raid in sky.tracker.raids] == ["X2"]
