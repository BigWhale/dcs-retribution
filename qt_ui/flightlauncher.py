"""Launches a dynamic campaign's flights into the live mission.

Every second, while the companion link is receiving, the launcher asks
`due_flights` which flights of the ATO are due at the mission clock's time
and launches each: its group is generated on the GUI thread (about 0.2 s),
made fit for the live mission, then sent to DCS Companion's command port and
followed to `spawned` on a worker thread. The result comes back to the GUI
thread by a queued signal: a spawned flight is marked launched, its status
its start type's (`flightstatus.start_status`: "On the ground" for a ground
start, "In Flight" for an air start) until a snapshot has its aircraft, and a
failed one waits for the user to press Launch again. A flight's units join
the game's name map (`game.live.name_map`) by the names they are sent with,
as the request goes out, so its losses are debriefed even before the spawn
is confirmed; a launch tried again replaces them. Nothing is launched while
the running mission is not the campaign's own
(`game.live.following_own_mission`), and a spawn confirmed while the current
mission is decided not followed (another's, the campaign's loaded again from
its start, or one a loaded save did not pick up) leaves its flight not
launched (`launch_failed`, not failed): it launches again once the campaign's
mission is followed. So does a spawn confirmed after the mission it was sent
into stopped being followed (a restore retired it), even while the link is
lost or stale. A spawn confirmed while the link is merely lost or stale, in a
mission still the campaign's, is launched: the mission may still be running,
and launching it again could put a second group in it.

The id the companion gives each spawn (`s-<n>`) is recorded in the game's
live record (`game.live.spawn_asked`) as soon as the spawn is accepted, before
it is confirmed: a save then knows which spawns it asked for.

A spawn the companion has accepted but not yet confirmed keeps its flight
busy (not due, not editable, no Launch) while the worker follows it, up to
`CONFIRM_CAP_S`: launching it again could put a second group in the mission.
It follows through errors that may pass (no answer, 5xx, 404). Only a spawn
the companion reports `failed` or `despawned`, or a request it refuses
before accepting, fails the flight plainly; a spawn still unconfirmed at the
cap, or after an error that will not pass, fails with a message that it may
still appear in the mission.

At most one flight is launched per tick: each is generated on the GUI thread.

A commander's package that is due but does not fit under the limit of aircraft in
the air is not launched: it goes on standby (`limit.may_begin`), handed over
(`standby`) for the ATO to show it. Launch now is never refused for the limit;
pressed for a flight of a package on standby, it ends that, and the whole package
goes from now on.

A flight whose start passed more than `OVERDUE_S` ago while nobody launched it
is never launched: each tick that finds such flights while the campaign's own
mission is followed hands them over (`overdue`), and the window deletes them.

A plane leaving an airfield whose runway the running mission destroyed
(`game.live.cratered`) is held (`flightstatus.held`), whatever its start type:
it is not launched, neither due nor overdue (DCS put a runway start's aircraft
there all on the field's point in the air, where they collided). Each tick
logs a held flight whose start has passed, once per flight and mission, and
hands it over (`held`) for the ATO to show it unable to take off. Launch now
refuses a held flight with the reason (`launch_failed`), without failing it:
after Continue the runway is whole again, and it is overdue like any other. When DCS
has repaired the runway in the same mission, each flight held past its start is noted
(`Flight.waited`): it is due, however late, and its package's time over target moves as
for one that waited for a landed plane (below).

A flight that is to start on stands waits while a landed plane still taxies in at its
field (`taxiin.waits`). It is noted (`Flight.waited`), so it is due as soon as the field
is clear and never overdue. If no flight of
its package is launched then, the package's time over target moves, so that its flights
still go together. Launch now is refused meanwhile, as for a held flight.

When a launched flight stands in the way of a landed plane all the same
(`taxiin.in_the_way`; a runway start's spot is DCS's choice), its group is despawned on
a worker thread, the flight busy meanwhile, and it is as if it had never been launched
(`Flight.made_way`): it waits until the field is clear and launches again. It keeps its
place under the limit (`Package.begun`), and makes way once only. When the removal
fails, only its answer may have been lost: the first snapshot read after it decides
whether the group is gone.

A flight starts as planned when it is a plane leaving an airfield: Cold, Warm,
Runway or In flight; anything else (a helicopter, a FOB, a ship, off-map)
starts in the air over its departure. A Cold or Warm flight takes the spots of
parked spare planes of its type and side first, then free spots (`plan_parking`,
on the GUI thread: it touches the theater's pydcs airport). The worker despawns
those spares before it asks for the spawn; a despawn that fails (other than a
group already gone) fails the launch before anything is spawned. Without
enough spots the flight starts in the air, with a warning in the log. The
spots and spares are claimed (`ParkingClaims`) before the worker starts and
held while the launch is on its way and a snapshot's age after, so a second
launch at the field takes others.

The group's name is one the mission does not use: not in the snapshot, not
sent into this mission by this launcher for another flight (a refused or failed
launch goes out again under its own reserved name), and not held by the
companion (a spawn of its mission `waiting`, `unknown` or `spawned`, even one
whose group is gone; the companion refuses the name). The held names are asked
for on the GUI thread at each launch (`GET /v1/spawns`, a local call of
milliseconds, cut short after `HELD_TIMEOUT_S`), so they are fresh whoever
spawned them: an earlier campaign in the same mission, or this one before
Retribution was restarted. When they cannot be had, the launch goes on without
them (logged once until they can again). A group the companion holds is never a
spare.

The first launch of a package reserves a group id and a name for each of its
flights (`reserve_package`), so a launched escort names the flight it protects
whichever goes first; a later launch, also after a save was opened, uses them.
A failed launch keeps its reservation, but for a group that is or may come in
the mission all the same (an unconfirmed spawn): tried again, the flight gets
another id and name, since the mission refuses an id in use.

Each flight is launched at most once at a time; several flights may be on
their way at once. The ids, names and parking claims handed out belong to one
mission (the snapshot's boot and session) and start afresh with a new mission.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Optional

from dcs.terrain.terrain import ParkingSlot
from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot

from game import Game
from game.ato.flight import Flight
from game.ato.package import Package
from game.ato.starttype import StartType
from game.companionlink.commands import (
    CommandError,
    CompanionCommands,
    SpawnFailed,
    SpawnPending,
    SpawnRequest,
    despawn_and_spawn,
)
from game.companionlink.flightspawn import (
    Generated,
    IdAllocator,
    LaunchRefused,
    Reservation,
    generate_flight_table,
    prepare_spawn,
    refresh_name,
    reserve_package,
    unit_names,
)
from game.companionlink import flightstatus
from game.companionlink.launching import due_flights, overdue_flights
from game.companionlink.linkstatus import LinkStatus
from game.companionlink.livestate import LiveStateContext
from game.companionlink.parking import ParkingClaims, ParkingPlan, plan_parking
from game.companionlink.snapshot import LiveSnapshot, oldest_read
from game.companionlink.taxiin import in_the_way, waits
from game.server import EventStream
from game.sim.gameupdateevents import GameUpdateEvents
from game.theater.controlpoint import Airfield
from game.warcommander.limit import earliest_tot, end_standby, may_begin
from game.warcommander.redirect import Redirect
from qt_ui import liberation_install
from qt_ui.companionlinkcontroller import CompanionLinkController
from qt_ui.useredits import not_the_users

log = logging.getLogger(__name__)

#: How often the launcher looks for due flights, in milliseconds.
CHECK_INTERVAL_MS = 1000
#: After this many seconds without `spawned` a launch is logged as late; the
#: worker keeps following it.
CONFIRM_WARN_S = 30.0
#: After this many seconds without `spawned` the launch fails (unconfirmed).
CONFIRM_CAP_S = 300.0
#: How often the worker asks for the spawn's status, in seconds.
CONFIRM_POLL_S = 0.5
#: A launch's spots are claimed while it is on its way, then until this long
#: after the mission clock's now as it ends (one snapshot period): the clock
#: between snapshots is a wall-clock estimate, and a snapshot taken before the
#: spawn landed must not free them.
CLAIM_AHEAD_S = 60.0
#: How long a launch waits for the companion's held names, in seconds; the
#: GUI thread waits on it.
HELD_TIMEOUT_S = 2.0
#: A spawn id the companion gives: `s-<n>`.
SPAWN_ID = re.compile(r"s-(\d+)")


def flight_locked(flight: Flight, launcher: Optional[FlightLauncher] = None) -> bool:
    """Whether a dynamic campaign's flight is in flight or on its way there.

    Such a flight can be neither edited nor deleted. `launcher` defaults to
    the window's launcher (`FlightLauncher.current()`).
    """
    if not flight.coalition.game.dynamic_campaign:
        return False
    if flight.launched:
        return True
    launcher = launcher or FlightLauncher.current()
    return launcher is not None and launcher.is_busy(flight)


def being_redirected(flight: Flight) -> bool:
    """Whether the flight, launched already, gets new orders just now (by the
    `Redirector`) or makes way for a landed plane: then nobody else takes or changes
    it."""
    launcher = FlightLauncher.current()
    return launcher is not None and (
        flight in launcher.redirecting or (flight.launched and launcher.is_busy(flight))
    )


def package_locked(package: Package, launcher: Optional[FlightLauncher] = None) -> bool:
    """Whether a package holds a flight that is in flight or on its way there.

    Such a package cannot be deleted.
    """
    return any(flight_locked(f, launcher) for f in package.flights)


class FlightLauncher(QObject):
    #: A Flight that spawned in the live mission, on the GUI thread.
    launched = Signal(object)
    #: A Flight that did not launch and why, on the GUI thread; also one whose
    #: spawn was confirmed in another mission (it launches again).
    launch_failed = Signal(object, str)
    #: A Flight whose launch began (it is busy now), on the GUI thread.
    launch_started = Signal(object)
    #: Whether flights can be launched now (the link is receiving).
    receiving_changed = Signal(bool)
    #: The flights found overdue at a tick (a `list[Flight]`, never empty),
    #: while the campaign's own mission is followed; they are not launched.
    overdue = Signal(object)
    #: A Flight held at a runway the mission destroyed, the first tick past
    #: its start in a mission; it is not launched.
    held = Signal(object)
    #: A Flight that waits for a landed plane to park, the first tick it is due.
    waiting = Signal(object)
    #: A Flight that has left the mission to let a landed plane pass; it launches again.
    made_way = Signal(object)
    #: A commander's Package that was due and is on standby now.
    standby = Signal(object)

    #: The launcher of the main window, for UI that cannot be handed one.
    _current: Optional[FlightLauncher] = None

    # From a worker thread: (epoch, flight, spawn id, error or None, whether
    # the companion holds the spawn though it was not confirmed).
    _spawn_done = Signal(object, object, object, object, object)
    # From a worker thread: (epoch, spawn id), as soon as the companion
    # accepted the spawn.
    _spawn_asked = Signal(int, str)
    # From a worker thread: (epoch, flight, its group's name, the mission (boot,
    # session) it was in, error or None).
    _way_made = Signal(int, object, str, object, object)

    def __init__(
        self, link: CompanionLinkController, parent: Optional[QObject] = None
    ) -> None:
        super().__init__(parent)
        FlightLauncher._current = self
        self.link = link
        #: The flights that get new orders, kept by the `Redirector`.
        self.redirecting: set[Flight] = set()
        self.confirm_warn_s = CONFIRM_WARN_S
        self.confirm_cap_s = CONFIRM_CAP_S
        self.confirm_poll_s = CONFIRM_POLL_S
        self._status = LinkStatus.WAITING
        link.status_changed.connect(self._on_link_status)
        self._game: Optional[Game] = None
        # Bumped whenever the game changes: a worker's result of an older
        # epoch is dropped.
        self._epoch = 0
        self._in_progress: set[Flight] = set()
        self._failed: set[Flight] = set()
        # Those of the failed that may still appear in the mission.
        self._unconfirmed: set[Flight] = set()
        # The flights whose last launch the user asked for.
        self._by_user: set[Flight] = set()
        # The group name each flight on its way was sent as.
        self._sent_as: dict[Flight, str] = {}
        # The mission (boot, session) each flight on its way was sent into.
        self._sent_into: dict[Flight, tuple[str, int]] = {}
        # The start type each flight on its way was generated with.
        self._sent_start: dict[Flight, StartType] = {}
        # The mission the ids and names below were handed out in.
        self._mission: Optional[tuple[str, int]] = None
        self._ids = IdAllocator()
        self._sent_names: set[str] = set()
        self._parking = ParkingClaims()
        # The held flights logged, each with the mission (boot, session) it
        # was held in.
        self._told_held: set[tuple[tuple[str, int], Flight]] = set()
        # The snapshot last searched for a flight in a landed plane's way.
        self._searched: Optional[LiveSnapshot] = None
        # The flights whose removal for one failed: the group's name, the mission it
        # was in and when.
        self._maybe_gone: dict[Flight, tuple[str, tuple[str, int], datetime]] = {}
        # Whether the held names could not be had at the last ask (logged).
        self._held_failed = False
        self._timer = QTimer(self)
        self._timer.setInterval(CHECK_INTERVAL_MS)
        # (PySide6 6.4's stub lacks the signal.)
        self._timer.timeout.connect(self.check)  # type: ignore[attr-defined]
        # Queued: it is emitted on a worker thread. (PySide6 6.4's stub types
        # the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._spawn_done.connect(self._on_spawn_done, queued)  # type: ignore[arg-type]
        self._spawn_asked.connect(self._on_spawn_asked, queued)  # type: ignore[arg-type]
        self._way_made.connect(self._on_way_made, queued)  # type: ignore[arg-type]

    @classmethod
    def current(cls) -> Optional[FlightLauncher]:
        """The most recently made launcher (the main window's), if any."""
        return cls._current

    @property
    def receiving(self) -> bool:
        """Whether the link is receiving the live mission, so a flight can be
        launched."""
        return self._status is LinkStatus.RECEIVING

    def set_game(self, game: Game | None) -> None:
        """Follows the game on screen: checks every second for a dynamic game.

        The same game again (every game update) changes nothing. Another game,
        or none, forgets the flights on their way and the failed ones.
        """
        if game is self._game:
            return
        self._game = game
        self._epoch += 1
        self._in_progress.clear()
        self._failed.clear()
        self._unconfirmed.clear()
        self._by_user.clear()
        self._sent_as.clear()
        self._sent_into.clear()
        self._sent_start.clear()
        self._maybe_gone.clear()
        self._forget_mission()
        if game is not None and game.dynamic_campaign:
            self._timer.start()
        else:
            self._timer.stop()

    def stop(self) -> None:
        """Stops checking; results of flights still on their way are dropped."""
        self.set_game(None)

    def is_busy(self, flight: Flight) -> bool:
        """Whether the flight is on its way to the live mission."""
        return flight in self._in_progress

    def has_failed(self, flight: Flight) -> bool:
        """Whether the flight's launch failed: it waits for Launch again, and
        is never overdue."""
        return flight in self._failed

    def may_retry(self, flight: Flight) -> bool:
        """Whether the flight's launch failed and can be tried again without a
        risk: one sent but not confirmed may still appear in the mission."""
        return flight in self._failed and flight not in self._unconfirmed

    def by_user(self, flight: Flight) -> bool:
        """Whether the user pressed Launch for the flight's last launch."""
        return flight in self._by_user

    @property
    def launching(self) -> bool:
        """Whether any flight is on its way to the live mission."""
        return bool(self._in_progress)

    @property
    def making_way(self) -> bool:
        """Whether a launched flight is being removed for a landed plane: a save would
        not fit the mission."""
        return any(flight.launched for flight in self._in_progress)

    def busy_flights(self) -> frozenset[Flight]:
        """The flights on their way to the live mission, those being redirected too."""
        return frozenset(self._in_progress | self.redirecting)

    def launch_now(self, flight: Flight) -> None:
        """The user launches the flight now, through the same path as the
        check.

        A flight that failed before is tried again; one on its way already,
        or launched, is left alone. A held flight is refused with the reason
        (`launch_failed`), and not failed.
        """
        if flight in self._in_progress or flight.launched:
            return
        self._by_user.add(flight)
        game = self._game
        if game is not None and flightstatus.held(game, flight):
            message = (
                f"{flight} was not launched: the runway at "
                f"{flight.departure.name} was destroyed in this mission"
            )
            log.warning("Launch: %s", message)
            self.launch_failed.emit(flight, message)
            return
        now = LiveStateContext.clock().now()
        if game is not None and now is not None and waits(game, flight, now):
            message = (
                f"{flight} was not launched: a landed aircraft is still taxiing to "
                "its stand, which may be the one the flight would get. Press Launch "
                "again in a few minutes"
            )
            log.warning("Launch: %s", message)
            self.launch_failed.emit(flight, message)
            return
        self._failed.discard(flight)
        self._launch(flight)

    def try_again(self, flight: Flight, now: datetime) -> bool:
        """Launches a commander's flight that failed, if the limit lets its
        package begin; otherwise that is on standby. Whether it was tried."""
        game = self._game
        if (
            game is None
            or self._waits(game, flight, now)
            or not self._may_begin(game, flight, now)
        ):
            return False
        self._by_user.discard(flight)
        self._failed.discard(flight)
        self._launch(flight)
        return True

    def _may_begin(self, game: Game, flight: Flight, now: datetime) -> bool:
        """As `limit.may_begin`; a package newly on standby is handed over."""
        waits = flight.package.standby_since is not None
        if may_begin(game, flight, now, self._in_progress):
            return True
        if not waits:
            self.standby.emit(flight.package)
        return False

    def _waits(self, game: Game, flight: Flight, now: datetime) -> bool:
        """Whether the flight, due at `now`, waits for a landed plane to park; it is
        noted, and handed over (`waiting`) the first time."""
        landed = waits(game, flight, now)
        if not landed:
            return False
        if not flight.waited:
            flight.waited = True
            log.info(
                "Launch: %s waits until %s has parked",
                flight,
                ", ".join(repr(name) for name in landed),
            )
            self.waiting.emit(flight)
        return True

    @Slot()
    def check(self) -> None:
        """Notes the flights whose runway is repaired, hands over those overdue at the
        mission clock's time and those held past their start, has a flight in a landed
        plane's way removed, then launches the first flight that is due, does not wait
        for a landed plane and that the limit lets begin."""
        game = self._game
        if game is None or not game.dynamic_campaign:
            return
        receiving = self._status is LinkStatus.RECEIVING
        now = LiveStateContext.clock().now()
        if game.live.following_own_mission:
            self._release_held(game, now)
            overdue = overdue_flights(game, now, self._in_progress, self._failed)
            if overdue:
                self.overdue.emit(overdue)
            self._hand_over_held(game, now)
            if receiving:
                self._make_way(game)
        due = due_flights(game, now, receiving, self._in_progress, self._failed)
        # One a tick: each is generated on the GUI thread, and many may be due
        # at once (a reopened save). The others are due again next tick.
        for flight in due:
            assert now is not None
            if self._waits(game, flight, now):
                continue
            if self._may_begin(game, flight, now):
                self._by_user.discard(flight)
                self._launch(flight)
                break

    def _make_way(self, game: Game) -> None:
        """Has the flight removed from the mission that the newest snapshot shows in
        a landed plane's way, if any."""
        snapshot = LiveStateContext.get()
        if (
            snapshot is None
            or snapshot is self._searched
            or (snapshot.boot, snapshot.session) != game.live.current
        ):
            return
        self._searched = snapshot
        read = oldest_read(snapshot)
        for asked, (group, mission, at) in list(self._maybe_gone.items()):
            if read is not None and read > at:
                del self._maybe_gone[asked]
                if group not in snapshot.names:
                    self._made_way(asked, group, mission)
        found = in_the_way(game, snapshot)
        if found is None:
            return
        flight, landed = found
        name = flight.live_group_name
        if name is None or flight in self.busy_flights():
            return
        log.warning(
            "Launch: %s (%r) stands in the way of %r, which has landed and stands "
            "still; it leaves the mission and launches again",
            flight,
            name,
            landed,
        )
        self._in_progress.add(flight)
        self.launch_started.emit(flight)
        threading.Thread(
            target=self._despawn,
            args=(
                self._epoch,
                flight,
                name,
                game.live.current,
                liberation_install.companion_command_address(),
                liberation_install.companion_command_token(),
            ),
            name=f"make way {name}",
            daemon=True,
        ).start()

    def _despawn(
        self,
        epoch: int,
        flight: Flight,
        name: str,
        mission: tuple[str, int],
        address: str,
        token: str,
    ) -> None:
        """On a worker thread: removes the group."""
        error: Optional[str] = None
        try:
            if CompanionCommands(address, token).despawn(name) is None:
                error = "it was not in the mission any more"
        except Exception as e:
            error = _text(e)
        self._way_made.emit(epoch, flight, name, mission, error)

    @Slot(int, object, str, object, object)
    def _on_way_made(
        self,
        epoch: int,
        flight: Flight,
        name: str,
        mission: tuple[str, int],
        error: Optional[str],
    ) -> None:
        if epoch != self._epoch:
            return
        self._in_progress.discard(flight)
        if error is None:
            self._made_way(flight, name, mission)
            return
        log.warning("Launch: %s did not make way: %s", flight, error)
        now = LiveStateContext.clock().now()
        if now is not None:
            self._maybe_gone[flight] = name, mission, now

    def _made_way(self, flight: Flight, name: str, mission: tuple[str, int]) -> None:
        """The flight's group is gone: it is to be launched again, unless it has left
        the ATO, as one whose aircraft are all lost, or its mission is over."""
        if not flightstatus.launched_as(flight, name, mission) or not any(
            f is flight for f in flight.package.flights
        ):
            return
        # Its names stay in the name map until it launches again: the event log may
        # still tell of a loss.
        flight.launched = False
        flight.launched_at = None
        flight.live_group_name = None
        flight.live_status = None
        flight.made_way = True
        flight.waited = True
        flight.package.begun = True
        EventStream.put_nowait(GameUpdateEvents().update_flight(flight))
        self.made_way.emit(flight)

    def _release_held(self, game: Game, now: Optional[datetime]) -> None:
        """Notes each flight held past its start in this mission whose runway is
        repaired at `now`, the tick's one time: it is due, not overdue."""
        for told in list(self._told_held):
            mission, flight = told
            if mission != game.live.current or flightstatus.held(game, flight, now):
                continue
            self._told_held.discard(told)
            if flight.launched or flight.waited:
                continue
            flight.waited = True
            log.info(
                "Launch: %s goes now: the runway at %s is repaired",
                flight,
                flight.departure.name,
            )

    def _hand_over_held(self, game: Game, now: Optional[datetime]) -> None:
        """Logs and hands over (`held`) each held flight whose start is at or
        before `now`, once per flight in the snapshot's mission."""
        snapshot = LiveStateContext.get()
        if snapshot is None:
            return
        mission = (snapshot.boot, snapshot.session)
        for ato in (game.blue.ato, game.red.ato):
            for package in ato.packages:
                for flight in package.flights:
                    status = flightstatus.status_of(game, flight, now)
                    if status is not flightstatus.FlightStatus.UNABLE_TO_TAKE_OFF:
                        continue
                    if (mission, flight) in self._told_held:
                        continue
                    self._told_held.add((mission, flight))
                    log.warning(
                        "Launch: %s held: the runway at %s was destroyed in "
                        "this mission",
                        flight,
                        flight.departure.name,
                    )
                    self.held.emit(flight)

    @not_the_users()
    def _launch(self, flight: Flight) -> None:
        game = self._game
        if game is None or not game.dynamic_campaign:
            return
        snapshot = LiveStateContext.get()
        clock = LiveStateContext.clock()
        now = clock.now()
        model_time = clock.model_time()
        if (
            self._status is not LinkStatus.RECEIVING
            or snapshot is None
            or now is None
            or model_time is None
        ):
            log.warning(
                "Launch: the companion link is not receiving the live mission; "
                "%s not launched",
                flight,
            )
            return
        if not game.live.following_own_mission:
            log.warning(
                "Launch: the running mission is not this campaign's; "
                "%s not launched",
                flight,
            )
            return
        if flight.package.standby_since is not None:
            end_standby(flight.package, now, f"Launch was pressed for {flight}")
            EventStream.put_nowait(
                GameUpdateEvents().update_flights_in_package(flight.package)
            )
        self._go_together(flight, now)
        self._unconfirmed.discard(flight)
        self._in_progress.add(flight)
        self.launch_started.emit(flight)

        mission = (snapshot.boot, snapshot.session)
        self._enter_mission(game, mission)
        held = self._held_names()
        try:
            start_type, plan = self._plan_start(game, flight, snapshot, held)
            generated = generate_flight_table(
                game,
                flight,
                now,
                start_type=start_type,
                parking=plan.slots if plan is not None else None,
            )
            self._reserve(game, flight, generated, snapshot, held)
            request = prepare_spawn(
                generated,
                flight=flight,
                snapshot=snapshot,
                ids=self._ids,
                model_time=model_time,
            )
        except LaunchRefused as e:
            self._fail(flight, f"{flight} was not launched: {e}")
            return
        except Exception as e:
            log.warning("Launch: %s could not be generated", flight, exc_info=True)
            self._fail(flight, f"{flight} could not be generated: {_text(e)}")
            return

        despawn: list[str] = []
        if plan is not None:
            self._parking.claim(plan, flight)
            despawn = list(plan.despawn)
            log.info(
                "Launch: %s starts %s at %s on %s; despawning first: %s",
                flight,
                start_type.value,
                flight.departure.name,
                ", ".join(_slot_name(s) for s in plan.slots),
                ", ".join(repr(n) for n in despawn) or "none",
            )
        log.info(
            "Launch: sending %s as %r (mission time %s, model time %.0f s)",
            flight,
            request.name,
            now.isoformat(sep=" ", timespec="seconds"),
            model_time,
        )
        self._sent_names.add(request.name)
        self._sent_as[flight] = request.name
        self._sent_into[flight] = mission
        self._sent_start[flight] = start_type
        names = unit_names(request)
        game.live.forget_units(names)
        game.live.name_map.add_launched(flight, names)
        worker = threading.Thread(
            target=self._send,
            args=(
                self._epoch,
                flight,
                despawn,
                request,
                liberation_install.companion_command_address(),
                liberation_install.companion_command_token(),
                self.confirm_warn_s,
                self.confirm_cap_s,
                self.confirm_poll_s,
            ),
            name=f"launch {request.name}",
            daemon=True,
        )
        worker.start()

    def _go_together(self, flight: Flight, now: datetime) -> None:
        """The package of a flight that waited for a landed plane or a runway goes as
        early as it can from `now` on, unless a flight of it is launched or on its way.
        """
        package = flight.package
        if (
            not flight.waited
            or flight.flight_plan.startup_time() >= now
            or any(f.launched or f in self._in_progress for f in package.flights)
        ):
            return
        package.time_over_target = earliest_tot(package, now)
        EventStream.put_nowait(GameUpdateEvents().update_flights_in_package(package))

    def request_for(
        self,
        game: Game,
        redirect: Redirect,
        snapshot: LiveSnapshot,
        now: datetime,
        model_time: float,
    ) -> SpawnRequest:
        """The group of a flight with its new orders, ready to be sent, under an id
        and a name that nothing in the mission has. The flight is as before
        afterwards."""
        flight = redirect.flight
        self._enter_mission(game, (snapshot.boot, snapshot.session))
        held = self._held_names()
        with redirect.in_place():
            generated = generate_flight_table(
                game, flight, now, resumed=redirect.resumed
            )
            self._reserve(game, flight, generated, snapshot, held)
            request = prepare_spawn(
                generated,
                flight=flight,
                snapshot=snapshot,
                ids=self._ids,
                model_time=model_time,
            )
        self._sent_names.add(request.name)
        return request

    def ids_for(self, game: Game, snapshot: LiveSnapshot) -> IdAllocator:
        """The ids of the snapshot's mission, for what else is spawned into it: ids
        of its own could be those of a launch."""
        self._enter_mission(game, (snapshot.boot, snapshot.session))
        return self._ids

    def _enter_mission(self, game: Game, mission: tuple[str, int]) -> None:
        """Another mission than before starts the ids, names and claims afresh."""
        if mission == self._mission:
            return
        self._forget_mission()
        self._mission = mission
        for _, reservation in _reservations(game, mission):
            self._ids.above(reservation.group_id)

    def _reserve(
        self,
        game: Game,
        flight: Flight,
        generated: Generated,
        snapshot: LiveSnapshot,
        held: frozenset[str],
    ) -> None:
        """Reserves an id and a name for the flight, and for the others of its
        package that have none; the flight's name is free now."""
        mission = (snapshot.boot, snapshot.session)
        own = flight.reservation
        if own is not None and (
            own.group_id in snapshot.group_ids.values()
            or (own.name in held and own.name in self._sent_names)
        ):
            # An earlier launch of the flight, not confirmed, has them.
            flight.reservation = None
        used = snapshot.names | held
        reserved = {r.name for _, r in _reservations(game, mission)}
        reserve_package(
            flight.package,
            generated,
            mission=mission,
            snapshot=snapshot,
            ids=self._ids,
            taken={*used, *self._sent_names, *reserved},
        )
        # The flight's own name is not taken by its reservation, nor by a
        # launch sent under it that the companion refused.
        others = {r.name for f, r in _reservations(game, mission) if f is not flight}
        if flight.reservation is not None:
            others |= self._sent_names - {flight.reservation.name}
        refresh_name(flight, used | others)

    def _send(
        self,
        epoch: int,
        flight: Flight,
        despawn: Sequence[str],
        request: SpawnRequest,
        address: str,
        token: str,
        warn_s: float,
        cap_s: float,
        poll_s: float,
    ) -> None:
        """On a worker thread: despawns the parked spares on the flight's
        spots (`despawn`, in order), sends the spawn and follows it to
        `spawned`.

        A despawn that fails (but for a group gone already) fails the launch
        before the spawn is sent: a plane may still stand on the spot.

        Once the companion has accepted the spawn it holds it, so the flight
        stays busy while the worker follows it (`follow_spawn`).
        """
        commands = CompanionCommands(address, token)
        try:
            spawn_id = despawn_and_spawn(commands, despawn, request)
        except Exception as e:
            self._spawn_done.emit(epoch, flight, None, _text(e), False)
            return
        self._spawn_asked.emit(epoch, spawn_id)
        error, unconfirmed = follow_spawn(
            commands, spawn_id, request.name, warn_s, cap_s, poll_s
        )
        self._spawn_done.emit(epoch, flight, spawn_id, error, unconfirmed)

    @Slot(int, str)
    def _on_spawn_asked(self, epoch: int, spawn_id: str) -> None:
        """The companion accepted a spawn: its id goes in the live record of
        the game it was sent for."""
        game = self._game
        if epoch != self._epoch or game is None:
            return
        record_spawn(game, spawn_id)

    @Slot(object, object, object, object, object)
    def _on_spawn_done(
        self,
        epoch: int,
        flight: Flight,
        spawn_id: Optional[str],
        error: Optional[str],
        unconfirmed: bool,
    ) -> None:
        if epoch != self._epoch:
            log.info(
                "Launch: %s finished (%s) after its game was closed; ignored",
                flight,
                error or f"spawned as {spawn_id}",
            )
            return
        if error is not None:
            if unconfirmed:
                self._unconfirmed.add(flight)
                self._fail(flight, f"{flight} is not confirmed in flight: {error}")
            else:
                self._fail(flight, f"{flight} was not launched: {error}")
            return
        game = self._game
        into = self._sent_into.pop(flight, None)
        if game is not None and any(
            verdict is not None and not verdict.followed
            for verdict in (
                game.live.current_verdict,
                game.live.verdict_of(into) if into is not None else None,
            )
        ):
            # Not a mission followed, or the one it was sent into is no
            # longer followed (retired by a restore, not picked up): the flight
            # launches again when the campaign's is followed. Its names, mapped
            # at send, are replaced by that launch. Not failed, so it is due
            # again; the signal ends the launch on screen.
            self._end_launch(flight)
            self._sent_as.pop(flight, None)
            self._sent_start.pop(flight, None)
            message = (
                f"{flight} spawned after the campaign's mission stopped being "
                "followed; it launches again"
            )
            log.warning("Launch: %s", message)
            self.launch_failed.emit(flight, message)
            return
        self._end_launch(flight)
        flight.launched = True
        flight.launched_at = LiveStateContext.clock().now()
        flight.live_group_name = self._sent_as.pop(flight, None)
        flight.live_status = flightstatus.start_status(
            self._sent_start.pop(flight, flight.start_type)
        )
        if flight.live_status is flightstatus.FlightStatus.IN_FLIGHT:
            flight.package.flown = True
        log.info("Launch: %s is in flight (spawn %s)", flight, spawn_id)
        # The map locks the route's pins.
        EventStream.put_nowait(GameUpdateEvents().update_flight(flight))
        self.launched.emit(flight)

    def _fail(self, flight: Flight, message: str) -> None:
        self._end_launch(flight)
        self._sent_as.pop(flight, None)
        self._sent_into.pop(flight, None)
        self._sent_start.pop(flight, None)
        self._failed.add(flight)
        log.warning("Launch failed: %s", message)
        self.launch_failed.emit(flight, message)

    def _end_launch(self, flight: Flight) -> None:
        """The flight is no longer on its way: its parking claims hold on a
        snapshot's age from now."""
        self._in_progress.discard(flight)
        model_time = LiveStateContext.clock().model_time()
        if model_time is None:
            # No mission clock (a new mission comes): the claims stay held
            # until the mission is forgotten.
            return
        self._parking.release(flight, model_time + CLAIM_AHEAD_S)

    def _forget_mission(self) -> None:
        self._mission = None
        self._ids = IdAllocator()
        self._sent_names = set()
        self._parking = ParkingClaims()
        self._told_held = set()

    def _held_names(self) -> frozenset[str]:
        """The names the companion holds in its mission, or none when it
        cannot be asked: the launch goes on, and may be refused (`409`)."""
        commands = CompanionCommands(
            liberation_install.companion_command_address(),
            liberation_install.companion_command_token(),
            timeout=HELD_TIMEOUT_S,
        )
        try:
            held = commands.held_names()
        except Exception as e:
            if not self._held_failed:
                log.warning(
                    "Launch: the companion's held group names cannot be had "
                    "(%s); choosing names from the snapshot only",
                    _text(e),
                )
            self._held_failed = True
            return frozenset()
        if self._held_failed:
            log.info("Launch: the companion's held group names can be had again")
        self._held_failed = False
        return held

    def _plan_start(
        self, game: Game, flight: Flight, snapshot: LiveSnapshot, held: frozenset[str]
    ) -> tuple[StartType, Optional[ParkingPlan]]:
        """The start type the flight is generated with, and its spots.

        A plane leaving an airfield starts as planned, anything else in the
        air. A Cold or Warm start gets its spots from the snapshot, or starts
        in the air if there are too few. Not claimed yet. (A held flight is
        never launched.)
        """
        departure = flight.departure
        if flight.unit_type.helicopter or not isinstance(departure, Airfield):
            return StartType.IN_FLIGHT, None
        start_type = flight.start_type
        if start_type not in (StartType.COLD, StartType.WARM):
            return start_type, None
        plan = plan_parking(
            departure.airport,
            flight.unit_type.dcs_unit_type,
            flight.count,
            flight.coalition.coalition_id,
            snapshot,
            self._not_spares(game) | held,
            self._parking,
        )
        if plan is None:
            log.warning(
                "%s: no parking for %d at %s; starting in the air",
                flight,
                flight.count,
                departure.name,
            )
            return StartType.IN_FLIGHT, None
        return start_type, plan

    def _not_spares(self, game: Game) -> set[str]:
        """The groups never despawned for a launch: those sent into this
        mission and every flight's live group, of both ATOs. (The names the
        companion holds are added by the caller.)"""
        names = set(self._sent_names)
        for ato in (game.blue.ato, game.red.ato):
            for package in ato.packages:
                for f in package.flights:
                    if f.live_group_name is not None:
                        names.add(f.live_group_name)
        return names

    @Slot(object)
    def _on_link_status(self, status: LinkStatus) -> None:
        was = self.receiving
        self._status = status
        if self.receiving != was:
            self.receiving_changed.emit(self.receiving)


def record_spawn(game: Game, spawn_id: str) -> None:
    """The companion accepted a spawn for the game: its live record has the id."""
    match = SPAWN_ID.fullmatch(spawn_id)
    if match is None:
        log.warning("Launch: spawn id %r is not s-<n>; not recorded", spawn_id)
        return
    game.live.spawn_asked(int(match.group(1)))


def follow_spawn(
    commands: CompanionCommands,
    spawn_id: str,
    name: str,
    warn_s: float,
    cap_s: float,
    poll_s: float,
) -> tuple[Optional[str], bool]:
    """On a worker thread: follows an accepted spawn of the group `name` to
    `spawned`, up to `cap_s` in all: through a spawn still waiting (logged after
    `warn_s`) and through errors that may pass (no answer, 5xx, 404, 408, 429).

    What went wrong, None when it is spawned, and whether the group may still
    appear in the mission: only a `failed` or `despawned` spawn is sure not to.
    """
    asked = time.monotonic()
    warned = False
    last = "waiting"
    seen: set[str] = set()
    while True:
        elapsed = time.monotonic() - asked
        left = cap_s - elapsed
        if left <= 0:
            return (
                f"spawn {spawn_id} was not confirmed within {cap_s:g} s "
                f"(last: {last}); it may still appear in the mission"
            ), True
        if not warned and elapsed >= warn_s:
            warned = True
            log.warning(
                "Launch: %r (spawn %s) not spawned after %g s (last: %s); "
                "following it up to %g s",
                name,
                spawn_id,
                warn_s,
                last,
                cap_s,
            )
        step = left if warned else min(left, warn_s - elapsed)
        try:
            commands.wait_spawned(spawn_id, limit=max(step, 0.0), poll=poll_s)
        except SpawnFailed as e:
            return _text(e), False
        except SpawnPending as e:
            last = f"still {e.last_status}"
        except Exception as e:
            if not isinstance(e, CommandError) or not _transient(e):
                return (
                    f"spawn {spawn_id} was not confirmed ({_text(e)}); "
                    "it may still appear in the mission"
                ), True
            last = _text(e)
            if last not in seen:
                seen.add(last)
                log.warning(
                    "Launch: following spawn %s of %r: %s; trying again",
                    spawn_id,
                    name,
                    last,
                )
            time.sleep(min(poll_s, max(cap_s - (time.monotonic() - asked), 0)))
        else:
            return None, False


def _reservations(
    game: Game, mission: tuple[str, int]
) -> Iterator[tuple[Flight, Reservation]]:
    """The flights of both ATOs with a reservation for the mission."""
    for ato in (game.blue.ato, game.red.ato):
        for package in ato.packages:
            for flight in package.flights:
                reservation = flight.reservation
                if reservation is not None and reservation.mission == mission:
                    yield flight, reservation


def _transient(e: CommandError) -> bool:
    """Whether following a spawn may get past the error: no answer (connect
    error, timeout), a server error, or a record the companion cannot give
    now."""
    return e.status is None or e.status >= 500 or e.status in (404, 408, 429)


def _slot_name(slot: ParkingSlot) -> str:
    """The slot's name in the airfield's parking list, or its index."""
    return slot.slot_name or f"#{slot.crossroad_idx}"


def _text(e: Exception) -> str:
    """The exception's message, or its type when it has none."""
    return str(e) or type(e).__name__
