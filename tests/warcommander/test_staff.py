"""The staff's look at the war: where the armies are, and the line between them."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Mapping, Sequence

import pytest

from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.game import Game
from game.sim import GameUpdateEvents
from game.theater import FrontLine
from game.theater.player import Player
from game.warcommander.army import BattleGroup, FrontState, Tactic
from game.warcommander.staff import follow
from game.warcommander.ways import point_at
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


def seen(game: Game, places: Mapping[str, float]) -> LiveSnapshot:
    """A snapshot with the units of these groups, each group at one place of its
    front's route, in metres from blue's base."""
    units = []
    for name, progress in places.items():
        group = group_of(game, name)
        assert group.front is not None
        at = point_at(group.front, progress)
        side = 2 if group.player.is_blue else 1
        for unit in group.units:
            units.append(
                LiveUnit(
                    name=unit.name,
                    group=unit.dcs_group,
                    category="ground",
                    type=unit.unit_type.dcs_unit_type.id,
                    side=side,
                    x=at.x,
                    y=at.y,
                    alt=0,
                    heading=0,
                    speed=0,
                    in_air=False,
                    player=None,
                )
            )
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
