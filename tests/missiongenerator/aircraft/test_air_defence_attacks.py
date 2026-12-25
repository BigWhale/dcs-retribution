"""The attack orders of DEAD and SEAD flights, in the group table the mission generator writes.

DCS never starts an attack on a radar that does not transmit when the flight has
anti-radar missiles aboard."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.loadouts import Loadout
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.flightspawn import generate_flight_table
from game.data.weapons import Weapon
from game.game import Game
from game.missiongenerator.aircraft.waypoints.seadingress import WAIT_DISTANCE
from game.sim import GameUpdateEvents
from game.theater.theatergroundobject import SamGroundObject
from tests.conftest import new_game

HARM = "{B06DD79A-F21E-4EB9-BD9D-AB3844618C93}"
MAVERICK = "LAU_117_AGM_65G"
ANTI_RADAR = 32768


@pytest.fixture(scope="module")
def game(saved_games: Path) -> Game:
    return new_game(False, True, Path("resources/campaigns/WRL_PG_Wargames.yaml"))


@pytest.fixture(scope="module")
def site(game: Game) -> SamGroundObject:
    """A site of the enemy's, one of its units dead."""
    found = next(
        tgo
        for cp in game.theater.control_points_for(game.red.player)
        for tgo in cp.ground_objects
        if isinstance(tgo, SamGroundObject) and len(list(tgo.units)) > 3
    )
    list(found.units)[-1].kill(GameUpdateEvents())
    return found


def orders(game: Game, site: SamGroundObject, *weapons: str) -> list[dict[str, Any]]:
    """The attack orders, each in its conditions, of a DEAD flight with these weapons."""
    tasks = at_ingress(game, site, FlightType.DEAD, *weapons)
    return [t["params"] for t in tasks if t["id"] == "ControlledTask"]


def at_ingress(
    game: Game, site: SamGroundObject, task: FlightType, *weapons: str
) -> list[dict[str, Any]]:
    """The tasks at the ingress point of two jets with these weapons."""
    package = Package(site, game.db.flights, auto_asap=True)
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
    pylons = {n: Weapon.with_clsid(w) for n, w in enumerate(weapons, 3)}
    for member in flight.iter_members():
        member.loadout = Loadout("test", pylons, date=None)
    now = flight.flight_plan.startup_time()
    table = generate_flight_table(game, flight, now, StartType.COLD).table
    [ingress] = [
        p for p in table["route"]["points"].values() if p.get("name") == "INGRESS"
    ]
    return list(ingress["task"]["params"]["tasks"].values())


def test_with_anti_radar_missiles_the_places_of_the_living_units_are_attacked(
    game: Game, site: SamGroundObject
) -> None:
    found = orders(game, site, HARM, MAVERICK)

    on_groups = [o for o in found if o["task"]["id"] == "AttackGroup"]
    assert on_groups
    for order in on_groups:  # for a radar that does transmit, and soon over
        assert order["task"]["params"]["weaponType"] == ANTI_RADAR
        assert order["stopCondition"]["duration"] == 30
    places = [o for o in found if o["task"]["id"] == "Bombing"]
    assert found == on_groups + places
    for order in places:
        assert not order["task"]["params"]["weaponType"] & ANTI_RADAR
    attacked = {(o["task"]["params"]["x"], o["task"]["params"]["y"]) for o in places}
    assert attacked == {(u.position.x, u.position.y) for u in site.units if u.alive}
    names = [o["condition"]["condition"] for o in places]
    first = next(u for u in site.units if u.alive and u.unit_type is not None)
    assert any(first.unit_name.replace("'", "\\'") in n for n in names)


def test_without_them_the_groups_are_attacked(
    game: Game, site: SamGroundObject
) -> None:
    found = orders(game, site, MAVERICK)

    assert found and {o["task"]["id"] for o in found} == {"AttackGroup"}


@pytest.mark.parametrize("weapons", [(HARM, MAVERICK), (MAVERICK,)])
def test_every_attack_ends(
    game: Game, site: SamGroundObject, weapons: tuple[str, ...]
) -> None:
    for order in orders(game, site, *weapons):
        assert (
            "duration" in order["stopCondition"]
            or "timer.getTime()" in order["stopCondition"]["condition"]
        )


def test_sead_with_anti_radar_missiles_waits_near_the_site(
    game: Game, site: SamGroundObject
) -> None:
    tasks = at_ingress(game, site, FlightType.SEAD, HARM)

    # It engages only with the orbit after the engagement.
    [engagement, waiting] = [t["params"] for t in tasks if t["id"] == "ControlledTask"]
    assert engagement["task"]["id"] == "EngageTargetsInZone"
    zone = engagement["task"]["params"]
    assert (zone["x"], zone["y"]) == (site.position.x, site.position.y)
    assert waiting["task"]["id"] == "Orbit"
    place = waiting["task"]["params"]["point"]
    away = math.dist((place["x"], place["y"]), (site.position.x, site.position.y))
    assert away <= WAIT_DISTANCE.meters + 1
    # Until the bombers turn for home, or its time is over.
    for task in (engagement, waiting):
        condition = task["stopCondition"]["condition"]
        assert "getUserFlag('split-" in condition and "timer.getTime()" in condition


def test_sead_without_them_attacks_the_groups(
    game: Game, site: SamGroundObject
) -> None:
    kinds = {t["id"] for t in at_ingress(game, site, FlightType.SEAD, MAVERICK)}

    assert "AttackGroup" in kinds and "ControlledTask" not in kinds
