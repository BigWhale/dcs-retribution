"""The link to DCS Companion for the game on screen: one link per dynamic game.

The link's callbacks run on its thread. They only emit queued signals, which
reach this object on the GUI thread; they never wait for the GUI thread, so
`stop()` (which holds the callbacks' lock while it joins the thread) cannot
deadlock. Each queued event carries the link it came from, and an event of a
link that has since been stopped is dropped.

A dynamic campaign follows only its own mission (`game.live.decide`, by the
mission's marker): its snapshots set the live state and the mission clock,
the live map draws them, the record keeps the newest as its tick, and the
launched flights take their statuses from it (`flightstatus.update_statuses`)
before `snapshot_received` redraws the ATO. Another mission, a link that is
not receiving, or no snapshot for `STALE_S` is not followed: the clock holds
at its last time, the live map is cleared once, and the snapshot is not kept.
A mission of the campaign's that is not followed (loaded again from its start,
or not picked up) is treated the same way. The event log's entries go to
`events_received` either way; `LiveLosses` decides what to apply. When the
game's verdicts change under the link (a restore retires the campaign's
missions), `recheck` stops following at once.

A followed snapshot takes the restore's damage list (`game.live.take_damage`),
so the first snapshot of the restored mission sends it, once, with its `boot`
and `session` (`POST /v1/damage`, on a worker thread the GUI thread never
waits on; no retry).

The groups a capture deleted from the campaign that a followed snapshot still
has are despawned (`game.companionlink.captures`), on a worker thread too, one at
a time; the next snapshot asks again for those still there.

A loaded save (`start(game, pickup=True)`) runs the pick-up check at the first
snapshot, before the save's verdicts decide anything: it asks the command port
for the mission's spawns (`GET /v1/spawns`, on the GUI thread, cut short after
`PICKUP_TIMEOUT_S`) and lets `game.live.pick_up` decide. While the command port
does not answer, or describes another mission than the snapshot, nothing is
followed and the check runs again at the next snapshot. Once it decides, the
snapshot goes on to `decide` as any other; no mission of the save is followed
any more but a picked-up one.

A mission picked up (the save's own, however long after the save) first has
the spawns after the save adopted by the save's flights (`adopt_spawns`), then
its entries since the save replayed (the verdict's change drains them), while
the record checks it (`game.live.checking`: not followed, nothing launched;
the live map, the clock and the snapshot signal do not follow it, and the
status says `Companion: checking the running mission against this save`).
The mismatch check runs once no entry is held, every adopted spawn has
settled, and a snapshot of the mission is covered by the event log:

- An adopted spawn still `waiting` or `unknown` keeps the check waiting
  (`Pick-up: waiting for spawn s-N`, once each); each later snapshot asks the
  command port again, maps the units of the spawns spawned since, and gives
  back a flight whose spawn failed (not launched again: the overdue rule
  applies to it).
- The companion takes snapshots apart from reading the hook's events (every
  second), so a snapshot can reach the link before the entries of the second
  before it: a unit killed just before it would look vanished. A snapshot is
  covered once an entry of its mission with a later model time was read (the
  log is in the hook's order), or a snapshot at least `COVERED_AFTER_S` of
  mission time later came on the same stream (the stream sends an `events`
  notice after each write, and the link reads the entries on a notice before it
  reads on). Whatever breaks the stream
  (a lost link, a stale one, the link stopped) forgets the check's snapshots.

The check runs at a snapshot, on the newest covered one (that snapshot when
the entries read are later than it, else an earlier one on the stream); it
outlives the link being stopped and started again for the same game. A spawn
no flight was found for, or a flight in the air gone from the mission without
a record (`vanished_flights`), holds the mission (`end_check` with the
reason) and gives back the flights the check adopted (not launched, their
units unmapped; the entries replayed stay applied); otherwise it is followed, the flights overdue by then are
deleted (`LiveLosses.delete_overdue`), and the status shows how long after
the save it was picked up and how many were deleted (`pickup_note`) while it
is followed. A mission not picked up, or held, shows the save of it the save
index names, when newer than the one open (`matching`).

The companion's hello comes before the first snapshot of each connection.
While a loaded save's crashed-mission check is open (`game.live.replay_due`)
and the hello names another mission than the save's, the save's mission
ended without it: its entries since the save are replayed
(`game.live.replay_crashed`), unless the save index says a later mission
replaced it (`saveindex.superseded`), and `entries_released` lets
`LiveLosses` hand out, or drop, any it already holds. A hello that names the
save's mission (its hook linked or not: a companion restarted names it before
its hook link is up) or none defers the replay, as the mission may still run:
it starts when the pick-up finds another mission running (or the save's file
loaded again), or when Continue asks (`start_replay`); a pick-up of the
save's mission replays its entries itself. The replay outlives the pick-up's
decision at the first snapshot.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from game import Game, persistency
from game.companionlink import saveindex
from game.companionlink.captures import groups_to_remove, remove_groups
from game.companionlink.commands import (
    CommandError,
    CompanionCommands,
    SpawnInfo,
    SpawnsView,
)
from game.companionlink.damage import send_damage
from game.companionlink.eventlog import EventBatch
from game.companionlink.flightstatus import update_statuses
from game.companionlink.follow import follow_snapshot, movements
from game.companionlink.launching import overdue_flights
from game.companionlink.link import CompanionLink, Hello
from game.companionlink.linkstatus import LinkStatus
from game.companionlink.liverecord import (
    MARKER_PREFIX,
    LiveRecord,
    MissionVerdict,
    PickUpKind,
    companion_status,
    picked_up_note,
)
from game.companionlink.livestate import LiveStateContext
from game.companionlink.pickup import (
    adopt_spawns,
    convoys_to_spawn_again,
    vanished_flights,
)
from game.companionlink.snapshot import LiveSnapshot
from game.companionlink.taxiin import follow_landings
from game.server import EventStream
from game.sim import GameUpdateEvents
from qt_ui import liberation_install
from qt_ui.useredits import not_the_users

if TYPE_CHECKING:
    from game.ato.flight import Flight
    from qt_ui.livelosses import LiveLosses

log = logging.getLogger(__name__)

#: How far the live mission's start may be from the game's before a warning.
START_TOLERANCE_S = 60.0
#: How much later in mission time a snapshot is that shows the event log read up
#: to an earlier one: the companion reads the hook's events every second.
COVERED_AFTER_S = 5.0
#: With no snapshot for this long (monotonic seconds) the server's mission has
#: stopped or DCS is down; snapshots come every minute.
STALE_S = 150.0
#: How often the link is checked for staleness, in milliseconds.
STALE_CHECK_MS = 10_000
#: How long the pick-up check waits for the command port's spawns, in
#: seconds; the GUI thread waits on it.
PICKUP_TIMEOUT_S = 5.0
#: How long a damage call waits for its answer, in seconds; the companion
#: answers within 10 s.
DAMAGE_TIMEOUT_S = 15.0

#: What the live map is sent when the mission stops being followed.
_EMPTY = LiveSnapshot(minute=0, boot="", session=0, model_time=0.0, units=(), size=0)


@dataclass
class _Check:
    """A picked-up mission waiting for its mismatch check."""

    #: The live record of the game whose pick-up it is.
    record: LiveRecord
    mission: tuple[str, int]
    #: Its model time past the save's.
    seconds: float
    #: The flights the spawns after the save were adopted by.
    adopted: list[Flight]
    #: The spawns after the save no flight was found for.
    unmatched: tuple[SpawnInfo, ...]
    #: The spawns as last read.
    view: SpawnsView
    #: Every adopted spawn had settled by `view`.
    settled: bool = False
    #: The spawn numbers already told waited for.
    told: set[int] = field(default_factory=set)
    #: The newest snapshot of the mission on this stream, one that waits for a
    #: snapshot `COVERED_AFTER_S` later, and the newest the event log is known
    #: to have caught up with.
    newest: Optional[LiveSnapshot] = None
    waiting: Optional[LiveSnapshot] = None
    covered: Optional[LiveSnapshot] = None


class CompanionLinkController(QObject):
    #: A LiveSnapshot, on the GUI thread.
    snapshot_received = Signal(object)
    #: A LinkStatus, on the GUI thread; also when a link starts or stops, or
    #: goes stale.
    status_changed = Signal(object)
    #: An EventBatch of the event log, on the GUI thread.
    events_received = Signal(object)
    #: The MissionVerdict of a mission newly current, on the GUI thread.
    verdict_changed = Signal(object)
    #: Held entries may be handed out or dropped now: the crashed mission's
    #: replay began, or its entries are to be dropped.
    entries_released = Signal()

    # From the link's thread: (the link, the snapshot, status, batch or
    # hello).
    _link_snapshot = Signal(object, object)
    _link_status = Signal(object, object)
    _link_events = Signal(object, object)
    _link_hello = Signal(object, object)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._game: Optional[Game] = None
        self._link: Optional[CompanionLink] = None
        self._status = LinkStatus.WAITING
        self._snapshot: Optional[LiveSnapshot] = None
        # The missions (boot, session) whose start was already logged.
        self._start_logged: set[tuple[str, int]] = set()
        # When the newest snapshot of any mission arrived (time.monotonic()).
        self._received_at: Optional[float] = None
        # No snapshot for STALE_S.
        self._stale = False
        # Whether the newest snapshot was followed.
        self._followed = False
        # The mission and verdict last emitted by verdict_changed.
        self._verdict: Optional[tuple[tuple[str, int], MissionVerdict]] = None
        # Whether the game is a loaded save that runs the pick-up check.
        self._pickup = False
        # The pick-up check could not ask the command port at the last
        # snapshot.
        self._awaiting_port = False
        # The mission picked up and its note.
        self._note: Optional[tuple[tuple[str, int], str]] = None
        # The picked-up mission waiting for its mismatch check.
        self._check: Optional[_Check] = None
        # The newest model time of each mission's entries read.
        self._entries_to: dict[tuple[str, int], float] = {}
        # A mission not followed and the save of it the index names.
        self._matching: Optional[tuple[tuple[str, int], str]] = None
        #: The window's live losses, which delete the flights overdue at a
        #: pick-up; `LiveLosses` sets it.
        self.losses: Optional[LiveLosses] = None
        # Despawns the groups captures deleted, and its failures already logged.
        self._remover: Optional[threading.Thread] = None
        self._removal_told: dict[str, str] = {}
        # The newest hello of the running link.
        self._hello: Optional[Hello] = None
        # The mission file a load waits for, and the one that did not load.
        self._loading: Optional[str] = None
        self._load_failed: Optional[str] = None
        self._stale_timer = QTimer(self)
        self._stale_timer.setInterval(STALE_CHECK_MS)
        # (PySide6 6.4's stub lacks the signal.)
        self._stale_timer.timeout.connect(self._check_stale)  # type: ignore[attr-defined]
        # Queued: they are emitted on the link's thread. (PySide6 6.4's stub
        # types the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._link_snapshot.connect(self._on_link_snapshot, queued)  # type: ignore[arg-type]
        self._link_status.connect(self._on_link_status, queued)  # type: ignore[arg-type]
        self._link_events.connect(self._on_link_events, queued)  # type: ignore[arg-type]
        self._link_hello.connect(self._on_link_hello, queued)  # type: ignore[arg-type]

    @property
    def active(self) -> bool:
        """Whether a link is running."""
        return self._link is not None

    def set_game(self, game: Game | None) -> None:
        """Follows the game on screen.

        The same game again (every game update) keeps its link. Another game,
        or none, stops the link and clears the live state; a dynamic campaign
        that has begun (turn > 0) starts a new one, with the pick-up check
        while the game awaits one (a loaded save).
        """
        if game is not None and game is self._game and self._link is not None:
            return
        self.stop()
        if game is not self._game:
            self._check = None
        self._game = game
        if game is not None and game.dynamic_campaign and game.turn > 0:
            self.start(game, pickup=game.live.awaiting_pickup)

    def start(self, game: Game, pickup: bool = False) -> None:
        """Starts the link for a dynamic game; nothing if it already runs.

        `pickup`: the game is a loaded save; its first snapshot runs the
        pick-up check. Without it, a game still awaiting a pick-up follows
        nothing (Begin and Continue end the pick-up before they start the
        link)."""
        if not game.dynamic_campaign:
            return
        if self._link is not None and game is self._game:
            return
        self.stop()
        self._game = game
        self._pickup = pickup
        self._status = LinkStatus.WAITING
        self._snapshot = None
        self._forget_following()

        def on_snapshot(snapshot: LiveSnapshot) -> None:
            self._link_snapshot.emit(link, snapshot)

        def on_status(status: LinkStatus) -> None:
            self._link_status.emit(link, status)

        def on_events(batch: EventBatch) -> None:
            self._link_events.emit(link, batch)

        def on_hello(hello: Hello) -> None:
            self._link_hello.emit(link, hello)

        link = CompanionLink(
            liberation_install.companion_address(),
            liberation_install.companion_token(),
            on_snapshot=on_snapshot,
            on_status=on_status,
            on_events=on_events,
            events_after=game.live.cursor,
            on_hello=on_hello,
        )
        self._link = link
        link.start()
        self._stale_timer.start()
        self.status_changed.emit(self._status)

    def stop(self) -> None:
        """Stops the link and joins its thread; clears the live state and
        resets the mission clock."""
        link = self._link
        self._link = None
        self._snapshot = None
        self._status = LinkStatus.WAITING
        self._pickup = False
        self._hello = None
        self._start_logged.clear()
        self._stale_timer.stop()
        self._forget_following()
        LiveStateContext.set(None)  # resets the clock too
        if link is None:
            return
        link.stop()
        if link.is_alive():
            log.warning("Companion link: the thread did not end within its wait")
        self.status_changed.emit(self._status)

    @property
    def pickup_note(self) -> Optional[str]:
        """How long after the save the running mission was picked up, and
        how many overdue flights that deleted; None when it was not, or the
        mission followed has changed since."""
        return self._note[1] if self._note is not None else None

    def set_loading(self, loading: Optional[str], failed: Optional[str]) -> None:
        """The mission file a load waits for, and the one that did not load
        (None for neither); the status shows them."""
        self._loading = loading
        self._load_failed = failed
        self.status_changed.emit(self._status)

    def status_text(self) -> str:
        game = self._game
        live = game.live if game is not None else None
        return companion_status(
            self._status,
            self._snapshot,
            self._stale,
            live.current_verdict if live is not None else None,
            note=self.pickup_note,
            reason=live.moved_on_reason if live is not None else None,
            loading=self._loading,
            load_failed=self._load_failed,
            # Only while the gate is on: Continue ends it between snapshots.
            awaiting=self._awaiting_port and live is not None and live.awaiting_pickup,
            checking=live is not None and live.checking,
            matching=self._matching[1] if self._matching is not None else None,
        )

    def recheck(self) -> None:
        """The game's verdicts changed (a restore retired the campaign's
        missions): stops following at once when the current mission is no
        longer the campaign's own, as a stale link does, not at its next
        snapshot."""
        game = self._game
        if game is not None and not game.live.following_own_mission:
            self._unfollow()
        self.status_changed.emit(self._status)

    def _forget_following(self) -> None:
        self._received_at = None
        self._stale = False
        self._followed = False
        self._verdict = None
        self._awaiting_port = False
        self._note = None
        self._matching = None
        self._uncover()

    def _uncover(self) -> None:
        """The stream broke: the snapshots of a check waiting are forgotten
        (a new stream's first snapshot need not follow them)."""
        if self._check is not None:
            self._check.newest = self._check.waiting = self._check.covered = None

    def _unfollow(self) -> None:
        """Stops following the live mission: the clock holds at its last time
        and the live map is cleared, once on the change."""
        if not self._followed:
            return
        self._followed = False
        LiveStateContext.clock().hold()
        LiveStateContext.set(_EMPTY)
        EventStream.put_nowait(GameUpdateEvents().update_live_units(_EMPTY))

    def _lose(self) -> None:
        """No mission is current: the link is stale or not receiving."""
        if self._game is not None:
            self._game.live.lose()
        self._uncover()
        self._unfollow()

    @Slot()
    def _check_stale(self) -> None:
        """Marks the link stale when the newest snapshot of any mission is
        older than STALE_S."""
        received = self._received_at
        if self._link is None or self._stale or received is None:
            return
        if time.monotonic() - received <= STALE_S:
            return
        self._stale = True
        log.info("Companion: no snapshot for %.0f s; waiting for a mission", STALE_S)
        self._lose()
        self.status_changed.emit(self._status)

    @Slot(object, object)
    def _on_link_status(self, link: CompanionLink, status: LinkStatus) -> None:
        if link is not self._link:
            return
        self._status = status
        if status is not LinkStatus.RECEIVING:
            self._lose()
        self.status_changed.emit(status)

    @Slot(object, object)
    def _on_link_hello(self, link: CompanionLink, hello: Hello) -> None:
        """Replays the save's mission, or drops its entries when a later
        mission replaced it, when the hello names another mission. One that
        names the save's mission or none defers it: it may still run."""
        if link is not self._link or self._game is None:
            return
        self._hello = hello
        mission = self._game.live.saved_at.mission
        if hello.boot and (hello.boot, hello.session) != mission:
            self._replay_crashed(self._game)

    def start_replay(self) -> None:
        """Continue writes: the crashed-mission check still open starts the
        replay of the save's mission, once the companion has answered since
        the link started (its event log can be read)."""
        if self._game is not None and self._hello is not None:
            self._replay_crashed(self._game)

    def _replay_crashed(self, game: Game) -> None:
        """Replays the save's mission, or drops its entries when the save
        index says a later mission replaced it; only while the game's
        crashed-mission check is open. The log is read up to the newest
        hello's `lastSeq`."""
        live = game.live
        if not live.replay_due:
            return
        folder = persistency.save_dir()
        path = game.savepath or None
        wall = saveindex.saved_wall(folder, path) if path else None
        through = self._hello.last_seq if self._hello is not None else None
        live.replay_crashed(saveindex.superseded(folder, live, wall), through=through)
        # Entries already held are replayed or dropped now.
        self.entries_released.emit()

    @Slot(object, object)
    def _on_link_events(self, link: CompanionLink, batch: EventBatch) -> None:
        if link is not self._link:
            return
        # `LiveLosses` holds the entries and applies those it may.
        self.events_received.emit(batch)
        for e in batch.entries:
            if e.model_time is not None:
                newest = self._entries_to.get(e.mission)
                if newest is None or e.model_time > newest:
                    self._entries_to[e.mission] = e.model_time

    @Slot(object, object)
    def _on_link_snapshot(self, link: CompanionLink, snapshot: LiveSnapshot) -> None:
        if link is not self._link or self._game is None:
            return
        game = self._game
        self._snapshot = snapshot
        self._received_at = time.monotonic()
        was_stale = self._stale
        self._stale = False
        mission = (snapshot.boot, snapshot.session)
        if self._note is not None and self._note[0] != mission:
            self._note = None
        if self._matching is not None and self._matching[0] != mission:
            self._matching = None
        deciding = False
        if self._pickup and game.live.awaiting_pickup:
            if self._status is not LinkStatus.RECEIVING or not self._pick_up(
                game, snapshot
            ):
                self._unfollow()
                self.status_changed.emit(self._status)
                return
            deciding = True
        verdict = game.live.decide(snapshot)
        # A new verdict drains the held entries (`LiveLosses`): the replay.
        self._emit_verdict(mission, verdict)
        check = self._current_check(game)
        if check is not None and check.mission == mission:
            if not deciding:
                self._read_spawns(game, check)
            if check.waiting is None:
                check.waiting = snapshot
            elif snapshot.model_time >= check.waiting.model_time + COVERED_AFTER_S:
                check.covered = check.waiting
                check.waiting = snapshot
            check.newest = snapshot
            self._cover(check)
            if self._try_check(game, check):
                verdict = game.live.decide(snapshot)
                self._emit_verdict(mission, verdict)
                self.status_changed.emit(self._status)
        if was_stale:
            self.status_changed.emit(self._status)
        if (
            not game.live.following_own_mission
            or self._status is not LinkStatus.RECEIVING
        ):
            self._unfollow()
            if game.live.checking:
                # The status says the check runs.
                self.status_changed.emit(self._status)
            return
        self._followed = True
        self._send_damage(game, snapshot)
        self._remove_deleted(game, snapshot)
        before = movements(game)
        game.live.keep(snapshot)
        update_statuses(game, snapshot)
        follow_landings(game, snapshot)
        LiveStateContext.set(snapshot)
        LiveStateContext.clock().update(snapshot, time.monotonic())
        try:
            with not_the_users():
                now = LiveStateContext.clock().now()
                events = follow_snapshot(game, before, now, snapshot)
        except Exception:
            log.exception("Follow: the snapshot was not followed")
            events = GameUpdateEvents()
        self._check_mission_start(snapshot)
        log.info(
            "Companion snapshot: minute %d, %d units, %d statics, %d bytes",
            snapshot.model_time // 60,
            snapshot.unit_count,
            len(snapshot.units) - snapshot.unit_count,
            snapshot.size,
        )
        EventStream.put_nowait(events.update_live_units(snapshot))
        self.snapshot_received.emit(snapshot)

    def _emit_verdict(self, mission: tuple[str, int], verdict: MissionVerdict) -> None:
        if self._verdict != (mission, verdict):
            self._verdict = (mission, verdict)
            self.verdict_changed.emit(verdict)

    def _send_damage(self, game: Game, snapshot: LiveSnapshot) -> None:
        """Sends the restore's damage list, if any, to the snapshot's mission
        on a worker thread; the list is taken, so it goes once."""
        entries = game.live.take_damage()
        if not entries:
            return
        commands = CompanionCommands(
            liberation_install.companion_command_address(),
            liberation_install.companion_command_token(),
            timeout=DAMAGE_TIMEOUT_S,
        )
        threading.Thread(
            target=send_damage,
            args=(commands, snapshot.boot, snapshot.session, entries),
            name=f"damage {snapshot.boot} {snapshot.session}",
            daemon=True,
        ).start()

    def _remove_deleted(self, game: Game, snapshot: LiveSnapshot) -> None:
        """Has the groups a capture deleted that the snapshot still has despawned
        on a worker thread, unless one is at it."""
        if self._remover is not None and self._remover.is_alive():
            return
        names = groups_to_remove(game, snapshot)
        if not names:
            return
        commands = CompanionCommands(
            liberation_install.companion_command_address(),
            liberation_install.companion_command_token(),
        )
        self._remover = threading.Thread(
            target=remove_groups,
            args=(commands, names, self._removal_told),
            name="remove captured",
            daemon=True,
        )
        self._remover.start()

    def _spawns(self) -> Optional[SpawnsView]:
        """The command port's spawns of the running mission; None while it
        cannot be asked (logged once until it can again)."""
        commands = CompanionCommands(
            liberation_install.companion_command_address(),
            liberation_install.companion_command_token(),
            timeout=PICKUP_TIMEOUT_S,
        )
        try:
            view = commands.spawns()
        except CommandError as e:
            if not self._awaiting_port:
                log.warning(
                    "Pick-up: cannot ask the command port (%s); checking again "
                    "at the next snapshot",
                    e,
                )
            self._awaiting_port = True
            return None
        self._awaiting_port = False
        return view

    def _pick_up(self, game: Game, snapshot: LiveSnapshot) -> bool:
        """The pick-up check on the snapshot's mission; whether it decided.

        It does not while the command port cannot be asked (the status says
        so) or describes another mission than the snapshot. A mission picked
        up has the spawns after the save adopted and waits for its mismatch
        check; another has the save of it the index names looked up."""
        view = self._spawns()
        if view is None:
            return False
        pickup = game.live.pick_up(snapshot, view)
        if not pickup.decided:
            log.info(
                "Pick-up: the command port describes boot %s session %d, the "
                "snapshot boot %s session %d; checking again at the next snapshot",
                view.boot,
                view.session,
                snapshot.boot,
                snapshot.session,
            )
            return False
        mission = (snapshot.boot, snapshot.session)
        if pickup.kind is PickUpKind.SAME:
            # Decided first: a mission written and never followed gets its
            # name map, which the adopted flights' units join.
            game.live.decide(snapshot)
            adoption = adopt_spawns(game, view, game.live.saved_at.spawn)
            self._check = _Check(
                game.live,
                mission,
                pickup.seconds,
                list(adoption.adopted),
                adoption.unmatched,
                view,
            )
            self._settle(game, self._check)
        else:
            # The save's mission is not running: replayed, before any entry of
            # it is dropped.
            self._replay_crashed(game)
            self._hold_matching(game, snapshot)
        return True

    def _current_check(self, game: Game) -> Optional[_Check]:
        """The check waiting for the game's picked-up mission; None (and
        forgotten) once the record checks nothing (Continue ended it)."""
        check = self._check
        if check is None or check.record is not game.live or not game.live.checking:
            self._check = None
            return None
        return check

    def _read_spawns(self, game: Game, check: _Check) -> None:
        """Asks the command port for the spawns again and settles the adopted
        flights by them; while it cannot, or describes another mission, the
        spawns read before stand."""
        view = self._spawns()
        if view is None or (view.boot, view.session) != check.mission:
            return
        check.view = view
        self._settle(game, check)

    def _settle(self, game: Game, check: _Check) -> None:
        """Brings the adopted flights to the spawns last read: a spawned one's
        units mapped, a failed one not launched any more; settled unless one
        is still waiting or unknown (each told once)."""
        spawns = {spawn.name: spawn for spawn in check.view.spawns}
        waiting = False
        for flight in list(check.adopted):
            spawn = spawns.get(str(flight.live_group_name))
            if spawn is None:
                continue
            if spawn.status == "failed":
                game.live.name_map.add_launched(flight, ())
                flight.launched = False
                flight.launched_at = None
                flight.live_group_name = None
                flight.live_status = None
                check.adopted.remove(flight)
                log.info(
                    "Pick-up: spawn s-%d failed; %s is not launched",
                    spawn.number,
                    flight,
                )
            elif spawn.status in ("waiting", "unknown"):
                waiting = True
                if spawn.number not in check.told:
                    check.told.add(spawn.number)
                    log.info("Pick-up: waiting for spawn s-%d", spawn.number)
            elif spawn.status == "spawned" and spawn.units:
                game.live.name_map.add_launched(flight, spawn.units)
        check.settled = not waiting

    def _cover(self, check: _Check) -> None:
        """The newest snapshot is covered once an entry of its mission with a
        later model time was read: the log holds the hook's events in order."""
        newest = check.newest
        read_to = self._entries_to.get(check.mission)
        if newest is not None and read_to is not None and read_to > newest.model_time:
            check.covered = newest
            check.waiting = None

    def _try_check(self, game: Game, check: _Check) -> bool:
        """Runs the check on the newest covered snapshot once every adopted
        spawn settled and no entry is held; whether it ran."""
        snapshot = check.covered
        if snapshot is None or not check.settled or game.live.has_held:
            return False
        self._end_check(game, check, snapshot)
        return True

    def _end_check(self, game: Game, check: _Check, snapshot: LiveSnapshot) -> None:
        """The mismatch check on the snapshot: the mission is followed, its
        overdue flights deleted, or it is held with the reason, the flights
        it adopted given back (not launched, their units unmapped)."""
        self._check = None
        reason: Optional[str] = None
        if check.unmatched:
            reason = (
                f"the server's mission has {len(check.unmatched)} flights this "
                "save never planned"
            )
        else:
            vanished = vanished_flights(game, snapshot, check.view)
            if vanished:
                reason = (
                    f"the server's mission lost {len(vanished)} flights this save "
                    "holds in the air, with no record of them"
                )
        game.live.end_check(reason)
        if reason is not None:
            log.info("Pick-up: mismatch: %s", reason)
            # The mission is not followed: the flights this check adopted are
            # not launched into it, their units not mapped.
            for flight in check.adopted:
                game.live.name_map.add_launched(flight, ())
                flight.launched = False
                flight.launched_at = None
                flight.live_group_name = None
                flight.live_status = None
            self._hold_matching(game, snapshot)
            return
        convoys_to_spawn_again(game, snapshot)
        overdue = self._delete_overdue(game, check.newest or snapshot)
        self._note = (check.mission, picked_up_note(check.seconds, overdue))
        log.info(
            "Pick-up: picked up boot %s session %d, %.0f s after the save, "
            "%d entries replayed, %d spawns adopted, %d overdue deleted",
            *check.mission,
            check.seconds,
            game.live.replayed,
            len(check.adopted),
            overdue,
        )

    def _delete_overdue(self, game: Game, snapshot: LiveSnapshot) -> int:
        """Deletes the flights overdue at the mission's time now (the mission
        clock's, or the newest snapshot's when later: the check may run
        before the clock takes it), neither on their way nor failed (the
        window's launcher); how many it deleted."""
        losses = self.losses
        if losses is None:
            return 0
        # Here, not at the top: the launcher's module imports this one.
        from qt_ui.flightlauncher import FlightLauncher

        launcher = FlightLauncher.current()
        times = [LiveStateContext.clock().now(), snapshot.abs_time]
        now = max((t for t in times if t is not None), default=None)
        overdue = [
            f
            for f in overdue_flights(game, now, set(), set())
            if launcher is None or not (launcher.is_busy(f) or launcher.has_failed(f))
        ]
        return losses.delete_overdue(overdue) if overdue else 0

    def _hold_matching(self, game: Game, snapshot: LiveSnapshot) -> None:
        """Looks up the save of the snapshot's mission the save index names
        (by its marker), when newer than the save open now, for the status."""
        marker = next(
            (
                name[len(MARKER_PREFIX) :]
                for name in snapshot.names
                if name.startswith(MARKER_PREFIX)
            ),
            None,
        )
        if marker is None:
            return
        folder = persistency.save_dir()
        open_path = game.savepath or None
        name = saveindex.matching_save(folder, marker, exclude=open_path)
        if name is None:
            return
        open_wall = saveindex.saved_wall(folder, open_path) if open_path else None
        found_wall = saveindex.saved_wall(folder, str(folder / name))
        if open_wall is not None and found_wall is not None and found_wall <= open_wall:
            return
        self._matching = ((snapshot.boot, snapshot.session), name)

    def _check_mission_start(self, snapshot: LiveSnapshot) -> None:
        """Logs once per mission followed when its start is not the game's.

        The snapshot's time is the truth; the clock follows it either way.
        Whether a mission is the campaign's is its marker's to say.
        """
        if snapshot.abs_time is None or self._game is None:
            return
        start = snapshot.abs_time - timedelta(seconds=snapshot.model_time)
        mission = (snapshot.boot, snapshot.session)
        if mission in self._start_logged:
            return
        expected: datetime = self._game.conditions.start_time
        off = (start - expected).total_seconds()
        if abs(off) <= START_TOLERANCE_S:
            return
        self._start_logged.add(mission)
        log.info(
            "Companion: the live mission started at %s, the game's start is %s "
            "(%+.0f s); following the live mission",
            start.isoformat(sep=" ", timespec="seconds"),
            expected.isoformat(sep=" ", timespec="seconds"),
            off,
        )
