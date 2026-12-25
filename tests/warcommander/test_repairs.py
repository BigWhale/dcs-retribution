"""What is repaired in a dynamic campaign, in what order, and when.

Played on the generated game of `test_decide`, for red unless said otherwise. Its map
has no power plants, command centres or communications towers, and which other targets
stand beside its factories and ammo depots is random: one of those is made what a test
needs (`spare_targets`).
"""

from __future__ import annotations

import logging
import pickle
from datetime import datetime, timedelta
from typing import cast

import pytest
from dcs.unit import Unit
from dcs.vehicles import AirDefence, Unarmed

from game.companionlink.eventlog import LogEntry, LogRef
from game.companionlink.livelosses import apply_entries
from game.companionlink.snapshot import LiveUnit
from game.game import Game
from game.sim import GameUpdateEvents
from game.theater import Player
from game.theater.theatergroundobject import TheaterGroundObject
from game.theater.theatergroup import SceneryUnit, TheaterUnit
from game.unitmap import TheaterUnitMapping
from game.warcommander.repairs import (
    Order,
    next_launcher_at,
    radars_whole,
    repair,
    sites_missing_launchers,
    waiting,
)
from tests.warcommander.sites import (
    HAWK,
    Layout,
    PATRIOT,
    SA_10,
    SA_11,
    SA_2,
    SA_3,
    SA_6,
    build_sites,
    lose,
)
from tests.warcommander.test_contacts import EAGLE, aircraft, snapshot
from tests.warcommander.test_decide import clock, game  # noqa: F401

BLUE, RED = Player.BLUE, Player.RED

#: Vehicles that are launcher and radar in one, without another radar.
SA_8: Layout = ([*[AirDefence.Osa_9A33_ln] * 3, Unarmed.UAZ_469],)

#: When something was ordered, in minutes, and the ids of its units.
Ordered = tuple[float, list[int]]


class War:
    """The rule at work: what it orders lives at once, as the event log would have it."""

    def __init__(self, game: Game) -> None:  # noqa: F811
        self.game = game
        self.sky: list[LiveUnit] = []
        #: Whether what is ordered comes back.
        self.launchers_come = True
        self.buildings_come = True
        self.minute = 0.0
        self.at(0)

    def at(self, minute: float, player: Player = RED) -> list[Order]:
        self.minute = minute
        now = clock(self.game, minute)
        orders = repair(self.game, player, now, snapshot(self.game, minute, *self.sky))
        for order in orders:
            assert all(not unit.alive for unit in order.units)
            if self.buildings_come if order.group is None else self.launchers_come:
                for unit in order.units:
                    unit.alive = True
        return orders

    def hit(self, *units: TheaterUnit) -> None:
        """Destroys them now."""
        for unit in units:
            unit.alive = False
        self.at(self.minute)

    def until(self, minute: int, player: Player = RED) -> list[Ordered]:
        """What is ordered up to then, looking every minute."""
        return [
            (now, ids(order))
            for now in range(int(self.minute) + 1, minute + 1)
            for order in self.at(now, player)
        ]


@pytest.fixture
def war(game: Game) -> War:  # noqa: F811
    return War(game)


def ids(order: Order) -> list[int]:
    return [unit.id for unit in order.units]


def targets(
    game: Game, category: str, player: Player = RED  # noqa: F811
) -> list[TheaterGroundObject]:
    return [
        tgo
        for cp in game.theater.control_points_for(player)
        for tgo in cp.connected_objectives
        if tgo.category == category
    ]


def spare_targets(game: Game) -> list[TheaterGroundObject]:  # noqa: F811
    """Red's whose kind is random, those without effect first."""
    kinds = ("ware", "farp", "derrick", "fuel")
    return [tgo for kind in kinds for tgo in targets(game, kind)]


def target(game: Game, category: str) -> TheaterGroundObject:  # noqa: F811
    """Red's first of the kind, or another made one."""
    found = targets(game, category) or spare_targets(game)
    found[0].category = category
    return found[0]


def buildings(tgo: TheaterGroundObject) -> list[TheaterUnit]:
    return list(tgo.units)


def launchers(site: TheaterGroundObject) -> list[TheaterUnit]:
    return [u for u in site.units if u.type is AirDefence.S_75M_Volhov]


def one_each(minutes: list[float], units: list[TheaterUnit]) -> list[Ordered]:
    return [(minute, [unit.id]) for minute, unit in zip(minutes, units, strict=True)]


def test_down_target_takes_its_full_time(war: War) -> None:
    factory = buildings(target(war.game, "factory"))
    war.hit(*factory)
    assert war.until(119) == []
    [order] = war.at(120)
    assert ids(order) == [factory[0].id] and order.group is None
    assert war.until(200) == one_each([135, 150, 165], factory[1:])


@pytest.mark.parametrize(
    "category, minutes",
    [
        ("power", 45),
        ("comms", 45),
        ("commandcenter", 45),
        ("ammo", 60),
        ("fuel", 90),
        ("oil", 90),
        ("derrick", 90),
        ("factory", 120),
    ],
)
def test_times_by_kind(war: War, category: str, minutes: int) -> None:
    down = buildings(target(war.game, category))
    war.hit(*down)
    assert war.until(minutes) == one_each([minutes], down[:1])


def test_two_crews_in_order(war: War) -> None:
    power, ammo = target(war.game, "power"), target(war.game, "ammo")
    damaged, factory = targets(war.game, "factory")[:2]
    war.hit(buildings(damaged)[0], *ammo.units, *factory.units, *power.units)
    assert waiting(war.game, RED) == [ammo, damaged]
    assert war.until(104) == one_each([45], buildings(power)[:1])
    assert waiting(war.game, RED) == [power, damaged]
    assert war.until(119) == one_each([105], buildings(ammo)[:1])
    assert sorted(ids(order) for order in war.at(120)) == sorted(
        [[buildings(factory)[0].id], [buildings(power)[1].id]]
    )


def test_first_hit_first(war: War) -> None:
    first, second, third, fourth = targets(war.game, "ammo")[:4]
    war.hit(buildings(first)[0], buildings(fourth)[0])
    assert war.until(1) == []
    war.hit(buildings(third)[0])
    assert war.until(2) == []
    war.hit(buildings(second)[0])
    assert waiting(war.game, RED) == [third, second]
    # What is down comes first, but a crew ends what it has begun.
    war.hit(*second.units)
    assert waiting(war.game, RED) == [second, third]
    assert war.until(15) == one_each(
        [15, 15], [buildings(first)[0], buildings(fourth)[0]]
    )
    assert waiting(war.game, RED) == []


def test_no_skynet_no_power(war: War) -> None:
    kinds = ["power", "comms", "commandcenter", "ware", "allycamp"]
    tgos = spare_targets(war.game)[: len(kinds)]
    for tgo, category in zip(tgos, kinds, strict=True):
        tgo.category = category
    war.game.settings.set_plugin_option("skynetiads", False)
    war.hit(*[unit for tgo in tgos for unit in tgo.units])
    assert waiting(war.game, RED) == []
    assert war.at(6000) == []

    war.game.settings.set_plugin_option("skynetiads", True)
    war.at(6000)
    war.at(12000)
    assert [tgo.category for tgo in tgos if tgo.dead_units] == ["ware", "allycamp"]


def test_hit_loses_progress(war: War) -> None:
    factory = buildings(target(war.game, "factory"))
    war.hit(factory[0])
    assert war.until(10) == []
    war.hit(factory[1])
    assert war.until(40) == one_each([25, 40], factory[:2])

    # The hit that takes it down makes it the full time.
    war.hit(factory[0])
    assert war.until(50) == []
    war.hit(*factory[1:])
    assert war.until(170) == one_each([170], factory[:1])


def test_captured_target_starts_again(war: War) -> None:
    kept, *factories = targets(war.game, "factory")
    base = kept.control_point
    lost = next(t for t in factories if t.control_point is not base)
    ammo = next(t for t in targets(war.game, "ammo") if t.control_point is base)
    war.at(0, BLUE)
    war.hit(*lost.units, *kept.units, *ammo.units)
    assert war.until(100) == []
    lost.control_point.capture(war.game, GameUpdateEvents(), BLUE)
    war.at(100, BLUE)
    war.at(100)
    assert war.until(160) == one_each(
        [120, 135, 150, 160], [*buildings(kept)[:3], buildings(ammo)[0]]
    )
    war.minute = 100
    assert war.until(220, BLUE) == one_each([220], buildings(lost)[:1])


def test_hours_away(war: War) -> None:
    hit = [
        *target(war.game, "power").units,
        *target(war.game, "ammo").units,
        *targets(war.game, "factory")[0].units,
        *buildings(targets(war.game, "factory")[1])[:2],
        *target(war.game, "fuel").units,
    ]
    war.hit(*hit)
    copy = cast(Game, pickle.loads(pickle.dumps(war.game)))
    stepped = War(copy)
    in_steps = [units for _, units in stepped.until(600)]
    assert [ids(order) for order in war.at(600)] == in_steps
    assert len(in_steps) == len(hit)


def test_asked_again(war: War) -> None:
    factory = buildings(target(war.game, "factory"))
    war.hit(factory[0], factory[1])
    war.buildings_come = False
    assert war.until(18) == one_each([15, 17], [factory[0], factory[0]])
    war.buildings_come = True
    assert war.until(60) == one_each([19, 30], factory[:2])


def test_launcher_asked_again(war: War) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    first, second, *_ = launchers(site)
    war.hit(first, second)
    war.launchers_come = False
    assert war.until(61) == [(60, [first.id])]
    # Not while the enemy is near.
    war.sky = [aircraft("E-1", EAGLE, site, 0, 10, 0)]
    assert war.until(70) == []
    war.sky = []
    war.launchers_come = True
    # That one took nothing of the next one's hour.
    assert war.until(120) == [(71, [first.id]), (120, [second.id])]

    war.hit(first)
    war.launchers_come = False
    assert war.until(180) == [(180, [first.id])]
    lose(site, AirDefence.SNR_75V)
    assert war.until(300) == []


def test_launcher_asked_for_just_before(war: War) -> None:
    """The group is spawned afresh, so with the one that is not confirmed yet."""
    [site] = build_sites(war.game, RED, SA_2)
    first, second, *_ = launchers(site)
    war.hit(first, second)
    war.launchers_come = False
    assert war.until(60) == [(60, [first.id])]
    assert [ids(order) for order in war.at(119)] == [[first.id]]
    assert [ids(order) for order in war.at(120)] == [[first.id, second.id]]


def test_launcher_told(war: War, caplog: pytest.LogCaptureFixture) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    first, second, *_ = launchers(site)
    war.hit(first, second)
    caplog.set_level(logging.INFO, logger="game.warcommander")
    ref = LogRef(first.unit_name, "", None, "ground")

    apply_entries(war.game, [LogEntry(1, "repaired", "b1", 1, unit=ref)])

    base = site.control_point.name
    line = f"Commander: red: launcher for {site.name} at {base}, 5 of 6"
    assert line in caplog.messages


def repaired_and_destroyed(game: Game, unit: TheaterUnit) -> None:  # noqa: F811
    """Both in one batch of the event log, as after Retribution was closed."""
    game.live.name_map.theater_objects[unit.unit_name] = TheaterUnitMapping(
        unit, cast(Unit, None)
    )
    ref = LogRef(unit.unit_name, "", None, "static" if unit.is_static else "ground")
    apply_entries(
        game,
        [
            LogEntry(1, "repaired", "b1", 1, unit=ref),
            LogEntry(2, "dead", "b1", 1, unit=ref),
        ],
    )
    assert not unit.alive


def test_building_destroyed_again_unseen(war: War) -> None:
    first, second, *_ = buildings(target(war.game, "factory"))
    war.hit(first, second)
    war.buildings_come = False
    assert war.until(16) == [(15, [first.id])]
    repaired_and_destroyed(war.game, first)
    assert war.at(16) == []
    war.buildings_come = True
    # The crew had begun on the second, and starts that again.
    assert war.until(46) == one_each([31, 46], [second, first])


def test_launcher_destroyed_again_unseen(war: War) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    launcher = launchers(site)[0]
    war.hit(launcher)
    war.launchers_come = False
    assert war.until(61) == [(60, [launcher.id])]
    repaired_and_destroyed(war.game, launcher)
    assert war.at(61) == []
    assert war.until(121) == [(121, [launcher.id])]


def test_map_building_with_the_id_of_a_launcher(war: War) -> None:
    """A map building has the id of its trigger zone, which another unit may have."""
    [site] = build_sites(war.game, RED, SA_2)
    launcher = launchers(site)[0]
    factory = target(war.game, "factory")
    group = factory.groups[0]
    old = group.units[0]
    building = SceneryUnit(launcher.id, "hall_01", old.type, old.position, factory)
    group.units[0] = building
    war.hit(building, launcher)

    came = [
        (minute, unit.unit_name)
        for minute in range(1, 121)
        for order in war.at(minute)
        for unit in order.units
    ]

    assert came == [(15, building.unit_name), (60, launcher.unit_name)]


def test_clock_set_back(war: War) -> None:
    factory = buildings(target(war.game, "factory"))
    [site] = build_sites(war.game, RED, SA_2)
    war.hit(factory[0], launchers(site)[0])
    assert war.until(14) == []
    assert war.at(5) == [] and war.at(13.9) == []
    assert war.at(14.9) == []
    [order] = war.at(15)
    assert ids(order) == [factory[0].id]
    assert war.at(5) == []
    assert war.until(60) == [(60, [launchers(site)[0].id])]


def test_launcher_time_after_the_clock_was_set_back(war: War) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    war.hit(launchers(site)[0])
    war.at(30)
    due = next_launcher_at(war.game, RED, site, clock(war.game, 10))
    assert due is not None and near(due, clock(war.game, 60))


def test_culled_targets_are_passed_over(war: War) -> None:
    """Those that the mission is written without."""
    game = war.game
    factory = target(game, "factory")
    [site] = build_sites(game, RED, SA_2)
    game.settings.perf_culling = True
    game.settings.perf_do_not_cull_threatening_iads = False
    game.settings.perf_culling_distance = 1
    game.compute_unculled_zones(GameUpdateEvents())
    assert all(map(game.iads_considerate_culling, (factory, site)))
    war.hit(*factory.units, launchers(site)[0])
    assert waiting(game, RED) == [] == sites_missing_launchers(game, RED)
    assert war.game.war.side(RED).repairs.crews == []
    assert war.at(600) == []

    game.settings.perf_culling = False
    assert waiting(game, RED) == [factory]
    assert sites_missing_launchers(game, RED) == [site]
    war.at(600)
    assert len(war.at(720)) == 2


def test_launcher_each_hour(war: War) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    dead = launchers(site)[2:5]
    assert next_launcher_at(war.game, RED, site, clock(war.game, 0)) is None
    war.hit(*dead)
    assert war.until(30) == []
    due = next_launcher_at(war.game, RED, site, clock(war.game, 30))
    assert due is not None and near(due, clock(war.game, 60))
    assert war.until(59) == []
    [order] = war.at(60)
    assert ids(order) == [dead[0].id] and order.group is site.groups[0]
    assert war.until(240) == one_each([120, 180], dead[1:])


def near(a: datetime, b: datetime) -> bool:
    return abs(a - b) < timedelta(seconds=1)


@pytest.mark.parametrize("left, minutes", [(0, 120), (0.5, 90)])
def test_ammo_slows_launchers(war: War, left: float, minutes: int) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    depots = targets(war.game, "ammo")
    war.buildings_come = False
    down = depots[int(len(depots) * left) :]
    war.hit(launchers(site)[0], *[unit for tgo in down for unit in tgo.units])
    due = next_launcher_at(war.game, RED, site, clock(war.game, 0))
    assert due is not None and near(due, clock(war.game, minutes))
    found = [units for m, units in war.until(minutes - 1)]
    assert [launchers(site)[0].id] not in found
    assert [launchers(site)[0].id] in [ids(order) for order in war.at(minutes)]


def test_depot_falls_on_the_way(war: War) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    war.hit(launchers(site)[0])
    assert war.until(30) == []
    war.buildings_come = False
    war.hit(*[unit for tgo in targets(war.game, "ammo") for unit in tgo.units])
    # Half was done, the other half takes twice as long.
    came = [m for m, units in war.until(91) if units == [launchers(site)[0].id]]
    assert came == [90]


def test_lost_radar_ends_repairs(war: War) -> None:
    layout: Layout = (*SA_2, [AirDefence.Osa_9A33_ln] * 2)
    search, track, whole = build_sites(war.game, RED, layout, SA_2, SA_2)
    lose(search, AirDefence.p_19_s_125_sr)
    lose(search, AirDefence.Osa_9A33_ln, 1)
    lose(track, AirDefence.SNR_75V)
    for site in (search, track, whole):
        lose(site, AirDefence.S_75M_Volhov, 2)
    war.at(0)
    assert [radars_whole(s) for s in (search, track, whole)] == [False, False, True]
    now = clock(war.game, 0)
    assert next_launcher_at(war.game, RED, search, now) is None
    assert [order.group for order in war.at(600)] == [whole.groups[0]]


def test_launchers_with_own_radar(war: War) -> None:
    left, wiped = build_sites(war.game, RED, SA_11, SA_8)
    buk = AirDefence.SA_11_Buk_LN_9A310M1
    lose(left, buk, 3)
    war.hit(*wiped.units)
    dead = [u for u in left.units if u.type is buk][:3]
    assert war.until(400) == one_each([60, 120, 180], dead)


def test_only_launchers_return(war: War) -> None:
    """Everything of these sites is dead but the radars, and for the site without any
    one launcher."""
    layouts = [SA_2, SA_3, SA_6, SA_10, SA_11, HAWK, PATRIOT, SA_8]
    sites = build_sites(war.game, RED, *layouts)
    for site in sites[:-1]:
        for unit in site.units:
            unit.alive = unit.is_search_radar or unit.is_track_radar
    lose(sites[-1], AirDefence.Osa_9A33_ln, 2)
    lose(sites[-1], Unarmed.UAZ_469)
    war.at(0)
    returned = {
        order.units[0].ground_object.id: {unit.type for unit in order.units}
        for order in war.at(6000)
    }
    assert [returned[site.id] for site in sites] == [
        {AirDefence.S_75M_Volhov},
        {AirDefence.x_5p73_s_125_ln},
        {AirDefence.Kub_2P25_ln},
        {AirDefence.S_300PS_5P85C_ln, AirDefence.S_300PS_5P85D_ln},
        {AirDefence.SA_11_Buk_LN_9A310M1},
        {AirDefence.Hawk_ln},
        {AirDefence.Patriot_ln},
        {AirDefence.Osa_9A33_ln},
    ]
    assert war.at(12000) == []


def test_enemy_near(war: War) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    dead = launchers(site)[:3]
    war.hit(*dead)
    war.sky = [aircraft("E-1", EAGLE, site, 0, 29, 0)]
    assert war.until(180) == []
    war.sky = []
    assert war.until(300) == one_each([181, 241], dead[:2])


def test_enemy_near_a_site_of_blue(war: War) -> None:
    [site] = build_sites(war.game, BLUE, SA_2)
    launcher = launchers(site)[0]
    launcher.alive = False
    war.at(0, BLUE)
    war.sky = [aircraft("E-1", EAGLE, site, 0, 29, 0, side=1)]
    assert war.until(60, BLUE) == []
    war.sky = [aircraft("E-1", EAGLE, site, 0, 29, 0, side=2)]
    assert war.until(61, BLUE) == [(61, [launcher.id])]


@pytest.mark.parametrize("case", ["far", "on the ground", "drone", "ours", "dead"])
def test_harmless_aircraft(war: War, case: str) -> None:
    [site] = build_sites(war.game, RED, SA_2)
    war.hit(launchers(site)[0])
    name = "JTAC Alpha-1" if case == "drone" else "E-1"
    unit = aircraft(
        name,
        EAGLE,
        site,
        0,
        31 if case == "far" else 10,
        0,
        side=1 if case == "ours" else 2,
    )
    if case == "on the ground":
        unit = LiveUnit(**{**vars(unit), "in_air": False})
    if case == "dead":
        war.game.live.dead.add(name)
    war.sky = [unit]
    assert war.until(60) == [(60, [launchers(site)[0].id])]


def test_launchers_after_hours_away(war: War) -> None:
    layout: Layout = (SA_2[0], [AirDefence.Osa_9A33_ln] * 2)
    one_group, two_groups = build_sites(war.game, RED, SA_2, layout)
    lose(one_group, AirDefence.S_75M_Volhov, 3)
    lose(two_groups, AirDefence.S_75M_Volhov, 1)
    lose(two_groups, AirDefence.Osa_9A33_ln, 1)
    war.at(0)
    orders = war.at(300)
    assert [(o.group, len(o.units)) for o in orders] == [
        (one_group.groups[0], 3),
        (two_groups.groups[0], 1),
        (two_groups.groups[1], 1),
    ]
