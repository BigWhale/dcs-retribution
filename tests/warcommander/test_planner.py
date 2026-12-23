"""The package planner of the commanders: sizes, and what it leaves behind."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.game import Game
from game.theater import Player
from game.warcommander.limit import aircraft_committed
from game.warcommander.needs import Need, NeedKey, NeedKind, find_needs
from game.warcommander.planner import (
    PackagePlanner,
    Planned,
    Size,
    resized,
    take_apart,
)
from game.warcommander.warstate import Reason
from tests.conftest import plan_by_hand, squadrons
from tests.warcommander.test_decide import (
    SEAD_TASKS,
    clock,
    decide,
    game,  # noqa: F401
    let_wait,
    lone_dead,
    only,
    status,
    unblock_all,
)


def dead_need(game: Game) -> Need:
    """The attack on a SAM site, with aircraft for every flight of it."""
    unblock_all(game)
    _, key = lone_dead(game, *SEAD_TASKS, FlightType.ESCORT)
    return need_of(game, key)


def need_of(game: Game, key: NeedKey, reattack: bool = False) -> Need:
    needs = find_needs(game, Player.BLUE, clock(game, 0), reattack)
    [need] = [need for need in needs if need.key == key]
    return need


def plan(planner: PackagePlanner, need: Need, size: Size) -> Planned:
    proposals = resized(planner.proposals(need), size)
    return planner.plan(need, proposals, trim=lambda _package: None)


def test_sizes(game: Game) -> None:
    need = dead_need(game)
    planner = PackagePlanner(game, Player.BLUE, clock(game, 0))

    def flights(size: Size) -> Counter[tuple[FlightType, int]]:
        package = plan(planner, need, size).package
        assert package is not None
        planned = Counter((f.flight_type, f.count) for f in package.flights)
        take_apart(package)
        return planned

    normal = flights(Size.NORMAL)
    [main] = [flight for flight in normal if flight[0] is FlightType.DEAD]
    assert main[1] > 2 and len(normal) > 1
    escorts = normal - Counter([main])
    assert flights(Size.LIGHT) == escorts + Counter([(FlightType.DEAD, 2)])
    assert flights(Size.HEAVY) == normal + Counter([(FlightType.DEAD, 2)])


def test_light_cas_keeps_its_sead_sweep(game: Game) -> None:
    """Though the sweep is not proposed as an escort."""
    [cas, *_] = only(game, NeedKind.CAS)
    proposals = PackagePlanner(game, Player.BLUE, clock(game, 0)).proposals(cas.need)

    [normal], [light] = proposals, resized(proposals, Size.LIGHT)

    [sweep] = [f for f in normal if f.task is FlightType.SEAD_SWEEP]
    assert sweep in light
    assert [f.task for f in light] == [f.task for f in normal]
    assert light[0].num_aircraft == 2


def test_planning_leaves_nothing_behind(game: Game) -> None:
    need = dead_need(game)
    planner = PackagePlanner(game, Player.BLUE, clock(game, 0))

    def books() -> list[Any]:
        return [
            [
                (s.untasked_aircraft, {id(pilot) for pilot in s.available_pilots})
                for s in squadrons(game)
            ],
            set(game.db.flights.objects),
            list(game.blue.ato.packages),
        ]

    before = books()
    for size in Size:
        package = plan(planner, need, size).package
        assert package is not None
        assert books() != before, "its aircraft are claimed"
        take_apart(package)
        assert books() == before


def test_attack_that_is_over_can_be_ordered_again(game: Game) -> None:
    key = dead_need(game).key
    decide(game)
    package = status(game, key).package
    assert package is not None
    assert need_of(game, key, reattack=True).cover is package

    package.attack_over = True

    assert need_of(game, key, reattack=True).cover is None
    assert need_of(game, key).cover is package


def test_relief_is_not_committed_yet(game: Game) -> None:
    game.settings.commander_limit_blue = 200
    needs = [s.need for s in only(game, NeedKind.CAP)]
    squadron = next(s for s in squadrons(game) if s.coalition is game.blue)
    squadron.owned_aircraft = squadron.untasked_aircraft = 30

    def cap(need: Need, count: int) -> Package:
        return let_wait(game, need, squadron, count, FlightType.BARCAP)

    cap(needs[0], 1)
    cap(needs[1], 2).standby_since = clock(game, 0)
    cap(needs[2], 3).flights[0].launched = True
    by_hand = plan_by_hand(game, 4, squadron)
    pilot = next(by_hand.roster.iter_pilots())
    assert pilot is not None
    pilot.player = True
    relief = cap(needs[0], 4)
    relief.takes_over = True

    assert aircraft_committed(game, Player.BLUE) == 1 + 2 + 3 + (4 - 1)
    relief.takes_over = False
    assert aircraft_committed(game, Player.BLUE) == 1 + 2 + 3 + (4 - 1) + 4


def test_flights_that_cannot_be_proposed(game: Game) -> None:
    """With these settings Retribution's planner fails to pick a flight's size."""
    game.settings.fpa_2ship_weight = 0
    game.settings.fpa_3ship_weight = 0
    game.settings.fpa_4ship_weight = 0
    [cap, *_] = only(game, NeedKind.CAP)

    assert decide(game).added == []

    assert status(game, cap.need.key).reason is Reason.PLAN_FAILED
