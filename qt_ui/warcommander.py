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

A side whose commander is a general (`CommanderMode.GENERAL`) is asked and carries out
its orders in `General` (`qt_ui.general`), at each check before the passes. While it is
in command the side has only staff passes, at the regular times, none because the war
changed. While its fixed order stands in (`General.in_command` is False) it has all of
the fixed order's passes, the first one at once. What the launches and removals below
come to, and a redirect that fails, the general is told (`General.note`).

A pass runs only while the campaign's own mission is followed, the link receives,
the mission's time is known, planning is open (`planning_locked`) and no entry of
the event log waits to be applied. A side whose commander is switched off has
none; switched on again, it is due at once. A check runs one pass at most, or has one
general's report or orders, so the window stands still for one at a time. A pass runs
on the GUI thread and changes the ATO through its Qt models, so the lists and the map
follow; one that takes over `SLOW_MS` is logged as a warning, one that fails is logged,
and the next comes at its time.

Under the same conditions each check also sees to the launches of the packages
the commanders planned, those planned by hand left alone:

- Packages on standby that fit under the limit again are released, and those on it
  for too long are cancelled (`game.warcommander.limit`).
- A flight whose launch failed is tried once more after `RETRY_AFTER`, held to the
  limit like any other. One that fails again, was sent but not confirmed, or is held at
  a destroyed runway cannot launch. If the package's main flight is launched, only
  that flight is cancelled, otherwise all of the package that is not launched; an escort in the air goes home by its stop condition.

The need of whatever is cancelled so waits. What is wrong is read from the launcher
and the ATO at each check, not taken from the launcher's signals, which come once:
a dialog or a commander switched off may put the cancelling off.

Each new snapshot is searched for commander flights that never got off the ground
(`flightstatus.stuck`) or have left their route for good (`flightstatus.astray`):
they are removed from the mission (`FlightRemover`), or they would hold their places
under the limit for good. One that cannot be removed is tried again after
`RETRY_AFTER`, also when the snapshots do not show it any more: the answer to the
first try may be all that was lost. A CAP that a redirect may have left without a
group (`Redirector.unsure`) is removed when the first snapshot read after that does not
show it. A flight being redirected is left alone. Every check also frees the aircraft of
both sides whose turnaround is over, those of flights planned by hand too, and gives
both the replacements of their lost aircraft and pilots (`game.warcommander.supply`),
whether or not a commander is switched on. The same goes for the repairs of both
(`game.warcommander.repairs`), which `Repairer` sends to the mission, and, once a
minute of mission time, for the staff's look at the armies (`game.warcommander.staff`),
whose orders `Marshal` sends, and at their supply (`game.warcommander.convoys`), whose
convoys `Dispatcher` puts into the mission. Where a front line has moved far, CAS
packages not begun yet are planned again and the drones follow
(`game.warcommander.aircover`); a package shown in a dialog keeps its plan then. The
battle groups that the staff gives up as lost are written off
(`game.companionlink.livelosses.write_off`).

A commander that is switched off cancels and removes nothing. Its packages go on:
they are still held to the limit, released when they fit, and a failed launch is
tried once more. What would be cancelled stays, on standby until it fits or failed
until the user presses Launch, and is cancelled when the commander is switched on
again.

A package shown in the package dialog, or with a flight in the edit-flight dialog,
is neither cancelled, moved nor removed as stuck or astray; a check or pass after the
dialog has closed does that.

What the user forbids in the War window (`qt_ui.windows.WarWindow`) also cancels the
commander's waiting packages for it at once (`cancel_forbidden`), whether or not a
pass may run or the commander is switched on. Each check does so again, for one that a
dialog kept. Their needs do not wait, and the side has a pass for the aircraft that are
free again.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from game import Game
from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.companionlink.flightstatus import (
    ASTRAY,
    FlightStatus,
    GroundWatch,
    astray,
    status_of,
    stuck,
)
from game.companionlink.livelosses import settle, write_off
from game.companionlink.livestate import LiveStateContext
from game.companionlink.ordering import due
from game.companionlink.snapshot import LiveSnapshot, oldest_read
from game.server import EventStream
from game.settings import CommanderMode
from game.sim import GameUpdateEvents
from game.theater import Player
from game.warcommander.aircover import move_air
from game.warcommander.army import BattleGroup, Orbit
from game.warcommander.army import Orbit
from game.warcommander.convoys import supply
from game.warcommander.decide import COOLDOWN, run_pass
from game.warcommander.limit import (
    expired,
    has_begun,
    mode_of,
    release,
)
from game.warcommander.menu import package_label
from game.warcommander.needs import NeedKey, describe_package
from game.warcommander.orders import update_statuses
from game.warcommander.repairs import repair
from game.warcommander.staff import command, follow
from game.warcommander.supply import replace_lost
from qt_ui.dialogs import planning_locked
from qt_ui.dispatcher import Dispatcher
from qt_ui.flightlauncher import FlightLauncher, flight_locked
from qt_ui.flightremover import FlightRemover
from qt_ui.general import General
from qt_ui.livelosses import LiveLosses, not_saved, shown_in_dialog
from qt_ui.marshal import Marshal
from qt_ui.modelato import ModelAto, show_moved, show_replanned
from qt_ui.models import AtoModel, GameModel, PackageModel
from qt_ui.redirector import Redirector
from qt_ui.repairer import Repairer

log = logging.getLogger(__name__)

#: How often the commander looks for a side that is due, in milliseconds.
CHECK_INTERVAL_MS = 1000
#: Mission time between a side's regular passes.
PASS_INTERVAL = timedelta(minutes=5)
#: How long after red's passes blue's come.
BLUE_AFTER = timedelta(minutes=2.5)
#: Mission time between a side's extra passes, at least.
EXTRA_INTERVAL = timedelta(minutes=1)
#: Mission time from a commander's failed launch to its second try, and between
#: the tries to remove a stuck or astray flight.
RETRY_AFTER = timedelta(minutes=2)
#: Mission time between the staff's looks at the armies.
COMMAND_INTERVAL = timedelta(minutes=1)
#: A pass slower than this many milliseconds is logged as a warning.
SLOW_MS = 1000
#: The log tells of a look of the staff that takes longer than this many milliseconds.
SLOW_LOOK_MS = 100


@dataclass
class _Times:
    """When a side is due for a pass, in mission time."""

    #: Its next regular pass.
    regular: datetime
    #: Its last extra pass.
    last_extra: Optional[datetime] = None
    #: The war changed since its last pass.
    wanted: bool = False
    #: Its general was in command at the last check.
    in_command: bool = True
    #: Its general has failed, and the fixed order had no pass since.
    stands_in: bool = False

    def due(self, now: datetime, extra: bool) -> Optional[str]:
        """Why the side has its pass at `now`; None while it has none. Without
        `extra` only the regular ones."""
        if self.stands_in:
            return "the general failed"
        if now >= self.regular:
            return "regular"
        if (
            extra
            and self.wanted
            and (self.last_extra is None or now >= self.last_extra + EXTRA_INTERVAL)
        ):
            return "the war changed"
        return None

    def passing(self, now: datetime) -> None:
        """The side has its pass at `now`."""
        if now < self.regular:
            self.last_extra = now
        while self.regular <= now:
            self.regular += PASS_INTERVAL
        self.wanted = False
        self.stands_in = False

    def follow(self, in_command: bool) -> None:
        """Whether the side's general is in command now."""
        self.stands_in = not in_command and (self.in_command or self.stands_in)
        self.in_command = in_command


@dataclass
class _Removal:
    """A flight to be removed from the mission."""

    why: str
    #: When to try again.
    retry_at: datetime
    #: The general was told that it was refused.
    told: bool = False


class WarCommander(QObject):
    #: A Player whose pass or redirect has ended, the ATO's lists and the map told.
    passed = Signal(object)

    def __init__(
        self,
        launcher: FlightLauncher,
        losses: LiveLosses,
        remover: FlightRemover,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._launcher = launcher
        self._remover = remover
        self.redirector = Redirector(launcher, losses, remover, self)
        self.redirector.done.connect(self._on_redirected)
        self.redirector.unsure.connect(self._on_unsure)
        self.repairer = Repairer(launcher, self)
        self.marshal = Marshal(self)
        self.dispatcher = Dispatcher(launcher, self)
        self.general = General(
            lambda player: ModelAto(self._ato_model(player)), self.redirector, self
        )
        self._game_model: Optional[GameModel] = None
        self._game: Optional[Game] = None
        # The mission (boot, session) the times below are for; None before the
        # first pass of a game.
        self._mission: Optional[tuple[str, int]] = None
        self._times: dict[Player, _Times] = {}
        # When the staff last looked at the armies in that mission.
        self._commanded: Optional[datetime] = None
        # Both ATOs' flights when last looked at.
        self._flights: list[Flight] = []
        # The commanders' flights whose launch failed: when to try again, None
        # once that is done.
        self._retries: dict[Flight, Optional[datetime]] = {}
        # A launch was tried again at this check.
        self._retried = False
        # The snapshot last searched for stuck and astray flights.
        self._searched: Optional[LiveSnapshot] = None
        # What it and those before it showed moving at the airfields.
        self._watch = GroundWatch()
        # Those found.
        self._removals: dict[Flight, _Removal] = {}
        # Those that a redirect may have left without a group: since when, and why.
        self._unsure: dict[Flight, tuple[datetime, str]] = {}
        remover.removed.connect(self._on_removed)
        remover.refused.connect(self._on_refused)
        losses.war_changed.connect(self._want_passes)
        self._timer = QTimer(self)
        self._timer.setInterval(CHECK_INTERVAL_MS)
        # (PySide6 6.4's stub lacks the signal.)
        self._timer.timeout.connect(self.check)  # type: ignore[attr-defined]

    def set_game(self, game_model: GameModel) -> None:
        """Follows the game on screen: checks every second for a dynamic game.
        Another game starts the times afresh."""
        self._game_model = game_model
        self.general.set_game(game_model)
        self.redirector.set_game(game_model)
        game = game_model.game
        if game is self._game:
            return
        self.repairer.stop()
        self.marshal.stop()
        self.dispatcher.stop()
        self._game = game
        self._mission = None
        self._times = {}
        self._commanded = None
        self._flights = []
        self._retries = {}
        self._removals = {}
        self._unsure = {}
        if game is not None and game.dynamic_campaign:
            self._flights = _flights(game)
            self._timer.start()
        else:
            self._timer.stop()

    def stop(self) -> None:
        """Stops checking: the window closes."""
        self._timer.stop()
        self.redirector.stop()
        self.repairer.stop()
        self.marshal.stop()
        self.dispatcher.stop()

    @Slot()
    def check(self) -> None:
        """Ends turnarounds, replaces lost aircraft, sends repairs, commands the armies,
        removes stuck and astray flights and sees to the launches of both sides'
        packages, then sees to the generals, then runs the pass of the first side that
        is due, red's before blue's. What goes wrong in one step is logged, and the next
        goes on."""
        game = self._game
        if game is None or not game.dynamic_campaign:
            return
        now = self._time_to_plan(game)
        if now is None:
            return
        for player in self._times:
            with _logged(f"cancelling what {player.name.lower()} forbids"):
                self.cancel_forbidden(player)
        with _logged("ending turnarounds"):
            for coalition in (game.blue, game.red):
                for squadron in coalition.air_wing.iter_squadrons():
                    squadron.end_turnaround(now)
        with _logged("replacing lost aircraft"):
            for player in (Player.BLUE, Player.RED):
                replace_lost(game, player, now)
        snapshot = LiveStateContext.get()
        for player in (Player.BLUE, Player.RED):
            with _logged(f"{player.name.lower()}'s repairs"):
                self._repair(game, player, now, snapshot)
        with _logged("commanding the army"):
            self._command_armies(game, now, snapshot)
        with _logged("removing stuck and astray flights"):
            self._remove_lost(game, now)
        self._retried = False
        for player in self._times:
            self._see_to_launches(game, player, now)
        # What that cancelled asks for no pass.
        self._flights = _flights(game)
        if self._see_to_generals(game, now):
            return
        for player, times in self._times.items():
            mode = mode_of(game, player)
            why = times.due(now, extra=not self.general.in_command(player))
            if why is not None and mode is not CommanderMode.OFF:
                self._pass(game, player, now, why)
                return

    def _repair(
        self,
        game: Game,
        player: Player,
        now: datetime,
        snapshot: Optional[LiveSnapshot],
    ) -> None:
        """Orders what the side gets back now and has it sent."""
        if snapshot is None or (snapshot.boot, snapshot.session) != game.live.current:
            return
        orders = repair(game, player, now, snapshot)
        self.repairer.send(game, orders, snapshot)

    def _command_armies(
        self, game: Game, now: datetime, snapshot: Optional[LiveSnapshot]
    ) -> None:
        """Once a minute the staff looks at both armies and their supply. What it wants
        of them that the mission has not confirmed is sent, and so are the convoys that
        are not in the mission."""
        if snapshot is None or (snapshot.boot, snapshot.session) != game.live.current:
            return
        # The clock may go back a little with a new snapshot.
        if (
            self._commanded is not None
            and abs(now - self._commanded) < COMMAND_INTERVAL
        ):
            return
        self._commanded = now
        with _look_timed():
            self._look_at_armies(game, now, snapshot)

    def _look_at_armies(
        self, game: Game, now: datetime, snapshot: LiveSnapshot
    ) -> None:
        events = GameUpdateEvents()
        follow(game, snapshot, now, events)
        try:
            supply(game, snapshot, now)
            lost = command(game, snapshot, now)
            if lost:
                self._write_off(game, lost, (snapshot.boot, snapshot.session))
        finally:
            # After the tactics are picked, as the map shows them with the places.
            EventStream.put_nowait(events)
        orders = due(game, snapshot)
        drones: list[tuple[str, Orbit]] = []
        with _logged("moving CAS and drones"):
            drones = self._move_air(game, now, snapshot)
        self.marshal.send(game, [*orders, *drones], snapshot)
        self.dispatcher.send(game, snapshot, now)

    def _write_off(
        self, game: Game, lost: list[BattleGroup], mission: tuple[str, int]
    ) -> None:
        """Those left behind the enemy's line are lost, and the map is told."""
        batch = write_off(game, lost, mission)
        settle(game, batch, not_saved())
        EventStream.put_nowait(batch.events)

    def _move_air(
        self, game: Game, now: datetime, snapshot: LiveSnapshot
    ) -> list[tuple[str, Orbit]]:
        """Plans CAS again where the line moved, the lists and the map told; the drones
        to order."""
        launching = self._launcher.busy_flights()
        packages, drones = move_air(
            game,
            snapshot,
            now,
            left_alone=[
                package
                for coalition in (game.blue, game.red)
                for package in coalition.ato.packages
                if has_begun(package, launching) or shown_in_dialog(package)
            ],
        )
        if packages:
            show_replanned(
                [self._ato_model(player) for player in (Player.BLUE, Player.RED)],
                packages,
            )
        return drones

    def _see_to_generals(self, game: Game, now: datetime) -> bool:
        """The generals look, are asked and have their orders carried out. Whether
        one of them took time; the other's turn is at the next check then."""
        took_time = False
        for player, times in self._times.items():
            with _logged(f"the check of {player.name.lower()}'s general"):
                took_time = self.general.check(
                    player, now, self._launcher.busy_flights()
                )
            if mode_of(game, player) is CommanderMode.GENERAL:
                times.follow(self.general.in_command(player))
            if took_time:
                # What its orders cancelled asks for no pass.
                self._flights = _flights(game)
                return True
        return False

    def decide_now(self, player: Player) -> None:
        """Runs a pass of the side now, whenever it is due, or has its general asked
        at the next check; nothing while no pass may run or its commander is switched
        off."""
        game = self._game
        if game is None or not game.dynamic_campaign:
            return
        now = self._time_to_plan(game)
        if now is None or not switched_on(game, player):
            log.info(f"Commander: no pass for {player.name.lower()} now")
            return
        if mode_of(game, player) is CommanderMode.GENERAL:
            self.general.ask_now(player)
            return
        self._pass(game, player, now, "asked for by the user")

    def why_no_pass(self, player: Player) -> Optional[str]:
        """Why `decide_now` would do nothing for the side; None when it runs a
        pass."""
        game = self._game
        if game is None or not game.dynamic_campaign:
            return "no dynamic campaign is open"
        if not switched_on(game, player):
            return f"the {player.name.lower()} commander is switched off"
        why = self._why_no_planning(game)
        if why is None and LiveStateContext.clock().now() is None:
            why = "the mission's time is not known"
        return why

    def cancel_forbidden(self, player: Player) -> None:
        """Cancels the side's waiting packages of the commander whose need the user
        forbids, but for one shown in a dialog."""
        game = self._game
        if game is None or not game.dynamic_campaign:
            return
        side = game.war.side(player)
        port = ModelAto(self._ato_model(player))
        for package in list(game.coalition_for(player).ato.packages):
            need = package.need
            if need is None or not side.forbids(need):
                continue
            if has_begun(package, self._launcher.busy_flights()):
                continue
            flights = list(package.flights)
            if not port.cancel(package):
                continue
            if side.packages.get(need) is package:
                del side.packages[need]
            # That they left asks both sides for a pass; only this one needs it.
            self._flights = [f for f in self._flights if f not in flights]
            if player in self._times:
                self._times[player].wanted = True
            log.info(
                f"Commander: {player.name.lower()}: cancelled "
                f"{describe_package(package, need)}: the user forbids it"
            )

    def _why_no_planning(self, game: Game) -> Optional[str]:
        if not game.live.following_own_mission:
            return "the campaign's own mission is not followed"
        if not self._launcher.receiving:
            return "nothing is received from the mission"
        if planning_locked(game):
            return "planning is not open yet"
        if game.live.has_held:
            return "the mission's events are still being applied"
        return None

    def _time_to_plan(self, game: Game) -> Optional[datetime]:
        """The mission's time, when a pass may run now; None otherwise. Notes the
        flights that have left the ATOs, and starts the times of a new mission."""
        flights = _flights(game)
        in_ato = {id(flight) for flight in flights}
        if any(id(flight) not in in_ato for flight in self._flights):
            self._want_passes()
        self._flights = flights

        if self._why_no_planning(game) is not None:
            return None
        now = LiveStateContext.clock().now()
        if now is not None and self._mission != game.live.current:
            self._mission = game.live.current
            self._commanded = None
            self._retries = {}
            self._removals = {}
            self._unsure = {}
            self._times = {
                Player.RED: _Times(now),
                Player.BLUE: _Times(now + BLUE_AFTER),
            }
        return now

    @Slot()
    def _want_passes(self) -> None:
        for times in self._times.values():
            times.wanted = True

    def _remove_lost(self, game: Game, now: datetime) -> None:
        """Has the commanders' flights removed that the newest snapshot shows stuck
        on the ground or astray."""
        snapshot = LiveStateContext.get()
        if (
            snapshot is None
            or snapshot is self._searched
            or (snapshot.boot, snapshot.session) != game.live.current
        ):
            return
        self._searched = snapshot
        self._watch.follow(game, snapshot)
        read = oldest_read(snapshot)
        for player in self._times:
            if not switched_on(game, player):
                continue
            for package in self._ato_model(player).ato.packages:
                if package.need is None or shown_in_dialog(package):
                    continue
                for flight in package.flights:
                    if self.redirector.is_busy(flight):
                        self._removals.pop(flight, None)
                        continue
                    if flight in self._unsure:
                        since, why_unsure = self._unsure[flight]
                        if read is None or read <= since:
                            continue
                        del self._unsure[flight]
                        self._removals[flight] = _Removal(why_unsure, now)
                    before = self._removals.get(flight)
                    why = _why_remove(game, flight, snapshot, self._watch, before, now)
                    if why is None:
                        # Off the ground or on its route after all, if it was found.
                        self._removals.pop(flight, None)
                    elif before is None or now >= before.retry_at:
                        told = before is not None and before.told
                        self._removals[flight] = _Removal(why, now + RETRY_AFTER, told)
                        self._remover.remove(flight, by_user=False)

    @Slot(object)
    def _on_removed(self, flight: Flight) -> None:
        need = flight.package.need
        removal = self._removals.pop(flight, None)
        if removal is None or need is None or self._remover.by_user(flight):
            return
        log.info(
            f"Commander: {flight.blue.name.lower()}: removed "
            f"{describe_package(flight.package, need)}: {flight}: {removal.why}"
        )
        self._tell(flight, need, f"removed from the mission: {removal.why}")

    @Slot(object, str)
    def _on_refused(self, flight: Flight, _why: str) -> None:
        """Tells the general once; the removal is tried again."""
        need = flight.package.need
        removal = self._removals.get(flight)
        if removal is None or need is None or self._remover.by_user(flight):
            return
        if not removal.told:
            removal.told = True
            self._tell(
                flight, need, f"{removal.why}, and cannot be removed from the mission"
            )

    @Slot(object, str)
    def _on_redirected(self, flight: Flight, why_not: str) -> None:
        need = flight.package.need
        now = LiveStateContext.clock().now()
        if self._game is None or need is None or now is None:
            return
        if why_not:
            self._tell(flight, need, f"was not redirected: {why_not}")
        # What it left and what it is for now.
        update_statuses(self._game, flight.blue, now)
        self.passed.emit(flight.blue)

    @Slot(object, str)
    def _on_unsure(self, flight: Flight, why: str) -> None:
        now = LiveStateContext.clock().now()
        if now is not None:
            self._unsure[flight] = now, why

    def _tell(self, flight: Flight, need: NeedKey, what: str) -> None:
        """The flight's general is told what came of it."""
        now = LiveStateContext.clock().now()
        if self._game is None or now is None:
            return
        label = package_label(self._game, flight.blue, flight.package)
        self.general.note(
            flight.blue,
            now,
            f"{label} {describe_package(flight.package, need)}: {flight} {what}",
        )

    def _see_to_launches(self, game: Game, player: Player, now: datetime) -> None:
        """One step after the other; whatever goes wrong in one is logged."""
        for step in (self._release, self._end_long_standby, self._see_to_failed):
            try:
                step(game, player, now)
            except Exception:
                log.exception(
                    f"Commander: the launches of {player.name.lower()} failed"
                )

    def _release(self, game: Game, player: Player, now: datetime) -> None:
        """The packages on standby that fit under the limit go."""
        ato_model = self._ato_model(player)
        packages = ato_model.ato.packages
        tots = [(p, p.time_over_target) for p in packages]
        in_dialog = [
            p for p in packages if p.standby_since is not None and shown_in_dialog(p)
        ]
        retrying = [
            f
            for p in packages
            for f in p.flights
            if p.need is not None
            and self._launcher.may_retry(f)
            and self._retries.get(f, now) is not None
        ]
        if release(
            game,
            player,
            now,
            self._launcher.busy_flights(),
            left_alone=in_dialog,
            retrying=retrying,
        ):
            show_moved(ato_model, tots)

    def _end_long_standby(self, game: Game, player: Player, now: datetime) -> None:
        if not switched_on(game, player):
            return
        for package in expired(game, player, now):
            why = "no room under the limit"
            self._cancel(game, player, package, package.flights, why, now)

    def _see_to_failed(self, game: Game, player: Player, now: datetime) -> None:
        """Tries the commander's failed launches again, and cancels what cannot
        launch."""
        in_ato = set(self._flights)
        self._retries = {f: at for f, at in self._retries.items() if f in in_ato}
        for package in list(self._ato_model(player).ato.packages):
            if package.need is None:
                continue
            for flight in list(package.flights):
                why = self._cannot_launch(game, flight, now)
                if why is not None and switched_on(game, player):
                    self._give_up(game, player, flight, why, now)
                    break  # its other flights at the next check

    def _cannot_launch(
        self, game: Game, flight: Flight, now: datetime
    ) -> Optional[str]:
        """Why the flight cannot launch, None while it may. A launch that failed
        for the first time is tried again when it is time, one a check: each is
        generated on the GUI thread."""
        if self._launcher.is_busy(flight):
            return None
        if status_of(game, flight, now) is FlightStatus.UNABLE_TO_TAKE_OFF:
            return f"the runway at {flight.departure.name} is destroyed"
        if not self._launcher.has_failed(flight):
            return None
        if not self._launcher.may_retry(flight):
            return "its launch was not confirmed"
        retry_at = self._retries.setdefault(flight, now + RETRY_AFTER)
        if retry_at is None:
            return "its launch failed twice"
        if (
            not self._retried
            and now >= retry_at
            and flight.package.standby_since is None
            # Later when the package was released from standby meanwhile.
            and now >= flight.flight_plan.startup_time()
            and self._launcher.try_again(flight, now)
        ):
            self._retries[flight] = None
            self._retried = True
        return None

    def _give_up(
        self, game: Game, player: Player, flight: Flight, why: str, now: datetime
    ) -> None:
        """Cancels the flight that cannot launch: alone when the package's main
        flight is launched, otherwise with all that is not launched. While the
        main flight is on its way that is not known yet."""
        package = flight.package
        main = package.primary_flight
        assert main is not None
        if self._launcher.is_busy(main):
            return
        cancelled = [flight]
        if not main.launched:
            cancelled = [
                f for f in package.flights if not flight_locked(f, self._launcher)
            ]
        self._cancel(game, player, package, cancelled, f"{flight}: {why}", now)

    def _cancel(
        self,
        game: Game,
        player: Player,
        package: Package,
        flights: list[Flight],
        why: str,
        now: datetime,
    ) -> None:
        """Cancels these flights of a commander's package, and the package with
        its last one; its need waits. Nothing while a dialog shows it."""
        need = package.need
        assert need is not None
        ato_model = self._ato_model(player)
        port = ModelAto(ato_model)
        if not port.may_change(package):
            return
        side = game.war.side(player)
        what = describe_package(package, need)
        part = ""
        if len(flights) == len(package.flights):
            port.cancel(package)
            if side.packages.get(need) is package:
                del side.packages[need]
        else:
            part = f"{len(flights)} of the {len(package.flights)} flights of "
            package_model: PackageModel = ato_model.package_models.acquire(package)
            for flight in flights:
                package_model.cancel_or_abort_flight(flight)
        side.cooldowns[need] = now + COOLDOWN
        log.info(f"Commander: {player.name.lower()}: cancelled {part}{what}: {why}")
        label = package_label(game, player, package)
        self.general.note(player, now, f"cancelled {part}{label} {what}: {why}")

    def _ato_model(self, player: Player) -> AtoModel:
        assert self._game_model is not None
        return self._game_model.ato_model_for(player)

    def _pass(self, game: Game, player: Player, now: datetime, why: str) -> None:
        """The side's pass, for the reason `why`; whatever goes wrong is logged."""
        self._times[player].passing(now)
        ato_model = self._ato_model(player)
        tots = [(p, p.time_over_target) for p in ato_model.ato.packages]
        started = time.perf_counter()
        try:
            run_pass(
                game,
                player,
                now,
                ModelAto(ato_model),
                self._launcher.busy_flights(),
                why,
                staff=self.general.in_command(player),
            )
            show_moved(ato_model, tots)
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


def _why_remove(
    game: Game,
    flight: Flight,
    snapshot: LiveSnapshot,
    watch: GroundWatch,
    before: Optional[_Removal],
    now: datetime,
) -> Optional[str]:
    """Why the commander's flight is to be removed from the mission, None when it is
    not. `before` is what was found earlier."""
    found = before is not None
    if stuck(game, flight, snapshot, watch, before=found):
        why = "stuck on the ground"
        if flight.launched_at is not None:
            minutes = (now - flight.launched_at).total_seconds() / 60
            why += f" {minutes:.0f} min after its spawn"
    elif astray(game, flight, snapshot, before=found):
        why = f"more than {ASTRAY.kilometers:.0f} km off its route"
    else:
        return None
    return why if before is None else before.why


@contextlib.contextmanager
def _logged(step: str) -> Iterator[None]:
    """Whatever goes wrong in the step is logged, no more."""
    try:
        yield
    except Exception:
        log.exception(f"Commander: {step} failed")


@contextlib.contextmanager
def _look_timed() -> Iterator[None]:
    """The staff's look tells in the log how long it took when that was long."""
    started = time.perf_counter()
    try:
        yield
    finally:
        ms = (time.perf_counter() - started) * 1000
        if ms > SLOW_LOOK_MS:
            log.info(f"Army: the staff's look took {ms / 1000:.2f} s")


def switched_on(game: Game, player: Player) -> bool:
    """Whether the side's commander is switched on."""
    return mode_of(game, player) is not CommanderMode.OFF


def _flights(game: Game) -> list[Flight]:
    return [
        flight
        for ato in (game.blue.ato, game.red.ato)
        for package in ato.packages
        for flight in package.flights
    ]
