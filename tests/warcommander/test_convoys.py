"""The stock of the bases at the front, and what they need."""

from __future__ import annotations

from pathlib import Path

import pytest

from game.companionlink.eventlog import LogEntry, LogRef
from game.companionlink.livelosses import apply_entries
from game.game import Game
from game.sim import GameUpdateEvents
from game.theater import ControlPoint, Player
from game.theater.theatergroundobject import TheaterGroundObject
from game.unitmap import FrontLineUnit
from game.warcommander.convoys import full_strength, missing_at, stock_at, vehicle_rate
from game.warcommander.industry import Industry, note_start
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


def die(game: Game, home: ControlPoint, count: int) -> None:
    """The first fighting vehicles of the base's battle groups die in the mission."""
    groups = [g for g in game.war.army.groups if g.home is home and not g.support]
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
