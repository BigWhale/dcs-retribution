"""The stock of the bases at the front, what they need, and the convoys that bring it."""

from __future__ import annotations

import logging
from datetime import timedelta
from itertools import combinations
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence

import pytest
from dcs.mapping import Point

from game.companionlink.eventlog import LogEntry, LogRef
from game.companionlink.livelosses import apply_entries
from game.companionlink.ordering import due
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.data.units import UnitClass
from game.dcs.groundunittype import GroundUnitType
from game.game import Game
from game.ground_forces.ai_ground_planner import reserve_armor_for
from game.sim import GameUpdateEvents
from game.theater import ControlPoint, Player
from game.theater.theatergroundobject import TheaterGroundObject
from game.unitmap import FrontLineUnit
from game.warcommander.army import BattleGroup, Move
from game.warcommander.convoys import (
    full_strength,
    missing_at,
    stock_at,
    supply,
    vehicle_rate,
)
from game.warcommander.industry import Industry, note_start
from game.warcommander.staff import command, follow
from game.warcommander.ways import distance_to, point_at
from tests.conftest import CAMPAIGN, new_game, save_and_load

BLUE, RED = Player.BLUE, Player.RED

FULDA_GAP = Path("resources/campaigns/fulda_gap_1985.yaml")
NEVADA = Path("resources/campaigns/nevada_full.yaml")


def a_game(campaign: Path = FULDA_GAP) -> Game:
    return new_game(dynamic=True, squadrons_start_full=True, campaign_file=campaign)


def begin(game: Game) -> None:
    game.pass_turn(no_action=True)


@pytest.fixture
def game(saved_games: Path) -> Game:
    game = a_game()
    begin(game)
    return game


@pytest.fixture(autouse=True)
def no_errors(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """The staff and the supply log an error and go on."""
    yield
    records = [r for r in caplog.get_records("call") if r.name == "game.warcommander"]
    assert not [r.message for r in records if r.levelno >= logging.ERROR]


def base(game: Game, name: str) -> ControlPoint:
    return next(cp for cp in game.theater.controlpoints if cp.name == name)


def destroy(*targets: TheaterGroundObject) -> None:
    for tgo in targets:
        for unit in tgo.units:
            unit.alive = False


def factories(game: Game, player: Player) -> list[TheaterGroundObject]:
    return [
        tgo
        for cp in game.theater.control_points_for(player)
        for tgo in cp.connected_objectives
        if tgo.is_factory
    ]


def fronts_of(game: Game, player: Player) -> int:
    return sum(len(cp.front_lines) for cp in game.theater.control_points_for(player))


def die(game: Game, home: ControlPoint, count: int, group: str = "") -> None:
    """The first fighting vehicles of the base's battle groups die in the mission; or
    those of one group."""
    groups = [
        g
        for g in game.war.army.groups
        if g.home is home and not g.support and group in g.name
    ]
    units = [u for g in groups for u in g.units][:count]
    for unit in units:
        game.live.name_map.front_line_units[unit.name] = FrontLineUnit(
            unit.unit_type, home
        )
    apply_entries(
        game,
        [
            LogEntry(seq, "dead", "b1", 1, unit=LogRef(u.name))
            for seq, u in enumerate(units, start=1)
        ],
    )


def test_full_strength(game: Game) -> None:
    fulda, schweinfurt = base(game, "Fulda"), base(game, "Schweinfurt")
    [front] = fulda.front_lines.values()
    [without_depots] = schweinfurt.front_lines.values()
    assert full_strength(front, BLUE) == 30
    assert full_strength(without_depots, BLUE) == 30

    buildings = [unit for tgo in fulda.all_ammo_depots for unit in tgo.units]
    assert len(buildings) == 3
    buildings[0].alive = False
    assert full_strength(front, BLUE) == 25
    destroy(*fulda.all_ammo_depots)
    assert full_strength(front, BLUE) == 15
    assert full_strength(front, RED) == 30, "the depots are blue's"


def test_full_strength_by_setting(saved_games: Path) -> None:
    game = a_game()
    game.settings.battle_groups_red = 4
    begin(game)
    # The starting groups count, whatever the setting becomes later.
    game.settings.battle_groups_red = 6
    game.settings.battle_groups_blue = 1
    fronts = list(base(game, "Bindersleben").front_lines.values())
    assert [full_strength(front, RED) for front in fronts] == [40, 40]
    assert [full_strength(front, BLUE) for front in fronts] == [30, 30]
    assert missing_at(base(game, "Bindersleben")) == 0


def test_missing_at_a_base(game: Game) -> None:
    for cp in game.theater.controlpoints:
        if cp.has_frontline:
            assert (stock_at(cp), missing_at(cp)) == (30, 0), cp.name
    fulda = base(game, "Fulda")

    die(game, fulda, 12)

    assert (stock_at(fulda), missing_at(fulda)) == (30, 12)
    destroy(*fulda.all_ammo_depots)
    assert missing_at(fulda) == 0


def test_vehicle_rate(game: Game, tmp_path: Path) -> None:
    assert vehicle_rate(game, BLUE) == vehicle_rate(game, RED) == 24, "not counted yet"
    for player in (BLUE, RED):
        note_start(game, player)
    assert vehicle_rate(game, BLUE) == vehicle_rate(game, RED) == 24

    base(game, "Allstedt").capture(game, GameUpdateEvents(), BLUE)
    assert fronts_of(game, BLUE) != 2
    note_start(game, BLUE)
    assert vehicle_rate(game, BLUE) == 24
    game = save_and_load(game, tmp_path / "rate.retribution")
    note_start(game, BLUE)
    assert vehicle_rate(game, BLUE) == 24

    working = factories(game, BLUE)
    assert len(working) == 4
    destroy(*working[:2])
    assert vehicle_rate(game, BLUE) == 15
    destroy(*working)
    assert vehicle_rate(game, BLUE) == 6
    counted = game.war.side(BLUE).industry_at_start
    assert counted is not None
    counted[Industry.FACTORY] = 0
    assert vehicle_rate(game, BLUE) == 24

    game.settings.vehicle_rate_blue = 0
    assert vehicle_rate(game, BLUE) == 0


@pytest.mark.parametrize("campaign, rate", [(CAMPAIGN, 12), (NEVADA, 48)])
def test_vehicle_rate_goes_by_the_fronts(
    saved_games: Path, campaign: Path, rate: int
) -> None:
    game = a_game(campaign)
    begin(game)
    for player in (BLUE, RED):
        note_start(game, player)
        assert vehicle_rate(game, player) == rate


# The convoys.


def a_type(game: Game, unit_class: UnitClass, player: Player = BLUE) -> GroundUnitType:
    units = game.coalition_for(player).faction.frontline_units
    return min(
        (t for t in units if t.unit_class is unit_class), key=lambda t: t.variant_id
    )


def set_stock(
    game: Game, cp: ControlPoint, count: int, unit_class: UnitClass = UnitClass.TANK
) -> None:
    """The base has that many of one type in reserve, and nothing else."""
    cp.base.armor = game.war.army.count_at(cp)
    cp.base.commission_units({a_type(game, unit_class, cp.captured): count})


def group_of(game: Game, name: str) -> BattleGroup:
    return next(g for g in game.war.army.groups if g.name == name)


def convoys(game: Game, player: Player = BLUE) -> list[BattleGroup]:
    return [
        g for g in game.war.army.groups if g.convoy is not None and g.player is player
    ]


def live(name: str, group: str, unit_type: str, side: int, at: Point) -> LiveUnit:
    return LiveUnit(
        name, group, "ground", unit_type, side, at.x, at.y, 0, 0, 0, False, None
    )


def check_the_books(game: Game) -> None:
    """The armor of every base is what its groups and its reserve have together, and
    each vehicle that can die in the mission is booked at its home."""
    army = game.war.army
    for cp in game.theater.controlpoints:
        books = dict(reserve_armor_for(cp))
        for unit_type, count in army.count_at(cp).items():
            books[unit_type] = books.get(unit_type, 0) + count
        assert books == {t: n for t, n in cp.base.armor.items() if n}, cp.name
    names = [u.name for g in army.groups for u in g.units]
    assert len(names) == len(set(names))
    for group in convoys(game, BLUE) + convoys(game, RED):
        for unit in group.units:
            known = game.live.name_map.front_line_units[unit.name]
            assert (known.unit_type, known.origin) == (unit.unit_type, group.home)


def look(
    game: Game,
    minute: float,
    places: Optional[Mapping[str, Point]] = None,
    others: Sequence[LiveUnit] = (),
    spawned: bool = True,
) -> LiveSnapshot:
    """The staff's look at that minute, with these groups at a new place and all others
    where they were; the first time blue 40 km from its base, red 60 km from blue's.
    A convoy that the last look made is in the mission now, if it was `spawned`; if not
    it is not in the snapshot."""
    units = list(others)
    for group in game.war.army.groups:
        if not (group.in_mission or spawned):
            continue
        told = (places or {}).get(group.name)
        for unit in group.units:
            place = told or unit.place
            if place is None:
                assert group.front is not None
                km = 40 if group.player.is_blue else 60
                place = point_at(group.front, km * 1000)
            dcs_type = unit.unit_type.dcs_unit_type.id
            side = 2 if group.player.is_blue else 1
            units.append(live(unit.name, unit.dcs_group, dcs_type, side, place))
    snapshot = LiveSnapshot(int(minute), "b1", 1, 0, tuple(units), 0)
    now = game.conditions.start_time + timedelta(minutes=minute)
    follow(game, snapshot, now, GameUpdateEvents())
    supply(game, snapshot, now)
    command(game, snapshot, now)
    check_the_books(game)
    return snapshot


def looks(game: Game, start: int, end: int) -> None:
    for minute in range(start, end + 1):
        look(game, minute)


def on_front(game: Game, km: float) -> Point:
    """A place of the front from Fulda to Bindersleben."""
    [front] = base(game, "Fulda").front_lines.values()
    return point_at(front, km * 1000)


def progress(game: Game, player: Player = BLUE) -> float:
    return game.war.army.production[player].progress


def test_convoy_to_a_base(game: Game, caplog: pytest.LogCaptureFixture) -> None:
    fulda, fritzlar = base(game, "Fulda"), base(game, "Fritzlar")
    set_stock(game, fulda, 18)
    armor = fulda.base.total_armor

    looks(game, 0, 24)
    assert not convoys(game)
    with caplog.at_level(logging.INFO, "game.warcommander"):
        look(game, 25)

    [group] = convoys(game)
    assert group.name == "Blue Supply 1"
    assert "Army: Blue Supply 1 leaves Fritzlar for Fulda with 10 vehicles" in (
        caplog.messages
    )
    assert [u.name for u in group.units] == [f"Blue Supply 1-{i}" for i in range(1, 11)]
    assert all(u.dcs_group == group.name for u in group.units)
    assert group.fighting_units == 10
    assert (group.home, group.enemy, group.arrived) == (fulda, None, False)
    assert (group.in_mission, group.wanted) == (False, None)
    road = fritzlar.convoy_route_to(fulda)
    assert group.way == road
    assert group.place is not None and group.place.distance_to_point(road[0]) < 200
    assert fulda.base.total_armor == armor + 10
    assert (stock_at(fulda), missing_at(fulda)) == (18, 2)
    assert fulda.deployable_front_line_units == 30, "it is not at the front"

    convoy = group.convoy
    assert convoy is not None and convoy.stops == (fritzlar, fulda)
    assert (convoy.name, convoy.size, convoy.destination) == (group.name, 10, fulda)
    assert convoy.is_friendly(BLUE) and not convoy.is_friendly(RED)
    assert convoy.route_end == road[-1]

    look(game, 26, {group.name: road[1]})
    assert convoy.position.distance_to_point(road[1]) < 1
    assert isinstance(group.wanted, Move) and group.wanted.road
    end = Point(*group.wanted.points[-1], game.theater.terrain)
    assert distance_to(road, end) < 1


def test_the_wait_for_the_mission_is_not_idling(
    game: Game, caplog: pytest.LogCaptureFixture
) -> None:
    """A convoy sent off road at its start has only just begun to drive."""
    set_stock(game, base(game, "Fulda"), 18)
    looks(game, 0, 25)
    for minute in range(26, 40):
        look(game, minute, spawned=False)
    [group] = convoys(game)
    assert group.place is not None and not group.in_mission
    at = group.place.point_from_heading(0, 5000)
    tank = a_type(game, UnitClass.TANK, RED).dcs_unit_type.id

    with caplog.at_level(logging.INFO, "game.warcommander"):
        look(game, 40, others=[live("Raid-1", "Raid", tank, 1, at)])

    assert isinstance(group.wanted, Move) and not group.wanted.road
    assert not [m for m in caplog.messages if "stands idle" in m]


def test_nothing_is_stored_up(game: Game) -> None:
    for minute in range(0, 301, 30):
        look(game, minute)
    assert progress(game) == 0
    set_stock(game, base(game, "Fulda"), 18)

    looks(game, 301, 324)
    assert not convoys(game)
    look(game, 325)
    assert len(convoys(game)) == 1
    assert progress(game) == pytest.approx(0)


def test_convoy_goes_to_the_worst_front(game: Game) -> None:
    fulda, schweinfurt = base(game, "Fulda"), base(game, "Schweinfurt")
    set_stock(game, fulda, 20)
    set_stock(game, schweinfurt, 20, UnitClass.APC)

    looks(game, 0, 25)
    [first] = convoys(game)
    assert first.home is schweinfurt
    assert first.convoy is not None
    assert first.convoy.origin is base(game, "Frankfurt")

    looks(game, 26, 49)
    assert convoys(game) == [first]
    look(game, 50)
    assert [g.home for g in convoys(game)] == [schweinfurt, fulda]


def test_the_worst_front_waits_for_a_whole_convoy(game: Game) -> None:
    """A base that needs fewer vehicles does not take them from it before."""
    fulda, schweinfurt = base(game, "Fulda"), base(game, "Schweinfurt")
    set_stock(game, fulda, 25)
    set_stock(game, schweinfurt, 20, UnitClass.APC)
    looks(game, 0, 24)
    assert not convoys(game)
    look(game, 25)
    assert [g.home for g in convoys(game)] == [schweinfurt]


def test_short_ways_go_by_road(game: Game) -> None:
    fulda, fritzlar = base(game, "Fulda"), base(game, "Fritzlar")
    here = fritzlar.position
    fritzlar.convoy_routes[fulda] = (here, here.point_from_heading(0, 8000))
    near = {f"Fulda {letter}": on_front(game, 8) for letter in "ABC"}
    look(game, 0, near)
    die(game, fulda, 7)
    set_stock(game, fulda, 25)
    look(game, 1)
    look(game, 60)
    look(game, 61)
    to_the_line, to_the_base = convoys(game)
    assert to_the_line.enemy is not None and to_the_base.enemy is None
    for group in (to_the_line, to_the_base):
        assert isinstance(group.wanted, Move) and group.wanted.road, group.name


def test_convoy_arrives_at_the_base(
    game: Game, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    set_stock(game, base(game, "Fulda"), 18)
    looks(game, 0, 25)
    game = save_and_load(game, tmp_path / "convoy.retribution")
    fulda = base(game, "Fulda")
    [group] = convoys(game)
    die(game, fulda, 2, group.name)
    names = {u.name for u in group.units}
    armor = dict(fulda.base.armor)
    end = group.way[-1]

    starts = [u.place for u in group.units]
    for unit in group.units:
        unit.place = end
    look(game, 26, spawned=False)
    assert convoys(game) == [group] and group.wanted is None, "not in the mission yet"
    for unit, start in zip(group.units, starts):
        unit.place = start
    look(game, 27, {group.name: end.point_from_heading(0, 2100)})
    assert convoys(game) == [group]
    with caplog.at_level(logging.INFO, "game.warcommander"):
        look(game, 28, {group.name: end.point_from_heading(0, 1900)})

    assert not convoys(game)
    assert fulda.base.armor == armor
    assert stock_at(fulda) == 26
    assert len(names) == 8 and names <= game.live.deleted_units
    assert not names & game.live.name_map.front_line_units.keys()
    assert "Army: Blue Supply 1 reached Fulda with 8 vehicles, stock 26" in (
        caplog.messages
    )


def test_stock_goes_to_the_line(game: Game) -> None:
    fulda = base(game, "Fulda")
    look(game, 0)
    die(game, fulda, 4)
    look(game, 1)
    assert not convoys(game)

    die(game, fulda, 3)
    look(game, 2)
    [group] = convoys(game)
    assert len(group.units) == 7 and stock_at(fulda) == 23
    assert (group.home, group.enemy) == (fulda, base(game, "Bindersleben"))
    assert not group.arrived and group.front is not None
    assert group not in game.war.army.at_front(group.front, BLUE)
    assert fulda.deployable_front_line_units == 30

    look(game, 3, {group.name: on_front(game, 5)})
    look(game, 4, {group.name: on_front(game, 15)})
    assert convoys(game) == [group] and not group.arrived
    assert isinstance(group.wanted, Move)

    # Two of them left are still a convoy, not a small battle group.
    die(game, fulda, 5, group.name)
    look(game, 5)
    assert group in convoys(game) and len(group.units) == 2


def test_line_convoy_joins_the_weakest(
    game: Game, caplog: pytest.LogCaptureFixture
) -> None:
    fulda = base(game, "Fulda")
    look(game, 0)
    die(game, fulda, 7, "Fulda B")
    # With one enemy group less blue advances, so that its groups have orders.
    die(game, base(game, "Bindersleben"), 10, "Bindersleben D")
    look(game, 1)
    [group] = convoys(game)

    look(game, 2, {group.name: on_front(game, 34)})
    assert convoys(game) == [group]
    with caplog.at_level(logging.INFO, "game.warcommander"):
        snapshot = look(game, 3, {group.name: on_front(game, 36)})

    assert not convoys(game)
    assert f"Army: {group.name} joined Fulda B" in caplog.messages
    joined = group_of(game, "Fulda B")
    assert [u.dcs_group for u in joined.units] == ["Fulda B"] * 3 + [group.name] * 7
    orders = dict(due(game, snapshot))
    assert orders["Fulda B"] == joined.wanted
    assert isinstance(orders[group.name], Move)


def test_line_convoy_becomes_a_group(
    game: Game, caplog: pytest.LogCaptureFixture
) -> None:
    fulda = base(game, "Fulda")
    look(game, 0)
    die(game, fulda, 30)
    look(game, 1)
    minute = 2

    def brings(km: float) -> str:
        """The first convoy on its way drives there; its name. The next one leaves when
        it has cleared the start."""
        nonlocal minute
        group = convoys(game)[0]
        name = group.name
        look(game, minute, {group.name: on_front(game, km)})
        minute += 1
        return name

    # The enemy alone makes the line at 60 km; without a main body the first goes on to
    # 5 km from there.
    first = brings(50)
    assert group_of(game, first).convoy is not None
    with caplog.at_level(logging.INFO, "game.warcommander"):
        assert brings(54.5) == first
    assert f"Army: {first} is Fulda A now" in caplog.messages
    army = game.war.army
    [front] = fulda.front_lines.values()
    assert [g.name for g in army.at_front(front, BLUE)] == ["Fulda A"]
    assert {u.dcs_group for u in group_of(game, "Fulda A").units} == {first}

    brings(51)
    brings(51)
    names = ["Fulda A", "Fulda B", "Fulda C"]
    assert [g.name for g in army.at_front(front, BLUE)] == names
    assert not convoys(game) and stock_at(fulda) == 0

    # With as many groups as at the start the next one joins, however big it is.
    set_stock(game, fulda, 30)
    for name, dead in zip(names, (1, 3, 2)):
        die(game, fulda, dead, name)
    look(game, minute)
    minute += 1
    sizes = {n: len(group_of(game, n).units) for n in names}
    weakest = min(names, key=lambda n: group_of(game, n).strength)
    size = len(convoys(game)[0].units)
    assert sizes[weakest] + size > 10
    brings(51)
    assert [g.name for g in army.at_front(front, BLUE)] == names
    assert {n: len(group_of(game, n).units) for n in names} == {
        **sizes,
        weakest: sizes[weakest] + size,
    }


def test_line_convoy_without_a_front_goes_into_the_stock(game: Game) -> None:
    fulda = base(game, "Fulda")
    look(game, 0)
    die(game, fulda, 7)
    look(game, 1)
    [group] = convoys(game)
    look(game, 2, {group.name: on_front(game, 30)})
    # The war is won: blue has no front left.
    fallen = list(game.theater.control_points_for(RED))
    for cp in fallen:
        cp.capture(game, GameUpdateEvents(), BLUE)
    game.war.army.settle_in(game, fallen)
    home = group.home
    assert group.front is None and group.way
    stock, armor = stock_at(home), home.base.total_armor

    look(game, 3)
    assert convoys(game) == [group], "it is still on its way"
    look(game, 4, {group.name: group.way[-1]})
    look(game, 5)

    assert group not in game.war.army.groups
    assert stock_at(home) == stock + 7 and home.base.total_armor == armor
    assert {u.name for u in group.units} <= game.live.deleted_units


def test_line_convoy_waits_for_groups_on_their_way(game: Game) -> None:
    """No more groups than at the start, also while none of them is there yet."""
    fulda = base(game, "Fulda")
    [front] = fulda.front_lines.values()
    look(game, 0)
    die(game, fulda, 7, "Fulda B")
    groups = game.war.army.at_front(front, BLUE)
    for group in groups:
        group.arrived = False
        group.way = (point_at(front, 0), point_at(front, 40_000))
    far = {g.name: on_front(game, 5) for g in groups}
    look(game, 1, far)
    [convoy] = convoys(game)

    # At the place where a main body would gather, 5 km behind the line.
    look(game, 2, {convoy.name: on_front(game, 55)})
    look(game, 3)
    assert convoys(game) == [convoy]
    assert game.war.army.at_front(front, BLUE) == groups

    look(game, 4, {"Fulda B": on_front(game, 38), convoy.name: on_front(game, 36)})
    assert not convoys(game)
    assert game.war.army.at_front(front, BLUE) == groups
    assert len(group_of(game, "Fulda B").units) == 10


def test_rear_reserve_goes_first(game: Game) -> None:
    schweinfurt, frankfurt = base(game, "Schweinfurt"), base(game, "Frankfurt")
    # Fulda needs some as well, so that vehicles go on being made.
    set_stock(game, base(game, "Fulda"), 20)
    set_stock(game, schweinfurt, 22, UnitClass.APC)
    looks(game, 0, 9)
    assert not convoys(game)
    set_stock(game, frankfurt, 8)

    look(game, 10)

    [group] = convoys(game)
    tank = a_type(game, UnitClass.TANK)
    assert [u.unit_type for u in group.units] == [tank] * 8
    assert group.home is schweinfurt
    assert group.convoy is not None and group.convoy.origin is frankfurt
    assert frankfurt.base.total_armor == 0
    assert progress(game) == pytest.approx(4)


def test_no_rear_source(game: Game, caplog: pytest.LogCaptureFixture) -> None:
    fulda, schweinfurt = base(game, "Fulda"), base(game, "Schweinfurt")
    for cp in list(game.theater.control_points_for(BLUE)):
        if not cp.has_frontline:
            cp._coalition = game.neutral
    assert not schweinfurt.has_factory

    def stocks() -> tuple[int, int]:
        assert not convoys(game)
        return stock_at(schweinfurt), stock_at(fulda)

    def miss_ten() -> None:
        set_stock(game, fulda, 20)
        set_stock(game, schweinfurt, 20, UnitClass.APC)

    miss_ten()
    looks(game, 0, 24)
    assert stocks() == (20, 20)
    with caplog.at_level(logging.INFO, "game.warcommander"):
        look(game, 25)
    assert stocks() == (30, 20)
    assert "Army: Schweinfurt gets 10 vehicles directly, stock 30" in caplog.messages
    looks(game, 26, 49)
    assert stocks() == (30, 20)
    look(game, 50)
    assert stocks() == (30, 30)

    destroy(*factories(game, BLUE))
    miss_ten()
    for minute in range(60, 150, 10):
        look(game, minute)
    assert stocks() == (20, 20)
    look(game, 150)
    assert stocks() == (30, 20)

    die(game, fulda, 7)
    look(game, 151)
    [group] = convoys(game)
    assert (group.home, group.front is None, len(group.units)) == (fulda, False, 7)


def test_vehicles_standing_at_the_start(game: Game) -> None:
    fulda, fritzlar = base(game, "Fulda"), base(game, "Fritzlar")
    set_stock(game, fulda, 18)
    road = fritzlar.convoy_route_to(fulda)
    standing = live("Hawk-1", "Hawk", "Hawk ln", 2, road[0])
    blocker = group_of(game, "Schweinfurt A")
    near = road[0].point_from_heading(road[1].heading_between_point(road[0]), 150)
    looks(game, 0, 24)

    look(game, 25, {blocker.name: near}, [standing])
    look(game, 60, {}, [standing])
    assert not convoys(game)
    assert progress(game) == pytest.approx(10), "one convoy waits, no more"
    look(game, 61, {blocker.name: road[1]}, [standing])

    [group] = convoys(game)
    places = [u.place for u in group.units if u.place is not None]
    assert len(places) == 10
    for place in places:
        assert distance_to(road, place) < 0.1
        assert place.distance_to_point(road[0]) >= 20
    for a, b in combinations(places, 2):
        assert a.distance_to_point(b) > 19.99


def test_no_place_for_a_convoy(game: Game) -> None:
    """On other maps a road may be shorter than a convoy, or have no points at all."""
    fulda, fritzlar = base(game, "Fulda"), base(game, "Fritzlar")
    schweinfurt, frankfurt = base(game, "Schweinfurt"), base(game, "Frankfurt")
    set_stock(game, fulda, 18, UnitClass.APC)
    set_stock(game, schweinfurt, 20)
    here = fritzlar.position
    fritzlar.convoy_routes[fulda] = (here, here.point_from_heading(0, 100))
    look(game, 0)
    look(game, 60)
    # Fulda has the worse odds, and holds up nobody else.
    [other] = convoys(game)
    assert other.home is schweinfurt
    assert progress(game) == pytest.approx(10), "one convoy waits, no more"

    # A road without points is none: the next source sends it.
    fritzlar.convoy_routes[fulda] = ()
    look(game, 61, {other.name: frankfurt.convoy_route_to(schweinfurt)[1]})
    [group] = [g for g in convoys(game) if g is not other]
    assert group.home is fulda
    assert group.convoy is not None and group.convoy.origin is frankfurt


def test_capture_leaves_convoys_to_a_base_alone(game: Game) -> None:
    """A capture gives groups without a front one; a convoy to a base wants none."""
    fulda = base(game, "Fulda")
    set_stock(game, fulda, 18)
    looks(game, 0, 25)
    [group] = convoys(game)
    way = group.way
    bindersleben = base(game, "Bindersleben")

    bindersleben.capture(game, GameUpdateEvents(), BLUE)
    game.war.army.settle_in(game, [bindersleben])

    assert (group.home, group.enemy, group.way) == (fulda, None, way)
    assert group.convoy is not None and not group.arrived
    check_the_books(game)
