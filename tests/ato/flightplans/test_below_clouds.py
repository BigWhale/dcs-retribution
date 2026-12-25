"""Bombers fly below a closed cloud layer: from the JOIN on, in the group table that
the mission generator writes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from dcs.cloud_presets import CLOUD_PRESETS
from dcs.weather import Weather as PydcsWeather

from game.ato.flight import Flight
from game.ato.flightplans.formationattack import FormationAttackFlightPlan
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.flightspawn import generate_flight_table
from game.game import Game
from game.theater import Airfield, MissionTarget
from game.theater.theatergroundobject import (
    BuildingGroundObject,
    SamGroundObject,
    ShipGroundObject,
    VehicleGroupGroundObject,
)
from game.utils import feet, meters, nautical_miles
from game.weather.clouds import Clouds
from tests.conftest import new_game

OVERCAST = Clouds(
    base=1886,
    density=0,
    thickness=0,
    precipitation=PydcsWeather.Preceptions.None_,
    preset=CLOUD_PRESETS["RainyPreset2"].value,
)
BELOW_CLOUDS = 1886 - feet(500).meters

TARGETS = {
    FlightType.DEAD: SamGroundObject,
    FlightType.STRIKE: BuildingGroundObject,
    FlightType.BAI: VehicleGroupGroundObject,
    FlightType.ANTISHIP: ShipGroundObject,
    FlightType.OCA_RUNWAY: Airfield,
}


@pytest.fixture(scope="module")
def game(saved_games: Path) -> Game:
    campaign = Path("resources/campaigns/WRL_PG_Wargames.yaml")
    return new_game(False, True, campaign)


def target_for(game: Game, task: FlightType) -> MissionTarget:
    bases = list(game.theater.control_points_for(game.red.player))
    places: list[MissionTarget] = [*bases]
    for base in bases:
        places.extend(tgo for tgo in base.ground_objects if tgo.strike_targets)
    return next(t for t in places if isinstance(t, TARGETS[task]))


def planned(game: Game, target: MissionTarget, *tasks: FlightType) -> list[Flight]:
    """One package of blue jets against the target, a flight for each task."""
    package = Package(target, game.db.flights, auto_asap=True)
    for task in tasks:
        squadron = next(
            s
            for s in game.blue.air_wing.iter_squadrons()
            if s.capable_of(task)
            and not s.aircraft.helicopter
            and s.location.runway_is_operational()
            and s.untasked_aircraft >= 2
        )
        flight = Flight(package, squadron, 2, task, StartType.COLD, None)
        package.add_flight(flight)
        flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    game.blue.ato.add_package(package)
    return list(package.flights)


def route(game: Game, flight: Flight) -> dict[str, dict[str, Any]]:
    now = flight.flight_plan.startup_time()
    table = generate_flight_table(game, flight, now, StartType.COLD).table
    return {p["name"]: p for p in table["route"]["points"].values() if p.get("name")}


def attacks(point: dict[str, Any]) -> list[dict[str, Any]]:
    tasks = [
        t["params"]["task"] if t["id"] == "ControlledTask" else t
        for t in point["task"]["params"]["tasks"].values()
    ]
    return [
        t["params"]
        for t in tasks
        if t["id"] in ("AttackGroup", "Bombing", "BombingRunway", "CarpetBombing")
    ]


@pytest.mark.parametrize("task", TARGETS)
def test_bombers_are_below_the_overcast_from_the_join(
    game: Game, task: FlightType
) -> None:
    game.conditions.weather.clouds = OVERCAST
    [flight] = planned(game, target_for(game, task), task)
    points = route(game, flight)

    assert points["HOLD"]["alt"] > 4000
    for name in ("JOIN", "INGRESS"):
        assert points[name]["alt"] == pytest.approx(BELOW_CLOUDS, abs=1), name
        assert points[name]["alt_type"] == "BARO"
    tasks = attacks(points["INGRESS"])
    assert tasks
    assert [t["altitude"] for t in tasks] == pytest.approx(
        [BELOW_CLOUDS] * len(tasks), abs=1
    )


def test_bombers_stay_high_without_an_overcast(game: Game) -> None:
    game.conditions.weather.clouds = None
    [flight] = planned(game, target_for(game, FlightType.BAI), FlightType.BAI)
    points = route(game, flight)

    assert points["JOIN"]["alt"] > 4000 and points["INGRESS"]["alt"] > 4000
    assert [t["altitudeEnabled"] for t in attacks(points["INGRESS"])] == [False]


def test_a_join_at_the_ingress_leaves_room_to_descend(game: Game) -> None:
    """The join falls back to the ingress point where there is no room for it."""
    game.conditions.weather.clouds = OVERCAST
    [flight] = planned(game, target_for(game, FlightType.DEAD), FlightType.DEAD)
    waypoints = flight.package.waypoints
    assert waypoints is not None
    waypoints.join = waypoints.ingress
    flight.recreate_flight_plan()

    points = flight.flight_plan.waypoints
    names = [w.name for w in points]
    before = points[names.index("INGRESS") - 1]
    assert before.alt.meters == pytest.approx(BELOW_CLOUDS)
    distance = meters(before.position.distance_to_point(waypoints.ingress))
    assert distance >= nautical_miles(9.9)
    # The way back to that point is in the times: no dash from the join.
    plan = flight.flight_plan
    assert isinstance(plan, FormationAttackFlightPlan)
    flown = plan.ingress_time - plan.join_time
    needed = sum(
        (
            plan.travel_time_between_waypoints(a, b)
            for a, b in zip(points, points[1:])
            if names.index("JOIN") <= points.index(a) < names.index("INGRESS")
        ),
        timedelta(),
    )
    assert flown == needed


def test_sead_and_escort_keep_their_altitude(game: Game) -> None:
    game.conditions.weather.clouds = OVERCAST
    target = target_for(game, FlightType.DEAD)
    _, *others = planned(
        game, target, FlightType.DEAD, FlightType.SEAD, FlightType.ESCORT
    )
    for flight in others:
        for name in ("JOIN", "INGRESS"):
            [point] = [w for w in flight.flight_plan.waypoints if w.name == name]
            assert point.alt.meters > 4000, (flight.flight_type, name)
