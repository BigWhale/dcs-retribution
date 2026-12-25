"""Lost aircraft and pilots of a dynamic campaign come back while the mission runs.

Played on the generated game of `test_decide`: blue has two factories, both at Bandar
Abbas Intl, and squadrons of 16 there and at Kish Intl. Which squadrons a game gets is
random, so they are told apart by their bases.
"""

from __future__ import annotations

from datetime import datetime

from game.game import Game
from game.sim import GameUpdateEvents
from game.squadrons import Squadron
from game.theater import Player
from game.theater.theatergroundobject import TheaterGroundObject
from game.warcommander.supply import replace_lost, replacement_rate
from tests.warcommander.test_decide import clock, game  # noqa: F401

BLUE = Player.BLUE
BANDAR = "Bandar Abbas Intl"
KISH = "Kish Intl"


def squadron(game: Game, base: str) -> Squadron:
    """The first full squadron of 16 there."""
    return next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.location.name == base and s.owned_aircraft == 16
    )


def lose(squadron: Squadron, count: int) -> None:
    squadron.owned_aircraft -= count
    squadron.untasked_aircraft -= count


def supply(game: Game, minutes: float) -> list[str]:
    """The bases of the squadrons that get an aircraft then."""
    return [s.location.name for s in replace_lost(game, BLUE, clock(game, minutes))]


def factories(game: Game) -> list[TheaterGroundObject]:
    return [
        tgo
        for cp in game.theater.control_points_for(BLUE)
        for tgo in cp.connected_objectives
        if tgo.is_factory
    ]


def destroy(tgo: TheaterGroundObject) -> None:
    for unit in tgo.units:
        unit.alive = False


def test_largest_share_first(game: Game) -> None:
    first, second = squadron(game, BANDAR), squadron(game, KISH)
    lose(first, 2)
    lose(second, 3)
    assert supply(game, 0) == []
    assert supply(game, 7) == []
    assert supply(game, 8) == [KISH]
    # Level now, two missing each: the first in the air wing, then the other.
    assert supply(game, 30.5) == [BANDAR, KISH, BANDAR]
    assert supply(game, 38) == [KISH]
    assert (first.owned_aircraft, first.untasked_aircraft) == (16, 16)
    assert (second.owned_aircraft, second.replaced_aircraft) == (16, 3)


def test_nothing_is_stored_up(game: Game) -> None:
    fighters = squadron(game, BANDAR)
    supply(game, 0)
    supply(game, 60)
    lose(fighters, 1)
    assert supply(game, 61) == []
    assert supply(game, 67) == []
    assert supply(game, 68) == [BANDAR]
    # Hours without Retribution: all that is missing comes back, no more.
    lose(fighters, 4)
    assert supply(game, 300) == [BANDAR] * 4
    lose(fighters, 1)
    assert supply(game, 301) == []


def test_clock_set_back(game: Game) -> None:
    lose(squadron(game, BANDAR), 2)
    supply(game, 0)
    supply(game, 7)
    assert supply(game, 6) == []
    # The minute that comes again does not count again.
    assert supply(game, 6.9) == []
    assert supply(game, 7.4) == []
    assert supply(game, 7.6) == [BANDAR]


def test_lagging_mission(game: Game) -> None:
    """DCS at half speed: the clock runs ahead and each snapshot sets it back."""
    lose(squadron(game, BANDAR), 4)
    supply(game, 0)
    replaced = []
    for step in range(70):
        replaced += supply(game, step / 10)
        replaced += supply(game, step / 10 + 0.2)
    assert replaced == []


def test_factories_set_the_pace(game: Game) -> None:
    supply(game, 0)
    assert replacement_rate(game, BLUE) == 8
    one, other = factories(game)
    destroy(one)
    assert replacement_rate(game, BLUE) == 5
    destroy(other)
    assert replacement_rate(game, BLUE) == 2


def test_factories_lost_with_their_base(game: Game) -> None:
    supply(game, 0)
    [base] = {tgo.control_point for tgo in factories(game)}
    base.capture(game, GameUpdateEvents(), Player.RED)
    assert replacement_rate(game, BLUE) == 2


def test_side_without_factories(game: Game) -> None:
    for tgo in factories(game):
        destroy(tgo)
    supply(game, 0)
    assert replacement_rate(game, BLUE) == 8


def test_switched_off(game: Game) -> None:
    game.settings.replacement_rate_blue = 0
    lose(squadron(game, BANDAR), 2)
    supply(game, 0)
    assert supply(game, 600) == []


def test_closed_base_is_passed_over(game: Game) -> None:
    lose(squadron(game, KISH), 10)
    lose(squadron(game, BANDAR), 1)
    game.live.cratered[KISH] = datetime.max
    supply(game, 0)
    assert supply(game, 8) == [BANDAR]
    assert supply(game, 60) == []
    game.live.cratered.clear()
    assert supply(game, 61) == []
    assert supply(game, 68) == [KISH]


def test_every_aircraft_has_a_pilot(game: Game) -> None:
    fighters = squadron(game, BANDAR)
    for pilot in fighters.available_pilots[:3]:
        pilot.kill()
    fighters.return_all_pilots_and_aircraft()
    supply(game, 0)
    assert len(fighters.active_pilots) == 16
    assert fighters.untasked_crewed_aircraft == 16
