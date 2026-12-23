"""What a launched flight's table names in the running mission.

The generated mission leaves dead groups out, so its ids differ from those of
the mission Begin Campaign wrote, which is the one running. Each game is
generated headless as the new game wizard does; the snapshot has the names and
ids of the mission file `generate_starting_mission` wrote. A package's flights
are launched one by one by the launcher, each generated in a mission of its
own; what is checked are the groups the companion (`FakeCommands`) was sent.
Nor do the running mission's triggers know a launched flight: its orbits and
escorts end by Lua conditions of their own.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from dcs import lua

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.commands import SpawnInfo, SpawnsView
from game.companionlink.flightspawn import (
    Generated,
    IdAllocator,
    generate_flight_table,
    prepare_spawn,
    reserve_package,
)
from game.companionlink.linkstatus import LinkStatus
from game.companionlink.liverecord import MARKER_PREFIX
from game.companionlink.livestate import LiveStateContext
from game.companionlink.snapshot import LiveSnapshot, parse_snapshot
from game.game import Game
from game.sim.gameupdateevents import GameUpdateEvents
from game.theater import Carrier
from game.theater.theatergroundobject import SamGroundObject
from qt_ui import flightlauncher, liberation_install
from qt_ui.companionlinkcontroller import CompanionLinkController
from qt_ui.flightlauncher import FlightLauncher
from tests.conftest import (
    COMMAND_TOKEN,
    FakeCommands,
    generate_starting_mission,
    new_game,
    plan_by_hand,
    save_and_load,
    wait_until,
)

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
    game: Game, flight: Flight, snapshot: LiveSnapshot, model_time: float = 0
) -> tuple[Generated, dict[str, Any]]:
    """The flight as generated, and its group as it is sent."""
    generated = generate_flight_table(game, flight, flight.flight_plan.startup_time())
    ids = IdAllocator()
    reserve_package(
        flight.package,
        generated,
        mission=(snapshot.boot, snapshot.session),
        snapshot=snapshot,
        ids=ids,
        taken=set(snapshot.names),
    )
    request = prepare_spawn(
        generated,
        flight=flight,
        snapshot=snapshot,
        ids=ids,
        model_time=model_time,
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


class Launches:
    """The launcher on a running mission; each launch gives the group sent."""

    def __init__(self, app: QApplication, game: Game, commands: FakeCommands) -> None:
        self.app = app
        self.commands = commands
        self.link = CompanionLinkController()
        self.launcher = FlightLauncher(self.link)
        self.game = game

    def follow(self, snapshot: LiveSnapshot) -> LiveSnapshot:
        """Begin or Continue: a new mission of the campaign runs, `snapshot`
        its first."""
        self.game.live.written(self.game.live.name_map)
        marker = MARKER_PREFIX + self.game.live.new_marker()
        return self.show(replace(snapshot, names=snapshot.names | {marker}))

    def show(self, snapshot: LiveSnapshot) -> LiveSnapshot:
        """The running mission's newest snapshot."""
        snapshot = replace(snapshot, abs_time=self.game.conditions.start_time)
        self.game.live.decide(snapshot)
        assert self.game.live.following_own_mission
        LiveStateContext.set(snapshot)
        LiveStateContext.clock().update(snapshot, 0.0)
        LiveStateContext.clock().hold(0.0)
        self.launcher.set_game(self.game)
        self.link.status_changed.emit(LinkStatus.RECEIVING)
        return snapshot

    def restart(self, snapshot: LiveSnapshot, path: Path) -> None:
        """Saves, opens the save with a new launcher and picks the running
        mission up."""
        self.launcher.stop()
        self.game.live.mark_saved(0.0)
        self.game = save_and_load(self.game, path)
        self.launcher = FlightLauncher(self.link)
        view = SpawnsView(snapshot.boot, snapshot.session, 0.0, ())
        self.game.live.pick_up(snapshot, view)
        self.game.live.end_check(None)
        self.show(snapshot)

    def launch(self, flight: Flight, confirmed: bool = True) -> dict[str, Any]:
        """The group sent for the flight, once its launch ended."""
        self.commands.statuses = ["spawned" if confirmed else "waiting"]
        self.launcher.confirm_cap_s = 5.0 if confirmed else 0.1
        sent = len(self.commands.requests)
        self.launcher.launch_now(flight)

        def ended() -> bool:
            self.app.processEvents()
            return not self.launcher.is_busy(flight)

        wait_until(ended)
        assert flight.launched is confirmed
        [(request, _)] = self.commands.requests[sent:]
        group: dict[str, Any] = request["group"]
        return group

    def strikes(
        self, *tasks: FlightType, count: int = 1, aircraft: str = ""
    ) -> list[list[Flight]]:
        """`count` packages on one target, each with a flight of each task, in
        that order, of an aircraft with `aircraft` in its name."""
        target = sam_sites(self.game)[0]
        packages = []
        for _ in range(count):
            package = Package(target, self.game.db.flights, auto_asap=True)
            for task in tasks:
                squadron = next(
                    s
                    for s in self.game.blue.air_wing.iter_squadrons()
                    if s.capable_of(task)
                    and s.untasked_aircraft >= 2
                    and aircraft in str(s.aircraft)
                )
                package.add_flight(
                    Flight(package, squadron, 2, task, StartType.IN_FLIGHT, None)
                )
            for flight in package.flights:
                flight.recreate_flight_plan()
            package.set_tot_asap(self.game.conditions.start_time)
            self.game.blue.ato.add_package(package)
            packages.append(list(package.flights))
        return packages

    def saved_flight(self, flight: Flight) -> Flight:
        """The flight in the game opened last."""
        return self.game.db.flights.get(flight.id)


@pytest.fixture
def launches(saved_games: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Launches]:
    existing = QApplication.instance()
    app = existing if isinstance(existing, QApplication) else QApplication([])
    commands = FakeCommands()
    commands.start()
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    monkeypatch.setattr(
        liberation_install, "companion_command_address", lambda: commands.address
    )
    monkeypatch.setattr(
        liberation_install, "companion_command_token", lambda: COMMAND_TOKEN
    )
    game = new_game(
        dynamic=True,
        squadrons_start_full=True,
        campaign_file=CAMPAIGNS / "golan_heights_lite.yaml",
    )
    made = Launches(app, game, commands)
    yield made
    made.launcher.stop()
    made.link.stop()
    commands.close()
    LiveStateContext.set(None)


def controlled(group: dict[str, Any], task_id: str) -> list[dict[str, Any]]:
    """The parameters of the group's controlled tasks of one kind."""
    return [
        task["params"]
        for point in group["route"]["points"].values()
        for task in point["task"]["params"]["tasks"].values()
        if task["id"] == "ControlledTask" and task["params"]["task"]["id"] == task_id
    ]


def escorted(group: dict[str, Any]) -> int:
    """The id of the group the escort protects, one in all its tasks."""
    [group_id] = {
        escort["task"]["params"]["groupId"] for escort in controlled(group, "Escort")
    }
    assert isinstance(group_id, int)
    return group_id


@pytest.mark.parametrize("first", [FlightType.STRIKE, FlightType.ESCORT])
def test_escort_names_its_strike(
    launches: Launches, tmp_path: Path, first: FlightType
) -> None:
    """Whichever of the two is planned and launched first."""
    launches.follow(running_mission(launches.game, tmp_path))
    second = {
        FlightType.STRIKE: FlightType.ESCORT,
        FlightType.ESCORT: FlightType.STRIKE,
    }[first]
    [flights] = launches.strikes(first, second)

    sent = {f.flight_type: launches.launch(f) for f in flights}

    strike, escort = sent[FlightType.STRIKE], sent[FlightType.ESCORT]
    assert escorted(escort) == strike["groupId"] != escort["groupId"]


def test_escort_after_continue_finds_the_strike_by_name(
    launches: Launches, tmp_path: Path
) -> None:
    """A restored flight has the id DCS gave it, not the one it was sent."""
    first = running_mission(launches.game, tmp_path)
    launches.follow(first)
    [[strike, escort]] = launches.strikes(FlightType.STRIKE, FlightType.ESCORT)
    launches.launch(strike)
    name = strike.live_group_name
    assert name is not None
    launches.follow(
        replace(
            first,
            boot="b2",
            max_group_id=950,
            names=first.names | {name},
            group_ids={**first.group_ids, name: 900},
        )
    )

    group = launches.launch(escort)

    assert escorted(group) == 900
    assert group["groupId"] > 950


def test_reservation_of_another_mission_unused(
    launches: Launches, tmp_path: Path
) -> None:
    first = running_mission(launches.game, tmp_path)
    launches.follow(first)
    packages = launches.strikes(FlightType.STRIKE, FlightType.ESCORT, count=2)
    # The second package's names are not the generator's: the first has those.
    [in_b1, _] = [launches.launch(strike) for strike, _ in packages]
    strike, escort = packages[1]
    reserved = escort.reservation
    assert reserved is not None and reserved.mission == ("b1", 1)

    launches.follow(replace(first, boot="b2", max_group_id=90_000))
    group = launches.launch(escort)

    assert group["groupId"] > 90_000
    assert group["name"] != reserved.name
    assert in_b1["groupId"] < 90_000
    # The strike was launched and is not in this mission: the escort's stop
    # condition finds it gone.
    assert escorted(group) > 90_000 and escorted(group) != group["groupId"]
    task, _ = controlled(group, "Escort")
    assert f"'{strike.live_group_name}'" in task["stopCondition"]["condition"]


def test_reserved_ids_survive_a_restart(launches: Launches, tmp_path: Path) -> None:
    snapshot = launches.follow(running_mission(launches.game, tmp_path))
    [[strike, escort]] = launches.strikes(FlightType.STRIKE, FlightType.ESCORT)
    first = launches.launch(strike)

    launches.restart(snapshot, tmp_path / "between.retribution")
    # Planned after the save and launched before the escort.
    third = launches.launch(plan_by_hand(launches.game, 2))
    second = launches.launch(launches.saved_flight(escort))

    assert escorted(second) == first["groupId"]
    assert third["groupId"] > max(first["groupId"], second["groupId"])


def test_two_packages_on_one_target(launches: Launches, tmp_path: Path) -> None:
    """The generator gives both packages the same names."""
    snapshot = launches.follow(running_mission(launches.game, tmp_path))
    packages = launches.strikes(FlightType.STRIKE, FlightType.ESCORT, count=2)
    [first, second] = [launches.launch(strike) for strike, _ in packages]
    launches.restart(snapshot, tmp_path / "between.retribution")
    escorts = [launches.saved_flight(escort) for _, escort in packages]
    held = escorts[1].reservation
    assert held is not None
    launches.commands.spawns = [SpawnInfo(7, held.name, 2, "spawned", None, ())]

    [third, fourth] = [launches.launch(escort) for escort in escorts]

    names = {g["name"] for g in (first, second, third, fourth)}
    assert len(names) == 4 and held.name not in names
    assert escorted(third) == first["groupId"]
    assert escorted(fourth) == second["groupId"]


def test_launch_repeated_after_an_unconfirmed_one(
    launches: Launches, tmp_path: Path
) -> None:
    """The first group may be in the mission after all: the companion refuses
    its name, the mission its id."""
    launches.follow(running_mission(launches.game, tmp_path))
    [[strike, escort]] = launches.strikes(FlightType.STRIKE, FlightType.ESCORT)
    first = launches.launch(strike, confirmed=False)
    launches.commands.spawns = [SpawnInfo(1, first["name"], 2, "waiting", None, ())]

    again = launches.launch(strike)

    assert again["name"] != first["name"]
    assert again["groupId"] != first["groupId"]
    assert escorted(launches.launch(escort)) == again["groupId"]


def test_datalink_names_the_package_as_launched(
    launches: Launches, tmp_path: Path
) -> None:
    """The second package's strike flies under another name than generated;
    the generated one is the first package's."""
    snapshot = launches.follow(running_mission(launches.game, tmp_path))
    packages = launches.strikes(
        FlightType.SEAD, FlightType.ESCORT, count=2, aircraft="F-16"
    )
    live: dict[str, int] = {}
    leads = []
    for strike, _ in packages:
        units = launches.launch(strike)["units"].values()
        leads.append(50_000 + len(live))
        live |= {u["name"]: 50_000 + len(live) + n for n, u in enumerate(units)}
    launches.show(replace(snapshot, unit_ids={**snapshot.unit_ids, **live}))

    group = launches.launch(packages[1][1])

    lead, wingman = group["units"].values()
    linked = json.dumps(lead["datalinks"])
    ids = {int(i) for i in re.findall(r'"missionUnitId": (\d+)', linked)}
    assert ids == {lead["unitId"], wingman["unitId"], leads[1]}


def test_no_stop_condition_needs_a_trigger(saved_games: Path, tmp_path: Path) -> None:
    """One flight of each type that a turn's planning gives either side."""
    game = new_game(
        dynamic=True,
        squadrons_start_full=True,
        campaign_file=CAMPAIGNS / "golan_heights_lite.yaml",
    )
    for coalition in (game.blue, game.red):
        coalition.plan_missions(game.conditions.start_time)
    snapshot = running_mission(game, tmp_path)
    flights = {
        flight.flight_type: flight
        for coalition in (game.blue, game.red)
        for package in coalition.ato.packages
        for flight in package.flights
    }
    assert {FlightType.BARCAP, FlightType.ESCORT, FlightType.SEAD_ESCORT} <= {*flights}

    orbits = 0
    for flight in flights.values():
        _, group = launch(game, flight, snapshot, model_time=1000.5)
        assert "userFlag" not in json.dumps(group)
        for orbit in controlled(group, "Orbit"):
            stop = orbit["stopCondition"]
            assert stop == {
                "time": stop["time"],
                "condition": f"return timer.getTime() >= {stop['time']}",
            }
            orbits += 1
    assert orbits


def test_escorts_switch_to_the_split_point(launches: Launches, tmp_path: Path) -> None:
    """From the join point and from the hold point, whatever its name."""
    snapshot = running_mission(launches.game, tmp_path)
    [[strike, *escorts]] = launches.strikes(
        FlightType.STRIKE, FlightType.ESCORT, FlightType.SEAD_ESCORT
    )
    _, protected = launch(launches.game, strike, snapshot)
    split_flag = f"split-{strike.package.flag}"
    assert f'setUserFlag(\\"{split_flag}\\", true)' in json.dumps(protected)
    escorts[1].flight_plan.layout.initial.custom_name = "ANCHOR"

    for flight, hold_name in zip(escorts, ("ESCORT HOLD", "ANCHOR")):
        generated, group = launch(launches.game, flight, snapshot)

        points = group["route"]["points"]
        assert len(points) == len(generated.table["route"]["points"])
        named = {p["name"]: p for p in points.values()}
        escort, at_hold = controlled(group, "Escort")
        assert at_hold == escort
        assert escort["task"]["params"]["groupId"] == protected["groupId"]
        assert escort["stopCondition"] == {
            "condition": f"local g = Group.getByName('{protected['name']}') "
            f"local f = trigger.misc.getUserFlag('{split_flag}') "
            "return f == 1 or f == true or g == nil or g:getSize() == 0"
        }
        switches = []
        for name in ("JOIN", hold_name):
            tasks = list(named[name]["task"]["params"]["tasks"].values())
            assert [t["number"] for t in tasks] == list(range(1, len(tasks) + 1))
            [at] = [n for n, t in enumerate(tasks) if t["params"] == escort]
            action = tasks[at + 1]["params"]["action"]
            assert action["id"] == "SwitchWaypoint"
            switches.append(action["params"]["goToWaypointIndex"])
        [index] = {*switches}
        assert points[index]["name"] == "SPLIT"
        assert "SwitchWaypoint" not in json.dumps(group["tasks"])
        if flight.flight_type is FlightType.SEAD_ESCORT:
            [written] = [
                t["params"]["action"]["params"]["goToWaypointIndex"]
                for t in generated.table["tasks"].values()
                if t["params"].get("action", {}).get("id") == "SwitchWaypoint"
            ]
            assert index == written


def test_escort_of_an_awacs_has_one_escort_task(
    launches: Launches, tmp_path: Path
) -> None:
    """An AWACS attacks nothing, so its escort's task is never suspended."""
    game = launches.game
    snapshot = running_mission(game, tmp_path)
    awacs = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.capable_of(FlightType.AEWC) and s.untasked_aircraft
    )
    package = Package(awacs.location, game.db.flights, auto_asap=True)
    fighters = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.capable_of(FlightType.ESCORT) and s.untasked_aircraft >= 2
    )
    for squadron, count, task in (
        (awacs, 1, FlightType.AEWC),
        (fighters, 2, FlightType.ESCORT),
    ):
        flight = Flight(package, squadron, count, task, StartType.IN_FLIGHT, None)
        package.add_flight(flight)
        flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    game.blue.ato.add_package(package)

    _, group = launch(game, package.flights[1], snapshot)

    [hold] = [
        p for p in group["route"]["points"].values() if p["name"] == "ESCORT HOLD"
    ]
    assert not hold["task"]["params"]["tasks"]
    assert len(controlled(group, "Escort")) == 1


def test_escort_condition_quotes_the_name(launches: Launches, tmp_path: Path) -> None:
    snapshot = running_mission(launches.game, tmp_path)
    [[strike, escort]] = launches.strikes(FlightType.STRIKE, FlightType.ESCORT)
    strike.custom_name = "O'Neill\\1"

    _, group = launch(launches.game, escort, snapshot)

    assert strike.reservation is not None
    assert "O'Neill\\1" in strike.reservation.name
    task, _ = controlled(group, "Escort")
    condition = task["stopCondition"]["condition"]
    assert "Group.getByName('O\\'Neill\\\\1" in condition
    if luac := shutil.which("luac"):
        subprocess.run([luac, "-p", "-"], input=condition, text=True, check=True)


def test_escort_of_a_removed_flight_not_launched(
    launches: Launches, tmp_path: Path
) -> None:
    launches.follow(running_mission(launches.game, tmp_path))
    [[strike, *escorts]] = launches.strikes(
        FlightType.STRIKE, FlightType.ESCORT, FlightType.SEAD_ESCORT
    )
    strike.package.remove_flight(strike)
    launches.commands.statuses = ["spawned"]
    failed: list[str] = []
    launches.launcher.launch_failed.connect(lambda _, message: failed.append(message))

    for escort in escorts:
        launches.launcher.launch_now(escort)

        def ended() -> bool:
            launches.app.processEvents()
            return not launches.launcher.is_busy(escort)

        wait_until(ended)

    assert launches.commands.requests == []
    assert failed == [
        f"{escort} was not launched: the flight it escorts is gone"
        for escort in escorts
    ]


def test_package_flag_kept(launches: Launches, tmp_path: Path) -> None:
    [[first], [second]] = launches.strikes(FlightType.STRIKE, count=2)
    flags = [first.package.flag, second.package.flag]
    assert flags[0] != flags[1]

    launches.game = save_and_load(launches.game, tmp_path / "flags.retribution")

    assert [launches.saved_flight(f).package.flag for f in (first, second)] == flags
