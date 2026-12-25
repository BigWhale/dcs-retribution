"""A CAP in the air that gets new orders: which may, what the menu offers, the group that
is spawned for it, and what becomes of its old station.

Played on a generated game of Wargames, blue's side.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pytest

from game.ato.flight import Flight
from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.companionlink.commands import SpawnRequest
from game.companionlink.flightspawn import (
    IdAllocator,
    generate_flight_table,
    prepare_spawn,
    reserve_package,
)
from game.companionlink.flightstatus import update_statuses
from game.companionlink.resume import flown_to_index
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.game import Game
from game.squadrons import Squadron
from game.theater import ControlPoint, Player
from game.warcommander import menu as menu_module
from game.warcommander.contacts import Contact, Incursion
from game.warcommander.limit import aircraft_up
from game.warcommander.menu import Menu, MenuLine, Verb, build_menu
from game.warcommander.needs import (
    Need,
    NeedKey,
    NeedKind,
    find_needs,
    relief_due,
    station_of,
)
from game.warcommander.orders import carry_out, read_answer
from game.warcommander.redirect import (
    Redirect,
    may_redirect,
    plan_against_incursion,
    plan_to_base,
)
from game.warcommander.report import write_report
from game.warcommander.watch import WarWatch
from tests.conftest import save_and_load
from tests.companionlink.test_flightspawn import points, tasks, units
from tests.warcommander.test_contacts import NM, aircraft, snapshot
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
)
from tests.warcommander.test_report import part
from tests.warcommander.test_watch import launch

BLUE = Player.BLUE


@pytest.fixture(autouse=True)
def no_hurry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)


@dataclass
class Patrol:
    """Blue's only fighters, a pair on the CAP of its first need."""

    game: Game
    fighters: Squadron
    needs: list[Need]
    package: Package
    #: All aircraft in the air, and those that stand somewhere.
    units: list[LiveUnit]
    #: Minutes since the start: of now, and of the snapshot.
    minutes: float = 10
    seen_at: float = 10
    ports: list[tuple[str, Flight, object]] = field(default_factory=list)
    #: The flights whose redirect is refused.
    refused: list[Flight] = field(default_factory=list)

    @property
    def flight(self) -> Flight:
        return self.package.flights[0]

    @property
    def now(self) -> datetime:
        return clock(self.game, self.minutes)

    def snapshot(self) -> LiveSnapshot:
        groups = {name: 500 + n for n, name in enumerate({u.group for u in self.units})}
        shot = snapshot(self.game, self.seen_at, *self.units)
        return replace(shot, group_ids=groups, names=frozenset(groups))

    def change(self, name: str, **values: Any) -> None:
        self.units = [replace(u, **values) if u.name == name else u for u in self.units]

    def add(
        self, name: str, type_: str, side: int, miles: float, **values: Any
    ) -> None:
        """One so far north of the lead."""
        lead = self.units[0]
        unit = aircraft(name, type_, self.fighters.location, 0, 0, 180, side)
        unit = replace(unit, x=lead.x + miles * NM, y=lead.y)
        self.units.append(replace(unit, **values))

    def may(self) -> bool:
        return may_redirect(self.game, BLUE, self.package, self.snapshot(), self.now)

    def incursion(self, miles: float = 60, number: int = 4) -> Incursion:
        """Two bombers so far from the lead, towards the fighters' field."""
        lead, field = self.units[0], self.fighters.location.position
        there = field.new_in_same_map(lead.x, lead.y)
        place = there.point_from_heading(there.heading_between_point(field), miles * NM)
        base = self.needs[1].target
        assert isinstance(base, ControlPoint)
        bombers = [
            replace(
                aircraft(f"R{number}-{n}", "Su-24M", base, 0, 0, 0, side=1),
                x=place.x,
                y=place.y,
            )
            for n in (1, 2)
        ]
        self.units += bombers
        contacts = [Contact(u, clock(self.game, self.seen_at)) for u in bombers]
        return Incursion(number, contacts, base, here=True)

    def menu(self, *incursions: Incursion) -> list[MenuLine]:
        shot = self.snapshot()
        lines = build_menu(self.game, BLUE, self.now, (), incursions, shot).lines
        return [ln for ln in lines if ln.verb in (Verb.INTERCEPT, Verb.REDIRECT)]

    def to_incursion(self, flight: Flight, incursion: Incursion) -> Optional[str]:
        if flight in self.refused:
            return "no route"
        self.ports.append(("incursion", flight, incursion))
        return None

    def to_cap(self, flight: Flight, need: Need) -> Optional[str]:
        self.ports.append(("cap", flight, need))
        return None

    def order(self, incursions: list[Incursion], *lines: MenuLine) -> list[str]:
        """What becomes of the orders, given in the order of the lines."""
        named = [replace(line, id=f"N{n}") for n, line in enumerate(lines)]
        orders = [{"id": line.id, "size": "HEAVY"} for line in named]
        return carry_out(
            self.game,
            BLUE,
            self.now,
            Menu(named, 0),
            read_answer({"assessment": "", "plan": "", "orders": orders}),
            PlainAto(self.game, BLUE),
            (),
            self.snapshot(),
            incursions,
            self,
        )

    def request(self, plan: Redirect) -> SpawnRequest:
        shot = self.snapshot()
        with plan.in_place():
            generated = generate_flight_table(
                self.game, self.flight, self.now, resumed=plan.resumed
            )
            ids = IdAllocator()
            reserve_package(
                self.package,
                generated,
                mission=(shot.boot, shot.session),
                snapshot=shot,
                ids=ids,
                taken=set(shot.names),
            )
            return prepare_spawn(
                generated, flight=self.flight, snapshot=shot, ids=ids, model_time=600
            )

    def apply(self, plan: Redirect) -> Optional[SpawnRequest]:
        request = self.request(plan)
        ato = PlainAto(self.game, BLUE)
        spawn = plan.apply(self.game, request, self.now, ato, ())
        assert_books_hold(self.game)
        return spawn

    def need(self, key: NeedKey) -> Need:
        needs = find_needs(self.game, BLUE, self.now)
        return next(need for need in needs if need.key == key)


@pytest.fixture
def patrol(game: Game) -> Patrol:  # noqa: F811
    disband_all(game)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 4, FlightType.BARCAP)
    needs = [s.need for s in only(game, NeedKind.CAP, NeedKind.INTERCEPT)]
    package = let_wait(game, needs[0], fighters, 2, FlightType.BARCAP)
    package.time_over_target = clock(game, 5)
    [flight] = package.flights
    flight.recreate_flight_plan()
    launch(game, flight, "A")
    game.live.flown.update({"A-1", "A-2"})
    side(game).packages[needs[0].key] = package
    plan = flight.flight_plan
    assert isinstance(plan, PatrollingFlightPlan)
    start = plan.layout.patrol_start.position
    unit = aircraft("A-1", fighters.aircraft.dcs_id, fighters.location, 0, 0, 70)
    unit = replace(unit, x=start.x, y=start.y, alt=7000, speed=220, fuel=0.8, ammo=())
    wing = replace(unit, name="A-2", y=start.y + 500, alt=7100, fuel=0.6)
    return Patrol(game, fighters, needs, package, [unit, wing])


def as_it_is(_patrol: Patrol) -> None:
    pass


def by_hand(patrol: Patrol) -> None:
    patrol.package.need = None


def on_the_ground(patrol: Patrol) -> None:
    patrol.change("A-2", in_air=False)


def not_seen(patrol: Patrol) -> None:
    del patrol.units[1]


def one_is_dead(patrol: Patrol) -> None:
    del patrol.units[1]
    patrol.game.live.dead.add("A-2")


def a_player_flies(patrol: Patrol) -> None:
    patrol.change("A-2", player="Uzi")


def enemy_at(miles: float) -> Callable[[Patrol], None]:
    return lambda patrol: patrol.add("R-1", "MiG-31", 1, miles)


def player_at(miles: float) -> Callable[[Patrol], None]:
    return lambda patrol: patrol.add("P-1", "F-16C_50", 2, miles, player="Uzi")


def fuel(share: Optional[float]) -> Callable[[Patrol], None]:
    return lambda patrol: patrol.change("A-2", fuel=share)


def redirected(minutes_ago: float) -> Callable[[Patrol], None]:
    def change(patrol: Patrol) -> None:
        patrol.flight.redirected_at = clock(patrol.game, patrol.minutes - minutes_ago)

    return change


def old(seconds: float) -> Callable[[Patrol], None]:
    def change(patrol: Patrol) -> None:
        patrol.seen_at = patrol.minutes - seconds / 60

    return change


def an_interception(patrol: Patrol) -> None:
    patrol.package.need = NeedKey(NeedKind.INTERCEPT, "X1")
    patrol.flight.set_flight_type(FlightType.INTERCEPTION)


@pytest.mark.parametrize(
    "change, may",
    [
        pytest.param(as_it_is, True, id="on station"),
        pytest.param(one_is_dead, True, id="the other is dead"),
        pytest.param(enemy_at(41), True, id="enemy at 41 NM"),
        pytest.param(player_at(11), True, id="player at 11 NM"),
        pytest.param(fuel(0.4), True, id="40 % fuel"),
        pytest.param(redirected(10), True, id="redirected 10 min ago"),
        pytest.param(old(15), True, id="15 s old"),
        pytest.param(by_hand, False, id="planned by hand"),
        pytest.param(an_interception, False, id="an interception"),
        pytest.param(on_the_ground, False, id="one on the ground"),
        pytest.param(not_seen, False, id="one not seen"),
        pytest.param(a_player_flies, False, id="a player in it"),
        pytest.param(enemy_at(39), False, id="enemy at 39 NM"),
        pytest.param(player_at(9), False, id="player at 9 NM"),
        pytest.param(fuel(0.39), False, id="39 % fuel"),
        pytest.param(fuel(None), False, id="fuel not known"),
        pytest.param(redirected(9), False, id="redirected 9 min ago"),
        pytest.param(old(16), False, id="16 s old"),
    ],
)
def test_may_redirect(
    patrol: Patrol, change: Callable[[Patrol], None], may: bool
) -> None:
    change(patrol)
    assert patrol.may() is may
    if not may:
        lines = patrol.menu(patrol.incursion())
        assert Verb.REDIRECT not in [line.verb for line in lines]


def test_redirect_lines(patrol: Patrol) -> None:
    own, *others = [need.target.name for need in patrol.needs]
    lines = patrol.menu()
    assert sorted(line.text for line in lines) == sorted(
        f"REDIRECT F1 (CAP {own}) to CAP {name}" for name in others
    )
    assert {id(line.package) for line in lines} == {id(patrol.package)}
    assert patrol.flight.flight_type is FlightType.BARCAP
    assert patrol.package.need == patrol.needs[0].key

    side(patrol.game).forbidden_targets.add(patrol.needs[1].key.target)
    assert len(patrol.menu()) == len(others) - 1

    # Its own station is no goal, though its relief is due.
    patrol.package.time_over_target -= timedelta(minutes=35)
    assert patrol.need(patrol.needs[0].key).cover is None
    assert own not in {line.need.target.name for line in patrol.menu() if line.need}
    # It would have to leave at once there.
    patrol.package.time_over_target -= timedelta(minutes=17)
    assert patrol.menu() == []


def not_there_yet(patrol: Patrol) -> None:
    patrol.package.time_over_target = clock(patrol.game, patrol.minutes + 1)


def long_over(patrol: Patrol) -> None:
    patrol.package.time_over_target -= timedelta(hours=3)


def no_other_fighters(patrol: Patrol) -> None:
    fuel(0.3)(patrol)
    patrol.fighters.untasked_aircraft = 1


CAP, SCRAMBLE = "by F1 (CAP {cap})", "by fighters"


@pytest.mark.parametrize(
    "change, miles, who",
    [
        pytest.param(as_it_is, 60, CAP, id="in reach"),
        pytest.param(by_hand, 60, SCRAMBLE, id="the user's"),
        pytest.param(fuel(0.3), 60, SCRAMBLE, id="low on fuel"),
        pytest.param(not_there_yet, 60, SCRAMBLE, id="not on station yet"),
        pytest.param(long_over, 60, SCRAMBLE, id="on its way home"),
        pytest.param(no_other_fighters, 60, None, id="nobody"),
    ],
)
def test_who_intercepts(
    patrol: Patrol, change: Callable[[Patrol], None], miles: float, who: Optional[str]
) -> None:
    game = patrol.game  # noqa: F811
    change(patrol)
    incursion = patrol.incursion(miles)
    lines = [ln for ln in patrol.menu(incursion) if ln.verb is Verb.INTERCEPT]
    if who is None:
        assert lines == []
        return
    [line] = lines
    assert line.text.startswith(
        "INTERCEPT X4 | " + who.format(cap=patrol.package.target.name)
    )

    [became] = patrol.order([incursion], line)
    ended = "done, by F1" if who == CAP else "NORMAL, no aircraft"
    assert became.split(": ")[1].startswith(ended)
    sent = ("incursion", patrol.flight, incursion)
    assert patrol.ports == ([sent] if who == CAP else [])
    assert len(game.blue.ato.packages) == (2 if who == SCRAMBLE else 1)
    assert list(side(game).general.intercepted) == [4]
    assert Verb.INTERCEPT not in [ln.verb for ln in patrol.menu(incursion)]


@pytest.mark.parametrize("change", [as_it_is, by_hand])
def test_cap_that_fights_it_already(
    patrol: Patrol, change: Callable[[Patrol], None]
) -> None:
    """Nobody else goes meanwhile. It is no interception, so one can be ordered later."""
    game, cap = patrol.game, patrol.package.target.name  # noqa: F811
    incursion = patrol.incursion(60)
    [line] = [ln for ln in patrol.menu(incursion) if ln.verb is Verb.INTERCEPT]
    change(patrol)
    near = patrol.incursion(39)
    assert Verb.INTERCEPT not in [ln.verb for ln in patrol.menu(near)]
    [result] = patrol.order([near], line)
    assert result == "INTERCEPT X4 HEAVY: refused, F1 is on it already"
    assert side(game).general.intercepted == {} and patrol.ports == []
    report = write_report(
        game, BLUE, patrol.now, Menu([], 0), patrol.snapshot(), (), [near]
    )
    [told] = part(report, "INCURSIONS")
    assert told.endswith(f"| F1 (CAP {cap}) is on it")

    game.live.dead.update({"A-1", "A-2"})
    [line] = [ln for ln in patrol.menu(near) if ln.verb is Verb.INTERCEPT]
    assert "by fighters" in line.text


def test_drone_keeps_no_cap_from_new_orders(patrol: Patrol) -> None:
    patrol.add("JTAC Alpha", "MQ-9 Reaper", 1, 5, group="JTAC Alpha")
    assert patrol.may()


@pytest.mark.parametrize(
    "aircraft_left, became",
    [
        pytest.param(2, "done, by F2", id="another CAP"),
        pytest.param(2, "NORMAL, no aircraft for HEAVY", id="fighters"),
        pytest.param(0, "refused, no aircraft", id="nobody"),
    ],
)
def test_who_intercepts_when_a_redirect_is_refused(
    patrol: Patrol, aircraft_left: int, became: str
) -> None:
    game = patrol.game  # noqa: F811
    patrol.refused.append(patrol.flight)
    patrol.fighters.untasked_aircraft = aircraft_left
    incursion = patrol.incursion()
    if "F2" in became:
        another_cap(patrol, clock(game, 5))
    line = next(ln for ln in patrol.menu(incursion) if ln.verb is Verb.INTERCEPT)
    assert "by F1 " in line.text

    [result] = patrol.order([incursion], line)
    assert result.split(": ")[1] == became
    sent = [flight for _, flight, _ in patrol.ports]
    assert sent == (game.blue.ato.packages[-1].flights if "F2" in became else [])
    refused = "refused" in became
    assert list(side(game).general.intercepted) == ([] if refused else [4])


def another_cap(patrol: Patrol, tot: datetime) -> Package:
    """A second pair, in the air, a little further from the incursion."""
    need = patrol.needs[2]
    package = let_wait(patrol.game, need, patrol.fighters, 2, FlightType.BARCAP)
    package.time_over_target = tot
    package.flights[0].recreate_flight_plan()
    launch(patrol.game, package.flights[0], "B")
    lead, field = patrol.units[0], patrol.fighters.location.position
    dx, dy = lead.x - field.x, lead.y - field.y
    share = 5 * NM / math.hypot(dx, dy)
    x, y = lead.x + share * dx, lead.y + share * dy
    patrol.units += [replace(lead, name=f"B-{n}", group="B", x=x, y=y) for n in (1, 2)]
    return package


def test_scramble_needs_room_now(patrol: Patrol) -> None:
    """What is in the air counts, a relief on its way too, what waits does not."""
    game, fighters = patrol.game, patrol.fighters  # noqa: F811
    fuel(0.3)(patrol)
    equip(game, fighters, 8, FlightType.BARCAP)
    incursion = patrol.incursion()

    def menu() -> list[MenuLine]:
        return [ln for ln in patrol.menu(incursion) if ln.verb is Verb.INTERCEPT]

    waiting = let_wait(game, patrol.needs[1], fighters, 2, FlightType.BARCAP)
    waiting.time_over_target = clock(game, 240)
    waiting.flights[0].recreate_flight_plan()
    game.settings.commander_limit_blue = 4
    [line] = menu()

    relief = let_wait(game, patrol.needs[0], fighters, 2, FlightType.BARCAP)
    relief.takes_over = True
    relief.flights[0].recreate_flight_plan()
    launch(game, relief.flights[0], "B")
    game.settings.commander_limit_blue = 5
    assert menu() == []
    [result] = patrol.order([incursion], line)
    assert result.endswith("refused, no room under the limit")
    assert side(game).general.intercepted == {}


def test_redirected_cap_low_on_fuel(patrol: Patrol) -> None:
    """It covers the base it is sent to while it is on its way there."""
    game, flight = patrol.game, patrol.flight  # noqa: F811
    need = patrol.needs[1]
    plan = plan_to_base(game, flight, need, patrol.snapshot(), patrol.now)
    flight.going_home = True  # by a snapshot during the removal
    patrol.apply(plan)
    field = flight.arrival.position
    patrol.units = [
        replace(unit, name=name, fuel=0.39, x=field.x, y=field.y)
        for name, unit in zip(game.live.name_map.flight_units(flight), patrol.units)
    ]
    update_statuses(game, patrol.snapshot())
    assert patrol.need(need.key).cover is patrol.package


def test_first_order_for_a_flight_counts(patrol: Patrol) -> None:
    near, far = patrol.incursion(60), patrol.incursion(70, number=5)
    against, other, first, second, *_ = patrol.menu(near, far)
    assert first.need is not None

    results = patrol.order([], against, first, second)
    ends = [result.split(": ", 1)[1] for result in results]
    # One that is refused does not count.
    assert ends == ["refused, it is gone", "done", "refused, it has new orders already"]
    assert results[1] == first.text + ": done"
    [(verb, flight, need)] = patrol.ports
    assert verb == "cap" and flight is patrol.flight
    assert isinstance(need, Need) and need.key == first.need.key

    # The redirect takes effect only later: the base gets no other CAP meanwhile.
    cap = MenuLine("", Verb.PLAN, "CAP", need=first.need)
    assert patrol.order([], first, cap)[1] == (
        "CAP: refused, a CAP is redirected to it already"
    )

    # Who goes is picked again: the CAP is taken, so fighters scramble.
    results = patrol.order([near, far], against, other, first)
    assert [result.split(": ", 1)[1] for result in results] == [
        "done, by F1",
        "NORMAL, no aircraft for HEAVY",
        "refused, it has new orders already",
    ]
    assert patrol.ports[-1] == ("incursion", patrol.flight, near)

    patrol.change("A-1", fuel=0.3)
    assert patrol.order([], first)[0].endswith("refused, it cannot be redirected now")


@pytest.mark.parametrize("against_incursion", [True, False])
def test_redirect_keeps_fuel_and_weapons(
    patrol: Patrol, against_incursion: bool, tmp_path: Path
) -> None:
    game, flight, package = patrol.game, patrol.flight, patrol.package  # noqa: F811
    shot = ("weapons.missiles.AIM_120C", 2), ("weapons.missiles.AIM_9", 2)
    patrol.change("A-1", ammo=shot)
    patrol.change("A-2", ammo=shot[1:], fuel=1.1)
    incursion = patrol.incursion()
    key = patrol.needs[1].key
    station = station_of(NeedKind.CAP, package)
    assert station is not None
    pilots = list(flight.roster.iter_pilots())
    old_plan, old_need = flight.flight_plan, package.need
    assert old_need is not None

    def unchanged() -> bool:
        return (
            flight.flight_plan is old_plan
            and package.need == old_need
            and package.target is patrol.needs[0].target
            and package.time_over_target == clock(game, 5)
            and (flight.launched, flight.live_group_name) == (True, "A")
            and flight.reservation is None
            and (flight.intercepts, flight.station_end) == ((), None)
            and list(flight.roster.iter_pilots()) == pilots
        )

    if against_incursion:
        plan = plan_against_incursion(
            game, flight, incursion, patrol.snapshot(), patrol.now
        )
    else:
        need = patrol.need(key)
        plan = plan_to_base(game, flight, need, patrol.snapshot(), patrol.now)
    assert plan.old_name == "A" and unchanged()
    request = patrol.request(plan)
    assert unchanged()

    lead, wing = patrol.units[:2]
    full = flight.unit_type.dcs_unit_type.fuel_max
    made = units(request.group)
    for unit, seen in zip(made, (lead, wing), strict=True):
        assert (unit["x"], unit["y"], unit["alt"]) == (seen.x, seen.y, seen.alt)
        assert unit["skill"] == "High"
    assert [u["payload"]["fuel"] for u in made] == pytest.approx([0.8 * full, full])
    # The F-15C's: Sidewinders on 1 and 11, AMRAAMs on 3 to 5 and 7 to 9, tanks between.
    loads = [sorted(int(n) for n in u["payload"]["pylons"]) for u in made]
    assert loads == [[1, 3, 4, 11], [1, 2, 6, 10, 11]]

    ato = PlainAto(game, BLUE)
    assert plan.apply(game, request, patrol.now, ato, ()) == request
    assert_books_hold(game)
    assert list(flight.roster.iter_pilots()) == pilots
    assert package.flights == [flight] and flight.redirected_at == patrol.now
    assert flight.live_group_name == request.name != "A"
    assert flight.reservation is not None
    assert request.group["groupId"] == flight.reservation.group_id > 500
    assert game.live.name_map.flight_units(flight) == [u["name"] for u in made]
    assert patrol.need(old_need).cover is None, "open again at once"
    assert side(game).packages == {package.need: package}

    route = points(request.group)
    new_plan = flight.flight_plan
    assert isinstance(new_plan, PatrollingFlightPlan)
    track = new_plan.layout.patrol_start.position
    hold = next(n for n, p in enumerate(route) if "EngageTargets" in ids(p))
    assert hold > 0
    assert (route[0]["x"], route[0]["y"]) == (lead.x, lead.y)
    assert (route[hold]["x"], route[hold]["y"]) == (track.x, track.y)
    # Continue has it fly on from there.
    after = new_plan.waypoints[2].position
    x, y = (lead.x + after.x) / 2, (lead.y + after.y) / 2
    assert flown_to_index(flight, x, y, patrol.now + timedelta(minutes=1)) == 2
    arrives = (new_plan.patrol_start_time - patrol.now).total_seconds()
    assert 0 < arrives < 30 * 60
    assert new_plan.patrol_end_time == station[0], "no new time for new orders"
    assert route[hold]["ETA"] == pytest.approx(600 + arrives, abs=1)
    if against_incursion:
        assert flight.flight_type is FlightType.INTERCEPTION
        assert package.need == NeedKey(NeedKind.INTERCEPT, "X4")
        assert flight.intercepts == ("R4",) and package.target is incursion.base
        assert "EngageGroup" in ids(route[0]) and "EngageGroup" in ids(route[hold])
        assert not may_redirect(
            game, BLUE, package, patrol.snapshot(), clock(game, patrol.minutes + 20)
        )
    else:
        assert package.need == key and patrol.need(key).cover is package
        assert not any("EngageGroup" in ids(p) for p in route)

    loaded = save_and_load(game, tmp_path / "redirected.retribution")
    [again] = loaded.blue.ato.packages[0].flights
    assert again.redirected_at == patrol.now
    assert again.flight_plan.waypoints[1].position == new_plan.waypoints[1].position


def ids(point: dict[str, Any]) -> list[str]:
    return [task["id"] for task in tasks(point)]


@pytest.mark.parametrize("dead", [1, 2])
def test_aircraft_lost_before_the_removal(patrol: Patrol, dead: int) -> None:
    """They are not brought back to life."""
    game, flight = patrol.game, patrol.flight  # noqa: F811
    plan = plan_to_base(game, flight, patrol.needs[1], patrol.snapshot(), patrol.now)
    request = patrol.request(plan)
    members = list(flight.roster.members)
    for n in range(dead):
        game.live.dead.add(f"A-{n + 1}")
        patrol.fighters.owned_aircraft -= 1
        pilot = members[n].pilot
        assert pilot is not None
        pilot.kill()
    patrol.fighters.return_all_but_held_by([flight])
    assert_books_hold(game)
    spawn = plan.apply(game, request, patrol.now, PlainAto(game, BLUE), ())
    if dead == 2:
        assert spawn is None and flight.live_group_name == "A"
        assert patrol.package.need == patrol.needs[0].key
        return
    assert spawn is not None
    [left] = units(spawn.group)
    assert left == units(request.group)[1]
    assert flight.roster.members == members[1:]
    assert game.live.name_map.flight_units(flight) == [left["name"]]
    assert aircraft_up(game, BLUE, ()) == 1
    assert_books_hold(game)


@pytest.mark.parametrize("against_incursion", [True, False])
def test_watch_follows_the_redirect(patrol: Patrol, against_incursion: bool) -> None:
    """Nothing is told of the station it left, all of what it is sent to."""
    game, flight = patrol.game, patrol.flight  # noqa: F811
    watch = WarWatch(BLUE)

    def look(minutes: float) -> list[str]:
        shot = snapshot(game, minutes, *patrol.units)
        return [e.text for e in watch.look(game, clock(game, minutes), shot)]

    # Its relief was told of already.
    station = station_of(NeedKind.CAP, patrol.package)
    assert station is not None
    patrol.package.time_over_target += clock(game, 9.5) - relief_due(*station)
    assert look(9) == []
    [told] = look(9.8)
    assert " leaves at " in told

    incursion = patrol.incursion()
    if against_incursion:
        plan = plan_against_incursion(
            game, flight, incursion, patrol.snapshot(), patrol.now
        )
    else:
        need = patrol.needs[1]
        plan = plan_to_base(game, flight, need, patrol.snapshot(), patrol.now)
    patrol.apply(plan)
    del patrol.units[:]  # the old group is gone, the new one not there yet
    assert look(10.1) == []

    names = game.live.name_map.flight_units(flight)
    game.live.flown.update(names)
    if not against_incursion:
        station = station_of(NeedKind.CAP, patrol.package)
        assert station is not None
        due = (station[0] - clock(game, 0)).total_seconds() / 60 - 1
        assert look(due) == [f"F1 CAP {need.target.name} leaves at {station[0]:%H:%M}"]
    game.live.dead.update(names)
    events = look(due + 0.1 if not against_incursion else 11)
    assert events == (
        [] if against_incursion else [f"F1 CAP {need.target.name} was lost"]
    )


def test_relief_of_a_redirected_cap(patrol: Patrol) -> None:
    """It has nobody to wait for: it goes at once and counts under the limit."""
    game = patrol.game  # noqa: F811
    relief = let_wait(game, patrol.needs[0], patrol.fighters, 2, FlightType.BARCAP)
    relief.takes_over = True
    relief.flights[0].recreate_flight_plan()
    relief.time_over_target = planned = clock(game, 240)
    plan = plan_to_base(
        game, patrol.flight, patrol.needs[1], patrol.snapshot(), patrol.now
    )
    assert patrol.apply(plan) is not None
    assert not relief.takes_over and relief.time_over_target < planned
    assert relief.flights[0].flight_plan.startup_time() >= patrol.now
    assert patrol.need(patrol.needs[0].key).cover is relief
