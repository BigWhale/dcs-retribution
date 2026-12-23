"""What a side knows of the enemy's aircraft, and which groups of them are raids.

Played on a generated game of Wargames, for red unless said otherwise: the enemy's
aircraft are placed by bearing and distance from a base of red's, and fly between
snapshots as their heading and speed say. A sensor of red's own sees them all.
"""

from __future__ import annotations

import math
from dataclasses import replace
import pytest

from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flighttype import FlightType
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.game import Game
from game.theater import Airfield, ControlPoint, MissionTarget, Player
from game.theater.theatergroundobject import SamGroundObject
from game.utils import nautical_miles
from game.warcommander.contacts import (
    BASE_SEES,
    RaidTracker,
    known_aircraft,
    met_by,
)
from game.warcommander.menu import Menu, MenuLine, Verb
from game.warcommander.needs import NeedKind
from game.warcommander.report import write_report
from game.warcommander.watch import WarWatch
from tests.warcommander.test_decide import (
    blue_squadron,
    clock,
    equip,
    game,  # noqa: F401
    let_wait,
    only,
)
from tests.warcommander.test_report import part
from tests.warcommander.test_watch import launch

BLUE, RED = Player.BLUE, Player.RED
HORNET, EAGLE = "FA-18C_hornet", "F-15C"
NM = nautical_miles(1).meters
#: 480 knots, 8 NM a minute.
SPEED = 8 * NM / 60


def aircraft(
    name: str,
    type_: str,
    origin: MissionTarget,
    bearing: float,
    miles: float,
    heading: float,
    side: int = 2,
) -> LiveUnit:
    """One in the air so far from the origin."""
    x = origin.position.x + math.cos(math.radians(bearing)) * miles * NM
    y = origin.position.y + math.sin(math.radians(bearing)) * miles * NM
    return LiveUnit(
        name, name[:-2], "plane", type_, side, x, y, 6000, heading, SPEED, True, None
    )


def snapshot(
    game: Game, minutes: float, *units: LiveUnit  # noqa: F811
) -> LiveSnapshot:
    return LiveSnapshot(
        0, "b1", 1, minutes * 60, units, 0, abs_time=clock(game, minutes)
    )


class Sky:
    """Aircraft of blue's that fly on, and red's tracker."""

    def __init__(
        self, game: Game, *units: LiveUnit, player: Player = RED  # noqa: F811
    ) -> None:
        self.game = game
        self.player = player
        self.units = {u.name: u for u in units}
        self.tracker = RaidTracker()
        self.minutes = 0.0
        #: Everything flies in range of this one.
        self.awacs = aircraft("AWACS-1", "A-50", red_base(game), 0, 0, 0, side=1)

    def turn(self, heading: float, *names: str) -> None:
        for name in names or list(self.units):
            self.units[name] = replace(self.units[name], heading=heading)

    def fly(self, minutes: float, sees: bool = True) -> list[tuple[str, bool]]:
        """The events of a snapshot every 10 s, each with whether it is urgent."""
        events = []
        for _ in range(round(minutes * 6)):
            self.minutes += 1 / 6
            for unit in self.units.values():
                angle = math.radians(unit.heading)
                self.units[unit.name] = replace(
                    unit,
                    x=unit.x + math.cos(angle) * unit.speed * 10,
                    y=unit.y + math.sin(angle) * unit.speed * 10,
                )
            events += self.look(sees)
        return events

    def look(self, sees: bool = True) -> list[tuple[str, bool]]:
        units = [*self.units.values(), *([self.awacs] if sees else [])]
        now = clock(self.game, self.minutes)
        found = self.tracker.follow(
            self.game, self.player, snapshot(self.game, self.minutes, *units), now
        )
        return [(event.text, event.urgent) for event in found]


def bases(game: Game) -> list[ControlPoint]:  # noqa: F811
    return [cp for cp in game.theater.controlpoints if isinstance(cp, Airfield)]


def red_base(game: Game) -> ControlPoint:  # noqa: F811
    return next(cp for cp in bases(game) if cp.captured is RED)


@pytest.fixture
def lone(game: Game) -> ControlPoint:  # noqa: F811
    """Red's only base, without sites, and no front anywhere."""
    base = red_base(game)
    keep_only(game, base)
    return base


def keep_only(game: Game, *kept: ControlPoint) -> None:  # noqa: F811
    for cp in game.theater.controlpoints:
        if cp.captured is RED and cp not in kept:
            cp._coalition = game.neutral
    for cp in kept:
        cp.connected_objectives.clear()
    for cp in game.theater.controlpoints:
        cp.front_lines.clear()


def hornets(
    base: ControlPoint, count: int, bearing: float, miles: float, heading: float
) -> list[LiveUnit]:
    return [
        aircraft(f"H-{n}", HORNET, base, bearing, miles + n / 10, heading)
        for n in range(count)
    ]


def test_seen_only_by_a_living_sensor(game: Game) -> None:  # noqa: F811
    # One that sees much farther than the people of the base.
    base, site = next(
        (cp, s)
        for cp in bases(game)
        if cp.captured is RED
        for s in cp.ground_objects
        if isinstance(s, SamGroundObject)
        and s.max_detection_range().nautical_miles > 2 * BASE_SEES.nautical_miles
    )
    keep_only(game, base)
    base.connected_objectives.append(site)
    far = aircraft("H-1", HORNET, base, 0, 150, 180)
    awacs = aircraft("AWACS-1", "A-50", base, 0, 0, 0, side=1)

    def seen(*units: LiveUnit) -> list[str]:
        return [u.name for u in known_aircraft(game, RED, snapshot(game, 0, *units))]

    assert seen(far) == []
    assert seen(far, awacs) == ["H-1"]
    assert seen(replace(far, in_air=False), awacs) == []
    game.live.dead.add("AWACS-1")
    assert seen(far, awacs) == []

    # Beyond the site.
    reach = site.max_detection_range().nautical_miles
    bearing = base.position.heading_between_point(site.position)
    near = aircraft("H-1", HORNET, site, bearing, reach - 1, 180)
    assert seen(near) == ["H-1"]
    for unit in site.units:
        unit.alive = False
    assert seen(near) == []
    assert seen(aircraft("H-1", HORNET, base, 0, 14, 180)) == ["H-1"]


def test_raid_is_announced_once(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    eagles = [aircraft(f"E-{n}", EAGLE, lone, 90, 81 + n, 270) for n in range(2)]
    assert Sky(game, *eagles).fly(5) == []

    sky = Sky(game, *hornets(lone, 6, 90, 80, 270), *eagles)
    assert sky.fly(1) == []
    [(text, urgent)] = sky.fly(0.5)
    assert urgent
    assert text.startswith("raid X1: 6 F/A-18C Hornet (Lot 20), 2 F-15C Eagle, goal ")
    assert f"goal {lone.name}, " in text and text.endswith(", there in 9 min")
    assert sky.fly(5) == []

    menu = Menu([MenuLine("N1", Verb.PLAN, "CAP X")], left_out=0)
    now = clock(game, sky.minutes)
    last = snapshot(game, sky.minutes, *sky.units.values())
    report = write_report(game, RED, now, menu, last, (), sky.tracker)
    [line] = part(report, "RAIDS")
    assert line.startswith("  X1 6 F/A-18C Hornet (Lot 20), 2 F-15C Eagle | goal ")
    assert line.endswith(", there in 4 min | met by nothing")


def test_watch_tells_of_raids(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    watch = WarWatch(RED)
    sky = Sky(game, *hornets(lone, 2, 90, 10, 0))
    texts = []
    for step in range(10):
        minutes = step / 6
        units = sky.units.values()
        events = watch.look(game, clock(game, minutes), snapshot(game, minutes, *units))
        texts += [event.text for event in events if event.urgent]
    assert texts == [
        f"raid X1: 2 F/A-18C Hornet (Lot 20), course unclear, 10 NM from {lone.name}"
    ]


def test_goal_changes(game: Game) -> None:  # noqa: F811
    first, second = [cp for cp in bases(game) if cp.captured is RED][:2]
    keep_only(game, first, second)
    there = first.position.heading_between_point(second.position)
    sky = Sky(game, *hornets(first, 2, (there + 90) % 360, 60, (there + 270) % 360))
    [(text, _)] = sky.fly(2)
    assert f"goal {first.name}, " in text

    [lead, _] = sky.units.values()
    place = first.position.new_in_same_map(lead.x, lead.y)
    sky.turn(place.heading_between_point(second.position))
    events = sky.fly(3)

    assert len(events) == 1 and events[0][1]
    assert events[0][0].startswith(f"raid X1 has turned: goal {second.name}, ")


def test_unclear_course(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    # Past the base, 50 NM abeam of it when it is told.
    sky = Sky(game, *hornets(lone, 2, 90, 50, 0))
    sky.turn(300)
    [(text, urgent)] = sky.fly(1.5)
    assert urgent and "course unclear, " in text and f" NM from {lone.name}" in text


def test_raid_splits_and_ends(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    sky = Sky(game, *hornets(lone, 6, 90, 90, 270))
    assert len(sky.fly(1.5)) == 1

    sky.turn(90, "H-0", "H-1")
    assert sky.fly(3) == []
    [raid] = sky.tracker.raids
    assert raid.number == 1
    assert {c.unit.name for c in raid.units} == {f"H-{n}" for n in range(2, 6)}

    sky.turn(90)
    assert sky.fly(1.8) == []
    assert sky.fly(0.5) == [("raid X1 is over", False)]
    assert sky.fly(3) == [] and sky.tracker.raids == []


def test_raid_shot_down(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    sky = Sky(game, *hornets(lone, 2, 90, 90, 270))
    sky.fly(1.5)
    game.live.dead.update(sky.units)
    sky.units.clear()
    assert sky.fly(1 / 6) == [("raid X1 is over", False)]


def test_stalled_link(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    sky = Sky(game, *hornets(lone, 2, 90, 95, 270))
    sky.fly(1.5)
    now = clock(game, sky.minutes)
    same = snapshot(game, sky.minutes, *sky.units.values(), sky.awacs)
    for minutes in range(1, 6):
        later = clock(game, sky.minutes + minutes)
        assert sky.tracker.follow(game, RED, same, later) == []
    assert sky.tracker.looked_at == now and len(sky.tracker.raids) == 1

    # The link is back: seen again where they have flown to meanwhile.
    for unit in sky.units.values():
        sky.units[unit.name] = replace(unit, y=unit.y - unit.speed * 300)
    sky.minutes += 5
    assert sky.look() == []

    assert sky.fly(2.9, sees=False) == []
    assert len(sky.tracker.raids) == 1
    assert sky.fly(0.4, sees=False) == [("raid X1 is over", False)]


@pytest.mark.parametrize("covers_it", [True, False])
def test_met_by(game: Game, covers_it: bool) -> None:  # noqa: F811
    need, *_ = [s.need for s in only(game, NeedKind.CAP)]
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 2, FlightType.BARCAP)
    package = let_wait(game, need, fighters, 2, FlightType.BARCAP)
    package.time_over_target = clock(game, 0)
    [flight] = package.flights
    flight.recreate_flight_plan()
    plan = flight.flight_plan
    assert isinstance(plan, PatrollingFlightPlan)
    base = need.target
    assert isinstance(base, ControlPoint)
    if not covers_it:
        # Its track lies out of reach of the base and the raid.
        off = 3 * plan.engagement_distance.meters
        for waypoint in (plan.layout.patrol_start, plan.layout.patrol_end):
            waypoint.position = waypoint.position.new_in_same_map(
                base.position.x + 10 * off, base.position.y + 10 * off
            )
    raiders = [
        aircraft(f"R-{n}", "Su-24M", base, 0, 70 + n, 180, side=1) for n in range(2)
    ]
    sky = Sky(game, *raiders, player=BLUE)
    sky.awacs = aircraft("AWACS-1", "E-3A", base, 0, 0, 0)
    sky.fly(1.5)
    [raid] = sky.tracker.raids

    assert met_by(game, BLUE, raid) == [], "not in the mission yet"
    launch(game, flight, "C")
    assert met_by(game, BLUE, raid) == ([flight] if covers_it else [])
    game.live.dead.update({"C-1", "C-2"})
    assert met_by(game, BLUE, raid) == []
