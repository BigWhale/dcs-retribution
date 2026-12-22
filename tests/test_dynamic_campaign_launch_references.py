"""What a launched flight's table names in the running mission, after losses.

The generated mission leaves dead groups out, so its ids differ from those of
the mission Begin Campaign wrote, which is the one running. Each game is
generated headless as the new game wizard does; the snapshot has the names and
ids of the mission file `generate_starting_mission` wrote.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

from dcs import lua

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.flightspawn import (
    Generated,
    IdAllocator,
    generate_flight_table,
    prepare_spawn,
)
from game.companionlink.snapshot import LiveSnapshot, parse_snapshot
from game.game import Game
from game.sim.gameupdateevents import GameUpdateEvents
from game.theater import Carrier
from game.theater.theatergroundobject import SamGroundObject
from tests.conftest import generate_starting_mission, new_game, plan_by_hand

CAMPAIGNS = Path("resources/campaigns")


def running_mission(game: Game, folder: Path) -> LiveSnapshot:
    """The first snapshot of the game's starting mission."""
    generate_starting_mission(game, folder)
    # Read as DCS does: pydcs cannot load every task it writes (a carrier's).
    with zipfile.ZipFile(folder / "start.miz") as miz:
        mission = lua.loads(miz.read("mission").decode())["mission"]
    groups: list[dict[str, Any]] = []
    statics: list[dict[str, Any]] = []
    for coalition in mission["coalition"].values():
        for country in coalition["country"].values():
            for category in ("plane", "helicopter", "vehicle", "ship", "static"):
                for group in country.get(category, {"group": {}})["group"].values():
                    units = [
                        {"name": u["name"], "id": u["unitId"]}
                        for u in group["units"].values()
                    ]
                    if category == "static":
                        statics += units
                    else:
                        groups.append(
                            {
                                "name": group["name"],
                                "id": group["groupId"],
                                "units": units,
                            }
                        )
    return parse_snapshot(
        json.dumps(
            {
                "minute": 0,
                "boot": "b1",
                "session": 1,
                "modelTime": 0.0,
                "state": {"groups": groups, "statics": statics, "airbases": []},
            }
        )
    )


def sam_sites(game: Game) -> list[SamGroundObject]:
    """The enemy's living SAM sites."""
    return [
        tgo
        for cp in game.theater.controlpoints
        if cp.captured.is_red
        for tgo in cp.ground_objects
        if isinstance(tgo, SamGroundObject) and not tgo.is_dead
    ]


def destroy_three_sam_sites(game: Game) -> None:
    for site in sam_sites(game)[:3]:
        for unit in site.units:
            unit.kill(GameUpdateEvents())


def launch(
    game: Game, flight: Flight, snapshot: LiveSnapshot
) -> tuple[Generated, dict[str, Any]]:
    """The flight as generated, and its group as it is sent."""
    generated = generate_flight_table(game, flight, flight.flight_plan.startup_time())
    request = prepare_spawn(
        generated, snapshot=snapshot, ids=IdAllocator(), sent_names=set(), model_time=0
    )
    return generated, request.group


def attacked(group: dict[str, Any]) -> set[int]:
    return {
        task["params"]["groupId"]
        for point in group["route"]["points"].values()
        for task in point["task"]["params"]["tasks"].values()
        if task["id"] == "AttackGroup"
    }


def test_dead_flight_after_losses_attacks_its_own_target(
    saved_games: Path, tmp_path: Path
) -> None:
    game = new_game(
        dynamic=True,
        squadrons_start_full=True,
        campaign_file=CAMPAIGNS / "golan_heights_lite.yaml",
    )
    snapshot = running_mission(game, tmp_path)
    destroy_three_sam_sites(game)
    target = sam_sites(game)[0]
    squadron = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.capable_of(FlightType.DEAD) and s.untasked_aircraft >= 2
    )
    package = Package(target, game.db.flights, auto_asap=True)
    flight = Flight(package, squadron, 2, FlightType.DEAD, StartType.COLD, None)
    package.add_flight(flight)
    flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    game.blue.ato.add_package(package)

    generated, group = launch(game, flight, snapshot)

    site = {
        snapshot.group_ids[g.group_name]
        for g in target.groups
        if g.group_name in snapshot.group_ids
    }
    assert attacked(group) and attacked(group) <= site
    assert not attacked(generated.table) & site  # the losses moved the ids


def test_carrier_flight_lands_on_its_own_ship(
    saved_games: Path, tmp_path: Path
) -> None:
    game = new_game(
        dynamic=True,
        squadrons_start_full=True,
        campaign_file=CAMPAIGNS / "WRL_PG_Wargames.yaml",
    )
    snapshot = running_mission(game, tmp_path)
    destroy_three_sam_sites(game)
    squadron = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if isinstance(s.location, Carrier)
        and s.capable_of(FlightType.BARCAP)
        and s.untasked_aircraft >= 2
    )
    flight = plan_by_hand(game, 2, squadron=squadron)

    generated, group = launch(game, flight, snapshot)

    assert isinstance(squadron.location, Carrier)
    ship = squadron.location.find_main_tgo().groups[0].units[0]
    [landing] = [
        p for p in group["route"]["points"].values() if p.get("type") == "Land"
    ]
    assert landing["linkUnit"] == snapshot.unit_ids[ship.unit_name]
    assert landing["helipadId"] == landing["linkUnit"]
    [before] = [
        p
        for p in generated.table["route"]["points"].values()
        if p.get("type") == "Land"
    ]
    assert before["linkUnit"] != landing["linkUnit"]  # the losses moved the ids
