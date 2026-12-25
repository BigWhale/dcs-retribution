"""The starting armies of a dynamic campaign, and small groups joining."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterator

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
from dcs.mapping import Point

from game.data.units import UnitClass
from game.dcs.groundunittype import GroundUnitType
from game.game import Game
from game.ground_forces.ai_ground_planner import reserve_armor_for
from game.sim.missionresultsprocessor import MissionResultsProcessor
from game.theater import ControlPoint, FrontLine
from game.theater.player import Player
from game.warcommander.army import BattleGroup
from game.warcommander.tactics import weight
from qt_ui.models import GameModel
from qt_ui.simcontroller import SimController
from qt_ui.windows.basemenu.NewUnitTransferDialog import NewUnitTransferDialog
from tests.conftest import CAMPAIGN, new_game, save_and_load

#: Bindersleben, red, has two fronts here.
FULDA = Path("resources/campaigns/fulda_gap_1985.yaml")

SIDES = (Player.BLUE, Player.RED)


def a_game(campaign: Path = CAMPAIGN, dynamic: bool = True) -> Game:
    return new_game(dynamic=dynamic, squadrons_start_full=True, campaign_file=campaign)


def begin(game: Game) -> None:
    game.pass_turn(no_action=True)


def the_front(game: Game) -> FrontLine:
    (front,) = game.theater.conflicts()
    return front


def fronts_of_sides(game: Game) -> Iterator[tuple[FrontLine, Player]]:
    for front in game.theater.conflicts():
        for player in SIDES:
            yield front, player


def fighting(cp: ControlPoint) -> int:
    return sum(n for t, n in cp.base.armor.items() if weight(t) > 0)


def a_tank(game: Game, player: Player) -> GroundUnitType:
    return next(
        t
        for t in game.coalition_for(player).faction.frontline_units
        if t.unit_class is UnitClass.TANK
    )


def fighting_reserve(cp: ControlPoint) -> int:
    return sum(n for t, n in reserve_armor_for(cp).items() if weight(t) > 0)


def only_has(cp: ControlPoint, armor: dict[GroundUnitType, int]) -> None:
    """The base has that armor, and nothing comes with the turn."""
    cp.base.armor = dict(armor)
    cp.ground_unit_orders.units.clear()


def names_at(game: Game, cp: ControlPoint) -> list[str]:
    return [g.name for g in game.war.army.groups if g.home is cp]


def test_starting_armies(saved_games: Path, tmp_path: Path) -> None:
    game = a_game(FULDA)
    assert not game.war.army.groups, "nothing before the campaign begins"
    begin(game)
    loaded = save_and_load(game, tmp_path / "army.retribution")
    army = loaded.war.army

    for front, player in fronts_of_sides(loaded):
        groups = army.at_front(front, player)
        assert [len(g.units) for g in groups] == [10, 10, 10]
        assert all(weight(u.unit_type) > 0 for g in groups for u in g.units)
        # Every type is spread evenly over the groups.
        for unit_type in {u.unit_type for g in groups for u in g.units}:
            counts = [sum(u.unit_type is unit_type for u in g.units) for g in groups]
            assert max(counts) - min(counts) <= 1
        support = army.support_at(front, player)
        assert support is not None and len(support.units) == 6
        assert support.strength == 0
    fulda = next(cp for cp in loaded.theater.controlpoints if cp.name == "Fulda")
    assert names_at(loaded, fulda) == ["Fulda A", "Fulda B", "Fulda C", "Fulda Support"]
    names = [u.name for g in army.groups for u in g.units]
    assert "Fulda A-3" in names and len(names) == len(set(names))
    for home in {g.home for g in army.groups}:
        for unit_type, count in army.count_at(home).items():
            assert home.base.armor[unit_type] >= count
    at_the_front = [cp for cp in loaded.theater.controlpoints if cp.has_frontline]
    assert [fighting_reserve(cp) for cp in at_the_front] == [30, 30, 30]


def test_bought_units_count_towards_the_army(saved_games: Path) -> None:
    game = a_game(FULDA)
    bases = {cp.name: cp for cp in game.theater.controlpoints}
    few, many = bases["Fulda"], bases["Schweinfurt"]
    tank = a_tank(game, Player.BLUE)
    only_has(few, {tank: 12})
    only_has(many, {tank: 50})
    begin(game)
    army = game.war.army

    assert few.base.total_armor == 66
    assert few.base.armor[tank] >= 12
    assert army.count_at(few)[tank] >= 12
    assert fighting_reserve(few) == 30

    # The 20 left over are in the stock, so that only 10 are new.
    assert fighting(many) == 60
    assert many.base.total_armor == 66
    assert many.deployable_front_line_units == 30
    assert fighting_reserve(many) == 30
    assert reserve_armor_for(many)[tank] >= 20


def test_battle_groups_do_not_leave_with_the_reserve(
    saved_games: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QApplication.instance() or QApplication([])
    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda _parent, _title, text, *_: warnings.append(text)
    )
    game = a_game(FULDA)
    bases = {cp.name: cp for cp in game.theater.controlpoints}
    base = bases["Schweinfurt"]
    tank = a_tank(game, Player.BLUE)
    only_has(base, {tank: 60})
    begin(game)
    army = game.war.army
    model = GameModel(game, SimController(game))
    dialogs = [NewUnitTransferDialog(model, base) for _ in range(2)]
    for dialog in dialogs:
        (add,) = [b for b in dialog.findChildren(QPushButton) if b.text() == "->"]
        for _ in range(35):
            add.click()
        assert dialog.transfer_panel.transfers == {tank: 30}

    for dialog in dialogs:
        dialog.submit_button.click()

    (transfer,) = game.blue.transfers.pending_transfers
    assert transfer.units == {tank: 30}
    assert len(warnings) == 1, "the second finds the reserve gone"
    assert base.base.armor == army.count_at(base)

    # The capture cheat's redeployment.
    MissionResultsProcessor(game).redeploy_units(bases["Fulda"])
    assert base.base.armor == army.count_at(base)
    del app


def test_fewer_groups_by_setting(saved_games: Path) -> None:
    game = a_game()
    game.settings.battle_groups_red = 2
    begin(game)
    army, front = game.war.army, the_front(game)
    assert len(army.at_front(front, Player.BLUE)) == 3
    assert len(army.at_front(front, Player.RED)) == 2


def test_two_fronts(saved_games: Path) -> None:
    game = a_game(FULDA)
    base = next(cp for cp in game.theater.controlpoints if len(cp.front_lines) == 2)
    only_has(base, {})
    begin(game)
    assert base.base.total_armor == 102
    names = names_at(game, base)
    assert len(names) == len(set(names)) == 8
    letters = [n[-1] for n in names if re.search(r" [A-Z]$", n)]
    assert letters == list("ABCDEF")


def left_with(group: BattleGroup, count: int, game: Game) -> list[str]:
    """Kills all but the group's first units; the names of those."""
    names = [u.name for u in group.units]
    game.war.army.forget(names[count:])
    return names[:count]


def place(group: BattleGroup, at: Point) -> None:
    for unit in group.units:
        unit.place = at


def test_small_group_joins(saved_games: Path) -> None:
    game = a_game(FULDA)
    begin(game)
    army = game.war.army
    front = next(iter(game.theater.conflicts()))
    small, far, near = army.at_front(front, Player.BLUE)
    support = army.support_at(front, Player.BLUE)
    assert support is not None
    at = front.position
    place(small, at)
    place(far, at.point_from_heading(0, 5000))
    place(near, at.point_from_heading(90, 2000))
    place(support, at)

    survivors = left_with(small, 2, game)
    left_with(support, 1, game)
    # Neither joins the other while only one of them is at the front.
    small.arrived = False
    army.join_small()
    assert army.at_front(front, Player.BLUE) == [small, far, near]
    small.arrived = True
    army.join_small()

    assert army.at_front(front, Player.BLUE) == [far, near]
    joined = [u for u in near.units if u.name in survivors]
    assert len(near.units) == 12 and len(far.units) == 10
    assert [u.dcs_group for u in joined] == [small.name] * 2
    assert army.support_at(front, Player.BLUE) is support

    left_with(near, 0, game)
    left_with(far, 1, game)
    army.join_small()
    assert army.at_front(front, Player.BLUE) == [far]
    assert len(far.units) == 1


def test_turn_based_has_no_army(saved_games: Path) -> None:
    game = a_game(dynamic=False)
    begin(game)
    assert not game.war.army.groups
    front = the_front(game)
    assert set(game.ground_planners) == {front.blue_cp.id, front.red_cp.id}
