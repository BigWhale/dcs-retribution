"""What the planner may target, and why it refuses a package.

Played on a generated game of a campaign with one front line: blue's FOB Ras Al
Khaimah, supplied by sea, against red's Al Minhad AFB, supplied by road.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from game.ato.flighttype import FlightType
from game.ato.flightplans.planningerror import PlanningError
from game.commander.missionproposals import EscortType, ProposedFlight, ProposedMission
from game.commander.objectivefinder import ObjectiveFinder
from game.commander.packagefulfiller import PackageFulfiller, Refusal
from game.dcs.groundunittype import GroundUnitType
from game.game import Game
from game.profiling import MultiEventTracer
from game.squadrons import Squadron
from game.theater import ControlPoint, MissionTarget, Player
from game.transfers import TransferOrder
from tests.conftest import new_game, squadrons

STRIKE = ProposedFlight(FlightType.STRIKE, 2)
ESCORT = ProposedFlight(FlightType.ESCORT, 2, EscortType.AirToAir)


@pytest.fixture
def game(saved_games: Path) -> Game:
    return new_game(dynamic=False, squadrons_start_full=True)


def base(game: Game, name: str) -> ControlPoint:
    return next(cp for cp in game.theater.controlpoints if cp.name == name)


def tank(game: Game) -> GroundUnitType:
    return next(iter(game.red.faction.frontline_units))


def ammo_depot(game: Game) -> MissionTarget:
    return next(iter(base(game, "Al Minhad AFB").all_ammo_depots))


def supply_fob(game: Game, living: int) -> None:
    """Moves a depot of three buildings from Bandar Abbas to blue's FOB, `living`
    of them alive."""
    bandar, fob = base(game, "Bandar Abbas Intl"), base(game, "FOB Ras Al Khaimah")
    depot = next(iter(bandar.all_ammo_depots))
    bandar.connected_objectives.remove(depot)
    fob.connected_objectives.append(depot)
    depot.control_point = fob
    for unit in list(depot.units)[living:]:
        unit.alive = False
    assert fob.active_ammo_depots_count == living


def send(game: Game, origin: str, destination: str) -> None:
    """Sends two tanks from one base to another of the same side."""
    start = base(game, origin)
    start.base.commission_units({tank(game): 2})
    game.coalition_for(start.captured).transfers.new_transfer(
        TransferOrder(
            start,
            base(game, destination),
            {tank(game): 2},
            player=start.captured,
        ),
        game.conditions.start_time,
    )


def ground_all_but(game: Game, squadron: Squadron | None) -> dict[Squadron, int]:
    """Leaves only `squadron` with aircraft to plan; what each then has."""
    for s in squadrons(game):
        if s is not squadron:
            s.untasked_aircraft = 0
    return untasked(game)


def untasked(game: Game) -> dict[Squadron, int]:
    return {s: s.untasked_aircraft for s in squadrons(game)}


def strike_squadron(game: Game) -> Squadron:
    return next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.primary_task is FlightType.STRIKE
    )


def fulfiller(game: Game) -> PackageFulfiller:
    return PackageFulfiller(game.blue, game.theater, game.db.flights, game.settings)


def refusal(
    planner: PackageFulfiller, target: MissionTarget, *flights: ProposedFlight
) -> Refusal | None:
    """Why no package of the flights was planned; None if one was."""
    now = planner.coalition.game.conditions.start_time
    with MultiEventTracer() as tracer:
        mission = ProposedMission(target, list(flights))
        package = planner.plan_mission(mission, 1, now, tracer)
    assert (package is None) == (planner.refusal is not None)
    return planner.refusal


def test_enemy_convoy_is_a_target(game: Game) -> None:
    send(game, "FOB Al Maktoum", "Al Minhad AFB")
    send(game, "Bandar Abbas Intl", "FOB Ras Al Khaimah")
    [convoy] = game.red.transfers.convoys
    [ship] = game.blue.transfers.cargo_ships
    blue, red = ObjectiveFinder(game, Player.BLUE), ObjectiveFinder(game, Player.RED)

    assert list(blue.convoys()) == [convoy]
    assert list(red.convoys()) == []
    assert list(red.cargo_ships()) == [ship]
    assert list(blue.cargo_ships()) == []


@pytest.mark.parametrize("own_depots, worth_it", [(0, True), (1, True), (3, False)])
def test_ammo_depot_worth_it(game: Game, own_depots: int, worth_it: bool) -> None:
    """Red's three living depots let it deploy 51 units; blue's FOB supplies 15,
    and 12 more for each living depot of its own. Only the ammo depot check plans
    strikes on depots. Blue's squadrons are kept for strikes and plan past the air
    defences around the depot."""
    if own_depots:
        supply_fob(game, own_depots)
    game.settings.ownfor_autoplanner_aggressiveness = 100
    for squadron in game.blue.air_wing.iter_squadrons():
        squadron.auto_assignable_mission_types &= {
            FlightType.STRIKE,
            FlightType.ESCORT,
            FlightType.SEAD_ESCORT,
            FlightType.SEAD_SWEEP,
        }
    base(game, "Al Minhad AFB").base.commission_units({tank(game): 40})

    game.pass_turn(no_action=True)

    strikes = [
        package.target
        for package in game.blue.ato.packages
        if package.primary_task is FlightType.STRIKE
    ]
    assert strikes, "blue strikes other buildings either way"
    assert (ammo_depot(game) in strikes) == worth_it


def test_refusal(game: Game) -> None:
    planner = fulfiller(game)
    depot = ammo_depot(game)

    left = ground_all_but(game, strike_squadron(game))
    assert refusal(planner, depot, STRIKE, ESCORT) is Refusal.NO_ESCORT
    assert untasked(game) == left

    assert refusal(planner, depot, STRIKE) is None

    left = ground_all_but(game, None)
    assert refusal(planner, depot, STRIKE, ESCORT) is Refusal.NO_AIRCRAFT
    assert untasked(game) == left


def test_failed_flight_plan_releases_aircraft(game: Game) -> None:
    """An anti-ship attack has no flight plan against an airfield."""
    planner = fulfiller(game)
    before = untasked(game)

    with pytest.raises(PlanningError):
        refusal(
            planner,
            base(game, "Al Minhad AFB"),
            ProposedFlight(FlightType.ANTISHIP, 2),
        )

    assert planner.refusal is Refusal.PLAN_FAILED
    assert untasked(game) == before


def test_no_planes_from_a_destroyed_runway(saved_games: Path) -> None:
    game = new_game(dynamic=True, squadrons_start_full=True)
    airfield = base(game, "Al Minhad AFB")

    def helicopters_chosen(this_turn: bool) -> set[bool]:
        """Whether each squadron chosen at the airfield flies helicopters."""
        return {
            s.aircraft.helicopter
            for s in game.red.air_wing.best_squadrons_for(
                next(game.theater.conflicts()),
                FlightType.CAS,
                size=2,
                heli=False,
                this_turn=this_turn,
            )
            if s.location is airfield
        }

    assert helicopters_chosen(this_turn=True) == {True, False}

    game.live.cratered[airfield.name] = datetime.max

    assert helicopters_chosen(this_turn=True) == {True}
    # Aircraft bought for later turns still go there.
    assert helicopters_chosen(this_turn=False) == {True, False}
