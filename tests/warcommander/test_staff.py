"""The staff's look at the war: where the armies are, and the line between them."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import combinations
from pathlib import Path
from typing import Mapping, Optional, Sequence

import pytest
from dcs.mapping import Point
from dcs.vehicles import vehicle_map
from shapely.geometry import LineString, Point as XY

from game.ato.flight import Flight
from game.ato.flightplans.cas import CasFlightPlan
from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.data.units import UnitClass
from game.dcs.groundunittype import GroundUnitType
from game.game import Game
from game.missiongenerator.frontlineconflictdescription import (
    FrontLineConflictDescription,
)
from game.sim import GameUpdateEvents
from game.theater import FrontLine
from game.theater.player import Player
from game.unitmap import DroneInfo
from game.warcommander.aircover import move_air
from game.warcommander.army import (
    ArmyUnit,
    BattleGroup,
    Fire,
    FrontState,
    GroupOrder,
    Move,
    Orbit,
    Tactic,
)
from game.warcommander.staff import command, follow
from game.warcommander.ways import direction_at, point_at
from tests.conftest import new_game, save_and_load

FULDA = Path("resources/campaigns/fulda_gap_1985.yaml")
KM = 1000

BLUE_ABC = ("Fulda A", "Fulda B", "Fulda C")
RED_DEF = ("Bindersleben D", "Bindersleben E", "Bindersleben F")


@pytest.fixture
def game(saved_games: Path) -> Game:
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=FULDA)
    game.pass_turn(no_action=True)
    return game


def the_front(game: Game) -> FrontLine:
    """From Fulda to Bindersleben."""
    return next(f for f in game.theater.conflicts() if f.blue_cp.name == "Fulda")


def group_of(game: Game, name: str) -> BattleGroup:
    return next(g for g in game.war.army.groups if g.name == name)


def side_of(game: Game, player: Player) -> list[str]:
    return [g.name for g in game.war.army.at_front(the_front(game), player)]


def live_unit(name: str, group: str, dcs_type: str, side: int, at: Point) -> LiveUnit:
    return LiveUnit(
        name=name,
        group=group,
        category="ground",
        type=dcs_type,
        side=side,
        x=at.x,
        y=at.y,
        alt=0,
        heading=0,
        speed=0,
        in_air=False,
        player=None,
    )


def seen(
    game: Game, places: Mapping[str, float | Point], others: Sequence[LiveUnit] = ()
) -> LiveSnapshot:
    """A snapshot with the units of these groups, each group at one place: of its
    front's route, in metres from blue's base, or anywhere. And with other units."""
    units = list(others)
    for name, place in places.items():
        group = group_of(game, name)
        if not isinstance(place, Point):
            assert group.front is not None
            place = point_at(group.front, place)
        side = 2 if group.player.is_blue else 1
        for unit in group.units:
            dcs_type = unit.unit_type.dcs_unit_type.id
            units.append(live_unit(unit.name, unit.dcs_group, dcs_type, side, place))
    return LiveSnapshot(0, "b1", 1, 0, tuple(units), 0)


def start_of(game: Game) -> datetime:
    return game.conditions.start_time


def look(game: Game, places: Mapping[str, float], minute: int = 0) -> GameUpdateEvents:
    """The staff's look at that minute; what it told the map."""
    events = GameUpdateEvents()
    follow(game, seen(game, places), start_of(game) + timedelta(minutes=minute), events)
    return events


def armies(game: Game, blue: Sequence[float], red: Sequence[float]) -> dict[str, float]:
    """The battle groups of both sides at these kilometres."""
    names = side_of(game, Player.BLUE) + side_of(game, Player.RED)
    return {n: km * KM for n, km in zip(names, [*blue, *red], strict=True)}


def state_of(game: Game) -> FrontState:
    front = the_front(game)
    return game.war.army.fronts[front.blue_cp.id, front.red_cp.id]


def line_km(game: Game) -> float:
    front = the_front(game)
    assert front.position.distance_to_point(
        front.point_along_route_from_blue(front.blue_route_progress)
    ) == pytest.approx(0, abs=1)
    return front.blue_route_progress / KM


def lose(game: Game, names: list[str]) -> None:
    army = game.war.army
    army.forget([u.name for n in names for u in group_of(game, n).units])


def test_line_follows_the_armies(game: Game) -> None:
    front = the_front(game)

    events = look(game, armies(game, [30, 32, 40], [50, 52, 60]))

    assert line_km(game) == pytest.approx(42, abs=0.01)
    at_42 = front.point_along_route_from_blue(42 * KM)
    assert front.position.distance_to_point(at_42) < 10
    assert front in events.updated_front_lines


def test_line_is_told_after_a_kilometre(
    game: Game, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blue, red = [40, 40, 40], [50, 50, 50]
    look(game, armies(game, blue, red))
    front = the_front(game)
    told = front.position

    def moved_by(km: float, minute: int) -> GameUpdateEvents:
        by = [km] * 3
        return look(
            game,
            armies(
                game,
                [a + b for a, b in zip(blue, by)],
                [a + b for a, b in zip(red, by)],
            ),
            minute,
        )

    events = moved_by(0.8, 1)
    assert front.position == told
    assert front not in events.updated_front_lines

    # The strength of a base, as a cheat or a turn changes it, moves nothing.
    front.blue_cp.base.affect_strength(-0.5)
    front.update_position()
    assert front.position == told

    events = moved_by(1.2, 2)
    assert line_km(game) == pytest.approx(46.2, abs=0.01)
    assert front in events.updated_front_lines

    game = save_and_load(game, tmp_path / "line.retribution")
    assert line_km(game) == pytest.approx(46.2, abs=0.01)

    caplog.clear()
    with caplog.at_level(logging.INFO, "game.warcommander"):
        moved_by(4, 3)
        assert not caplog.messages
        moved_by(-6, 62)
        moved_by(-6, 63)
    assert caplog.messages == [
        "Army: Fulda-Bindersleben: the line moved 6 km towards Fulda, "
        "now 39 km from Fulda"
    ]
    # An hour back from the newest look.
    assert [round(line / KM, 1) for _, line in state_of(game).history] == [39, 39]


def test_spearhead_and_withdrawing_do_not_pull_the_line(game: Game) -> None:
    ahead, back, *_ = [group_of(game, n) for n in side_of(game, Player.BLUE)]
    ahead.tactic = Tactic.SPEARHEAD

    look(game, armies(game, [60, 40, 40], [50, 50, 50]))
    assert line_km(game) == pytest.approx(45, abs=0.01)

    back.tactic = Tactic.WITHDRAW
    look(game, armies(game, [60, 10, 40], [50, 50, 50]))
    assert line_km(game) == pytest.approx(45, abs=0.01)

    for name in side_of(game, Player.BLUE):
        group_of(game, name).tactic = Tactic.SPEARHEAD
    look(game, armies(game, [60, 58, 56], [70, 70, 70]))
    assert line_km(game) == pytest.approx(64, abs=0.01)


def test_line_with_one_side_gone(game: Game) -> None:
    length = the_front(game).route_length
    reds = side_of(game, Player.RED)
    look(game, armies(game, [40, 40, 40], [50, 50, 50]))
    lose(game, reds)
    blues = side_of(game, Player.BLUE)

    look(game, dict.fromkeys(blues, 60 * KM))
    assert line_km(game) == pytest.approx(60, abs=0.01)

    look(game, dict.fromkeys(blues, length))
    assert line_km(game) == pytest.approx(length / KM - 3, abs=0.01)
    look(game, dict.fromkeys(blues, 1 * KM))
    assert line_km(game) == pytest.approx(3, abs=0.01)

    look(game, dict.fromkeys(blues, 60 * KM))
    lose(game, blues)
    events = look(game, {})
    assert line_km(game) == pytest.approx(60, abs=0.01)
    assert the_front(game) not in events.updated_front_lines


def has_arrived(group: BattleGroup) -> bool:
    return group.arrived


def test_arrival(game: Game) -> None:
    front = the_front(game)
    coming = group_of(game, side_of(game, Player.BLUE)[0])
    coming.arrived = False
    coming.way = (point_at(front, 0), point_at(front, 45 * KM))

    look(game, armies(game, [20, 40, 40], [50, 50, 50]))
    assert not has_arrived(coming)
    assert line_km(game) == pytest.approx(45, abs=0.01)

    look(game, armies(game, [36, 40, 40], [50, 50, 50]))
    assert has_arrived(coming) and not group_of(game, coming.name).way
    look(game, armies(game, [20, 40, 40], [50, 50, 50]))
    assert has_arrived(coming), "once is enough"

    # Alone, the end of its way counts.
    lose(game, side_of(game, Player.BLUE)[1:])
    reds = dict.fromkeys(side_of(game, Player.RED), 80.0 * KM)
    coming.arrived = False
    coming.way = (point_at(front, 0), point_at(front, 60 * KM))
    look(game, {coming.name: 40 * KM, **reds})
    assert not has_arrived(coming)
    assert line_km(game) == pytest.approx(80, abs=0.01)
    look(game, {coming.name: 57 * KM, **reds})
    assert has_arrived(coming)
    assert line_km(game) == pytest.approx(68.5, abs=0.01)


def test_nobody_has_to_catch_up_with_a_spearhead(game: Game) -> None:
    front = the_front(game)
    ahead, *coming = side_of(game, Player.BLUE)
    group_of(game, ahead).tactic = Tactic.SPEARHEAD
    for name in coming:
        group = group_of(game, name)
        group.arrived = False
        group.way = (point_at(front, 0), point_at(front, 30 * KM))
    near, far = [group_of(game, name) for name in coming]

    # The end of their way counts, not the spearhead.
    look(game, armies(game, [40, 20, 10], [90, 90, 90]))
    assert not has_arrived(near) and not has_arrived(far)
    assert line_km(game) == pytest.approx(65, abs=0.01)
    look(game, armies(game, [70, 26, 10], [90, 90, 90]), 1)
    assert has_arrived(near) and not has_arrived(far)

    # The one that is there is the main body, also for those after it.
    look(game, armies(game, [80, 45, 28], [90, 90, 90]), 2)
    assert not has_arrived(far)
    assert line_km(game) == pytest.approx(67.5, abs=0.01)
    look(game, armies(game, [80, 45, 41], [90, 90, 90]), 3)
    assert has_arrived(far)


def test_turn_based_line_unchanged(saved_games: Path) -> None:
    game = new_game(dynamic=False, squadrons_start_full=True, campaign_file=FULDA)
    front = the_front(game)
    blue, red = front.blue_cp.base, front.red_cp.base
    for strengths, line in (
        ((0.25, 0.75), front.route_length / 4),
        ((0, 1), 5 * KM),
        ((1, 0), front.route_length - 5 * KM),
    ):
        blue.strength, red.strength = strengths
        front.update_position()
        assert front.blue_route_progress == pytest.approx(line)
        assert line_km(game) == pytest.approx(line / KM)


# The tactics.

BLUE_AT, RED_AT = [40, 40, 40], [50, 50, 50]


def the_type(unit_class: UnitClass) -> GroundUnitType:
    return next(
        t
        for dcs_type in GroundUnitType.each_dcs_type()
        for t in GroundUnitType.for_dcs_type(dcs_type)
        if t.unit_class is unit_class
    )


def tanks(game: Game, *counts: int, player: Player) -> list[str]:
    """Gives the side's battle groups of the front that many tanks each, and takes
    those away that get none. The names of the others."""
    names = side_of(game, player)
    for name, count in zip(names, counts, strict=True):
        group_of(game, name).units = [
            ArmyUnit(f"{name}-{i}", the_type(UnitClass.TANK), name)
            for i in range(count)
        ]
    game.war.army.groups = [g for g in game.war.army.groups if g.units]
    return [n for n, count in zip(names, counts) if count]


def even_tanks(game: Game) -> None:
    for player in (Player.BLUE, Player.RED):
        tanks(game, 10, 10, 10, player=player)


def check(
    game: Game,
    places: Mapping[str, float | Point],
    minute: float = 0,
    others: Sequence[LiveUnit] = (),
) -> dict[str, Optional[GroupOrder]]:
    """The staff's look and its commands at that minute; every group's order."""
    snapshot = seen(game, places, others)
    now = start_of(game) + timedelta(minutes=minute)
    follow(game, snapshot, now, GameUpdateEvents())
    command(game, snapshot, now)
    return {g.name: g.wanted for g in game.war.army.groups if g.name in places}


def tactics_of(game: Game, player: Player) -> list[str]:
    return [group_of(game, n).tactic.name for n in side_of(game, player)]


def end_of(game: Game, order: Optional[GroupOrder]) -> Point:
    assert isinstance(order, Move)
    return Point(*order.points[-1], game.theater.terrain)


def km_apart(a: Point, b: Point) -> float:
    return a.distance_to_point(b) / KM


def beside_road(game: Game, km: float, offset_km: float) -> Point:
    """The point off the straight line through the road there."""
    front = the_front(game)
    here = point_at(front, km * KM)
    heading = here.heading_between_point(point_at(front, (km + 1) * KM))
    return here.point_from_heading(heading + 90, offset_km * KM)


def from_own_base(game: Game, player: Player, km: float) -> float:
    """The progress in metres."""
    length = the_front(game).route_length
    return km * KM if player.is_blue else length - km * KM


def enemies_at(
    name: str, count: int, at: Point, unit_class: UnitClass = UnitClass.TANK
) -> list[LiveUnit]:
    """A red group that is no battle group."""
    dcs_type = the_type(unit_class).dcs_unit_type.id
    return [live_unit(f"{name}-{i}", name, dcs_type, 1, at) for i in range(count)]


@pytest.fixture
def open_land(game: Game, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(game.theater, "is_on_land", lambda *_, **__: True)


@pytest.mark.parametrize(
    "theirs, expected",
    [
        ((10, 10, 10), ["LINE", "LINE", "LINE"]),
        ((10, 10, 0), ["ADVANCE", "ADVANCE", "ADVANCE"]),
        ((10, 0, 0), ["ADVANCE", "SPEARHEAD", "ADVANCE"]),
        ((0, 0, 0), ["ADVANCE", "SPEARHEAD", "ADVANCE"]),
    ],
)
@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_tactic_by_odds(
    game: Game,
    caplog: pytest.LogCaptureFixture,
    player: Player,
    theirs: Sequence[int],
    expected: list[str],
) -> None:
    ours = tanks(game, 9, 12, 9, player=player)
    enemies = tanks(game, *theirs, player=player.opponent)

    with caplog.at_level(logging.INFO, "game.warcommander"):
        places = {n: from_own_base(game, player, 40) for n in ours}
        check(game, places | {n: from_own_base(game, player, 50) for n in enemies})

    assert tactics_of(game, player) == expected
    if sum(theirs) == 20:
        assert f"Army: {ours[0]}: ADVANCE, odds 1.5" in caplog.messages


@pytest.mark.parametrize(
    "counts, theirs, expected",
    [
        ((25, 23, 27, 30), 20, ["LINE", "LINE", "LINE", "ADVANCE"]),
        ((30, 25, 23, 25), 20, ["ADVANCE", "ADVANCE", "LINE", "LINE"]),
        (
            (30, 21, 19, 19),
            10,
            ["SPEARHEAD", "SPEARHEAD", "LINE", "ADVANCE"],
        ),
    ],
)
def test_tactics_do_not_flap(
    game: Game, counts: Sequence[int], theirs: int, expected: list[str]
) -> None:
    reds = tanks(game, theirs, 0, 0, player=Player.RED)
    first, *_ = tanks(game, 1, 1, 1, player=Player.BLUE)

    for minute, (count, tactic) in enumerate(zip(counts, expected, strict=True)):
        names = side_of(game, Player.BLUE)
        # The first is the strongest.
        tanks(game, count - 2, 1, 1, player=Player.BLUE)
        check(game, dict.fromkeys(names, 40 * KM) | {reds[0]: 50 * KM}, minute)
        assert group_of(game, first).tactic.name == tactic
        if tactic == "LINE":
            assert set(tactics_of(game, Player.BLUE)) == {"LINE"}


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_a_step_waits_for_its_neighbours(
    game: Game, open_land: None, player: Player
) -> None:
    a, b, c = tanks(game, 10, 10, 10, player=player)
    reds = tanks(game, 10, 10, 0, player=player.opponent)
    front = the_front(game)
    at = lambda km: from_own_base(game, player, km)
    enemies: dict[str, float | Point] = dict.fromkeys(reds, at(65))

    first = check(game, dict.fromkeys((a, b, c), at(40)) | enemies)
    ends = [end_of(game, first[n]) for n in (a, b, c)]
    assert km_apart(ends[1], point_at(front, at(45))) < 0.01
    assert km_apart(ends[0], ends[1]) == pytest.approx(2, abs=0.05)
    assert km_apart(ends[1], ends[2]) == pytest.approx(2, abs=0.05)
    assert km_apart(ends[0], ends[2]) == pytest.approx(4, abs=0.05)
    assert not any(isinstance(o, Move) and o.road for o in first.values())

    late: dict[str, float | Point] = {a: ends[0], b: ends[1], c: at(42)}
    assert check(game, late | enemies, 10) == first
    # A loss changes nothing either.
    group_of(game, a).units.pop()
    assert check(game, late | enemies, 19) == first

    after_waiting = check(game, late | enemies, 20)
    assert km_apart(end_of(game, after_waiting[b]), point_at(front, at(50))) < 0.5

    second = [end_of(game, after_waiting[n]) for n in (a, b, c)]
    third = check(game, dict(zip((a, b, c), second)) | enemies, 25)
    assert km_apart(end_of(game, third[b]), point_at(front, at(55))) < 0.5


def test_closing_up_does_not_wait_for_an_attack_elsewhere(
    game: Game, open_land: None
) -> None:
    """The one that hunts behind the line does not hold the other's steps back. In
    `ADVANCE` a fight does (`test_steering.py`)."""
    behind, ahead = tanks(game, 15, 15, 0, player=Player.BLUE)
    reds = tanks(game, 10, 10, 10, player=Player.RED)
    front = the_front(game)
    raid = enemies_at("Raid", 1, beside_road(game, 40, 10))
    at = point_at(front, 50 * KM)
    ends: list[Point] = []

    for minute in range(16):
        places: dict[str, float | Point] = {behind: 40 * KM, ahead: at}
        ordered = check(game, places | dict.fromkeys(reds, 80 * KM), minute, raid)
        assert group_of(game, behind).tactic is Tactic.ATTACK
        end = end_of(game, ordered[ahead])
        if not ends or end != ends[-1]:
            ends.append(end)
        # At 20 km/h.
        at = at.point_from_heading(at.heading_between_point(end), KM / 3)

    # The second begins when it is within a kilometre of the first.
    assert [front.progress_of(e) / KM for e in ends] == [
        pytest.approx(55, abs=0.5),
        pytest.approx(59, abs=0.5),
    ]


def test_even_armies_close_up(game: Game, open_land: None) -> None:
    even_tanks(game)
    front = the_front(game)
    at: dict[str, float | Point] = dict(armies(game, [40] * 3, [68] * 3))
    blues, reds = side_of(game, Player.BLUE), side_of(game, Player.RED)

    def middle(ordered: Mapping[str, Optional[GroupOrder]], names: list[str]) -> float:
        return front.progress_of(end_of(game, ordered[names[1]])) / KM

    for minute, blue_km, red_km in ((0, 45, 63), (10, 50, 60)):
        ordered = check(game, at, minute)
        assert middle(ordered, blues) == pytest.approx(blue_km, abs=0.5)
        assert middle(ordered, reds) == pytest.approx(red_km, abs=0.5)
        at = {name: end_of(game, order) for name, order in ordered.items()}
        assert all(
            km_apart(end_of(game, ordered[a]), end_of(game, ordered[b])) >= 5
            for a in blues
            for b in reds
        )

    assert check(game, at, 20) == ordered
    assert check(game, at, 21) == ordered
    assert set(tactics_of(game, Player.BLUE)) == {"LINE"}


def test_the_weak_stay_away_from_known_enemies(game: Game, open_land: None) -> None:
    even_tanks(game)
    places = armies(game, [40] * 3, [70] * 3)
    ordered = check(game, places)
    goal = end_of(game, ordered["Fulda B"])

    # An air defence is no target, but nobody drives into its fire.
    sam = enemies_at("SAM", 1, goal, UnitClass.LAUNCHER)
    here = point_at(the_front(game), 40 * KM)
    stopped = check(game, places, 1, sam)
    assert km_apart(end_of(game, stopped["Fulda B"]), here) == pytest.approx(
        0.1, abs=0.01
    )
    # Nor does the next step go there.
    ordered = check(game, places, 25, sam)
    for name in side_of(game, Player.BLUE):
        end = end_of(game, ordered[name])
        assert km_apart(end, goal) >= 5 or km_apart(end, here) < 0.2


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_spearhead_goes_by_road(game: Game, player: Player) -> None:
    alone, *_ = tanks(game, 10, 0, 0, player=player)
    tanks(game, 0, 0, 0, player=player.opponent)
    front = the_front(game)
    base = front.control_point_hostile_to(player).position
    length = front.route_length / KM
    parked = [
        replace(u, side=1 if player.is_blue else 2)
        for u in enemies_at("Parked", 5, base)
    ]

    def order_at(km_to_base: float, minute: int) -> Move:
        place = from_own_base(game, player, length - km_to_base)
        order = check(game, {alone: place}, minute, parked)[alone]
        assert isinstance(order, Move)
        return order

    order = order_at(40, 0)
    assert order.road
    route = LineString([(p.x, p.y) for p in front.points])
    assert all(route.distance(XY(*point)) < 1 for point in order.points)
    # The way by road ends at the first place with an enemy within 10 km.
    left = abs(front.progress_of(base) - front.progress_of(end_of(game, order))) / KM
    danger = next(
        km / 4
        for km in range(4 * 40, 0, -1)
        if km_apart(point_at(front, from_own_base(game, player, length - km / 4)), base)
        < 10
    )
    assert left == pytest.approx(danger, abs=0.6)

    assert order_at(left + 3, 9) == order
    last = order_at(left + 0.5, 12)
    assert not last.road
    assert km_apart(end_of(game, last), base) < 0.01


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_spearhead_takes_the_road_behind_an_enemy(game: Game, player: Player) -> None:
    alone, *_ = tanks(game, 10, 0, 0, player=player)
    tanks(game, 0, 0, 0, player=player.opponent)
    front = the_front(game)
    at = lambda km: from_own_base(game, player, km)
    side = 1 if player.is_blue else 2

    def order_at(place: float | Point, minute: int, sam_km: Optional[float]) -> Move:
        sam = []
        if sam_km is not None:
            site = enemies_at("SAM", 1, point_at(front, at(sam_km)), UnitClass.LAUNCHER)
            sam = [replace(u, side=side) for u in site]
        order = check(game, {alone: place}, minute, sam)[alone]
        assert isinstance(order, Move)
        return order

    around = order_at(at(20), 0, 22)
    assert not around.road
    clear = end_of(game, around)
    assert 10 < km_apart(clear, point_at(front, at(22))) < 12
    assert order_at(at(24), 12, 22) == around

    # Told to go on a little before the end, as a group never stands right on it.
    before = front.progress_of(clear) - (900 if player.is_blue else -900)
    by_road = order_at(before, 40, 22)
    assert by_road.road
    # An enemy that comes a little nearer changes nothing, one on the way does.
    assert order_at(before, 41, 23) == by_road
    assert not order_at(before, 42, 36).road
    # It is gone: back to the road at once.
    assert order_at(before, 43, None).road


def test_soldiers_keep_nobody_off_the_road(game: Game) -> None:
    ahead, coming, _ = tanks(game, 10, 10, 10, player=Player.BLUE)
    tanks(game, 0, 0, 0, player=Player.RED)
    front = the_front(game)
    group_of(game, coming).arrived = False

    def by_road(km: float, minute: int, unit_class: Optional[UnitClass]) -> list[bool]:
        """Whether the spearhead and the group on its way behind it go by road, with
        such a unit 2 km ahead of each."""
        places = armies(game, [km, km - 30, 60], [])
        others = [
            unit
            for name in (ahead, coming)
            if unit_class is not None
            for unit in enemies_at(
                f"Near {name}", 1, point_at(front, places[name] + 2 * KM), unit_class
            )
        ]
        orders = check(game, places, minute, others)
        assert group_of(game, ahead).tactic is Tactic.SPEARHEAD
        return [isinstance(o, Move) and o.road for o in (orders[ahead], orders[coming])]

    for minute, unit_class in enumerate((UnitClass.INFANTRY, UnitClass.MANPAD)):
        assert by_road(40, minute, unit_class) == [True, True]
    # Both are on the road now: soldiers change nothing, a gun does.
    assert by_road(41, 2, UnitClass.INFANTRY) == [True, True]
    assert by_road(41, 3, UnitClass.AAA) == [False, False]
    assert by_road(41, 4, UnitClass.ARTILLERY) == [False, False]
    # And back to it past the soldiers.
    assert by_road(41, 5, UnitClass.INFANTRY) == [True, True]


def test_stuck_column_leaves_the_road(game: Game) -> None:
    alone, *_ = tanks(game, 10, 0, 0, player=Player.BLUE)
    tanks(game, 0, 0, 0, player=Player.RED)

    by_road = check(game, {alone: 40 * KM})[alone]
    assert isinstance(by_road, Move) and by_road.road
    assert check(game, {alone: 44 * KM}, 20)[alone] == by_road
    assert check(game, {alone: 44.3 * KM}, 39)[alone] == by_road
    off_road = check(game, {alone: 44.4 * KM}, 40)[alone]
    assert off_road == replace(by_road, road=False)
    assert check(game, {alone: 44.4 * KM}, 80)[alone] == off_road


@pytest.mark.parametrize("count, going", [(3, 1), (8, 2), (25, 0)])
def test_enemy_behind_the_line_is_attacked(
    game: Game, caplog: pytest.LogCaptureFixture, count: int, going: int
) -> None:
    even_tanks(game)
    near, second, *_ = side_of(game, Player.BLUE)
    places: dict[str, float | Point] = dict(armies(game, [40] * 3, [50] * 3))
    # 5 km behind the line, and 12 km to the side of the nearest group.
    raid_at = beside_road(game, 40, 12)
    places[near] = beside_road(game, 40, 0)
    places[second] = beside_road(game, 40, -1)
    places[side_of(game, Player.BLUE)[2]] = beside_road(game, 40, -2)
    raid = enemies_at("Raid", count, raid_at)
    assert the_front(game).progress_of(raid_at) < 43 * KM

    with caplog.at_level(logging.INFO, "game.warcommander"):
        ordered = check(game, places, 0, raid)

    attacking = [near, second][:going]
    for name in side_of(game, Player.BLUE):
        order, group = ordered[name], group_of(game, name)
        if name in attacking:
            assert isinstance(order, Move) and order.attack == "Raid"
            assert (group.tactic, group.target) == (Tactic.ATTACK, "Raid")
            assert not order.road and km_apart(end_of(game, order), raid_at) < 0.01
            assert f"Army: {name}: ATTACK Raid, odds 1.0" in caplog.messages
        else:
            assert order is None and group.tactic is Tactic.LINE
    assert check(game, places, 1, raid) == ordered

    check(game, places, 2)
    assert set(tactics_of(game, Player.BLUE)) == {"LINE"}
    assert group_of(game, near).target is None


def test_a_spearhead_stays_the_second_attacker(game: Game) -> None:
    weak, spearhead, *_ = tanks(game, 10, 40, 10, player=Player.BLUE)
    tanks(game, 10, 0, 0, player=Player.RED)
    places = armies(game, [50, 45, 30], [60])
    raid = enemies_at("Raid", 30, point_at(the_front(game), 54 * KM))

    for minute in range(3):
        check(game, places, minute, raid)
        targets = [group_of(game, n).target for n in (weak, spearhead)]
        assert (minute, targets) == (minute, ["Raid", "Raid"])


def test_attack_follows_its_target(game: Game) -> None:
    even_tanks(game)
    places = armies(game, [40] * 3, [50] * 3)

    def order_with_target_at(offset_km: float, minute: int) -> Optional[GroupOrder]:
        raid = enemies_at("Raid", 3, beside_road(game, 38, offset_km))
        attacking = [
            o for o in check(game, places, minute, raid).values() if isinstance(o, Move)
        ]
        assert len(attacking) == 1
        return attacking[0]

    first = order_with_target_at(9, 0)
    assert order_with_target_at(9.6, 1) == first
    moved = order_with_target_at(10.2, 2)
    assert km_apart(end_of(game, first), end_of(game, moved)) == pytest.approx(1.2)


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_hunting_at_the_base(game: Game, player: Player) -> None:
    near, helper, far = tanks(game, 10, 10, 10, player=player)
    tanks(game, 0, 0, 0, player=player.opponent)
    front = the_front(game)
    base = front.control_point_hostile_to(player).position
    length = front.route_length / KM
    at = lambda km_to_base: from_own_base(game, player, length - km_to_base)
    places = {near: at(4.5), helper: at(12), far: at(30)}
    side = 1 if player.is_blue else 2
    towards_us = base.heading_between_point(point_at(front, at(4)))

    def held_by(name: str, unit_class: UnitClass, km: float) -> list[LiveUnit]:
        place = base.point_from_heading(towards_us, km * KM)
        return [replace(u, side=side) for u in enemies_at(name, 2, place, unit_class)]

    guns = held_by("Guns", UnitClass.AAA, 2)
    infantry = held_by("Infantry", UnitClass.INFANTRY, -1)
    outside = held_by("Outside", UnitClass.INFANTRY, -4)

    def attacked(minute: int, units: list[LiveUnit]) -> list[Optional[str]]:
        ordered = check(game, places, minute, units)
        orders = [ordered[n] for n in (near, helper, far)]
        return [o.attack if isinstance(o, Move) else None for o in orders]

    assert attacked(0, guns + infantry + outside) == ["Guns", "Guns", None]
    assert attacked(1, infantry + outside) == ["Infantry", "Infantry", None]
    assert attacked(2, outside) == [None, None, None]
    for name in (near, helper):
        assert km_apart(end_of(game, group_of(game, name).wanted), base) < 0.01


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_line_stops_a_moving_group(game: Game, open_land: None, player: Player) -> None:
    ours = tanks(game, 10, 10, 10, player=player)
    enemies = tanks(game, 10, 10, 0, player=player.opponent)
    at = lambda km: from_own_base(game, player, km)
    reds = dict.fromkeys(enemies, at(53))
    check(game, dict.fromkeys(ours, at(40)) | reds)
    assert set(tactics_of(game, player)) == {"ADVANCE"}

    tanks(game, 10, 5, 5, player=player)
    places = dict.fromkeys(ours, at(42)) | reds
    stopped = check(game, places, 5)

    assert set(tactics_of(game, player)) == {"LINE"}
    front = the_front(game)
    for name in ours:
        order = stopped[name]
        assert isinstance(order, Move) and not order.road and len(order.points) == 1
        assert km_apart(end_of(game, order), point_at(front, at(42.1))) < 0.02
    places = dict.fromkeys(ours, at(42.1)) | reds
    assert check(game, places, 6) == stopped


def test_a_group_does_not_stop_in_water(
    game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = tanks(game, 10, 10, 10, player=Player.BLUE)
    tanks(game, 10, 10, 0, player=Player.RED)
    check(game, armies(game, [40] * 3, [55] * 2))

    tanks(game, 10, 5, 5, player=Player.BLUE)
    monkeypatch.setattr(game.theater, "is_on_land", lambda *_, **__: False)
    stopped = check(game, armies(game, [42] * 3, [55] * 2), 5)
    for name in ours:
        here = point_at(the_front(game), 42 * KM)
        assert km_apart(end_of(game, stopped[name]), here) < 0.01


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_support_follows_and_fires(game: Game, open_land: None, player: Player) -> None:
    for side in (Player.BLUE, Player.RED):
        tanks(game, 10, 10, 10, player=side)
    front = the_front(game)
    group = game.war.army.support_at(front, player)
    assert group is not None
    support = group.name
    gun = next(
        t
        for t in GroundUnitType.for_dcs_type(vehicle_map["SAU Msta"])
        if t.unit_class is UnitClass.ARTILLERY
    )
    group.units = [ArmyUnit(f"{support}-{i}", gun, support) for i in range(3)]
    ours, enemies = side_of(game, player), side_of(game, player.opponent)
    at = lambda km: from_own_base(game, player, km)

    def order_at(body: float, support_at: float, minute: float) -> GroupOrder | None:
        places = dict.fromkeys(ours, at(body)) | dict.fromkeys(enemies, at(60))
        return check(game, places | {support: at(support_at)}, minute)[support]

    follow_on = order_at(48, 38, 0)
    assert km_apart(end_of(game, follow_on), point_at(front, at(43))) < 0.01
    assert order_at(49.5, 40, 1) == follow_on
    further = order_at(50.5, 41, 2)
    assert km_apart(end_of(game, further), point_at(front, at(45.5))) < 0.01

    fire = order_at(50.5, 45.5, 10)
    assert isinstance(fire, Fire)
    aim = Point(fire.x, fire.y, game.theater.terrain)
    assert km_apart(aim, point_at(front, at(60))) < 0.01
    assert fire.rounds == 30
    assert order_at(50.5, 45.5, 14) == fire
    again = order_at(50.5, 45.5, 15)
    assert again == replace(fire, salvo=2)
    # An own unit came near: the guns stop.
    tanks_there = dict.fromkeys(ours, at(50.5)) | {ours[0]: at(59.5)}
    stopped = check(
        game,
        tanks_there | dict.fromkeys(enemies, at(60)) | {support: at(45.5)},
        16,
    )[support]
    assert isinstance(stopped, Move)


def test_points_are_on_land(game: Game, monkeypatch: pytest.MonkeyPatch) -> None:
    front = the_front(game)
    monkeypatch.setattr(
        game.theater,
        "is_on_land",
        lambda p, ignore_exclusion=False: km_apart(
            p, point_at(front, front.progress_of(p))
        )
        <= 1.2,
    )
    tanks(game, 10, 10, 10, player=Player.BLUE)
    tanks(game, 10, 10, 0, player=Player.RED)
    ordered = check(game, armies(game, [40] * 3, [55] * 2))

    ends = [end_of(game, ordered[n]) for n in side_of(game, Player.BLUE)]
    assert all(game.theater.is_on_land(p) for p in ends)
    assert min(km_apart(a, b) for a, b in combinations(ends, 2)) >= 1.5


def test_a_group_on_its_way_only_drives(game: Game) -> None:
    even_tanks(game)
    coming = side_of(game, Player.BLUE)[0]
    group = group_of(game, coming)
    front = the_front(game)
    group.arrived = False
    group.way = (point_at(front, 0), point_at(front, 15 * KM))
    places = armies(game, [2, 60, 60], [70] * 3)
    raid = enemies_at("Raid", 3, point_at(front, 2 * KM))

    # By road, but for the enemy; and that is left to the others.
    order = check(game, places)[coming]
    assert isinstance(order, Move) and order.road
    assert km_apart(end_of(game, order), group.way[-1]) < 0.01
    order = check(game, places, 1, raid)[coming]
    assert isinstance(order, Move) and not order.road and order.attack is None
    assert (group.tactic, group.target) == (Tactic.LINE, None)

    # From the end of its way on to the main body.
    order = check(game, places | {coming: 14.5 * KM}, 60)[coming]
    assert km_apart(end_of(game, order), point_at(front, 60 * KM)) < 0.05

    # The main body has moved on meanwhile.
    moved_on = armies(game, [40, 70, 70], [80] * 3)
    assert check(game, moved_on, 80)[coming] == order
    order = check(game, moved_on | {coming: 59.8 * KM}, 100)[coming]
    assert km_apart(end_of(game, order), point_at(front, 70 * KM)) < 0.05


def test_a_long_winding_way_is_one_order(game: Game) -> None:
    even_tanks(game)
    coming = side_of(game, Player.BLUE)[0]
    group = group_of(game, coming)
    start = point_at(the_front(game), 0)
    # 40 km to the west with a point every 400 m, and one sharp corner.
    way = [
        start.point_from_heading(270, i * 400).point_from_heading(0, i % 2 * 90)
        for i in range(101)
    ]
    corner = start.point_from_heading(270, 20 * KM).point_from_heading(180, 5 * KM)
    way[50] = corner
    group.arrived, group.way = False, tuple(way)

    places = armies(game, [0, 60, 60], [70] * 3)
    order = check(game, places)[coming]
    assert isinstance(order, Move) and order.road
    points = [(p.x, p.y) for p in way]
    assert set(order.points) <= set(points), "points of the way"
    assert order.points[-1] == points[-1]
    assert (corner.x, corner.y) in order.points
    assert len(order.points) < 10
    driven = LineString([(start.x, start.y), *order.points])
    assert all(driven.distance(XY(*p)) <= 200 for p in points)


def test_one_error_stops_nobody_else(
    game: Game,
    open_land: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tanks(game, 10, 10, 10, player=Player.BLUE)
    tanks(game, 5, 0, 0, player=Player.RED)
    coming, other, there = [group_of(game, n) for n in side_of(game, Player.BLUE)]
    for group in (coming, other):
        group.arrived = False
        group.way = (point_at(the_front(game), 0), point_at(the_front(game), 30 * KM))
    places = {coming.name: 2.0 * KM, other.name: 2.0 * KM, there.name: 40.0 * KM}
    places |= dict.fromkeys(side_of(game, Player.RED), 60.0 * KM)
    theirs = game.war.army.support_at(the_front(game), Player.RED)
    assert theirs is not None
    support = theirs.name

    def fail(*_: object, **__: object) -> None:
        raise ValueError("no such thing")

    # The way of one group is broken, and so is blue's part of the front.
    monkeypatch.setattr(coming, "way", (None, None))
    monkeypatch.setattr("game.warcommander.staff.place_for_group", fail)
    orders = check(game, places | {support: 70.0 * KM})

    assert orders[coming.name] is None
    assert orders[other.name] is not None
    assert orders[support] is not None
    failed = [m for m in caplog.messages if "failed" in m]
    assert failed == [
        f"Army: commanding {coming.name} failed",
        "Army: commanding BLUE at Fulda-Bindersleben failed",
    ]


def test_a_front_without_armies(game: Game) -> None:
    lose(game, side_of(game, Player.BLUE))
    reds = side_of(game, Player.RED)
    check(game, dict.fromkeys(reds, 60 * KM))
    assert "SPEARHEAD" in tactics_of(game, Player.RED)
    line = line_km(game)

    lose(game, reds)
    assert check(game, {}, 1) == {}
    assert line_km(game) == line


# CAS and the drones.


def line_at(game: Game, km: float, minute: float = 0) -> None:
    """The line of the front stands there at that minute's look."""
    places = armies(game, [km - 5] * 3, [km + 5] * 3)
    follow(
        game,
        seen(game, places),
        start_of(game) + timedelta(minutes=minute),
        GameUpdateEvents(),
    )
    assert line_km(game) == pytest.approx(km, abs=0.01)


def planned_at_45(game: Game) -> None:
    """The line stands at 45 km, and CAS and drones were planned for that."""
    line_at(game, 45)
    state_of(game).cas_at = 45 * KM


def cas_at_the_front(game: Game) -> Flight:
    """A CAS flight of its own package, over the target in five hours."""
    squadron = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.capable_of(FlightType.CAS)
        and not s.aircraft.helicopter
        and s.untasked_aircraft >= 2
    )
    package = Package(the_front(game), game.db.flights)
    flight = Flight(package, squadron, 2, FlightType.CAS, StartType.COLD, None)
    package.add_flight(flight)
    flight.recreate_flight_plan()
    package.time_over_target = start_of(game) + timedelta(hours=5)
    game.blue.ato.add_package(package)
    return flight


def patrol_of(flight: Flight) -> set[tuple[int, int]]:
    plan = flight.flight_plan
    assert isinstance(plan, CasFlightPlan)
    ends = (plan.layout.patrol_start, plan.layout.patrol_end)
    return {(round(p.position.x), round(p.position.y)) for p in ends}


def bounds(game: Game) -> set[tuple[int, int]]:
    found = FrontLineConflictDescription.frontline_bounds(the_front(game), game.theater)
    return {
        (round(p.x), round(p.y)) for p in (found.left_position, found.right_position)
    }


def air(
    game: Game,
    minute: float = 0,
    drones: Mapping[str, Point] = {},
    busy: Sequence[Package] = (),
) -> tuple[list[Package], dict[str, Orbit]]:
    """What `move_air` does at that minute, with these drones in the air."""
    units = tuple(
        live_unit(f"{name} unit", name, "MQ-9 Reaper", 2, at)
        for name, at in drones.items()
    )
    now = start_of(game) + timedelta(minutes=minute)
    snapshot = LiveSnapshot(0, "b1", 1, 0, units, 0)
    packages, orders = move_air(game, snapshot, now, busy)
    return packages, dict(orders)


def test_waiting_cas_follows_the_line(game: Game) -> None:
    planned_at_45(game)
    waiting, launched = cas_at_the_front(game), cas_at_the_front(game)
    launched.launched = True
    before = patrol_of(waiting)
    tot = waiting.package.time_over_target
    assert before == bounds(game)

    line_at(game, 49, 1)
    assert air(game, 1)[0] == []
    assert patrol_of(waiting) == before != bounds(game)

    line_at(game, 50.2, 2)
    assert air(game, 2)[0] == [waiting.package]
    assert patrol_of(waiting) == bounds(game) != before
    assert waiting.package.time_over_target == tot
    assert patrol_of(launched) == before
    assert air(game, 3)[0] == [], "once"

    # Left alone while the line moves, it has its turn when it is free.
    line_at(game, 45, 4)
    assert air(game, 4, busy=[waiting.package])[0] == []
    assert air(game, 5, busy=[waiting.package])[0] == []
    assert patrol_of(waiting) != bounds(game)
    assert air(game, 6)[0] == [waiting.package]
    assert patrol_of(waiting) == bounds(game)
    assert air(game, 7)[0] == [], "once"

    # With a longer way it could be overdue: it keeps its plan.
    due = patrol_of(waiting)
    late = (waiting.flight_plan.startup_time() - start_of(game)) / timedelta(minutes=1)
    line_at(game, 56, late + 60)
    assert air(game, late + 60)[0] == []
    assert patrol_of(waiting) == due


def test_cas_that_cannot_be_planned_again(
    game: Game, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    planned_at_45(game)
    flight = cas_at_the_front(game)
    second = Flight(
        flight.package, flight.squadron, 2, FlightType.CAS, StartType.COLD, None
    )
    flight.package.add_flight(second)
    second.recreate_flight_plan()
    plans = flight.flight_plan, second.flight_plan
    recreate = Flight.recreate_flight_plan

    def fail_for_the_second(self: Flight) -> None:
        if self is second:
            raise PlanningError("no way there")
        recreate(self)

    monkeypatch.setattr(Flight, "recreate_flight_plan", fail_for_the_second)
    line_at(game, 51, 1)
    for minute in (1, 2):
        assert air(game, minute)[0] == []
    assert (flight.flight_plan, second.flight_plan) == plans
    assert flight.flight_plan is plans[0]
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert [w for w in warnings if "no way there" in w] == [
        f"Army: CAS {flight.package.target.name} was not planned again: no way there"
    ]


FAC = {"frequency": 251000000, "callname": 1}


def note_drone(game: Game, name: str, front: FrontLine, player: Player) -> None:
    fac = FAC if player.is_blue else None
    game.live.name_map.drones[name] = DroneInfo(
        player, front.blue_cp, front.red_cp, fac
    )


def at(game: Game, orbit: Orbit) -> Point:
    return Point(orbit.x, orbit.y, game.theater.terrain)


def test_drones_follow_the_line(game: Game) -> None:
    front = the_front(game)
    planned_at_45(game)
    note_drone(game, "Blue", front, Player.BLUE)
    note_drone(game, "Red", front, Player.RED)
    old = point_at(front, 45 * KM)
    behind = old.point_from_heading(direction_at(front, 45 * KM).degrees, 18520)
    both = {"Blue": old, "Red": behind}
    assert air(game, 0, both)[1] == {}

    line_at(game, 49, 1)
    assert air(game, 1, both)[1] == {}
    line_at(game, 50.2, 2)
    orders = air(game, 2, both)[1]
    blue, red = orders["Blue"], orders["Red"]
    line = point_at(front, 50.2 * KM)
    assert km_apart(at(game, blue), line) < 0.01
    assert km_apart(at(game, red), line) == pytest.approx(18.52, abs=0.01)
    assert front.progress_of(at(game, red)) > 60 * KM
    assert (blue.fac, red.fac) == (FAC, None)

    # Until the mission has confirmed it.
    confirmed = game.war.army.confirmed
    confirmed["Blue"] = blue
    assert set(air(game, 3, both)[1]) == {"Red"}
    confirmed["Red"] = red
    there = {"Blue": at(game, blue), "Red": at(game, red)}
    assert air(game, 4, there)[1] == {}

    # Too far from it, but not at once.
    away = there | {"Blue": point_at(front, 34 * KM)}
    assert air(game, 11, away)[1] == {}
    assert air(game, 12, away)[1] == {"Blue": blue}
    assert air(game, 13, away)[1] == {}

    # Shot down, then back at its old place under its old name.
    game.live.dead.add("Blue unit")
    assert air(game, 14, {"Red": there["Red"]})[1] == {}
    assert air(game, 44, there | {"Blue": old})[1] == {"Blue": blue}, "5 km off"

    # Another mission begins with its drones over the line.
    game.war.army.confirmed_in = ("b0", 1)
    line_at(game, 52, 45)
    assert air(game, 45, there)[1] == {}


def test_drone_of_a_lost_front(game: Game) -> None:
    line_at(game, 45)
    first, second, *_ = game.theater.conflicts()
    for front in game.theater.conflicts():
        if front not in (first, second):
            note_drone(game, f"Other {front.name}", front, Player.BLUE)
    note_drone(game, "First", first, Player.BLUE)
    note_drone(game, "Second", second, Player.BLUE)
    lost = DroneInfo(Player.BLUE, first.blue_cp, second.red_cp, FAC)
    if lost.red_cp in lost.blue_cp.front_lines:
        lost = DroneInfo(Player.BLUE, first.red_cp, first.blue_cp, FAC)
    game.live.name_map.drones["Lost"] = lost
    lines = {f: point_at(f, state_line(game, f)) for f in game.theater.conflicts()}
    drones = {
        name: lines[f]
        for name, d in game.live.name_map.drones.items()
        if (f := d.blue_cp.front_lines.get(d.red_cp)) in lines and name != "Lost"
    }
    drones["Lost"] = lines[first]
    assert air(game, 0, drones)[1] == {}, "every front has one"

    del drones["Second"]
    orders = air(game, 1, drones)[1]
    assert set(orders) == {"Lost"}
    assert km_apart(at(game, orders["Lost"]), lines[second]) < 0.01

    # It stays there when the first front loses its drone, too.
    game.war.army.confirmed["Lost"] = orders["Lost"]
    drones["Lost"] = lines[second]
    del drones["First"]
    assert air(game, 2, drones)[1] == {}


def state_line(game: Game, front: FrontLine) -> float:
    return game.war.army.fronts[front.blue_cp.id, front.red_cp.id].line
