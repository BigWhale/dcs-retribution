"""Gives CAPs in the air new orders, for a general.

DCS takes no new orders for a group through the companion, so the flight's group is
removed from the mission and spawned again where the newest snapshot saw it, on its new
route (`game.warcommander.redirect`). `to_incursion` and `to_cap` begin that, or say why
not:

1. the new plan and the whole spawn request are made, on the GUI thread; the flight is
   as before afterwards;
2. the group is removed (a worker thread). Unless the companion says that it was, the
   flight goes on as before. When it had fewer aircraft than the flight has, some were
   lost just before, and the event log, read every second, may not say so yet: that is
   waited for (`DEATHS_WITHIN_S`), or they would come back to life. In vain, nothing is
   spawned, and the flight leaves the ATO as in 3;
3. the flight gets its new orders and names, on the GUI thread, and its group is spawned
   and followed to `spawned` (a worker thread), as the launcher does. A spawn that is
   sure to have failed is tried once more after `RETRY_MS`, then the flight leaves the
   ATO, its aircraft and pilots free again (`LiveLosses.delete_removed`);
4. a snapshot read after the spawn has come: before that a save or Continue would not
   know where the flight is.

Until then the flight is being redirected (`is_busy`, `FlightLauncher.redirecting`):
nobody removes it or opens its package, the commander leaves it alone, and the autosave,
a save by hand and Continue wait (`busy`, `halfway`).

Two ends leave open whether the flight has a group: a removal that failed (it may be
only the answer that did, or the group was gone already), and a spawn that was sent and
not confirmed, which is not sent again as it may still appear. The flight stays in the
ATO then and is handed over (`unsure`): the commander removes it if the next snapshot
does not show it.

Nothing is spawned into another mission: the companion is asked which one it sees right
before a spawn is sent. When the mission is followed no more, or its game was closed, the
redirect ends where it is; the flight is what Continue makes of it.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from typing import Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from game import Game
from game.ato.flight import Flight
from game.companionlink.commands import (
    CommandError,
    CompanionCommands,
    SpawnRequest,
    SpawnsView,
)
from game.companionlink.flightspawn import LaunchRefused
from game.companionlink.flightstatus import FlightStatus, launched_as
from game.companionlink.livestate import LiveStateContext
from game.companionlink.snapshot import LiveSnapshot, oldest_read
from game.server import EventStream
from game.sim import GameUpdateEvents
from game.warcommander.contacts import Incursion
from game.warcommander.needs import Need
from game.warcommander.redirect import (
    Redirect,
    RedirectRefused,
    plan_against_incursion,
    plan_to_base,
)
from qt_ui import liberation_install
from qt_ui.flightlauncher import FlightLauncher, follow_spawn, record_spawn
from qt_ui.flightremover import FlightRemover
from qt_ui.livelosses import LiveLosses, not_saved
from qt_ui.modelato import ModelAto, show_moved
from qt_ui.models import GameModel

log = logging.getLogger(__name__)

#: From a spawn that failed to the second try, in milliseconds.
RETRY_MS = 5_000
#: How long a snapshot with the new group is waited for, in milliseconds.
SEEN_WITHIN_MS = 60_000

#: How long the event log may take to say which aircraft the removed group had lost, in
#: seconds, and how often that is looked for, in milliseconds.
DEATHS_WITHIN_S = 5.0
DEATHS_POLL_MS = 100

_OTHER_MISSION = "its mission is not followed any more"


class _Spawn(Enum):
    """What became of a spawn."""

    DONE = auto()
    #: There is no group, and none will come.
    FAILED = auto()
    #: The group may still appear.
    UNCONFIRMED = auto()
    #: Not sent: another mission runs.
    OTHER_MISSION = auto()


@dataclass(eq=False)
class _Order:
    """A flight being redirected."""

    game: Game
    #: The mission (boot, session) it flies in.
    mission: tuple[str, int]
    flight: Flight
    plan: Redirect
    request: SpawnRequest
    begun_at: datetime
    #: How many aircraft the removed group had, and until when the event log may say
    #: which of the others are dead (`time.monotonic`).
    removed: int = 0
    counted_by: float = 0.0
    #: The flight has its new orders and names.
    applied: bool = False
    #: The companion has accepted the spawn.
    accepted: bool = False
    tried_again: bool = False
    #: When the new group was confirmed.
    spawned_at: Optional[datetime] = None


class Redirector(QObject):
    #: A Flight whose redirect has ended, and "" or why it failed. When it was spawned
    #: the flight is still busy, until `seen`.
    done = Signal(object, str)
    #: A Flight with its new orders that a snapshot shows, or would.
    seen = Signal(object)
    #: A Flight that may have no group in the mission, and why.
    unsure = Signal(object, str)

    # From a worker thread: (order, how many aircraft the removed group had or None
    # when it was not removed, why not).
    _removed = Signal(object, object, str)
    # From a worker thread: (order, spawn id), as soon as the companion accepted it.
    _accepted = Signal(object, str)
    # From a worker thread: (order, a _Spawn, what went wrong).
    _spawned = Signal(object, object, str)

    def __init__(
        self,
        launcher: FlightLauncher,
        losses: LiveLosses,
        remover: FlightRemover,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._launcher = launcher
        self._losses = losses
        self._remover = remover
        self._game_model: Optional[GameModel] = None
        self._game: Optional[Game] = None
        self._orders: dict[Flight, _Order] = {}
        launcher.link.snapshot_received.connect(self._on_snapshot)
        launcher.link.verdict_changed.connect(self._end_unfollowed)
        launcher.link.status_changed.connect(self._end_unfollowed)
        # Queued: they are emitted on worker threads. (PySide6 6.4's stub types
        # the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._removed.connect(self._on_removed, queued)  # type: ignore[arg-type]
        self._accepted.connect(self._on_accepted, queued)  # type: ignore[arg-type]
        self._spawned.connect(self._on_spawned, queued)  # type: ignore[arg-type]

    @property
    def busy(self) -> bool:
        """Whether any flight is being redirected."""
        return bool(self._orders)

    @property
    def halfway(self) -> bool:
        """Whether a flight may be out of the mission, its spawn not accepted yet: a
        save would not fit the mission."""
        return any(not order.accepted for order in self._orders.values())

    def is_busy(self, flight: Flight) -> bool:
        """Whether the flight is being redirected."""
        return flight in self._orders

    def set_game(self, game_model: GameModel) -> None:
        """Follows the game on screen. Another game ends the redirects of the one
        before: nothing more is spawned for them."""
        self._game_model = game_model
        if game_model.game is not self._game:
            self._game = game_model.game
            self._forget_all()

    def stop(self) -> None:
        """Ends all redirects: the window closes."""
        self._forget_all()

    def to_incursion(self, flight: Flight, incursion: Incursion) -> Optional[str]:
        """Sends the flight, one that may be redirected, against the incursion. Why not,
        None when it has begun; what comes of it is told by `done`."""
        return self._begin(
            flight,
            lambda game, snapshot, now: plan_against_incursion(
                game, flight, incursion, snapshot, now
            ),
        )

    def to_cap(self, flight: Flight, need: Need) -> Optional[str]:
        """As `to_incursion`, to the CAP of another base."""
        return self._begin(
            flight,
            lambda game, snapshot, now: plan_to_base(game, flight, need, snapshot, now),
        )

    def _begin(
        self, flight: Flight, make: Callable[[Game, LiveSnapshot, datetime], Redirect]
    ) -> Optional[str]:
        game = self._game
        snapshot = LiveStateContext.get()
        clock = LiveStateContext.clock()
        now, model_time = clock.now(), clock.model_time()
        if (
            game is None
            or not self._launcher.receiving
            or not game.live.following_own_mission
            or snapshot is None
            or now is None
            or model_time is None
        ):
            return "nothing is received from the mission"
        if self.is_busy(flight):
            return "it has new orders already"
        if not self._remover.may_remove(flight):
            return "it is being removed"
        try:
            plan = make(game, snapshot, now)
            request = self._launcher.request_for(game, plan, snapshot, now, model_time)
        except (RedirectRefused, LaunchRefused) as e:
            return str(e)
        except Exception:
            log.exception(
                f"Commander: redirect: the new group of {flight} could not be made"
            )
            return "its new group could not be made"
        mission = snapshot.boot, snapshot.session
        order = _Order(game, mission, flight, plan, request, now)
        self._orders[flight] = order
        self._launcher.redirecting.add(flight)
        log.info(
            f"Commander: redirect: {flight} ({plan.old_name!r}) leaves the mission"
        )
        self._work(self._remove, order)
        return None

    def _work(self, target: Callable[..., None], order: _Order) -> None:
        """Runs `target` on a worker thread."""
        commands = CompanionCommands(
            liberation_install.companion_command_address(),
            liberation_install.companion_command_token(),
        )
        threading.Thread(
            target=target,
            args=(order, commands),
            name=f"redirect {order.request.name}",
            daemon=True,
        ).start()

    def _remove(self, order: _Order, commands: CompanionCommands) -> None:
        """On a worker thread: removes the old group."""
        why = ""
        units: Optional[int] = None
        try:
            units = commands.despawn(order.plan.old_name)
            if units is None:
                why = "it was not in the mission any more"
        except Exception as e:
            why = f"it could not be removed: {_text(e)}"
        self._removed.emit(order, units, why)

    @Slot(object, object, str)
    def _on_removed(self, order: _Order, units: Optional[int], why: str) -> None:
        if not self._goes_on(order):
            return
        flight = order.flight
        if units is None:
            self._end(order)
            self.unsure.emit(flight, f"gone when it was to be redirected ({why})")
            self._fail(flight, why)
            return
        order.removed = units
        order.counted_by = time.monotonic() + DEATHS_WITHIN_S
        self._apply_when_counted(order)

    def _apply_when_counted(self, order: _Order) -> None:
        """Once the event log has the aircraft that the removed group did not have any
        more, gives the flight its new orders and has its group spawned."""
        if not self._goes_on(order):
            return
        flight = order.flight
        dead = order.game.live.dead
        living = sum(unit.name not in dead for unit in order.plan.resumed.state.units)
        if living > order.removed:
            if time.monotonic() < order.counted_by:
                QTimer.singleShot(
                    DEATHS_POLL_MS, lambda: self._apply_when_counted(order)
                )
            else:
                missing = living - order.removed
                self._lose(
                    order, f"{missing} of its aircraft were lost, not known which"
                )
            return
        try:
            spawn = self._apply(order)
        except Exception:
            log.exception(
                f"Commander: redirect: {flight} could not be given its new orders"
            )
            self._lose(order, "its new orders failed")
            return
        if spawn is None:
            # The event log ends it.
            self._end(order)
            self._fail(flight, "all its aircraft were lost")
            return
        order.request = spawn
        order.applied = True
        self._work(self._spawn, order)

    def _apply(self, order: _Order) -> Optional[SpawnRequest]:
        assert self._game_model is not None
        flight = order.flight
        ato_model = self._game_model.ato_model_for(flight.blue)
        tots = [(p, p.time_over_target) for p in ato_model.ato.packages]
        spawn = order.plan.apply(
            order.game,
            order.request,
            # None when the link was lost meanwhile.
            LiveStateContext.clock().now() or order.begun_at,
            ModelAto(ato_model),
            self._launcher.busy_flights(),
            not_saved(),
        )
        show_moved(ato_model, tots)
        EventStream.put_nowait(GameUpdateEvents().update_flight(flight))
        return spawn

    def _spawn(self, order: _Order, commands: CompanionCommands) -> None:
        """On a worker thread: spawns the new group and follows it to `spawned`."""
        self._spawned.emit(order, *self._send(order, commands))

    def _send(self, order: _Order, commands: CompanionCommands) -> tuple[_Spawn, str]:
        name = order.request.name
        try:
            view = commands.spawns()
        except Exception as e:
            return _Spawn.FAILED, _text(e)
        if (view.boot, view.session) != order.mission:
            return _Spawn.OTHER_MISSION, _OTHER_MISSION
        try:
            spawn_id = commands.spawn(order.request)
        except Exception as e:
            if isinstance(e, CommandError) and 400 <= (e.status or 0) < 500:
                return _Spawn.FAILED, _text(e)
            # Without a clear answer it may have been accepted all the same.
            try:
                found = _spawn_of(commands.spawns(), name)
            except Exception:
                return _Spawn.UNCONFIRMED, _text(e)
            if found is None:
                return _Spawn.FAILED, _text(e)
            spawn_id = found
        self._accepted.emit(order, spawn_id)
        error, unconfirmed = follow_spawn(
            commands,
            spawn_id,
            name,
            self._launcher.confirm_warn_s,
            self._launcher.confirm_cap_s,
            self._launcher.confirm_poll_s,
        )
        if error is None:
            return _Spawn.DONE, ""
        return _Spawn.UNCONFIRMED if unconfirmed else _Spawn.FAILED, error

    @Slot(object, str)
    def _on_accepted(self, order: _Order, spawn_id: str) -> None:
        if self._orders.get(order.flight) is order:
            order.accepted = True
            record_spawn(order.game, spawn_id)

    @Slot(object, object, str)
    def _on_spawned(self, order: _Order, outcome: _Spawn, error: str) -> None:
        if not self._goes_on(order):
            return
        flight, name = order.flight, order.request.name
        if outcome is _Spawn.DONE:
            order.spawned_at = LiveStateContext.clock().now()
            flight.launched_at = order.spawned_at
            flight.live_status = FlightStatus.IN_FLIGHT
            log.info(
                f"Commander: redirect: {flight} is in the mission again as {name!r}"
            )
            QTimer.singleShot(SEEN_WITHIN_MS, lambda: self._seen(order))
            self.done.emit(flight, "")
            newest = LiveStateContext.get()
            if newest is not None:
                self._on_snapshot(newest)
        elif outcome is _Spawn.OTHER_MISSION:
            self._end(order)
            self._fail(flight, error)
        elif outcome is _Spawn.UNCONFIRMED:
            self._end(order)
            self.unsure.emit(flight, "it did not come back with its new orders")
            self._fail(flight, f"it is not sure to be in the mission: {error}")
        elif not order.tried_again:
            order.tried_again = True
            order.accepted = False
            log.warning(
                f"Commander: redirect: {flight} was not spawned, once more: {error}"
            )
            QTimer.singleShot(RETRY_MS, lambda: self._try_again(order))
        else:
            self._lose(order, f"it could not be spawned again: {error}")

    def _try_again(self, order: _Order) -> None:
        if self._goes_on(order):
            self._work(self._spawn, order)

    def _goes_on(self, order: _Order) -> bool:
        """Whether the redirect is still to be followed: its mission is, and the
        flight has not left the ATO. If not, it ends here."""
        flight = order.flight
        if self._orders.get(flight) is not order:
            return False
        if self._followed(order) and any(f is flight for f in flight.package.flights):
            return True
        log.info(
            f"Commander: redirect: {flight} ends: its mission or the flight is over"
        )
        self._end(order)
        return False

    @staticmethod
    def _followed(order: _Order) -> bool:
        """Whether the flight's mission is not known to be over; the link may be
        lost."""
        name = order.request.name if order.applied else order.plan.old_name
        return order.game.live.current in (None, order.mission) and launched_as(
            order.flight, name, order.mission
        )

    @Slot(object)
    def _on_snapshot(self, snapshot: LiveSnapshot) -> None:
        """Ends the redirects whose new group the snapshot has, or would have."""
        read = oldest_read(snapshot)
        for order in list(self._orders.values()):
            spawned = order.spawned_at
            if spawned is not None and (
                order.request.name in snapshot.names
                or (read is not None and read > spawned)
            ):
                self._seen(order)

    def _seen(self, order: _Order) -> None:
        if self._orders.get(order.flight) is order:
            self._end(order)
            self.seen.emit(order.flight)

    @Slot(object)
    def _end_unfollowed(self, _change: object = None) -> None:
        """Ends the redirects of a mission that is over."""
        for order in list(self._orders.values()):
            self._goes_on(order)

    def _lose(self, order: _Order, why: str) -> None:
        """The flight's group is gone for good: it leaves the ATO, not lost."""
        flight = order.flight
        self._end(order)
        name = flight.live_group_name
        assert name is not None
        self._losses.delete_removed(flight, name, order.mission)
        self._fail(flight, why)

    def _fail(self, flight: Flight, why: str) -> None:
        log.warning(f"Commander: redirect: {flight} was not redirected: {why}")
        self.done.emit(flight, why)

    def _end(self, order: _Order) -> None:
        """The flight is not busy any more."""
        if self._orders.get(order.flight) is order:
            del self._orders[order.flight]
            self._launcher.redirecting.discard(order.flight)

    def _forget_all(self) -> None:
        self._orders.clear()
        self._launcher.redirecting.clear()


def _spawn_of(view: SpawnsView, name: str) -> Optional[str]:
    """The id of the newest spawn of the group, None without one."""
    numbers = [spawn.number for spawn in view.spawns if spawn.name == name]
    return f"s-{max(numbers)}" if numbers else None


def _text(e: Exception) -> str:
    return " ".join(str(e).split()) or type(e).__name__
