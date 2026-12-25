"""The battle groups on the map, in the game's data and in the event stream."""

from __future__ import annotations

import pytest
from dcs.mapping import LatLng, Point

from game.game import Game
from game.server.armygroups.models import ArmyGroupJs
from game.server.eventstream.models import GameUpdateEventsJs
from game.server.game.models import GameJs
from game.sim import GameUpdateEvents
from game.warcommander.army import Tactic
from game.warcommander.ways import point_at
from tests.warcommander.test_staff import (
    KM,
    armies,
    game,  # noqa: F401
    group_of,
    look,
    lose,
    the_front,
)


def test_groups_with_a_place_are_told(game: Game) -> None:  # noqa: F811
    def told() -> dict[str, ArmyGroupJs]:
        js = GameUpdateEventsJs.from_events(look(game, places), game)
        assert js.army_groups is not None
        assert js.army_groups == GameJs.from_game(game).army_groups
        return {g.name: g for g in js.army_groups}

    assert GameJs.from_game(game).army_groups == [], "none was seen yet"
    places = armies(game, [40, 40, 40], [50, 50, 50])
    del places["Fulda C"]
    group_of(game, "Fulda A").tactic = Tactic.ADVANCE
    game.war.army.forget([group_of(game, "Fulda A").units[0].name])

    groups = told()

    assert set(groups) == set(places)
    ours, theirs = groups["Fulda A"], groups["Bindersleben D"]
    assert (ours.blue, ours.tactic, ours.units) == (True, "ADVANCE", 9)
    assert (theirs.blue, theirs.tactic, theirs.units) == (False, "LINE", 10)
    at = Point.from_latlng(
        LatLng(ours.position.lat, ours.position.lng), game.theater.terrain
    )
    assert at.distance_to_point(point_at(the_front(game), 40 * KM)) == pytest.approx(
        0, abs=5
    )

    group_of(game, "Fulda B").arrived = False
    places["Fulda B"] = 10 * KM
    assert told()["Fulda B"].tactic == "on its way"

    # The last ones gone is news, too.
    lose(game, list(places))
    places.clear()
    assert told() == {}


def test_an_event_without_news_of_the_army(game: Game) -> None:  # noqa: F811
    js = GameUpdateEventsJs.from_events(GameUpdateEvents().begin_new_turn(), game)
    assert js.army_groups is None
