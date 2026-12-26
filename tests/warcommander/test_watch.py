"""What a general is told about: the events found by comparing the war with how it was
at the last look, and how its attacks ended.

Played on a generated game of Wargames, blue's watch unless said otherwise. Deaths and
landings come through the event log. The attacks fly a route of a known shape around
their target (`lay_out`).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from dcs.vehicles import AirDefence, Unarmed

from game.ato.flight import Flight
from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flighttype import FlightType
from game.ato.flightwaypointtype import FlightWaypointType
from game.ato.package import Package
from game.companionlink.eventlog import LogEntry, LogRef
from game.companionlink.flightstatus import update_statuses
from game.companionlink.livelosses import apply_entries, finish_flight, settle
from game.companionlink.resume import flown_to_index
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.game import Game
from game.sim import GameUpdateEvents
from game.theater import Airfield, ControlPoint, Player
from game.theater.theatergroundobject import SamGroundObject, TheaterGroundObject
from game.unitmap import TheaterUnitMapping
from game.warcommander.menu import Menu, package_label
from game.warcommander.needs import (
    Need,
    NeedKey,
    NeedKind,
    find_needs,
    propose,
    relief_due,
    station_of,
)
from game.warcommander.planner import PackagePlanner
from game.warcommander.report import write_report
from game.warcommander.watch import WarWatch
from tests.conftest import save_and_load
from tests.warcommander import test_convoys as supplies
from tests.warcommander.sites import SA_2, build_sites, lose
from tests.warcommander.test_contacts import NM, aircraft
from tests.warcommander.test_decide import (
    blue_squadron,
    clock,
    equip,
    game,  # noqa: F401
    let_wait,
    only,
    side,
    unblock_all,
)

BLUE, RED = Player.BLUE, Player.RED
CONVOY = NeedKind.CONVOY

#: The route of an attack, in km north and east of its target: in from the south, and
#: out to the east.
IN_KM = (-60.0, 0.0)
OUT_KM = (0.0, 60.0)
#: Out the way it came, 3 km beside it, then east.
BACK_KM = (-20.0, 3.0)


@dataclass
class Watching:
    game: Game
    watch: WarWatch
    seq: int = 0
    #: What the aircraft of these names carry.
    ammo: dict[str, tuple[tuple[str, int], ...]] = field(default_factory=dict)

    def look(self, now: datetime, **places: tuple[float, float]) -> list[str]:
        """The texts of the events at `now`, the aircraft of these groups being in the
        air, each at its place."""
        names = self.game.live.name_map.aircraft
        units = tuple(
            LiveUnit(
                name,
                group,
                "plane",
                "F",
                2,
                x,
                y,
                0,
                0,
                200,
                True,
                None,
                ammo=self.ammo.get(name),
            )
            for group, (x, y) in places.items()
            for name in names
            if name.startswith(f"{group}-") and name not in self.game.live.dead
        )
        seconds = (now - clock(self.game, 0)).total_seconds()
        snapshot = LiveSnapshot(0, "b1", 1, seconds, units, 0, abs_time=now)
        update_statuses(self.game, snapshot)
        events = self.watch.look(self.game, now, snapshot)
        assert all(event.at == now for event in events)
        return [event.text for event in events]

    def log(self, kind: str, *names: str, by: str = "") -> None:
        """An entry of the event log for each name, a `kill` being `by` a unit. Flights
        that are over leave the ATO."""
        entries = []
        for name in names:
            self.seq += 1
            unit, other = LogRef(name), None
            if kind == "kill":
                unit, other = LogRef(by), LogRef(name)
            entries.append(LogEntry(self.seq, kind, "b1", 1, unit=unit, other=other))
        batch = apply_entries(self.game, entries)
        for flight in batch.finished:
            finish_flight(flight)
        settle(self.game, batch)


@pytest.fixture
def war(game: Game) -> Watching:  # noqa: F811
    unblock_all(game)
    return Watching(game, WarWatch(BLUE))


def launch(game: Game, flight: Flight, name: str) -> None:  # noqa: F811
    flight.launched = True
    flight.live_group_name = name
    game.live.name_map.add_launched(
        flight, [f"{name}-{i}" for i in range(1, flight.count + 1)]
    )


def attack(war: Watching, *mains: str, by_hand: bool = False) -> tuple[Need, Package]:
    """A DEAD on a SAM site: main flights of these names and an escort `E`, two
    aircraft each, all launched. Its time over target is an hour after the start."""
    game = war.game  # noqa: F811
    need = next(
        s.need
        for s in only(game, NeedKind.DEAD)
        if isinstance(s.need.target, SamGroundObject)
    )
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 12, FlightType.DEAD)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 4, FlightType.ESCORT)
    package = let_wait(game, need, striker, 2, FlightType.DEAD)
    for _ in mains[1:]:
        add_flight(package, striker, FlightType.DEAD)
    add_flight(package, fighters, FlightType.ESCORT)
    package.time_over_target = clock(game, 60)
    for flight, name in zip(package.flights, [*mains, "E"]):
        flight.recreate_flight_plan()
        launch(game, flight, name)
    if by_hand:
        package.need = None
    return need, package


def add_flight(package: Package, squadron: Any, task: FlightType) -> None:
    package.add_flight(
        Flight(package, squadron, 2, task, package.flights[0].start_type, None)
    )


def lay_out(package: Package, out_km: tuple[float, float] = OUT_KM) -> None:
    """The routes of the main flights lead from `IN_KM` to the target, over `out_km`,
    then 400 km east."""
    for flight in package.flights[:-1]:
        waypoints = flight.flight_plan.waypoints
        last = max(
            i
            for i, w in enumerate(waypoints)
            if w.waypoint_type is FlightWaypointType.TARGET_GROUP_LOC
            or w.waypoint_type is FlightWaypointType.TARGET_POINT
        )
        ingress = next(
            i for i, w in enumerate(waypoints) if w.waypoint_type.name[:7] == "INGRESS"
        )
        north, east = out_km
        for i, waypoint in enumerate(waypoints):
            if i < ingress:
                km = (IN_KM[0] - 5 * (ingress - i), 0.0)
            elif i == ingress:
                km = IN_KM
            elif i <= last:
                km = (0.0, 0.0)
            elif i == last + 1:
                km = out_km
            else:
                km = (north, east + 400 + i)
            waypoint.position = waypoint.position.new_in_same_map(*at(package, *km))


def at(package: Package, north: float, east: float) -> tuple[float, float]:
    """The place so many km from the target."""
    target = package.target.position
    return target.x + north * 1000, target.y + east * 1000


def kill_site(site: TheaterGroundObject) -> None:
    for unit in site.units:
        unit.alive = False


def test_first_look_is_quiet(war: Watching) -> None:
    attack(war, "A")
    assert war.look(clock(war.game, 0)) == []
    assert war.look(clock(war.game, 1)) == []


def test_base_and_site_change_hands(war: Watching) -> None:
    game = war.game  # noqa: F811
    red = Watching(game, WarWatch(RED))
    now = clock(game, 1)
    base = next(
        cp
        for cp in game.theater.controlpoints
        if isinstance(cp, Airfield)
        and cp.captured is RED
        and any(isinstance(s, SamGroundObject) for s in cp.ground_objects)
    )
    red_site = next(sam_sites(game, RED, but=base))
    blue_site = next(sam_sites(game, BLUE))
    assert war.look(now) == red.look(now) == []

    kill_site(red_site)
    kill_site(blue_site)
    assert set(war.look(now)) == {
        f"we destroyed {red_site.name}",
        f"we lost {blue_site.name}",
    }
    assert set(red.look(now)) == {
        f"we lost {red_site.name}",
        f"we destroyed {blue_site.name}",
    }

    # Its sites go with it, without a word.
    base.capture(game, GameUpdateEvents(), BLUE)
    assert war.look(now) == [f"we took {base.name}"]
    assert red.look(now) == [f"we lost {base.name}"]
    assert war.look(now) == red.look(now) == []


def sam_sites(
    game: Game, player: Player, but: ControlPoint | None = None  # noqa: F811
) -> Any:
    return (
        site
        for cp in game.theater.controlpoints
        if cp.captured is player and cp is not but
        for site in cp.ground_objects
        if isinstance(site, SamGroundObject) and not site.is_dead
    )


@pytest.mark.parametrize("by_hand", [False, True])
def test_attack_missed(war: Watching, by_hand: bool) -> None:
    game = war.game  # noqa: F811
    need, package = attack(war, "A", by_hand=by_hand)
    lay_out(package)
    killer = next(sam_sites(game, RED))
    game.live.name_map.theater_objects["SAM-1"] = TheaterUnitMapping(
        next(killer.units), cast(Any, None)
    )
    war.look(clock(game, 0))

    # The kill is told after the death.
    war.log("dead", "A-2")
    war.log("kill", "A-2", by="SAM-1")
    assert war.look(clock(game, 56), A=at(package, -30, 0)) == []
    assert war.look(clock(game, 63), A=at(package, 0, 40)) == []
    assert war.look(clock(game, 63.5), A=at(package, 0, 45)) == []
    now = clock(game, 64)
    assert war.look(now, A=at(package, 0, 50)) == [
        f"F1 DEAD {need.target.name}: not destroyed, 1 of 4 lost to {killer.name}"
    ]
    assert package.attack_over
    attempt = f"{now:%H:%M}: not destroyed, 1 of 4 lost"
    assert side(game).general.attempts == {need.key: [attempt]}

    war.log("land", "A-1")
    assert war.look(clock(game, 90)) == []
    war.log("land", "E-1", "E-2")
    assert package not in game.blue.ato.packages
    assert war.look(clock(game, 91)) == []


def test_attack_destroyed_its_target(war: Watching) -> None:
    game = war.game  # noqa: F811
    need, package = attack(war, "A")
    side(game).general.attempts[need.key] = ["first", "second"]
    war.look(clock(game, 0), A=at(package, -30, 0))
    kill_site(cast(TheaterGroundObject, need.target))
    assert war.look(clock(game, 60)) == [f"we destroyed {need.target.name}"]

    war.log("land", "A-1", "A-2")

    assert war.look(clock(game, 90)) == [
        f"F1 DEAD {need.target.name}: destroyed, none lost"
    ]
    kept = f"{clock(game, 90):%H:%M}: destroyed, none lost"
    assert side(game).general.attempts[need.key] == ["second", kept]


@pytest.mark.parametrize(
    "left, by_hand",
    [
        ("trucks", False),
        ("all, repaired", False),
        ("all, repaired", True),
        ("nothing", False),
    ],
)
def test_crippled_site_finished_off(war: Watching, left: str, by_hand: bool) -> None:
    """Destroyed is only a site with nothing left, also when it could not be finished
    off any more."""
    game = war.game  # noqa: F811
    [site] = build_sites(game, RED, SA_2)
    lose(site, AirDefence.p_19_s_125_sr)
    [need] = [s.need for s in only(game, NeedKind.DEAD) if s.need.target is site]
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 4, FlightType.BAI)
    key = NeedKey(NeedKind.FINISH, str(site.id))
    package = let_wait(game, replace(need, key=key), striker, 2, FlightType.BAI)
    if by_hand:
        package.need = None
    package.time_over_target = clock(game, 60)
    package.flights[0].recreate_flight_plan()
    war.look(clock(game, 0))
    launch(game, package.flights[0], "A")
    war.look(clock(game, 1), A=at(package, -30, 0))

    for unit in site.units:
        if left == "all, repaired":
            unit.alive = True
        else:
            unit.alive = left == "trucks" and unit.type is Unarmed.UAZ_469
    war.log("land", "A-1", "A-2")
    texts = war.look(clock(game, 90))

    outcome = {
        "trucks": "not destroyed, 8 of its 9 units destroyed, "
        "it reaches 0 NM and no longer 5",
        "all, repaired": "not destroyed, nothing of it hit",
        "nothing": "destroyed",
    }[left]
    assert texts[-1] == f"F1 FINISH {site.name}: {outcome}, none lost"
    [attempt] = side(game).general.attempts[key]
    assert attempt.endswith(f": {outcome}, none lost")


def test_attack_missed_says_how(war: Watching) -> None:
    """What was hit, how far the site still reaches, and who fired nothing."""
    game = war.game  # noqa: F811
    war.look(clock(game, 0))
    need, package = attack(war, "A", "B")
    lay_out(package)
    site = cast(TheaterGroundObject, need.target)
    before = site.max_threat_range()
    war.ammo = {name: (("weapons.missiles.AGM_65B", 2),) for name in ("A-1", "A-2")}
    war.ammo["B-1"] = war.ammo["B-2"] = (
        ("weapons.shells.M61_20_HE", 500),
        ("weapons.bombs.Mk_82", 4),
    )
    there = at(package, -30, 0)
    assert war.look(clock(game, 56), A=there, B=there) == []

    count = len(list(site.units))
    [*_, farthest] = sorted(
        (u for u in site.units if u.is_anti_air), key=lambda u: u.threat_range
    )
    hit = [u for u in site.units if u.threat_range == farthest.threat_range]
    for unit in hit:
        unit.alive = False
    assert not site.is_dead and site.max_threat_range() < before
    war.ammo["A-1"] = ()
    war.ammo["B-1"] = (("weapons.shells.M61_20_HE", 9), ("weapons.bombs.Mk_82", 4))
    away = at(package, 0, 40)
    war.look(clock(game, 63), A=away, B=away)
    now = clock(game, 65)
    [text] = war.look(now, A=at(package, 0, 50), B=at(package, 0, 50))
    reach = site.max_threat_range().nautical_miles
    assert text == (
        f"F1 DEAD {site.name}: not destroyed, {len(hit)} of its {count} units "
        f"destroyed, it reaches {reach:.0f} NM and no longer "
        f"{before.nautical_miles:.0f}, 3 of the 4 that came away fired nothing, "
        "none lost"
    )


def test_late_flight_is_not_over(war: Watching) -> None:
    game = war.game  # noqa: F811
    _, package = attack(war, "A")
    lay_out(package, BACK_KM)
    [flight, _] = package.flights
    waypoints = flight.flight_plan.waypoints
    split = next(
        i
        for i, w in enumerate(waypoints)
        if w.waypoint_type is FlightWaypointType.SPLIT
    )
    war.look(clock(game, 0))
    taken_for_out = 0
    for step in range(12):
        now = clock(game, 78 + step / 3)
        place = at(package, -45 + 4 * step, 0)
        taken_for_out += flown_to_index(flight, *place, now) >= split
        assert war.look(now, A=place) == [], step
    assert taken_for_out > 3, "more than 60 s on what looks like the way out"
    assert not package.attack_over


def test_attack_shot_down(war: Watching) -> None:
    game = war.game  # noqa: F811
    need, package = attack(war, "A", "B")
    war.look(clock(game, 0))

    war.log("dead", "A-1", "A-2")
    assert war.look(clock(game, 50)) == []
    war.log("dead", "B-1", "B-2")

    # The escort counts too.
    assert war.look(clock(game, 51)) == [
        f"F1 DEAD {need.target.name}: not destroyed, 4 of 6 lost"
    ]
    assert package in game.blue.ato.packages and package.attack_over


def test_attack_on_a_convoy_that_is_cut_off(saved_games: Path) -> None:
    game = supplies.a_game()  # noqa: F811
    supplies.begin(game)
    fulda = supplies.base(game, "Fulda")
    supplies.look(game, 0)
    supplies.die(game, fulda, 7)
    supplies.look(game, 1)
    supplies.look(game, 2)
    [convoy] = supplies.convoys(game)
    now = clock(game, 2)
    [need] = [
        n for n in find_needs(game, RED, now) if n.key == NeedKey(CONVOY, convoy.name)
    ]
    planner = PackagePlanner(game, RED, now)
    package = planner.plan(need, [propose(need)[:1]], lambda _package: None).package
    assert package is not None
    package.need = need.key
    game.red.ato.add_package(package)
    war = Watching(game, WarWatch(RED))
    war.look(now)
    launch(game, package.flights[0], "B")
    war.look(clock(game, 3), B=(0, 0))

    for cp in [*(c for c in fulda.connected_points if c.captured is BLUE), fulda]:
        cp.capture(game, GameUpdateEvents(), RED)
    assert convoy not in game.war.army.groups
    war.log("dead", "B-1", "B-2")

    texts = war.look(clock(game, 4))
    outcome = "not destroyed, but it was cut off from its side, all lost"
    assert f"F1 CONVOY {convoy.name}: {outcome}" in texts


def test_attack_lost_with_its_base(war: Watching) -> None:
    """Its main flight waits at a base that falls, its escort flies already. Another
    waits there as a whole."""
    game = war.game  # noqa: F811
    front = next(iter(game.theater.conflicts()))
    base = front.blue_cp
    need = next(s.need for s in only(game, NeedKind.CAS))
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 2, FlightType.TARCAP)
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 4, FlightType.CAS)
    striker.location = base
    package = let_wait(game, need, striker, 2, FlightType.CAS)
    add_flight(package, fighters, FlightType.TARCAP)
    waiting = let_wait(game, need, striker, 2, FlightType.CAS)
    escort = package.flights[1]
    escort.recreate_flight_plan()
    launch(game, escort, "E")
    air = {"E": at(package, 0, 0)}
    assert war.look(clock(game, 0), **air) == []

    capture = LogEntry(1, "base_captured", "b1", 1, place=base.name, side=1)
    batch = apply_entries(game, [capture])
    for flight in batch.stranded:
        finish_flight(flight)
    settle(game, batch)
    now = clock(game, 1)
    assert waiting not in game.blue.ato.packages and package.flights == [escort]
    lost = f"CAS {need.target.name} was lost with its base {base.name}"
    texts = war.look(now, **air)
    assert texts[0] == f"we lost {base.name}"
    assert sorted(texts[1:]) == [f"F1 {lost}", f"F2 {lost}"]
    assert war.look(now, **air) == []

    snapshot = LiveSnapshot(0, "b1", 1, 60, (), 0, abs_time=now)
    report = write_report(game, BLUE, now, Menu([], 0), snapshot, ())
    [line] = [n for n in report.splitlines() if f" CAS {need.target.name}, " in n]
    assert line.endswith(", its attackers are gone, the rest goes home")
    assert "We have no front with the enemy" in report, "it was the only one"


def test_attack_taken_away(war: Watching) -> None:
    """It is no attempt at its target."""
    game = war.game  # noqa: F811
    _, package = attack(war, "A")
    war.look(clock(game, 0), A=at(package, -30, 0))
    war.log("dead", "A-2")
    package.flights[0].taken_away = True
    finish_flight(package.flights[0])
    assert war.look(clock(game, 50)) == []
    assert side(game).general.attempts == {}


@pytest.mark.parametrize("hit", [False, True])
def test_attack_on_a_runway_with_few_aircraft_left(war: Watching, hit: bool) -> None:
    """The need is gone either way."""
    game = war.game  # noqa: F811
    need, *_ = [s.need for s in only(game, NeedKind.RUNWAY)]
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 4, FlightType.OCA_RUNWAY)
    package = let_wait(game, need, striker, 2, FlightType.OCA_RUNWAY)
    package.time_over_target = clock(game, 60)
    package.flights[0].recreate_flight_plan()
    launch(game, package.flights[0], "A")
    war.look(clock(game, 0), A=at(package, -30, 0))

    game.settings.oca_target_autoplanner_min_aircraft_count = 1000
    if hit:
        game.live.cratered[need.target.name] = datetime.max
    war.log("land", "A-1", "A-2")

    outcome = "destroyed" if hit else "not destroyed"
    assert war.look(clock(game, 90)) == [
        f"F1 RUNWAY {need.target.name}: {outcome}, none lost"
    ]


def test_whole_package_shot_down(war: Watching) -> None:
    game = war.game  # noqa: F811
    need, _ = attack(war, "A")
    war.look(clock(game, 0))
    war.log("dead", "A-1", "A-2", "E-1", "E-2")
    assert war.look(clock(game, 50)) == [
        f"F1 DEAD {need.target.name}: not destroyed, all lost"
    ]


def test_cas_is_over_with_its_time(war: Watching) -> None:
    game = war.game  # noqa: F811
    need, *_ = [s.need for s in only(game, NeedKind.CAS)]
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 4, FlightType.CAS)
    package = let_wait(game, need, striker, 2, FlightType.CAS)
    package.time_over_target = clock(game, 60)
    [flight] = package.flights
    flight.recreate_flight_plan()
    launch(game, flight, "A")
    plan = flight.flight_plan
    assert isinstance(plan, PatrollingFlightPlan)
    place = at(package, 0, 0)
    war.look(clock(game, 0))

    minute = timedelta(minutes=1)
    assert war.look(plan.patrol_end_time - minute, A=place) == []
    [text] = war.look(plan.patrol_end_time, A=place)

    enemy = cast(Any, need.target).control_point_hostile_to(BLUE)
    left = enemy.deployable_front_line_units
    assert text == (
        f"F1 CAS {need.target.name}: {left} enemy units left at the front, none lost"
    )


def test_cap_lost_and_relief_due(war: Watching) -> None:
    game = war.game  # noqa: F811
    first, second, *_ = [s.need for s in only(game, NeedKind.CAP)]
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 6, FlightType.BARCAP)
    packages = []
    for need, name in ((first, "A"), (second, "B")):
        package = let_wait(game, need, fighters, 2, FlightType.BARCAP)
        package.time_over_target = clock(game, 60)
        package.flights[0].recreate_flight_plan()
        launch(game, package.flights[0], name)
        packages.append(package)
    station = station_of(NeedKind.CAP, packages[0])
    assert station is not None
    end, due = station[0], relief_due(*station)
    minute = timedelta(minutes=1)
    air = {"A": at(packages[0], 0, 0), "B": at(packages[1], 0, 0)}
    war.look(clock(game, 0))
    assert war.look(due - minute, **air) == []

    war.log("dead", "B-1", "B-2")
    assert war.look(due - minute, A=air["A"]) == [
        f"F1 CAP {second.target.name} was lost"
    ]
    assert war.look(due, A=air["A"]) == [
        f"F2 CAP {first.target.name} leaves at {end:%H:%M}"
    ]
    assert war.look(due + minute, A=air["A"]) == []
    war.log("land", "A-1", "A-2")
    assert war.look(end + minute) == []


@pytest.mark.parametrize("lost, told", [(0, "none lost"), (1, "1 of 2 lost")])
def test_cap_left_early(war: Watching, lost: int, told: str) -> None:
    game = war.game  # noqa: F811
    need, *_ = [s.need for s in only(game, NeedKind.CAP)]
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 2, FlightType.BARCAP)
    package = let_wait(game, need, fighters, 2, FlightType.BARCAP)
    package.time_over_target = clock(game, 60)
    package.flights[0].recreate_flight_plan()
    launch(game, package.flights[0], "A")
    war.look(clock(game, 0), A=at(package, 0, 0))

    names = ["A-1", "A-2"]
    war.log("dead", *names[:lost])
    war.log("land", *names[lost:])

    assert war.look(clock(game, 65)) == [
        f"F1 CAP {need.target.name} left early, {told}"
    ]


def test_cap_goes_home_low_on_fuel(war: Watching) -> None:
    """Its base is not covered any more, long before it lands, and that stays so. One
    that is on its way out or after an enemy goes on covering it."""
    game = war.game  # noqa: F811
    need, *_ = [s.need for s in only(game, NeedKind.CAP)]
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 2, FlightType.BARCAP)
    package = let_wait(game, need, fighters, 2, FlightType.BARCAP)
    package.time_over_target = clock(game, 0)
    [flight] = package.flights
    flight.recreate_flight_plan()
    launch(game, flight, "A")
    plan = flight.flight_plan
    assert isinstance(plan, PatrollingFlightPlan)
    track, field = plan.layout.patrol_start.position, flight.arrival.position
    assert track.distance_to_point(field) > 20 * NM

    def look(minutes: float, home: float, *fuel: float) -> tuple[list[str], bool]:
        """What is told, and whether the base is covered. `home` is how much of the way
        from the track to its field it is."""
        units = tuple(
            replace(
                aircraft(f"A-{n}", "F", need.target, 0, 0, 0),
                x=track.x + home * (field.x - track.x),
                y=track.y + home * (field.y - track.y),
                fuel=share,
            )
            for n, share in enumerate(fuel, 1)
        )
        now = clock(game, minutes)
        shot = LiveSnapshot(0, "b1", 1, minutes * 60, units, 0, abs_time=now)
        update_statuses(game, shot)
        texts = [event.text for event in war.watch.look(game, now, shot)]
        needs = find_needs(game, BLUE, now)
        return texts, next(n for n in needs if n.key == need.key).cover is package

    assert look(-1, 1, 0.3, 0.3) == ([], True), "not due yet"
    assert look(5, 1, 0.5, 0.5) == ([], True)
    assert look(6, 0, 0.3, 0.3) == ([], True), "still on station"
    assert look(7, 1, 0.3, 0.5) == ([], True), "one can stay"
    assert look(7.5, -1, 0.3, 0.3) == ([], True), "after an enemy"
    home = f"F1 CAP {need.target.name} goes home early, low on fuel"
    assert look(8, 1, 0.3, 0.3) == ([home], False)
    assert look(9, 0, 0.3, 0.3) == ([], False)


def test_package_keeps_its_number(war: Watching, tmp_path: Path) -> None:
    """Whatever leaves the ATO, and in a save."""
    game = war.game  # noqa: F811
    needs = [s.need for s in only(game, NeedKind.CAP)]
    fighters = blue_squadron(game, FlightType.BARCAP)
    one, two = [let_wait(game, n, fighters, 1, FlightType.BARCAP) for n in needs[:2]]
    assert [package_label(game, BLUE, p) for p in (two, one, two)] == ["F1", "F2", "F1"]
    game.blue.ato.remove_package(two)

    loaded = save_and_load(game, tmp_path / "numbers.retribution")

    [kept] = loaded.blue.ato.packages
    need = next(
        n for n in find_needs(loaded, BLUE, clock(loaded, 0)) if n.key == needs[1].key
    )
    new = let_wait(
        loaded, need, blue_squadron(loaded, FlightType.BARCAP), 1, FlightType.BARCAP
    )
    assert package_label(loaded, BLUE, new) == "F3"
    assert package_label(loaded, BLUE, kept) == "F2"
