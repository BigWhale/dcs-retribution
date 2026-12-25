"""A dynamic campaign's GUI side of live losses, against a fake companion.

The main window's link controller and `LiveLosses` run on an offscreen Qt
application, the link reads a fake companion over HTTP (`FakeCompanion`), and
the game is Begin Campaign's, generated headless. What is checked is what
the window shows or sends: the companion status, the live state and the
mission clock, the map's events, the ATO, the event log cursor, the damage
sent after a restore and the log.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, cast

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QSettings, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget  # noqa: E402

from game import persistency  # noqa: E402
from game.companionlink import link, liverecord, saveindex  # noqa: E402
from game.ato.flight import Flight  # noqa: E402
from game.ato.flighttype import FlightType  # noqa: E402
from game.ato.package import Package  # noqa: E402
from game.ato.starttype import StartType  # noqa: E402
from game.companionlink.commands import (  # noqa: E402
    CompanionCommands,
    SpawnInfo,
    SpawnsView,
)
from game.companionlink.damage import DamageEntry, send_damage  # noqa: E402
from game.companionlink.eventlog import EventBatch, LogEntry  # noqa: E402
from game.companionlink.livestate import LiveStateContext  # noqa: E402
from game.companionlink.livelosses import apply_entries  # noqa: E402
from game.companionlink.liverecord import (  # noqa: E402
    LiveRecord,
    MARKER_PREFIX,
    MissionVerdict,
    SavedAt,
)
from game.companionlink.liveunitmap import LiveUnitMap  # noqa: E402
from game.companionlink.restore import write_restore  # noqa: E402
from game.companionlink.snapshot import LiveSnapshot, parse_snapshot  # noqa: E402
from game.game import Game  # noqa: E402
from game.server import EventStream  # noqa: E402
from game.server.eventstream.models import GameUpdateEventsJs  # noqa: E402
from game.settings import CommanderMode  # noqa: E402
from game.sim import GameUpdateEvents  # noqa: E402
from game.theater import Player  # noqa: E402
from game.theater.controlpoint import Airfield  # noqa: E402
from game.warcommander.needs import NeedKey, NeedKind  # noqa: E402
from qt_ui import (  # noqa: E402
    companionlinkcontroller,
    dynamicautosave,
    flightlauncher,
    liberation_install,
    liberation_theme,
    livelosses,
    uiconstants,
)
from qt_ui.companionlinkcontroller import CompanionLinkController  # noqa: E402
from qt_ui.dialogs import Dialog  # noqa: E402
from qt_ui.dynamicautosave import DynamicAutosave  # noqa: E402
from qt_ui.flightlauncher import FlightLauncher  # noqa: E402
from qt_ui.livelosses import LiveLosses  # noqa: E402
from qt_ui.models import GameModel, PackageModel  # noqa: E402
from qt_ui.simcontroller import SimController  # noqa: E402
from qt_ui.uiflags import UiFlags  # noqa: E402
from qt_ui.widgets.QTopPanel import QTopPanel  # noqa: E402
from qt_ui.widgets.ato import FlightDelegate  # noqa: E402
from qt_ui.windows.GameUpdateSignal import GameUpdateSignal  # noqa: E402
from qt_ui.windows.QLiberationWindow import QLiberationWindow  # noqa: E402
import qt_ui.windows.QLiberationWindow as liberation_window  # noqa: E402
from tests.conftest import (  # noqa: E402
    COMMAND_TOKEN,
    TOKEN,
    FakeCommands,
    FakeCompanion,
    Item,
    entry,
    event,
    generate_starting_mission,
    new_game,
    plan_by_hand,
    save_and_load,
    wait_until,
)
from tests.test_dynamic_campaign_restore import miz_objects, tick_of  # noqa: E402

CAMPAIGN = Path("resources/campaigns/golan_heights_lite.yaml")
DEADLINE = 5.0
BATCH_LINE = re.compile(r"Live losses: \d+ entries, ")
AUTOSAVE_LINE = re.compile(r"Autosave: (.+) in \d+ ms")
#: The status while another mission runs.
FOLLOWED_NOT = (
    "Companion: another mission is running; Continue to load the campaign's mission"
    " (the running mission ends)"
)


@pytest.fixture(scope="module")
def app() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


@pytest.fixture
def game(saved_games: Path, tmp_path: Path) -> Game:
    """Begin Campaign's game: its mission written with a marker. Both sides have the
    fixed order, and lost aircraft do not come back."""
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    game.settings.commander_mode_blue = CommanderMode.FIXED
    game.settings.commander_mode_red = CommanderMode.FIXED
    game.settings.replacement_rate_blue = 0
    game.settings.replacement_rate_red = 0
    game.pass_turn(no_action=True)
    game.live.new_marker()
    sim = generate_starting_mission(game, tmp_path)
    assert sim.unit_map is not None
    game.live.written(LiveUnitMap.from_generation(sim.unit_map, game))
    return game


class Window:
    """The main window's link controller and live losses for a game; the
    map's events it sends are kept in `map_events` (the `window` fixture
    records `EventStream.put_nowait`)."""

    def __init__(self, app: QApplication, game: Game) -> None:
        self.app = app
        self.game = game
        self.game_model = GameModel(game, SimController(game))
        self.link = CompanionLinkController()
        self.losses = LiveLosses(self.link)
        self.losses.set_game(self.game_model)
        self.map_events: list[GameUpdateEvents] = []
        self.panel: Optional[QTopPanel] = None

    def start(self) -> None:
        self.link.set_game(self.game)

    def top_panel(self) -> QTopPanel:
        """The main window's top panel, shown the game as a loaded save is;
        each game update reaches the window's side after the panel, as in the
        main window (`set_game`)."""
        liberation_theme.set_theme_index(liberation_theme.DEFAULT_THEME_INDEX)
        uiconstants.load_icons()  # the panel's buttons
        signal = GameUpdateSignal.get_instance() or GameUpdateSignal()
        self.panel = QTopPanel(
            self.game_model,
            self.game_model.sim_controller,
            UiFlags(dev_ui_webserver=False, show_sim_speed_controls=False),
            self.link,
        )
        signal.gameupdated.connect(self.set_game)
        signal.updateGame(self.game)
        return self.panel

    def set_game(self, game: Optional[Game]) -> None:
        """The main window on a game update: the sim, the game model and the
        link follow the game."""
        if game is None:
            return
        self.game = game
        self.game_model.sim_controller.set_game(game)
        self.game_model.set(game)
        self.link.set_game(game)

    def close_panel(self) -> None:
        if self.panel is None:
            return
        signal = GameUpdateSignal.get_instance()
        signal.gameupdated.disconnect(self.panel.setGame)
        signal.budgetupdated.disconnect(self.panel.budget_update)
        signal.gameupdated.disconnect(self.set_game)
        self.panel = None

    def pump(self) -> None:
        """Turns the Qt event loop."""
        self.app.processEvents()

    def wait_for(self, cond: Callable[[], bool]) -> None:
        """Turns the Qt event loop until `cond` holds."""

        def pumped() -> bool:
            self.pump()
            return cond()

        wait_until(pumped, timeout=DEADLINE)

    def live_maps(self) -> list[Any]:
        return [e.live_units for e in self.map_events if e.live_units is not None]


@pytest.fixture
def window(
    app: QApplication, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., Window]]:
    """Opens the window on a fake companion, for `of` or the `game` fixture's
    game."""
    made: list[Window] = []

    def open_window(fake: FakeCompanion, of: Optional[Game] = None) -> Window:
        monkeypatch.setattr(
            liberation_install, "companion_address", lambda: fake.address
        )
        monkeypatch.setattr(liberation_install, "companion_token", lambda: TOKEN)
        w = Window(app, of if of is not None else request.getfixturevalue("game"))
        monkeypatch.setattr(EventStream, "put_nowait", w.map_events.append)
        made.append(w)
        w.start()
        return w

    yield open_window
    for w in made:
        w.close_panel()
        w.link.stop()
        w.pump()
    LiveStateContext.set(None)


def state(
    game: Game,
    minute: int,
    boot: str = "b1",
    own: bool = True,
    start: Optional[datetime] = None,
    model_time: Optional[float] = None,
    groups: Optional[list[dict[str, Any]]] = None,
) -> str:
    """A snapshot of the mission `boot` at its `minute`, the mission started at
    `start` (default 1 June 2015, 08:00), its model time `model_time` (default
    the minute's), with `groups` (default none); the campaign's own carries its
    marker."""
    statics = [{"name": MARKER_PREFIX + str(game.live.marker), "id": 9000}]
    at = (start or datetime(2015, 6, 1, 8, 0)) + timedelta(minutes=minute)
    midnight = datetime(at.year, at.month, at.day)
    return json.dumps(
        {
            "minute": minute,
            "boot": boot,
            "session": 1,
            "modelTime": 60.0 * minute if model_time is None else model_time,
            "state": {
                "meta": {
                    "date": {"Year": at.year, "Month": at.month, "Day": at.day},
                    "absTime": (at - midnight).total_seconds(),
                },
                "groups": groups or [],
                "statics": statics if own else [],
                "airbases": [],
            },
        }
    )


def plane(seq: int, kind: str, name: str) -> dict[str, Any]:
    return entry(seq, kind, unit={"name": name, "type": "F-16C_50", "side": 2})


def filler(seq: int) -> dict[str, Any]:
    """An entry that changes nothing: a takeoff of a name nobody knows."""
    return entry(seq, "takeoff", unit={"name": f"Other-{seq}", "type": "Su-25"})


def launched_flight(game: Game, count: int = 2) -> Flight:
    """A flight of `count` launched into the accepted mission as group
    `LIVE 1`, its units `LIVE 1-1`, `LIVE 1-2`, ..."""
    flight = plan_by_hand(game, count)
    flight.launched = True
    flight.live_group_name = "LIVE 1"
    game.live.name_map.add_launched(
        flight, [f"LIVE 1-{n}" for n in range(1, count + 1)]
    )
    return flight


def following(game: Game) -> bool:
    """Whether the game follows the running mission (read afresh each time)."""
    return game.live.following_own_mission


def ato_flights(game: Game) -> list[Flight]:
    return [f for p in game.coalition_for(Player.BLUE).ato.packages for f in p.flights]


def loss_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The batch lines: `Live losses: <n> entries, ...`."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.INFO and BATCH_LINE.match(r.getMessage())
    ]


def test_only_own_mission_followed(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(companionlinkcontroller, "STALE_S", 1.0)
    monkeypatch.setattr(companionlinkcontroller, "STALE_CHECK_MS", 50)

    foreign_gate, own_gate = threading.Event(), threading.Event()
    fake = serve(
        [
            event("state", state(game, 3)),
            foreign_gate,
            event("state", state(game, 4, boot="b2", own=False)),
            own_gate,
            event("state", state(game, 5)),
        ]
    )
    w = window(fake)

    w.wait_for(lambda: w.link.status_text() == "DCS Companion time: 3 minutes")
    own = LiveStateContext.get()
    assert own is not None and own.minute == 3
    assert following(game)
    tick = game.live.tick
    assert tick is not None and tick.minute == 3

    foreign_gate.set()
    w.wait_for(lambda: "another mission" in w.link.status_text())
    assert w.link.status_text() == FOLLOWED_NOT
    assert not following(game)
    assert game.live.tick is tick, "another mission's snapshot is not kept"
    held = LiveStateContext.get()
    assert held is not None and held.units == () and held.boot != "b2"
    [drawn, cleared] = w.live_maps()
    assert drawn is own and cleared.units == () and cleared.boot == ""
    clock = LiveStateContext.clock()
    held_at = clock.now()
    assert held_at is not None
    assert clock.now(time.monotonic() + 60.0) == held_at  # a minute on, no later

    own_gate.set()
    w.wait_for(lambda: w.link.status_text() == "DCS Companion time: 5 minutes")
    assert following(game)
    assert game.live.tick is not None and game.live.tick.minute == 5
    wall = time.monotonic()
    running, later = clock.now(wall), clock.now(wall + 60.0)
    assert running is not None and later is not None
    assert (later - running).total_seconds() == pytest.approx(60.0)

    # No snapshot for STALE_S: stale, not followed, the clock held.
    w.wait_for(
        lambda: w.link.status_text() == "Companion: waiting for a mission on the server"
    )
    assert not following(game)
    stale = clock.now()
    assert stale is not None
    assert clock.now(time.monotonic() + 60.0) == stale
    assert len(w.live_maps()) == 4  # own, cleared, own, cleared


def test_losses_applied_in_chunks(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)

    gate = threading.Event()
    fake = serve([event("state", state(game, 1)), gate, event("events", "{}")])
    w = window(fake)
    w.wait_for(lambda: following(game) and game.live.cursor == 0)
    flight = launched_flight(game)
    package = flight.package

    with fake.lock:
        fake.entries.extend(filler(seq) for seq in range(1, 600))
        fake.entries.append(plane(600, "dead", "LIVE 1-1"))
        fake.entries.append(plane(601, "land", "LIVE 1-2"))
    gate.set()
    w.wait_for(lambda: game.live.cursor == 601 and len(loss_lines(caplog)) == 2)

    first, second = loss_lines(caplog)
    assert first.startswith("Live losses: 500 entries, 0 dead, 0 captured, 0 flights")
    assert second.startswith(
        "Live losses: 101 entries, 1 dead, 0 captured, 1 flights finished, "
    )
    assert flight not in ato_flights(game)
    assert package not in game.blue.ato.packages
    assert any(flight.id in e.deleted_flights for e in w.map_events)
    assert package.came_home
    squadron = flight.squadron
    held = sum(f.count for f in ato_flights(game) if f.squadron is squadron)
    held += 1  # the landed one, in turnaround
    assert squadron.untasked_aircraft == squadron.owned_aircraft - held


def test_failed_chunk_skipped_and_logged(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.INFO)
    apply = livelosses.apply_entries

    def failing_first_chunk(g: Game, entries: Any) -> Any:
        if entries[0].seq == 1:
            raise RuntimeError("a bad entry")
        return apply(g, entries)

    monkeypatch.setattr(livelosses, "apply_entries", failing_first_chunk)

    gate = threading.Event()
    fake = serve([event("state", state(game, 1)), gate, event("events", "{}")])
    w = window(fake)
    w.wait_for(lambda: following(game) and game.live.cursor == 0)
    launched_flight(game)

    with fake.lock:
        fake.entries.append(plane(1, "dead", "LIVE 1-1"))
        fake.entries.extend(filler(seq) for seq in range(2, 600))
        fake.entries.append(plane(600, "dead", "LIVE 1-2"))
    gate.set()
    w.wait_for(lambda: game.live.cursor == 600 and len(loss_lines(caplog)) == 1)

    [failure] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert failure.getMessage() == (
        "Live losses: applying entries 1..500 failed; skipped"
    )
    assert failure.exc_info is not None
    [line] = loss_lines(caplog)
    assert line.startswith("Live losses: 100 entries, 1 dead, ")
    assert "LIVE 1-2" in game.live.dead
    assert "LIVE 1-1" not in game.live.dead


def test_first_cursor_saved(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saves: list[Game] = []

    def autosave(g: Game) -> bool:
        saves.append(g)
        return True

    monkeypatch.setattr(persistency, "autosave", autosave)

    gate = threading.Event()
    fake = serve([event("state", state(game, 1)), gate, event("events", "{}")])
    w = window(fake)
    w.wait_for(lambda: following(game) and game.live.cursor == 0)
    assert saves == [game]

    with fake.lock:
        fake.entries.extend(filler(seq) for seq in range(1, 3))
    gate.set()
    w.wait_for(lambda: game.live.cursor == 2)
    assert saves == [game]


def end_launches(commands: FakeCommands) -> None:
    """Fails the spawns the launch workers follow and waits for the workers
    to end, so none outlives its test: once the fake is closed, a worker
    would retry until its cap and report to a launcher deleted by then."""
    with commands.lock:
        commands.statuses = ["failed"]
    wait_until(
        lambda: not any(t.name.startswith("launch ") for t in threading.enumerate())
    )


@pytest.fixture
def commands() -> Iterator[FakeCommands]:
    f = FakeCommands()
    f.start()
    yield f
    f.close()


def test_sent_flight_losses_applied_before_confirmed(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        liberation_install, "companion_command_address", lambda: commands.address
    )
    monkeypatch.setattr(
        liberation_install, "companion_command_token", lambda: COMMAND_TOKEN
    )
    commands.statuses = ["waiting"]  # accepted, never confirmed

    gate = threading.Event()
    fake = serve([event("state", state(game, 1)), gate, event("events", "{}")])
    w = window(fake)
    launcher = FlightLauncher(w.link)
    launcher.confirm_warn_s = launcher.confirm_cap_s = 1.0
    launcher.set_game(game)
    try:
        w.wait_for(lambda: following(game) and launcher.receiving)
        flight = plan_by_hand(game, 2)
        squadron = flight.squadron
        owned = squadron.owned_aircraft

        launcher.launch_now(flight)
        w.wait_for(lambda: len(commands.requests) == 1)
        assert launcher.is_busy(flight) and not flight.launched
        assert launcher.launching
        sent = commands.requests[0][0]["group"]["units"]
        names = [u["name"] for u in sent.values()]
        assert game.live.name_map.flight_units(flight) == names

        with fake.lock:
            fake.entries.append(plane(1, "dead", names[0]))
        gate.set()
        w.wait_for(lambda: game.live.cursor == 1)

        assert names[0] in game.live.dead
        assert squadron.owned_aircraft == owned - 1
    finally:
        end_launches(commands)
        launcher.stop()


def ato_text(w: Window, flight: Flight) -> str:
    """The ATO's third line for the flight, as its flight list draws it."""
    model = PackageModel(flight.package, w.game_model)
    row = flight.package.flights.index(flight)
    delegate = FlightDelegate(flight.package, w.game_model)
    return delegate.text_for(model.index(row, 0), 2, 0)


def before_start(flight: Flight) -> datetime:
    """The start of a mission whose clock is ten minutes before the flight's
    start at its minute 0: `state(game, m, start=before_start(flight))`."""
    return flight.flight_plan.startup_time() - timedelta(minutes=10)


def held_line(flight: Flight) -> str:
    return (
        f"Launch: {flight} held: the runway at {flight.departure.name} was "
        "destroyed in this mission"
    )


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


@pytest.fixture
def at_destroyed_runway(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[Flight, list[Item]], tuple[Window, FlightLauncher]]]:
    """Opens the window and a launcher on the campaign's mission, its first
    snapshot nine minutes before `flight`'s start, then destroys the runway of
    the flight's departure (the airfield's `dead` entry, applied). `script` is
    the rest of the stream: the first items are put in front of it, in place,
    so its last items can still be set. Launches go to the fake command port,
    accepted and never confirmed."""
    use_commands(monkeypatch, commands)
    commands.statuses = ["waiting"]
    launchers: list[FlightLauncher] = []

    def open_at(flight: Flight, script: list[Item]) -> tuple[Window, FlightLauncher]:
        field = flight.departure.name
        dead = threading.Event()
        script[0:0] = [
            event("state", state(game, 1, start=before_start(flight))),
            dead,
            event("events", "{}"),
        ]
        fake = serve(script)
        w = window(fake)
        launcher = launcher_on(w, game)
        launchers.append(launcher)
        w.wait_for(lambda: following(game) and launcher.receiving)
        with fake.lock:
            fake.entries.append(
                entry(1, "dead", unit={"name": field, "type": field, "side": 2})
            )
        dead.set()
        w.wait_for(lambda: game.live.cursor == 1)
        return w, launcher

    yield open_at
    end_launches(commands)
    for launcher in launchers:
        launcher.stop()


@pytest.mark.parametrize(
    "start_type",
    [StartType.RUNWAY, StartType.COLD, StartType.WARM, StartType.IN_FLIGHT],
)
def test_flight_held_at_destroyed_runway(
    at_destroyed_runway: Callable[..., tuple[Window, FlightLauncher]],
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
    start_type: StartType,
) -> None:
    """As FROGMOUTH Strike on lake (2026-11-22): a runway start from a field
    whose runway the mission had destroyed; DCS put all four aircraft on the
    field's point in the air, and they collided. A closed runway is closed:
    the flight is not spawned, and it stays past the overdue time."""
    caplog.set_level(logging.INFO)
    flight = plan_by_hand(game, 4)
    flight.start_type = start_type
    later = threading.Event()
    # Three minutes past the flight's start: past the overdue time.
    w, launcher = at_destroyed_runway(
        flight, [later, event("state", state(game, 13, start=before_start(flight)))]
    )
    held: list[Flight] = []
    overdue: list[list[Flight]] = []
    launcher.held.connect(held.append)
    launcher.overdue.connect(overdue.append)

    later.set()
    w.wait_for(lambda: held_line(flight) in messages(caplog))
    launcher.check()  # later ticks find it held again
    launcher.check()
    w.pump()

    assert messages(caplog).count(held_line(flight)) == 1
    assert held == [flight]
    assert overdue == []
    assert commands.requests == []
    assert flight in ato_flights(game)
    assert ato_text(w, flight) == "Unable to take off"


def test_held_flight_launches_when_the_runway_is_repaired(
    at_destroyed_runway: Callable[..., tuple[Window, FlightLauncher]],
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DCS repairs the runway an hour after its destruction, in minute 1: the flight
    goes then, its package's time over target moved, though its start in minute 10 is
    long past."""
    caplog.set_level(logging.INFO)
    flight = plan_by_hand(game, 4)
    start = before_start(flight)
    later, repaired = threading.Event(), threading.Event()
    w, launcher = at_destroyed_runway(
        flight,
        [
            later,
            event("state", state(game, 60, start=start)),
            repaired,
            event("state", state(game, 63, start=start)),
        ],
    )
    overdue: list[list[Flight]] = []
    launcher.overdue.connect(overdue.append)
    later.set()
    w.wait_for(lambda: held_line(flight) in messages(caplog))
    launcher.check()
    assert commands.requests == []

    repaired.set()
    w.wait_for(lambda: len(commands.requests) == 1)

    assert overdue == []
    assert flight in ato_flights(game)
    assert flight.flight_plan.startup_time() >= start + timedelta(minutes=63)


@pytest.mark.parametrize("early", [1, 2, 3])
def test_runway_repaired_during_a_tick(
    at_destroyed_runway: Callable[..., tuple[Window, FlightLauncher]],
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    early: int,
) -> None:
    """The clock runs on during a tick, and the runway opens after its first `early`
    looks at it: a flight held at one look is not overdue at the next."""
    caplog.set_level(logging.INFO)
    flight = plan_by_hand(game, 4)
    later = threading.Event()
    w, launcher = at_destroyed_runway(
        flight, [later, event("state", state(game, 60, start=before_start(flight)))]
    )
    overdue: list[list[Flight]] = []
    launcher.overdue.connect(overdue.append)
    later.set()
    w.wait_for(lambda: held_line(flight) in messages(caplog))

    opens = game.live.cratered[flight.departure.name]
    before = [opens - timedelta(milliseconds=1)] * early
    monkeypatch.setattr(
        LiveStateContext.clock(),
        "now",
        lambda wall=None: before.pop() if before else opens,
    )
    launcher.check()

    assert overdue == []
    assert flight in ato_flights(game)

    before.clear()
    launcher.check()
    w.wait_for(lambda: len(commands.requests) == 1)

    assert overdue == []


def test_launch_now_refuses_held_flight(
    at_destroyed_runway: Callable[..., tuple[Window, FlightLauncher]],
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    flight = plan_by_hand(game, 4)
    field = flight.departure.name
    w, launcher = at_destroyed_runway(flight, [])
    failed: list[tuple[Flight, str]] = []
    launcher.launch_failed.connect(lambda f, message: failed.append((f, message)))

    launcher.launch_now(flight)
    w.pump()

    said = (
        f"{flight} was not launched: the runway at {field} was destroyed in "
        "this mission"
    )
    assert failed == [(flight, said)]
    assert f"Launch: {said}" in [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]
    # Not failed: after Continue it is overdue like any other flight.
    assert launcher.has_failed(flight) is False
    assert not launcher.is_busy(flight) and not flight.launched
    assert commands.requests == []


def test_helicopter_launches_from_destroyed_runway(
    at_destroyed_runway: Callable[..., tuple[Window, FlightLauncher]],
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Helicopters are never held. The campaign's are all at FOBs, so one
    squadron moves to the planes' airfield first; a CAS at the front line (a
    helicopter flies no BARCAP)."""
    caplog.set_level(logging.INFO)
    squadrons = list(game.blue.air_wing.iter_squadrons())
    airfield = next(s.location for s in squadrons if isinstance(s.location, Airfield))
    squadron = next(
        s for s in squadrons if s.aircraft.helicopter and s.untasked_aircraft >= 2
    )
    squadron.relocate_to(airfield)
    package = Package(next(game.theater.conflicts()), game.db.flights, auto_asap=True)
    flight = Flight(package, squadron, 2, FlightType.CAS, StartType.COLD, None)
    package.add_flight(flight)
    flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    game.blue.ato.add_package(package)
    assert flight.departure is airfield
    due = threading.Event()
    # A minute past the flight's start: due.
    w, launcher = at_destroyed_runway(
        flight, [due, event("state", state(game, 11, start=before_start(flight)))]
    )

    due.set()
    w.wait_for(lambda: len(commands.requests) == 1)

    assert airfield.name in game.live.cratered
    assert held_line(flight) not in messages(caplog)


def test_held_flight_overdue_after_new_mission(
    at_destroyed_runway: Callable[..., tuple[Window, FlightLauncher]],
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Continue's mission has the runway whole again: the flight is no longer
    held, and overdue like any other, so the window deletes it."""
    caplog.set_level(logging.INFO)
    flight = plan_by_hand(game, 4)
    start = before_start(flight)
    later, next_mission = threading.Event(), threading.Event()
    script: list[Item] = [
        later,
        event("state", state(game, 13, start=start)),
        next_mission,
        "",  # the campaign's next mission, under its new marker
    ]
    w, launcher = at_destroyed_runway(flight, script)
    overdue: list[list[Flight]] = []
    launcher.overdue.connect(overdue.append)
    later.set()
    w.wait_for(lambda: held_line(flight) in messages(caplog))
    assert overdue == []

    game.live.new_marker()  # as Continue writes the campaign's next mission
    script[-1] = event("state", state(game, 13, boot="b2", start=start))
    next_mission.set()
    w.wait_for(lambda: bool(overdue))

    assert game.live.cratered == {}
    assert overdue[0] == [flight]
    assert commands.requests == []


#: A unit's (inAir, spd) in a snapshot: parked, taxiing, flying.
GROUND = (False, 0.0)
TAXI = (False, 8.0)
AIR = (True, 150.0)


def live_group(*units: tuple[bool, float]) -> dict[str, Any]:
    """Group `LIVE 1` as a snapshot has it, its units `LIVE 1-1`, ... each
    `(inAir, spd)`."""
    return {
        "name": "LIVE 1",
        "cat": 0,
        "side": 2,
        "units": [
            {
                "name": f"LIVE 1-{n}",
                "type": "F-16C_50",
                "x": 1000.0 * n,
                "y": 2000.0,
                "spd": spd,
                "inAir": in_air,
            }
            for n, (in_air, spd) in enumerate(units, start=1)
        ],
    }


class Feed:
    """The campaign's mission on the window, fed one item at a time: the
    stream waits on a gate after each, and the next goes in behind it."""

    def __init__(self, game: Game, fake: FakeCompanion, w: Window) -> None:
        self.game = game
        self.fake = fake
        self.w = w
        self.minute = 1
        self.script = fake.scripts[0]
        self.gate = cast(threading.Event, self.script[-1])

    def _next(self, item: str) -> None:
        gate, self.gate = self.gate, threading.Event()
        self.script += [item, self.gate]
        gate.set()

    def snapshot(self, *groups: dict[str, Any]) -> None:
        """Sends the mission's next minute with `groups` and waits for it."""
        self.minute += 1
        minute = self.minute
        self._next(event("state", state(self.game, minute, groups=list(groups))))
        self.w.wait_for(
            lambda: (s := LiveStateContext.get()) is not None and s.minute == minute
        )

    def entries(self, *entries: dict[str, Any]) -> None:
        """Puts `entries` in the event log and waits until they are read."""
        with self.fake.lock:
            self.fake.entries.extend(entries)
        self._next(event("events", "{}"))
        last = entries[-1]["seq"]
        self.w.wait_for(lambda: self.game.live.cursor == last)


@pytest.fixture
def feed(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
) -> Callable[[], Feed]:
    """Opens the window on the campaign's mission, followed from its first
    snapshot (minute 1, no groups)."""

    def open_feed() -> Feed:
        fake = serve([event("state", state(game, 1)), threading.Event()])
        w = window(fake)
        w.wait_for(lambda: following(game))
        return Feed(game, fake, w)

    return open_feed


def test_launched_flight_status_follows_its_units(
    feed: Callable[[], Feed], game: Game
) -> None:
    f = feed()
    flight = launched_flight(game)

    f.snapshot(live_group(GROUND, GROUND))
    assert ato_text(f.w, flight) == "On the ground"
    f.snapshot(live_group(TAXI, TAXI))
    assert ato_text(f.w, flight) == "Taxiing"
    f.snapshot(live_group(AIR, AIR))
    assert ato_text(f.w, flight) == "In Flight"


def test_snapshot_parsed_once(
    feed: Callable[[], Feed], game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = feed()
    parsed: list[str] = []

    def counted(text: str) -> LiveSnapshot:
        parsed.append(text)
        return parse_snapshot(text)

    monkeypatch.setattr(link, "parse_snapshot", counted)
    monkeypatch.setattr(liverecord, "parse_snapshot", counted)

    f.snapshot()

    assert len(parsed) == 1


def test_status_tie_keeps_current(feed: Callable[[], Feed], game: Game) -> None:
    f = feed()
    flight = launched_flight(game)
    f.snapshot(live_group(TAXI, TAXI))
    assert ato_text(f.w, flight) == "Taxiing"

    f.snapshot(live_group(AIR, TAXI))

    assert ato_text(f.w, flight) == "Taxiing"


@pytest.mark.parametrize(
    "units, text", [((AIR, AIR), "In Flight"), ((TAXI, TAXI), "Taxiing")]
)
def test_status_kept_when_units_missing(
    feed: Callable[[], Feed],
    game: Game,
    units: tuple[tuple[bool, float], ...],
    text: str,
) -> None:
    """A snapshot without the flight's group (despawned, or all of it dead)
    keeps the status it had."""
    f = feed()
    flight = launched_flight(game)
    f.snapshot(live_group(*units))
    assert ato_text(f.w, flight) == text

    f.snapshot()

    assert ato_text(f.w, flight) == text


def test_dead_units_do_not_count(feed: Callable[[], Feed], game: Game) -> None:
    """Two of four dead (still in the snapshot, on the ground at 0): the two
    living ones taxiing are the whole flight."""
    f = feed()
    flight = launched_flight(game, 4)
    f.entries(plane(1, "dead", "LIVE 1-1"), plane(2, "dead", "LIVE 1-2"))
    assert {"LIVE 1-1", "LIVE 1-2"} <= game.live.dead

    f.snapshot(live_group(GROUND, GROUND, TAXI, TAXI))

    assert ato_text(f.w, flight) == "Taxiing"


@pytest.mark.parametrize(
    "start_type, text",
    [(StartType.RUNWAY, "On the ground"), (StartType.IN_FLIGHT, "In Flight")],
)
def test_spawned_flight_status_from_start_type(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    start_type: StartType,
    text: str,
) -> None:
    """Right after the spawn, before a snapshot has it: a ground start is on
    the ground, an air start in flight."""
    use_commands(monkeypatch, commands)
    commands.statuses = ["spawned"]
    w = window(serve([event("state", state(game, 1))]))
    launcher = launcher_on(w, game)
    try:
        w.wait_for(lambda: following(game) and launcher.receiving)
        flight = plan_by_hand(game, 2)
        flight.start_type = start_type

        launcher.launch_now(flight)
        w.wait_for(lambda: flight.launched)

        assert len(commands.requests) == 1
        assert ato_text(w, flight) == text
    finally:
        end_launches(commands)
        launcher.stop()


def test_spawn_confirmed_after_mission_turned_foreign(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(
        liberation_install, "companion_command_address", lambda: commands.address
    )
    monkeypatch.setattr(
        liberation_install, "companion_command_token", lambda: COMMAND_TOKEN
    )
    commands.statuses = ["waiting"]  # accepted, not confirmed yet
    flight = plan_by_hand(game, 2)
    # The mission started 30 s before the flight: due from the first
    # snapshot (minute 1) until after the last (minute 2), within OVERDUE_S.
    start = flight.flight_plan.startup_time() - timedelta(seconds=30)

    foreign_gate, own_gate = threading.Event(), threading.Event()
    fake = serve(
        [
            event("state", state(game, 1, start=start)),
            foreign_gate,
            event("state", state(game, 1, boot="b2", own=False, start=start)),
            own_gate,
            event("state", state(game, 2, start=start)),
        ]
    )
    w = window(fake)
    launcher = FlightLauncher(w.link)
    launcher.confirm_warn_s = launcher.confirm_cap_s = 30.0
    launcher.confirm_poll_s = 0.05
    ended: list[tuple[Flight, str]] = []
    launcher.launch_failed.connect(lambda f, message: ended.append((f, message)))
    launcher.set_game(game)
    try:
        w.wait_for(lambda: following(game) and launcher.receiving)
        launcher.launch_now(flight)
        w.wait_for(lambda: len(commands.requests) == 1)

        foreign_gate.set()
        w.wait_for(lambda: "another mission" in w.link.status_text())
        with commands.lock:
            commands.statuses = ["spawned"]
        w.wait_for(lambda: not launcher.is_busy(flight))

        assert flight.launched is False
        assert flight.live_group_name is None
        said = (
            f"{flight} spawned after the campaign's mission stopped being "
            "followed; it launches again"
        )
        assert f"Launch: {said}" in [r.getMessage() for r in caplog.records]
        assert ended == [(flight, said)]  # the launch ends on screen

        with commands.lock:
            commands.statuses = ["waiting"]
        own_gate.set()
        w.wait_for(lambda: len(commands.requests) == 2)
        names = [u["name"] for u in commands.requests[1][0]["group"]["units"].values()]
        assert game.live.name_map.flight_units(flight) == names
        with commands.lock:
            commands.statuses = ["spawned"]
        w.wait_for(lambda: flight.launched)
    finally:
        launcher.stop()


def test_edit_flight_dialog_defers_removal(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = threading.Event()
    fake = serve([event("state", state(game, 1)), gate, event("events", "{}")])
    w = window(fake)
    w.wait_for(lambda: following(game) and game.live.cursor == 0)
    monkeypatch.setattr(Dialog, "game_model", w.game_model)
    monkeypatch.setattr(Dialog, "edit_flight_dialog", None)

    uiconstants.load_event_icons()  # the dialog's window icon
    # Opened before the launch: a launched flight's dialog does not open.
    flight = plan_by_hand(game, 2)
    package_model: PackageModel = w.game_model.ato_model.package_models.acquire(
        flight.package
    )
    Dialog.open_edit_flight_dialog(package_model, flight)
    dialog = Dialog.edit_flight_dialog
    assert dialog is not None and dialog.isVisible()
    flight.launched = True
    flight.live_group_name = "LIVE 1"
    game.live.name_map.add_launched(flight, ["LIVE 1-1", "LIVE 1-2"])

    with fake.lock:
        fake.entries.append(plane(1, "dead", "LIVE 1-1"))
        fake.entries.append(plane(2, "dead", "LIVE 1-2"))
    gate.set()
    w.wait_for(lambda: game.live.cursor == 2)
    assert flight in ato_flights(game)

    dialog.reject()
    w.pump()
    assert flight not in ato_flights(game)
    assert any(flight.id in e.deleted_flights for e in w.map_events)


def test_package_dialog_defers_finished_flight(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = threading.Event()
    fake = serve([event("state", state(game, 1)), gate, event("events", "{}")])
    w = window(fake)
    w.wait_for(lambda: following(game) and game.live.cursor == 0)
    monkeypatch.setattr(Dialog, "game_model", w.game_model)
    monkeypatch.setattr(Dialog, "edit_package_dialog", None)

    uiconstants.load_event_icons()  # the dialog's window icon
    flight = launched_flight(game)
    squadron = flight.squadron
    package_model: PackageModel = w.game_model.ato_model.package_models.acquire(
        flight.package
    )
    Dialog.open_edit_package_dialog(package_model)
    dialog = Dialog.edit_package_dialog
    assert dialog is not None and dialog.isVisible()

    with fake.lock:
        fake.entries.append(plane(1, "dead", "LIVE 1-1"))
        fake.entries.append(plane(2, "land", "LIVE 1-2"))
    gate.set()
    w.wait_for(lambda: game.live.cursor == 2)
    assert flight in ato_flights(game)
    assert not any(flight.id in e.deleted_flights for e in w.map_events)

    dialog.reject()
    w.pump()
    assert flight not in ato_flights(game)
    assert any(flight.id in e.deleted_flights for e in w.map_events)
    held = sum(f.count for f in ato_flights(game) if f.squadron is squadron)
    held += 1  # the landed one, in turnaround
    assert squadron.untasked_aircraft == squadron.owned_aircraft - held


def test_new_package_dialog_keeps_what_it_holds(
    feed: Callable[[], Feed], game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A squadron counted again leaves the aircraft and pilots of a package not
    saved yet alone, until its dialog is gone."""
    f = feed()
    monkeypatch.setattr(Dialog, "game_model", f.w.game_model)
    monkeypatch.setattr(Dialog, "new_package_dialog", None)
    uiconstants.load_event_icons()  # the dialog's window icon
    squadron = next(
        s
        for s in game.blue.air_wing.iter_squadrons()
        if s.untasked_aircraft >= 8 and s.capable_of(FlightType.BARCAP)
    )
    flying = plan_by_hand(game, 3, squadron)
    flying.launched = True
    flying.live_group_name = "LIVE 1"
    names = ["LIVE 1-1", "LIVE 1-2", "LIVE 1-3"]
    game.live.name_map.add_launched(flying, names)
    Dialog.open_new_package_dialog(squadron.location)
    dialog = Dialog.new_package_dialog
    assert dialog is not None and dialog.isVisible()
    package = dialog.package_model.package
    new = Flight(package, squadron, 2, FlightType.BARCAP, StartType.COLD, None)
    dialog.add_flight(new)
    chosen = [p for p in new.roster.iter_pilots() if p is not None]
    assert len(chosen) == 2

    def free_of(flights: int) -> bool:
        """Whether the squadron has free what these many aircraft in flights
        leave."""
        return squadron.untasked_aircraft == squadron.owned_aircraft - flights

    def held(flying: int) -> bool:
        return free_of(flying + 2) and not any(
            p in squadron.available_pilots for p in chosen
        )

    assert held(3)

    f.entries(plane(1, "dead", "LIVE 1-1"))
    assert held(2)

    captured = next(
        cp
        for cp in game.theater.controlpoints
        if isinstance(cp, Airfield) and cp.captured.is_red
    )
    place = captured.airport.name
    f.entries(entry(2, "base_captured", place=place, side=2))
    assert captured.captured.is_blue
    assert held(2)

    # Gone with its window, neither saved nor cancelled.
    shiboken6.delete(dialog)
    f.entries(plane(3, "dead", "LIVE 1-2"))
    assert free_of(1)
    assert all(p in squadron.available_pilots for p in chosen)


def test_drain_stops_when_nothing_held(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    turns: list[Callable[[], None]] = []

    def single_shot(_ms: int, slot: Callable[[], None]) -> None:
        turns.append(slot)

    monkeypatch.setattr(livelosses.QTimer, "singleShot", single_shot)

    gate = threading.Event()
    fake = serve([event("state", state(game, 1)), gate, event("events", "{}")])
    w = window(fake)
    w.wait_for(lambda: following(game) and game.live.cursor == 0)

    with fake.lock:
        fake.entries.extend(filler(seq) for seq in range(1, 1201))
    gate.set()
    w.wait_for(lambda: game.live.cursor == 500)
    assert len(turns) == 1
    turns[0]()
    assert game.live.cursor == 1000 and len(turns) == 2
    turns[1]()
    assert game.live.cursor == 1200 and len(turns) == 2


def test_spawn_confirmed_while_link_stale_launched(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stale link may still carry the campaign's mission: a spawn confirmed
    then is launched, never sent a second time."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(companionlinkcontroller, "STALE_S", 1.0)
    monkeypatch.setattr(companionlinkcontroller, "STALE_CHECK_MS", 50)
    monkeypatch.setattr(
        liberation_install, "companion_command_address", lambda: commands.address
    )
    monkeypatch.setattr(
        liberation_install, "companion_command_token", lambda: COMMAND_TOKEN
    )
    commands.statuses = ["waiting"]
    fake = serve([event("state", state(game, 1))])
    w = window(fake)
    launcher = FlightLauncher(w.link)
    launcher.confirm_warn_s = launcher.confirm_cap_s = 30.0
    launcher.confirm_poll_s = 0.05
    launcher.set_game(game)
    try:
        w.wait_for(lambda: following(game) and launcher.receiving)
        flight = plan_by_hand(game, 2)
        launcher.launch_now(flight)
        w.wait_for(lambda: len(commands.requests) == 1)

        w.wait_for(
            lambda: w.link.status_text()
            == "Companion: waiting for a mission on the server"
        )
        assert not following(game)
        with commands.lock:
            commands.statuses = ["spawned"]
        w.wait_for(lambda: not launcher.is_busy(flight))

        assert flight.launched is True
        # The map is told, so it stops letting the route's pins be dragged.
        assert any(
            js.id == flight.id and js.launched
            for e in w.map_events
            for js in GameUpdateEventsJs.from_events(e, game).updated_flights
        )
        assert not [r for r in caplog.records if "it launches again" in r.getMessage()]
        assert len(commands.requests) == 1
    finally:
        launcher.stop()


def test_launcher_refuses_foreign_mission(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(
        liberation_install, "companion_command_address", lambda: commands.address
    )
    monkeypatch.setattr(
        liberation_install, "companion_command_token", lambda: COMMAND_TOKEN
    )
    commands.statuses = ["spawned"]
    foreign_gate = threading.Event()
    fake = serve(
        [
            event("state", state(game, 1)),
            foreign_gate,
            event("state", state(game, 1, boot="b2", own=False)),
        ]
    )
    w = window(fake)
    launcher = FlightLauncher(w.link)
    launcher.set_game(game)
    try:
        w.wait_for(lambda: following(game) and launcher.receiving)
        foreign_gate.set()
        w.wait_for(lambda: "another mission" in w.link.status_text())
        assert launcher.receiving
        flight = plan_by_hand(game, 2)

        launcher.launch_now(flight)
        w.pump()

        said = (
            f"Launch: the running mission is not this campaign's; {flight} "
            "not launched"
        )
        assert said in [r.getMessage() for r in caplog.records]
        assert not launcher.is_busy(flight) and not flight.launched
        assert not launcher.launching
        assert game.live.name_map.flight_units(flight) == []
        assert commands.requests == []
    finally:
        launcher.stop()


def test_autosave_every_ten_minutes(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)

    gate = threading.Event()
    fake = serve(
        [
            event("state", state(game, 3)),
            gate,
            event("state", state(game, 4, boot="b2", own=False)),
        ]
    )
    w = window(fake)
    now = [1000.0]
    busy = [False]
    autosave = DynamicAutosave(w.link, lambda: busy[0], clock=lambda: now[0])
    autosave.set_game(game)
    path = persistency.dynamic_autosave_path()

    def at(seconds: float) -> bool:
        """The timer's check `seconds` after the game was set; whether the
        autosave is there."""
        now[0] = 1000.0 + seconds
        autosave.check()
        return path.exists()

    def autosave_lines() -> list[str]:
        return [
            r.getMessage()
            for r in caplog.records
            if AUTOSAVE_LINE.fullmatch(r.getMessage())
        ]

    try:
        w.wait_for(lambda: following(game) and game.live.cursor == 0)
        # Live losses autosaved the first cursor; the timer's are checked here.
        path.unlink(missing_ok=True)

        assert not at(599)
        busy[0] = True
        assert not at(600), "a flight is launching"
        busy[0] = False
        assert not at(659)
        assert at(660)

        saved = persistency.load_game(str(path))
        assert saved is not None and saved.dynamic_campaign
        assert saved.live.marker == game.live.marker
        assert saved.live.tick is not None and saved.live.tick.minute == 3
        [line] = autosave_lines()
        match = AUTOSAVE_LINE.fullmatch(line)
        assert match is not None and match.group(1) == str(path)

        gate.set()
        w.wait_for(lambda: not following(game))
        path.unlink()
        assert not at(1300), "another mission is running"
        assert len(autosave_lines()) == 1
    finally:
        autosave.set_game(None)


class Boxes:
    """`QMessageBox`'s static methods, recorded as (method, title, text); a
    question is answered `answer`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.shown: list[tuple[str, str, str]] = []
        self.answer = QMessageBox.StandardButton.No
        for method in ("question", "information", "warning", "critical"):
            monkeypatch.setattr(QMessageBox, method, self._recorder(method))

    def _recorder(self, method: str) -> Any:
        def show(_parent: Any, title: str, text: str, *_args: Any) -> Any:
            self.shown.append((method, title, text))
            if method == "question":
                return self.answer
            return QMessageBox.StandardButton.Ok

        return staticmethod(show)


@pytest.fixture
def boxes(monkeypatch: pytest.MonkeyPatch) -> Boxes:
    return Boxes(monkeypatch)


def use_commands(monkeypatch: pytest.MonkeyPatch, commands: FakeCommands) -> None:
    """Launches go to the fake command port."""
    monkeypatch.setattr(
        liberation_install, "companion_command_address", lambda: commands.address
    )
    monkeypatch.setattr(
        liberation_install, "companion_command_token", lambda: COMMAND_TOKEN
    )


def test_spawn_id_recorded_when_asked(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_commands(monkeypatch, commands)
    commands.spawn_id = "s-7"
    commands.statuses = ["waiting"]  # accepted, never confirmed
    w = window(serve([event("state", state(game, 1))]))
    launcher = FlightLauncher(w.link)
    launcher.confirm_warn_s = launcher.confirm_cap_s = 30.0
    launcher.confirm_poll_s = 0.05
    launcher.set_game(game)
    try:
        w.wait_for(lambda: following(game) and launcher.receiving)
        flight = plan_by_hand(game, 2)
        launcher.launch_now(flight)

        def saved_spawn() -> Optional[int]:
            game.live.mark_saved(LiveStateContext.clock().model_time())
            assert game.live.saved_at is not None
            return game.live.saved_at.spawn

        w.wait_for(lambda: saved_spawn() == 7)
        assert launcher.is_busy(flight) and not flight.launched
    finally:
        end_launches(commands)
        launcher.stop()


class NoMap(QWidget):
    """The main window's map without its web view (Qt WebEngine does not run
    on the offscreen platform here)."""

    def __init__(self, *_args: Any) -> None:
        super().__init__()


@pytest.fixture
def main_window(
    app: QApplication,
    boxes: Boxes,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[Callable[..., QLiberationWindow]]:
    """Opens Retribution's main window on `game`, its link on `fake` (none
    for a game without a link); its geometry kept in `tmp_path`."""
    made: list[QLiberationWindow] = []
    monkeypatch.setattr(liberation_window, "QLiberationMap", NoMap)
    settings = str(tmp_path / "qt-ui.ini")
    monkeypatch.setattr(
        QLiberationWindow,
        "_qsettings",
        lambda _self: QSettings(settings, QSettings.Format.IniFormat),
    )
    monkeypatch.setattr(EventStream, "put_nowait", lambda _events: None)
    liberation_theme.set_theme_index(liberation_theme.DEFAULT_THEME_INDEX)
    uiconstants.load_icons()
    if GameUpdateSignal.get_instance() is None:
        GameUpdateSignal()

    def open_window(fake: Optional[FakeCompanion], game: Game) -> QLiberationWindow:
        if fake is not None:
            monkeypatch.setattr(
                liberation_install, "companion_address", lambda: fake.address
            )
            monkeypatch.setattr(liberation_install, "companion_token", lambda: TOKEN)
        # Their packages are not what these tests are about.
        game.settings.commander_mode_blue = CommanderMode.OFF
        game.settings.commander_mode_red = CommanderMode.OFF
        win = QLiberationWindow(
            game, UiFlags(dev_ui_webserver=False, show_sim_speed_controls=False)
        )
        made.append(win)
        return win

    yield open_window
    signal = GameUpdateSignal.get_instance()
    for win in made:
        signal.gameupdated.disconnect(win.setGame)
        signal.debriefingReceived.disconnect(win.onDebriefing)
        signal.game_state_changed.disconnect(win.onEndGame)
        signal.gameupdated.disconnect(win.top_panel.setGame)
        signal.budgetupdated.disconnect(win.top_panel.budget_update)
        win.dynamic_autosave.set_game(None)
        win.flight_launcher.stop()
        win.command_watch.stop()
        win.companion_link.stop()
        # Gone, so a later window's close does not close it again.
        win.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    LiveStateContext.set(None)


def pumped_until(app: QApplication, cond: Callable[[], bool]) -> None:
    """Turns the Qt event loop until `cond` holds."""

    def pumped() -> bool:
        app.processEvents()
        return cond()

    wait_until(pumped, timeout=DEADLINE)


def autosave_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if AUTOSAVE_LINE.fullmatch(r.getMessage())
    ]


def mtime(path: Path) -> Optional[int]:
    return path.stat().st_mtime_ns if path.exists() else None


def test_autosave_after_launch(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    use_commands(monkeypatch, commands)
    commands.statuses = ["waiting"]
    win = main_window(serve([event("state", state(game, 1))]), game)
    launcher = win.flight_launcher
    launcher.confirm_poll_s = 0.05
    path = persistency.dynamic_autosave_path()
    pumped_until(app, lambda: following(game) and game.live.cursor == 0)
    pumped_until(app, lambda: launcher.receiving)
    before = mtime(path)  # live losses saved the first cursor
    flight = plan_by_hand(game, 2)

    launcher.launch_now(flight)
    pumped_until(app, lambda: len(commands.requests) == 1)
    app.processEvents()
    assert mtime(path) == before, "not while the flight is launching"
    with commands.lock:
        commands.statuses = ["spawned"]
    pumped_until(app, lambda: flight.launched)

    assert mtime(path) != before
    saved = persistency.load_game(str(path))
    assert saved is not None
    [in_flight] = [f for f in ato_flights(saved) if f.launched]
    assert in_flight.live_group_name == flight.live_group_name is not None
    assert len(autosave_lines(caplog)) == 1


def test_failed_launch_shown_when_the_user_is_to_act(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    use_commands(monkeypatch, commands)
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    commands.refuse = (409, "not now")
    flight = plan_by_hand(game, 2)
    need = NeedKey(NeedKind.CAP, "")
    # A minute past the flight's start: due.
    now = state(game, 11, start=before_start(flight))
    win = main_window(serve([event("state", now)]), game)
    win.war_commander.stop()
    launcher = win.flight_launcher
    pumped_until(app, lambda: following(game) and launcher.receiving)

    def shown() -> int:
        """How many boxes the last launch showed, once it has failed."""
        pumped_until(app, lambda: launcher.has_failed(flight))
        assert "Launch failed: " in caplog.text and "not now" in caplog.text
        caplog.clear()
        found = win.findChildren(QMessageBox)
        for box in found:
            box.close()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        return len(found)

    def again() -> int:
        clock = LiveStateContext.clock().now()
        assert clock is not None and launcher.try_again(flight, clock)
        return shown()

    flight.package.need = need
    game.settings.commander_mode_blue = CommanderMode.FIXED
    launcher.check()
    assert shown() == 0
    assert again() == 0
    launcher.launch_now(flight)
    assert shown() == 1, "the user pressed Launch"
    assert again() == 0
    game.settings.commander_mode_blue = CommanderMode.OFF
    assert again() == 1, "it waits for the user now"
    game.settings.commander_mode_blue = CommanderMode.FIXED
    flight.package.need = None
    assert again() == 1, "planned by hand"


def test_autosave_on_quit(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    boxes: Boxes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    win = main_window(serve([event("state", state(game, 1))]), game)
    path = persistency.dynamic_autosave_path()
    pumped_until(app, lambda: following(game) and game.live.cursor == 0)
    path.unlink()  # live losses saved the first cursor

    boxes.answer = QMessageBox.StandardButton.No
    win.close()

    assert [b[1] for b in boxes.shown] == ["Quit Retribution?"]
    saved = persistency.load_game(str(path))
    assert saved is not None and saved.live.marker == game.live.marker
    assert len(autosave_lines(caplog)) == 1


def test_autosave_on_quit_waits_for_launch(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    boxes: Boxes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A launch in progress for longer than `QUIT_WAIT_S` is waited for that
    long, then the autosave is written anyway."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(dynamicautosave, "QUIT_WAIT_S", 0.2)
    use_commands(monkeypatch, commands)
    commands.statuses = ["waiting"]  # accepted, not confirmed
    win = main_window(serve([event("state", state(game, 1))]), game)
    launcher = win.flight_launcher
    launcher.confirm_warn_s = launcher.confirm_cap_s = 30.0
    launcher.confirm_poll_s = 0.05
    path = persistency.dynamic_autosave_path()
    pumped_until(app, lambda: following(game) and game.live.cursor == 0)
    pumped_until(app, lambda: launcher.receiving)
    flight = plan_by_hand(game, 2)
    launcher.launch_now(flight)
    pumped_until(app, lambda: len(commands.requests) == 1)
    path.unlink()  # live losses saved the first cursor

    boxes.answer = QMessageBox.StandardButton.No
    started = time.monotonic()
    try:
        win.close()
        waited = time.monotonic() - started
    finally:
        end_launches(commands)

    assert waited >= 0.2
    assert path.exists()
    assert len(autosave_lines(caplog)) == 1
    messages = [r.getMessage() for r in caplog.records]
    assert "Autosave: a flight is still launching after 0.2 s; saving anyway" in (
        messages
    )


def test_quit_normal_campaign_no_dynamic_autosave(
    app: QApplication,
    saved_games: Path,
    main_window: Callable[..., QLiberationWindow],
    boxes: Boxes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    game = new_game(dynamic=False, squadrons_start_full=True, campaign_file=CAMPAIGN)
    game.pass_turn(no_action=True)
    persistency.dynamic_autosave_path().unlink(missing_ok=True)
    win = main_window(None, game)

    boxes.answer = QMessageBox.StandardButton.No
    win.close()

    assert [b[1] for b in boxes.shown] == ["Quit Retribution?"]
    assert not persistency.dynamic_autosave_path().exists()
    assert autosave_lines(caplog) == []


# The pick-up: a loaded save follows the running mission only when it is the
# save's own, however long after the save; no other mission of the save is
# followed any more.

#: The status while the pick-up waits for the command port.
AWAITING = "Companion: waiting for the command port to check the running mission"


class FollowedSave:
    """A save of the `game` fixture's game, made while it followed its mission
    `b1`/1 at model time 1000: `LIVE 1` launched into it as spawn `s-4`,
    another flight planned, due at the mission's minute 3, the event log's
    cursor at 0."""

    def __init__(self, game: Game, path: Path) -> None:
        live = game.live
        planned = plan_by_hand(game, 2)
        planned_start = planned.flight_plan.startup_time()
        #: The mission's start, 90 s before the planned flight's: at minute 3
        #: the flight is due, within OVERDUE_S of its start.
        self.start = planned_start - timedelta(seconds=90)
        running = parse_snapshot(state(game, 16, start=self.start, model_time=1000.0))
        live.receive(EventBatch((), through=0))
        assert live.decide(running) is MissionVerdict.OWN
        flight = launched_flight(game)
        assert flight.flight_plan.startup_time() <= planned_start
        live.spawn_asked(4)
        clock = LiveStateContext.clock()
        clock.update(running, 0.0)
        clock.hold(0.0)
        try:
            self.game = save_and_load(game, path)
        finally:
            LiveStateContext.set(None)
        assert self.game.live.awaiting_pickup
        assert self.game.live.saved_at == SavedAt(("b1", 1), 1000.0, 4)
        [self.launched] = [f for f in ato_flights(self.game) if f.launched]
        [self.planned] = [f for f in ato_flights(self.game) if not f.launched]

    def running(self, minute: int, model_time: float) -> str:
        """The snapshot of the saved mission at `minute`, its model time
        `model_time`."""
        return event(
            "state",
            state(self.game, minute, start=self.start, model_time=model_time),
        )


@pytest.fixture
def followed_save(game: Game, tmp_path: Path) -> FollowedSave:
    return FollowedSave(game, tmp_path / "followed.retribution")


def launcher_on(w: Window, game: Game) -> FlightLauncher:
    """A launcher on the window's link for `game`, following each spawn up to
    30 s."""
    launcher = FlightLauncher(w.link)
    launcher.confirm_warn_s = launcher.confirm_cap_s = 30.0
    launcher.confirm_poll_s = 0.05
    launcher.set_game(game)
    return launcher


def test_pickup_follows_saved_mission(
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", None, ()),
        SpawnInfo(5, "Other 1", 2, "failed", None, ()),
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    commands.statuses = ["waiting"]
    loaded = followed_save.game
    fake = serve([followed_save.running(3, 1180.0)])
    with fake.lock:
        fake.entries.append(plane(1, "dead", "LIVE 1-1"))

    w = window(fake, loaded)
    launcher = launcher_on(w, loaded)
    try:
        w.wait_for(lambda: following(loaded) and "LIVE 1-1" in loaded.live.dead)
        assert w.link.status_text() == (
            "DCS Companion time: 19 minutes\n"
            "Picked up the running mission, 3 minutes after the save"
        )
        assert w.link.pickup_note == (
            "Picked up the running mission, 3 minutes after the save"
        )
        assert loaded.live.cursor == 1
        assert (
            "Pick-up: picked up boot b1 session 1, 180 s after the save, "
            "1 entries replayed, 0 spawns adopted, 0 overdue deleted"
        ) in (r.getMessage() for r in caplog.records)
        assert len(commands.lists) == 1, "the check asks once"

        w.wait_for(lambda: launcher.receiving)
        launcher.check()
        w.wait_for(lambda: len(commands.requests) == 1)
        launcher.check()
        w.pump()
        [(sent, _)] = commands.requests
        names = [u["name"] for u in sent["group"]["units"].values()]
        assert loaded.live.name_map.flight_units(followed_save.planned) == names
        launched = followed_save.launched
        assert launched.launched and launched.live_group_name == "LIVE 1"
        assert not launcher.is_busy(launched)
    finally:
        end_launches(commands)
        launcher.stop()


def test_pickup_other_mission_applies_nothing(
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The save is opened while another mission runs, after a later mission
    of the campaign replaced the save's (the 2026-11-28 case): the save's
    own mission's entries since the save are dropped, nothing is launched."""
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    commands.spawns = []
    commands.spawns_mission = ("b2", 1, 180.0)
    loaded = followed_save.game
    later = LiveRecord()
    later.campaign, later.marker = loaded.live.campaign, "a-later-mission"
    saveindex.record_mission(
        persistency.save_dir(),
        later,
        "later.miz",
        datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    other = state(loaded, 3, boot="b2", own=False, start=followed_save.start)
    fake = serve([event("state", other)])
    fake.boot = "b2"
    with fake.lock:
        fake.entries.append(plane(1, "dead", "LIVE 1-1"))

    w = window(fake, loaded)
    launcher = launcher_on(w, loaded)
    try:
        w.wait_for(lambda: loaded.live.cursor == 1 and launcher.receiving)
        assert w.link.status_text() == FOLLOWED_NOT
        assert w.link.pickup_note is None
        assert not following(loaded) and not loaded.live.awaiting_pickup
        assert "LIVE 1-1" not in loaded.live.dead
        assert LiveStateContext.get() is None, "the mission is not drawn"
        assert w.live_maps() == []

        launcher.check()
        w.pump()
        assert commands.requests == []
        assert not followed_save.planned.launched
    finally:
        launcher.stop()


def test_pickup_waits_for_command_port(
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_commands(monkeypatch, commands)
    commands.spawns = [SpawnInfo(4, "LIVE 1", 2, "spawned", None, ())]
    commands.spawns_mission = ("b1", 1, 1180.0)
    assert commands.server is not None
    port = commands.server.server_address[1]
    commands.close()  # the companion restarting
    loaded = followed_save.game
    gate = threading.Event()
    fake = serve(
        [
            followed_save.running(3, 1180.0),
            gate,
            followed_save.running(4, 1240.0),
        ]
    )
    with fake.lock:
        fake.entries.append(plane(1, "dead", "LIVE 1-1"))

    w = window(fake, loaded)
    w.wait_for(lambda: w.link.status_text() == AWAITING)
    assert not following(loaded) and loaded.live.awaiting_pickup
    assert LiveStateContext.get() is None
    w.wait_for(lambda: loaded.live.has_held)
    w.pump()
    assert loaded.live.cursor == 0 and "LIVE 1-1" not in loaded.live.dead

    commands.start(port)
    gate.set()
    w.wait_for(lambda: following(loaded) and "LIVE 1-1" in loaded.live.dead)
    # At minute 4 the planned flight is past its start by more than OVERDUE_S.
    assert w.link.status_text() == (
        "DCS Companion time: 20 minutes\n"
        "Picked up the running mission, 3 minutes after the save\n"
        "1 overdue flights deleted"
    )
    assert len(commands.lists) == 1


def test_spawn_confirmed_into_moved_on_mission(
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A spawn sent into the campaign's mission, confirmed after a pick-up
    check refused that mission, leaves its flight not launched: it launches
    again into the campaign's next mission."""
    caplog.set_level(logging.INFO)
    use_commands(monkeypatch, commands)
    commands.statuses = ["waiting"]  # accepted, not confirmed yet
    flight = plan_by_hand(game, 2)
    start = flight.flight_plan.startup_time()  # due from the first snapshot

    moved_gate, next_gate = threading.Event(), threading.Event()
    script: list[Item] = [
        event("state", state(game, 1, start=start)),
        moved_gate,
        event("state", state(game, 2, start=start)),
        next_gate,
        "",  # the campaign's next mission, under its new marker
    ]
    w = window(serve(script))
    launcher = launcher_on(w, game)
    ended: list[tuple[Flight, str]] = []
    launcher.launch_failed.connect(lambda f, message: ended.append((f, message)))
    try:
        w.wait_for(lambda: following(game) and launcher.receiving)
        launcher.launch_now(flight)
        w.wait_for(lambda: len(commands.requests) == 1)

        # The check refuses the running mission: a mismatch.
        running = LiveStateContext.get()
        assert running is not None
        game.live.mark_saved(60.0)
        picked = game.live.pick_up(
            running, SpawnsView(running.boot, running.session, 460.0, ())
        )
        assert picked.picked
        game.live.end_check(
            "the server's mission has 1 flights this save never planned"
        )
        moved_gate.set()
        w.wait_for(lambda: "never planned" in w.link.status_text())
        assert game.live.current_verdict is MissionVerdict.MOVED_ON
        with commands.lock:
            commands.statuses = ["spawned"]
        w.wait_for(lambda: not launcher.is_busy(flight))

        assert flight.launched is False
        assert flight.live_group_name is None
        said = (
            f"{flight} spawned after the campaign's mission stopped being "
            "followed; it launches again"
        )
        assert f"Launch: {said}" in [r.getMessage() for r in caplog.records]
        assert ended == [(flight, said)]

        with commands.lock:
            commands.statuses = ["waiting"]
        game.live.new_marker()  # as Continue writes the campaign's mission
        script[4] = event("state", state(game, 1, boot="b2", start=start))
        next_gate.set()
        w.wait_for(lambda: len(commands.requests) == 2)
        names = [u["name"] for u in commands.requests[1][0]["group"]["units"].values()]
        assert game.live.name_map.flight_units(flight) == names
        with commands.lock:
            commands.statuses = ["spawned"]
        w.wait_for(lambda: flight.launched)
    finally:
        launcher.stop()


def test_ato_buttons_open_with_first_snapshot(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A loaded dynamic save: a flight's Edit and Clone stay disabled until
    the campaign's own snapshot is followed (the pick-up passing), then
    enable without another click."""
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    commands.spawns_mission = ("b1", 1, 60.0)
    plan_by_hand(game, 2)
    loaded = save_and_load(game, tmp_path / "loaded.retribution")
    assert loaded.live.awaiting_pickup
    gate = threading.Event()
    # Two snapshots: the pick-up's check runs on the first once the second
    # came (no entry later than the first is read).
    fake = serve(
        [gate, event("state", state(loaded, 1)), event("state", state(loaded, 2))]
    )
    win = main_window(fake, loaded)
    packages = win.ato_panel.package_panel
    flights = win.ato_panel.flight_panel
    packages.package_list.setCurrentIndex(win.game_model.ato_model.index(0, 0))
    flights.flight_list.setCurrentIndex(flights.flight_list.model().index(0, 0))
    pumped_until(app, lambda: fake.streams >= 1)
    app.processEvents()

    assert flights.flight_list.selected_item is not None
    assert not flights.edit_button.isEnabled()
    assert not flights.clone_button.isEnabled()

    gate.set()
    pumped_until(app, lambda: following(loaded))

    assert flights.edit_button.isEnabled()
    assert flights.clone_button.isEnabled()
    assert packages.edit_button.isEnabled() and packages.clone_button.isEnabled()


#: The line of a quit autosave skipped after a load that followed nothing.
QUIT_SKIPPED = (
    "Autosave: skipped on quit, this load followed no mission of the campaign"
)


def test_quit_autosave_skipped_when_nothing_followed(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    followed_save: FollowedSave,
    commands: FakeCommands,
    boxes: Boxes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A save opened while another mission runs, then closed: the dynamic
    autosave is left as it was."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    commands.spawns = []
    commands.spawns_mission = ("b2", 1, 180.0)
    loaded = followed_save.game
    other = state(loaded, 3, boot="b2", own=False, start=followed_save.start)
    path = persistency.dynamic_autosave_path()
    path.write_bytes(b"the autosave the status named")
    win = main_window(serve([event("state", other)]), loaded)
    pumped_until(
        app,
        lambda: not loaded.live.awaiting_pickup
        and win.companion_link.status_text() == FOLLOWED_NOT,
    )

    boxes.answer = QMessageBox.StandardButton.No
    win.close()

    assert [b[1] for b in boxes.shown] == ["Quit Retribution?"]
    assert path.read_bytes() == b"the autosave the status named"
    assert autosave_lines(caplog) == []
    assert QUIT_SKIPPED in [r.getMessage() for r in caplog.records]


def test_quit_autosave_after_following(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    followed_save: FollowedSave,
    commands: FakeCommands,
    boxes: Boxes,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A save whose mission is picked up, then closed: the dynamic autosave
    is written."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    commands.spawns = [SpawnInfo(4, "LIVE 1", 2, "spawned", None, ())]
    commands.spawns_mission = ("b1", 1, 1180.0)
    loaded = followed_save.game
    path = persistency.dynamic_autosave_path()
    path.write_bytes(b"the autosave the status named")
    fake = serve([followed_save.running(3, 1180.0)])
    # An entry later than the snapshot: the pick-up's check may run on it.
    fake.add(1)
    win = main_window(fake, loaded)
    pumped_until(app, lambda: following(loaded))

    boxes.answer = QMessageBox.StandardButton.No
    win.close()

    saved = persistency.load_game(str(path))
    assert saved is not None and saved.live.marker == loaded.live.marker
    assert len(autosave_lines(caplog)) == 1
    assert QUIT_SKIPPED not in [r.getMessage() for r in caplog.records]


def damage_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "game.companionlink" and r.getMessage().startswith("Damage: ")
    ]


def test_damage_sent_once_the_restored_mission_is_followed(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Continue's restore keeps the damage; the replaced mission's snapshot
    sends nothing, the restored mission's first one sends it once."""
    caplog.set_level(logging.INFO, logger="game.companionlink")
    use_commands(monkeypatch, commands)
    start = tmp_path / "start.miz"
    written = game.live.written_map
    assert written is not None
    groups, statics = miz_objects(start)
    tank = next(
        u
        for g in groups
        if g["cat"] == 2
        for u in g["units"]
        if u["name"] in written.theater_objects
    )
    building = next(s for s in statics if s["name"] in written.theater_objects)
    tick_of(
        game,
        start,
        life={
            tank["name"]: {"life": 2.0, "life0": 4.0},
            building["name"]: {"life": 400.0},
        },
    )
    write_restore(game, tmp_path / "retribution_dynamic.miz")
    sent = [{"name": e.name, "life": e.life} for e in game.live.damage]
    assert len(sent) == 2
    commands.damageable = {tank["name"]}
    restored_gate, next_gate = threading.Event(), threading.Event()
    fake = serve(
        [
            event("state", state(game, 40, boot="b1", own=False)),
            restored_gate,
            event("state", state(game, 1, boot="b2")),
            next_gate,
            event("state", state(game, 2, boot="b2")),
        ]
    )
    w = window(fake)

    w.wait_for(lambda: w.link.status_text() == FOLLOWED_NOT)
    assert commands.damages == [], "the replaced mission is not followed"

    restored_gate.set()
    w.wait_for(lambda: len(damage_lines(caplog)) == 1)
    assert commands.damages == [{"boot": "b2", "session": 1, "entries": sent}]
    assert damage_lines(caplog) == ["Damage: 2 units sent, 1 applied, 1 skipped"]

    next_gate.set()
    w.wait_for(lambda: w.link.status_text() == "DCS Companion time: 2 minutes")
    time.sleep(0.2)  # a worker started by the snapshot would have sent by now
    assert len(commands.damages) == 1, "sent once"


def test_send_damage_in_chunks(
    commands: FakeCommands, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="game.companionlink")
    entries = [DamageEntry(f"Tank {i}-1", 2.5) for i in range(501)]
    commands.damageable = {e.name for e in entries[:300]}

    send_damage(CompanionCommands(commands.address, COMMAND_TOKEN), "b2", 1, entries)

    assert [len(b["entries"]) for b in commands.damages] == [500, 1]
    assert [e["name"] for b in commands.damages for e in b["entries"]] == [
        e.name for e in entries
    ]
    assert damage_lines(caplog) == ["Damage: 501 units sent, 300 applied, 201 skipped"]


def test_send_damage_refused(
    commands: FakeCommands, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="game.companionlink")
    entries = [DamageEntry(f"Tank {i}-1", 2.5) for i in range(501)]
    commands.damageable = {e.name for e in entries}
    commands.damage_ok = 1
    commands.damage_refuse = (409, "mission changed: the hook is at boot b3 session 1")

    send_damage(CompanionCommands(commands.address, COMMAND_TOKEN), "b2", 1, entries)

    assert len(commands.damages) == 2
    [line] = [
        r
        for r in caplog.records
        if r.name == "game.companionlink" and r.getMessage().startswith("Damage: ")
    ]
    assert line.levelno == logging.WARNING
    assert line.getMessage() == (
        "Damage: failed (the companion answered 409: mission changed: the hook "
        "is at boot b3 session 1) after 500 applied; 1 of 501 units not sent, "
        "they stay at full life"
    )


class Broken:
    """A command port whose client fails with something else than a
    CommandError."""

    def damage(self, *_args: Any) -> Any:
        raise RuntimeError("boom")


def test_send_damage_fails_otherwise(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="game.companionlink")
    entries = [DamageEntry("Tank 1-1", 2.5), DamageEntry("Tank 2-1", 2.5)]

    send_damage(cast(CompanionCommands, Broken()), "b2", 1, entries)

    [line] = [
        r
        for r in caplog.records
        if r.name == "game.companionlink" and r.getMessage().startswith("Damage: ")
    ]
    assert line.levelno == logging.WARNING
    assert line.getMessage() == (
        "Damage: failed (boom) after 0 applied; 2 of 2 units not sent, "
        "they stay at full life"
    )


def red_base_with_defences(game: Game, start: Path) -> tuple[Airfield, set[str]]:
    """A red airfield with ground groups in the mission file that a capture deletes,
    and those groups' names."""
    groups, _ = miz_objects(start)
    there = {g["name"] for g in groups}
    for cp in game.theater.controlpoints:
        if isinstance(cp, Airfield) and cp.captured.is_red:
            names = {
                g.group_name
                for tgo in cp.connected_objectives
                if not tgo.capturable and tgo.category != "motorpool"
                for g in tgo.groups
                if g.group_name in there
            }
            if len(names) > 1:
                return cp, names
    raise AssertionError("no red airfield with two such groups")


def despawned(commands: FakeCommands) -> list[str]:
    with commands.lock:
        return [body["name"] for body, _ in commands.despawns]


def test_captured_base_loses_its_defences_in_the_mission(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """What Retribution deletes at a capture is despawned, and nothing else of the
    mission; with the hook link down first, again at the next snapshot."""
    use_commands(monkeypatch, commands)
    groups = list(miz_objects(tmp_path / "start.miz")[0])
    cp, deleted = red_base_with_defences(game, tmp_path / "start.miz")
    commands.groups = {g["name"]: len(g["units"]) for g in groups}
    commands.despawn_refuse = 503
    gates = [threading.Event() for _ in range(3)]
    left = [g for g in groups if g["name"] not in deleted]
    fake = serve(
        [
            event("state", state(game, 1, groups=groups)),
            gates[0],
            event("events", "{}"),
            event("state", state(game, 2, groups=groups)),
            gates[1],
            event("state", state(game, 3, groups=groups)),
            gates[2],
            event("state", state(game, 4, groups=left)),
        ]
    )
    w = window(fake)
    w.wait_for(lambda: following(game) and game.live.cursor == 0)
    w.pump()
    assert despawned(commands) == []

    with fake.lock:
        fake.entries.append(entry(1, "base_captured", place=cp.airport.name, side=2))
    gates[0].set()
    w.wait_for(lambda: len(despawned(commands)) == 1)
    assert cp.captured is Player.BLUE

    commands.despawn_refuse = None
    w.wait_for(lambda: not removing())
    gates[1].set()
    w.wait_for(lambda: len(despawned(commands)) == 1 + len(deleted))
    assert set(despawned(commands)[1:]) == deleted

    w.wait_for(lambda: not removing())
    gates[2].set()
    w.wait_for(lambda: w.link.status_text() == "DCS Companion time: 4 minutes")
    assert not removing() and len(despawned(commands)) == 1 + len(deleted)


def removing() -> bool:
    return any(t.name == "remove captured" for t in threading.enumerate())


def test_captured_base_loses_its_defences_after_a_pick_up(
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A save made after the capture, before the groups were removed, has them
    removed once it picks the mission up."""
    use_commands(monkeypatch, commands)
    groups = list(miz_objects(tmp_path / "start.miz")[0])
    saved = followed_save.game
    cp, deleted = red_base_with_defences(saved, tmp_path / "start.miz")
    apply_entries(
        saved,
        [LogEntry(1, "base_captured", "b1", 1, place=cp.airport.name, side=2)],
    )
    loaded = save_and_load(saved, tmp_path / "captured.retribution")
    commands.groups = {g["name"]: len(g["units"]) for g in groups}
    commands.spawns = [SpawnInfo(4, "LIVE 1", 2, "spawned", None, ())]
    commands.spawns_mission = ("b1", 1, 1180.0)
    groups.append(live_group((True, 100.0), (True, 100.0)))

    def running(minute: int, model_time: float) -> Item:
        start = followed_save.start
        return event(
            "state",
            state(loaded, minute, start=start, model_time=model_time, groups=groups),
        )

    w = window(serve([running(3, 1180.0), running(4, 1240.0)]), loaded)

    w.wait_for(lambda: set(despawned(commands)) == deleted)
    assert following(loaded)


def overdue_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines `Overdue: deleted N flights: ...`."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Overdue: deleted ")
    ]


def test_overdue_flight_deleted_while_following(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    flight = plan_by_hand(game, 2)
    package, squadron = flight.package, flight.squadron
    untasked = squadron.untasked_aircraft
    # The mission's clock is 10 minutes past the flight's start.
    start = flight.flight_plan.startup_time()
    win = main_window(serve([event("state", state(game, 10, start=start))]), game)
    launcher = win.flight_launcher
    pumped_until(app, lambda: following(game) and launcher.receiving)

    launcher.check()
    app.processEvents()

    assert flight not in ato_flights(game)
    assert package not in game.blue.ato.packages
    assert squadron.untasked_aircraft == untasked + 2
    assert overdue_lines(caplog) == [f"Overdue: deleted 1 flights: {flight}"]
    assert commands.requests == []


def test_overdue_flight_in_open_dialog_waits(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    monkeypatch.setattr(Dialog, "edit_flight_dialog", None)
    use_commands(monkeypatch, commands)
    flight = plan_by_hand(game, 2)
    squadron = flight.squadron
    untasked = squadron.untasked_aircraft
    start = flight.flight_plan.startup_time()
    win = main_window(serve([event("state", state(game, 10, start=start))]), game)
    launcher = win.flight_launcher
    pumped_until(app, lambda: following(game) and launcher.receiving)
    uiconstants.load_event_icons()  # the dialog's window icon
    package_model: PackageModel = win.game_model.ato_model.package_models.acquire(
        flight.package
    )
    Dialog.open_edit_flight_dialog(package_model, flight)
    dialog = Dialog.edit_flight_dialog
    assert dialog is not None and dialog.isVisible()

    launcher.check()
    launcher.check()  # found overdue again a tick later: still waits
    app.processEvents()
    assert flight in ato_flights(game)
    assert overdue_lines(caplog) == []

    dialog.reject()
    app.processEvents()
    assert flight not in ato_flights(game)
    assert squadron.untasked_aircraft == untasked + 2
    assert overdue_lines(caplog) == [f"Overdue: deleted 1 flights: {flight}"]
    assert commands.requests == []


class OverdueInDialog:
    """The main window following the campaign's mission, its clock 10 minutes
    past a flight's start, the flight's edit-flight dialog open and the
    launcher's check run once (the flight waits for the dialog); the mission
    turns foreign when `foreign_gate` is set."""

    def __init__(
        self,
        app: QApplication,
        serve: Callable[..., FakeCompanion],
        main_window: Callable[..., QLiberationWindow],
        game: Game,
        commands: FakeCommands,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
        monkeypatch.setattr(Dialog, "edit_flight_dialog", None)
        use_commands(monkeypatch, commands)
        self.app = app
        self.game = game
        self.flight = plan_by_hand(game, 2)
        start = self.flight.flight_plan.startup_time()
        self.foreign_gate = threading.Event()
        self.win = main_window(
            serve(
                [
                    event("state", state(game, 10, start=start)),
                    self.foreign_gate,
                    event("state", state(game, 10, boot="b2", own=False)),
                ]
            ),
            game,
        )
        self.launcher = self.win.flight_launcher
        pumped_until(app, lambda: following(game) and self.launcher.receiving)
        uiconstants.load_event_icons()  # the dialog's window icon
        self.package_model: PackageModel = (
            self.win.game_model.ato_model.package_models.acquire(self.flight.package)
        )
        Dialog.open_edit_flight_dialog(self.package_model, self.flight)
        dialog = Dialog.edit_flight_dialog
        assert dialog is not None and dialog.isVisible()
        self.dialog = dialog
        self.launcher.check()
        app.processEvents()

    def close_dialog(self) -> None:
        self.dialog.reject()
        self.app.processEvents()


@pytest.fixture
def overdue_in_dialog(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> OverdueInDialog:
    caplog.set_level(logging.INFO)
    return OverdueInDialog(app, serve, main_window, game, commands, monkeypatch)


def test_overdue_flight_moved_in_dialog_kept(
    overdue_in_dialog: OverdueInDialog, caplog: pytest.LogCaptureFixture
) -> None:
    o = overdue_in_dialog
    now = LiveStateContext.clock().now()
    assert now is not None
    o.package_model.set_start(now)
    assert o.flight.flight_plan.startup_time() >= now - timedelta(minutes=1)

    o.close_dialog()

    assert o.flight in ato_flights(o.game)
    assert overdue_lines(caplog) == []


def test_overdue_flight_failed_in_dialog_kept(
    overdue_in_dialog: OverdueInDialog,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    o = overdue_in_dialog
    commands.refuse = (400, "bad group")
    o.launcher.launch_now(o.flight)
    pumped_until(o.app, lambda: o.launcher.has_failed(o.flight))

    o.close_dialog()

    assert o.flight in ato_flights(o.game)
    assert overdue_lines(caplog) == []


def test_overdue_flight_kept_when_not_followed(
    overdue_in_dialog: OverdueInDialog, caplog: pytest.LogCaptureFixture
) -> None:
    o = overdue_in_dialog
    o.foreign_gate.set()
    pumped_until(o.app, lambda: not following(o.game))

    o.close_dialog()

    assert o.flight in ato_flights(o.game)
    assert overdue_lines(caplog) == []


def test_main_window_fits_a_small_screen(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
) -> None:
    """The companion's longest status does not widen the window."""
    win = main_window(serve([event("state", state(game, 1, own=False))]), game)
    status = win.top_panel.companion_status
    pumped_until(app, lambda: "another mission is running" in status.text())
    win.setWindowState(Qt.WindowState.WindowNoState)
    win.show()
    win.resize(1280, 900)
    app.processEvents()

    assert (win.width(), win.height()) == (1280, 900)
    assert status.toolTip() == status.text()
