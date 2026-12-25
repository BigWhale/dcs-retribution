"""Sends the army's orders to the running mission of a dynamic campaign.

`send` takes all that `game.companionlink.ordering.due` finds, once a minute. One
request is sent at a time (`POST /v1/order`), each on a worker thread that touches
nothing of the game; the others wait for its answer, and the next `send` replaces them.
So a group whose order changed meanwhile gets only the newest. From when its order is
sent until the mission confirms it, what the group has is not known, so it is not in
`Army.confirmed`: an order that was refused or not answered is due again, and so is the
one before it, should the staff go back to that.

A refusal is logged once for each group and reason.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal, Slot

from game import Game
from game.companionlink.commands import CompanionCommands
from game.companionlink.snapshot import LiveSnapshot
from game.warcommander.army import GroupOrder
from qt_ui import liberation_install

log = logging.getLogger(__name__)

#: How long an order waits for its answer, in seconds; the companion answers within
#: 10 s.
ORDER_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class _Errand:
    """An order to a DCS group of the game's mission (boot, session)."""

    game: Game
    mission: tuple[str, int]
    name: str
    order: GroupOrder


class Marshal(QObject):
    # From a worker thread: the _Errand, and why it was not carried out or None.
    _answered = Signal(object, object)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        # Those not sent yet, by DCS group, all for one mission.
        self._waiting: dict[str, _Errand] = {}
        # The one not answered yet.
        self._on_the_way: Optional[_Errand] = None
        # The refusals logged: the mission, the group's name and why.
        self._told: set[tuple[tuple[str, int], str, str]] = set()
        # Queued: it is emitted on a worker thread. (PySide6 6.4's stub types
        # the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._answered.connect(self._on_answered, queued)  # type: ignore[arg-type]

    @property
    def busy(self) -> bool:
        """Whether an order is on its way or waits."""
        return self._on_the_way is not None or bool(self._waiting)

    def send(
        self,
        game: Game,
        orders: Sequence[tuple[str, GroupOrder]],
        snapshot: LiveSnapshot,
    ) -> None:
        """Sends the orders to the snapshot's mission, one after the other, in place of
        all that wait."""
        mission = (snapshot.boot, snapshot.session)
        errands = {name: _Errand(game, mission, name, o) for name, o in orders}
        if (sent := self._on_the_way) is not None and errands.get(sent.name) == sent:
            del errands[sent.name]
        # Who waits already keeps its turn, or the last would never have one while the
        # first ones fail.
        turns = [name for name in self._waiting if name in errands]
        self._waiting = {name: errands[name] for name in [*turns, *errands]}
        self._send_next()

    def stop(self) -> None:
        """Forgets the mission: what waits is not sent."""
        self._waiting.clear()
        self._told.clear()

    def _send_next(self) -> None:
        """Sends the first that waits, unless one is on its way."""
        if self._on_the_way is not None or not self._waiting:
            return
        errand = self._waiting.pop(next(iter(self._waiting)))
        live = errand.game.live
        if not live.following_own_mission or live.current != errand.mission:
            self.stop()
            return
        self._on_the_way = errand
        errand.game.war.army.confirmed.pop(errand.name, None)
        commands = CompanionCommands(
            liberation_install.companion_command_address(),
            liberation_install.companion_command_token(),
            timeout=ORDER_TIMEOUT_S,
        )
        threading.Thread(
            target=self._ask,
            args=(commands, errand),
            name=f"order {errand.name}",
            daemon=True,
        ).start()

    def _ask(self, commands: CompanionCommands, errand: _Errand) -> None:
        """On a worker thread."""
        error: Optional[str] = None
        try:
            commands.order(*errand.mission, errand.name, errand.order)
        except Exception as e:
            error = str(e) or type(e).__name__
        self._answered.emit(errand, error)

    @Slot(object, object)
    def _on_answered(self, errand: _Errand, error: Optional[str]) -> None:
        self._on_the_way = None
        army = errand.game.war.army
        if error is not None:
            self._tell_refused(errand, error)
        elif army.confirmed_in == errand.mission:
            army.confirmed[errand.name] = errand.order
        self._send_next()

    def _tell_refused(self, errand: _Errand, why: str) -> None:
        """Logs it, unless it was logged before."""
        refusal = (errand.mission, errand.name, why)
        if refusal in self._told:
            return
        self._told.add(refusal)
        log.warning(f"Army: {errand.name} did not get its order: {why}")
