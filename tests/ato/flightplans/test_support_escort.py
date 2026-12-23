"""When the escort of an AWACS or a tanker meets it."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from game.ato.flight import Flight
from game.ato.flightplans.escort import EscortFlightPlan
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.flightspawn import generate_flight_table
from game.game import Game
from tests.conftest import new_game


@pytest.fixture(scope="module")
def game(saved_games: Path) -> Game:
    campaign = Path("resources/campaigns/WRL_PG_Wargames.yaml")
    return new_game(False, True, campaign)


@pytest.mark.parametrize("task", [FlightType.AEWC, FlightType.REFUELING])
@pytest.mark.parametrize("own_base", [True, False])
def test_escort_joins_when_its_charge_passes(
    game: Game, task: FlightType, own_base: bool
) -> None:
    wing = game.blue.air_wing
    support = next(s for s in wing.iter_squadrons() if s.capable_of(task))
    fighters = next(
        s
        for s in wing.iter_squadrons()
        if s.capable_of(FlightType.ESCORT) and s.untasked_aircraft >= 2
    )
    target = next(
        cp
        for cp in game.theater.control_points_for(game.blue.player)
        if (cp is support.location) == own_base
    )
    now = game.conditions.start_time
    package = Package(target, game.db.flights, auto_asap=True)
    charge = Flight(package, support, 1, task, StartType.COLD, None)
    escort = Flight(package, fighters, 2, FlightType.ESCORT, StartType.COLD, None)
    for flight in (charge, escort):
        package.add_flight(flight)
        flight.recreate_flight_plan()
    package.set_tot_asap(now)
    game.blue.ato.add_package(package)

    plan, its_plan = escort.flight_plan, charge.flight_plan
    assert isinstance(plan, EscortFlightPlan)
    join = plan.layout.join
    passes = its_plan.takeoff_time() + its_plan.travel_time_between_waypoints(
        its_plan.layout.departure, join
    )
    start = plan.startup_time()
    assert min(start, its_plan.startup_time()) >= now
    # The escort takes off to be there then, and does not wait at the point.
    there = plan.takeoff_time() + plan._travel_time_to_waypoint(join)
    assert abs(there - passes) < timedelta(minutes=1)

    table = generate_flight_table(game, escort, start, StartType.COLD).table
    points = {p.get("name"): p for p in table["route"]["points"].values()}
    eta = start + timedelta(seconds=points["JOIN"]["ETA"])
    assert abs(eta - passes) < timedelta(minutes=1)
    assert points["JOIN"]["ETA"] < points["ESCORT HOLD"]["ETA"] < points["SPLIT"]["ETA"]
