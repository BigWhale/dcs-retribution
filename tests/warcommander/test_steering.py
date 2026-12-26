"""The staff keeps the war moving: attacks that go on, fights that hold a front, groups
steered that stand idle, and those left behind the enemy's line."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from typing import Mapping, Optional

import pytest
from dcs.mapping import Point

from game.game import Game
from game.sim import GameUpdateEvents
from game.theater.player import Player
from game.warcommander.army import GroupOrder, Move, Tactic
from game.warcommander.staff import command, follow
from game.warcommander.ways import point_at
from tests.warcommander.test_staff import (
    armies,
    end_of,
    from_own_base,
    game,
    group_of,
    KM,
    km_apart,
    open_land,
    seen,
    side_of,
    start_of,
    tanks,
    the_front,
)

__all__ = ["game", "open_land"]

Places = Mapping[str, float | Point]


class War:
    """Looks of the staff, a minute apart or more; `life` is each group's, a vehicle."""

    def __init__(self, game: Game) -> None:
        self.game = game
        self.life: dict[str, float] = {}
        self.left_behind: list[str] = []

    def look(self, places: Places, minute: int) -> dict[str, Optional[GroupOrder]]:
        shot = seen(self.game, places)
        units = tuple(replace(u, life=self.life.get(u.group, 10)) for u in shot.units)
        shot = replace(shot, units=units)
        now = start_of(self.game) + timedelta(minutes=minute)
        follow(self.game, shot, now, GameUpdateEvents())
        self.left_behind = [g.name for g in command(self.game, shot, now)]
        return {n: group_of(self.game, n).wanted for n in places}

    def looks(
        self, places: Places, first: int, last: int
    ) -> list[Optional[GroupOrder]]:
        """The orders of the first of the groups, one a minute."""
        name = next(iter(places))
        return [self.look(places, m)[name] for m in range(first, last + 1)]


@pytest.fixture
def war(game: Game, open_land: None) -> War:
    return War(game)


def test_groups_that_passed_each_other_are_sent_back(war: War) -> None:
    """As at Fulda on 2026-12-26: each stood where the other had been."""
    game = war.game
    blue, *_ = tanks(game, 6, 0, 0, player=Player.BLUE)
    red, *_ = tanks(game, 6, 0, 0, player=Player.RED)
    here = point_at(the_front(game), 50 * KM)
    there = here.point_from_heading(90, 450)

    first = war.look({blue: here, red: there}, 0)
    assert km_apart(end_of(game, first[blue]), there) < 0.01
    passed = {blue: there, red: here}
    again = war.look(passed, 5)

    for name, enemy_at in ((blue, here), (red, there)):
        order = again[name]
        assert isinstance(order, Move) and order.attack is not None
        assert km_apart(end_of(game, order), enemy_at) < 0.01


@pytest.mark.parametrize("reds, goes_on", [(20, False), (40, True)])
def test_a_fight_holds_the_front_without_a_clear_advantage(
    war: War, reds: int, goes_on: bool
) -> None:
    game = war.game
    blue, *_ = tanks(game, 10, 0, 0, player=Player.BLUE)
    fighter, spare, other = tanks(game, 16, reds - 18, 2, player=Player.RED)
    at = {blue: 50.0 * KM, fighter: 51.0 * KM, spare: 60.0 * KM, other: 60.0 * KM}

    ordered = war.look(at, 0)
    assert group_of(game, fighter).tactic is Tactic.ATTACK
    if goes_on:
        # On from its own place, not from where the others fight.
        end = the_front(game).progress_of(end_of(game, ordered[other]))
        assert end == pytest.approx(55 * KM, abs=600)
    else:
        assert ordered[other] is None, "it stays where it is"
        assert group_of(game, other).tactic is Tactic.ADVANCE


def test_who_stands_idle_is_steered_then_gives_the_attack_up(
    war: War, caplog: pytest.LogCaptureFixture
) -> None:
    game = war.game
    blue, *_ = tanks(game, 6, 0, 0, player=Player.BLUE)
    red, *_ = tanks(game, 9, 0, 0, player=Player.RED)
    front = the_front(game)
    # Close together, with orders to where the other is, and nobody is hurt.
    enemy_at = point_at(front, 50 * KM)
    at = {red: enemy_at.point_from_heading(90, 1500), blue: enemy_at}

    with caplog.at_level(logging.INFO, "game.warcommander"):
        orders = war.looks(at, 0, 9)
        assert all(o == orders[0] for o in orders)
        beyond = end_of(game, war.look(at, 10)[red])
        assert km_apart(beyond, enemy_at) == pytest.approx(0.5, abs=0.01)
        assert km_apart(beyond, at[red]) == pytest.approx(2, abs=0.01)
        assert f"Army: {red} stands idle and is steered" in caplog.messages
        war.looks(at, 11, 19)
        assert group_of(game, red).target == blue
        war.look(at, 20)
    assert f"Army: {red} gives up on {blue}" in caplog.messages
    war.looks(at, 21, 25)
    assert group_of(game, red).target is None
    assert group_of(game, red).tactic is Tactic.ADVANCE


def test_who_fights_is_not_idle(war: War) -> None:
    game = war.game
    blue, *_ = tanks(game, 6, 0, 0, player=Player.BLUE)
    red, *_ = tanks(game, 9, 0, 0, player=Player.RED)
    at = {red: 51.5 * KM, blue: 50 * KM}
    first = war.look(at, 0)[red]
    for minute in range(1, 30):
        # Only the target is hurt.
        war.life[blue] = 10 - minute / 10
        assert war.look(at, minute)[red] == first


def test_a_step_that_stands_still_is_steered(war: War) -> None:
    game = war.game
    red, *_ = tanks(game, 9, 0, 0, player=Player.RED)
    blue, *_ = tanks(game, 5, 0, 0, player=Player.BLUE)
    at = {red: 60.0 * KM, blue: 40.0 * KM}
    first = war.look(at, 0)[red]
    assert war.looks(at, 1, 9)[-1] == first
    steered = war.look(at, 10)[red]
    assert steered != first
    assert km_apart(end_of(game, steered), end_of(game, first)) == pytest.approx(
        0.5, abs=0.01
    )


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_left_behind_the_line(war: War, player: Player) -> None:
    game = war.game
    weak, *_ = tanks(game, 3, 0, 0, player=player)
    strong = tanks(game, 10, 10, 10, player=player.opponent)
    at = lambda km: from_own_base(game, player, km)
    # The enemy has passed it: the line is 10 km behind it.
    places = {weak: at(50)} | dict.fromkeys(strong, at(30))

    for minute in range(20):
        war.look(places, minute)
        assert war.left_behind == []
    war.life[weak] = 9  # a hit: the time starts again
    for minute in range(20, 40):
        war.look(places, minute)
        assert war.left_behind == []
    war.look(places, 40)
    assert war.left_behind == [weak]


def test_a_spearhead_is_not_left_behind(war: War) -> None:
    game = war.game
    ahead, main, _ = tanks(game, 30, 10, 10, player=Player.RED)
    blues = tanks(game, 3, 3, 3, player=Player.BLUE)
    places = armies(game, [60] * 3, [20, 70, 70])
    assert blues
    for minute in range(45):
        war.look(places, minute)
        assert ahead not in war.left_behind
