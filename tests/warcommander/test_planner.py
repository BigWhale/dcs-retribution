"""The package planner of the commanders: sizes, and what it leaves behind."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest
from dcs.planes import AV8BNA
from dcs.vehicles import AirDefence

from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.game import Game
from game.sim import GameUpdateEvents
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
from tests.warcommander.sites import SA_2, build_sites, lose
from tests.warcommander.test_decide import (
    SEAD_TASKS,
    blue_squadron,
    clock,
    decide,
    disband_all,
    equip,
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


def finish_need(game: Game, *sead: FlightType) -> Need:
    """To finish off a blind SA-2 near a base of helicopters that fly BAI, as Harriers
    do; other jets fly these SEAD tasks, and fighters the escort."""
    unblock_all(game)
    disband_all(game)
    for squadron in squadrons(game):
        squadron.auto_assignable_mission_types = set()
    wing = list(game.blue.air_wing.iter_squadrons())
    helicopters = next(s for s in wing if s.aircraft.helicopter)
    harriers = next(s for s in wing if s.aircraft.dcs_unit_type is AV8BNA)
    equip(game, helicopters, 8, FlightType.BAI)
    equip(game, harriers, 8, FlightType.BAI)
    equip(game, blue_squadron(game, FlightType.STRIKE), 8, *sead)
    equip(game, blue_squadron(game, FlightType.BARCAP), 8, FlightType.ESCORT)
    [site] = build_sites(game, Player.RED, SA_2)
    lose(site, AirDefence.p_19_s_125_sr)
    near = helicopters.location.position.point_from_heading(0, 30000)
    site.position = near
    site.invalidate_threat_poly()
    game.compute_threat_zones(GameUpdateEvents())
    return need_of(game, NeedKey(NeedKind.FINISH, str(site.id)))


@pytest.mark.parametrize(
    "can_fly, goes",
    [
        (SEAD_TASKS, FlightType.SEAD_ESCORT),
        ([FlightType.SEAD_SWEEP, FlightType.SEAD], FlightType.SEAD_SWEEP),
        ([FlightType.SEAD], FlightType.SEAD),
    ],
)
def test_finish_takes_jets_and_one_sead_flight(
    game: Game, can_fly: list[FlightType], goes: FlightType
) -> None:
    need = finish_need(game, *can_fly)
    planner = PackagePlanner(game, Player.BLUE, clock(game, 0))

    package = plan(planner, need, Size.HEAVY).package

    assert package is not None
    assert not any(flight.is_helo for flight in package.flights)
    planned = Counter((f.flight_type, f.count) for f in package.flights)
    planned.pop((FlightType.ESCORT, 2), None)  # by the enemy's fields near it
    bai = FlightType.BAI
    assert planned == Counter([(bai, 3), (bai, 2), (goes, 2)])


def test_finish_without_jets_or_sead(game: Game) -> None:
    need = finish_need(game, *SEAD_TASKS)

    def why_not() -> str:
        planner = PackagePlanner(game, Player.BLUE, clock(game, 0))
        return planner.plan_within(need, planner.proposals(need), 200).why_not()

    equip(game, blue_squadron(game, FlightType.STRIKE), 0, *SEAD_TASKS)
    assert why_not() == "no SEAD Escort"
    equip(game, blue_squadron(game, FlightType.STRIKE), 0, FlightType.SEAD)
    assert why_not() == "no SEAD"
    for squadron in squadrons(game):
        if not squadron.aircraft.helicopter:
            equip(game, squadron, 0, *squadron.auto_assignable_mission_types)
    assert why_not() == "no aircraft"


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
