"""Applies a dynamic campaign's live losses on the GUI thread.

The link's controller hands over the companion's event log a page at a time
(`events_received`). The game's live record holds the entries until their
mission is decided and releases only the campaign's own (`game.live.ready`).
They are applied at most `CHUNK` at a time, each chunk a batch of its own
(`apply_entries`, then `settle`), and the rest on the next turn of the Qt
event loop, so a catch-up of thousands of entries never stalls the window.
A new verdict may release held entries, so it drains too, as does the
crashed-mission check deciding (`entries_released`). The batch that
gives the game its first cursor saves the game (autosave), so a reload does
not start the cursor afresh past the mission's entries; not when this load
has followed no mission of the campaign (`game.live.followed_since_load`, as
the quit autosave): a save opened while nothing of it runs, or held, does not
overwrite the autosave.

A finished flight (every unit dead or landed) and a stranded one (not
launched, its departure captured) leave the ATO through its Qt models, so
the lists follow. A flight whose package is open in the package dialog, or
which is open in the edit-flight dialog, is removed when that dialog closes;
until then it stays where it is. The map gets the batch's events once per
batch.

An overdue flight (not launched, its start more than `OVERDUE_S` ago) leaves
the ATO the same way when the launcher, or the link's controller at a pick-up
(it is handed this object as its `losses`), hands it over (`delete_overdue`), its
aircraft and pilots free again in its squadron; one log line per call that
deletes. One open in a dialog is deleted when the dialog closes, unless it is
launched, on its way or failed meanwhile, or no longer overdue (its start
moved, or the campaign's mission is not followed any more).

A flight removed from the running mission (`qt_ui.flightremover`) leaves the same
way (`delete_removed`): no loss, its aircraft and pilots free at once. It is marked
(`Flight.taken_away`), so that no general is told it was lost. The landed
aircraft of a finished flight are in turnaround from its end on
(`begin_turnaround`), counted once it has left the ATO.

The flights of an open New Package dialog hold aircraft and pilots but are in no
ATO: whatever counts a squadron again here counts them too. Those of a dialog that
is gone, however it was closed, are not counted, so they are free at the next count.

`war_changed` tells the commanders (`qt_ui.warcommander`) that there may be
something new to plan. A finished flight with an aircraft that landed, and was
not lost afterwards, marks its package (`came_home`).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Literal, Optional

import shiboken6
from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtWidgets import QDialog

from game import Game, persistency
from game.ato.flight import Flight
from game.ato.package import Package
from game.companionlink.eventlog import EventBatch
from game.companionlink.flightstatus import launched_as
from game.companionlink.launching import overdue_flights
from game.companionlink.livelosses import (
    LiveBatch,
    apply_entries,
    begin_turnaround,
    settle,
)
from game.companionlink.livestate import LiveStateContext
from game.server import EventStream
from game.sim import GameUpdateEvents
from qt_ui.companionlinkcontroller import CompanionLinkController
from qt_ui.dialogs import Dialog
from qt_ui.flightlauncher import FlightLauncher, flight_locked
from qt_ui.models import GameModel, PackageModel
from qt_ui.useredits import not_the_users

log = logging.getLogger(__name__)

#: At most this many entries are applied at a time.
CHUNK = 500
#: A batch slower than this many milliseconds is also logged as a warning.
SLOW_MS = 250

#: Why a flight leaves the ATO: every unit dead or landed, its departure
#: captured before it launched, its start long passed, or its group removed
#: from the running mission.
Reason = Literal["finished", "stranded", "overdue", "removed"]


class LiveLosses(QObject):
    #: A batch finished a flight, captured a base or changed the threats, or
    #: flights left the ATO outside a batch; after the game has settled.
    war_changed = Signal()
    #: A Flight removed from the running mission has left the ATO.
    removed_flight_left = Signal(object)

    def __init__(
        self, link: CompanionLinkController, parent: Optional[QObject] = None
    ) -> None:
        super().__init__(parent)
        self._game_model: Optional[GameModel] = None
        self._game: Optional[Game] = None
        # Flights waiting for their package or edit-flight dialog to close, by
        # dialog: the flight, why it leaves, and when it finished.
        self._deferred: dict[
            QDialog, list[tuple[Flight, Reason, Optional[datetime]]]
        ] = {}
        # Those of them removed from the mission: the group's name and the
        # mission (boot, session).
        self._removed_from: dict[Flight, tuple[str, tuple[str, int]]] = {}
        link.events_received.connect(self._on_events)
        link.verdict_changed.connect(self._on_verdict)
        link.entries_released.connect(self._drain)
        link.losses = self

    def set_game(self, game_model: GameModel) -> None:
        """Follows the game on screen. Another game forgets the flights
        waiting for a dialog."""
        self._game_model = game_model
        if game_model.game is not self._game:
            self._game = game_model.game
            self._deferred.clear()
            self._removed_from.clear()

    def _dynamic_game(self) -> Optional[Game]:
        game = self._game
        if game is None or not game.dynamic_campaign:
            return None
        return game

    @Slot(object)
    def delete_overdue(self, flights: list[Flight]) -> int:
        """The overdue flights leave the ATO, their aircraft and pilots free
        again; one open in a dialog when that dialog closes. How many left
        now."""
        game = self._dynamic_game()
        if game is None:
            return 0
        events = GameUpdateEvents()
        deleted = [f for f in flights if self._remove(f, "overdue", events)]
        if not deleted:
            return 0
        self._settle(game, deleted, events)
        self._log_overdue(deleted)
        return len(deleted)

    def on_screen(self, game: Game) -> bool:
        """Whether it is the game on screen."""
        return game is self._game

    def delete_removed(
        self, flight: Flight, name: str, mission: tuple[str, int]
    ) -> None:
        """The flight, removed from the mission as the group `name`, leaves the
        ATO, its aircraft and pilots free again; one open in a dialog when that
        dialog closes, if it is still that group's then. Nothing for one that has
        left it."""
        game = self._dynamic_game()
        if game is None:
            return
        if not any(f is flight for f in flight.package.flights):
            return
        events = GameUpdateEvents()
        if self._remove(flight, "removed", events):
            self._settle(game, [flight], events)
            self.removed_flight_left.emit(flight)
        else:
            self._removed_from[flight] = name, mission

    @Slot(object)
    def _on_events(self, batch: EventBatch) -> None:
        game = self._dynamic_game()
        if game is None:
            return
        had_cursor = game.live.cursor is not None
        game.live.receive(batch)
        self._drain()
        if not had_cursor and game.live.cursor is not None:
            if game.live.followed_since_load:
                persistency.autosave(game)
            else:
                log.info(
                    "Autosave: skipped at the first cursor, this load followed "
                    "no mission of the campaign"
                )

    @Slot(object)
    def _on_verdict(self, _verdict: object) -> None:
        self._drain()

    @Slot()
    def _drain(self) -> None:
        """Applies the next chunk of ready entries; another follows on the next
        turn of the event loop while entries are still held."""
        game = self._dynamic_game()
        if game is None:
            return
        entries = game.live.ready(CHUNK)
        if not entries:
            return
        first, last = entries[0].seq, entries[-1].seq
        started = time.perf_counter()
        batch: Optional[LiveBatch] = None
        try:
            batch = apply_entries(game, entries)
            self._remove_flights(game, batch)
        except Exception:
            # One bad entry must not wedge the campaign: the chunk is skipped,
            # visibly, and the cursor moves on.
            log.exception(
                "Live losses: applying entries %d..%d failed; skipped", first, last
            )
            failed = True
        else:
            failed = False
        try:
            if batch is not None:
                settle(game, batch, _not_saved())
                EventStream.put_nowait(batch.events)
        finally:
            game.live.applied(last)
            # Whatever is left (a full chunk, or entries behind one to drop)
            # waits for the next turn of the event loop.
            if game.live.has_held:
                QTimer.singleShot(0, self._drain)
        if batch is not None and (
            batch.finished or batch.captured or batch.threat_changed
        ):
            self.war_changed.emit()
        if failed or batch is None:
            return
        ms = (time.perf_counter() - started) * 1000
        line = (
            f"Live losses: {batch.entries} entries, {len(batch.dead)} dead, "
            f"{len(batch.captured)} captured, {len(batch.finished)} flights "
            f"finished, {ms:.0f} ms"
        )
        log.info(line)
        if ms > SLOW_MS:
            log.warning(line)

    def _remove_flights(self, game: Game, batch: LiveBatch) -> None:
        """The batch's finished and stranded flights leave the ATO."""
        for flight in batch.finished:
            units = game.live.name_map.flight_units(flight)
            if any(u in game.live.landed and u not in game.live.dead for u in units):
                flight.package.came_home = True
            self._remove(
                flight, "finished", batch.events, batch.finished_at.get(flight)
            )
        for flight in batch.stranded:
            game.message(
                f"{flight} not launched",
                f"{flight.departure.name} was captured; the flight is removed from "
                "its package.",
            )
            self._remove(flight, "stranded", batch.events)

    def _remove(
        self,
        flight: Flight,
        reason: Reason,
        events: GameUpdateEvents,
        finished_at: Optional[datetime] = None,
    ) -> bool:
        """Removes the flight through the ATO's models, or when the package
        dialog showing its package, or the edit-flight dialog showing it,
        closes. Whether it was removed now."""
        dialog = _dialog_showing(flight)
        if dialog is not None:
            if dialog not in self._deferred:
                self._deferred[dialog] = []
                # (PySide6 6.4's stub lacks the signal.)
                dialog.finished.connect(  # type: ignore[attr-defined]
                    lambda _result, d=dialog: self._remove_deferred(d)
                )
            waiting = self._deferred[dialog]
            if reason == "removed":
                # Also one that has landed: a removed flight has no turnaround.
                waiting[:] = [w for w in waiting if w[0] is not flight]
            if not any(f is flight for f, _, _ in waiting):
                waiting.append((flight, reason, finished_at))
            return False
        self._delete(flight, reason, events, finished_at)
        return True

    def _remove_deferred(self, dialog: QDialog) -> None:
        """The dialog closed: its flights waiting leave the ATO; a stranded
        one launched meanwhile flies on, and an overdue one launched or on its
        way or failed meanwhile, or no longer overdue, stays; so does a removed
        one whose mission is not followed any more: it may fly again."""
        deferred = self._deferred.pop(dialog, [])
        game = self._dynamic_game()
        if game is None:
            return
        events = GameUpdateEvents()
        removed = []
        overdue = []
        for flight, reason, finished_at in deferred:
            if reason == "stranded" and flight.launched:
                continue
            if reason == "overdue" and not _still_overdue(game, flight):
                continue
            if reason == "removed":
                # None when it was waiting for two dialogs, and the first closed.
                group = self._removed_from.pop(flight, None)
                if group is None or not launched_as(flight, *group):
                    continue
            if any(f is flight for f in flight.package.flights):
                self._delete(flight, reason, events, finished_at)
                removed.append(flight)
                if reason == "overdue":
                    overdue.append(flight)
        if not removed:
            return
        self._settle(game, removed, events)
        self._log_overdue(overdue)
        for flight, reason, _ in deferred:
            if reason == "removed" and flight in removed:
                self.removed_flight_left.emit(flight)

    def _settle(
        self, game: Game, removed: list[Flight], events: GameUpdateEvents
    ) -> None:
        """After flights left the ATO outside a batch: their squadrons free
        what the ATO does not hold, and the map is told."""
        settle(
            game,
            LiveBatch(
                entries=0,
                dead=[],
                captured=[],
                finished=[],
                stranded=[],
                squadrons={f.squadron for f in removed},
                threat_changed=False,
                events=events,
            ),
            _not_saved(),
        )
        EventStream.put_nowait(events)
        self.war_changed.emit()

    def _log_overdue(self, deleted: list[Flight]) -> None:
        if not deleted:
            return
        names = ", ".join(str(f) for f in deleted)
        log.info(f"Overdue: deleted {len(deleted)} flights: {names}")

    @not_the_users()
    def _delete(
        self,
        flight: Flight,
        reason: Reason,
        events: GameUpdateEvents,
        finished_at: Optional[datetime],
    ) -> None:
        """Removes the flight from its package, and the package from its ATO
        when it is left empty, through the Qt models. The landed aircraft of one
        that finished are in turnaround."""
        game_model = self._game_model
        assert game_model is not None
        if finished_at is not None:
            begin_turnaround(flight.coalition.game, flight, finished_at)
        flight.taken_away = reason == "removed"
        package = flight.package
        ato_model = game_model.ato_model_for(flight.blue)
        package_model: PackageModel = ato_model.package_models.acquire(package)
        package_model.delete_flight(flight)
        events.delete_flight(flight)
        if not package.flights and package in ato_model.ato.packages:
            ato_model.cancel_or_abort_package(package)


def _still_overdue(game: Game, flight: Flight) -> bool:
    """Whether the flight is overdue at the mission clock's time, the
    campaign's own mission followed: neither launched, on its way nor failed
    (the window's launcher)."""
    if not game.live.following_own_mission or flight_locked(flight):
        return False
    launcher = FlightLauncher.current()
    if launcher is not None and launcher.has_failed(flight):
        return False
    now = LiveStateContext.clock().now()
    return any(f is flight for f in overdue_flights(game, now, set(), set()))


def _not_saved() -> list[Flight]:
    """The flights of the package the open New Package dialog makes. Its window may
    have taken it along unclosed."""
    dialog = Dialog.new_package_dialog
    if dialog is None or not shiboken6.isValid(dialog) or not dialog.isVisible():
        return []
    return list(dialog.package_model.package.flights)


def shown_in_dialog(package: Package) -> bool:
    """Whether the package dialog shows the package, or the edit-flight dialog
    one of its flights."""
    return _package_dialog(package) is not None or any(
        _dialog_showing(flight) is not None for flight in package.flights
    )


def _package_dialog(package: Package) -> Optional[QDialog]:
    """The open package dialog, when it shows the package."""
    dialog = Dialog.edit_package_dialog
    if (
        dialog is not None
        and dialog.isVisible()
        and dialog.package_model.package is package
    ):
        return dialog
    return None


def _dialog_showing(flight: Flight) -> Optional[QDialog]:
    """The open dialog that shows the flight: the package dialog of its
    package, or its edit-flight dialog; None when neither is open."""
    package_dialog = _package_dialog(flight.package)
    if package_dialog is not None:
        return package_dialog
    flight_dialog = Dialog.edit_flight_dialog
    if (
        flight_dialog is not None
        and flight_dialog.isVisible()
        and flight_dialog.flight is flight
    ):
        return flight_dialog
    return None
