"""Sends the repairs of a dynamic campaign to the running mission.

`send` takes what `game.warcommander.repairs.repair` orders. One request is sent at a
time (`POST /v1/repair`), each on a worker thread that touches nothing of the game; the
others wait for its answer. Each is made on the GUI thread just before it is sent, so
it has the losses of the meantime. An order for what is on its way already is left out,
and one for what waits takes the place of the older one. What waits is dropped when the
mission it was ordered for is not followed any more. Nothing is lost by either: the rule
orders again whatever stays dead.

What was repaired the event log tells, not the answer. A refusal, or a group that is not
in the mission, is logged once for each unit and reason.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal, Slot

from game import Game
from game.companionlink.commands import CompanionCommands, RepairRequest
from game.companionlink.repairing import NotInMission, request_for
from game.companionlink.snapshot import LiveSnapshot
from game.warcommander.repairs import Order, describe
from qt_ui import liberation_install
from qt_ui.flightlauncher import FlightLauncher

log = logging.getLogger(__name__)

#: How long a repair waits for its answer, in seconds; the companion answers within
#: 10 s.
REPAIR_TIMEOUT_S = 15.0


class Repairer(QObject):
    # From a worker thread: the Order, and why it was not carried out or None.
    _answered = Signal(object, object)

    def __init__(
        self, launcher: FlightLauncher, parent: Optional[QObject] = None
    ) -> None:
        super().__init__(parent)
        self._launcher = launcher
        self._game: Optional[Game] = None
        # The newest snapshot of the mission the orders below are for.
        self._snapshot: Optional[LiveSnapshot] = None
        # Those not sent yet, one for each building or group.
        self._waiting: dict[tuple[bool, str], Order] = {}
        # A request is not answered yet, and the units it brings back, by name.
        self._busy = False
        self._on_the_way: set[str] = set()
        # The refusals logged: the unit's name and why.
        self._told: set[tuple[str, str]] = set()
        # Queued: it is emitted on a worker thread. (PySide6 6.4's stub types
        # the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._answered.connect(self._on_answered, queued)  # type: ignore[arg-type]

    @property
    def busy(self) -> bool:
        """Whether a repair is on its way or waits."""
        return self._busy or bool(self._waiting)

    def send(self, game: Game, orders: Sequence[Order], snapshot: LiveSnapshot) -> None:
        """Sends the orders to the snapshot's mission, one after the other. Without
        any, those that wait are made from this snapshot."""
        if game is not self._game or _mission(snapshot) != _mission(self._snapshot):
            self.stop()
        self._game = game
        self._snapshot = snapshot
        for order in orders:
            if any(unit.unit_name in self._on_the_way for unit in order.units):
                log.info(f"Commander: {describe(order.units[0])} is on its way already")
                continue
            if order.group is None:
                key = (True, order.units[0].unit_name)
            else:
                key = (False, order.group.group_name)
            self._waiting[key] = order
        self._send_next()

    def stop(self) -> None:
        """Forgets the mission: what waits is not sent."""
        if self._waiting:
            log.info(
                f"Commander: {len(self._waiting)} repairs not sent: their mission is "
                "not followed any more"
            )
        self._waiting.clear()
        self._on_the_way.clear()
        self._told.clear()
        self._game = None
        self._snapshot = None

    def _send_next(self) -> None:
        """Sends the first that waits, unless one is on its way."""
        while self._waiting and not self._busy:
            game, snapshot = self._game, self._snapshot
            assert game is not None and snapshot is not None
            if game.live.current != _mission(snapshot):
                self.stop()
                return
            order = self._waiting.pop(next(iter(self._waiting)))
            try:
                ids = self._launcher.ids_for(game, snapshot)
                request = request_for(game, order, snapshot, ids)
            except NotInMission as e:
                self._tell_refused(order, str(e))
                continue
            except Exception:
                log.exception(f"Commander: no request for {describe(order.units[0])}")
                continue
            if request is None:
                continue
            self._busy = True
            self._on_the_way = {unit.unit_name for unit in order.units}
            commands = CompanionCommands(
                liberation_install.companion_command_address(),
                liberation_install.companion_command_token(),
                timeout=REPAIR_TIMEOUT_S,
            )
            threading.Thread(
                target=self._ask,
                args=(commands, order, snapshot.boot, snapshot.session, request),
                name=f"repair {request.name}",
                daemon=True,
            ).start()

    def _ask(
        self,
        commands: CompanionCommands,
        order: Order,
        boot: str,
        session: int,
        request: RepairRequest,
    ) -> None:
        """On a worker thread."""
        error: Optional[str] = None
        try:
            commands.repair(boot, session, request)
        except Exception as e:
            error = str(e) or type(e).__name__
        self._answered.emit(order, error)

    @Slot(object, object)
    def _on_answered(self, order: Order, error: Optional[str]) -> None:
        self._busy = False
        self._on_the_way.clear()
        if error is not None:
            self._tell_refused(order, error)
        self._send_next()

    def _tell_refused(self, order: Order, why: str) -> None:
        """Logs it, unless it was logged for each of the units."""
        refusals = {(unit.unit_name, why) for unit in order.units}
        if refusals <= self._told:
            return
        self._told |= refusals
        side = order.units[0].ground_object.control_point.captured
        log.warning(
            f"Commander: {side.name.lower()}: {describe(order.units[0])} was not "
            f"repaired: {why}"
        )


def _mission(snapshot: Optional[LiveSnapshot]) -> Optional[tuple[str, int]]:
    return None if snapshot is None else (snapshot.boot, snapshot.session)
