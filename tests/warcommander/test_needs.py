"""What a side of a dynamic campaign needs, and what covers and blocks it.

Played on a generated game of Wargames (one front line, carriers, long-range
SAMs).
"""

from __future__ import annotations

import json
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from typing import Type

import pytest
from dcs.unittype import VehicleType
from dcs.vehicles import AirDefence, Unarmed

from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.commander.missionproposals import ProposedFlight
from game.companionlink.liverecord import LiveTick
from game.dcs.groundunittype import GroundUnitType
from game.game import Game
from game.sim import GameUpdateEvents
from game.squadrons import Squadron
from game.theater import Airfield, ControlPoint, NavalControlPoint, Player
from game.theater.theatergroundobject import (
    BuildingGroundObject,
    TheaterGroundObject,
)
from game.transfers import Convoy, TransferOrder
from game.unitmap import ConvoyUnit
from game.utils import meters, nautical_miles
from game.warcommander.needs import Need, NeedKey, NeedKind, find_needs, propose
from tests.conftest import new_game, plan_by_hand
from tests.warcommander.sites import (
    HAWK,
    PATRIOT,
    SA_2,
    SA_3,
    SA_6,
    SA_10,
    SA_11,
    Layout,
    build_sites,
    lose,
)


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


def test_a_site_without_its_search_radar(wargames: Game) -> None:
    [site] = build_sites(wargames, Player.RED, SA_2)
    dead_key = NeedKey(NeedKind.DEAD, str(site.id))
    strikes = [n for k, n in needs(wargames).items() if k.kind is NeedKind.STRIKE]
    far, near = strikes[:2]
    for strike, miles in ((far, 8), (near, 2)):
        assert isinstance(strike.target, TheaterGroundObject)
        away = nautical_miles(miles).meters
        strike.target.position = site.position.point_from_heading(0, away)

    assert site.max_threat_range() == meters(43000)
    found = needs(wargames)
    assert dead_key in found[far.key].blocked_by
    assert dead_key in found[near.key].blocked_by

    lose(site, AirDefence.p_19_s_125_sr)

    assert site.max_threat_range() == nautical_miles(5)
    assert site.max_threat_range(whole=True) == meters(43000)
    found = needs(wargames)
    assert dead_key not in found[far.key].blocked_by
    assert dead_key in found[near.key].blocked_by
    assert FlightType.SEAD in {f.task for f in propose(found[dead_key])}

    lose(site, AirDefence.SNR_75V)

    guns = AirDefence.ZSU_57_2.threat_range
    assert site.max_threat_range() == meters(guns) > meters(0)


def test_a_hawk_without_its_search_radar(wargames: Game) -> None:
    [site] = build_sites(wargames, Player.BLUE, HAWK)
    group = site.groups[0]
    dead_key = NeedKey(NeedKind.DEAD, str(site.id))

    def tasks() -> set[FlightType]:
        return {f.task for f in propose(needs(wargames, Player.RED)[dead_key])}

    assert group.max_threat_range() == meters(45000)
    assert FlightType.SEAD in tasks()

    lose(site, AirDefence.Hawk_sr)

    assert group.max_threat_range() == meters(0)
    assert FlightType.SEAD not in tasks()

    # A second kind of search radar.
    group.units[-1].type = AirDefence.Hawk_cwar
    assert group.max_threat_range() == meters(45000)


@pytest.mark.parametrize(
    "layout, radar, lost, reach",
    [
        (SA_3, AirDefence.p_19_s_125_sr, 1, 5 * 1852),
        (SA_10, AirDefence.S_300PS_40B6MD_sr_19J6, 2, 120000),
        (SA_11, AirDefence.SA_11_Buk_SR_9S18M1, 1, 50000),
        (PATRIOT, AirDefence.Patriot_str, 1, 100000),
        (SA_6, AirDefence.Kub_1S91_str, 1, 0),
    ],
)
def test_range_of_other_sites_without_a_radar(
    wargames: Game, layout: Layout, radar: Type[VehicleType], lost: int, reach: int
) -> None:
    [site] = build_sites(wargames, Player.RED, layout)
    lose(site, radar, lost)
    assert site.groups[0].max_threat_range() == meters(reach)


ONLY_GUNS: Layout = ([AirDefence.ZSU_57_2] * 3,)


@pytest.mark.parametrize(
    "layout, lost, count, crippled",
    [
        (SA_2, AirDefence.p_19_s_125_sr, 1, True),
        (SA_2, AirDefence.SNR_75V, 1, True),
        (SA_2, AirDefence.S_75M_Volhov, 6, True),
        (SA_2, AirDefence.S_75M_Volhov, 5, False),
        (SA_2, AirDefence.ZSU_57_2, 1, False),
        (HAWK, AirDefence.Hawk_sr, 1, True),
        (SA_10, AirDefence.S_300PS_40B6MD_sr_19J6, 2, False),
        (SA_11, AirDefence.SA_11_Buk_LN_9A310M1, 3, False),
        (SA_11, AirDefence.SA_11_Buk_LN_9A310M1, 4, True),
        (ONLY_GUNS, AirDefence.ZSU_57_2, 2, False),
    ],
)
def test_a_crippled_site_can_be_finished_off(
    wargames: Game,
    layout: Layout,
    lost: Type[VehicleType],
    count: int,
    crippled: bool,
) -> None:
    [site] = build_sites(wargames, Player.RED, layout)
    assert site not in targets(needs(wargames), NeedKind.FINISH)

    lose(site, lost, count)

    found = needs(wargames)
    assert site in targets(found, NeedKind.DEAD)
    assert (site in targets(found, NeedKind.FINISH)) == crippled

    kill(site)
    assert site not in targets(needs(wargames), NeedKind.FINISH)


def test_what_blocks_and_opens_a_crippled_site(wargames: Game) -> None:
    crippled, whole = build_sites(wargames, Player.RED, SA_2, SA_2)
    lose(crippled, AirDefence.p_19_s_125_sr)
    dead, finish, other = (
        NeedKey(NeedKind.DEAD, str(crippled.id)),
        NeedKey(NeedKind.FINISH, str(crippled.id)),
        NeedKey(NeedKind.DEAD, str(whole.id)),
    )
    found = needs(wargames)
    strike = next(n for k, n in found.items() if k.kind is NeedKind.STRIKE)
    assert isinstance(strike.target, TheaterGroundObject)
    away = nautical_miles(2).meters
    strike.target.position = crippled.position.point_from_heading(0, away)
    whole.position = crippled.position

    found = needs(wargames)

    assert strike.key in found[dead].opens
    assert found[finish].opens == found[dead].opens
    assert other in found[finish].blocked_by and dead not in found[finish].blocked_by
    assert finish not in found[other].opens


@pytest.mark.parametrize("trucks, attackers", [(0, 2), (3, 3), (20, 4)])
def test_attackers_by_the_living_units(
    wargames: Game, trucks: int, attackers: int
) -> None:
    layout: Layout = ([*SA_6[0], *[Unarmed.Ural_375] * trucks],)
    [site] = build_sites(wargames, Player.RED, layout)
    lose(site, AirDefence.Kub_1S91_str)

    flights = propose(needs(wargames)[NeedKey(NeedKind.FINISH, str(site.id))])

    assert [(f.task, f.num_aircraft) for f in flights] == [
        (FlightType.BAI, attackers),
        (FlightType.SEAD_ESCORT, 2),
        (FlightType.SEAD_SWEEP, 2),
        (FlightType.SEAD, 2),
        (FlightType.ESCORT, 2),
    ]


@pytest.mark.parametrize(
    "task, by_hand, crippled, covered",
    [
        (FlightType.DEAD, True, True, {NeedKind.DEAD, NeedKind.FINISH}),
        (FlightType.BAI, True, True, {NeedKind.DEAD, NeedKind.FINISH}),
        (FlightType.BAI, True, False, set()),
        # The site was repaired since.
        (FlightType.BAI, False, False, {NeedKind.DEAD}),
    ],
)
def test_one_attack_on_a_site_at_a_time(
    wargames: Game,
    task: FlightType,
    by_hand: bool,
    crippled: bool,
    covered: set[NeedKind],
) -> None:
    [site] = build_sites(wargames, Player.RED, SA_2)
    if crippled:
        lose(site, AirDefence.p_19_s_125_sr)
    squadron = next(
        s
        for s in wargames.blue.air_wing.iter_squadrons()
        if s.capable_of(task) and s.untasked_aircraft >= 2
    )
    package = Package(site, wargames.db.flights)
    package.add_flight(Flight(package, squadron, 2, task, StartType.COLD, None))
    if not by_hand:
        package.need = NeedKey(NeedKind.FINISH, str(site.id))
    wargames.blue.ato.add_package(package)

    found = needs(wargames)

    assert {key.kind for key, need in found.items() if need.cover} == covered


def test_a_repaired_radar_brings_the_range_back(wargames: Game) -> None:
    [site] = build_sites(wargames, Player.RED, SA_2)
    radar = site.groups[0].units[0]
    whole = site.threat_poly()

    radar.kill(GameUpdateEvents())
    weak = site.threat_poly()
    assert whole and weak and weak.area < whole.area

    radar.revive(GameUpdateEvents())
    back = site.threat_poly()
    assert site.max_threat_range() == meters(43000)
    assert back and back.area == whole.area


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

    wargames.live.cratered[cratered.name] = datetime.max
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
