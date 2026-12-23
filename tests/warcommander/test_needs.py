"""What a side of a dynamic campaign needs, and what covers and blocks it.

Played on a generated game of Wargames (one front line, carriers, long-range
SAMs).
"""

from __future__ import annotations

import json
import zlib
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.commander.missionproposals import ProposedFlight
from game.companionlink.liverecord import LiveTick
from game.dcs.groundunittype import GroundUnitType
from game.game import Game
from game.squadrons import Squadron
from game.theater import Airfield, ControlPoint, NavalControlPoint, Player
from game.theater.theatergroundobject import (
    BuildingGroundObject,
    TheaterGroundObject,
)
from game.transfers import Convoy, TransferOrder
from game.unitmap import ConvoyUnit
from game.utils import meters
from game.warcommander.needs import Need, NeedKey, NeedKind, find_needs, propose
from tests.conftest import new_game, plan_by_hand


@pytest.fixture
def wargames(saved_games: Path) -> Game:
    """A running dynamic campaign, its first turn passed."""
    game = new_game(True, True, Path("resources/campaigns/WRL_PG_Wargames.yaml"))
    game.pass_turn(no_action=True)
    return game


def needs(
    game: Game, player: Player = Player.BLUE, now: datetime | None = None
) -> dict[NeedKey, Need]:
    found = find_needs(game, player, now or game.conditions.start_time)
    by_key = {need.key: need for need in found}
    assert len(by_key) == len(found), "a need appears once"
    return by_key


def targets(found: dict[NeedKey, Need], kind: NeedKind) -> list[object]:
    return [need.target for key, need in found.items() if key.kind is kind]


def ground_objects(game: Game, player: Player) -> list[TheaterGroundObject]:
    return [
        tgo
        for cp in game.theater.control_points_for(player)
        for tgo in cp.ground_objects
    ]


def kill(target: TheaterGroundObject) -> None:
    for unit in target.units:
        unit.alive = False


def test_needs_of_a_new_campaign(wargames: Game) -> None:
    buildings = [
        tgo
        for tgo in ground_objects(wargames, Player.RED)
        if isinstance(tgo, BuildingGroundObject) and not tgo.is_dead
    ]
    dead, living = [tgo for tgo in buildings if tgo.is_factory][:2]
    kill(dead)

    found = needs(wargames)

    assert [key for key in found if key.kind is NeedKind.AWACS] == [
        NeedKey(NeedKind.AWACS, "")
    ]
    caps = targets(found, NeedKind.CAP)
    ships = [
        cp for cp in wargames.theater.control_points_for(Player.BLUE) if cp.is_fleet
    ]
    assert len(ships) == 2, "a carrier and an LHA"
    assert all(ship in caps for ship in ships)
    assert targets(found, NeedKind.CAS) == list(wargames.theater.conflicts())
    strikes = targets(found, NeedKind.STRIKE)
    assert living in strikes
    assert dead not in strikes
    others = [tgo for tgo in buildings if tgo.category in {"village", "farp", "ware"}]
    assert others
    assert not any(tgo in strikes for tgo in others)

    for need in found.values():
        assert need.cover is None
        flights = propose(need)
        assert all(flight.num_aircraft > 0 for flight in flights)
        if need.key.kind is NeedKind.CAP:
            assert flights == [ProposedFlight(FlightType.BARCAP, 2)]


def test_needs_do_not_flicker(wargames: Game) -> None:
    wargames.settings.opfor_autoplanner_aggressiveness = 100
    first = needs(wargames, Player.RED).keys()
    assert any(key.kind is NeedKind.CAP for key in first)
    for _ in range(19):
        assert needs(wargames, Player.RED).keys() == first


def test_site_blocks_and_opens(wargames: Game) -> None:
    site = max(
        (tgo for tgo in ground_objects(wargames, Player.RED) if tgo.category == "aa"),
        key=lambda tgo: tgo.max_threat_range(),
    )
    reach = site.max_threat_range()
    dead_key = NeedKey(NeedKind.DEAD, str(site.id))

    found = needs(wargames)
    strikes = [need for key, need in found.items() if key.kind is NeedKind.STRIKE]
    under = [s for s in strikes if meters(site.distance_to(s.target)) < reach * 0.5]
    beyond = [s for s in strikes if meters(site.distance_to(s.target)) > reach]
    assert under and beyond
    opens = found[dead_key].opens
    assert found[dead_key].blocked_by == ()
    for strike in under:
        assert dead_key in strike.blocked_by
        assert strike.key in opens
    for strike in beyond:
        assert dead_key not in strike.blocked_by
        assert strike.key not in opens

    kill(site)

    found = needs(wargames)
    assert dead_key not in found
    for strike in under:
        assert dead_key not in found[strike.key].blocked_by


def test_hand_planned_package_covers(wargames: Game) -> None:
    package = plan_by_hand(wargames, 2, carrier_squadron(wargames)).package

    found = needs(wargames)

    covered = {key: need.cover for key, need in found.items() if need.cover}
    assert isinstance(package.target, ControlPoint)
    assert covered == {NeedKey(NeedKind.CAP, str(package.target.id)): package}


def test_awacs_and_carrier_covered(wargames: Game) -> None:
    """An AWACS needs one wherever it orbits, and an attack planned by hand on the
    carrier the map shows is one on its ships."""
    carrier = next(
        cp for cp in wargames.theater.control_points_for(Player.BLUE) if cp.is_carrier
    )
    assert isinstance(carrier, NavalControlPoint)
    ships = NeedKey(NeedKind.ANTISHIP, str(carrier.find_main_tgo().id))
    for player, target, task, key in [
        (Player.BLUE, carrier, FlightType.AEWC, NeedKey(NeedKind.AWACS, "")),
        (Player.RED, carrier, FlightType.ANTISHIP, ships),
    ]:
        coalition = wargames.coalition_for(player)
        squadron = next(
            s
            for s in coalition.air_wing.iter_squadrons()
            if s.capable_of(task) and s.untasked_aircraft
        )
        package = Package(target, wargames.db.flights)
        flight = Flight(package, squadron, 1, task, StartType.COLD, None)
        package.add_flight(flight)
        flight.recreate_flight_plan()
        package.set_tot_asap(wargames.conditions.start_time)
        assert needs(wargames, player)[key].cover is None

        coalition.ato.add_package(package)

        found = needs(wargames, player)
        assert {k: n.cover for k, n in found.items() if n.cover} == {key: package}


@pytest.mark.parametrize(
    "station_minutes, covered_at, open_at", [(60, 29, 31), (30, 14, 15)]
)
def test_cap_handover(
    wargames: Game, station_minutes: int, covered_at: int, open_at: int
) -> None:
    wargames.settings.desired_barcap_mission_duration = timedelta(
        minutes=station_minutes
    )
    package = plan_by_hand(wargames, 2, carrier_squadron(wargames)).package
    assert isinstance(package.target, ControlPoint)
    key = NeedKey(NeedKind.CAP, str(package.target.id))
    on_station = package.time_over_target

    def cap(minutes: int) -> Need:
        now = on_station + timedelta(minutes=minutes)
        return needs(wargames, now=now)[key]

    assert cap(covered_at).cover is package
    assert cap(covered_at).on_station_until is None
    end = on_station + timedelta(minutes=station_minutes)
    assert cap(open_at).cover is None
    assert cap(open_at).on_station_until == end
    assert cap(station_minutes + 1).cover is None
    assert cap(station_minutes + 1).on_station_until is None


def test_arrived_convoy_is_no_need(wargames: Game) -> None:
    convoy, tank = send_convoy(wargames)
    key = NeedKey(NeedKind.CONVOY, convoy.name)
    assert key in needs(wargames), "no snapshot yet: at its origin"

    name_map = wargames.live.name_map
    name_map.convoys = {n: ConvoyUnit(tank, convoy) for n in ("lost", "lead")}
    wargames.live.dead.add("lost")
    end = convoy.route_end

    def see_lead(km: float) -> None:
        see(wargames, {"lost": (end.x, end.y), "lead": (end.x + km * 1000, end.y)})

    see_lead(4)
    assert key in needs(wargames)
    see_lead(2)
    assert key not in needs(wargames)


def test_cratered_field_is_no_runway_need(wargames: Game) -> None:
    fields = targets(needs(wargames), NeedKind.RUNWAY)
    assert len(fields) >= 2
    cratered, damaged = fields[:2]
    assert isinstance(cratered, Airfield) and isinstance(damaged, Airfield)

    wargames.live.cratered.add(cratered.name)
    damaged.damage_runway()

    assert targets(needs(wargames), NeedKind.RUNWAY) == fields[2:]


def carrier_squadron(game: Game) -> Squadron:
    """A squadron of a blue ship with aircraft for a CAP."""
    return next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.location.is_carrier and s.untasked_aircraft >= 4
    )


def send_convoy(game: Game) -> tuple[Convoy, GroundUnitType]:
    """A convoy of red's to its base at the front, and what it carries."""
    front = next(game.theater.conflicts()).red_cp
    origin = next(
        cp for cp in front.convoy_routes if cp.captured is Player.RED and cp != front
    )
    tank = next(iter(game.red.faction.frontline_units))
    origin.base.commission_units({tank: 2})
    game.red.transfers.new_transfer(
        TransferOrder(origin, front, {tank: 2}, player=Player.RED),
        game.conditions.start_time,
    )
    [convoy] = game.red.transfers.convoys
    return convoy, tank


def see(game: Game, places: dict[str, tuple[float, float]]) -> None:
    """Makes a snapshot with a red ground unit at each place (map metres) the
    newest of the campaign's mission."""
    units = [
        {"name": name, "type": "T-55", "x": x, "y": y}
        for name, (x, y) in places.items()
    ]
    group = {"name": "Convoy", "cat": 2, "side": 1, "units": units}
    envelope = {
        "minute": 1,
        "boot": "b1",
        "session": 1,
        "modelTime": 60.0,
        "state": {"meta": {}, "groups": [group], "statics": [], "airbases": []},
    }
    game.live.tick = LiveTick(
        "b1",
        1,
        1,
        60.0,
        game.conditions.start_time,
        zlib.compress(json.dumps(envelope).encode()),
    )
