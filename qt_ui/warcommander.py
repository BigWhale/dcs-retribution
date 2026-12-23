"""Runs a dynamic campaign's commanders: red and blue plan by themselves.

Every second `check` looks whether a side is due for a pass
(`game.warcommander.decide.run_pass`) by the mission clock. A side has one every
`PASS_INTERVAL`, blue's `BLUE_AFTER` behind red's; the first comes when planning
opens in a mission of the campaign (Begin, Continue, a save picked up), and
another mission starts the times afresh. They are not saved. A side also has one
at once, at most every `EXTRA_INTERVAL`, after the war changed
(`LiveLosses.war_changed`) or a flight left an ATO, such as one the user
cancelled; what a pass cancels itself asks for none. These extra passes do not
move the regular ones.

A pass runs only while the campaign's own mission is followed, the link receives,
the mission's time is known, planning is open (`planning_locked`) and no entry of
the event log waits to be applied. A side whose commander is switched off has
none; switched on again, it is due at once. A check runs one pass at most, so the
window stands still for one at a time. A pass runs on the GUI thread and changes
the ATO through its Qt models, so the lists and the map follow; one that takes
over `SLOW_MS` is logged as a warning, one that fails is logged, and the next
comes at its time.

A package shown in the package dialog, or with a flight in the edit-flight dialog,
is neither cancelled nor moved; a pass after the dialog has closed does that.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from game import Game
from game.ato.flight import Flight
from game.ato.package import Package
from game.companionlink.livestate import LiveStateContext
from game.server import EventStream
from game.sim import GameUpdateEvents
from game.theater import Player
from game.warcommander.decide import run_pass
from qt_ui.dialogs import planning_locked
from qt_ui.flightlauncher import FlightLauncher
from qt_ui.livelosses import LiveLosses, shown_in_dialog
from qt_ui.models import AtoModel, GameModel, PackageModel

log = logging.getLogger(__name__)

#: How often the commander looks for a side that is due, in milliseconds.
CHECK_INTERVAL_MS = 1000
#: Mission time between a side's regular passes.
PASS_INTERVAL = timedelta(minutes=5)
#: How long after red's passes blue's come.
BLUE_AFTER = timedelta(minutes=2.5)
#: Mission time between a side's extra passes, at least.
EXTRA_INTERVAL = timedelta(minutes=1)
#: A pass slower than this many milliseconds is logged as a warning.
SLOW_MS = 1000


@dataclass
class _Times:
    """When a side is due for a pass, in mission time."""

    #: Its next regular pass.
    regular: datetime
    #: Its last extra pass.
    last_extra: Optional[datetime] = None
    #: The war changed since its last pass.
    wanted: bool = False

    def due(self, now: datetime) -> bool:
        if now >= self.regular:
            return True
        return self.wanted and (
            self.last_extra is None or now >= self.last_extra + EXTRA_INTERVAL
        )

    def passing(self, now: datetime) -> None:
        """The side has its pass at `now`."""
        if now < self.regular:
            self.last_extra = now
        while self.regular <= now:
            self.regular += PASS_INTERVAL
        self.wanted = False


class WarCommander(QObject):
    #: A Player whose pass has ended, the ATO's lists and the map told.
    passed = Signal(object)

    def __init__(
        self,
        launcher: FlightLauncher,
        losses: LiveLosses,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._launcher = launcher
        self._game_model: Optional[GameModel] = None
        self._game: Optional[Game] = None
        # The mission (boot, session) the times below are for; None before the
        # first pass of a game.
        self._mission: Optional[tuple[str, int]] = None
        self._times: dict[Player, _Times] = {}
        # Both ATOs' flights when last looked at.
        self._flights: list[Flight] = []
        losses.war_changed.connect(self._want_passes)
        self._timer = QTimer(self)
        self._timer.setInterval(CHECK_INTERVAL_MS)
        # (PySide6 6.4's stub lacks the signal.)
        self._timer.timeout.connect(self.check)  # type: ignore[attr-defined]

    def set_game(self, game_model: GameModel) -> None:
        """Follows the game on screen: checks every second for a dynamic game.
        Another game starts the times afresh."""
        self._game_model = game_model
        game = game_model.game
        if game is self._game:
            return
        self._game = game
        self._mission = None
        self._times = {}
        self._flights = []
        if game is not None and game.dynamic_campaign:
            self._flights = _flights(game)
            self._timer.start()
        else:
            self._timer.stop()

    def stop(self) -> None:
        """Stops checking: the window closes."""
        self._timer.stop()

    @Slot()
    def check(self) -> None:
        """Runs the pass of the first side that is due, red's before blue's."""
        game = self._game
        if game is None or not game.dynamic_campaign:
            return
        now = self._time_to_plan(game)
        if now is None:
            return
        for player, times in self._times.items():
            if times.due(now) and _switched_on(game, player):
                self._pass(game, player, now)
                return

    def decide_now(self, player: Player) -> None:
        """Runs a pass of the side now, whenever it is due; none while no pass
        may run or its commander is switched off."""
        game = self._game
        if game is None or not game.dynamic_campaign:
            return
        now = self._time_to_plan(game)
        if now is None or not _switched_on(game, player):
            log.info(f"Commander: no pass for {player.name.lower()} now")
            return
        self._pass(game, player, now)

    def _time_to_plan(self, game: Game) -> Optional[datetime]:
        """The mission's time, when a pass may run now; None otherwise. Notes the
        flights that have left the ATOs, and starts the times of a new mission."""
        flights = _flights(game)
        in_ato = {id(flight) for flight in flights}
        if any(id(flight) not in in_ato for flight in self._flights):
            self._want_passes()
        self._flights = flights

        if (
            not game.live.following_own_mission
            or not self._launcher.receiving
            or planning_locked(game)
            or game.live.has_held
        ):
            return None
        now = LiveStateContext.clock().now()
        if now is not None and self._mission != game.live.current:
            self._mission = game.live.current
            self._times = {
                Player.RED: _Times(now),
                Player.BLUE: _Times(now + BLUE_AFTER),
            }
        return now

    @Slot()
    def _want_passes(self) -> None:
        for times in self._times.values():
            times.wanted = True

    def _pass(self, game: Game, player: Player, now: datetime) -> None:
        """The side's pass; whatever goes wrong is logged."""
        game_model = self._game_model
        assert game_model is not None
        self._times[player].passing(now)
        ato_model = game_model.ato_model_for(player)
        tots = [(p, p.time_over_target) for p in ato_model.ato.packages]
        started = time.perf_counter()
        try:
            run_pass(
                game, player, now, _ModelAto(ato_model), self._launcher.busy_flights()
            )
            _show_moved(ato_model, tots)
        except Exception:
            log.exception(f"Commander: the pass of {player.name.lower()} failed")
            return
        finally:
            # What the pass cancelled asks for no other.
            self._flights = _flights(game)
        ms = (time.perf_counter() - started) * 1000
        if ms > SLOW_MS:
            log.warning(f"Commander: the {player.name.lower()} pass took {ms:.0f} ms")
        self.passed.emit(player)


class _ModelAto:
    """A side's ATO as a pass changes it (`AtoPort`): through its Qt model, the
    map told."""

    def __init__(self, model: AtoModel) -> None:
        self._model = model

    def add(self, package: Package) -> None:
        with EventStream.event_context() as events:
            for flight in package.flights:
                events.new_flight(flight)
        self._model.add_package(package)

    def may_change(self, package: Package) -> bool:
        return not shown_in_dialog(package)

    def cancel(self, package: Package) -> bool:
        if not self.may_change(package):
            return False
        # Gives back what its flights hold, and sends them to the map as deleted.
        self._model.cancel_or_abort_package(package)
        return True


def _show_moved(ato_model: AtoModel, tots: list[tuple[Package, datetime]]) -> None:
    """Redraws the ATO's rows, and those packages a pass gave another time over
    target (`tots` has the times before it), also on the map."""
    in_ato = {id(package) for package in ato_model.ato.packages}
    events = GameUpdateEvents()
    for package, tot in tots:
        if id(package) in in_ato and package.time_over_target != tot:
            package_model: PackageModel = ato_model.package_models.acquire(package)
            package_model.update_tot()
            events.update_flights_in_package(package)
    if not events.empty:
        EventStream.put_nowait(events)
    ato_model.on_sim_update(GameUpdateEvents())


def _switched_on(game: Game, player: Player) -> bool:
    settings = game.settings
    return settings.commander_blue if player.is_blue else settings.commander_red


def _flights(game: Game) -> list[Flight]:
    return [
        flight
        for ato in (game.blue.ato, game.red.ato)
        for package in ato.packages
        for flight in package.flights
    ]
