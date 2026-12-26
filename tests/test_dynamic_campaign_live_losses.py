"""A dynamic campaign's live record: the name map, the mission marker and
which live mission is the campaign's own.

Begin Campaign's mission carries a hidden marker static; a live mission is
the campaign's when its snapshot names that static. The name map is the
mission's unit map, kept without pydcs so the game saves it. Entries of the
event log wait until their mission is decided.

The games are generated headless from a campaign shipped with Retribution,
created as the new game wizard does: the flag first, then `begin_turn_0`.
The campaign has scenery targets, circles and quads both.
"""

from __future__ import annotations

import io
import logging
import math
import os
import pickle
import pickletools
import subprocess
import sys
import uuid as uuidlib
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterator, Optional, cast

import dcs.terrain
import pytest
from dcs import Mission
from dcs.mapping import Point
from dcs.terrain.terrain import Terrain
from dcs.triggers import TriggerZone

from game import persistency
from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.commands import SpawnInfo, SpawnsView
from game.companionlink.eventlog import EventBatch, LogEntry, LogPos, LogRef
from game.companionlink.flightspawn import generate_flight_table
from game.companionlink.flightstatus import held
from game.companionlink.linkstatus import LinkStatus
from game.companionlink.livelosses import (
    REBUILT,
    apply_entries,
    begin_turnaround,
    finish_flight,
    settle,
)
from game.companionlink.liverecord import (
    MARKER_PREFIX,
    LiveRecord,
    MissionVerdict,
    PickUp,
    PickUpKind,
    SavedAt,
    companion_status,
    picked_up_note,
)
from game.companionlink.livestate import LiveStateContext
from game.companionlink.liveunitmap import LiveUnitMap, ZoneShape
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.dcs.groundunittype import GroundUnitType
from game.game import Game
from game.migrator import Migrator
from game.missiongenerator.companionmarker import add_mission_marker
from game.ground_forces.ai_ground_planner import reserve_armor_for
from game.missiongenerator.motorpoolpopulator import motorpools_at
from game.sim.missionsimulation import MissionSimulation
from game.sim.gameupdateevents import GameUpdateEvents
from game.squadrons import Pilot, Squadron
from game.squadrons.pilot import PilotStatus
from game.theater import (
    Airfield,
    Carrier,
    ControlPoint,
    Lha,
    OffMapSpawn,
    Player,
    TheaterUnit,
)
from game.transfers import CargoShip, Convoy, TransferOrder
from game.unitmap import FrontLineUnit, SceneryObjectMapping
from game.warcommander.army import BattleGroup, Duty, Move
from game.warcommander.convoys import Production, supply
from game.warcommander.industry import note_start
from game.warcommander.limit import ai_aircraft
from game.warcommander.staff import command, follow
from game.warcommander.tactics import Tactic, weight
from game.warcommander.ways import distance_to, point_at
from qt_ui.dialogs import planning_locked
from tests.conftest import (
    generate_starting_mission,
    new_game,
    plan_by_hand,
    save_and_load,
    squadrons,
)

CAMPAIGN = Path("resources/campaigns/golan_heights_lite.yaml")
#: Fulda and Schweinfurt, blue, have a front each with Bindersleben, red. Behind that
#: are Obermehler, 45 km by road and connected to nothing else, and Allstedt, 63 km,
#: which is connected to Merseburg.
FULDA_GAP = Path("resources/campaigns/fulda_gap_1985.yaml")


@dataclass
class Started:
    game: Game
    uuid: str
    sim: MissionSimulation
    miz: Path
    planned: Flight


@pytest.fixture(scope="module")
def started(saved_games: Path, tmp_path_factory: pytest.TempPathFactory) -> Started:
    """Begin Campaign's mission, with one flight planned by hand."""
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    planned = plan_by_hand(game, 2)
    game.pass_turn(no_action=True)
    uuid = game.live.new_marker()
    folder = tmp_path_factory.mktemp("mission")
    sim = generate_starting_mission(game, folder)
    assert sim.unit_map is not None
    game.live.written(LiveUnitMap.from_generation(sim.unit_map, game))
    return Started(game, uuid, sim, folder / "start.miz", planned)


def written_map(started: Started) -> LiveUnitMap:
    name_map = started.game.live.written_map
    assert name_map is not None
    return name_map


def snapshot(
    boot: str, session: int, *names: str, minute: int = 0, units: int = 0
) -> LiveSnapshot:
    """The mission's snapshot at its `minute`, one being taken every 10 s."""
    live = tuple(
        LiveUnit(f"u{i}", "g", "ground", "T-72", 1, 0, 0, 0, 0, 0, False, None)
        for i in range(units)
    )
    return LiveSnapshot(
        minute=6 * minute,
        boot=boot,
        session=session,
        model_time=60.0 * minute,
        units=live,
        size=0,
        names=frozenset(names),
    )


def entry(seq: int, boot: str, session: int) -> LogEntry:
    return LogEntry(seq, "dead", boot, session, unit=LogRef(f"unit {seq}"))


def test_starting_mission_has_marker_and_name_map(started: Started) -> None:
    mission = Mission()
    mission.load_file(str(started.miz))
    statics = [
        (group, unit)
        for coalition in mission.coalition.values()
        for country in coalition.countries.values()
        for group in country.static_group
        for unit in group.units
    ]
    markers = [
        (group, unit)
        for group, unit in statics
        if str(unit.name) == f"dcs-companion-mission|{started.uuid}"
    ]
    assert len(markers) == 1
    [(group, _)] = markers
    assert group.hidden
    assert group.hidden_on_planner
    assert within_bounds(group.units[0].position, mission.terrain)
    assert len([u for _, u in statics if str(u.name).startswith(MARKER_PREFIX)]) == 1

    name_map = written_map(started)
    assert name_map.theater_objects
    assert name_map.front_line_units
    assert any(
        cast(ZoneShape, m.trigger_zone).corners is None
        for m in name_map.scenery_objects.values()
    )
    assert any(
        cast(ZoneShape, m.trigger_zone).corners is not None
        for m in name_map.scenery_objects.values()
    )
    idle = [u for u in name_map.aircraft.values() if u.flight is not started.planned]
    assert not idle, "the airfields are clear"
    # The flight planned by hand keeps its pilots.
    planned = name_map.flight_units(started.planned)
    assert len(planned) == 2
    assert all(name_map.aircraft[n].pilot is not None for n in planned)


def within_bounds(position: Point, terrain: Terrain) -> bool:
    """Inside the terrain's bounds, whichever way round pydcs gives them."""
    b = terrain.bounds
    return min(b.top, b.bottom) < position.x < max(b.top, b.bottom) and min(
        b.left, b.right
    ) < position.y < max(b.left, b.right)


#: Every terrain pydcs ships; each makes itself with no arguments.
TERRAINS: list[Callable[[], Terrain]] = [
    t
    for t in vars(dcs.terrain).values()
    if isinstance(t, type) and issubclass(t, Terrain) and t is not Terrain
]
assert TERRAINS


@pytest.mark.parametrize("terrain_type", TERRAINS, ids=lambda t: t.__name__)
def test_marker_stands_inside_every_terrain(
    terrain_type: Callable[[], Terrain],
) -> None:
    terrain = terrain_type()
    mission = Mission(terrain)
    usa = mission.country("USA")
    game = SimpleNamespace(
        theater=SimpleNamespace(terrain=terrain),
        blue=SimpleNamespace(faction=SimpleNamespace(country=usa)),
    )

    add_mission_marker(mission, cast(Game, game), "uuid")

    [group] = usa.static_group
    assert str(group.units[0].name) == MARKER_PREFIX + "uuid"
    assert within_bounds(group.units[0].position, terrain)


#: The game's own objects, which the save already pickles; the name map may
#: point at them.
GAME_OBJECTS = (
    TheaterUnit,
    Flight,
    Pilot,
    ControlPoint,
    GroundUnitType,
    Convoy,
    CargoShip,
    TransferOrder,
)


#: The opcodes that push their string argument.
STRING_OPS = frozenset(
    {
        "STRING",
        "BINSTRING",
        "SHORT_BINSTRING",
        "UNICODE",
        "BINUNICODE",
        "SHORT_BINUNICODE",
        "BINUNICODE8",
    }
)


def pickled_modules(data: bytes) -> set[str]:
    """The module of every class or function the pickle names.

    `GLOBAL` (and `INST`) carries "module name" as its argument; `STACK_GLOBAL`
    takes the module and the name from the stack, pushed just before it, each
    a string opcode or, for a string the pickle has written before, a get from
    the memo. The memo is followed here as the unpickler follows it.
    """
    modules: set[str] = set()
    memo: dict[int, object] = {}
    top: object = None  # what the last opcode pushed
    strings: list[str] = []  # the strings pushed, in order
    for op, arg, _ in pickletools.genops(data):
        if op.name in ("FRAME", "PROTO"):
            continue
        if op.name == "MEMOIZE":
            memo[len(memo)] = top
            continue
        if op.name in ("PUT", "BINPUT", "LONG_BINPUT"):
            memo[cast(int, arg)] = top
            continue
        if op.name in STRING_OPS:
            top = arg
        elif op.name in ("GET", "BINGET", "LONG_BINGET"):
            top = memo[cast(int, arg)]
        else:
            top = None
        if op.name == "STACK_GLOBAL":
            modules.add(strings[-2])
        elif op.name in ("GLOBAL", "INST"):
            modules.add(str(arg).split(" ")[0])
        elif isinstance(top, str):
            strings.append(top)
    return modules


def test_name_map_pickles_without_pydcs(started: Started) -> None:
    name_map = written_map(started)

    data = pickle.dumps(name_map)

    for module in (b"dcs.mission", b"dcs.translation", b"dcs.unit\n"):
        assert module not in data
    modules = pickled_modules(data)
    # The map's own modules are found, a module named again read from the memo.
    assert {"game.companionlink.liveunitmap", "game.unitmap"} <= modules
    assert not {"dcs.mission", "dcs.translation", "dcs.unit"} & modules

    # The map's own objects hold nothing of pydcs; what it points at in the game
    # (a campaign's scenery unit keeps its pydcs trigger zone) the save already
    # pickles, from the game down (unpickled from the map up, the game would
    # be restored before its theater).
    game_objects: dict[int, Any] = {}

    class MapOnly(pickle.Pickler):
        def persistent_id(self, obj: Any) -> Any:
            if isinstance(obj, GAME_OBJECTS):
                game_objects[id(obj)] = obj
                return id(obj)
            return None

    class GameObjects(pickle.Unpickler):
        def persistent_load(self, pid: Any) -> Any:
            return game_objects[pid]

    out = io.BytesIO()
    MapOnly(out).dump(name_map)
    assert not {m for m in pickled_modules(out.getvalue()) if m.startswith("dcs")}
    out.seek(0)
    loaded = GameObjects(out).load()
    for field, value in vars(name_map).items():
        assert getattr(loaded, field).keys() == value.keys(), field


def test_scenery_found_by_position(started: Started) -> None:
    name_map = written_map(started)
    zones = [cast(ZoneShape, m.trigger_zone) for m in name_map.scenery_objects.values()]
    circles = [z for z in zones if z.corners is None]
    # A circle with no other zone near enough to answer for it.
    zone = next(
        z
        for z in circles
        if all(o is z or math.hypot(o.x - z.x, o.y - z.y) > 1000 for o in zones)
    )

    assert name_map.scenery_at(zone.x + 20, zone.y) == zone.name
    assert name_map.scenery_at(zone.x + 500, zone.y) is None

    quad = next(z for z in zones if z.corners is not None)
    assert name_map.scenery_at(quad.x, quad.y) == quad.name


def test_scenery_quad_edge_and_overlap(started: Started) -> None:
    """A quad holds the points on its edges; where a circle and a quad
    overlap, the quad answers, whichever the map lists first."""
    real = next(
        m
        for m in written_map(started).scenery_objects.values()
        if cast(ZoneShape, m.trigger_zone).corners is not None
    )
    real_quad = cast(ZoneShape, real.trigger_zone)
    assert real_quad.corners is not None
    corner_x, corner_y = real_quad.corners[0]
    assert written_map(started).scenery_at(corner_x, corner_y) == real_quad.name

    quad = ZoneShape("quad", 50, 50, 0, ((0, 0), (0, 100), (100, 100), (100, 0)))
    circle = ZoneShape("circle", 95, 50, 40)
    for zones in ((quad, circle), (circle, quad)):
        name_map = LiveUnitMap()
        for zone in zones:
            name_map.scenery_objects[zone.name] = SceneryObjectMapping(
                real.ground_unit, cast(TriggerZone, zone)
            )

        assert name_map.scenery_at(50, 0) == "quad"  # on an edge
        assert name_map.scenery_at(100, 30) == "quad"  # on the edge in the circle
        assert name_map.scenery_at(90, 50) == "quad"  # inside both
        assert name_map.scenery_at(120, 50) == "circle"  # the circle's alone
        assert name_map.scenery_at(50, -1) is None


def test_save_before_live_loads(saved_games: Path, tmp_path: Path) -> None:
    """A save from before `Game.live` loads with a fresh live record."""
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    del game.__dict__["live"]
    game.savepath = str(tmp_path / "old.retribution")
    assert persistency.save_game(game)

    loaded = persistency.load_game(game.savepath)
    assert loaded is not None
    Migrator(loaded, is_liberation=False)

    live = loaded.live
    assert isinstance(live, LiveRecord)
    assert live.marker is None
    assert live.cursor is None
    assert live.verdicts == {} and live.dead == set()
    assert not live.name_map.aircraft
    assert not live.following_own_mission


def test_missions_decided_by_marker(caplog: pytest.LogCaptureFixture) -> None:
    record = LiveRecord()
    uuid = record.new_marker()
    marker = MARKER_PREFIX + uuid

    assert record.decide(snapshot("boot-a", 1, marker, "Uzi 1-1")) is MissionVerdict.OWN
    assert record.decide(snapshot("boot-a", 2, "Uzi 1-1")) is MissionVerdict.FOREIGN
    assert (
        record.decide(snapshot("boot-a", 2, "Uzi 1-1", marker))
        is MissionVerdict.FOREIGN
    ), "a decided mission keeps its verdict"
    assert record.decide(snapshot("boot-b", 1, marker)) is MissionVerdict.OWN_AGAIN
    assert record.decide(snapshot("boot-a", 1, marker)) is MissionVerdict.OWN

    old = LiveRecord()  # a save from before the marker
    with caplog.at_level(logging.INFO):
        for session in (1, 2):
            verdict = old.decide(snapshot("boot-a", session, MARKER_PREFIX + "x"))
            assert verdict is MissionVerdict.FOREIGN
    told = "Live losses: this save has no mission marker; start a new dynamic campaign"
    assert caplog.text.count(told) == 1


def test_entries_wait_for_their_mission() -> None:
    """Review Focus 2: entries of a mission before its first snapshot wait."""
    record = LiveRecord()
    marker = MARKER_PREFIX + record.new_marker()
    record.written(LiveUnitMap())
    record.receive(EventBatch((), through=10))
    assert record.cursor == 10

    record.receive(EventBatch((entry(9, "b", 1), entry(11, "b", 1)), through=11))
    record.receive(EventBatch((entry(12, "b", 1), entry(13, "c", 1)), through=13))
    assert record.ready() == []
    assert record.cursor == 10

    assert record.decide(snapshot("b", 1, marker)) is MissionVerdict.OWN
    assert [e.seq for e in record.ready()] == [11, 12]  # 13's mission undecided
    assert record.cursor == 10
    record.applied(12)
    assert record.cursor == 12

    assert record.decide(snapshot("c", 1)) is MissionVerdict.FOREIGN
    assert record.ready() == []
    assert record.cursor == 13

    # A mission written later (a restore) takes over: the old one's entries
    # still waiting are dropped once the new one is accepted.
    record.receive(EventBatch((entry(14, "b", 1), entry(15, "d", 1)), through=15))
    new_marker = MARKER_PREFIX + record.new_marker()
    record.written(LiveUnitMap())
    assert record.decide(snapshot("d", 1, new_marker)) is MissionVerdict.OWN
    assert [e.seq for e in record.ready()] == [15]
    assert record.cursor == 14


def test_mission_ended_unseen_does_not_hold_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The 2026-11-29 case: a mission ran and ended between the save and its
    load (none of its snapshots seen, so never decided); once an entry of the
    mission followed comes after it, its entries are dropped, not waited for.
    A mission whose entries come after the followed one's still waits."""
    record = LiveRecord()
    marker = MARKER_PREFIX + record.new_marker()
    record.written(LiveUnitMap())
    record.receive(EventBatch((), through=10))
    record.receive(
        EventBatch(
            (entry(11, "b", 14), entry(12, "b", 14), entry(13, "b", 16)), through=13
        )
    )

    with caplog.at_level(logging.INFO):
        assert record.decide(snapshot("b", 16, marker)) is MissionVerdict.OWN
        assert [e.seq for e in record.ready()] == [13]
    assert record.cursor == 12
    assert record.verdict_of(("b", 14)) is MissionVerdict.UNSEEN
    assert (
        "Live losses: boot b, session 14 ended unseen; its entries dropped"
        in caplog.text
    )
    record.applied(13)

    record.receive(EventBatch((entry(14, "b", 17),), through=14))
    assert record.ready() == []
    assert record.cursor == 13 and record.has_held


def test_mission_ended_unseen_does_not_hold_a_replay(
    own_game: Game,
    mission_clock: Callable[[float], None],
    tmp_path: Path,
) -> None:
    """While a pick-up is awaited, a mission that ended unseen before the
    crashed save's mission is dropped, so the crash's entries are replayed."""
    game, _ = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    record.receive(
        EventBatch(
            (entry(11, "boot-z", 5), entry(12, "boot-a", 1), entry(13, "boot-a", 1)),
            through=13,
        )
    )
    assert record.awaiting_pickup

    assert record.replay_crashed(False, through=13)

    assert [e.seq for e in record.ready()] == [12, 13]
    assert record.verdict_of(("boot-z", 5)) is MissionVerdict.UNSEEN
    record.applied(13)
    assert not record.replaying


def test_cursor_never_passes_entries_handed_out() -> None:
    """A dropped entry after own ones waits until they are applied, so a save
    in between never moves the cursor past an entry not applied yet."""
    record = LiveRecord()
    marker = MARKER_PREFIX + record.new_marker()
    record.written(LiveUnitMap())
    record.receive(EventBatch((), through=10))
    record.decide(snapshot("own", 1, marker))
    record.decide(snapshot("other", 1))
    record.receive(
        EventBatch(
            (
                entry(11, "own", 1),
                entry(12, "own", 1),
                entry(13, "other", 1),
                entry(14, "own", 1),
                entry(15, "own", 1),
            ),
            through=15,
        )
    )

    assert [e.seq for e in record.ready()] == [11, 12]
    assert record.cursor == 10
    record.applied(12)
    assert [e.seq for e in record.ready()] == [14, 15]
    assert record.cursor == 13
    record.applied(15)
    assert record.cursor == 15

    record.receive(
        EventBatch(tuple(entry(s, "own", 1) for s in (16, 17, 18)), through=18)
    )
    assert [e.seq for e in record.ready(limit=2)] == [16, 17]
    record.applied(17)
    assert [e.seq for e in record.ready(limit=2)] == [18]


def test_lost_mission_is_not_followed() -> None:
    """Review Focus 5: only the campaign's own mission is followed."""
    record = LiveRecord()
    marker = MARKER_PREFIX + record.new_marker()
    followed = [record.following_own_mission]

    own = snapshot("a", 1, marker, minute=12, units=1234)
    record.decide(own)
    followed.append(record.following_own_mission)
    record.lose()
    followed.append(record.following_own_mission)
    assert record.decide(snapshot("a", 1, marker)) is MissionVerdict.OWN
    followed.append(record.following_own_mission)
    record.decide(snapshot("a", 2))
    followed.append(record.following_own_mission)
    # The campaign's mission loaded again from its start is not followed.
    record.decide(snapshot("b", 1, marker))
    followed.append(record.following_own_mission)
    assert followed == [False, True, False, True, False, False]

    foreign = snapshot("a", 2, minute=3, units=5)
    status = companion_status
    assert status(LinkStatus.WAITING, None, False, None) == "Companion: not running"
    assert (
        status(LinkStatus.REFUSED, own, False, MissionVerdict.OWN)
        == "Companion: refused (token)"
    )
    waiting = "Companion: waiting for a mission on the server"
    assert status(LinkStatus.LINKED, None, False, None) == waiting
    assert status(LinkStatus.RECEIVING, own, True, MissionVerdict.OWN) == waiting
    assert (
        status(LinkStatus.RECEIVING, foreign, False, MissionVerdict.FOREIGN)
        == "Companion: another mission is running; "
        "Continue to load the campaign's mission (the running mission ends)"
    )
    assert (
        status(LinkStatus.RECEIVING, own, False, MissionVerdict.OWN)
        == "DCS Companion time: 12 minutes"
    )
    first = snapshot("a", 1, marker, minute=1, units=1234)
    assert (
        status(LinkStatus.RECEIVING, first, False, MissionVerdict.OWN)
        == "DCS Companion time: 1 minute"
    )


def test_verdicts_kept_bounded() -> None:
    """The record keeps the newest missions' verdicts, the current one always."""
    record = LiveRecord()
    marker = MARKER_PREFIX + record.new_marker()
    for session in range(70):
        assert record.decide(snapshot("other", session)) is MissionVerdict.FOREIGN
    current = snapshot("own", 1, marker)
    assert record.decide(current) is MissionVerdict.OWN

    assert len(record.verdicts) == 64
    assert list(record.verdicts) == [("other", s) for s in range(7, 70)] + [("own", 1)]
    assert record.following_own_mission


def test_game_does_not_import_the_link() -> None:
    """Loading a game needs neither the link nor httpx."""
    env = dict(os.environ, PYTHONPATH=".")
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, game.game; print('game.companionlink.link' in sys.modules)",
        ],
        env=env,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "False"


@pytest.fixture
def own_game(started: Started) -> Game:
    """A copy of Begin Campaign's game, for a test that changes it; the
    module's game stays as the tests that only read it found it. A copy is
    not a loaded save: it awaits no pick-up."""
    game = cast(Game, pickle.loads(pickle.dumps(started.game)))
    game.live.end_pickup()
    return game


def test_record_survives_save_and_load(
    started: Started, own_game: Game, tmp_path: Path
) -> None:
    game = own_game
    record = game.live
    marker = MARKER_PREFIX + started.uuid
    record.decide(snapshot("boot", 7, marker))
    record.applied(42)
    record.dead.add("Uzi 1-1")
    record.receive(EventBatch((entry(43, "boot", 7),), through=43))
    assert record.following_own_mission
    game.savepath = str(tmp_path / "live.retribution")

    assert persistency.save_game(game)
    loaded = persistency.load_game(game.savepath)
    assert loaded is not None
    Migrator(loaded, is_liberation=False)

    live = loaded.live
    assert live.marker == started.uuid
    assert live.verdicts == record.verdicts
    assert live.cursor == 42
    assert live.dead == {"Uzi 1-1"}
    assert live.map_marker == started.uuid
    for field, value in vars(record.name_map).items():
        assert getattr(live.name_map, field).keys() == value.keys(), field
    assert live.ready() == []  # held entries are not saved; the link reads again
    # No mission is followed until a snapshot decides one again.
    assert not live.following_own_mission
    assert live.awaiting_pickup


# The pick-up: a loaded save follows the running mission only when it is the
# save's own, however long after the save; every other mission it knows is
# dropped.

STATUS_TIME = "DCS Companion time: 12 minutes"
CONTINUE = "; Continue to load the campaign's mission"
ANOTHER = f"Companion: another mission is running{CONTINUE} (the running mission ends)"
BRING_BACK = (
    "; Continue to bring the server back to this save (the running mission is lost)"
)


@pytest.fixture
def mission_clock() -> Iterator[Callable[[float], None]]:
    """Stands the mission clock at a model time; reset before and after."""
    LiveStateContext.set(None)

    def stand_at(model_time: float) -> None:
        clock = LiveStateContext.clock()
        sample = replace(
            snapshot("clock", 1),
            model_time=model_time,
            abs_time=datetime(2015, 6, 1, 8, 0),
        )
        clock.update(sample, 0.0)
        clock.hold(0.0)

    yield stand_at
    LiveStateContext.set(None)


def view(of: LiveSnapshot, model_time: float, *spawns: tuple[int, str]) -> SpawnsView:
    """The companion's spawns of the snapshot's mission, each (number, status)."""
    return SpawnsView(
        of.boot,
        of.session,
        model_time,
        tuple(
            SpawnInfo(number, f"Flight {number}", 2, status, None, ())
            for number, status in spawns
        ),
    )


def loaded_followed_at(
    game: Game,
    stand_at: Callable[[float], None],
    path: Path,
    model_time: float = 1000.0,
) -> tuple[Game, LiveSnapshot]:
    """The game following its mission `boot-a` at `model_time`, spawn `s-4`
    asked, saved and loaded again; the cursor at 10."""
    record = game.live
    a = snapshot("boot-a", 1, MARKER_PREFIX + str(record.marker))
    record.receive(EventBatch((), through=10))
    assert record.decide(a) is MissionVerdict.OWN
    record.spawn_asked(4)
    record.spawn_asked(2)
    stand_at(model_time)
    record.mark_saved(model_time)
    assert record.saved_at == SavedAt(("boot-a", 1), model_time, 4)
    return save_and_load(game, path), a


def load(path: Path) -> Game:
    """Opens the save at `path`, as opening a save does."""
    game = persistency.load_game(str(path))
    assert game is not None
    Migrator(game, is_liberation=False)
    return game


def test_mission_loaded_again_not_followed() -> None:
    record = LiveRecord()
    marker = MARKER_PREFIX + record.new_marker()
    record.written(LiveUnitMap())
    record.receive(EventBatch((), through=10))
    at = datetime(2015, 6, 1, 8, 0)
    a = replace(snapshot("a", 1, marker, minute=95), abs_time=at, packed=b"a")
    assert record.decide(a) is MissionVerdict.OWN
    assert record.keep(a)

    b = replace(snapshot("b", 1, marker, minute=96), abs_time=at, packed=b"b")
    record.receive(EventBatch((entry(11, "b", 1), entry(12, "b", 1)), through=12))
    assert record.decide(b) is MissionVerdict.OWN_AGAIN
    assert not record.following_own_mission
    b_later = replace(b, abs_time=datetime(2015, 6, 1, 10, 0))
    assert not record.keep(b_later), "not even past the tick's time"
    assert record.tick is not None and record.tick.boot == "a"
    assert record.ready() == []
    assert record.cursor == 12 and not record.has_held
    assert (
        companion_status(LinkStatus.RECEIVING, b, False, record.current_verdict)
        == "Companion: the campaign's mission was loaded again from its start; "
        "Continue to load it as it stood"
    )


def test_pickup_followed_at_save(
    own_game: Game,
    mission_clock: Callable[[float], None],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    assert game.live.awaiting_pickup
    assert record.saved_at == SavedAt(("boot-a", 1), 1000.0, 4)
    record.receive(EventBatch((entry(11, "boot-a", 1), entry(12, "boot-a", 1)), 12))
    assert record.ready() == []
    assert not game.live.following_own_mission

    with caplog.at_level(logging.INFO):
        picked = record.pick_up(a, view(a, 1290.0, (4, "spawned"), (5, "failed")))

    assert picked == PickUp(True, PickUpKind.SAME, 290.0)
    assert picked.picked
    assert not record.awaiting_pickup
    assert record.decide(a) is MissionVerdict.OWN
    record.end_check(None)
    assert record.following_own_mission
    assert [e.seq for e in record.ready()] == [11, 12]
    assert "Pick-up: checking boot boot-a session 1, 290 s after the save" in (
        caplog.text
    )


def test_pickup_half_an_hour_later(
    own_game: Game,
    mission_clock: Callable[[float], None],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No time limit: the save's mission, half an hour on, is picked up; its
    entries since the save are handed out while the check runs, and nothing
    is followed until the check ends."""
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    record.receive(EventBatch((entry(11, "boot-a", 1), entry(12, "boot-a", 1)), 12))

    with caplog.at_level(logging.INFO):
        picked = record.pick_up(a, view(a, 2800.0, (4, "spawned")))

    assert picked == PickUp(True, PickUpKind.SAME, 1800.0)
    assert record.checking
    assert record.decide(a) is MissionVerdict.OWN
    assert not record.following_own_mission, "checking"
    timed = replace(a, abs_time=datetime(2015, 6, 1, 9, 0), packed=b"a")
    assert not record.keep(timed), "no tick kept while checking"
    assert [e.seq for e in record.ready()] == [11, 12]
    assert record.replayed == 2
    assert "Pick-up: checking boot boot-a session 1, 1800 s after the save" in (
        caplog.text
    )

    record.end_check(None)
    assert (record.checking, record.following_own_mission) == (False, True)


def test_pickup_saved_while_link_lost(own_game: Game, tmp_path: Path) -> None:
    """A save made while the link was lost does not know the mission it
    stood in; the mission it holds followed, still running, is picked up,
    its time counted past the tick's."""
    record = own_game.live
    a = replace(
        snapshot("boot-a", 1, MARKER_PREFIX + str(record.marker)),
        model_time=900.0,
        abs_time=datetime(2015, 6, 1, 8, 15),
        packed=b"a",
    )
    record.receive(EventBatch((), through=10))
    assert record.decide(a) is MissionVerdict.OWN
    assert record.keep(a)
    record.lose()
    record.mark_saved(None)
    assert record.saved_at.mission is None
    loaded = save_and_load(own_game, tmp_path / "lost.retribution").live
    loaded.receive(EventBatch((entry(11, "boot-a", 1), entry(12, "boot-a", 1)), 12))

    picked = loaded.pick_up(a, view(a, 2700.0))

    assert picked == PickUp(True, PickUpKind.SAME, 1800.0)
    assert loaded.verdict_of(("boot-a", 1)) is MissionVerdict.OWN
    assert [e.seq for e in loaded.ready()] == [11, 12]
    other = replace(a, session=2)
    assert loaded.pick_up(other, view(other, 60.0)).kind is PickUpKind.LOADED_AGAIN


def test_pickup_spawn_after_save_does_not_refuse(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    """A spawn the save does not know no longer refuses the pick-up: the
    check after the replay deals with it."""
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")

    picked = game.live.pick_up(a, view(a, 1290.0, (4, "spawned"), (5, "spawned")))

    assert picked.kind is PickUpKind.SAME


def test_other_mission_running_drops_saved_mission(
    own_game: Game,
    mission_clock: Callable[[float], None],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The 2026-11-28 case: the save is opened while a later mission runs
    (a Continue of the same save); the save's own mission's entries after
    the save are dropped, none applied."""
    game, _ = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    record.receive(
        EventBatch(tuple(entry(s, "boot-a", 1) for s in (11, 12, 13, 14)), through=14)
    )
    b = snapshot("boot-a", 2, MARKER_PREFIX + "a-later-mission", minute=12)

    with caplog.at_level(logging.INFO):
        other = record.pick_up(b, view(b, 300.0))

    assert other == PickUp(True, PickUpKind.DIFFERENT, 0.0)
    assert not other.picked
    assert record.ready() == []
    assert record.cursor == 14 and not record.has_held
    assert record.verdict_of(("boot-a", 1)) is MissionVerdict.MOVED_ON
    assert "Pick-up: another mission is running" in caplog.text
    assert record.decide(b) is MissionVerdict.FOREIGN
    assert not record.following_own_mission
    assert (
        companion_status(LinkStatus.RECEIVING, b, False, record.current_verdict)
        == ANOTHER
    )


def test_pickup_loaded_again(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    """The save's mission file loaded again from its start: a new session
    with the followed marker; not picked up, the save's own mission dropped."""
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    again = replace(a, session=2)

    loaded_again = record.pick_up(again, view(again, 60.0))

    assert loaded_again == PickUp(True, PickUpKind.LOADED_AGAIN, 0.0)
    assert record.verdict_of(("boot-a", 1)) is MissionVerdict.MOVED_ON
    assert record.decide(again) is MissionVerdict.OWN_AGAIN
    assert not record.following_own_mission


def test_campaign_id_survives_save(own_game: Game, tmp_path: Path) -> None:
    campaign = own_game.live.campaign
    assert str(uuidlib.UUID(campaign)) == campaign

    loaded = save_and_load(own_game, tmp_path / "c.retribution")

    assert loaded.live.campaign == campaign
    assert LiveRecord().campaign != campaign


def test_pickup_written_not_followed(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    """Retribution closed while Begin's or Continue's mission loaded: the
    mission carries the newest marker, never followed; its clock counts from
    0, with no limit."""
    record = own_game.live
    assert record.marker is not None and record.map_marker != record.marker
    path = tmp_path / "w.retribution"
    first = save_and_load(own_game, path).live
    assert first.saved_at.mission is None
    n = snapshot("boot-n", 1, MARKER_PREFIX + record.marker)

    assert first.pick_up(n, view(n, 200.0)) == PickUp(True, PickUpKind.SAME, 200.0)
    assert first.decide(n) is MissionVerdict.OWN
    first.end_check(None)
    assert first.following_own_mission

    second = load(path).live
    picked = second.pick_up(n, view(n, 3000.0))
    assert picked == PickUp(True, PickUpKind.SAME, 3000.0)
    assert second.decide(n) is MissionVerdict.OWN


def test_pickup_other_mission(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    game, _ = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    c = snapshot("boot-c", 1, "Uzi 1-1", minute=12)

    refused = record.pick_up(c, view(c, 10.0))

    assert refused == PickUp(True, PickUpKind.DIFFERENT, 0.0)
    assert not record.awaiting_pickup
    assert record.decide(c) is MissionVerdict.FOREIGN
    assert (
        companion_status(LinkStatus.RECEIVING, c, False, record.current_verdict)
        == ANOTHER
    )


def test_pickup_view_of_another_mission_undecided(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    """Review Focus 3: the spawns describe another mission than the snapshot
    (the mission changed between the two): nothing decided, the gate stays."""
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    b = snapshot("boot-b", 1)
    record.receive(EventBatch((entry(11, "boot-a", 1),), through=11))

    undecided = record.pick_up(a, view(b, 1010.0))

    assert undecided == PickUp(False, None, 0.0)
    assert record.awaiting_pickup
    assert record.verdict_of(("boot-a", 1)) is MissionVerdict.OWN
    assert record.ready() == [] and record.has_held
    assert record.pick_up(a, view(a, 1010.0)).picked
    assert record.decide(a) is MissionVerdict.OWN
    assert [e.seq for e in record.ready()] == [11]


def test_save_while_awaiting_keeps_saved_at(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    """Review Focus 4: a save while the pick-up is awaited or after it refused
    keeps where the save stood, so loading it again gives the same answer."""
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    stood = SavedAt(("boot-a", 1), 1000.0, 4)
    record.spawn_asked(9)

    record.mark_saved(5.0)
    assert record.saved_at == stood
    mission_clock(5.0)
    awaiting = save_and_load(game, tmp_path / "b.retribution")
    record = awaiting.live
    assert record.saved_at == stood

    c = snapshot("boot-c", 1, "Uzi 1-1", minute=12)
    assert record.pick_up(c, view(c, 10.0)).kind is PickUpKind.DIFFERENT
    assert record.decide(c) is MissionVerdict.FOREIGN
    record.mark_saved(5.0)
    assert record.saved_at == stood
    # The refused game saved (save_game marks it too) and loaded again: it
    # holds the save's mission MOVED_ON and still knows where it stood.
    refused_save = save_and_load(awaiting, tmp_path / "c.retribution")
    again = refused_save.live
    assert again.saved_at == stood
    assert again.verdict_of(("boot-a", 1)) is MissionVerdict.MOVED_ON

    assert again.pick_up(c, view(c, 20.0)).kind is PickUpKind.DIFFERENT
    # The save's mission running after all is picked up: its MOVED_ON is
    # this earlier load's, not the save's answer.
    later = load(tmp_path / "c.retribution").live
    assert later.pick_up(a, view(a, 1400.0)) == PickUp(True, PickUpKind.SAME, 400.0)
    assert later.decide(a) is MissionVerdict.OWN


def test_entries_wait_for_pickup(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    """Review Focus 1: the save's verdict for its mission is OWN, but nothing
    of it is applied before the pick-up decides; when another mission runs,
    its entries are dropped."""
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    assert record.verdict_of(("boot-a", 1)) is MissionVerdict.OWN
    record.receive(
        EventBatch(tuple(entry(s, "boot-a", 1) for s in (11, 12, 13)), through=13)
    )
    assert record.ready() == []
    assert record.decide(a) is MissionVerdict.OWN
    assert record.ready() == []
    assert not record.following_own_mission
    timed = replace(a, abs_time=datetime(2015, 6, 1, 9, 0), packed=b"a")
    assert not record.keep(timed)

    c = snapshot("boot-c", 1, "Uzi 1-1", minute=12)
    assert not record.pick_up(c, view(c, 10.0)).picked

    assert record.ready() == []
    assert record.cursor == 13 and not record.has_held


# The planning lock: after a dynamic save is loaded, no package or flight is
# created or edited until a snapshot of the campaign's own mission is
# followed; once open, it stays open for the session.


def test_planning_locked_after_load(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    game, a = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    assert planning_locked(game)

    assert game.live.pick_up(a, view(a, 1010.0, (4, "spawned"))).picked
    assert planning_locked(game), "picked up, not followed yet"
    assert game.live.decide(a) is MissionVerdict.OWN
    assert planning_locked(game), "the check runs"
    game.live.end_check(None)

    assert not planning_locked(game)


def test_planning_opens_with_own_mission_only(
    own_game: Game, mission_clock: Callable[[float], None], tmp_path: Path
) -> None:
    """Review Focus 5: the loaded save's first snapshot is another mission;
    the lock holds until the campaign's own is followed (Continue's), and a
    lost link later does not lock it again."""
    game, _ = loaded_followed_at(own_game, mission_clock, tmp_path / "a.retribution")
    record = game.live
    c = snapshot("boot-c", 1, "Uzi 1-1", minute=12)
    assert not record.pick_up(c, view(c, 10.0)).picked
    assert record.decide(c) is MissionVerdict.FOREIGN
    assert planning_locked(game)

    n = snapshot("boot-n", 1, MARKER_PREFIX + record.new_marker())
    assert record.decide(n) is MissionVerdict.OWN
    assert not planning_locked(game)

    record.lose()
    assert not planning_locked(game)
    assert record.decide(snapshot("boot-d", 1)) is MissionVerdict.FOREIGN
    assert not record.following_own_mission
    assert not planning_locked(game)


def test_normal_campaign_never_locked(saved_games: Path, tmp_path: Path) -> None:
    game = new_game(dynamic=False, squadrons_start_full=True, campaign_file=CAMPAIGN)
    game.pass_turn(no_action=True)
    assert game.turn == 1

    loaded = save_and_load(game, tmp_path / "normal.retribution")

    assert not planning_locked(loaded)


def test_dynamic_mission_path(saved_games: Path) -> None:
    at = datetime(2026, 11, 24, 21, 30)
    missions = saved_games / "Missions"

    first = persistency.dynamic_mission_path(at)
    assert first == missions / "retribution_dynamic_20261124_2130.miz"
    missions.mkdir(exist_ok=True)
    first.write_bytes(b"")
    second = persistency.dynamic_mission_path(at)
    assert second == missions / "retribution_dynamic_20261124_2130_2.miz"
    second.write_bytes(b"")
    assert persistency.dynamic_mission_path(at) == (
        missions / "retribution_dynamic_20261124_2130_3.miz"
    )


def test_status_lines() -> None:
    own = snapshot("a", 1, minute=12)
    one = snapshot("a", 1, minute=1)
    file = "retribution_dynamic_20261124_2130.miz"
    status = companion_status
    receiving = LinkStatus.RECEIVING
    OWN, MOVED_ON = MissionVerdict.OWN, MissionVerdict.MOVED_ON

    assert (
        status(receiving, own, False, OWN, loading=file)
        == f"Companion: loading {file} on the server…"
    )
    assert (
        status(LinkStatus.LINKED, None, False, None, load_failed=file)
        == f"Companion: {file} was not loaded on the server; Continue to try again"
    )
    assert (
        status(receiving, own, False, OWN, note=picked_up_note(239.0))
        == f"{STATUS_TIME}\nPicked up the running mission, 3 minutes after the save"
    )
    assert (
        status(receiving, one, False, OWN, note=picked_up_note(60.0))
        == "DCS Companion time: 1 minute\n"
        "Picked up the running mission, 1 minute after the save"
    )
    assert picked_up_note(59.0) == (
        "Picked up the running mission, 0 minutes after the save"
    )
    assert (
        status(receiving, own, False, OWN, note=picked_up_note(1800.0, 2))
        == f"{STATUS_TIME}\nPicked up the running mission, 30 minutes after the "
        "save\n2 overdue flights deleted"
    )
    newer = f"\nThe server's mission matches {file}; open it to carry on from there"
    for reason in (
        "the server's mission has 1 flights this save never planned",
        "the server's mission lost 2 flights this save holds in the air, "
        "with no record of them",
    ):
        assert (
            status(receiving, own, False, MOVED_ON, reason=reason)
            == f"Companion: {reason}{BRING_BACK}"
        )
        assert (
            status(receiving, own, False, MOVED_ON, reason=reason, matching=file)
            == f"Companion: {reason}{BRING_BACK}{newer}"
        )
    assert status(receiving, own, False, MissionVerdict.FOREIGN) == ANOTHER
    assert (
        status(receiving, own, False, MissionVerdict.FOREIGN, matching=file)
        == f"{ANOTHER}{newer}"
    )
    again = (
        "Companion: the campaign's mission was loaded again from its start; "
        "Continue to load it as it stood"
    )
    assert status(receiving, own, False, MissionVerdict.OWN_AGAIN) == again
    assert (
        status(receiving, own, False, MissionVerdict.OWN_AGAIN, matching=file)
        == f"{again}{newer}"
    )
    assert status(receiving, own, False, OWN, matching=file) == STATUS_TIME
    assert (
        status(receiving, own, False, None, awaiting=True)
        == "Companion: waiting for the command port to check the running mission"
    )
    assert status(receiving, own, False, OWN) == STATUS_TIME


# Losses applied: entries of the campaign's own mission, applied as a turn
# applies a mission's results. Each test mutates its game, so each makes one.

BOOT, SESSION = "boot", 1


@dataclass
class Live:
    game: Game
    flight: Flight  # launched, as "LIVE 1-1" and "LIVE 1-2"


@pytest.fixture
def live(saved_games: Path, tmp_path: Path) -> Live:
    """Begin Campaign's mission accepted, a flight planned since launched."""
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    game.pass_turn(no_action=True)
    uuid = game.live.new_marker()
    sim = generate_starting_mission(game, tmp_path)
    assert sim.unit_map is not None
    game.live.written(LiveUnitMap.from_generation(sim.unit_map, game))
    verdict = game.live.decide(snapshot(BOOT, SESSION, MARKER_PREFIX + uuid))
    assert verdict is MissionVerdict.OWN
    flight = plan_by_hand(game, 2)
    flight.launched = True
    flight.live_group_name = "LIVE 1"
    game.live.name_map.add_launched(flight, ["LIVE 1-1", "LIVE 1-2"])
    return Live(game, flight)


def log(
    seq: int,
    kind: str,
    name: str = "",
    other: str = "",
    *,
    category: str = "",
    type: str = "",
    player: str = "",
    place: str = "",
    side: int | None = None,
    pos: LogPos | None = None,
) -> LogEntry:
    return LogEntry(
        seq,
        kind,
        BOOT,
        SESSION,
        unit=LogRef(name, type, None, category, "", player) if name else None,
        other=LogRef(other) if other else None,
        place=place,
        side=side,
        pos=pos,
    )


def tgo_units(game: Game) -> list[tuple[str, TheaterUnit]]:
    return [
        (name, m.theater_unit) for name, m in game.live.name_map.theater_objects.items()
    ]


def ato_flights(game: Game, player: Player) -> list[Flight]:
    ato = game.coalition_for(player).ato
    return [f for p in ato.packages for f in p.flights]


def test_tgo_unit_killed(live: Live) -> None:
    name, unit = next((n, u) for n, u in tgo_units(live.game) if u.alive)

    batch = apply_entries(live.game, [log(1, "dead", name, category="ground")])

    assert unit.alive is False
    assert unit.ground_object in batch.events.updated_tgos
    assert batch.dead == [name]
    assert batch.entries == 1


def test_repeated_deaths_count_once_across_reload(live: Live, tmp_path: Path) -> None:
    """Review Focus 1: one death told three times costs one aircraft, one pilot."""
    squadron = live.flight.squadron
    owned, destroyed = squadron.owned_aircraft, squadron.destroyed_aircraft

    apply_entries(live.game, [log(1, "dead", "LIVE 1-1", category="plane")])
    live.game.savepath = str(tmp_path / "live.retribution")
    assert persistency.save_game(live.game)
    game = persistency.load_game(live.game.savepath)
    assert game is not None
    Migrator(game, is_liberation=False)
    apply_entries(game, [log(2, "crash", "LIVE 1-1", category="plane")])
    # The killer is not a loss; only its victim.
    apply_entries(game, [log(3, "kill", "LIVE 1-2", "LIVE 1-1")])

    [flight] = [f for f in ato_flights(game, Player.BLUE) if f.id == live.flight.id]
    squadron = flight.squadron
    assert squadron.owned_aircraft == owned - 1
    assert squadron.destroyed_aircraft == destroyed + 1
    first, *rest = [p for p in flight.roster.iter_pilots() if p is not None]
    assert first.status is PilotStatus.Dead
    assert [p.status for p in rest] == [PilotStatus.Active]
    assert [p for p in squadron.current_roster if not p.alive] == [first]


def test_flight_finished_when_rest_landed(live: Live) -> None:
    game, flight = live.game, live.flight
    squadron = flight.squadron
    package = flight.package

    batch = apply_entries(
        game,
        [
            log(1, "dead", "LIVE 1-1", category="plane"),
            log(2, "land", "LIVE 1-2", category="plane", place="Ramat David"),
        ],
    )

    assert batch.finished == [flight]
    assert squadron in batch.squadrons
    assert flight in package.flights, "returned, not removed"
    finish_flight(flight)
    settle(game, batch)
    assert flight not in ato_flights(game, Player.BLUE)
    assert package not in game.blue.ato.packages
    held = sum(
        f.count for f in ato_flights(game, Player.BLUE) if f.squadron is squadron
    )
    assert squadron.untasked_aircraft == squadron.owned_aircraft - held


def test_dead_player_frees_no_ai_place(live: Live) -> None:
    game = live.game
    flight = plan_by_hand(game, 4)
    first = flight.roster.pilot_at(0)
    assert first is not None
    first.player = True
    flight.launched = True
    names = [f"LIVE 2-{n}" for n in range(1, 5)]
    game.live.name_map.add_launched(flight, names)
    squadron = flight.squadron
    free = squadron.untasked_aircraft

    def lose(seq: int, name: str) -> tuple[int, int]:
        settle(game, apply_entries(game, [log(seq, "dead", name, category="plane")]))
        return ai_aircraft(flight.package), squadron.untasked_aircraft

    assert ai_aircraft(flight.package) == 3
    assert lose(1, names[0]) == (3, free)
    assert lose(2, names[1]) == (2, free)
    assert lose(3, names[1]) == (2, free)


def test_turnaround_grows_without_fuel(live: Live) -> None:
    """30 minutes with all fuel targets, 75 with none, fixed when the flight ends."""
    game = live.game
    # Two are the map's; whether there are others is random.
    one, other, *rest = [
        tgo
        for cp in game.theater.control_points_for(Player.BLUE)
        for tgo in cp.connected_objectives
        if tgo.category in ("fuel", "oil", "derrick")
    ]
    for tgo in rest:
        for unit in tgo.units:
            unit.alive = False
    note_start(game, Player.BLUE)
    ended = datetime(2015, 6, 1, 8, 0)

    def turnaround_of(number: int) -> Flight:
        """A flight of one that came home and ended."""
        flight = plan_by_hand(game, 1)
        flight.launched = True
        name = f"HOME {number}-1"
        game.live.name_map.add_launched(flight, [name])
        apply_entries(game, [log(number, "land", name, category="plane")])
        begin_turnaround(game, flight, ended)
        return flight

    flights = [turnaround_of(1)]
    for number, tgo in enumerate((one, other), start=2):
        for unit in tgo.units:
            unit.alive = False
        flights.append(turnaround_of(number))
    assert [f.turned_around_at for f in flights] == [
        ended + timedelta(minutes=minutes) for minutes in (30, 52.5, 75)
    ]


def test_relaunch_replaces_names(live: Live) -> None:
    game, flight = live.game, live.flight
    name_map = game.live.name_map

    name_map.add_launched(flight, ["LIVE 2-1", "LIVE 2-2"])

    assert name_map.flight_units(flight) == ["LIVE 2-1", "LIVE 2-2"]
    assert "LIVE 1-1" not in name_map.aircraft
    assert "LIVE 1-2" not in name_map.aircraft


def test_finished_flight_landed_aircraft_holds_no_pilot(live: Live) -> None:
    game, flight = live.game, live.flight
    squadron = flight.squadron
    name_map = game.live.name_map
    lead, wing = (
        name_map.aircraft["LIVE 1-1"].pilot,
        name_map.aircraft["LIVE 1-2"].pilot,
    )
    assert lead is not None and wing is not None
    batch = apply_entries(
        game,
        [
            log(1, "dead", "LIVE 1-1", category="plane"),
            log(2, "land", "LIVE 1-2", category="plane", place="Ramat David"),
        ],
    )
    assert batch.finished == [flight]
    finish_flight(flight)
    settle(game, batch)
    owned = squadron.owned_aircraft

    # Destroyed on the ramp after its flight went home.
    settle(game, apply_entries(game, [log(3, "dead", "LIVE 1-2", category="plane")]))

    assert squadron.owned_aircraft == owned - 1
    assert wing.alive
    assert [p for p in squadron.current_roster if not p.alive] == [lead]


def isolated_circle(game: Game) -> ZoneShape:
    zones = [
        cast(ZoneShape, m.trigger_zone)
        for m in game.live.name_map.scenery_objects.values()
    ]
    return next(
        z
        for z in zones
        if z.corners is None
        and all(o is z or math.hypot(o.x - z.x, o.y - z.y) > 1000 for o in zones)
    )


def test_scenery_death_by_position(live: Live) -> None:
    game = live.game
    zone = isolated_circle(game)
    scenery = game.live.name_map.scenery_objects[zone.name].ground_unit
    alive = scenery.alive

    batch = apply_entries(
        game,
        [
            log(
                1,
                "dead",
                "123456",
                category="scenery",
                pos=LogPos(zone.x + 10, zone.y, 0),
            )
        ],
    )

    assert (alive, scenery.alive) == (True, False)
    assert batch.dead == [zone.name]


def anti_air_unit(game: Game) -> tuple[str, TheaterUnit]:
    """A living vehicle of an air-defence site."""
    return next(
        (n, u)
        for n, u in tgo_units(game)
        if u.alive and u.is_vehicle and u.is_anti_air and u.ground_object.is_iads
    )


def lives(unit: TheaterUnit) -> bool:
    return unit.alive  # a call, so that mypy does not take it for unchanged


def test_repaired_unit_lives(live: Live) -> None:
    game = live.game
    name, unit = anti_air_unit(game)
    site = unit.ground_object
    reach = site.max_threat_range()
    alive = site.alive_unit_count
    apply_entries(game, [log(1, "kill", "Enemy 1-1", name)])
    assert not lives(unit) and name in game.live.killers

    batch = apply_entries(game, [log(2, "repaired", name, category="ground")])

    assert lives(unit)
    assert name not in game.live.dead and name not in game.live.killers
    assert batch.revived == [name] and batch.dead == []
    assert batch.threat_changed
    assert site in batch.events.updated_tgos
    assert (site.max_threat_range(), site.alive_unit_count) == (reach, alive)

    batch = apply_entries(game, [log(3, "dead", name, category="ground")])

    assert not lives(unit)
    assert batch.dead == [name] and batch.revived == []


def test_repaired_and_destroyed_in_one_batch(live: Live) -> None:
    game = live.game
    name, unit = anti_air_unit(game)

    batch = apply_entries(
        game,
        [
            log(1, "kill", "Enemy 1-1", name),
            log(2, "repaired", name, category="ground"),
            log(3, "kill", "Enemy 2-1", name),
        ],
    )

    assert not lives(unit)
    assert batch.dead == [name] and batch.revived == []
    assert game.live.dead == {name}
    assert game.live.killers == {name: "Enemy 2-1"}

    # The unit was dead before the batch, and is at its end.
    batch = apply_entries(
        game,
        [
            log(4, "repaired", name, category="ground"),
            log(5, "dead", name, category="ground"),
        ],
    )

    assert not lives(unit)
    assert batch.dead == [name] and batch.revived == []
    assert game.live.killers == {}


def test_death_and_repair_in_one_batch(live: Live) -> None:
    game = live.game
    name, unit = anti_air_unit(game)

    batch = apply_entries(
        game,
        [
            log(1, "kill", "Enemy 1-1", name),
            log(2, "repaired", name, category="ground"),
        ],
    )

    assert lives(unit)
    assert batch.dead == [] and batch.revived == [name]
    assert game.live.dead == set() and game.live.killers == {}

    # Dead before the batch, back, dead and back again.
    apply_entries(game, [log(3, "dead", name)])
    batch = apply_entries(
        game,
        [
            log(4, "repaired", name),
            log(5, "dead", name),
            log(6, "repaired", name),
        ],
    )

    assert lives(unit)
    assert batch.dead == [] and batch.revived == [name]


def test_repair_of_a_unit_the_mission_was_written_without(
    live: Live, tmp_path: Path
) -> None:
    """A launcher dead when Continue writes the next mission is not in it, nor in
    its name map; repaired there, it lives, and can be lost again."""
    game = live.game
    name, unit = anti_air_unit(game)
    apply_entries(game, [log(1, "dead", name)])
    uuid = game.live.new_marker()
    sim = generate_starting_mission(game, tmp_path)
    assert sim.unit_map is not None
    game.live.written(LiveUnitMap.from_generation(sim.unit_map, game))
    game.live.decide(snapshot(BOOT, 2, MARKER_PREFIX + uuid))
    assert name not in game.live.name_map.theater_objects

    batch = apply_entries(game, [log(2, "repaired", name, category="ground")])

    assert lives(unit) and batch.revived == [name]

    batch = apply_entries(game, [log(3, "dead", name, category="ground")])

    assert not lives(unit) and batch.dead == [name]


def test_building_on_rubble(live: Live) -> None:
    game = live.game
    zone = isolated_circle(game)
    scenery = game.live.name_map.scenery_objects[zone.name].ground_unit
    pos = LogPos(zone.x, zone.y, 0)
    apply_entries(game, [log(1, "dead", "123456", category="scenery", pos=pos)])
    assert not lives(scenery)
    static = REBUILT + zone.name
    wrecks = list(game.get_destroyed_units())

    batch = apply_entries(game, [log(2, "repaired", static, category="static")])

    assert lives(scenery)
    assert batch.revived == [zone.name] and game.live.dead == set()

    batch = apply_entries(
        game,
        [log(3, "dead", static, category="static", type="Tech combine", pos=pos)],
    )

    assert not lives(scenery)
    assert batch.dead == [zone.name]
    # A later mission has the map's building there, so no wreck of this one.
    assert game.get_destroyed_units() == wrecks


def test_only_the_new_building_dies_after_a_rebuild(live: Live, tmp_path: Path) -> None:
    """The rubble's zone holds other map objects too; their deaths are not the new
    building's."""
    zone = isolated_circle(live.game)

    def building(game: Game) -> TheaterUnit:
        return game.live.name_map.scenery_objects[zone.name].ground_unit

    def map_object(seq: int) -> LogEntry:
        pos = LogPos(zone.x + 10, zone.y, 0)
        return log(seq, "dead", str(seq), category="scenery", pos=pos)

    def static(seq: int, kind: str) -> LogEntry:
        return log(seq, kind, REBUILT + zone.name, category="static")

    # In one batch: the map's building dies, is rebuilt, and a neighbour dies.
    batch = apply_entries(
        live.game, [map_object(1), static(2, "repaired"), map_object(3)]
    )
    assert lives(building(live.game))
    assert batch.dead == [] and batch.revived == [zone.name]

    game = save_and_load(live.game, tmp_path / "live.retribution")
    assert apply_entries(game, [map_object(4)]).dead == []
    assert lives(building(game))

    # The new one dies; the zone's other objects change nothing then either.
    batch = apply_entries(game, [map_object(5), static(6, "dead"), map_object(7)])
    assert not lives(building(game))
    assert batch.dead == [zone.name]

    batch = apply_entries(game, [static(8, "repaired"), map_object(9)])
    assert lives(building(game))
    assert batch.dead == [] and batch.revived == [zone.name]


def test_new_mission_has_the_map_building_again(live: Live) -> None:
    game = live.game
    zone = isolated_circle(game)
    scenery = game.live.name_map.scenery_objects[zone.name].ground_unit
    pos = LogPos(zone.x, zone.y, 0)
    apply_entries(
        game,
        [
            log(1, "dead", "1", category="scenery", pos=pos),
            log(2, "repaired", REBUILT + zone.name, category="static"),
        ],
    )
    name_map = game.live.name_map
    uuid = game.live.new_marker()
    game.live.written(name_map)
    game.live.decide(snapshot(BOOT, 2, MARKER_PREFIX + uuid))

    batch = apply_entries(game, [log(3, "dead", "1", category="scenery", pos=pos)])

    assert not lives(scenery)
    assert batch.dead == [zone.name]


def test_repair_of_what_a_capture_deleted(live: Live) -> None:
    game = live.game
    name, unit = anti_air_unit(game)
    apply_entries(game, [log(1, "dead", name)])
    unit.ground_object.clear()  # as a capture does

    batch = apply_entries(
        game,
        [
            log(2, "repaired", name, category="ground"),
            log(3, "repaired", "Stranger 1-1", category="ground"),
            log(4, "repaired", REBUILT + "no such zone", category="static"),
            log(5, "repaired"),
        ],
    )

    assert not lives(unit)
    assert game.live.dead == {name}
    assert batch.revived == [] and not batch.threat_changed
    assert not batch.events.updated_tgos


@pytest.mark.usefixtures("mission_clock")
def test_runway_closed_for_an_hour(live: Live, tmp_path: Path) -> None:
    """DCS repairs a runway an hour after its last destruction, and tells nobody."""
    live.flight.launched = False
    field = live.flight.departure.name

    def held_at(game: Game, minute: float) -> bool:
        sample = replace(
            snapshot(BOOT, SESSION),
            model_time=60 * minute,
            abs_time=datetime(2015, 6, 1, 8, 0) + timedelta(minutes=minute),
            packed=b"-",
        )
        LiveStateContext.clock().update(sample, 0.0)
        LiveStateContext.clock().hold(0.0)
        game.live.keep(sample)
        [flight] = [f for f in ato_flights(game, Player.BLUE) if f.id == live.flight.id]
        return held(game, flight)

    def destroyed(seq: int, minute: float) -> LogEntry:
        return replace(log(seq, "dead", field), model_time=60 * minute)

    # Read five minutes late: the hour counts from the death.
    assert not held_at(live.game, 15)
    apply_entries(live.game, [destroyed(1, 10)])
    assert held_at(live.game, 69)
    assert not held_at(live.game, 70)

    # Destroyed again after the repair, and once more before the next one.
    apply_entries(live.game, [destroyed(2, 70)])
    assert held_at(live.game, 100)
    apply_entries(live.game, [destroyed(3, 100)])
    assert held_at(live.game, 159)

    game = save_and_load(live.game, tmp_path / "live.retribution")
    LiveStateContext.set(None)
    assert held(game, live.flight)  # no time known
    assert held_at(game, 159.5)
    assert not held_at(game, 160)


def plan_red(game: Game, squadron: Squadron) -> Flight:
    package = Package(squadron.location, game.db.flights, auto_asap=True)
    flight = Flight(package, squadron, 1, FlightType.BARCAP, StartType.COLD, None)
    package.add_flight(flight)
    flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    game.red.ato.add_package(package)
    return flight


def test_capture_applied(live: Live) -> None:
    game = live.game
    cp, squadron = next(
        (cp, s)
        for cp in game.theater.controlpoints
        if isinstance(cp, Airfield) and cp.captured.is_red
        for s in cp.squadrons
        if s.untasked_aircraft > 0
    )
    stranded = plan_red(game, squadron)

    batch = apply_entries(
        game, [log(1, "base_captured", place=cp.airport.name, side=2)]
    )

    assert cp.captured is Player.BLUE
    assert batch.captured == [cp]
    assert batch.threat_changed
    assert batch.stranded == [stranded]
    assert stranded.squadron in batch.squadrons
    assert cp in batch.events.updated_control_points


def test_launch_after_captures(live: Live) -> None:
    """A captured base with no front line before has one now, which every later
    launch generates."""
    game = live.game
    flight = plan_by_hand(game, 2)
    behind = [
        cp
        for cp in game.theater.controlpoints
        if isinstance(cp, Airfield)
        and cp is not flight.departure
        and not cp.has_frontline
        and any(c.captured is cp.captured for c in cp.convoy_routes)
    ]
    assert behind
    first = behind[0]
    other = next(
        cp
        for cp in game.theater.controlpoints
        if isinstance(cp, Airfield)
        and cp.captured is first.captured
        and cp not in (first, flight.departure)
    )
    owner = first.captured

    def capture(seq: int, cp: Airfield, by: Player) -> LogEntry:
        side = 2 if by.is_blue else 1
        return log(seq, "base_captured", place=cp.airport.name, side=side)

    def launch() -> None:
        at = flight.flight_plan.startup_time()
        assert generate_flight_table(game, flight, at).table["units"]

    settle(game, apply_entries(game, [capture(1, first, owner.opponent)]))
    assert first.captured is owner.opponent and first.has_frontline
    launch()

    # Back again, and another base with it.
    entries = [capture(2, first, owner), capture(3, other, owner.opponent)]
    settle(game, apply_entries(game, entries))
    assert first.captured is owner and other.captured is owner.opponent
    launch()


def test_capture_recounts_every_squadron(live: Live) -> None:
    """A squadron that finds too little room where it retreats to loses aircraft
    with no loss of its own in the log."""
    game = live.game
    cp, squadron = next(
        (cp, s)
        for cp in game.theater.controlpoints
        if isinstance(cp, Airfield) and cp.captured.is_red
        for s in cp.squadrons
        if cp.aircraft_retreat_destination(s) is not None
    )
    squadron.owned_aircraft = squadron.untasked_aircraft = 500  # more than fit
    assert not any(f.squadron is squadron for f in ato_flights(game, Player.RED))

    settle(
        game,
        apply_entries(game, [log(1, "base_captured", place=cp.airport.name, side=2)]),
    )

    assert squadron.owned_aircraft < 500
    assert squadron.untasked_aircraft == squadron.owned_aircraft


def test_unknown_names_change_nothing(
    live: Live, caplog: pytest.LogCaptureFixture
) -> None:
    """Review Focus 3: names the map does not know are ignored, quietly."""
    game = live.game
    owned = [s.owned_aircraft for s in squadrons(game)]
    alive = [u.alive for _, u in tgo_units(game)]
    unknown = [
        log(1, "dead", "dcs-companion-mission|x", category="static"),
        log(2, "kill", "Enemy 1-1", "CTLD crate 1"),
        log(3, "vanished", "Stranger 1-1", category="plane"),
        log(4, "dead", "CTLD crate 1", category="static", pos=LogPos(1000, 2000, 0)),
    ]

    with caplog.at_level(logging.DEBUG):
        batch = apply_entries(game, unknown)

    assert [s.owned_aircraft for s in squadrons(game)] == owned
    assert [u.alive for _, u in tgo_units(game)] == alive
    assert batch.dead == [] and game.live.dead == set()
    assert not batch.squadrons and not batch.threat_changed
    for name in ("dcs-companion-mission|x", "CTLD crate 1", "Stranger 1-1"):
        assert name not in caplog.text


def test_vanished_after_landing_is_not_a_loss(live: Live) -> None:
    """Review Focus 4: a parked aircraft DCS removed, or a player's, is not lost."""
    game = live.game
    squadron = live.flight.squadron
    owned = squadron.owned_aircraft

    apply_entries(game, [log(1, "land", "LIVE 1-2", category="plane")])
    apply_entries(game, [log(2, "vanished", "LIVE 1-2", category="plane")])
    assert squadron.owned_aircraft == owned

    apply_entries(
        game, [log(3, "vanished", "LIVE 1-1", category="plane", player="Uzi")]
    )
    assert squadron.owned_aircraft == owned

    batch = apply_entries(game, [log(4, "vanished", "LIVE 1-1", category="plane")])
    assert squadron.owned_aircraft == owned - 1
    assert batch.dead == ["LIVE 1-1"]


def test_takeoff_clears_landed(live: Live) -> None:
    """An aircraft that landed and took off again is lost when it vanishes."""
    game = live.game
    squadron = live.flight.squadron
    owned = squadron.owned_aircraft

    apply_entries(game, [log(1, "land", "LIVE 1-2", category="plane")])
    apply_entries(game, [log(2, "takeoff", "LIVE 1-2", category="plane")])
    batch = apply_entries(game, [log(3, "vanished", "LIVE 1-2", category="plane")])

    assert batch.dead == ["LIVE 1-2"]
    assert squadron.owned_aircraft == owned - 1


def test_uncapturable_captures_skipped(saved_games: Path) -> None:
    """Review Focus 5's capture rules: carriers, LHAs, off-map spawns, a base
    already the side's and a place Retribution does not know are skipped."""
    game = new_game(
        dynamic=True,
        squadrons_start_full=True,
        campaign_file=Path("resources/campaigns/black_sea.yaml"),
    )
    points = game.theater.controlpoints
    carrier = next(
        cp for cp in points if isinstance(cp, Carrier) and cp.captured.is_red
    )
    off_map = next(
        cp for cp in points if isinstance(cp, OffMapSpawn) and cp.captured.is_red
    )
    lha = next(cp for cp in points if isinstance(cp, Lha) and cp.captured.is_blue)
    blue = next(cp for cp in points if isinstance(cp, Airfield) and cp.captured.is_blue)
    owners = [cp.captured for cp in points]

    batch = apply_entries(
        game,
        [
            log(1, "base_captured", place=carrier.name, side=2),
            log(2, "base_captured", place=off_map.name, side=2),
            log(3, "base_captured", place=lha.name, side=1),
            log(4, "base_captured", place=blue.airport.name, side=2),
            log(5, "base_captured", place="Nowhere", side=2),
        ],
    )

    assert batch.captured == []
    assert [cp.captured for cp in points] == owners
    assert not batch.threat_changed


def test_wreck_recorded(live: Live) -> None:
    game = live.game
    (sam, _), (other, _) = tgo_units(game)[:2]
    before = len(game.get_destroyed_units())

    apply_entries(
        game,
        [
            log(
                1,
                "dead",
                sam,
                category="ground",
                type="SA-11 Buk LN 9A310M1",
                pos=LogPos(1000, 2000, 5),
            ),
            log(
                2,
                "dead",
                other,
                category="ground",
                type="F-16C_CRASH",
                pos=LogPos(1000, 2000, 5),
            ),
        ],
    )

    wrecks = game.get_destroyed_units()[before:]
    assert wrecks == [
        {
            "x": 1000.0,
            "y": 5.0,
            "z": 2000.0,
            "type": "SA-11 Buk LN 9A310M1",
            "orientation": 0.0,
        }
    ]


def test_wreck_once_per_name(live: Live) -> None:
    """Every death leaves a wreck, the map's units or not, once per name."""
    game = live.game
    sam, _ = next((n, u) for n, u in tgo_units(game) if u.alive)
    before = len(game.get_destroyed_units())

    def death(seq: int, kind: str, name: str, x: float) -> LogEntry:
        return log(
            seq, kind, name, category="ground", type="T-72B", pos=LogPos(x, 2000, 0)
        )

    apply_entries(
        game,
        [
            death(1, "dead", "Script tank 1", 1000),
            death(2, "crash", "Script tank 1", 1100),
            death(3, "dead", sam, 1200),
        ],
    )
    apply_entries(game, [death(4, "crash", sam, 1300)])

    wrecks = game.get_destroyed_units()[before:]
    assert [w["x"] for w in wrecks] == [1000.0, 1200.0]
    assert "Script tank 1" not in game.live.dead


def test_motorpool_loss_reconciles_the_depot(saved_games: Path, tmp_path: Path) -> None:
    game = new_game(
        dynamic=True,
        squadrons_start_full=True,
        campaign_file=Path("resources/campaigns/exercise_bright_star.yaml"),
    )
    game.settings.motorpool_spawn_cap = 1000  # every reserve vehicle is drawn
    game.pass_turn(no_action=True)
    game.live.new_marker()
    depots = [
        tgo
        for cp in game.theater.controlpoints
        if cp.captured is not Player.NEUTRAL
        for tgo in motorpools_at(cp)
    ]
    base = depots[0].control_point
    base.base.commission_units({next(iter(game.red.faction.frontline_units)): 4})
    sim = generate_starting_mission(game, tmp_path)
    assert sim.unit_map is not None
    game.live.name_map = LiveUnitMap.from_generation(sim.unit_map, game)
    parked_types = {
        n: u.unit_type
        for n, u in sim.unit_map.motorpool_units.items()
        if u.origin is base
    }
    [(unit_type, _)] = Counter(parked_types.values()).most_common(1)
    name, *others = [n for n, t in parked_types.items() if t is unit_type]
    armor = base.base.total_armor

    batch = apply_entries(game, [log(1, "dead", name)])

    assert base.base.total_armor == armor - 1
    parked = [unit for tgo in motorpools_at(base) for unit in tgo.units]
    assert all(unit.alive for unit in parked)
    assert len(parked) == sum(reserve_armor_for(base).values())
    assert depots[0] in batch.events.updated_tgos

    # With one of a battle group in the same batch, down to the last of the reserve.
    army = game.war.army
    in_group = next(g for g in army.groups if g.home is base).units[0]
    in_group.unit_type = unit_type
    game.live.name_map.front_line_units[in_group.name] = FrontLineUnit(unit_type, base)
    grouped = army.count_at(base)[unit_type]
    base.base.armor[unit_type] = grouped + 1  # the others were transferred away
    apply_entries(game, [log(2, "dead", in_group.name), log(3, "dead", others[0])])
    assert base.base.armor[unit_type] == grouped - 1
    assert not reserve_armor_for(base).get(unit_type)

    # A parked one of the transferred is no loss of the battle groups.
    apply_entries(game, [log(4, "dead", others[1])])
    assert base.base.armor[unit_type] == grouped - 1
    assert army.count_at(base).get(unit_type, 0) == grouped - 1


def test_army_losses(live: Live) -> None:
    game = live.game
    army = game.war.army
    front = next(game.theater.conflicts())
    group = army.at_front(front, Player.BLUE)[0]
    armor = group.home.base.armor
    names = [u.name for u in group.units]
    third = group.units[2]
    before = dict(armor)

    for seq in (1, 2):
        apply_entries(game, [log(seq, "dead", third.name)])
        assert [u.name for u in group.units] == names[:2] + names[3:]
        assert armor == {**before, third.unit_type: before[third.unit_type] - 1}

    apply_entries(game, [log(3 + i, "dead", n) for i, n in enumerate(names[3:9])])
    assert group in army.groups and len(group.units) == 3
    apply_entries(game, [log(9, "dead", names[9])])
    assert group not in army.groups
    [joined] = [g for g in army.at_front(front, Player.BLUE) if len(g.units) == 12]
    assert [u.name for u in joined.units[-2:]] == names[:2]
    assert sum(armor.values()) == sum(before.values()) - 8
    # All that is in a group is in the armor still.
    for unit_type, count in army.count_at(group.home).items():
        assert armor[unit_type] >= count


# Captures: the armies move in and out.


@pytest.fixture
def war(saved_games: Path, tmp_path: Path) -> Game:
    """Fulda Gap with its mission followed, and no reserve anywhere."""
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=FULDA_GAP)
    game.pass_turn(no_action=True)
    for cp in game.theater.controlpoints:
        cp.base.armor = game.war.army.count_at(cp)
    uuid = game.live.new_marker()
    sim = generate_starting_mission(game, tmp_path)
    assert sim.unit_map is not None
    game.live.written(LiveUnitMap.from_generation(sim.unit_map, game))
    verdict = game.live.decide(snapshot(BOOT, SESSION, MARKER_PREFIX + uuid))
    assert verdict is MissionVerdict.OWN
    return game


def base(game: Game, name: str) -> ControlPoint:
    return next(cp for cp in game.theater.controlpoints if cp.name.startswith(name))


def of_home(game: Game, cp: ControlPoint) -> list[BattleGroup]:
    return [g for g in game.war.army.groups if g.home is cp]


def stand(groups: list[BattleGroup], at: Point) -> None:
    for group in groups:
        for unit in group.units:
            unit.place = at


def taken(seq: int, cp: ControlPoint, by: Player = Player.BLUE) -> LogEntry:
    return log(seq, "base_captured", place=cp.name, side=2 if by.is_blue else 1)


def deaths(seq: int, groups: list[BattleGroup]) -> list[LogEntry]:
    units = [u.name for g in groups for u in g.units]
    return [log(seq + i, "dead", name) for i, name in enumerate(units)]


def assert_all_counted(
    game: Game, reserves: Optional[dict[ControlPoint, int]] = None
) -> None:
    """Every base's armor is just its groups' vehicles and that many in reserve, none
    unless told, and the mission's units die at the base that counts them."""
    for cp in game.theater.controlpoints:
        left = Counter(cp.base.armor)
        left.subtract(game.war.army.count_at(cp))
        assert min(left.values(), default=0) >= 0, cp.name
        assert left.total() == (reserves or {}).get(cp, 0), cp.name
    for group in game.war.army.groups:
        for unit in group.units:
            mapped = game.live.name_map.front_line_units[unit.name]
            assert mapped.origin is group.home


def test_capture_moves_the_winner_in(
    war: Game, caplog: pytest.LogCaptureFixture
) -> None:
    fulda, schweinfurt = base(war, "Fulda"), base(war, "Schweinfurt")
    fallen = base(war, "Bindersleben")
    here, far = of_home(war, fulda), of_home(war, schweinfurt)
    stand(here, fallen.position.point_from_heading(0, 2000))
    stand(far, schweinfurt.position)
    here[0].tactic = Tactic.SPEARHEAD
    vehicles = Counter(war.war.army.count_at(fulda))
    vehicles.update(war.war.army.count_at(schweinfurt))

    with caplog.at_level(logging.INFO, "game.warcommander"):
        apply_entries(war, [taken(1, fallen)])

    assert all(g.home is fallen and g.front is not None for g in here + far)
    assert all(g.arrived and g.tactic is Tactic.LINE for g in here)
    assert not any(g.arrived for g in far)
    assert far[0].way == tuple(schweinfurt.convoy_route_to(fallen))
    assert not fulda.base.total_armor and not schweinfurt.base.total_armor
    assert fallen.base.armor == vehicles
    assert_all_counted(war)
    names = ", ".join(g.name for g in here)
    assert f"Army: Bindersleben taken by {names}" in caplog.messages
    assert "Army: Schweinfurt A goes to Bindersleben" in caplog.messages

    lost = here[0].units[0]
    apply_entries(war, [log(2, "dead", lost.name)])
    assert fallen.base.armor[lost.unit_type] == vehicles[lost.unit_type] - 1
    assert_all_counted(war)


def test_capture_sends_the_loser_home(war: Game) -> None:
    fallen, goal = base(war, "Bindersleben"), base(war, "Obermehler")
    fleeing = of_home(war, fallen)
    vehicles = war.war.army.count_at(fallen)
    reserve = fleeing[0].units[0].unit_type
    fallen.base.commission_units({reserve: 5})
    stand(fleeing, fallen.position)
    rerouted, old_order = fleeing[0], Move(((0.0, 0.0),), road=True)
    rerouted.duty, rerouted.wanted = Duty.WAY, old_order
    budgets = war.blue.budget, war.red.budget
    for squadron in list(fallen.squadrons):  # no aircraft to be sold
        squadron.owned_aircraft = squadron.untasked_aircraft = 0

    batch = apply_entries(war, [taken(1, fallen)])

    assert batch.captured == [fallen]
    assert all(g.home is goal and g.front is not None for g in fleeing)
    assert not any(g.arrived for g in fleeing)
    assert all(g.way == tuple(fallen.convoy_route_to(goal)) for g in fleeing)
    assert goal.base.armor == vehicles
    assert (war.blue.budget, war.red.budget) == budgets
    assert_all_counted(war)

    # The order from before the capture does not hold it.
    now, nothing_new = war.conditions.start_time, snapshot(BOOT, SESSION)
    follow(war, nothing_new, now, GameUpdateEvents())
    command(war, nothing_new, now)
    assert isinstance(rerouted.wanted, Move) and rerouted.wanted != old_order

    # There, the support of its two fronts becomes one.
    stand(fleeing, goal.position)
    follow(war, nothing_new, now, GameUpdateEvents())
    assert all(g.arrived for g in fleeing)
    [support] = [g for g in of_home(war, goal) if g.support]
    assert len(support.units) == 12
    assert_all_counted(war)


def test_capture_strands_the_loser(war: Game) -> None:
    obermehler, allstedt = base(war, "Obermehler"), base(war, "Allstedt")
    fallen = base(war, "Bindersleben")
    blues, reds = of_home(war, base(war, "Fulda")), of_home(war, fallen)
    # Operation Syrian Shield has a base with a road to itself.
    fallen.create_convoy_route(fallen, (fallen.position, obermehler.position), ())
    stand(blues, fallen.position)
    apply_entries(war, [taken(1, obermehler), taken(2, allstedt)])
    armor = sum(cp.base.total_armor for cp in war.theater.enemy_points())
    red_units = sum(len(g.units) for g in reds)

    apply_entries(war, [taken(3, fallen)])

    assert not any(g in war.war.army.groups for g in reds)
    units = [u.name for g in reds for u in g.units]
    assert not any(n in war.live.name_map.front_line_units for n in units)
    left = sum(cp.base.total_armor for cp in war.theater.enemy_points())
    assert left == armor - red_units
    assert_all_counted(war)

    # One of them stands near those who hold the next front.
    assert all(g.home is allstedt for g in blues)
    stranded = reds[0]
    near = allstedt.position.point_from_heading(180, 3000)
    live_units = tuple(
        LiveUnit(
            u.name,
            u.dcs_group,
            "ground",
            u.unit_type.dcs_unit_type.id,
            side,
            at.x,
            at.y,
            0,
            0,
            0,
            False,
            None,
        )
        for groups, side, at in ((blues, 2, allstedt.position), ([stranded], 1, near))
        for g in groups
        for u in g.units
    )
    seen = LiveSnapshot(0, BOOT, SESSION, 0, live_units, 0)
    now = war.conditions.start_time
    follow(war, seen, now, GameUpdateEvents())
    command(war, seen, now)
    targets = {g.target for g in blues if g.tactic is Tactic.ATTACK}
    assert targets == {stranded.name}


def test_capture_opens_fronts(war: Game) -> None:
    fallen = base(war, "Bindersleben")
    obermehler, allstedt = base(war, "Obermehler"), base(war, "Allstedt")
    apply_entries(war, deaths(1, of_home(war, base(war, "Schweinfurt"))))
    army, winners = war.war.army, of_home(war, base(war, "Fulda"))
    [old] = base(war, "Fulda").front_lines.values()
    stand(winners, point_at(old, old.route_length))

    batch = apply_entries(war, [taken(1000, fallen)])

    # Those who fled make the odds at Obermehler the worst.
    to_obermehler = fallen.front_line_with(obermehler)
    to_allstedt = fallen.front_line_with(allstedt)
    assert len(army.at_front(to_obermehler, Player.BLUE)) == 2
    assert len(army.at_front(to_allstedt, Player.BLUE)) == 1
    first = next(g for g in winners if not g.support)
    assert first.front == to_obermehler
    support = army.support_at(to_obermehler, Player.BLUE)
    assert support is not None and support in winners
    for front in (to_obermehler, to_allstedt):
        assert front.blue_route_progress == pytest.approx(3000)
        assert front.position.distance_to_point(point_at(front, 3000)) < 1
        assert front in batch.events.updated_front_lines


def test_capture_in_the_rear(war: Game) -> None:
    fallen, last = base(war, "Bindersleben"), base(war, "Obermehler")
    winners = of_home(war, base(war, "Fulda"))
    stand(winners, fallen.position)
    apply_entries(war, [taken(1, fallen)])
    going = [g for g in winners if g.enemy is last]
    assert going
    stand(going, last.position)

    apply_entries(war, [taken(2, last)])

    front = fallen.front_line_with(base(war, "Allstedt"))
    assert all(g.home is fallen and g.front == front for g in going)
    assert not any(g.arrived for g in going)
    assert all(g.way == tuple(last.convoy_route_to(fallen)) for g in going)
    assert not last.base.total_armor
    assert_all_counted(war)


def test_a_base_taken_and_taken_back(war: Game) -> None:
    fulda, schweinfurt = base(war, "Fulda"), base(war, "Schweinfurt")
    fallen = base(war, "Bindersleben")
    here, far = of_home(war, fulda), of_home(war, schweinfurt)
    losers = of_home(war, fallen)
    stand(here + losers, fallen.position)
    stand(far, schweinfurt.position)
    apply_entries(war, [taken(1, fallen)])
    assert_all_counted(war)
    assert all(g.home is fallen for g in here + far)

    apply_entries(war, [taken(2, fallen, by=Player.RED)])

    assert_all_counted(war)
    assert all(g.home in (fulda, schweinfurt) for g in here + far)
    assert all(g.front is not None for g in here + far + losers)


def test_a_way_ends_before_a_base_lost_meanwhile(war: Game) -> None:
    """The group has two roads to go when the base at the end of the second falls."""
    fallen, goal = base(war, "Bindersleben"), base(war, "Obermehler")
    leg = tuple(fallen.convoy_route_to(goal))
    first = tuple(leg[-1].point_from_heading(180, km * 1000) for km in (30, 15))
    late, on_the_road, *_ = of_home(war, fallen)
    nearest = {late.name: first[0], on_the_road.name: leg[1]}
    for group in (late, on_the_road):
        # From somewhere by way of `goal` to `fallen`.
        group.way = (*first, *reversed(leg))
        group.arrived = False
        stand([group], nearest[group.name])

    apply_entries(war, [taken(1, fallen)])

    assert late.home is on_the_road.home is goal
    assert late.way == (*first, leg[-1])
    assert on_the_road.way == leg


def test_unit_dies_as_its_base_falls(war: Game) -> None:
    fulda, fallen = base(war, "Fulda"), base(war, "Bindersleben")
    red, blue = of_home(war, fallen)[0].units[0], of_home(war, fulda)[0].units[0]
    points = war.theater.controlpoints

    def total() -> int:
        return sum(cp.base.total_armor for cp in points)

    before = total()
    batch = [
        log(1, "dead", red.name),
        taken(2, fallen),
        log(3, "dead", blue.name),
        log(4, "kill", "Somebody", red.name),
    ]

    apply_entries(war, batch)

    assert total() == before - 2
    assert_all_counted(war)
    apply_entries(war, [log(5, "vanished", red.name), log(6, "dead", blue.name)])
    assert total() == before - 2
    assert_all_counted(war)


# Captures: the convoys turn.


def reserve(cp: ControlPoint, count: int) -> None:
    """That many more fighting vehicles in the base's reserve."""
    types = cp.coalition.faction.frontline_units
    fighting = min((t for t in types if weight(t) > 0), key=lambda t: t.variant_id)
    cp.base.commission_units({fighting: count})


def look(game: Game) -> None:
    """The staff and the supply, with every group where it was last seen. No time
    passes, so nothing is made."""
    now, nothing_new = game.conditions.start_time, snapshot(BOOT, SESSION)
    follow(game, nothing_new, now, GameUpdateEvents())
    supply(game, nothing_new, now)
    command(game, nothing_new, now)


def new_convoy(game: Game, player: Player = Player.BLUE) -> BattleGroup:
    """The one that the next look sends; it is in the mission."""
    known = list(game.war.army.groups)
    look(game)
    [group] = [g for g in game.war.army.groups if g not in known]
    assert group.convoy is not None and group.player is player
    group.in_mission = True
    return group


def assert_turned(group: BattleGroup, *stops: ControlPoint) -> None:
    """Its bases, its way and its home are these, and it has no front."""
    convoy = group.convoy
    assert convoy is not None
    assert convoy.stops == stops
    assert (convoy.origin, convoy.destination) == (stops[0], stops[-1])
    assert (group.home, group.enemy, group.arrived) == (stops[-1], None, False)
    assert group.way[0] == stops[0].convoy_route_to(stops[1])[0]
    assert group.way[-1] == stops[-2].convoy_route_to(stops[-1])[-1]
    for a, b in zip(stops, stops[1:]):
        assert all(point in group.way for point in a.convoy_route_to(b))


def test_convoy_turns_when_its_base_falls(war: Game) -> None:
    fulda, fritzlar = base(war, "Fulda"), base(war, "Fritzlar")
    schweinfurt = base(war, "Schweinfurt")
    reserve(fulda, 20)
    reserve(schweinfurt, 30)
    war.war.army.production[Player.BLUE] = Production(progress=10.0)
    group = new_convoy(war)
    assert_turned(group, fritzlar, fulda)
    road = fulda.convoy_route_to(fritzlar)
    stand([group], road[1])
    look(war)
    there = group.wanted

    apply_entries(war, [taken(1, fulda, by=Player.RED)])

    assert_turned(group, fulda, fritzlar)
    # Its vehicles are no reserve before it arrives.
    assert_all_counted(war, {schweinfurt: 30})
    look(war)
    assert isinstance(group.wanted, Move) and group.wanted != there
    end = Point(*group.wanted.points[-1], war.theater.terrain)
    assert distance_to(road, end) < 1
    assert end.distance_to_point(road[-1]) < road[1].distance_to_point(road[-1])

    # Taken back, so it arrives in the rear, and Fulda needs its vehicles.
    apply_entries(war, [taken(2, fulda)])
    assert_turned(group, fulda, fritzlar)
    stand([group], road[-1])
    again = new_convoy(war)
    assert group not in war.war.army.groups
    assert_turned(again, fritzlar, fulda)
    assert len(again.units) == 10
    assert_all_counted(war, {schweinfurt: 30})


def test_convoy_turns_when_its_way_is_cut(war: Game) -> None:
    merseburg, allstedt = base(war, "Merseburg"), base(war, "Allstedt")
    obermehler, goal = base(war, "Obermehler"), base(war, "Bindersleben")
    road = (merseburg.position, obermehler.position)
    merseburg.create_convoy_route(obermehler, road, ())
    obermehler.create_convoy_route(merseburg, road[::-1], ())
    reserve(merseburg, 10)
    group = new_convoy(war, Player.RED)
    assert_turned(group, merseburg, allstedt, goal)
    stand([group], merseburg.convoy_route_to(allstedt)[1])

    apply_entries(war, [taken(1, allstedt)])
    assert_turned(group, allstedt, merseburg, obermehler, goal)
    assert_all_counted(war)

    # The new way is cut as well, and it has not come to Merseburg yet.
    apply_entries(war, [taken(2, obermehler)])
    assert_turned(group, allstedt, merseburg)
    assert_all_counted(war)

    # A base that it has passed is none of its business.
    apply_entries(war, [taken(3, allstedt, by=Player.RED), taken(4, allstedt)])
    assert_turned(group, allstedt, merseburg)
    assert_all_counted(war)


def test_convoy_turns_back_to_the_last_base(war: Game) -> None:
    merseburg, allstedt = base(war, "Merseburg"), base(war, "Allstedt")
    goal = base(war, "Bindersleben")
    reserve(merseburg, 10)
    group = new_convoy(war, Player.RED)
    assert_turned(group, merseburg, allstedt, goal)
    stand([group], merseburg.convoy_route_to(allstedt)[1])

    apply_entries(war, [taken(1, allstedt)])

    assert_turned(group, allstedt, merseburg)
    assert_all_counted(war)


def test_convoy_is_lost_with_its_bases(war: Game) -> None:
    merseburg, allstedt = base(war, "Merseburg"), base(war, "Allstedt")
    obermehler, goal = base(war, "Obermehler"), base(war, "Bindersleben")
    reserve(allstedt, 10)
    under_way = new_convoy(war, Player.RED)
    stand([under_way], allstedt.convoy_route_to(goal)[1])
    reserve(merseburg, 10)
    waiting = new_convoy(war, Player.RED)
    waiting.in_mission = False
    army, names = war.war.army, war.live.name_map.front_line_units

    apply_entries(war, [taken(1, obermehler), taken(2, allstedt)])
    assert_turned(under_way, allstedt, goal)
    assert_turned(waiting, allstedt, merseburg)
    assert not waiting.in_mission
    assert_all_counted(war)
    # Merseburg is where it stands, not the first base of its new way.
    apply_entries(war, [taken(3, allstedt, by=Player.RED), taken(4, allstedt)])

    # As after a pick-up: it is to be spawned again on its way.
    under_way.in_mission = False
    for seq, falls, lost in ((5, merseburg, waiting), (6, goal, under_way)):
        assert lost in army.groups
        apply_entries(war, [taken(seq, falls)])
        assert lost not in army.groups
        units = {u.name for u in lost.units}
        assert units.isdisjoint(names)
        # Its spawn may be under way.
        assert units <= war.live.deleted_units
        assert_all_counted(war)


def test_convoy_that_has_not_left_is_lost_with_its_base(war: Game) -> None:
    """Whatever other bases its side has."""
    merseburg, fallen = base(war, "Merseburg"), base(war, "Bindersleben")
    stand(of_home(war, fallen), fallen.position.point_from_heading(0, 5000))
    first = next(g for g in of_home(war, fallen) if not g.support)
    apply_entries(war, deaths(1, [first]))
    reserve(fallen, 10)
    to_the_line = new_convoy(war, Player.RED)
    assert to_the_line.enemy is not None
    to_the_line.in_mission = False
    reserve(merseburg, 10)
    to_the_base = new_convoy(war, Player.RED)
    assert to_the_base.home is fallen
    army, names = war.war.army, war.live.name_map.front_line_units
    to_the_base.in_mission = False

    for seq, falls, lost in (
        (100, merseburg, to_the_base),
        (101, fallen, to_the_line),
    ):
        assert lost in army.groups
        apply_entries(war, [taken(seq, falls)])
        assert lost not in army.groups
        units = {u.name for u in lost.units}
        assert units.isdisjoint(names)
        # Its spawn may be under way.
        assert units <= war.live.deleted_units
        assert_all_counted(war)


def test_line_convoy_when_its_base_falls(war: Game) -> None:
    fallen, goal = base(war, "Bindersleben"), base(war, "Obermehler")
    # Clear of the road's start.
    stand(of_home(war, fallen), fallen.position.point_from_heading(0, 5000))
    first = next(g for g in of_home(war, fallen) if not g.support)
    apply_entries(war, deaths(1, [first]))
    reserve(fallen, 10)
    group = new_convoy(war, Player.RED)
    convoy = group.convoy
    assert convoy is not None and convoy.is_to_the_line and group.enemy is not None
    fleeing = of_home(war, fallen)

    apply_entries(war, [taken(100, fallen)])

    assert all(g.home is goal and g.front is not None for g in fleeing)
    assert group.way == tuple(fallen.convoy_route_to(goal))
    assert group.convoy is convoy and not group.arrived
    assert convoy.is_to_the_line and convoy.stops == (goal,)
    assert convoy.origin is goal
    assert_all_counted(war)

    stand(fleeing, goal.position)
    weakest = min(
        (g for g in fleeing if g.convoy is None and not g.support),
        key=lambda g: g.strength,
    )
    size = len(weakest.units)
    units = list(group.units)
    look(war)
    assert group not in war.war.army.groups
    assert weakest.units[size:] == units
    assert_all_counted(war)


def test_stock_follows_the_front(war: Game) -> None:
    fulda, fallen = base(war, "Fulda"), base(war, "Bindersleben")
    reserve(fulda, 30)
    stand(of_home(war, fulda), fallen.position)
    stand(of_home(war, base(war, "Schweinfurt")), fallen.position)
    apply_entries(war, [taken(1, fallen)])
    assert_all_counted(war, {fulda: 30})

    road = fulda.convoy_route_to(fallen)
    for left in (20, 10, 0):
        group = new_convoy(war)
        assert_turned(group, fulda, fallen)
        assert len(group.units) == 10
        assert_all_counted(war, {fulda: left})
        known = len(war.war.army.groups)
        look(war)
        assert len(war.war.army.groups) == known, "the road is not clear yet"
        stand([group], road[1])


def test_turn_based_retreat_unchanged(saved_games: Path) -> None:
    game = new_game(dynamic=False, squadrons_start_full=True, campaign_file=FULDA_GAP)
    fallen = base(game, "Bindersleben")
    neighbours = [base(game, "Obermehler"), base(game, "Allstedt")]
    tank = next(iter(game.red.faction.frontline_units))
    for cp in neighbours:
        cp.base.armor = {}
    fallen.base.armor = {tank: 7}

    fallen.retreat_ground_units(game)

    assert not fallen.base.armor
    assert sorted(cp.base.armor[tank] for cp in neighbours) == [3, 4]

    # Nowhere to go: sold to blue.
    alone = base(game, "Merseburg")
    neighbours[1].capture(game, GameUpdateEvents(), Player.BLUE)
    alone.base.armor = {tank: 2}
    budget = game.blue.budget
    alone.retreat_ground_units(game)
    assert not alone.base.armor
    assert game.blue.budget == budget + 2 * tank.price
