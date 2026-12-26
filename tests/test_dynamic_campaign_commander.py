"""A dynamic campaign's commanders at work in the window, against a fake
companion.

`WarCommander` runs red's and blue's passes by the mission clock, which the
test sets with the snapshots it sends, and changes the ATO through its Qt
models. What is checked is what comes out: which side had a pass and when,
the rows of the ATO's models and the events sent to the map. What a pass
plans is tested in `tests/warcommander`; here the sides may only plan CAPs,
which the campaign's bases always need and its full squadrons can always fly.

How the commander's packages are launched is played with the launcher and a fake
command port, on packages the test plans for blue; the commander itself may plan
none (the `airborne` fixture).
"""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from itertools import count
from pathlib import Path
from typing import Any, Callable, Optional, cast

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QContextMenuEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QMessageBox  # noqa: E402

from game.ato.flight import Flight  # noqa: E402
from game.ato.flighttype import FlightType  # noqa: E402
from game.ato.package import Package  # noqa: E402
from game.ato.starttype import StartType  # noqa: E402
from game.ato import packageschedule  # noqa: E402
from game.companionlink import follow  # noqa: E402
from game.companionlink.captures import groups_to_remove  # noqa: E402
from game.companionlink.livestate import LiveStateContext  # noqa: E402
from game.companionlink.ordering import due  # noqa: E402
from game.companionlink.restore import write_restore  # noqa: E402
from game import persistency  # noqa: E402
from game.data.units import UnitClass  # noqa: E402
from game.dcs.groundunittype import GroundUnitType  # noqa: E402
from game.game import Game  # noqa: E402
from game.server.waypoints.routes import router  # noqa: E402
from game.settings import CommanderMode  # noqa: E402
from game.squadrons import Squadron  # noqa: E402
from game.theater import MissionTarget, Player  # noqa: E402
from game.theater.theatergroundobject import (  # noqa: E402
    SamGroundObject,
    TheaterGroundObject,
)
from game.theater.theatergroup import SceneryUnit, TheaterUnit  # noqa: E402
from game.warcommander import decide  # noqa: E402
from game.warcommander.army import ArmyUnit, Move  # noqa: E402
from game.warcommander.general import GeneralEvent  # noqa: E402
from game.warcommander.needs import Need, NeedKey, NeedKind  # noqa: E402
from game.warcommander.repairs import Order, repair  # noqa: E402
from game.warcommander.warstate import NeedStatus, Reason  # noqa: E402
from game.warcommander.watch import WarWatch  # noqa: E402
from game.warcommander.ways import point_at  # noqa: E402
from qt_ui import (  # noqa: E402
    flightlauncher,
    liberation_theme,
    uiconstants,
    warcommander,
)
from qt_ui.dialogs import Dialog  # noqa: E402
from qt_ui.flightlauncher import FlightLauncher  # noqa: E402
from qt_ui.flightremover import FlightRemover  # noqa: E402
from qt_ui.models import AtoModel, PackageModel, SquadronModel  # noqa: E402
from qt_ui.warcommander import WarCommander  # noqa: E402
from qt_ui.widgets.ato import QFlightList, QPackageList  # noqa: E402
from qt_ui.windows.QLiberationWindow import QLiberationWindow  # noqa: E402
from qt_ui.windows.SquadronDialog import SquadronDialog  # noqa: E402
from qt_ui.windows.WarWindow import SidePanel, WarWindow  # noqa: E402
from qt_ui.windows.mission.QPackageDialog import qt_time  # noqa: E402
from tests.conftest import (  # noqa: E402
    FakeCommands,
    FakeCompanion,
    convoy_of,
    entry,
    event,
    group_in_mission,
    plan_by_hand,
    save_and_load,
    short_of_vehicles,
    squadrons,
)
from tests.test_dynamic_campaign_live_gui import (  # noqa: E402,F401
    Boxes,
    Feed,
    Window,
    app,
    ato_text,
    boxes,
    commands,
    following,
    game,
    launched_flight,
    main_window,
    mtime,
    plane,
    pumped_until,
    state,
    use_commands,
    window,
)

BLUE, RED = Player.BLUE, Player.RED


class War(Feed):
    """The window with its commanders, whose timer stands still: `at` moves the
    mission clock on and lets them check."""

    def __init__(self, game: Game, fake: FakeCompanion, w: Window) -> None:
        super().__init__(game, fake, w)
        self.launcher = FlightLauncher(w.link)
        self.remover = FlightRemover(w.losses)
        self.commander = WarCommander(self.launcher, w.losses, self.remover)
        self.commander.set_game(w.game_model)
        #: The sides that had a pass since they were last asked for.
        self.passes: list[Player] = []
        self.commander.passed.connect(self.passes.append)

    def at(self, seconds: float) -> list[Player]:
        """The sides that have a pass `seconds` after the mission's first
        snapshot, in order."""
        self.send(seconds)
        return self.check()

    def send(self, seconds: float, *groups: dict[str, Any]) -> None:
        """Sends the mission's snapshot of that time, with `groups`, and waits for
        it."""
        self.minute += 1
        minute = self.minute
        start = self.game.conditions.start_time - timedelta(minutes=minute)
        self._next(
            event(
                "state",
                state(
                    self.game,
                    minute,
                    start=start + timedelta(seconds=seconds),
                    groups=list(groups),
                ),
            )
        )
        self.w.wait_for(
            lambda: (s := LiveStateContext.get()) is not None and s.minute == minute
        )

    def check(self) -> list[Player]:
        """A few seconds' checks; the sides that had a pass, in order."""
        for _ in range(4):
            self.commander.check()
            self.w.pump()
        passes = self.passes[:]
        self.passes.clear()
        return passes

    def kill(self, seq: int, site: TheaterGroundObject) -> int:
        """Every unit of the site dies, in the event log from `seq` on; the
        next number."""
        names = [
            name
            for name, unit in self.game.live.name_map.theater_objects.items()
            if unit.theater_unit.ground_object is site
        ]
        assert names
        self.entries(
            *(
                entry(n, "dead", unit={"name": name, "type": "SAM", "side": 1})
                for n, name in enumerate(names, start=seq)
            )
        )
        assert site.is_dead
        return seq + len(names)

    def model(self, player: Player) -> AtoModel:
        return self.w.game_model.ato_model_for(player)


@pytest.fixture
def war(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], War]:
    """Opens the window on the campaign's mission before its first snapshot;
    both sides may plan CAPs only."""
    monkeypatch.setattr(warcommander, "CHECK_INTERVAL_MS", 3_600_000)
    for player in (BLUE, RED):
        game.war.side(player).forbidden_kinds = set(NeedKind) - {NeedKind.CAP}

    def open_war() -> War:
        fake = serve([threading.Event()])
        w = window(fake)
        return War(game, fake, w)

    return open_war


def rows(model: AtoModel) -> list[Package]:
    """The packages the model's rows show."""
    return [
        model.data(model.index(row, 0), AtoModel.PackageRole)
        for row in range(model.rowCount())
    ]


def sam_sites(game: Game, count: int) -> list[SamGroundObject]:
    """Red's living SAM sites whose units the mission has."""
    mapped = {
        id(unit.theater_unit.ground_object)
        for unit in game.live.name_map.theater_objects.values()
    }
    sites = [
        tgo
        for cp in game.theater.control_points_for(RED)
        for tgo in cp.ground_objects
        if isinstance(tgo, SamGroundObject)
        and tgo.has_aa
        and not tgo.is_dead
        and id(tgo) in mapped
    ]
    assert len(sites) >= count
    return sites[:count]


def test_commanders_plan_when_the_mission_is_followed(
    war: Callable[[], War], game: Game
) -> None:
    w = war()
    by_hand = plan_by_hand(game, 2, next(iter(game.red.air_wing.iter_squadrons())))
    red, blue = w.model(RED), w.model(BLUE)
    shown = QPackageList(w.w.game_model, red)
    shown.setCurrentIndex(red.index(0, 0))
    inserted: list[int] = []
    # (PySide6 6.4's stub lacks the signal.)
    red.rowsInserted.connect(  # type: ignore[attr-defined]
        lambda _parent, first, _last: inserted.append(first)
    )
    assert w.check() == []
    assert game.red.ato.packages == [by_hand.package]

    assert w.at(0) == [RED]
    planned = game.red.ato.packages[1:]
    assert planned and all(p.need.kind is NeedKind.CAP for p in planned if p.need)
    assert rows(red) == game.red.ato.packages
    assert inserted == list(range(1, len(planned) + 1))
    on_map = {f.id for e in w.w.map_events for f in e.new_flights}
    assert on_map == {f.id for p in planned for f in p.flights}
    assert shown.selected_item is by_hand.package, "the user's selection stays"

    assert w.at(135) == []
    assert rows(blue) == game.blue.ato.packages == []
    assert w.at(165) == [BLUE]
    assert rows(blue) == game.blue.ato.packages != []

    assert w.at(285) == []
    assert w.at(315) == [RED]
    assert w.at(465) == [BLUE]


def test_switched_off(war: Callable[[], War], game: Game) -> None:
    game.settings.commander_mode_blue = CommanderMode.OFF
    w = war()
    w.send(0)
    w.commander.decide_now(RED)
    assert w.check() == [RED], "not another one a second later"
    assert w.at(200) == []
    assert game.red.ato.packages and not game.blue.ato.packages

    game.settings.commander_mode_blue = CommanderMode.FIXED
    assert w.check() == [BLUE]
    assert game.blue.ato.packages


def test_side_with_a_general(
    war: Callable[[], War],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its staff has the regular passes, but none because the war changed. (The
    model gives no orders.)"""
    use_commands(monkeypatch, commands)
    game.settings.commander_mode_blue = CommanderMode.GENERAL
    w = war()
    assert w.at(0) == [RED]
    assert w.at(165) == [BLUE]
    assert game.red.ato.packages and not game.blue.ato.packages
    reasons = [
        s.reason
        for s in game.war.side(BLUE).statuses
        if s.need.key.kind is NeedKind.CAP
    ]
    assert reasons and set(reasons) == {Reason.NOT_ORDERED}

    [site] = sam_sites(game, 1)
    w.kill(1, site)
    assert w.at(230) == [RED]
    assert w.at(465) == [RED, BLUE]

    game.settings.commander_mode_blue = CommanderMode.FIXED
    assert w.at(765) == [RED, BLUE]
    assert game.blue.ato.packages


def test_pass_after_a_loss(war: Callable[[], War], game: Game) -> None:
    w = war()
    lead = plan_by_hand(game, 1)
    pair: PackageModel = w.model(BLUE).package_models.acquire(lead.package)
    second_flight = Flight.clone_flight(lead)
    pair.add_flight(second_flight)
    second_flight.recreate_flight_plan()
    assert w.at(0) == [RED]
    first, second = sam_sites(game, 2)

    seq = w.kill(1, first)
    assert w.at(10) == [RED, BLUE]
    needed = {s.need.key.target for s in game.war.side(BLUE).statuses}
    assert str(second.id) in needed and str(first.id) not in needed

    w.kill(seq, second)
    assert w.at(40) == [], "at most once a minute"
    assert w.at(85) == [RED, BLUE]

    # The user cancels one flight of a package: one pass again, not one after
    # another.
    pair.cancel_or_abort_flight(second_flight)
    assert lead.package in game.blue.ato.packages
    assert w.at(200) == [RED, BLUE]
    assert w.at(220) == []


def test_timer_survives_a_failed_pass(
    war: Callable[[], War],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(*_args: object) -> None:
        raise RuntimeError("a bad pass")

    run_pass = warcommander.run_pass
    monkeypatch.setattr(warcommander, "run_pass", fail)
    monkeypatch.setattr(warcommander, "CHECK_INTERVAL_MS", 20)
    w = war()
    w.send(0)
    w.w.wait_for(lambda: "Commander: the pass of red failed" in caplog.text)
    assert w.passes == [] and not game.red.ato.packages

    # Nor do the steps before the passes stop them, whatever goes wrong in one.
    monkeypatch.setattr(warcommander, "run_pass", run_pass)
    monkeypatch.setattr(w.commander, "cancel_forbidden", fail)
    monkeypatch.setattr(Squadron, "end_turnaround", fail)
    monkeypatch.setattr(warcommander, "stuck", fail)
    w.send(310)
    w.w.wait_for(lambda: RED in w.passes)
    assert game.red.ato.packages
    w.send(470)
    w.w.wait_for(lambda: BLUE in w.passes)


def open_dialog(w: War, package: Package, monkeypatch: pytest.MonkeyPatch) -> QDialog:
    """The package dialog, open on blue's package."""
    monkeypatch.setattr(Dialog, "game_model", w.w.game_model)
    monkeypatch.setattr(Dialog, "edit_package_dialog", None)
    uiconstants.load_event_icons()  # the dialog's window icon
    Dialog.open_edit_package_dialog(w.model(BLUE).package_models.acquire(package))
    dialog = Dialog.edit_package_dialog
    assert dialog is not None and dialog.isVisible()
    return dialog


def open_flight_dialog(
    w: War, flight: Flight, monkeypatch: pytest.MonkeyPatch
) -> QDialog:
    """The edit-flight dialog, open on blue's flight."""
    monkeypatch.setattr(Dialog, "game_model", w.w.game_model)
    monkeypatch.setattr(Dialog, "edit_flight_dialog", None)
    uiconstants.load_event_icons()  # the dialog's window icon
    model: PackageModel = w.model(BLUE).package_models.acquire(flight.package)
    Dialog.open_edit_flight_dialog(model, flight)
    dialog = Dialog.edit_flight_dialog
    assert dialog is not None and dialog.isVisible()
    return dialog


def test_package_in_a_dialog_is_left(
    war: Callable[[], War], game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = war()
    assert w.at(0) == [RED]
    game.settings.commander_mode_red = CommanderMode.OFF
    game.war.side(BLUE).forbidden_kinds.clear()
    monkeypatch.setattr(decide, "MAX_ADDED", 0)
    [site] = sam_sites(game, 1)
    squadron = next(
        s for s in game.blue.air_wing.iter_squadrons() if s.untasked_aircraft >= 2
    )
    free = squadron.untasked_aircraft, len(squadron.available_pilots)
    package = Package(site, game.db.flights)
    package.need = NeedKey(NeedKind.DEAD, str(site.id))
    flight = Flight(package, squadron, 2, FlightType.DEAD, StartType.COLD, None)
    package.add_flight(flight)
    flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time + timedelta(hours=1))
    w.model(BLUE).add_package(package)
    dialog = open_dialog(w, package, monkeypatch)

    w.kill(1, site)
    assert w.at(10) == [BLUE]
    assert rows(w.model(BLUE)) == [package]

    dialog.reject()
    w.w.pump()
    assert w.at(155) == [BLUE]
    assert rows(w.model(BLUE)) == game.blue.ato.packages == []
    assert any(flight.id in e.deleted_flights for e in w.w.map_events)
    assert (squadron.untasked_aircraft, len(squadron.available_pilots)) == free


class Airborne(War):
    """The window with its commanders and its launcher, both timers standing
    still; blue's packages are those the test plans."""

    def __init__(self, game: Game, fake: FakeCompanion, w: Window) -> None:
        super().__init__(game, fake, w)
        self.launcher.confirm_poll_s = 0.02
        self.launcher.set_game(game)

    def fly(self, seconds: float) -> None:
        """Moves the mission clock on to `seconds`; a few seconds' checks, each
        launch followed to its end."""
        self.send(seconds)
        for _ in range(6):
            self.launcher.check()
            self.w.wait_for(lambda: not self.launcher.launching)
            self.commander.check()
            self.commander.check()  # the two have timers of their own
            self.w.wait_for(lambda: not self.launcher.launching)

    def plan(
        self,
        need: NeedKey,
        target: MissionTarget,
        start: float,
        *tasks: FlightType,
        start_type: StartType = StartType.IN_FLIGHT,
    ) -> Package:
        """A package of blue's commander in the ATO, a pair for each task but
        one AWACS, all of which start at `start`."""
        package = Package(target, self.game.db.flights)
        package.need = need
        for task in tasks:
            count = 1 if task is FlightType.AEWC else 2
            squadron = self.squadron(task, count)
            package.add_flight(Flight(package, squadron, count, task, start_type, None))
        for flight in package.flights:
            flight.recreate_flight_plan()
        begin = self.game.conditions.start_time + timedelta(seconds=start)
        package.set_tot_asap(begin)
        for flight in package.flights:
            # Where a CAP's orbit is, and so when it starts, is random.
            plan = flight.flight_plan
            plan.tot_offset += begin - plan.startup_time()
        self.model(BLUE).add_package(package)
        self.game.war.side(BLUE).packages[need] = package
        return package

    def cap(
        self,
        rank: int,
        start: float,
        pairs: int = 2,
        start_type: StartType = StartType.IN_FLIGHT,
    ) -> Package:
        """A CAP for the need in that place of the order."""
        needs = [
            s.need
            for s in self.game.war.side(BLUE).statuses
            if s.need.key.kind is NeedKind.CAP
        ]
        need = needs[rank]
        tasks = [FlightType.BARCAP] * pairs
        return self.plan(need.key, need.target, start, *tasks, start_type=start_type)

    def squadron(self, task: FlightType, aircraft: int = 2) -> Squadron:
        return next(
            s
            for s in self.game.blue.air_wing.iter_squadrons()
            if s.capable_of(task)
            and not s.aircraft.helicopter
            and s.untasked_aircraft >= aircraft
        )

    def land(self, seq: int, flight: Flight) -> int:
        """Every aircraft of the flight lands, in the event log from `seq` on;
        the next number."""
        names = self.game.live.name_map.flight_units(flight)
        self.entries(
            *(
                entry(n, "land", unit={"name": name, "type": "Plane", "side": 2})
                for n, name in enumerate(names, start=seq)
            )
        )
        return seq + len(names)

    def reason(self, need: Optional[NeedKey]) -> Optional[Reason]:
        """What a pass of blue's says of the need, its kind allowed."""
        assert need is not None
        side = self.game.war.side(BLUE)
        others = [s.need.key for s in side.statuses if s.need.key != need]
        side.forbidden_targets = {key.target for key in others}
        side.forbidden_kinds = set(NeedKind) - {need.kind}
        self.commander.decide_now(BLUE)
        [status] = [s for s in side.statuses if s.need.key == need]
        return status.reason


@pytest.fixture
def airborne(
    war: Callable[[], War],
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Airborne]:
    """The campaign's mission followed, blue's needs known from a pass that
    planned nothing; launches are confirmed at once."""
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    commands.statuses = ["spawned"]
    game.settings.commander_mode_red = CommanderMode.OFF
    # Nothing is forbidden: that would cancel the packages the tests plan.
    game.war.side(BLUE).forbidden_kinds.clear()
    monkeypatch.setattr(decide, "MAX_ADDED", 0)
    fake = serve([threading.Event()])
    a = Airborne(game, fake, window(fake))
    a.fly(0)
    a.fly(151)
    assert game.war.side(BLUE).statuses and not game.blue.ato.packages
    yield a
    a.launcher.stop()


def up(package: Package) -> list[bool]:
    """Which of the package's flights are launched."""
    return [f.launched for f in package.flights]


def test_limit_holds(airborne: Airborne, game: Game, commands: FakeCommands) -> None:
    game.settings.commander_limit_blue = 4
    first = airborne.cap(0, 200)
    low = airborne.cap(1, 201)
    high = airborne.cap(0, 202)
    airborne.fly(210)
    assert (up(first), up(low), up(high)) == ([True] * 2, [False] * 2, [False] * 2)
    assert ato_text(airborne.w, low.flights[0]) == "Standby"
    # Past the time a flight not launched is overdue.
    airborne.fly(500)
    assert ato_text(airborne.w, low.flights[1]) == "Standby"

    seq = airborne.land(1, first.flights[0])
    airborne.fly(510)
    assert not any(up(low) + up(high)), "half of the first is still up"

    airborne.land(seq, first.flights[0])
    game.settings.commander_mode_blue = CommanderMode.OFF  # what it has planned goes on
    airborne.w.map_events.clear()
    planned = low.time_over_target
    airborne.send(520)
    airborne.commander.check()
    moved = {f.id for e in airborne.w.map_events for f in e.updated_flights}
    assert moved == {f.id for f in high.flights}
    commands.refuse = (409, "not now")
    airborne.fly(521)
    airborne.send(640.5)  # its flights are due no more, and not tried again yet
    airborne.commander.check()
    assert low.time_over_target == planned, "the failed one keeps its places"
    commands.refuse = None
    airborne.fly(645)
    assert up(high) == [True] * 2, "its need comes first in the order"
    start = packageschedule.package_start_time(high)
    assert start is not None
    late = start - game.conditions.start_time - timedelta(seconds=520)
    assert timedelta() <= late < timedelta(seconds=10)
    assert ato_text(airborne.w, low.flights[0]) == "Standby"
    assert low.time_over_target == planned, "not released and sent back again"


def test_losses_make_room(airborne: Airborne, game: Game) -> None:
    """An aircraft shot down gives its place and its squadron's count back at once,
    while the rest of its flight still flies; so does one lost on the ramp."""
    game.settings.commander_limit_blue = 5
    first = airborne.cap(0, 200)
    low = airborne.cap(1, 201, pairs=1)
    airborne.fly(210)
    assert (up(first), up(low)) == ([True] * 2, [False])
    flight, other = first.flights
    squadron = flight.squadron
    assert other.squadron is squadron and low.flights[0].squadron is squadron
    free, owned = squadron.untasked_aircraft, squadron.owned_aircraft
    lead, wing = game.live.name_map.flight_units(flight)

    airborne.entries(plane(1, "land", lead))
    airborne.fly(215)
    assert up(low) == [False], "one that landed counts until its flight is over"
    assert squadron.untasked_aircraft == free

    airborne.entries(plane(2, "dead", lead))
    assert flight in first.flights
    assert (squadron.owned_aircraft, squadron.untasked_aircraft) == (owned - 1, free)
    airborne.fly(220)
    assert up(low) == [True]

    squadron.add_replacement()
    airborne.entries(plane(3, "dead", wing))
    assert first.flights == [other]
    assert squadron.owned_aircraft == owned - 1
    assert squadron.untasked_aircraft == free + 1


def test_limit_lowered_to_zero(airborne: Airborne, game: Game) -> None:
    begun = airborne.cap(0, 200)
    begun.flights[1].flight_plan.tot_offset += timedelta(minutes=5)
    other = airborne.cap(1, 300)
    airborne.fly(210)
    assert up(begun) == [True, False]

    game.settings.commander_limit_blue = 0
    airborne.fly(320)
    airborne.fly(510)
    assert up(begun) == [True, True] and up(other) == [False, False]
    assert game.blue.ato.packages == [begun, other]


def test_rest_follows_when_the_first_has_left(airborne: Airborne, game: Game) -> None:
    package = airborne.cap(0, 200)
    package.flights[1].flight_plan.tot_offset += timedelta(minutes=5)
    airborne.fly(210)
    assert up(package) == [True, False]
    airborne.land(1, package.flights[0])
    assert up(package) == [False]

    game.settings.commander_limit_blue = 0
    airborne.fly(510)
    assert up(package) == [True]


def test_by_hand_is_never_refused(
    airborne: Airborne, game: Game, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither a package planned by hand nor Launch; the rest of the package on
    standby that Launch was pressed for goes with it."""
    caplog.set_level(logging.INFO)
    game.settings.commander_limit_blue = 0
    by_hand = airborne.cap(0, 200)
    by_hand.need = None
    waiting = airborne.cap(1, 200)
    airborne.fly(210)
    assert up(by_hand) == [True, True] and up(waiting) == [False, False]

    airborne.send(600)
    airborne.launcher.launch_now(waiting.flights[1])
    assert ato_text(airborne.w, waiting.flights[0]) != "Standby"
    assert "released: Launch was pressed for" in caplog.text
    airborne.fly(605)
    assert up(waiting) == [True, True]


def test_standby_ends_after_twenty_minutes(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    game.settings.commander_limit_blue = 0
    package = airborne.cap(0, 200)
    airborne.fly(210)
    airborne.fly(210 + 19 * 60)
    assert ato_text(airborne.w, package.flights[0]) == "Standby"

    game.settings.commander_mode_blue = CommanderMode.OFF
    airborne.fly(210 + 21 * 60)
    assert game.blue.ato.packages == [package], "switched off, it cancels nothing"

    game.settings.commander_mode_blue = CommanderMode.FIXED
    dialog = open_dialog(airborne, package, monkeypatch)
    airborne.fly(215 + 21 * 60)
    game.settings.commander_limit_blue = 30
    airborne.fly(220 + 21 * 60)
    assert ato_text(airborne.w, package.flights[0]) == "Standby", "not while it is open"

    game.settings.commander_limit_blue = 0
    dialog.reject()
    airborne.passes.clear()
    airborne.fly(225 + 21 * 60)
    assert rows(airborne.model(BLUE)) == game.blue.ato.packages == []
    assert airborne.passes == [], "what it cancels itself asks for none"
    assert airborne.reason(package.need) is Reason.COOLDOWN


@pytest.mark.parametrize("refusals", [1, 2])
def test_failed_launch_tried_once_more(
    airborne: Airborne, game: Game, commands: FakeCommands, refusals: int
) -> None:
    package = airborne.cap(0, 200)
    commands.refuse = (409, "not now")
    airborne.fly(205)
    airborne.fly(315)
    assert len(commands.requests) == 2, "not before two minutes have passed"

    if refusals == 1:
        commands.refuse = None
    airborne.send(330)
    airborne.commander.check()
    airborne.w.wait_for(lambda: not airborne.launcher.launching)
    assert len(commands.requests) == 3, "one a check"
    airborne.fly(331)
    if refusals == 1:
        assert up(package) == [True] * 2
    else:
        assert not game.blue.ato.packages
        assert airborne.reason(package.need) is Reason.COOLDOWN


def test_unconfirmed_launch_is_not_tried_again(
    airborne: Airborne, game: Game, commands: FakeCommands
) -> None:
    airborne.cap(0, 200, pairs=1)
    commands.statuses = ["waiting"]
    airborne.launcher.confirm_cap_s = 0.1
    airborne.fly(205)
    assert len(commands.requests) == 1
    assert not game.blue.ato.packages


@pytest.mark.parametrize("launched, left", [(0, [0]), (1, [1]), (None, [])])
def test_escort_and_main_flight_that_fail(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    launched: Optional[int],
    left: list[int],
) -> None:
    """The main flight goes on without its escort, not the escort without the
    main flight; whatever is in the air stays."""
    [site] = sam_sites(game, 1)
    key = NeedKey(NeedKind.DEAD, str(site.id))
    package = airborne.plan(key, site, 200, FlightType.DEAD, FlightType.ESCORT)
    flights = list(package.flights)
    if launched is not None:
        flights[launched].launched = True
        flights[launched].live_group_name = "LIVE 1"
        game.live.name_map.add_launched(flights[launched], ["LIVE 1-1", "LIVE 1-2"])
    commands.refuse = (409, "not now")
    airborne.fly(205)
    assert package.flights == flights
    airborne.fly(330)
    assert package.flights == [flights[n] for n in left]
    assert (package in game.blue.ato.packages) == bool(left)


def test_held_flight_cancelled(
    airborne: Airborne, game: Game, commands: FakeCommands
) -> None:
    going = airborne.cap(1, 155)
    airborne.send(156)
    airborne.launcher.check()
    airborne.w.wait_for(lambda: up(going) == [True, False])
    commands.statuses = ["waiting"]
    airborne.launcher.check()
    assert airborne.launcher.is_busy(going.flights[1])
    package = airborne.cap(0, 200, pairs=1)
    by_hand = airborne.cap(1, 200, pairs=1)
    by_hand.need = None
    field = package.flights[0].departure.name
    assert by_hand.flights[0].departure.name == field
    airborne.entries(entry(1, "dead", unit={"name": field, "type": field, "side": 2}))

    airborne.commander.check()
    assert len(going.flights) == 2, "one on its way is left alone"
    commands.statuses = ["spawned"]
    airborne.fly(180)
    assert up(going) == [True, True]
    assert game.blue.ato.packages == [going, package, by_hand]
    airborne.fly(205)
    assert game.blue.ato.packages == [going, by_hand]
    assert ato_text(airborne.w, by_hand.flights[0]) == "Unable to take off"
    assert airborne.reason(package.need) is Reason.COOLDOWN


def test_landed_aircraft_turn_around(
    airborne: Airborne, game: Game, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    squadron = airborne.squadron(FlightType.BARCAP)
    owned = squadron.owned_aircraft
    free, pilots = squadron.untasked_aircraft, len(squadron.available_pilots)
    package = airborne.cap(0, 200, pairs=1)
    package.need = None  # planned by hand
    airborne.fly(210)
    airborne.land(1, package.flights[0])
    assert not game.blue.ato.packages
    assert squadron.untasked_aircraft == free - 2
    assert (squadron.owned_aircraft, len(squadron.available_pilots)) == (owned, pilots)
    dialog = SquadronDialog(
        airborne.model(BLUE),
        SquadronModel(squadron),
        game.theater,
        airborne.w.game_model.sim_controller,
        None,
    )
    assert "In turnaround: 2" in dialog.aircraft_stats_label.text()

    loaded = save_and_load(game, tmp_path / "turnaround.retribution")
    [reloaded] = [s for s in squadrons(loaded) if s.id == squadron.id]
    assert reloaded.untasked_aircraft == free - 2

    airborne.fly(210 + 29 * 60)
    assert squadron.untasked_aircraft == free - 2
    # A package not saved yet has taken a pair, which no ATO holds.
    monkeypatch.setattr(Dialog, "game_model", airborne.w.game_model)
    uiconstants.load_event_icons()  # the dialog's window icon
    Dialog.open_new_package_dialog(squadron.location)
    creating = Dialog.new_package_dialog
    assert creating is not None
    new = creating.package_model.package
    creating.add_flight(
        Flight(new, squadron, 2, FlightType.BARCAP, StartType.COLD, None)
    )
    airborne.fly(215 + 30 * 60)
    left = squadron.untasked_aircraft, len(squadron.available_pilots)
    assert left == (free - 2, pilots - 2)
    creating.reject()
    assert squadron.untasked_aircraft == free
    assert len(squadron.available_pilots) == pilots


def test_dead_aircraft_do_not_turn_around(airborne: Airborne, game: Game) -> None:
    """One of a pair is shot down, the other lands ten minutes before the log is
    read, and is destroyed on the ramp."""
    squadron = airborne.squadron(FlightType.BARCAP)
    free = squadron.untasked_aircraft
    flight = airborne.cap(0, 200, pairs=1).flights[0]
    airborne.fly(210)
    airborne.fly(1000)
    first, second = game.live.name_map.flight_units(flight)
    tick = game.live.tick
    assert tick is not None
    airborne.entries(
        plane(1, "dead", first) | {"modelTime": tick.model_time - 700},
        plane(2, "land", second) | {"modelTime": tick.model_time - 600},
    )
    assert squadron.untasked_aircraft == free - 1 - 1
    saved = list(squadron.turnaround)

    airborne.fly(1000 + 21 * 60)
    assert squadron.untasked_aircraft == free - 1

    squadron.turnaround = saved
    airborne.entries(plane(3, "dead", second))
    assert squadron.untasked_aircraft == free - 2, "gone, and not turning any more"


def test_lost_aircraft_are_replaced(
    airborne: Airborne, game: Game, tmp_path: Path
) -> None:
    game.settings.replacement_rate_red = 8
    squadron = next(
        s for s in game.red.air_wing.iter_squadrons() if s.owned_aircraft == 12
    )
    squadron.owned_aircraft -= 2
    squadron.untasked_aircraft -= 2
    airborne.fly(200)
    airborne.fly(560)
    assert squadron.owned_aircraft == 10

    loaded = save_and_load(game, tmp_path / "supply.retribution")
    assert loaded.war.side(RED).replacements == game.war.side(RED).replacements

    airborne.fly(680)
    assert (squadron.owned_aircraft, squadron.untasked_aircraft) == (11, 11)
    dialog = SquadronDialog(
        airborne.model(RED),
        SquadronModel(squadron),
        game.theater,
        airborne.w.game_model.sim_controller,
        None,
    )
    assert "Replaced: 1" in dialog.aircraft_stats_label.text()


def damage(airborne: Airborne, seq: int, *units: TheaterUnit) -> None:
    """The units die, in the event log from `seq` on."""
    names = {
        id(mapping.theater_unit): name
        for name, mapping in airborne.game.live.name_map.theater_objects.items()
    }
    dead = [
        entry(n, "dead", unit={"name": names[id(unit)], "type": "Unit", "side": 1})
        for n, unit in enumerate(units, start=seq)
    ]
    airborne.entries(*dead)
    assert not any(unit.alive for unit in units)


def red_target(game: Game, category: str) -> TheaterGroundObject:
    """Red's first target of the kind that the mission has as buildings of its own."""
    return next(
        tgo
        for cp in game.theater.control_points_for(RED)
        for tgo in cp.connected_objectives
        if tgo.category == category
        and not any(isinstance(unit, SceneryUnit) for unit in tgo.units)
    )


def test_repairs_run(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="game.warcommander")
    power = red_target(game, "power")
    units = list(power.units)
    damage(airborne, 1, *units)
    airborne.fly(200)
    airborne.fly(200 + 44 * 60)
    assert commands.repairs == []

    loaded = save_and_load(game, tmp_path / "repairs.retribution")
    shot = LiveStateContext.get()
    assert shot is not None and shot.abs_time is not None
    [order] = repair(loaded, RED, shot.abs_time + timedelta(seconds=65), shot)
    assert [unit.id for unit in order.units] == [units[0].id]

    done = 205 + 45 * 60  # the clock runs on during a check
    airborne.fly(done)
    airborne.w.wait_for(lambda: len(commands.repairs) == 1)
    [body] = commands.repairs
    assert (body["boot"], body["session"], body["kind"]) == ("b1", 1, "static")
    assert body["name"] == f"{units[0].unit_name} object"
    assert body["skynet"] == units[0].unit_name
    airborne.fly(done + 110)
    assert len(commands.repairs) == 1
    airborne.fly(done + 125)
    airborne.w.wait_for(lambda: len(commands.repairs) == 2)
    assert commands.repairs[1]["name"] == body["name"]
    assert not any(unit.alive for unit in units)
    assert "repaired" not in caplog.text

    seq = len(units) + 1
    back = {"name": body["name"], "type": "Unit", "side": 1, "category": "static"}
    airborne.entries(entry(seq, "repaired", unit=back))

    assert [unit for unit in units if unit.alive] == units[:1]
    assert (
        f"Commander: red: repaired {units[0].name} of {power.name} (power) at "
        f"{power.control_point.name}" in caplog.messages
    )


def test_repairs_of_one_side_do_not_stop_the_other(
    airborne: Airborne, game: Game, commands: FakeCommands
) -> None:
    building, *_ = red_target(game, "power").units
    damage(airborne, 1, building)
    airborne.fly(200)
    game.war.side(BLUE).repairs = cast(Any, None)  # blue's goes wrong
    airborne.fly(205 + 15 * 60)
    airborne.w.wait_for(lambda: len(commands.repairs) == 1)
    assert commands.repairs[0]["skynet"] == building.unit_name


def test_repairs_go_one_at_a_time(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="qt_ui.repairer")
    first, second, third, *_ = red_target(game, "power").units
    damage(airborne, 1, first, second, third)
    second.id = first.id  # as a map building's can be: it is its trigger zone's
    assert second.name != first.name
    orders = [Order((unit,), None) for unit in (first, second, third)]
    names = [f"{unit.unit_name} object" for unit in (first, second, third)]
    shot = LiveStateContext.get()
    assert shot is not None
    commands.repair_gate = threading.Event()
    commands.repair_refuse = (502, "campaign_repair: it stands")
    repairer = airborne.commander.repairer

    repairer.send(game, orders[:2], shot)
    airborne.w.wait_for(lambda: len(commands.repairs) == 1)
    repairer.send(game, orders[:2], shot)  # the first is on its way, the second waits
    commands.repair_gate.set()
    airborne.w.wait_for(lambda: len(commands.repairs) == 2 and not repairer.busy)
    assert [body["name"] for body in commands.repairs] == names[:2]
    ids = {body["object"]["unitId"] for body in commands.repairs}
    assert len(ids) == 2, "from one snapshot"

    # Refused for the same reason again: not told again.
    repairer.send(game, orders[:1], shot)
    airborne.w.wait_for(lambda: len(commands.repairs) == 3 and not repairer.busy)
    assert len([m for m in caplog.messages if "it stands" in m]) == 2

    # Another mission: what waits is not sent.
    commands.repair_gate.clear()
    repairer.send(game, orders[1:], shot)
    airborne.w.wait_for(lambda: len(commands.repairs) == 4)
    repairer.send(game, [], replace(shot, session=2))
    commands.repair_gate.set()
    airborne.w.wait_for(lambda: not repairer.busy)
    assert len(commands.repairs) == 4


def test_repair_of_a_missing_group_is_told_once(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    site = next(
        tgo
        for cp in game.theater.control_points_for(RED)
        for tgo in cp.connected_objectives
        if isinstance(tgo, SamGroundObject)
    )
    group = site.groups[0]
    first, second, *_ = group.units
    first.alive = second.alive = False
    shot = LiveStateContext.get()
    assert shot is not None
    gone = replace(shot, group_ids={})
    repairer = airborne.commander.repairer

    for unit in (first, first, second):
        repairer.send(game, [Order((unit,), group)], gone)

    assert not repairer.busy and commands.repairs == []
    told = [m for m in caplog.messages if "is not in the mission" in m]
    assert len(told) == 2


def army_groups(game: Game, places: dict[str, float]) -> list[dict[str, Any]]:
    """The snapshot's groups of these battle groups, each at one place of its front's
    route, in metres from blue's base."""
    units: dict[str, list[dict[str, Any]]] = {}
    sides: dict[str, int] = {}
    ids = count(5000)
    for group in game.war.army.groups:
        if group.name not in places:
            continue
        assert group.front is not None
        at = point_at(group.front, places[group.name])
        for unit in group.units:
            sides[unit.dcs_group] = 2 if group.player.is_blue else 1
            units.setdefault(unit.dcs_group, []).append(
                {
                    "name": unit.name,
                    "id": next(ids),
                    "type": unit.unit_type.dcs_unit_type.id,
                    "x": at.x,
                    "y": at.y,
                }
            )
    return [
        {"name": name, "cat": 2, "id": 700 + i, "side": sides[name], "units": listed}
        for i, (name, listed) in enumerate(units.items())
    ]


class Battle:
    """Both sides' battle groups at one front, blue's stronger by half, 10 km apart;
    their commanders are switched off."""

    def __init__(self, airborne: Airborne) -> None:
        self.a = airborne
        game = airborne.game
        game.settings.commander_mode_blue = CommanderMode.OFF
        game.settings.commander_mode_red = CommanderMode.OFF
        self.front = next(game.theater.conflicts())
        army = game.war.army
        self.blue = army.at_front(self.front, BLUE)
        self.red = army.at_front(self.front, RED)
        army.groups = [*self.blue, *self.red]
        tank = next(
            t
            for dcs_type in GroundUnitType.each_dcs_type()
            for t in GroundUnitType.for_dcs_type(dcs_type)
            if t.unit_class is UnitClass.TANK
        )
        for group in army.groups:
            tanks = 9 if group.player.is_blue else 6
            group.units = [
                ArmyUnit(f"{group.name}-{i}", tank, group.name)
                for i in range(1, tanks + 1)
            ]
        assert len(self.blue) == len(self.red)
        middle = self.front.route_length / 2
        self.places = {g.name: middle - 5000 for g in self.blue}
        self.places |= {g.name: middle + 5000 for g in self.red}

    def look(self, seconds: float) -> None:
        """The staff looks at the armies at that time."""
        self.a.send(seconds, *army_groups(self.a.game, self.places))
        self.a.check()

    def sent(self) -> None:
        """Waits until nothing is on its way."""
        self.a.w.wait_for(lambda: not self.a.commander.marshal.busy)


def test_army_orders_run(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    battle = Battle(airborne)

    battle.look(230)
    battle.sent()

    assert sorted(b["name"] for b in commands.orders) == sorted(
        g.name for g in battle.blue
    )
    for body in commands.orders:
        assert (body["boot"], body["session"], body["kind"]) == ("b1", 1, "move")
        assert (body["road"], body["speed"]) == (False, 5.6)
        assert len(body["points"]) == 1 and "attack" not in body

    monkeypatch.setattr("qt_ui.warcommander.SLOW_LOOK_MS", 0)
    caplog.set_level(logging.INFO)
    caplog.clear()
    battle.look(295)
    battle.sent()
    assert len(commands.orders) == len(battle.blue), "confirmed"
    slow = [m for m in caplog.messages if m.startswith("Army: the staff's look took")]
    assert len(slow) == 1 and slow[0].endswith(" s")

    # The mission may have got other orders since the save.
    shot = LiveStateContext.get()
    assert shot is not None and due(game, shot) == []
    loaded = save_and_load(game, tmp_path / "orders.retribution")
    assert {name for name, _ in due(loaded, shot)} == {g.name for g in battle.blue}


def test_cas_and_drones_go_with_the_line(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    battle = Battle(airborne)
    front = battle.front
    drones = {
        name: drone
        for name, drone in game.live.name_map.drones.items()
        if (drone.blue_cp, drone.red_cp) == (front.blue_cp, front.red_cp)
    }
    assert drones
    over = front.position
    in_air = [
        {
            "name": name,
            "cat": 0,
            "id": 900 + i,
            "side": 2 if drone.player.is_blue else 1,
            "units": [
                {"name": name, "id": 9000 + i, "type": "x", "x": over.x, "y": over.y}
            ],
        }
        for i, (name, drone) in enumerate(drones.items())
    ]

    def look(seconds: float) -> None:
        airborne.send(seconds, *army_groups(game, battle.places), *in_air)
        airborne.check()
        battle.sent()

    look(230)
    assert all(b["kind"] == "move" for b in commands.orders)
    [cas, shown] = [
        airborne.plan(NeedKey(NeedKind.CAS, name), front, 40_000, FlightType.CAS)
        for name in ("a", "b")
    ]
    plans = [p.flights[0].flight_plan for p in (cas, shown)]
    tot = cas.time_over_target
    dialog = open_dialog(airborne, shown, monkeypatch)
    airborne.w.map_events.clear()

    battle.places = {name: at + 6000 for name, at in battle.places.items()}
    look(295)

    assert cas.flights[0].flight_plan is not plans[0]
    assert cas.time_over_target == tot
    assert shown.flights[0].flight_plan is plans[1], "shown in a dialog"
    updated = {f for e in airborne.w.map_events for f in e.updated_flights}
    assert updated == {cas.flights[0]}
    orbits = {b["name"]: b for b in commands.orders if b["kind"] == "orbit"}
    assert set(orbits) == set(drones)
    for name, body in orbits.items():
        assert (body["alt"], body["speed"]) == (5000, 83.3)
        assert body.get("fac") == drones[name].fac
    dialog.close()


def test_order_for_both_parts_of_a_group(
    airborne: Airborne, game: Game, commands: FakeCommands
) -> None:
    battle = Battle(airborne)
    group = battle.blue[0]
    for unit in group.units[6:]:
        unit.dcs_group = "Part 2"

    battle.look(230)
    battle.sent()

    points = {b["name"]: b["points"][0] for b in commands.orders}
    first, second = points[group.name], points["Part 2"]
    apart = math.dist((first["x"], first["y"]), (second["x"], second["y"]))
    assert apart == pytest.approx(300, abs=1)

    sent = len(commands.orders)
    battle.places[group.name] += 1500  # they drive on, the order stays
    battle.look(295)
    battle.sent()
    assert len(commands.orders) == sent


def test_lost_order_is_asked_again(
    airborne: Airborne,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    battle = Battle(airborne)
    lost, refused, *_ = [g.name for g in battle.blue]
    commands.order_refuse = {
        lost: (504, "no answer"),
        refused: (502, f"campaign_order: no group {refused}"),
    }

    def asked(name: str) -> int:
        battle.sent()
        return sum(b["name"] == name for b in commands.orders)

    battle.look(230)
    assert (asked(lost), asked(refused)) == (1, 1)
    del commands.order_refuse[lost]
    battle.look(295)
    assert (asked(lost), asked(refused)) == (2, 2)
    battle.look(360)
    assert (asked(lost), asked(refused)) == (2, 3)
    told = [m for m in caplog.messages if f"no group {refused}" in m]
    assert told == [
        f"Army: {refused} did not get its order: the companion answered 502: "
        f"campaign_order: no group {refused}"
    ]


def test_newer_order_overtakes(
    airborne: Airborne, game: Game, commands: FakeCommands
) -> None:
    battle = Battle(airborne)
    groups = [*battle.blue, *battle.red][:4]
    names = [g.name for g in groups]
    airborne.send(200, *army_groups(game, battle.places))
    shot = LiveStateContext.get()
    assert shot is not None
    marshal = airborne.commander.marshal

    def want(x: float) -> None:
        for group in groups:
            group.wanted = Move(((x, 0.0),), road=False)
        marshal.send(game, due(game, shot), shot)

    commands.order_gate = threading.Event()
    want(1.0)
    airborne.w.wait_for(lambda: len(commands.orders) == 1)
    want(1.0)
    want(2.0)
    want(3.0)
    commands.order_gate.set()
    battle.sent()
    sent = [(b["name"], b["points"][0]["x"]) for b in commands.orders]
    assert sent[0] == (names[0], 1.0)
    assert sorted(sent[1:]) == sorted((n, 3.0) for n in names)
    assert due(game, shot) == []

    # Back to the order before while the newer one is lost: it is sent again, as the
    # mission may have either.
    commands.orders.clear()
    commands.order_refuse = {names[0]: (504, "no answer")}
    commands.order_gate.clear()
    groups[0].wanted = Move(((4.0, 0.0),), road=False)
    marshal.send(game, due(game, shot), shot)
    airborne.w.wait_for(lambda: len(commands.orders) == 1)
    commands.order_refuse = {}
    groups[0].wanted = Move(((3.0, 0.0),), road=False)
    marshal.send(game, due(game, shot), shot)
    commands.order_gate.set()
    battle.sent()
    assert [b["points"][0]["x"] for b in commands.orders] == [4.0, 3.0]


def test_group_left_behind_is_written_off(
    airborne: Airborne, game: Game, commands: FakeCommands
) -> None:
    battle = Battle(airborne)
    weak, *others = battle.red
    del weak.units[3:]
    game.war.army.groups = [weak, *battle.blue]
    # Blue has passed it by 14 km, so the line is 7 km behind it.
    battle.places = {weak.name: 8000.0} | {g.name: 22000.0 for g in battle.blue}
    names = {u.name for u in weak.units}
    armor = weak.home.base.armor
    before = sum(armor.values())

    for minute in range(20):
        battle.look(230 + 60 * minute)
    assert weak in game.war.army.groups and not game.live.deleted_units
    battle.look(230 + 60 * 21)
    battle.sent()

    assert weak not in game.war.army.groups
    assert names <= game.live.dead
    assert sum(armor.values()) == before - 3
    # The mission still has it, so it is removed there.
    shot = LiveStateContext.get()
    assert shot is not None
    assert groups_to_remove(game, shot) == [weak.name]


def test_orders_after_continue(
    airborne: Airborne, game: Game, commands: FakeCommands, tmp_path: Path
) -> None:
    battle = Battle(airborne)
    battle.look(230)
    battle.look(295)
    battle.sent()
    before = {b["name"]: b["points"] for b in commands.orders}
    assert set(before) == {g.name for g in battle.blue}
    group = battle.blue[0]
    tactic, wanted = group.tactic, group.wanted
    commands.orders.clear()

    write_restore(game, tmp_path / "retribution_dynamic.miz")
    now = game.conditions.start_time
    airborne.minute = 0
    airborne._next(
        event(
            "state",
            state(game, 0, "b2", start=now, groups=army_groups(game, battle.places)),
        )
    )
    airborne.w.wait_for(lambda: game.live.current == ("b2", 1))
    airborne.check()
    battle.sent()

    assert {(b["boot"], b["session"]) for b in commands.orders} == {("b2", 1)}
    assert {b["name"]: b["points"] for b in commands.orders} == before
    assert (group.tactic, group.wanted) == (tactic, wanted)
    # The clock went back: nothing is timed from what is still to come.
    [state_of_front] = [
        s
        for k, s in game.war.army.fronts.items()
        if k == (battle.front.blue_cp.id, battle.front.red_cp.id)
    ]
    clock = LiveStateContext.clock().now()
    assert clock is not None
    assert all(at <= clock for at, _ in state_of_front.history)
    assert state_of_front.steps
    assert all(at <= clock for _, at in state_of_front.steps.values())
    assert group.wanted_since is not None and now <= group.wanted_since <= clock


@pytest.fixture
def supplied(airborne: Airborne, game: Game) -> Callable[..., None]:
    """Moves the mission clock on to `seconds`, with these groups in the snapshot, and
    waits until nothing is on its way."""
    game.settings.commander_mode_blue = CommanderMode.OFF

    def look(seconds: float, *groups: dict[str, Any]) -> None:
        airborne.send(seconds, *groups)
        airborne.check()
        commander = airborne.commander
        airborne.w.wait_for(
            lambda: not (commander.dispatcher.busy or commander.marshal.busy)
        )

    return look


def asked_for(commands: FakeCommands) -> list[str]:
    """The groups whose spawn was asked for, in order."""
    return [body["name"] for body, _ in commands.requests]


def test_convoy_is_spawned(
    supplied: Callable[..., None], game: Game, commands: FakeCommands
) -> None:
    short_of_vehicles(game, BLUE)
    commands.spawn_id = "s-7"
    unit = {"name": "x-1", "id": 90_000, "type": "x", "x": 0.0, "y": 0.0}
    other = {"name": "x", "cat": 2, "id": 7000, "side": 0, "units": [unit]}

    supplied(230, other)

    group = convoy_of(game, BLUE)
    [(body, _)] = commands.requests
    assert body["name"] == body["group"]["name"] == group.name == "Blue Supply 1"
    assert (body["category"], "at" in body) == ("ground", False)
    assert body["country"] == game.blue.faction.country.id
    units = list(body["group"]["units"].values())
    places = [(u.name, u.place.x, u.place.y) for u in group.units if u.place]
    assert len(places) == 10
    assert [(u["name"], u["x"], u["y"]) for u in units] == places
    assert body["group"]["groupId"] > 7000
    ids = {u["unitId"] for u in units}
    assert len(ids) == 10 and min(ids) > 90_000
    assert not {u["skill"] for u in units} & {"Client", "Player"}
    assert game.live.last_spawn == 7
    assert not group.in_mission and commands.orders == []

    supplied(295, group_in_mission(group))
    [order] = commands.orders
    assert (order["name"], order["kind"], order["road"]) == (group.name, "move", True)
    supplied(430, group_in_mission(group))
    assert len(commands.requests) == 1


def test_convoys_are_spawned_one_at_a_time(
    supplied: Callable[..., None],
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
) -> None:
    short_of_vehicles(game, BLUE)
    short_of_vehicles(game, RED)
    commands.statuses = ["waiting"]
    airborne.send(230)
    airborne.check()
    airborne.w.wait_for(lambda: game.live.last_spawn == 1)
    airborne.w.pump()
    names = {convoy_of(game, player).name for player in (BLUE, RED)}
    assert len(names) == 2 and len(commands.requests) == 1
    # Nor is the one on its way asked for again, however long it takes.
    airborne.send(360)
    airborne.check()
    airborne.w.pump()
    assert len(commands.requests) == 1

    commands.statuses = ["spawned"]
    airborne.w.wait_for(lambda: not airborne.commander.dispatcher.busy)
    assert len(commands.requests) == 2 and set(asked_for(commands)) == names


@pytest.mark.parametrize("then", ["refused again", "in the mission", "dead"])
def test_unanswered_spawn_of_a_convoy(
    supplied: Callable[..., None],
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
    then: str,
) -> None:
    base = short_of_vehicles(game, BLUE)
    commands.refuse = (503, "no mission yet")
    supplied(230)
    supplied(295)
    group = convoy_of(game, BLUE)
    assert asked_for(commands) == [group.name]
    if then != "refused again":
        commands.refuse = (0, "no answer")
        # As when a mission is followed that was written before the convoy was made.
        for unit in group.units:
            del game.live.name_map.front_line_units[unit.name]
    supplied(360)
    assert asked_for(commands) == [group.name] * 2
    assert game.live.last_spawn is None

    if then == "refused again":
        told = [r.getMessage() for r in caplog.records if "503" in r.getMessage()]
        assert told == [
            f"Army: {group.name} is not in the mission yet: the companion answered "
            "503: no mission yet"
        ]
        commands.refuse = None
        supplied(490)
        assert len(commands.requests) == 3
    elif then == "in the mission":
        for seconds in (425, 490, 555):
            supplied(seconds, group_in_mission(group))
        assert group.in_mission and len(commands.requests) == 2
    else:
        armor = base.base.total_armor
        names = [u.name for u in group.units]
        dead = [{"name": n, "type": "Tank", "side": 2} for n in [*names, *names]]
        airborne.entries(*(entry(i, "dead", unit=u) for i, u in enumerate(dead, 1)))
        assert group not in game.war.army.groups
        assert base.base.total_armor == armor - 10
        for seconds in (425, 490, 555):
            supplied(seconds)
        assert len(commands.requests) == 2


def choose(
    war: War, flight: Flight, monkeypatch: pytest.MonkeyPatch, entry: str = ""
) -> dict[str, bool]:
    """Opens the menu of the flight in the flight list and picks the entry, if
    any; the menu's entries, and which of them can be picked."""
    shown = QFlightList(
        war.w.game_model,
        war.model(BLUE).package_models.acquire(flight.package),
        war.launcher,
        war.remover,
    )
    shown.show()
    entries: dict[str, bool] = {}

    def pick(menu: QMenu, _at: QPoint) -> None:
        for action in menu.actions():
            entries[action.text()] = action.isEnabled()
            if action.text() == entry:
                action.trigger()

    monkeypatch.setattr(QMenu, "exec_", pick)
    row = flight.package.flights.index(flight)
    at = shown.visualRect(shown.model().index(row, 0)).center()
    shown.contextMenuEvent(
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, at, shown.mapToGlobal(at))
    )
    shown.close()
    return entries


REMOVE = "Remove from mission"


@pytest.mark.parametrize("known", [True, False])
def test_remove_from_mission(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    known: bool,
) -> None:
    game.settings.commander_debug = True
    squadron = airborne.squadron(FlightType.BARCAP)
    before = (
        squadron.untasked_aircraft,
        len(squadron.available_pilots),
        squadron.owned_aircraft,
    )
    flight = airborne.cap(0, 200, pairs=1).flights[0]
    airborne.fly(210)
    name = flight.live_group_name
    assert name is not None
    commands.despawns.clear()
    if known:
        commands.groups = {name: 2}

    choose(airborne, flight, monkeypatch, REMOVE)
    airborne.w.wait_for(lambda: not airborne.remover.removing)
    assert [body for body, _ in commands.despawns] == [{"name": name}]
    assert rows(airborne.model(BLUE)) == game.blue.ato.packages == []
    assert any(flight.id in e.deleted_flights for e in airborne.w.map_events)
    assert before == (
        squadron.untasked_aircraft,
        len(squadron.available_pilots),
        squadron.owned_aircraft,
    )


@pytest.mark.parametrize("case", ["landed", "continued"])
def test_removal_waits_for_a_dialog(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The flight landed before it was removed: no turnaround all the same. Or
    the mission it was removed from is not the campaign's when the dialog closes."""
    squadron = airborne.squadron(FlightType.BARCAP)
    free = squadron.untasked_aircraft
    package = airborne.cap(0, 200, pairs=1)
    airborne.fly(210)
    dialog = open_dialog(airborne, package, monkeypatch)
    if case == "landed":
        airborne.land(1, package.flights[0])
    airborne.remover.remove(package.flights[0])
    airborne.w.wait_for(lambda: not airborne.remover.removing)
    assert game.blue.ato.packages == [package]
    if case == "continued":
        game.live.retire()

    dialog.reject()
    airborne.w.pump()
    if case == "landed":
        assert not game.blue.ato.packages
        assert squadron.untasked_aircraft == free
    else:
        assert game.blue.ato.packages == [package] and len(package.flights) == 1


def test_removal_waits_for_two_dialogs(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first flight is removed again while a second dialog shows it."""
    package = airborne.cap(0, 200)
    first, second = package.flights
    flight_dialog = open_flight_dialog(airborne, first, monkeypatch)
    airborne.fly(210)
    airborne.remover.remove(first)
    airborne.w.wait_for(lambda: not airborne.remover.removing)
    package_dialog = open_dialog(airborne, package, monkeypatch)
    airborne.remover.remove(first)
    airborne.w.wait_for(lambda: not airborne.remover.removing)
    airborne.remover.remove(second)
    airborne.w.wait_for(lambda: not airborne.remover.removing)

    flight_dialog.reject()
    assert package.flights == [second]
    package_dialog.reject()
    assert not game.blue.ato.packages


def test_refused_removal_is_shown(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_commands(monkeypatch, commands)
    commands.despawn_refuse = 409
    win = main_window(serve([event("state", state(game, 1))]), game)
    pumped_until(app, lambda: following(game) and game.live.cursor == 0)
    flight = launched_flight(game)
    squadron = flight.squadron
    free = squadron.untasked_aircraft

    win.flight_remover.remove(flight)
    pumped_until(app, lambda: not win.flight_remover.removing)
    assert flight.launched and game.blue.ato.packages == [flight.package]
    assert squadron.untasked_aircraft == free
    [box] = win.findChildren(QMessageBox)
    assert "the companion answered 409" in box.text()

    # Removed while a dialog shows it: autosaved once it has left the ATO.
    commands.despawn_refuse = None
    path = persistency.dynamic_autosave_path()
    before = mtime(path)
    monkeypatch.setattr(Dialog, "edit_package_dialog", None)
    model: PackageModel = win.game_model.ato_model.package_models.acquire(
        flight.package
    )
    Dialog.open_edit_package_dialog(model)
    dialog = Dialog.edit_package_dialog
    assert dialog is not None
    win.flight_remover.remove(flight)
    pumped_until(app, lambda: not win.flight_remover.removing)
    assert game.blue.ato.packages and mtime(path) == before
    dialog.reject()
    app.processEvents()
    assert not game.blue.ato.packages and mtime(path) != before


def test_menu_only_in_debug_mode(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = airborne.cap(0, 200)
    package.flights[1].flight_plan.tot_offset += timedelta(minutes=5)
    airborne.fly(210)
    flying, waiting = package.flights
    assert REMOVE not in choose(airborne, flying, monkeypatch)
    game.settings.commander_debug = True
    assert choose(airborne, flying, monkeypatch)[REMOVE]
    assert not choose(airborne, waiting, monkeypatch)[REMOVE]


def group_of(
    game: Game,
    flight: Flight,
    in_air: int,
    *km_off: float,
    player: str = "",
    rolled: Optional[float] = None,
) -> dict[str, Any]:
    """The flight's group as a snapshot has it, so many of it in the air; each of
    its aircraft so far off the flight's route, on it when not said, or all of them
    `rolled` metres from their stands at its field. The first may have a player."""
    corner = min(
        (w.position for w in flight.flight_plan.waypoints if w.name != "BULLSEYE"),
        key=lambda position: position.x,
    )
    off = dict(enumerate(km_off))
    field = flight.departure.position
    return {
        "name": flight.live_group_name,
        "cat": 0,
        "side": 2,
        "units": [
            {
                "name": name,
                "type": "Plane",
                "x": (
                    corner.x - 1000 * off.get(n, 0)
                    if rolled is None
                    else field.x + rolled
                ),
                "y": corner.y if rolled is None else field.y,
                "inAir": n < in_air,
                "player": player if n == 0 else "",
            }
            for n, name in enumerate(game.live.name_map.flight_units(flight))
        ],
    }


@pytest.mark.parametrize("then", ["still there", "gone", "off the ground"])
def test_stuck_flight_removed(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
    then: str,
) -> None:
    """The first try fails; `then` is what the snapshots after it show of the
    flight. It is gone when only the answer was lost."""
    caplog.set_level(logging.INFO)
    jammed, home, by_hand = (
        airborne.cap(rank, 200, pairs=1, start_type=StartType.COLD)
        for rank in (0, 1, 1)
    )
    by_hand.need = None
    flights = [p.flights[0] for p in (jammed, home, by_hand)]
    airborne.fly(205)
    assert all(f.launched for f in flights)
    commands.despawns.clear()

    def seen(minutes: float, *in_air: int) -> None:
        """The snapshot so long after the spawns, with so many of each flight in
        the air; -1: its group is not there."""
        airborne.send(
            205 + 60 * minutes,
            *(group_of(game, f, n) for f, n in zip(flights, in_air) if n >= 0),
        )
        airborne.commander.check()
        airborne.w.wait_for(lambda: not airborne.remover.removing)

    seen(44, 0, 2, 0)
    airborne.send(205 + 60 * 45.5)  # without any of them
    airborne.commander.check()
    assert not airborne.remover.removing
    # The second has landed, which the log does not say yet.
    game.settings.commander_mode_blue = CommanderMode.OFF
    seen(46, 0, 0, 0)
    assert not commands.despawns, "switched off, it removes nothing"
    game.settings.commander_mode_blue = CommanderMode.FIXED
    spawned, flights[0].launched_at = flights[0].launched_at, None
    seen(46.3, 0, 0, 0)
    assert not commands.despawns, "nobody saw when it was spawned"
    flights[0].launched_at = spawned
    seen(46.6, 1, 0, 0)
    assert not commands.despawns, "one of the pair is in the air"
    commands.despawn_refuse = 503
    seen(47, 0, 0, 0)
    assert len(commands.despawns) == 1
    assert game.blue.ato.packages == [jammed, home, by_hand]
    told = [r.message for r in caplog.records if "503" in r.message]
    assert any(m.startswith("Commander: blue: ") for m in told)
    assert "Removal: " not in caplog.text

    commands.despawn_refuse = None
    if then == "off the ground":
        seen(48, 2, 0, 0)
        seen(50, -1, 0, 0)
        assert len(commands.despawns) == 1
        assert game.blue.ato.packages == [jammed, home, by_hand]
        return
    seen(50, -1 if then == "gone" else 0, 0, 0)
    assert commands.despawns[1][0] == {"name": flights[0].live_group_name}
    assert game.blue.ato.packages == [home, by_hand]
    # It was found at 47 minutes; the second try removed it.
    [line] = [r.message for r in caplog.records if "stuck" in r.message]
    assert line.startswith("Commander: blue: removed CAP ")
    assert line.endswith(": stuck on the ground 47 min after its spawn")
    assert airborne.reason(jammed.need) is Reason.COOLDOWN


def test_astray_flight_removed(
    airborne: Airborne,
    game: Game,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """More than 200 km off its route, as measured to the line between its points,
    all of it that has not landed in the air."""
    caplog.set_level(logging.INFO)
    astray, by_hand = (airborne.cap(rank, 200, pairs=1) for rank in (0, 1))
    by_hand.need = None
    airborne.fly(205)
    [flight], [other] = astray.flights, by_hand.flights
    names = game.live.name_map.flight_units(flight)
    commands.despawns.clear()
    clock = 205.0

    def seen(*groups: dict[str, Any]) -> int:
        """How many have been removed after a snapshot with these groups."""
        nonlocal clock
        clock += 10
        airborne.send(clock, *groups)
        airborne.commander.check()
        airborne.w.wait_for(lambda: not airborne.remover.removing)
        return len(commands.despawns)

    assert not seen(group_of(game, flight, 2, 199, 199))
    assert not seen(group_of(game, flight, 2, 201, 199)), "one is near its route"
    assert not seen(group_of(game, flight, 1, 201, 201)), "one is on the ground"
    assert not seen(group_of(game, flight, 2, 201, 201, player="Viper"))
    missing = group_of(game, flight, 2, 201, 201)
    del missing["units"][1]
    assert not seen(missing), "nobody knows where the other is"
    assert not seen(group_of(game, other, 2, 900, 900)), "planned by hand"
    assert not seen()
    watch = WarWatch(BLUE)

    def told() -> list[GeneralEvent]:
        """What a general is told after the newest snapshot."""
        snapshot = LiveStateContext.get()
        assert snapshot is not None and snapshot.abs_time is not None
        return watch.look(game, snapshot.abs_time, snapshot)

    told()
    game.settings.commander_mode_blue = CommanderMode.OFF
    assert not seen(group_of(game, flight, 2, 201, 201)), "switched off"
    game.settings.commander_mode_blue = CommanderMode.FIXED

    airborne.entries(entry(1, "dead", unit={"name": names[1], "type": "Plane"}))
    owned = flight.squadron.owned_aircraft
    assert seen(group_of(game, flight, 1, 201)) == 1
    assert told() == [], "it was not lost"

    assert commands.despawns[0][0] == {"name": flight.live_group_name}
    assert game.blue.ato.packages == [by_hand]
    assert flight.squadron is other.squadron
    assert flight.squadron.owned_aircraft == owned, "no loss but the one shot down"
    assert flight.squadron.untasked_aircraft == owned - other.count
    [line] = [r.message for r in caplog.records if "off its route" in r.message]
    assert line.startswith("Commander: blue: removed CAP ")
    assert airborne.reason(astray.need) is Reason.COOLDOWN


def test_awacs_escort_is_not_astray(
    airborne: Airborne, game: Game, commands: FakeCommands
) -> None:
    """Its own route stays near the base. It is where the AWACS is, and comes home
    from there when that is lost."""
    [need] = [
        s.need
        for s in game.war.side(BLUE).statuses
        if s.need.key.kind is NeedKind.AWACS
    ]
    tasks = FlightType.AEWC, FlightType.ESCORT
    package = airborne.plan(need.key, need.target, 200, *tasks)
    awacs, escort = package.flights
    airborne.fly(205)
    for waypoint in awacs.flight_plan.waypoints:
        waypoint.position = waypoint.position.point_from_heading(180, 300_000)
    assert up(package) == [True, True]
    commands.despawns.clear()
    there = group_of(game, awacs, 1)
    beside = group_of(game, escort, 2)
    for unit in beside["units"]:
        unit |= {axis: there["units"][0][axis] for axis in "xy"}

    airborne.send(215, there, beside)
    airborne.commander.check()
    assert not airborne.remover.removing

    model: PackageModel = airborne.model(BLUE).package_models.acquire(package)
    model.cancel_or_abort_flight(awacs)
    assert package.flights == [escort]
    airborne.send(225, beside)
    airborne.commander.check()
    assert not airborne.remover.removing
    assert not commands.despawns


@pytest.mark.parametrize("lost", ["astray", "shot down"])
def test_escort_of_a_gone_awacs_astray(
    airborne: Airborne, game: Game, commands: FakeCommands, lost: str
) -> None:
    """It comes home from where the AWACS was, a way that is on no route any more;
    one that flies on is removed. A flight plan of one point stops nothing."""
    [need] = [
        s.need
        for s in game.war.side(BLUE).statuses
        if s.need.key.kind is NeedKind.AWACS
    ]
    pointless = airborne.cap(0, 200, pairs=1)
    tasks = FlightType.AEWC, FlightType.ESCORT
    package = airborne.plan(need.key, need.target, 200, *tasks)
    awacs, escort = package.flights
    airborne.fly(205)
    for waypoint in awacs.flight_plan.waypoints:
        waypoint.position = waypoint.position.point_from_heading(180, 600_000)
    commands.despawns.clear()
    [unrouted] = pointless.flights
    nowhere = group_of(game, unrouted, 2)
    plan, point = type(unrouted.flight_plan), unrouted.flight_plan.waypoints[0]
    clock = 205.0

    def seen(*groups: dict[str, Any]) -> list[str]:
        """What has been removed after a snapshot with these groups."""
        nonlocal clock
        clock += 10
        airborne.send(clock, nowhere, *groups)
        airborne.commander.check()
        airborne.w.wait_for(lambda: not airborne.remover.removing)
        return [despawn[0]["name"] for despawn in commands.despawns]

    def escort_at(share: float) -> dict[str, Any]:
        """The escort so far on its way home from the AWACS's station."""
        group = group_of(game, escort, 2)
        home = escort.arrival.position
        for unit in group["units"]:
            unit["x"] = station["x"] + share * (home.x - station["x"])
            unit["y"] = station["y"] + share * (home.y - station["y"])
        return group

    [station] = group_of(game, awacs, 1)["units"]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plan, "waypoints", property(lambda _: [point]))
        gone = []
        if lost == "astray":
            gone = [awacs.live_group_name]
            assert seen(group_of(game, awacs, 1, 1000), escort_at(0)) == gone
        else:
            model: PackageModel = airborne.model(BLUE).package_models.acquire(package)
            model.cancel_or_abort_flight(awacs)
        assert package.flights == [escort]

        for share in (0, 0.25, 0.5, 0.75, 1):
            assert seen(escort_at(share)) == gone
        name = escort.live_group_name
        assert seen(group_of(game, escort, 2, 1500, 1500)) == [*gone, name]
    assert package not in game.blue.ato.packages


@pytest.mark.parametrize("field", ["quiet", "queue", "take-off", "unseen", "starting"])
def test_jammed_flight_removed(
    airborne: Airborne, game: Game, commands: FakeCommands, field: str
) -> None:
    """The flight rolls 3 minutes after its spawn, then stands still; `field` is
    what else its airfield shows. It is removed after 5 quiet minutes."""
    package = airborne.cap(0, 200, pairs=1, start_type=StartType.COLD)
    [flight] = package.flights
    airborne.fly(205)
    assert flight.launched
    commands.despawns.clear()
    at = flight.departure.position

    def other(name: str, x: float, in_air: bool = False) -> dict[str, Any]:
        unit = {"name": name, "type": "Su-25", "x": at.x + x, "y": at.y}
        return {"name": name, "cat": 0, "side": 2, "units": [unit | {"inAir": in_air}]}

    removed_at: Optional[float] = None
    for step in range(0, 24):  # to 11.5 minutes after the spawn
        minutes = step / 2
        if field == "unseen" and 4 <= minutes < 8:
            continue
        rolled = 300.0 if minutes >= 3 and field != "starting" else 0.0
        airborne.send(
            205 + 60 * minutes,
            group_of(game, flight, 0, rolled=rolled),
            other("Parked", 500),
            other("Queue", 600 + (20 * (step // 2) if field == "queue" else 0)),
            other("Leaving", 900, in_air=field == "take-off" and minutes >= 6),
        )
        airborne.commander.check()
        airborne.w.wait_for(lambda: not airborne.remover.removing)
        if commands.despawns:
            removed_at = minutes
            break
    # Unseen for 4 minutes: what moved then is not known, so it counts afresh.
    expected = {"quiet": 8, "queue": None, "take-off": 11, "unseen": None}
    assert removed_at == expected.get(field)
    assert (package in game.blue.ato.packages) == (removed_at is None)


def table_rows(panel: SidePanel) -> list[list[str]]:
    """The panel's table as it reads: need, target, state, opens, package."""
    table = panel.table
    items = [
        [table.item(row, column) for column in range(table.columnCount())]
        for row in range(table.rowCount())
    ]
    return [[item.text() if item is not None else "" for item in row] for row in items]


def row_of(game: Game, need: Optional[NeedKey]) -> int:
    """The row of blue's need: the table has them in the pass's order."""
    keys = [s.need.key for s in game.war.side(BLUE).statuses]
    assert need is not None
    return keys.index(need)


def war_window(a: War) -> WarWindow:
    liberation_theme.set_theme_index(liberation_theme.DEFAULT_THEME_INDEX)
    uiconstants.load_icons()  # the window's icon
    win = WarWindow(a.w.game_model, a.commander, a.launcher, a.remover, a.w.link)
    win.show()
    return win


def test_war_window_shows_the_pass(airborne: Airborne, game: Game) -> None:
    game.settings.commander_limit_blue = 4
    flying, standby = airborne.cap(0, 200), airborne.cap(1, 201)
    first, second = sam_sites(game, 2)
    key = NeedKey(NeedKind.DEAD, str(first.id))
    by_hand = airborne.plan(key, first, 5000, FlightType.DEAD)
    by_hand.need = None
    airborne.fly(210)
    game.war.side(BLUE).forbidden_targets = {str(second.id)}
    win = war_window(airborne)
    panel = win.panels[BLUE]
    airborne.commander.decide_now(BLUE)

    shown = table_rows(panel)
    assert len(shown) == len(game.war.side(BLUE).statuses)
    up_row = shown[row_of(game, flying.need)]
    assert up_row[:3] == ["CAP", flying.target.name, "Flying"]
    assert up_row[4].startswith("TOT ") and ", 4 x " in up_row[4]
    assert shown[row_of(game, standby.need)][2] == "Standby"
    hand_row = shown[row_of(game, key)]
    assert hand_row[:3] == ["DEAD", first.name, "Waiting"]
    assert hand_row[4].startswith("by hand, ")
    other = NeedKey(NeedKind.DEAD, str(second.id))
    other_row = shown[row_of(game, other)]
    assert (other_row[2], other_row[4]) == ("Forbidden", "")

    # What a pass can say of a need that has no package.
    side = game.war.side(BLUE)
    side.forbidden_targets.clear()
    now = game.conditions.start_time + timedelta(seconds=210)
    side.cooldowns = {other: now + timedelta(minutes=10)}
    strike = NeedKey(NeedKind.STRIKE, "a factory")
    texts = {
        Reason.BLOCKED: f"Blocked by {first.name}, {second.name}",
        Reason.SHARE: "Share used up",
        Reason.QUEUE: "Queue full",
        Reason.TOO_BIG: "Over the limit",
        Reason.NO_AIRCRAFT: "No aircraft",
        Reason.PLAN_FAILED: "No route",
        Reason.NOT_ORDERED: "Not ordered",
        # Forbidden at the pass, and no more since.
        Reason.FORBIDDEN: "Open",
        None: "Open",
    }
    side.statuses = [
        NeedStatus(Need(key, first, (), (strike,), None, None), None, None, False),
        NeedStatus(
            Need(other, second, (), (strike,), None, None),
            None,
            Reason.COOLDOWN,
            False,
        ),
        *(
            NeedStatus(
                Need(strike, first.control_point, (key, other), (), None, None),
                None,
                reason,
                False,
            )
            for reason in texts
        ),
    ]
    airborne.send(211)  # drawn again at each snapshot
    shown = table_rows(panel)
    assert shown[1][2] == f"Cooldown until {now + timedelta(minutes=10):%H:%M}"
    assert [row[2] for row in shown[2:]] == list(texts.values())
    assert shown[0][3] == first.control_point.name

    def tabs() -> list[str]:
        shown = [n for n in range(win.tabs.count()) if win.tabs.isTabVisible(n)]
        return [win.tabs.tabText(n) for n in shown]

    assert tabs() == ["Blue"]
    assert not panel.decide_button.isVisible()
    game.settings.commander_debug = True
    win.refresh()
    assert tabs() == ["Blue", "Red"]
    assert panel.decide_button.isEnabled()
    red = win.panels[RED]
    assert not red.decide_button.isEnabled(), "red's commander is switched off"
    assert "switched off" in red.hint.text()


def test_war_window_names_the_missing_escorts(airborne: Airborne, game: Game) -> None:
    [site] = sam_sites(game, 1)
    need = Need(NeedKey(NeedKind.DEAD, str(site.id)), site, (), (), None, None)
    win = war_window(airborne)
    texts = {
        (FlightType.SEAD,): "No SEAD",
        (FlightType.SEAD_ESCORT, FlightType.SEAD_SWEEP): "No SEAD Escort or SEAD Sweep",
        (FlightType.ESCORT,): "No fighter escort",
    }
    game.war.side(BLUE).statuses = [
        NeedStatus(need, None, Reason.NO_ESCORT, False, missing) for missing in texts
    ]

    airborne.send(0)

    assert [row[2] for row in table_rows(win.panels[BLUE])] == list(texts.values())


def test_pass_says_why_it_ran(
    war: Callable[[], War], game: Game, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "game.warcommander")
    w = war()
    w.at(0)
    w.commander.decide_now(BLUE)
    [site] = sam_sites(game, 1)
    w.kill(1, site)
    w.at(30)

    lines = [r.message for r in caplog.records if " pass (" in r.message]
    assert [line.split(", ")[0] for line in lines] == [
        "Commander: red pass (regular)",
        "Commander: blue pass (asked for by the user)",
        "Commander: red pass (the war changed)",
    ]


def test_package_flies_once_an_aircraft_is_in_the_air(
    airborne: Airborne, game: Game
) -> None:
    package = airborne.cap(0, 200, start_type=StartType.COLD)
    first, second = package.flights
    win = war_window(airborne)
    airborne.commander.decide_now(BLUE)

    def state() -> str:
        return table_rows(win.panels[BLUE])[row_of(game, package.need)][2]

    assert state() == "Waiting"
    airborne.fly(205)
    assert up(package) == [True, True]
    airborne.send(300, group_of(game, first, 0), group_of(game, second, 0))
    assert state() == "Launched"
    airborne.send(400, group_of(game, first, 1), group_of(game, second, 0))
    assert state() == "Flying"
    # So it stays: with the first on the ground again, and gone.
    airborne.send(500, group_of(game, first, 0), group_of(game, second, 0))
    assert state() == "Flying"
    package.remove_flight(first)
    airborne.send(600, group_of(game, second, 0))
    assert state() == "Flying"


def test_pin_and_forbid(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting, in_dialog = airborne.cap(0, 5000, pairs=1), airborne.cap(1, 5000, pairs=1)
    by_hand = airborne.cap(0, 5100, pairs=1)
    by_hand.need = None
    side = game.war.side(BLUE)
    win = war_window(airborne)
    panel = win.panels[BLUE]
    box = panel.kind_boxes[NeedKind.CAP]
    assert box.isChecked()
    airborne.commander.decide_now(BLUE)

    last = side.statuses[-1].need.key
    panel.table.selectRow(row_of(game, last))
    panel.pin_button.click()
    assert table_rows(panel)[-1][0].endswith(" (pinned)")
    airborne.commander.decide_now(BLUE)
    assert side.statuses[0].need.key == last
    assert panel.selected_need == last, "the selection follows the need"
    airborne.passes.clear()
    assert rows(airborne.model(BLUE)) == [waiting, in_dialog, by_hand]

    panel.table.selectRow(row_of(game, waiting.need))
    panel.forbid_button.click()
    assert rows(airborne.model(BLUE)) == [in_dialog, by_hand]
    dialog = open_dialog(airborne, in_dialog, monkeypatch)
    box.setChecked(False)
    airborne.commander.check()
    assert rows(airborne.model(BLUE)) == [in_dialog, by_hand]
    dialog.reject()
    assert airborne.at(400) == [BLUE], "one pass, for the aircraft now free"
    assert rows(airborne.model(BLUE)) == game.blue.ato.packages == [by_hand]
    need = waiting.need
    assert need is not None and in_dialog.need is not None
    assert need.target in side.forbidden_targets
    assert not {need, in_dialog.need} & side.cooldowns.keys(), "they do not wait"
    panel.table.selectRow(row_of(game, need))
    panel.clear_button.click()
    panel.table.selectRow(row_of(game, last))
    panel.clear_button.click()
    assert not side.pins and not side.forbidden_targets

    # Forbidden in a save that was loaded, its package kept by a dialog then.
    side.forbidden_kinds.clear()
    airborne.cap(0, 5000, pairs=1)
    side.forbidden_kinds.add(NeedKind.CAP)
    airborne.commander.check()
    assert game.blue.ato.packages == [by_hand]


def test_edited_package_is_the_users(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    game.settings.commander_limit_blue = 0
    package = airborne.cap(0, 200)
    need = package.need
    airborne.fly(210)
    assert package.standby_since is not None
    dialog = open_dialog(airborne, package, monkeypatch)
    dialog.reject()
    assert package.need == need, "opened and closed unchanged"

    dialog = open_dialog(airborne, package, monkeypatch)
    later = game.conditions.start_time + timedelta(minutes=10)
    dialog.start_edit.setDateTime(qt_time(later))  # type: ignore[attr-defined]
    moved = package.time_over_target
    airborne.fly(215)
    assert not any(up(package))
    dialog.accept()
    assert package.need is None and package.time_over_target == moved
    airborne.fly(605)
    assert up(package) == [True, True]
    assert need is not None
    airborne.commander.decide_now(BLUE)
    [status] = [s for s in game.war.side(BLUE).statuses if s.need.key == need]
    assert (status.package, status.reason) == (package, None)


@pytest.mark.parametrize("edit", ["size", "task", "clone", "cancel one", "cancel all"])
def test_edits_that_hand_a_package_over(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    """On standby since its start: it goes at once, as the user did not move it."""
    game.settings.commander_limit_blue = 0
    package = airborne.cap(0, 200)
    need = package.need
    airborne.fly(210)
    airborne.send(500)
    model: PackageModel = airborne.model(BLUE).package_models.acquire(package)
    flights = QFlightList(airborne.w.game_model, model, airborne.launcher)
    if edit == "task":
        dialog = open_flight_dialog(airborne, package.flights[0], monkeypatch)
        # By itself: with the new task the dialog plans a new route too.
        package.flights[0].flight_type = FlightType.TARCAP
        dialog.reject()
    elif edit == "size":
        dialog = open_flight_dialog(airborne, package.flights[0], monkeypatch)
        dialog.reject()
        assert package.need == need, "opened and closed unchanged"
        dialog = open_flight_dialog(airborne, package.flights[0], monkeypatch)
        settings = dialog.flight_planner.general_settings_tab  # type: ignore[attr-defined]
        settings.flight_slot_editor.aircraft_count_spinner.setValue(1)
        dialog.reject()
    elif edit == "clone":
        plan = package.flights[0].flight_plan
        was_at = plan.target_was_at = package.target.position.point_from_heading(0, 9)
        flights.clone_flight(model.index(0))
        assert len(package.flights) == 3
        assert package.flights[-1].flight_plan.target_was_at == was_at
    else:
        for _ in range(1 if edit == "cancel one" else 2):
            flights.cancel_or_abort_flight(model.index(0))

    assert package.need is None and package.standby_since is None
    if edit == "cancel all":
        assert airborne.reason(need) is Reason.COOLDOWN
        return
    airborne.fly(505)
    airborne.fly(510)
    assert any(up(package))


@pytest.mark.parametrize("change", ["landed", "Launch pressed", "ship sailed"])
def test_what_others_change_is_no_edit(
    airborne: Airborne, game: Game, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """While a dialog shows the package."""
    package = airborne.cap(0, 200)
    need = package.need
    first, second = package.flights
    if change == "landed":
        second.flight_plan.tot_offset += timedelta(hours=1)
        airborne.fly(210)
        dialog = open_flight_dialog(airborne, second, monkeypatch)
        airborne.land(1, first)
        assert package.flights == [second]
    elif change == "Launch pressed":
        game.settings.commander_limit_blue = 0
        airborne.fly(210)
        planned = package.time_over_target
        dialog = open_dialog(airborne, package, monkeypatch)
        airborne.send(600)
        airborne.launcher.launch_now(first)
        assert package.time_over_target != planned
        airborne.w.wait_for(lambda: first.launched)
    else:
        second.flight_plan.tot_offset += timedelta(hours=1)
        dialog = open_flight_dialog(airborne, second, monkeypatch)
        sailed = follow.Movement(500, 0)
        monkeypatch.setattr(follow, "marker_movement", lambda *_args: sailed)
        airborne.send(160)
        assert second.flight_plan.followed["arrival"] == sailed
    dialog.reject()
    assert package.need == need


def test_dragged_waypoint_hands_over_on_the_gui_thread(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    game: Game,
) -> None:
    """The map's request comes on a thread of the server, maybe during a pass."""
    main_window(serve([event("state", state(game, 1))]), game)
    pumped_until(app, lambda: following(game))
    flight = plan_by_hand(game, 2)
    package = flight.package
    need = package.need = NeedKey(NeedKind.CAP, str(package.target.id))  # type: ignore[attr-defined]
    since = package.standby_since = game.conditions.start_time
    waypoint = flight.flight_plan.waypoints[1]
    at = waypoint.position.latlng()
    server = FastAPI()
    server.include_router(router)
    answers: list[int] = []

    def drag() -> None:
        reply = TestClient(server).post(
            f"/waypoints/{flight.id}/2/position",
            json={"lat": at.lat + 0.1, "lng": at.lng},
        )
        answers.append(reply.status_code)

    thread = threading.Thread(target=drag)
    thread.start()
    thread.join()
    assert answers == [204] and waypoint.position.latlng().lat > at.lat + 0.05
    assert (package.need, package.standby_since) == (need, since)

    app.processEvents()
    assert (package.need, package.standby_since) == (None, None)
    assert game.blue.ato.packages == [package]


def test_remove_all(
    app: QApplication,
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],
    boxes: Boxes,
    game: Game,
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """From the main window's War window, which follows the game."""
    caplog.set_level(logging.INFO)
    use_commands(monkeypatch, commands)
    commands.despawn_refuse = 409
    game.settings.commander_debug = True
    win = main_window(serve([event("state", state(game, 1))]), game)
    pumped_until(app, lambda: following(game) and game.live.cursor == 0)
    flights = [launched_flight(game), launched_flight(game)]
    assert win.warAction.isVisible()
    win.warAction.trigger()
    war_win = win.war_window
    assert war_win is not None and war_win.isVisible()
    button = war_win.panels[BLUE].remove_button

    button.click()
    assert boxes.shown[-1][2] == ("Remove all 2 blue flights from the running mission?")
    assert not win.flight_remover.removing, "answered No"
    boxes.answer = QMessageBox.StandardButton.Yes
    button.click()
    pumped_until(app, lambda: not win.flight_remover.removing)
    assert all(f.package in game.blue.ato.packages for f in flights)
    [box] = win.findChildren(QMessageBox)
    assert box.text().count("the companion answered 409") == 2

    commands.despawn_refuse = None
    button.click()
    pumped_until(app, lambda: not win.flight_remover.removing)
    assert not game.blue.ato.packages
    assert "Commander:" not in caplog.text
    assert len(win.findChildren(QMessageBox)) == 1

    win.setGame(None)
    assert not war_win.isVisible() and not win.warAction.isVisible()
    win.setGame(game)
    win.warAction.trigger()
    assert war_win.isVisible() and war_win.panels[BLUE].table.rowCount() == 0
