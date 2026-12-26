"""What a general reads before it orders, and the form of its answer."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from dcs.vehicles import AirDefence
from shapely.geometry import LineString

from game.ato.flighttype import FlightType
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.game import Game
from game.sim import GameUpdateEvents
from game.theater import Player
from game.theater.theatergroundobject import SamGroundObject, TheaterGroundObject
from game.warcommander.army import Tactic
from game.warcommander.general import GeneralEvent
from game.warcommander.industry import Industry, turnaround, working
from game.warcommander.limit import aircraft_committed
from game.warcommander.menu import Menu, MenuLine, Verb, build_menu
from game.warcommander.needs import NeedKind, find_needs
from game.warcommander.report import answer_schema, system_text, write_report
from game.warcommander.supply import replace_lost
from tests.conftest import new_game, plan_by_hand
from tests.warcommander import test_convoys as supplies
from tests.warcommander.sites import (
    PATRIOT,
    SA_2,
    SA_6,
    SA_10,
    SA_11,
    build_sites,
    lose,
)
from tests.warcommander.test_contacts import EAGLE, aircraft
from tests.warcommander.test_decide import (
    blue_squadron,
    clock,
    disband_all,
    equip,
    game,  # noqa: F401
    let_wait,
    only,
    side,
)
from tests.warcommander.test_repairs import (
    War,
    buildings,
    launchers,
    spare_targets,
    target,
    targets,
)
from tests.warcommander.test_staff import (
    FULDA,
    armies,
    group_of,
    look,
    lose as lose_groups,
    the_front,
)
from tests.warcommander.test_watch import launch

HEADINGS = (
    "SIDE ",
    "SINCE ",
    "Your staff commanded ",
    "YOUR PLAN: ",
    "YOUR LAST ORDERS: ",
    "INCURSIONS",
    "BASES",
    "FRONTS",
    "READY AIRCRAFT",
    "REPLACEMENTS",
    "REPAIRS",
    "SUPPLY",
    "OUR FLIGHTS",
    "ENEMY AIR DEFENCES AND TARGETS",
    "MENU",
)


def in_the_air(game: Game, *names: str, side: int = 2) -> LiveSnapshot:
    units = tuple(
        LiveUnit(name, name[:-2], "plane", "F", side, 0, 0, 0, 0, 200, True, None)
        for name in names
    )
    return LiveSnapshot(0, "b1", 1, 0, units, 0, abs_time=clock(game, 0))


def headings(report: str) -> list[str]:
    """The parts of the report in their order. Every other line is indented."""
    lines = [line for line in report.splitlines() if not line.startswith("  ")]
    return [next(h for h in HEADINGS if line.startswith(h)) for line in lines]


def part(report: str, heading: str) -> list[str]:
    """The lines under the heading."""
    lines = report.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading)) + 1
    end = start
    while end < len(lines) and lines[end].startswith("  "):
        end += 1
    return lines[start:end]


def test_report(game: Game) -> None:
    now = clock(game, 20)
    first, second, *_ = [s.need for s in only(game, NeedKind.CAP)]
    dead = next(
        s.need
        for s in side(game).statuses
        if isinstance(s.need.target, SamGroundObject)
        and any(key.kind is NeedKind.RUNWAY for key in s.need.opens)
    )
    side(game).forbidden_kinds.clear()
    fighters = blue_squadron(game, FlightType.BARCAP)
    # It counts by its primary task, whatever else it can fly.
    equip(game, fighters, 9, FlightType.BARCAP, FlightType.SEAD)
    fighters.begin_turnaround(1, clock(game, 40))
    # One of a CAP's two aircraft is lost, the other on station.
    flying = let_wait(game, first, fighters, 2, FlightType.BARCAP)
    flying.time_over_target = clock(game, 10)
    waiting = let_wait(game, second, fighters, 2, FlightType.BARCAP)
    waiting.time_over_target = clock(game, 120)
    for package in (flying, waiting):
        package.flights[0].recreate_flight_plan()
    launch(game, flying.flights[0], "A")
    game.live.dead.add("A-2")
    by_hand = plan_by_hand(game, 1, fighters)
    striker = blue_squadron(game, FlightType.STRIKE)
    attack = let_wait(game, dead, striker, 2, FlightType.DEAD)
    attack.flights[0].launched = True
    attack.attack_over = True

    general = side(game).general
    general.asked_at = clock(game, 8)
    general.plan = "Open the way: the big site, then CAS."
    general.results = ["DEAD X NORMAL: done", "CAP Y: refused, no aircraft"]
    general.events = [GeneralEvent(clock(game, 12), "we lost X")]
    general.stood_in = clock(game, 2), clock(game, 7)
    general.attempts[dead.key] = ["13:10: not destroyed, 3 of 8 lost"]
    built = build_menu(game, Player.BLUE, now, launching=())
    menu = Menu(built.lines, left_out=12)

    report = write_report(
        game, Player.BLUE, now, menu, in_the_air(game, "A-1"), launching=()
    )

    lines = report.splitlines()
    assert headings(report) == [
        h for h in HEADINGS if h not in ("INCURSIONS", "REPAIRS")
    ]
    assert lines[0] == (
        f"SIDE BLUE | TIME {now:%H:%M} | aircraft up or waiting "
        f"{aircraft_committed(game, Player.BLUE)} of 30"
    )
    assert lines[1:7] == [
        f"SINCE {clock(game, 8):%H:%M}",
        f"  {clock(game, 12):%H:%M} we lost X",
        f"Your staff commanded from {clock(game, 2):%H:%M} to {clock(game, 7):%H:%M}",
        "YOUR PLAN: Open the way: the big site, then CAS.",
        "YOUR LAST ORDERS: DEAD X NORMAL: done | CAP Y: refused, no aircraft",
        "BASES",
    ]

    bases = part(report, "BASES")
    assert not any("front" in line for line in bases)
    enemy = next(cp for cp in game.theater.controlpoints if cp.name == "Al Minhad AFB")
    [ours] = [line for line in bases if line.startswith("  FOB Ras Al Khaimah ")]
    assert ours.startswith("  FOB Ras Al Khaimah ours | no runway | ")
    [covered] = [line for line in bases if line.startswith("  Al Minhad AFB ENEMY")]
    assert f"| runway ok | {enemy.base.total_armor} units | under " in covered

    [ready] = [
        line
        for line in part(report, "READY AIRCRAFT")
        if line.startswith(f"  {fighters.location.name}: ")
    ]
    assert "fighter " in ready

    kind = fighters.aircraft.display_name
    start = waiting.flights[0].flight_plan.startup_time()
    # The menu came first, and named the one that waits.
    flights = part(report, "OUR FLIGHTS")
    assert flights[0].startswith(
        f"  F2 CAP {first.target.name}, 1 {kind}, in the air, on station until "
    )
    assert flights[1].startswith(
        f"  F1 CAP {second.target.name}, 2 {kind}, waiting, leaves {start:%H:%M}, "
        f"on station {clock(game, 120):%H:%M} to "
    )
    assert f" CAP {by_hand.package.target.name}, 1 {kind}, " in flights[2]
    assert flights[2].endswith(", planned by the player")
    assert flights[3].endswith("attack over, on its way home")
    assert not any("planned by" in line for line in (*flights[:2], flights[3]))

    targets = part(report, "ENEMY AIR DEFENCES AND TARGETS")
    [site] = [line for line in targets if line.startswith(f"  {dead.target.name} at ")]
    needs = {n.key: n for n in find_needs(game, Player.BLUE, now)}
    for key in dead.opens:
        if key.kind is not NeedKind.ARMOR:
            assert needs[key].target.name in site.split(" | covers ")[1]
    listed = "\n".join([*bases, *targets])
    for need in needs.values():
        if need.key.kind not in (NeedKind.AWACS, NeedKind.CAS, NeedKind.ARMOR):
            assert need.target.name in listed

    offered = [f"  {line.id} {line.text}" for line in menu.lines]
    assert part(report, "MENU") == [*offered, "  (12 more targets left out)"]
    assert "MENU (a CAP has no size: always 2 aircraft)" in lines
    assert any("tried 13:10: not destroyed, 3 of 8 lost" in line for line in offered)


def test_report_tells_of_fronts(saved_games: Path) -> None:
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=FULDA)
    game.pass_turn(no_action=True)

    def told(player: Player) -> str:
        report = write_report(
            game, player, clock(game, 60), Menu([], 0), in_the_air(game), launching=()
        )
        bases = {"Fulda", "Bindersleben"}
        [line] = [
            line
            for line in part(report, "FRONTS")
            if set(line.split(" | ")[0].strip().split("-")) == bases
        ]
        return line

    route = the_front(game).route_length / 1000
    blue = "ours 30, theirs 30 | Fulda A LINE, Fulda B LINE, Fulda C LINE"
    # Before the staff's first look.
    start, line, rest = told(Player.BLUE).split(" | ", 2)
    assert start == "  Fulda-Bindersleben" and rest == blue
    assert line.startswith("line ") and line.endswith(" km from Fulda")

    group_of(game, "Fulda C").arrived = False
    places = armies(game, [37, 37, 0], [47, 47, 47])
    del places["Fulda C"]
    look(game, places)
    assert "| line 42 km from Fulda, not moved in the last hour |" in told(Player.BLUE)

    look(game, {name: at + 6000 for name, at in places.items()}, 59)
    group_of(game, "Fulda A").tactic = Tactic.ADVANCE
    group_of(game, "Fulda B").tactic = Tactic.SPEARHEAD
    lose_groups(game, ["Bindersleben F"])
    dead = [u.name for u in group_of(game, "Fulda A").units[:3]]
    game.war.army.forget(
        dead + [u.name for u in group_of(game, "Bindersleben D").units[:6]]
    )

    assert told(Player.BLUE) == (
        "  Fulda-Bindersleben | line 48 km from Fulda, 6 km won in the last hour | "
        "ours 17, theirs 14 | Fulda A ADVANCE, Fulda B SPEARHEAD, Fulda C on its way"
    )
    assert told(Player.RED) == (
        f"  Bindersleben-Fulda | line {route - 48:.0f} km from Bindersleben, "
        "6 km lost in the last hour | ours 14, theirs 17 | "
        "Bindersleben D LINE, Bindersleben E LINE"
    )


def test_report_tells_a_sites_condition(game: Game) -> None:
    def told(player: Player) -> list[str]:
        report = write_report(
            game, player, clock(game, 0), Menu([], 0), in_the_air(game), launching=()
        )
        return part(report, "ENEMY AIR DEFENCES AND TARGETS")

    def line_of(site: SamGroundObject) -> str:
        """Its line up to what it covers."""
        [line] = [line for line in red if line.startswith(f"  {site.name} at ")]
        head = f"  {site.name} at {site.control_point.name}, "
        assert line.startswith(head)
        return line.removeprefix(head).split(" | covers ")[0]

    sites = build_sites(game, Player.RED, SA_2, SA_2, SA_10, SA_11, SA_6)
    sa_2, whole, sa_10, sa_11, sa_6 = sites
    lose(sa_2, AirDefence.p_19_s_125_sr)
    lose(sa_2, AirDefence.S_75M_Volhov, 4)
    lose(sa_10, AirDefence.S_300PS_40B6MD_sr_19J6, 1)
    lose(sa_10, AirDefence.S_300PS_5P85C_ln, 3)
    lose(sa_11, AirDefence.SA_11_Buk_SR_9S18M1)
    lose(sa_11, AirDefence.SA_11_Buk_CC_9S470M1)
    lose(sa_11, AirDefence.SA_11_Buk_LN_9A310M1, 1)
    lose(sa_6, AirDefence.Kub_1S91_str)
    [patriot] = build_sites(game, Player.BLUE, PATRIOT)
    lose(patriot, AirDefence.Patriot_str, 1)

    red = told(Player.BLUE)

    assert line_of(sa_2) == (
        'SA-2 S-75 "Guideline" LN, reaches 5 NM (23 when whole): no search radar'
        " | left: 1 of 1 track radar, 2 of 6 launchers, 5 of 10 units"
    )
    assert line_of(whole) == 'SA-2 S-75 "Guideline" LN, reaches 23 NM'
    assert line_of(sa_10).endswith(
        ", reaches 65 NM | left: 1 of 1 track radar, 1 of 2 search radars, "
        "3 of 6 launchers, 6 of 10 units"
    )
    assert line_of(sa_11).endswith(
        ", reaches 27 NM: no search radar, no command post"
        " | left: 3 of 4 launchers, each with its own radar, 5 of 8 units"
    )
    [base] = [t for t in red if t.startswith(f"  At {sa_6.control_point.name}: ")]
    # Tors beside an SA-2's launchers are not taken for them.
    some = [u for u in whole.units if u.type is AirDefence.S_75M_Volhov][:2]
    for unit in some:
        unit.type = AirDefence.Tor_9A331
    lose(whole, AirDefence.Tor_9A331, 1)
    red = told(Player.BLUE)
    assert (
        "4 of 4 launchers, 1 of 2 point-defence launchers, each with its own radar"
        in line_of(whole)
    )
    left = "(no radar, left: 4 of 4 launchers, 5 of 6 units)"
    assert f"{sa_6.name} {left}" in base
    [line] = [t for t in told(Player.RED) if t.startswith(f"  {patriot.name} at ")]
    assert " NM | left: 1 of 2 radars, 8 of 8 launchers, 14 of 15 units" in line


@pytest.mark.parametrize("task", [FlightType.SEAD_ESCORT, FlightType.SEAD_SWEEP])
def test_report_counts_sead_squadrons(game: Game, task: FlightType) -> None:
    disband_all(game)
    squadron = blue_squadron(game, FlightType.STRIKE)
    equip(game, squadron, 5, FlightType.STRIKE, task)
    squadron.primary_task = task

    report = write_report(
        game, Player.BLUE, clock(game, 0), Menu([], 0), in_the_air(game), launching=()
    )

    ready = part(report, "READY AIRCRAFT")
    assert ready == [f"  {squadron.location.name}: SEAD 5 (+0)"]


def test_report_counts_who_cannot_fly_dead(game: Game) -> None:
    disband_all(game)
    squadron = blue_squadron(game, FlightType.STRIKE)
    for tasks, role in (
        ([FlightType.STRIKE, FlightType.DEAD], "strike"),
        ([FlightType.STRIKE], "strike but not DEAD"),
    ):
        equip(game, squadron, 5, *tasks)
        report = write_report(
            game, Player.BLUE, clock(game, 0), Menu([], 0), in_the_air(game), ()
        )
        ready = part(report, "READY AIRCRAFT")
        assert ready == [f"  {squadron.location.name}: {role} 5 (+0)"]


def test_report_has_no_empty_parts(game: Game) -> None:
    menu = Menu([MenuLine("N1", Verb.PLAN, "CAP X")], left_out=0)

    report = write_report(
        game, Player.BLUE, clock(game, 0), menu, in_the_air(game), launching=()
    )

    assert headings(report) == [
        "SIDE ",
        "BASES",
        "FRONTS",
        "READY AIRCRAFT",
        "REPLACEMENTS",
        "SUPPLY",
        "ENEMY AIR DEFENCES AND TARGETS",
        "MENU",
    ]
    assert part(report, "MENU") == ["  N1 CAP X"]


def test_replacements(game: Game) -> None:
    def told() -> list[str]:
        report = write_report(
            game,
            Player.BLUE,
            clock(game, 0),
            Menu([], left_out=0),
            in_the_air(game),
            launching=(),
        )
        return part(report, "REPLACEMENTS") if "REPLACEMENTS" in report else []

    replace_lost(game, Player.BLUE, clock(game, 0))
    assert told() == ["  8 an hour, 2 of 2 factories work"]
    fighters = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.location.name == "Bandar Abbas Intl" and s.owned_aircraft == 16
    )
    fighters.owned_aircraft = fighters.untasked_aircraft = 13
    assert told() == [
        "  8 an hour, 2 of 2 factories work | 3 aircraft missing | next: "
        f"{fighters.aircraft.display_name} at Bandar Abbas Intl about "
        f"{clock(game, 7.5):%H:%M}"
    ]
    game.live.cratered["Bandar Abbas Intl"] = datetime.max
    assert told() == [
        "  8 an hour, 2 of 2 factories work | 3 aircraft missing | next: none, "
        "their bases are closed, lost or full"
    ]
    game.settings.replacement_rate_blue = 0
    assert told() == []


def test_repairs(game: Game) -> None:
    def told(player: Player = Player.RED) -> list[str]:
        report = write_report(
            game,
            player,
            clock(game, war.minute),
            Menu([], left_out=0),
            in_the_air(game),
            launching=(),
        )
        return part(report, "REPAIRS") if "REPAIRS" in report else []

    def at(tgo: TheaterGroundObject) -> str:
        return f"{tgo.name} ({tgo.category}) at {tgo.control_point.name}"

    factory = target(game, "factory")
    ammo = next(t for t in targets(game, "ammo") if len(buildings(t)) > 1)
    fuel, spare = spare_targets(game)[:2]
    fuel.category, spare.category = "fuel", "oil"
    slow, blind, held, wiped, whole = build_sites(
        game, Player.RED, SA_2, SA_2, SA_2, SA_2, SA_2
    )
    war = War(game)
    war.at(0, Player.BLUE)
    assert told() == []

    # The crews take the first two; what falls later has to wait.
    war.hit(*factory.units, buildings(ammo)[0])
    count = len(buildings(ammo))
    crews = (
        f"  {at(factory)}: back about {clock(game, 120):%H:%M} | "
        f"{at(ammo)}: works, {count - 1} of {count} buildings left"
    )
    assert told() == [crews]

    war.at(1)
    lose(blind, AirDefence.p_19_s_125_sr)
    lose(blind, AirDefence.S_75M_Volhov, 1)
    lose(whole, AirDefence.SNR_75V)  # misses no launcher
    war.hit(*launchers(slow)[:2], *wiped.groups[0].units)
    launcher_line = (
        f"  launchers: {slow.name} 4 of 6, next about {clock(game, 61):%H:%M} | "
        f"{blind.name} lost a radar, gets none"
    )
    assert told() == [crews, launcher_line]

    war.hit(*fuel.units)
    minutes = round(turnaround(game, Player.RED) / timedelta(minutes=1))
    works = working(game, Player.RED, Industry.FUEL)
    total = works + 1
    assert minutes == round(30 + 45 / total)
    last = f"  aircraft need {minutes} min between flights, {works} of {total} fuel "
    last += f"targets {'works' if works == 1 else 'work'}"
    assert told() == [crews, f"  waiting for a crew: {at(fuel)}", launcher_line, last]
    # It is no business of the enemy's.
    assert told(Player.BLUE) == []


def repairs_told(war: War) -> list[str]:
    """The part on red's repairs at the war's time."""
    report = write_report(
        war.game,
        Player.RED,
        clock(war.game, war.minute),
        Menu([], left_out=0),
        in_the_air(war.game),
        launching=(),
    )
    return part(report, "REPAIRS") if "REPAIRS" in report else []


def test_repairs_leave_out_a_captured_target(game: Game) -> None:
    war = War(game)
    factory = target(game, "factory")
    war.hit(*factory.units)
    assert factory.name in repairs_told(war)[0]
    # The rule has not run since.
    factory.control_point.capture(game, GameUpdateEvents(), Player.BLUE)
    assert not any(factory.name in line for line in repairs_told(war))


def test_repairs_with_the_launcher_on_its_way(game: Game) -> None:
    [site] = build_sites(game, Player.RED, SA_2)
    war = War(game)
    war.launchers_come = False
    war.hit(launchers(site)[0])
    assert war.at(60)
    assert repairs_told(war) == [
        f"  launchers: {site.name} 5 of 6, next about {clock(game, 60):%H:%M}"
    ]


def test_repairs_held_back_by_the_enemy(game: Game) -> None:
    [site] = build_sites(game, Player.RED, SA_2)
    war = War(game)
    war.hit(launchers(site)[0])
    war.sky = [aircraft("E-1", EAGLE, site, 0, 10, 0)]
    war.at(90)
    assert repairs_told(war) == [
        f"  launchers: {site.name} 5 of 6, next when no enemy is near"
    ]


def test_report_tells_of_supply(saved_games: Path) -> None:
    game = supplies.a_game()
    supplies.begin(game)
    fulda = supplies.base(game, "Fulda")

    def told(minute: float, player: Player = Player.BLUE) -> list[str]:
        report = write_report(
            game, player, clock(game, minute), Menu([], 0), in_the_air(game), ()
        )
        if "SUPPLY" not in report:
            return []
        parts = headings(report)
        assert parts[parts.index("SUPPLY") + 1] == "ENEMY AIR DEFENCES AND TARGETS"
        return part(report, "SUPPLY")

    rate = "  24 vehicles an hour, 4 of 4 factories work"
    supplies.look(game, 0)
    assert told(0) == [rate], "nothing is missing"

    supplies.set_stock(game, fulda, 18)
    supplies.looks(game, 1, 25)
    [to_the_base] = supplies.convoys(game)
    supplies.die(game, fulda, 7)
    supplies.look(game, 26)
    [_, to_the_line] = supplies.convoys(game)
    # Half an hour, and a little more, from the end of the road, and from the battle
    # groups at 40 km.
    road = to_the_base.way
    near = LineString([(p.x, p.y) for p in road])
    at = near.interpolate(near.length - 20300)
    places = {
        to_the_base.name: road[0].new_in_same_map(at.x, at.y),
        to_the_line.name: supplies.on_front(game, 19.7),
    }
    supplies.look(game, 27, places)
    there = f"{clock(game, 57):%H:%M}"
    assert told(27) == [
        rate,
        "  Fulda: stock 11 of 30, front 23 of 30",
        f"  Blue Supply 1, 10 units, to Fulda about {there}",
        "  Blue Supply 2, 7 units, to the front with Bindersleben about " + there,
    ]
    assert told(27, Player.RED) == ["  24 vehicles an hour, 4 of 4 factories work"]
    enemy = write_report(
        game, Player.RED, clock(game, 27), Menu([], 0), in_the_air(game), ()
    )
    assert "  Convoy Blue Supply 1 to Fulda" in enemy.splitlines()
    assert (
        "  Convoy Blue Supply 2 from Fulda to its front with Bindersleben"
        in enemy.splitlines()
    )

    game.settings.vehicle_rate_blue = 0
    assert told(27)[0].startswith("  Fulda: ")
    # A side that never had an army gets nothing.
    game.war.army.groups_at_start[Player.RED] = 0
    assert told(27, Player.RED) == []


@pytest.mark.parametrize("player", [Player.BLUE, Player.RED])
def test_report_says_nothing_hidden(game: Game, player: Player) -> None:
    """The enemy's squadrons and flights are named nowhere, and change nothing."""
    menu = build_menu(game, player, clock(game, 0), launching=())

    def report() -> str:
        return write_report(
            game, player, clock(game, 0), menu, in_the_air(game, "E-1"), launching=()
        )

    before = report()
    enemy = game.coalition_for(player.opponent)
    squadron = next(
        s
        for s in enemy.air_wing.iter_squadrons()
        if s.untasked_aircraft >= 4
        and FlightType.BARCAP in s.auto_assignable_mission_types
    )
    launch(game, plan_by_hand(game, 1, squadron), "E")
    squadron.untasked_aircraft = 0
    squadron.begin_turnaround(2, clock(game, 30))

    assert report() == before
    own = {
        s.aircraft.display_name
        for s in game.coalition_for(player).air_wing.iter_squadrons()
    }
    for squadron in enemy.air_wing.iter_squadrons():
        assert squadron.name not in before
        if squadron.aircraft.display_name not in own:
            assert squadron.aircraft.display_name not in before


def test_schema(game: Game) -> None:
    menu = build_menu(game, Player.BLUE, clock(game, 0), launching=())

    schema = answer_schema(menu)

    parts = ["assessment", "plan", "orders"]
    assert schema["propertyOrdering"] == schema["required"] == parts
    assert list(schema["properties"]) == parts
    for name, limit in (("assessment", 200), ("plan", 300)):
        assert f"{limit} characters" in schema["properties"][name]["description"]
    orders = schema["properties"]["orders"]
    assert orders["maxItems"] == 8
    order = orders["items"]["properties"]
    assert order["id"]["enum"] == [line.id for line in menu.lines] != []
    assert order["size"]["enum"] == ["LIGHT", "NORMAL", "HEAVY"]


def test_system_text() -> None:
    text = system_text()
    assert text.startswith("You are the general of one side's air force")
    assert text == Path("resources/commander/orders.md").read_text(encoding="utf-8")


def test_system_text_tells_of_the_army() -> None:
    text = " ".join(system_text().split())
    assert "Your army moves by itself" not in text
    assert "Your staff commands the army" in text
    assert "advance from odds of 1.5" in text
    assert "from odds of 3 some drive for the enemy's base" in text
    assert "CAS at a front changes the odds" in text
    assert "You cannot order a group" in text


def test_system_text_tells_of_replacements() -> None:
    text = " ".join(system_text().split())
    assert "do not come back" not in text
    assert "Factory: fewer replacement aircraft" in text


def test_system_text_tells_of_repairs() -> None:
    text = " ".join(system_text().split())
    assert "Other STRIKE targets matter little now" not in text
    assert "what is destroyed comes back in time, but radars do not" in text
    assert "more slowly, at half the pace when all are down" in text


def test_system_text_tells_of_supply() -> None:
    text = " ".join(system_text().split())
    assert "Lost vehicles are replaced too: convoys bring new ones" in text
    assert "Factories make vehicles as well as aircraft" in text
    assert "without its ammo depots a base can keep fewer vehicles at its front" in text
    assert (
        "What a destroyed convoy carried is missed when it would have arrived: "
        "SUPPLY has the times of yours" in text
    )
    start = text.index("- Lost vehicles")
    told = text[start : text.index(" - ", start)]
    assert not any(c.isdigit() for c in told)


def test_system_text_tells_when_to_finish_a_site() -> None:
    text = " ".join(system_text().split())
    assert "FINISH sends a few attackers" in text and "cheaper than DEAD" in text


def test_system_text_tells_of_radars() -> None:
    text = " ".join(system_text().split())
    assert "Without a living track radar its launchers cannot shoot" in text
