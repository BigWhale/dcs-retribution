"""Puts the supply convoys of a dynamic campaign into the running mission.

`send` asks for each group of the army that is not in the mission yet
(`BattleGroup.in_mission`), once a minute. One is asked for at a time
(`POST /v1/spawn`), on a worker thread that touches nothing of the game and follows the
spawn to its end; the others wait for that. Each request is made on the GUI thread just
before it is sent, so it has the losses and captures of the meantime.

That a convoy is in the mission the snapshots tell, not the answer: a spawn that was not
answered may have worked. One that no snapshot shows is asked for again after
`AGAIN_AFTER`, however the last try ended. That never makes a second one: the companion
and the hook refuse the name of a group that is there. A refusal is logged once for each
convoy and reason.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal, Slot

from game import Game
from game.companionlink.commands import CompanionCommands, SpawnRequest
from game.companionlink.convoyspawn import request_for
from game.companionlink.snapshot import LiveSnapshot
from game.warcommander.army import BattleGroup
from game.warcommander.convoys import book_units
from qt_ui import liberation_install
from qt_ui.flightlauncher import FlightLauncher, record_spawn

log = logging.getLogger(__name__)

#: How long a request waits for its answer, in seconds.
SPAWN_TIMEOUT_S = 15.0
#: How long an accepted spawn is followed, in seconds.
FOLLOWED_FOR_S = 30.0
#: Mission time from one try to the next.
AGAIN_AFTER = timedelta(minutes=2)


@dataclass(frozen=True, eq=False)
class _Errand:
    """A spawn into the game's mission (boot, session)."""

    game: Game
    mission: tuple[str, int]
    name: str


class Dispatcher(QObject):
    # From a worker thread: the _Errand, and the spawn's id.
    _accepted = Signal(object, str)
    # From a worker thread: the _Errand, and why it was not carried out or None.
    _answered = Signal(object, object)

    def __init__(
        self, launcher: FlightLauncher, parent: Optional[QObject] = None
    ) -> None:
        super().__init__(parent)
        self._launcher = launcher
        # What the last `send` was given.
        self._game: Optional[Game] = None
        self._snapshot: Optional[LiveSnapshot] = None
        self._now = datetime.min
        # Those not asked for yet at this look.
        self._waiting: list[BattleGroup] = []
        # The one not answered yet.
        self._on_the_way: Optional[_Errand] = None
        # When each convoy was last asked for in that mission, by name.
        self._asked: dict[str, datetime] = {}
        # The refusals logged: the convoy's name and why.
        self._told: set[tuple[str, str]] = set()
        # Queued: they are emitted on a worker thread. (PySide6 6.4's stub types
        # the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._accepted.connect(self._on_accepted, queued)  # type: ignore[arg-type]
        self._answered.connect(self._on_answered, queued)  # type: ignore[arg-type]

    @property
    def busy(self) -> bool:
        """Whether a convoy is being spawned or waits."""
        return self._on_the_way is not None or bool(self._waiting)

    def send(self, game: Game, snapshot: LiveSnapshot, now: datetime) -> None:
        """Asks for the convoys that are due in the snapshot's mission, one after the
        other."""
        if game is not self._game or _mission(snapshot) != _mission(self._snapshot):
            self.stop()
        self._game, self._snapshot, self._now = game, snapshot, now
        asking = self._on_the_way
        if asking is not None and (
            asking.game is not game or asking.mission != _mission(snapshot)
        ):
            asking = None
        self._waiting = [
            group
            for group in game.war.army.groups
            if not group.in_mission
            and (asking is None or group.name != asking.name)
            and now - self._asked.get(group.name, datetime.min) >= AGAIN_AFTER
        ]
        self._send_next()

    def stop(self) -> None:
        """Forgets the mission: what waits is not sent."""
        self._waiting.clear()
        self._asked.clear()
        self._told.clear()
        self._game = None
        self._snapshot = None

    def _send_next(self) -> None:
        """Asks for the first that waits, unless one is on its way."""
        while self._waiting and self._on_the_way is None:
            game, snapshot = self._game, self._snapshot
            assert game is not None and snapshot is not None
            mission = (snapshot.boot, snapshot.session)
            if not game.live.following_own_mission or game.live.current != mission:
                self._waiting.clear()
                return
            group = self._waiting.pop(0)
            if group.in_mission or group not in game.war.army.groups:
                continue  # it was lost, or its base was, while it waited
            self._asked[group.name] = self._now
            try:
                ids = self._launcher.ids_for(game, snapshot)
                request = request_for(game, group, snapshot, ids)
            except Exception as e:
                if self._is_news(group.name, repr(e)):
                    log.exception(f"Army: no request for {group.name}")
                continue
            # The name map may be of a mission written after the convoy was made.
            book_units(game, group)
            self._on_the_way = _Errand(game, mission, group.name)
            commands = CompanionCommands(
                liberation_install.companion_command_address(),
                liberation_install.companion_command_token(),
                timeout=SPAWN_TIMEOUT_S,
            )
            threading.Thread(
                target=self._ask,
                args=(commands, self._on_the_way, request),
                name=f"spawn {group.name}",
                daemon=True,
            ).start()

    def _ask(
        self, commands: CompanionCommands, errand: _Errand, request: SpawnRequest
    ) -> None:
        """On a worker thread."""
        error: Optional[str] = None
        spawn_id = ""
        try:
            spawn_id = commands.spawn(request, quiet=True)
            self._accepted.emit(errand, spawn_id)
            commands.wait_spawned(spawn_id, limit=FOLLOWED_FOR_S)
        except Exception as e:
            error = str(e) or type(e).__name__
            if spawn_id:
                # Each try has another id, but the reason is the same.
                error = error.replace(f"spawn {spawn_id} ", "the spawn ")
        self._answered.emit(errand, error)

    @Slot(object, str)
    def _on_accepted(self, errand: _Errand, spawn_id: str) -> None:
        record_spawn(errand.game, spawn_id)

    @Slot(object, object)
    def _on_answered(self, errand: _Errand, error: Optional[str]) -> None:
        self._on_the_way = None
        if (
            error is not None
            and errand.game is self._game
            and errand.mission == _mission(self._snapshot)
            and self._is_news(errand.name, error)
        ):
            log.warning(f"Army: {errand.name} is not in the mission yet: {error}")
        self._send_next()

    def _is_news(self, name: str, why: str) -> bool:
        """Whether that was not logged of the convoy before; it is from now on."""
        if (name, why) in self._told:
            return False
        self._told.add((name, why))
        return True


def _mission(snapshot: Optional[LiveSnapshot]) -> Optional[tuple[str, int]]:
    return None if snapshot is None else (snapshot.boot, snapshot.session)
