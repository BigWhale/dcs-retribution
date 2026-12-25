"""One pass of a commander: what it plans, in what order, and why not the rest.

Played on a generated game of Wargames (one front line, carriers, long-range
SAMs), blue's commander unless said otherwise.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import pytest
from dcs.vehicles import AirDefence

from game.ato.flight import Flight
from game.ato.flightplans import barcap, seadsweep
from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.game import Game
from game.settings import AutoAtoBehavior
from game.sim import GameUpdateEvents
from game.squadrons import Squadron
from game.theater import Player
from game.theater.theatergroundobject import IadsGroundObject, TheaterGroundObject
from game.warcommander.decide import PassResult, run_pass
from game.warcommander.limit import aircraft_up
from game.warcommander.needs import Need, NeedKey, NeedKind, find_needs
from game.warcommander.warstate import NeedStatus, Reason, SideWar
from tests.warcommander.sites import SA_2, build_sites, lose
from tests.conftest import new_game, plan_by_hand, save_and_load, squadrons

OFFENCE = set(NeedKind) - {NeedKind.AWACS, NeedKind.CAP, NeedKind.CAS}


@pytest.fixture
def game(saved_games: Path) -> Game:
    game = new_game(True, True, Path("resources/campaigns/WRL_PG_Wargames.yaml"))
    game.pass_turn(no_action=True)
    return game


class PlainAto:
    """The side's ATO without its models. Packages `in_dialog` are not
    cancelled or changed."""

    def __init__(self, game: Game, player: Player) -> None:
        self.ato = game.coalition_for(player).ato
        self.in_dialog: Collection[Package] = ()

    def add(self, package: Package) -> None:
        self.ato.add_package(package)

    def may_change(self, package: Package) -> bool:
        return package not in self.in_dialog

    def cancel(self, package: Package) -> bool:
        if package in self.in_dialog:
            return False
        self.ato.remove_package(package)
        return True


def decide(
    game: Game,
    minutes: float = 0,
    player: Player = Player.BLUE,
    in_dialog: Collection[Package] = (),
    launching: Collection[Flight] = (),
) -> PassResult:
    """A pass, `minutes` after the campaign's start. No aircraft or pilot is
    lost or held by anything but the ATO's flights, whatever it decided."""
    ato = PlainAto(game, player)
    ato.in_dialog = in_dialog
    result = run_pass(game, player, clock(game, minutes), ato, launching)
    assert_books_hold(game)
    return result


def assert_books_hold(game: Game) -> None:
    """The flights in the ATOs hold all the aircraft and pilots that are not free."""
    held: dict[Squadron, int] = {s: 0 for s in squadrons(game)}
    flights = {f for c in game.coalitions for p in c.ato.packages for f in p.flights}
    for flight in flights:
        held[flight.squadron] += flight.count
        if flight.launched:
            names = game.live.name_map.flight_units(flight)
            held[flight.squadron] -= len(game.live.dead.intersection(names))
    for squadron, count in held.items():
        assert squadron.untasked_aircraft == squadron.owned_aircraft - count
        assert len(squadron.available_pilots) == len(squadron.active_pilots) - count
    assert set(game.db.flights.objects.values()) == flights


def clock(game: Game, minutes: float) -> datetime:
    return game.conditions.start_time + timedelta(minutes=minutes)


def side(game: Game) -> SideWar:
    return game.war.side(Player.BLUE)


def status(game: Game, key: NeedKey) -> NeedStatus:
    [found] = [s for s in side(game).statuses if s.need.key == key]
    return found


def only(game: Game, *kinds: NeedKind) -> list[NeedStatus]:
    """Forbids every other kind. The needs of the kinds, in order, after a pass
    in which nothing is allowed."""
    side(game).forbidden_kinds = set(NeedKind)
    decide(game)
    side(game).forbidden_kinds = set(NeedKind) - set(kinds)
    return [s for s in side(game).statuses if s.need.key.kind in kinds]


def equip(game: Game, squadron: Squadron, aircraft: int, *tasks: FlightType) -> None:
    """Gives the squadron so many aircraft and only these tasks."""
    squadron.owned_aircraft = squadron.untasked_aircraft = aircraft
    squadron.auto_assignable_mission_types = set(tasks)


def disband_all(game: Game) -> None:
    for squadron in squadrons(game):
        equip(game, squadron, 0, *squadron.auto_assignable_mission_types)


def unblock_all(game: Game) -> None:
    """Blue's planner fears no air defence any more."""
    game.settings.ownfor_autoplanner_aggressiveness = 100


def blue_squadron(game: Game, task: FlightType) -> Squadron:
    return next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.primary_task is task and not s.aircraft.helicopter
    )


def test_pass_plans_in_order(game: Game) -> None:
    game.settings.commander_limit_blue = 60
    for squadron in squadrons(game):
        squadron.available_pilots[-1].player = True  # the next to be chosen
    # An AWACS to buy, had it been asked for.
    for squadron in game.blue.air_wing.iter_squadrons():
        if squadron.primary_task is FlightType.AEWC:
            equip(game, squadron, 0, FlightType.AEWC)
    budget = game.blue.budget
    requests = list(game.blue.procurement_requests)

    result = decide(game)

    statuses = side(game).statuses
    assert statuses[0].need.key.kind is NeedKind.AWACS
    assert statuses[0].reason is Reason.NO_AIRCRAFT
    planned = [i for i, s in enumerate(statuses) if s.package]
    left_open = [i for i, s in enumerate(statuses) if not s.package and not s.reason]
    assert [statuses[i].package for i in planned] == result.added
    assert 0 < len(result.added) <= 4
    assert all(i < min(left_open, default=len(statuses)) for i in planned)
    kinds = [s.need.key.kind for s in statuses]
    assert max(i for i, k in enumerate(kinds) if k is NeedKind.CAP) < min(
        i for i, k in enumerate(kinds) if k in OFFENCE
    )
    assert {kinds[i] for i in planned} >= {NeedKind.CAP}
    for package in result.added:
        assert not package.has_players
        assert game.war.side(Player.BLUE).packages[package.need] is package  # type: ignore[index]
        starts = [f.flight_plan.startup_time() for f in package.flights]
        assert min(starts) >= clock(game, 0), "a start in the past is overdue"
    assert game.blue.budget == budget
    assert list(game.blue.procurement_requests) == requests
    assert game.settings.auto_ato_behavior is AutoAtoBehavior.Default


def test_dead_order(game: Game) -> None:
    """The sites that block most come before the other targets, those that block
    nothing after them."""
    dead = only(game, NeedKind.DEAD)
    opens = [len(s.need.opens) for s in dead]
    assert opens == sorted(opens, reverse=True) and opens[0] > 0 == opens[-1]
    order = side(game).statuses
    strike = next(i for i, s in enumerate(order) if s.need.key.kind is NeedKind.STRIKE)
    assert {bool(s.need.opens) for s in order[:strike] if s in dead} == {True}
    assert {bool(s.need.opens) for s in order[strike:] if s in dead} == {False}


def forbidden(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    [first, *_] = only(game, NeedKind.CAP)
    side(game).forbidden_targets.add(first.need.key.target)
    return first.need.key


def forbidden_kind(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    only(game, NeedKind.CAP)
    return NeedKey(NeedKind.AWACS, "")


def cooling_down(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    [first, *_] = only(game, NeedKind.CAP)
    side(game).cooldowns[first.need.key] = clock(game, 1)
    return first.need.key


def blocked(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    return next(s.need.key for s in only(game, NeedKind.STRIKE) if s.need.blocked_by)


def queue_full(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD)
    assert len(decide(game).added) == 4
    return side(game).statuses[-1].need.key  # after those that were tried


def share_used_up(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    """Half of 7 is one CAP of 2 aircraft, not two."""
    game.settings.commander_limit_blue = 7
    return only(game, NeedKind.CAP)[1].need.key


def too_big(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    game.settings.commander_limit_blue = 1
    return only(game, NeedKind.CAP)[0].need.key


def no_aircraft(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    disband_all(game)
    return only(game, NeedKind.CAP)[0].need.key


def no_escort(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    """Radar SAMs left alone, and nothing but strikers to go there."""
    disband_all(game)
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 12, FlightType.DEAD)
    return only(game, NeedKind.DEAD)[0].need.key


def breaks(error: Exception) -> Callable[[Game, pytest.MonkeyPatch], NeedKey]:
    def no_plan(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
        def fail(*_args: Any) -> None:
            raise error

        first = only(game, NeedKind.CAP)[0].need.key
        monkeypatch.setattr(barcap.Builder, "layout", fail)
        return first

    return no_plan


def no_plan_for_recruits(game: Game, monkeypatch: pytest.MonkeyPatch) -> NeedKey:
    """Squadrons without pilots recruit those of the flight that fails."""
    game.settings.enable_squadron_pilot_limits = False
    for squadron in squadrons(game):
        squadron.current_roster.clear()
        squadron.available_pilots.clear()
    return breaks(PlanningError("no route"))(game, monkeypatch)


@pytest.mark.parametrize(
    "set_up, reason, waits",
    [
        (forbidden, Reason.FORBIDDEN, False),
        (forbidden_kind, Reason.FORBIDDEN, False),
        (cooling_down, Reason.COOLDOWN, True),
        (blocked, Reason.BLOCKED, False),
        (queue_full, Reason.QUEUE, False),
        (share_used_up, Reason.SHARE, False),
        (too_big, Reason.TOO_BIG, False),
        (no_aircraft, Reason.NO_AIRCRAFT, True),
        (no_escort, Reason.NO_ESCORT, True),
        (breaks(PlanningError("no route")), Reason.PLAN_FAILED, True),
        (breaks(ZeroDivisionError()), Reason.PLAN_FAILED, True),
        (no_plan_for_recruits, Reason.PLAN_FAILED, True),
    ],
)
def test_every_reason(
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
    set_up: Callable[[Game, pytest.MonkeyPatch], NeedKey],
    reason: Reason,
    waits: bool,
) -> None:
    key = set_up(game, monkeypatch)

    result = decide(game)

    assert status(game, key).reason is reason
    assert status(game, key).package is None
    assert key not in [package.need for package in result.added]
    assert (key in side(game).cooldowns) == waits
    assert game.settings.auto_ato_behavior is AutoAtoBehavior.Default


SEAD_TASKS = [FlightType.SEAD_ESCORT, FlightType.SEAD_SWEEP, FlightType.SEAD]


def lone_dead(game: Game, *tasks: FlightType) -> tuple[Squadron, NeedKey]:
    """Blue's only aircraft: a squadron for the attack on a SAM site, and for these
    tasks. That site is all it may attack."""
    disband_all(game)
    striker = blue_squadron(game, FlightType.STRIKE)
    equip(game, striker, 30, FlightType.DEAD, *tasks)
    game.settings.commander_limit_blue = 200
    dead = next(
        s.need
        for s in only(game, NeedKind.DEAD)
        if isinstance(s.need.target, IadsGroundObject)
        and s.need.target.has_live_radar_sam
    )
    side(game).forbidden_targets = {
        s.need.key.target for s in side(game).statuses if s.need.key != dead.key
    }
    return striker, dead.key


@pytest.mark.parametrize(
    "missing, said",
    [
        (SEAD_TASKS, "SEAD Escort"),
        ([FlightType.ESCORT], "fighter escort"),
        ([FlightType.SEAD_ESCORT, FlightType.ESCORT], "fighter escort"),
        ([*SEAD_TASKS, FlightType.ESCORT], "SEAD Escort and fighter escort"),
    ],
)
def test_missing_escorts_are_named(
    game: Game,
    caplog: pytest.LogCaptureFixture,
    missing: list[FlightType],
    said: str,
) -> None:
    """The others there are."""
    tasks = {*SEAD_TASKS, FlightType.ESCORT} - set(missing)
    _, key = lone_dead(game, *tasks)
    caplog.clear()

    with caplog.at_level(logging.INFO, "game.warcommander"):
        decide(game)

    assert status(game, key).reason is Reason.NO_ESCORT
    names = {FlightType.SEAD_ESCORT: "SEAD Escort", FlightType.ESCORT: "fighter escort"}
    assert " and ".join(names[t] for t in status(game, key).missing) == said
    [line] = [r.message for r in caplog.records if " pass" in r.message]
    assert f"1 NO_ESCORT ({said})" in line


def test_one_sead_flight_is_enough(game: Game) -> None:
    """The others come with the aircraft that are left."""
    striker, key = lone_dead(game, *SEAD_TASKS, FlightType.ESCORT)
    [full] = decide(game).added
    needed = sum(f.count for f in full.flights)
    assert {f.flight_type for f in full.flights} > set(SEAD_TASKS)

    def sead(aircraft: int) -> set[FlightType]:
        """The SEAD flights of the package that so many aircraft fly."""
        for planned in list(game.blue.ato.packages):
            forget(game, planned)
        side(game).cooldowns.clear()
        equip(game, striker, aircraft, *striker.auto_assignable_mission_types)
        decide(game)
        package = status(game, key).package
        if package is None:
            assert status(game, key).missing == (FlightType.ESCORT,)
            return set()
        tasks = [f.flight_type for f in package.flights]
        assert FlightType.ESCORT in tasks
        return set(tasks) & set(SEAD_TASKS)

    assert sead(needed) == set(SEAD_TASKS)
    assert sead(needed - 1) == {FlightType.SEAD_ESCORT, FlightType.SEAD_SWEEP}
    assert sead(needed - 4) == {FlightType.SEAD_ESCORT}
    assert sead(needed - 5) == set()


def nobody(game: Game) -> None:
    for squadron in game.blue.air_wing.iter_squadrons():
        squadron.auto_assignable_mission_types.discard(FlightType.SEAD_ESCORT)


def none_free(game: Game) -> None:
    """The squadrons that fly SEAD escorts have no aircraft."""
    assert game.blue.air_wing.can_auto_plan(FlightType.SEAD_ESCORT)


def helicopters(game: Game) -> None:
    """They do not escort planes."""
    squadron = next(
        s for s in game.blue.air_wing.iter_squadrons() if s.aircraft.helicopter
    )
    equip(game, squadron, 8, FlightType.SEAD_ESCORT)


@pytest.mark.parametrize("sead_escorts", [nobody, none_free, helicopters])
@pytest.mark.parametrize("sead", [FlightType.SEAD_SWEEP, FlightType.SEAD])
def test_the_sead_flight_is_one_that_can_fly(
    game: Game, sead_escorts: Callable[[Game], None], sead: FlightType
) -> None:
    lone_dead(game, sead, FlightType.ESCORT)
    sead_escorts(game)

    [package] = decide(game).added

    tasks = [f.flight_type for f in package.flights]
    assert set(tasks) == {FlightType.DEAD, sead, FlightType.ESCORT}


@pytest.mark.parametrize("others", [[], [FlightType.SEAD]])
def test_sead_flight_without_a_route(
    game: Game, monkeypatch: pytest.MonkeyPatch, others: list[FlightType]
) -> None:
    """Another SEAD flight goes instead, or the package without it."""

    def fail(*_args: Any) -> None:
        raise PlanningError("no route")

    monkeypatch.setattr(seadsweep.Builder, "layout", fail)
    required = others or [FlightType.SEAD_ESCORT]
    tasks = [FlightType.SEAD_SWEEP, *required, FlightType.ESCORT]
    lone_dead(game, *tasks)

    [package] = decide(game).added

    assert {f.flight_type for f in package.flights} == {
        FlightType.DEAD,
        *required,
        FlightType.ESCORT,
    }


@pytest.mark.parametrize(
    "room, sead",
    [
        (12, SEAD_TASKS),
        (10, [FlightType.SEAD_ESCORT, FlightType.SEAD_SWEEP]),
        (8, [FlightType.SEAD_ESCORT]),
        (7, []),
    ],
)
@pytest.mark.parametrize("in_use", [0, 4])
def test_other_sead_flights_stay_where_room_is_short(
    game: Game, room: int, sead: list[FlightType], in_use: int
) -> None:
    """The offence share has so much room for a package of 12, 8 of which it needs."""
    striker, key = lone_dead(game, *SEAD_TASKS, FlightType.ESCORT)
    if in_use:
        other = next(
            s.need.target
            for s in side(game).statuses
            if s.need.key.kind is NeedKind.DEAD and s.need.key != key
        )
        package = Package(other, game.db.flights)
        package.add_flight(
            Flight(package, striker, in_use, FlightType.DEAD, StartType.COLD, None)
        )
        package.flights[0].recreate_flight_plan()
        package.set_tot_asap(clock(game, 0))
        game.blue.ato.add_package(package)
    game.settings.commander_limit_blue = math.ceil((room + in_use) / 0.6)

    decide(game)

    planned = status(game, key).package
    if not sead:
        assert planned is None
        assert status(game, key).reason is Reason.SHARE
        return
    assert planned is not None
    assert {f.flight_type for f in planned.flights} == {
        FlightType.DEAD,
        FlightType.ESCORT,
        *sead,
    }
    assert side(game).holding_since is None, "nothing below has to wait"


@pytest.mark.parametrize(
    "fighters, share, escorted, caps",
    [
        (0, True, False, 0),
        (3, True, False, 1),  # the escort would leave one: no CAP
        (4, True, True, 1),
        (3, False, True, 0),  # no CAP may be planned, whoever is free
    ],
)
def test_awacs_escort_spares_the_cap(
    game: Game, fighters: int, share: bool, escorted: bool, caps: int
) -> None:
    """One base needs a CAP."""
    disband_all(game)
    equip(game, blue_squadron(game, FlightType.AEWC), 2, FlightType.AEWC)
    squadron = blue_squadron(game, FlightType.BARCAP)
    equip(game, squadron, fighters, FlightType.ESCORT, FlightType.BARCAP)
    awacs, _, *others = only(game, NeedKind.AWACS, NeedKind.CAP)
    side(game).forbidden_targets = {s.need.key.target for s in others}
    game.settings.commander_limit_blue = 30 if share else 3

    added = decide(game).added

    tasks = [f.flight_type for f in added[0].flights]
    assert added[0].need == awacs.need.key
    assert tasks == [FlightType.AEWC] + [FlightType.ESCORT] * escorted
    assert len(added[1:]) == caps


def test_awacs_keeps_its_escort_with_fighters_to_spare(game: Game) -> None:
    """Many CAPs are due, but defence has a place for one."""
    disband_all(game)
    equip(game, blue_squadron(game, FlightType.AEWC), 2, FlightType.AEWC)
    squadron = blue_squadron(game, FlightType.BARCAP)
    equip(game, squadron, 4, FlightType.ESCORT, FlightType.BARCAP)
    assert len(only(game, NeedKind.AWACS, NeedKind.CAP)) > 3
    game.settings.commander_limit_blue = 4

    awacs, cap = decide(game).added

    tasks = [f.flight_type for f in awacs.flights]
    assert tasks == [FlightType.AEWC, FlightType.ESCORT]
    assert [f.flight_type for f in cap.flights] == [FlightType.BARCAP]


def test_blocked_strike_after_its_site_dies(game: Game) -> None:
    game.settings.commander_limit_blue = 200
    strike = next(s for s in only(game, NeedKind.STRIKE) if s.need.blocked_by)
    key = strike.need.key
    side(game).pins.append(key)

    decide(game)
    assert status(game, key).reason is Reason.BLOCKED

    kill_blocking_sites(game, strike.need)

    result = decide(game, 5)
    assert result.added[0] is status(game, key).package


def kill_blocking_sites(game: Game, need: Need) -> None:
    sites = {s.need.key: s.need.target for s in side(game).statuses}
    for site_key in need.blocked_by:
        site = sites[site_key]
        assert isinstance(site, TheaterGroundObject)
        for unit in site.units:
            unit.alive = False
    game.compute_threat_zones(GameUpdateEvents())


def escorted_strike(game: Game) -> Package:
    """The commander's only package: a strike with an escort of fighters."""
    for key in [s.need.key for s in only(game, NeedKind.STRIKE)]:
        side(game).pins = [key]
        for package in decide(game).added:
            if package.need != key:
                game.blue.ato.remove_package(package)
                del side(game).packages[package.need]  # type: ignore[arg-type]
        side(game).pins = []
        side(game).cooldowns.clear()
        strike = side(game).packages.get(key)
        if strike is None:
            continue
        if any(f.flight_type is FlightType.ESCORT for f in strike.flights):
            return strike
        game.blue.ato.remove_package(strike)
        del side(game).packages[key]
    raise AssertionError("no strike needs an escort")


def let_wait(
    game: Game, need: Need, squadron: Squadron, count: int, task: FlightType
) -> Package:
    """A package of the commander for the need, one flight, not launched."""
    package = Package(need.target, game.db.flights)
    package.need = need.key
    package.add_flight(Flight(package, squadron, count, task, StartType.COLD, None))
    game.blue.ato.add_package(package)
    return package


def strike_with_the_fighters(game: Game) -> Package:
    """The commander's only package: a waiting strike, escorted by the only two
    fighters blue has."""
    game.settings.commander_limit_blue = 200
    unblock_all(game)
    disband_all(game)
    equip(
        game,
        blue_squadron(game, FlightType.STRIKE),
        12,
        FlightType.STRIKE,
        FlightType.SEAD_ESCORT,
        FlightType.SEAD_SWEEP,
    )
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 2, FlightType.ESCORT, FlightType.BARCAP)
    strike = escorted_strike(game)
    assert fighters.untasked_aircraft == 0
    return strike


@pytest.mark.parametrize("stays", ["", "by hand", "in a dialog"])
def test_cap_pushes_out_a_waiting_strike(game: Game, stays: str) -> None:
    """The strike holds the only fighters. A package ranked below it, without
    any, stays."""
    strike = strike_with_the_fighters(game)
    strike_key = strike.need
    assert strike_key is not None
    strikers = blue_squadron(game, FlightType.STRIKE)
    ships = next(
        s.need for s in side(game).statuses if s.need.key.kind is NeedKind.ANTISHIP
    )
    other = let_wait(game, ships, strikers, 2, FlightType.ANTISHIP)
    if stays == "by hand":
        strike.need = None
    if stays:
        side(game).forbidden_kinds.add(NeedKind.STRIKE)
    side(game).forbidden_kinds -= {NeedKind.CAP}

    result = decide(game, 5, in_dialog=[strike] if stays == "in a dialog" else ())

    caps = [s for s in side(game).statuses if s.need.key.kind is NeedKind.CAP]
    if stays:
        assert result == PassResult([], [])
        assert game.blue.ato.packages == [strike, other]
        assert caps[0].reason is Reason.NO_AIRCRAFT
        assert status(game, strike_key).package is strike
    else:
        assert result.cancelled == [strike]
        assert result.added[0] is caps[0].package
        assert side(game).packages.get(strike_key) is not strike


@pytest.mark.parametrize(
    "kind, aircraft",
    [
        (NeedKind.ANTISHIP, 6),  # two flights of 4 find 4 each, but not 8
        (NeedKind.DEAD, 4),  # enough for the attack, none for its escorts
    ],
)
def test_push_out_only_for_a_plan(game: Game, kind: NeedKind, aircraft: int) -> None:
    """The one squadron can never fly all the pinned need's package, whatever the
    waiting strike gives back."""
    disband_all(game)
    game.settings.commander_limit_blue = 200
    [pinned, *_] = only(game, kind)
    strike = next(
        s.need for s in side(game).statuses if s.need.key.kind is NeedKind.STRIKE
    )
    squadron = blue_squadron(game, FlightType.STRIKE)
    equip(game, squadron, aircraft, kind_task(kind))
    waiting = let_wait(game, strike, squadron, 4, FlightType.STRIKE)
    pilots = list(waiting.flights[0].roster.iter_pilots())
    side(game).pins.append(pinned.need.key)

    for minutes in (0, 11):
        assert decide(game, minutes) == PassResult([], [])
        assert status(game, pinned.need.key).reason is Reason.NO_AIRCRAFT
        assert game.blue.ato.packages == [waiting]
        assert list(waiting.flights[0].roster.iter_pilots()) == pilots


def kind_task(kind: NeedKind) -> FlightType:
    return FlightType.DEAD if kind is NeedKind.DEAD else FlightType.ANTISHIP


def test_escort_from_a_full_queue(game: Game) -> None:
    """A pinned strike's escort is held by one of four waiting packages, which is
    not the lowest."""
    strike = strike_with_the_fighters(game)
    key = strike.need
    assert key is not None
    game.blue.ato.remove_package(strike)
    side(game).packages.clear()
    side(game).pins.append(key)
    dead = [s.need for s in side(game).statuses if s.need.key.kind is NeedKind.DEAD]
    fighters = blue_squadron(game, FlightType.BARCAP)
    strikers = blue_squadron(game, FlightType.STRIKE)
    holder = let_wait(game, dead[0], fighters, 2, FlightType.ESCORT)
    others = [let_wait(game, need, strikers, 1, FlightType.DEAD) for need in dead[1:4]]

    result = decide(game, 5)

    assert result.cancelled == [holder]
    assert [package.need for package in result.added] == [key]
    assert game.blue.ato.packages == others + result.added


@pytest.mark.parametrize("full", [False, True])
def test_no_push_out_that_helps_nobody(game: Game, full: bool) -> None:
    """No squadron flies AWACS, so cancelling a waiting package gets none."""
    waiting = fill_queue(game, 4 if full else 1)
    for squadron in game.blue.air_wing.iter_squadrons():
        squadron.auto_assignable_mission_types.discard(FlightType.AEWC)
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.AWACS}

    assert decide(game) == PassResult([], [])

    assert game.blue.ato.packages == waiting
    awacs = status(game, NeedKey(NeedKind.AWACS, ""))
    assert awacs.reason is (Reason.QUEUE if full else Reason.NO_AIRCRAFT)
    assert (awacs.need.key in side(game).cooldowns) != full


def test_full_queue_and_share_push_nothing_out(game: Game) -> None:
    """There are aircraft for a CAP, but one is more than half of the limit."""
    waiting = fill_queue(game, 4)
    game.settings.commander_limit_blue = 3
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.CAP}

    assert decide(game) == PassResult([], [])

    assert game.blue.ato.packages == waiting
    caps = [s for s in side(game).statuses if s.need.key.kind is NeedKind.CAP]
    assert {s.reason for s in caps} == {Reason.QUEUE}


def test_no_aircraft_and_share_push_nothing_out(game: Game) -> None:
    """The strike holds the only fighters, a CAP planned by hand all of the share."""
    strike = strike_with_the_fighters(game)
    game.settings.commander_limit_blue = 8
    others = [
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.primary_task is FlightType.BARCAP
    ]
    equip(game, others[-1], 4, FlightType.ESCORT)
    by_hand = plan_by_hand(game, 4, others[-1]).package
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.CAP}

    assert decide(game) == PassResult([], [])

    assert game.blue.ato.packages == [strike, by_hand]
    caps = [s for s in side(game).statuses if s.need.key.kind is NeedKind.CAP]
    assert Reason.NO_AIRCRAFT in {s.reason for s in caps}


def test_full_queue_in_dialogs(game: Game) -> None:
    """What is planned for a place in the queue is given up without one."""
    waiting = fill_queue(game, 4)
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.AWACS}

    assert decide(game, in_dialog=waiting) == PassResult([], [])

    assert status(game, NeedKey(NeedKind.AWACS, "")).reason is Reason.QUEUE


def test_awacs_pushes_into_a_full_queue(game: Game) -> None:
    """Its aircraft are free, so it takes the place of the lowest-ranked."""
    waiting = fill_queue(game, 4)
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.AWACS}

    result = decide(game)

    assert result.cancelled == waiting[-1:]
    assert [package.need for package in result.added] == [NeedKey(NeedKind.AWACS, "")]


def fill_queue(game: Game, count: int) -> list[Package]:
    """The commander's only packages: so many that wait, in their order."""
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD)
    packages = decide(game).added
    assert len(packages) == 4
    for package in packages[count:]:
        game.blue.ato.remove_package(package)
        del side(game).packages[package.need]  # type: ignore[arg-type]
    side(game).cooldowns.clear()
    return packages[:count]


@pytest.mark.parametrize("why_not", ["launched", "launching", "in a dialog"])
def test_what_is_not_pushed_out(game: Game, why_not: str) -> None:
    """A CAP finds no aircraft; of the commander's packages only those that
    wait may go."""
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD)
    packages = decide(game).added
    assert len(packages) == 4
    first, *others = packages
    for package in others:
        package.flights[0].launched = why_not != "launching"
    if why_not == "launched":
        first.flights[0].launched = True
    for squadron in squadrons(game):
        squadron.auto_assignable_mission_types -= {FlightType.BARCAP}
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.CAP}

    result = decide(
        game,
        in_dialog=[first] if why_not == "in a dialog" else (),
        launching=[p.flights[0] for p in packages] if why_not == "launching" else (),
    )

    assert result == PassResult([], [])
    assert game.blue.ato.packages == packages


def test_pinned_first(game: Game) -> None:
    """A pinned strike comes before the CAPs and may hold more than the share of
    offence, which another strike may not."""
    unblock_all(game)
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.STRIKE)
    other, *_, package = decide(game).added
    pin = package.need
    assert pin and other.need
    size = sum(f.count for f in package.flights)
    game.blue.ato.clear()
    side(game).packages.clear()
    side(game).cooldowns.clear()
    side(game).pins.append(pin)
    game.settings.commander_limit_blue = max(size, 4)
    caps = [s.need.key for s in only(game, NeedKind.CAP)]
    side(game).forbidden_targets = {key.target for key in caps[1:]}
    side(game).forbidden_kinds -= {NeedKind.STRIKE}

    result = decide(game)

    assert [package.need for package in result.added] == [pin, caps[0]]
    first = side(game).statuses[0]
    assert first.pinned and first.package is result.added[0]
    assert status(game, other.need).reason in (Reason.SHARE, Reason.TOO_BIG)


def test_places_held_for_a_big_package(game: Game) -> None:
    """With two of offence's places taken a DEAD does not fit, but a small strike
    would. It waits for the DEAD, for half an hour in every hour."""
    # A strike that nothing blocks, on a target with a single unit left.
    strikes = only(game, NeedKind.STRIKE)
    small = min(strikes, key=lambda s: len(s.need.blocked_by)).need
    assert isinstance(small.target, TheaterGroundObject)
    for unit in list(small.target.units)[1:]:
        unit.alive = False
    kill_blocking_sites(game, small)

    big, *others = [s.need for s in only(game, NeedKind.DEAD, NeedKind.STRIKE)]
    assert big.key.kind is NeedKind.DEAD and big.opens
    others = [need for need in others if need.key != small.key]
    side(game).forbidden_targets = {need.key.target for need in others}
    squadron = blue_squadron(game, FlightType.STRIKE)
    taken = let_wait(game, others[-1], squadron, 2, FlightType.STRIKE)

    # Offence may hold one aircraft less than what the DEAD needs and what is taken.
    game.settings.commander_limit_blue = 200
    side(game).forbidden_kinds.add(NeedKind.STRIKE)
    [dead] = decide(game).added
    needed = [f.count for f in dead.flights if f.flight_type not in SEAD_TASKS[1:]]
    places = sum(needed) + 2 - 1
    forget(game, dead)
    side(game).forbidden_kinds.remove(NeedKind.STRIKE)
    game.settings.commander_limit_blue = math.ceil(places / 0.6)

    def refused(minutes: float) -> bool:
        added = decide(game, minutes).added
        reasons = {status(game, need.key).reason for need in (big, small)}
        return added == [] and reasons == {Reason.SHARE}

    assert refused(0)
    assert refused(29)
    [strike] = decide(game, 30).added
    assert strike.need == small.key

    forget(game, strike)
    assert refused(60), "places are held again"
    forget(game, taken)
    assert decide(game, 61).added[0].need == big.key


def forget(game: Game, package: Package) -> None:
    """Takes a package of the commander away, without a wait for its need."""
    game.blue.ato.remove_package(package)
    side(game).packages.pop(package.need, None)  # type: ignore[arg-type]


def test_cooldown_after_a_package_is_over(game: Game) -> None:
    game.settings.commander_limit_blue = 200
    only(game, NeedKind.DEAD, NeedKind.CAP)
    side(game).pins.append(
        next(s.need.key for s in side(game).statuses if s.need.opens)
    )
    dead, home, lost, *_ = decide(game).added
    assert dead.need and home.need and lost.need
    assert home.need.kind is lost.need.kind is NeedKind.CAP
    home.came_home = dead.came_home = True
    for package in (dead, home, lost):
        game.blue.ato.remove_package(package)

    decide(game, 1)
    assert status(game, dead.need).reason is Reason.COOLDOWN
    assert status(game, lost.need).reason is Reason.COOLDOWN
    assert status(game, home.need).package is not None

    decide(game, 1 + 9)
    assert status(game, dead.need).reason is Reason.COOLDOWN
    assert status(game, lost.need).reason is Reason.COOLDOWN

    decide(game, 1 + 11)
    assert status(game, dead.need).package is not None
    assert status(game, lost.need).package is not None


def test_caps_take_over_their_stations(game: Game) -> None:
    """The next CAPs are there when the first leave, and until then count towards
    no share: here the first two are all of it."""
    game.settings.commander_limit_blue = 8
    only(game, NeedKind.CAP)
    first = decide(game).added
    assert len(first) == 2
    ends = []
    for package in first:
        [flight] = package.flights
        flight.launched = True
        plan = flight.flight_plan
        assert isinstance(plan, PatrollingFlightPlan)
        ends.append(plan.patrol_end_time)
    assert aircraft_up(game, Player.BLUE, ()) == 4
    start = clock(game, 0)

    minutes = (min(ends) - start) / timedelta(minutes=1) - 1
    second = decide(game, minutes).added

    assert [p.need for p in second] == [p.need for p in first]
    assert all(p.time_over_target >= end for p, end in zip(second, ends))
    assert [p.takes_over for p in second] == [True, True]
    others = [s for s in side(game).statuses if s.need.key.kind is NeedKind.CAP][2:]
    assert {s.reason for s in others} == {Reason.SHARE}

    minutes = (max(ends) - start) / timedelta(minutes=1) + 1
    decide(game, minutes)
    assert [p.takes_over for p in second] == [False, False]
    assert aircraft_up(game, Player.BLUE, second[0].flights) == 6


@pytest.mark.parametrize("by_hand", [False, True])
def test_cap_on_station_is_lost(game: Game, by_hand: bool) -> None:
    """The next CAP does not wait for the time the lost one would have left."""
    game.settings.commander_limit_blue = 4
    only(game, NeedKind.CAP)
    [first] = decide(game).added
    [flight] = first.flights
    flight.launched = True
    plan = flight.flight_plan
    assert isinstance(plan, PatrollingFlightPlan)
    minutes = (plan.patrol_end_time - clock(game, 0)) / timedelta(minutes=1) - 29
    [second] = decide(game, minutes).added
    planned = second.time_over_target
    assert planned == plan.patrol_end_time
    if by_hand:
        second.need = None

    game.blue.ato.remove_package(first)
    decide(game, minutes + 1, in_dialog=[second])
    assert (second.takes_over, second.time_over_target) == (True, planned)

    decide(game, minutes + 1)
    assert not second.takes_over
    if by_hand:
        assert second.time_over_target == planned
    else:
        assert second.time_over_target < planned
        start = second.flights[0].flight_plan.startup_time()
        assert start == clock(game, minutes + 1)


def test_staff_plans_only_awacs(game: Game) -> None:
    """The rest is the general's to order; no need waits."""

    def staff(minutes: float) -> PassResult:
        ato = PlainAto(game, Player.BLUE)
        return run_pass(
            game, Player.BLUE, clock(game, minutes), ato, launching=(), staff=True
        )

    game.settings.commander_limit_blue = 200
    [dead, *_] = [
        s.need
        for s in only(game, NeedKind.DEAD)
        if not s.need.blocked_by and isinstance(s.need.target, IadsGroundObject)
    ]
    squadron = blue_squadron(game, FlightType.STRIKE)
    waiting = let_wait(game, dead, squadron, 2, FlightType.DEAD)
    side(game).forbidden_kinds = {NeedKind.STRIKE}
    site = dead.target
    assert isinstance(site, TheaterGroundObject)
    for unit in site.units:
        unit.alive = False

    result = staff(0)

    assert result.cancelled == [waiting]
    [awacs] = result.added
    assert awacs.need is not None and awacs.need.kind is NeedKind.AWACS
    reasons: dict[NeedKind, set[Reason | None]] = {}
    for s in side(game).statuses:
        if s.reason is not Reason.BLOCKED:
            reasons.setdefault(s.need.key.kind, set()).add(s.reason)
    assert reasons.pop(NeedKind.AWACS) == {None}
    assert reasons.pop(NeedKind.STRIKE) == {Reason.FORBIDDEN}
    assert reasons[NeedKind.CAP] == {Reason.NOT_ORDERED}
    assert set().union(*reasons.values()) == {Reason.NOT_ORDERED}

    game.blue.ato.remove_package(awacs)
    [again] = staff(1).added
    assert again.need == awacs.need
    assert side(game).cooldowns == {}
    game.blue.ato.remove_package(again)
    disband_all(game)
    assert staff(2).added == []
    assert status(game, awacs.need).reason is Reason.NO_AIRCRAFT
    assert side(game).cooldowns == {}


def test_need_gone_cancels_a_waiting_package(game: Game) -> None:
    only(game, NeedKind.DEAD)
    package = decide(game).added[0]
    site = package.target
    assert isinstance(site, TheaterGroundObject)
    for unit in site.units:
        unit.alive = False

    assert decide(game, 5).cancelled == [package]
    assert package.need not in side(game).cooldowns


def test_fixed_order_leaves_finish_alone(game: Game) -> None:
    """It plans none, and one that a general left waiting stays while the site is
    crippled: not even a pinned CAP that finds no other fighters takes its place."""
    unblock_all(game)
    disband_all(game)
    [site] = build_sites(game, Player.RED, SA_2)
    lose(site, AirDefence.p_19_s_125_sr)
    fighters = blue_squadron(game, FlightType.BARCAP)
    equip(game, fighters, 2, FlightType.BAI, FlightType.BARCAP)
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.FINISH}
    assert decide(game).added == []
    needs = find_needs(game, Player.BLUE, clock(game, 0))
    [finish] = [n for n in needs if n.key.kind is NeedKind.FINISH]
    package = let_wait(game, finish, fighters, 2, FlightType.BAI)
    package.time_over_target = clock(game, 60)
    side(game).forbidden_kinds = set(NeedKind) - {NeedKind.CAP, NeedKind.DEAD}
    side(game).pins.append(next(n.key for n in needs if n.key.kind is NeedKind.CAP))

    result = decide(game, 5)

    assert (result.added, result.cancelled) == ([], [])
    assert status(game, NeedKey(NeedKind.DEAD, str(site.id))).package is package

    for unit in site.units:
        unit.alive = False
    assert package in decide(game, 10).cancelled


@pytest.mark.parametrize("bases", [False, True])
def test_side_without_bases_or_squadrons(game: Game, bases: bool) -> None:
    if bases:
        game.blue.air_wing.squadrons.clear()
    else:
        for cp in game.theater.controlpoints:
            cp._coalition = game.red
    result = run_pass(
        game, Player.BLUE, clock(game, 0), PlainAto(game, Player.BLUE), ()
    )
    assert result == PassResult([], [])
    assert game.blue.ato.packages == []
    assert bool(side(game).statuses) == bases


def test_war_state_saved(game: Game, tmp_path: Path) -> None:
    [first, second, *_] = only(game, NeedKind.CAP)
    side(game).pins.append(second.need.key)
    side(game).forbidden_targets.add(first.need.key.target)
    side(game).cooldowns[NeedKey(NeedKind.AWACS, "")] = clock(game, 10)
    [package, *_] = decide(game).added
    before = side(game)

    loaded = save_and_load(game, tmp_path / "war.retribution")

    after = side(loaded)
    assert after is not before
    assert after.pins == before.pins
    assert after.forbidden_targets == before.forbidden_targets
    assert after.forbidden_kinds == before.forbidden_kinds
    assert after.cooldowns == before.cooldowns
    assert [s.reason for s in after.statuses] == [s.reason for s in before.statuses]
    assert after.packages.keys() == before.packages.keys()
    assert after.packages[second.need.key] is loaded.blue.ato.packages[0]
    assert package.need == second.need.key
    assert decide(loaded, 1).cancelled == []
