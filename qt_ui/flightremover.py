"""Removes a dynamic campaign's launched flights from the running mission.

`remove` asks the companion to despawn the flight's group by its live name, on
a worker thread, one despawn at a time. When the group is removed, or is gone
already (`404`), the flight leaves the ATO (`LiveLosses.delete_removed`): its
aircraft and pilots are free at once, no loss and no turnaround. Whatever else
the companion answers (`409` for a group with a player in it) or no answer
leaves the flight as it is, and is logged and handed over (`refused`).
`remove_all` removes many for the user: what was refused of them is handed over
together (`many_refused`), once the last has been answered.

Only a flight of the campaign's own mission, followed now, is asked for: group
names mean nothing in another. The answer counts for that mission too: once it
is followed no more (Continue), the flight may fly under another name. An answer
that comes after its game was closed is dropped.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional, TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal, Slot

from game.ato.flight import Flight
from game.companionlink.commands import CompanionCommands
from game.companionlink.flightstatus import launched_as
from qt_ui import liberation_install
from qt_ui.flightlauncher import being_redirected

if TYPE_CHECKING:
    # Not at run time: it imports the dialogs, whose flight list imports this.
    from qt_ui.livelosses import LiveLosses

log = logging.getLogger(__name__)


class FlightRemover(QObject):
    #: A Flight that is not in the running mission any more, on the GUI thread.
    #: It has left the ATO, or does when the dialog that shows it closes.
    removed = Signal(object)
    #: A Flight that was not removed and why, on the GUI thread.
    #: Not for one of `remove_all`.
    refused = Signal(object, str)
    #: The flights of `remove_all` have all been answered, and why some were not
    #: removed (a `list[str]`, never empty), on the GUI thread.
    many_refused = Signal(object)

    # From a worker thread: (flight, its group's name, the mission (boot,
    # session) it was asked for in, error or None).
    _despawn_done = Signal(object, str, object, object)

    def __init__(self, losses: LiveLosses, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._losses = losses
        self._in_progress: set[Flight] = set()
        # The flights whose last removal the user asked for.
        self._by_user: set[Flight] = set()
        # Those of `remove_all` not answered yet, and the refusals so far.
        self._many: set[Flight] = set()
        self._many_refusals: list[str] = []
        # Held by the worker that despawns.
        self._turn = threading.Lock()
        # Queued: it is emitted on a worker thread. (PySide6 6.4's stub types
        # the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._despawn_done.connect(self._on_despawn_done, queued)  # type: ignore[arg-type]

    @property
    def removing(self) -> bool:
        """Whether any flight is being removed."""
        return bool(self._in_progress)

    def may_remove(self, flight: Flight) -> bool:
        """Whether the flight is in the ATO and launched into the mission followed
        now, and neither being removed nor redirected nor making way for a landed
        plane."""
        game = flight.coalition.game
        return (
            game.dynamic_campaign
            and flight.launched
            and flight.live_group_name is not None
            and flight not in self._in_progress
            and not being_redirected(flight)
            and game.live.following_own_mission
            and any(f is flight for f in flight.package.flights)
        )

    def by_user(self, flight: Flight) -> bool:
        """Whether the user asked for the flight's last removal."""
        return flight in self._by_user

    def remove(self, flight: Flight, by_user: bool = True) -> None:
        """Removes the flight from the running mission; it ends in `removed` or
        `refused`. Nothing for one that may not be removed now. `by_user` is False
        when a commander asks: a refusal is only logged then, as the commander's."""
        if not self.may_remove(flight):
            log.info(f"Removal: {flight} cannot be removed now")
            return
        self._in_progress.add(flight)
        if by_user:
            self._by_user.add(flight)
        else:
            self._by_user.discard(flight)
        name = flight.live_group_name
        threading.Thread(
            target=self._send,
            args=(
                flight,
                name,
                flight.coalition.game.live.current,
                liberation_install.companion_command_address(),
                liberation_install.companion_command_token(),
            ),
            name=f"remove {name}",
            daemon=True,
        ).start()

    def remove_all(self, flights: list[Flight]) -> None:
        """Removes those of the flights that may be removed now, for the user."""
        # (All of them before the first answer, which comes by the event loop.)
        for flight in flights:
            if self.may_remove(flight):
                self._many.add(flight)
                self.remove(flight)

    def _send(
        self,
        flight: Flight,
        name: str,
        mission: tuple[str, int],
        address: str,
        token: str,
    ) -> None:
        """On a worker thread: despawns the group."""
        error: Optional[str] = None
        try:
            with self._turn:
                CompanionCommands(address, token).despawn(name)
        except Exception as e:
            error = str(e) or type(e).__name__
        self._despawn_done.emit(flight, name, mission, error)

    @Slot(object, str, object, object)
    def _on_despawn_done(
        self,
        flight: Flight,
        name: str,
        mission: tuple[str, int],
        error: Optional[str],
    ) -> None:
        self._in_progress.discard(flight)
        refusal = self._answered(flight, name, mission, error)
        if flight not in self._many:
            if refusal is not None:
                self.refused.emit(flight, refusal)
            return
        self._many.discard(flight)
        if refusal is not None:
            self._many_refusals.append(refusal)
        if not self._many and self._many_refusals:
            refusals, self._many_refusals = self._many_refusals, []
            self.many_refused.emit(refusals)

    def _answered(
        self,
        flight: Flight,
        name: str,
        mission: tuple[str, int],
        error: Optional[str],
    ) -> Optional[str]:
        """Has the flight leave the ATO; why not, when it is still in the
        mission."""
        game = flight.coalition.game
        if not self._losses.on_screen(game):
            log.info(f"Removal: {flight} answered after its game was closed; ignored")
            return None
        if error is None and not launched_as(flight, name, mission):
            error = "the mission it was in is not followed any more"
        if error is not None:
            message = f"{flight} was not removed from the mission: {error}"
            by = "Removal"
            if not self.by_user(flight):
                by = f"Commander: {flight.blue.name.lower()}"
            log.warning(f"{by}: {message}")
            return message
        if self.by_user(flight):
            log.info(f"Removal: {flight} ({name!r}) is not in the mission any more")
        self._losses.delete_removed(flight, name, mission)
        self.removed.emit(flight)
        return None
