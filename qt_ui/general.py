"""Asks the model that commands a side, and carries out its orders.

`check` is called every second for each side while a pass may run (`WarCommander`).
For a side in `CommanderMode.GENERAL` it looks what happened (`WarWatch`), carries out
an answer that has come, or asks. A side is asked when

- the commander starts: a mission is followed, or the mode is switched to it;
- something urgent happened that is not reported yet (`GeneralState.events`);
- it was not asked for `QUIET`;
- the last call failed;
- the user wants it (`ask_now`), whatever the times below say;

but not within `ASK_INTERVAL` of the last call, nor `RETRY_AFTER` of one that failed,
and never while a call is open, not even one of a mission or game that is gone. With an
empty menu it is not asked, and the next look comes after `ASK_INTERVAL`.

The report is built and the answer carried out on the GUI thread, at most one of them a
check; the request to the companion (`POST /v1/ask`) runs on a worker thread. An answer
waits for the next check, as what it changes needs the same conditions as a pass. It is
dropped when another game or mission has come, or the side has no general any more or
had none meanwhile.

When anything goes wrong, from the report to the orders, the side's fixed order stands
in (`in_command` is False, `GeneralState.failed_at` and `failure` say since when and
why) until an answer has been carried out. That is saved with the game; what is kept
here is not. Events leave `GeneralState` only with the answer to a report that had them,
so those of a call that failed, was dropped or was open when the game was saved are in
the next report.

Each call that has ended, dropped ones too, is appended to the side's log file
(`persistency.general_log_path`).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

from PySide6.QtCore import QObject, Qt, Signal, Slot

from game import Game, persistency
from game.ato.flight import Flight
from game.companionlink.commands import CompanionCommands
from game.companionlink.livestate import LiveStateContext
from game.companionlink.snapshot import LiveSnapshot
from game.settings import CommanderMode
from game.theater import Player
from game.warcommander.decide import AtoPort
from game.warcommander.general import Exchange, GeneralEvent, GeneralState
from game.warcommander.limit import mode_of
from game.warcommander.menu import Menu, MenuLine, Verb, build_menu
from game.warcommander.orders import (
    RedirectPort,
    carry_out,
    intercept,
    read_answer,
    redirect,
)
from game.warcommander.planner import Size, side_name
from game.warcommander.report import answer_schema, system_text, write_report
from game.warcommander.watch import WarWatch
from qt_ui import liberation_install
from qt_ui.models import GameModel

log = logging.getLogger(__name__)

#: Mission time between two calls of a side, at least.
ASK_INTERVAL = timedelta(minutes=2)
#: Mission time from a call that failed to the next, at least.
RETRY_AFTER = timedelta(minutes=5)
#: A side is asked after so much mission time without a call.
QUIET = timedelta(minutes=20)
#: How long the companion may take to answer, in seconds.
ANSWER_S = 30.0
#: A report, or the orders of an answer, slower than this many milliseconds is logged
#: as a warning.
SLOW_MS = 1000

_STARTS = "the commander starts"
_AGAIN = "again after a failure"


@dataclass
class _Side:
    """A side with a general, in one mission."""

    mission: tuple[str, int]
    watch: WarWatch
    #: Not asked before.
    not_before: Optional[datetime]
    #: The snapshot last looked at.
    looked: Optional[LiveSnapshot] = None
    #: Why it is to be asked though nothing happened, until an answer has come.
    wanted: Optional[str] = _STARTS


@dataclass
class _Call:
    """A question to the model, open until its answer is dealt with."""

    game: Game
    #: The mission (boot, session) followed when it was asked.
    mission: tuple[str, int]
    player: Player
    #: The side as it was asked: forgotten when its general is switched off.
    side: _Side
    menu: Menu
    exchange: Exchange
    #: What its report told, to be forgotten with the answer.
    events: list[GeneralEvent]
    stood_in: Optional[tuple[datetime, datetime]]
    #: The worker is done; the answer or the error is there.
    ended: bool = False
    raw: Any = None
    error: str = ""


class General(QObject):
    #: A Player whose call has ended, carried out or failed.
    answered = Signal(object)

    # From a worker thread: (call, the model's JSON, error or "", seconds).
    _asked = Signal(object, object, str, float)

    def __init__(
        self,
        ato_port: Callable[[Player], AtoPort],
        redirector: RedirectPort,
        parent: Optional[QObject] = None,
    ) -> None:
        """`ato_port` gives the way to change a side's ATO, `redirector` gives CAPs in
        the air new orders."""
        super().__init__(parent)
        self._ato_port = ato_port
        self._redirector = redirector
        self._game: Optional[Game] = None
        self._sides: dict[Player, _Side] = {}
        # Also those of a game or mission that is gone: one at a time a side.
        self._calls: dict[Player, _Call] = {}
        # The sides the user wants asked.
        self._by_user: set[Player] = set()
        # Queued: it is emitted on a worker thread. (PySide6 6.4's stub types
        # the connection type wrong.)
        queued = Qt.ConnectionType.QueuedConnection
        self._asked.connect(self._on_asked, queued)  # type: ignore[arg-type]

    def set_game(self, game_model: GameModel) -> None:
        """Follows the game on screen. Another game starts afresh."""
        game = game_model.game
        if game is self._game:
            return
        self._game = game
        self._sides = {}
        self._by_user = set()
        if game is None or not game.dynamic_campaign:
            return
        ours = [call.exchange for call in self._calls.values()]
        for player in (Player.RED, Player.BLUE):
            exchange = game.war.side(player).general.exchange
            if (
                exchange is not None
                and exchange.answer is None
                and not exchange.error
                and not any(exchange is e for e in ours)
            ):
                exchange.error = "the game was closed before the answer came"

    def in_command(self, player: Player) -> bool:
        """Whether the side has a general whose fixed order does not stand in."""
        game = self._game
        return (
            game is not None
            and mode_of(game, player) is CommanderMode.GENERAL
            and game.war.side(player).general.failed_at is None
        )

    def ask_now(self, player: Player) -> None:
        """Has the side asked at the next check; nothing while a call is open."""
        if player in self._calls:
            log.info(f"Commander: {_name(player)}: asked already")
            return
        self._by_user.add(player)

    def note(self, player: Player, now: datetime, text: str) -> None:
        """Something urgent that the watch does not see, for the next report; nothing
        for a side without a general."""
        game = self._game
        if game is None or mode_of(game, player) is not CommanderMode.GENERAL:
            return
        game.war.side(player).general.add_events([GeneralEvent(now, text, urgent=True)])

    def check(
        self, player: Player, now: datetime, launching: Collection[Flight]
    ) -> bool:
        """The side's look, answer or question at `now`, when a pass may run.
        `launching` holds the flights on their way into the mission. Whether a report
        was built or orders carried out, which takes time. A side without a general is
        forgotten: its next one starts afresh."""
        game = self._game
        call = self._calls.get(player)
        if call is not None and call.ended:
            why = self._why_drop(call)
            if why is not None:
                self._drop(call, why)
                call = None
        if game is None or mode_of(game, player) is not CommanderMode.GENERAL:
            self._sides.pop(player, None)
            self._by_user.discard(player)
            return False
        mission = game.live.current
        snapshot = LiveStateContext.get()
        if (
            mission is None
            or snapshot is None
            or (snapshot.boot, snapshot.session) != mission
        ):
            return False
        state = game.war.side(player).general
        side = self._sides.get(player)
        if side is None or side.mission != mission:
            side = _Side(mission, WarWatch(player), _not_before(state, now))
            self._sides[player] = side
        if snapshot is not side.looked:
            side.looked = snapshot
            try:
                state.add_events(side.watch.look(game, now, snapshot))
            except Exception:
                log.exception(f"Commander: {_name(player)}: the look failed")
        if call is not None:
            return call.ended and self._end(call, side, now, snapshot, launching)
        reason = self._why_ask(player, side, state, now)
        if reason is None:
            return False
        self._ask(game, player, side, now, snapshot, launching, reason)
        return True

    def _why_ask(
        self, player: Player, side: _Side, state: GeneralState, now: datetime
    ) -> Optional[str]:
        if player in self._by_user:
            return "asked for by the user"
        if side.not_before is not None and now < side.not_before:
            return None
        urgent = [event.text for event in state.events if event.urgent]
        if urgent:
            more = len(urgent) - 1
            return urgent[0] + (f" and {more} more" if more else "")
        if side.wanted is not None:
            return side.wanted
        if state.asked_at is not None and now >= state.asked_at + QUIET:
            return f"nothing for {QUIET.total_seconds() / 60:.0f} minutes"
        return None

    def _ask(
        self,
        game: Game,
        player: Player,
        side: _Side,
        now: datetime,
        snapshot: LiveSnapshot,
        launching: Collection[Flight],
        reason: str,
    ) -> None:
        """Builds the report and sends it."""
        self._by_user.discard(player)
        state = game.war.side(player).general
        started = time.perf_counter()
        try:
            tracker = side.watch.tracker
            menu = build_menu(game, player, now, launching, tracker.raids, snapshot)
            if not menu.lines:
                side.not_before = now + ASK_INTERVAL
                log.info(
                    f"Commander: {_name(player)}: not asked ({reason}): "
                    "nothing can be ordered"
                )
                return
            report = write_report(game, player, now, menu, snapshot, launching, tracker)
            system, schema = system_text(), answer_schema(menu)
        except Exception as e:
            log.exception(f"Commander: {_name(player)}: the report failed")
            self._fail(player, side, state, now, f"the report failed: {_text(e)}")
            return
        _warn_if_slow(player, "the report", started)
        side.not_before = now + ASK_INTERVAL
        state.asked_at = now
        state.exchange = Exchange(now, reason, report, None, "", [], 0.0)
        call = _Call(
            game,
            side.mission,
            player,
            side,
            menu,
            state.exchange,
            list(state.events),
            state.stood_in,
        )
        self._calls[player] = call
        threading.Thread(
            target=self._send,
            args=(
                call,
                liberation_install.companion_command_address(),
                liberation_install.companion_command_token(),
                system,
                report,
                schema,
            ),
            name=f"ask {_name(player)}",
            daemon=True,
        ).start()

    def _send(
        self,
        call: _Call,
        address: str,
        token: str,
        system: str,
        report: str,
        schema: dict[str, Any],
    ) -> None:
        """On a worker thread: asks the companion."""
        started = time.perf_counter()
        raw: Any = None
        error = ""
        try:
            commands = CompanionCommands(address, token, timeout=ANSWER_S)
            raw = commands.ask(system, report, schema)
        except Exception as e:
            error = _text(e)
        self._asked.emit(call, raw, error, time.perf_counter() - started)

    @Slot(object, object, str, float)
    def _on_asked(self, call: _Call, raw: Any, error: str, seconds: float) -> None:
        """Keeps the answer for the next check, or drops it."""
        call.ended = True
        call.raw = raw
        call.error = error
        call.exchange.seconds = seconds
        why = self._why_drop(call)
        if why is not None:
            self._drop(call, why)

    def _why_drop(self, call: _Call) -> Optional[str]:
        """Why the call's answer does not count, None when it does."""
        if call.game is not self._game:
            return "its game was closed"
        if mode_of(call.game, call.player) is not CommanderMode.GENERAL:
            return "the general was switched off"
        # None while the link is lost; the mission may come back.
        current = call.game.live.current
        if current is not None and current != call.mission:
            return "its mission is not followed any more"
        if self._sides.get(call.player) is not call.side:
            return "the general started afresh meanwhile"
        return None

    def _drop(self, call: _Call, why: str) -> None:
        del self._calls[call.player]
        call.exchange.error = f"dropped: {why}"
        _write_log(call)
        log.info(f"Commander: {_name(call.player)}: an answer was dropped: {why}")

    def _end(
        self,
        call: _Call,
        side: _Side,
        now: datetime,
        snapshot: LiveSnapshot,
        launching: Collection[Flight],
    ) -> bool:
        """Carries out the call's answer, or has the fixed order stand in. Whether
        there was an answer to carry out."""
        player = call.player
        del self._calls[player]
        state = call.game.war.side(player).general
        exchange = call.exchange
        if call.error:
            exchange.error = call.error
            _write_log(call)
            self._fail(player, side, state, now, exchange.error)
            return False
        ato = self._ato_port(player)

        def act(line: MenuLine, size: Size) -> str:
            raids = side.watch.tracker.raids
            if line.verb in (Verb.REDIRECT_RAID, Verb.REDIRECT_CAP):
                port = self._redirector
                return redirect(
                    call.game, player, now, line, snapshot, ato, raids, port
                )
            if line.verb is not Verb.INTERCEPT or line.raid is None:
                raise ValueError(f"no order for {line.verb.name}")
            return intercept(call.game, player, now, line.raid, size, ato, raids)

        started = time.perf_counter()
        try:
            answer = read_answer(call.raw)
        except ValueError as e:
            exchange.error = f"the answer cannot be used: {_text(e)}"
            _write_log(call)
            self._fail(player, side, state, now, exchange.error)
            return False
        try:
            results = carry_out(
                call.game,
                player,
                now,
                call.menu,
                answer,
                ato,
                launching,
                act,
            )
        except Exception as e:
            log.exception(f"Commander: {_name(player)}: carrying out failed")
            exchange.error = f"its orders could not be carried out: {_text(e)}"
            _write_log(call)
            self._fail(player, side, state, now, exchange.error)
            return True
        _warn_if_slow(player, "carrying out the orders", started)

        side.wanted = None
        exchange.answer = answer
        exchange.results = results
        _write_log(call)
        state.plan = answer.plan
        state.results = results
        state.events = [
            event for event in state.events if not any(event is e for e in call.events)
        ]
        if state.stood_in is call.stood_in:
            state.stood_in = None
        refused = sum(
            ": refused, " in result or result.endswith(": not on the menu")
            for result in results
        )
        log.info(
            f"Commander: {_name(player)} ({exchange.reason}): "
            f"{len(call.menu.lines)} menu lines, {exchange.seconds:.1f} s, "
            f"{len(results) - refused} orders done, {refused} refused"
        )
        if state.failed_at is not None:
            state.stood_in = state.failed_at, now
            state.failed_at = None
            state.failure = ""
            log.info(f"Commander: {_name(player)} is in command again")
        self.answered.emit(player)
        return True

    def _fail(
        self,
        player: Player,
        side: _Side,
        state: GeneralState,
        now: datetime,
        why: str,
    ) -> None:
        """The fixed order stands in, or goes on doing so."""
        side.not_before = now + RETRY_AFTER
        side.wanted = _AGAIN
        if state.failed_at is None:
            state.failed_at = now
        state.failure = why
        log.warning(f"Commander: {_name(player)}: the fixed order stands in: {why}")
        self.answered.emit(player)


def _not_before(state: GeneralState, now: datetime) -> Optional[datetime]:
    """When the side may be asked first, after a load or a change of mode or
    mission."""
    if state.asked_at is None or state.asked_at > now:
        return None
    wait = ASK_INTERVAL if state.failed_at is None else RETRY_AFTER
    return state.asked_at + wait


def _write_log(call: _Call) -> None:
    """Appends the call to the side's log file; one that cannot be written is only
    a warning."""
    try:
        path = persistency.general_log_path(call.game, call.player)
        with path.open("a", encoding="utf-8", errors="replace") as f:
            f.write(f"{'=' * 72}\n{call.exchange.text()}\n")
    except OSError as e:
        log.warning(f"Commander: {_name(call.player)}: its log was not written: {e}")


def _name(player: Player) -> str:
    return f"{side_name(player)} general"


def _text(error: Exception) -> str:
    """The error in one line."""
    return " ".join(str(error).split()) or type(error).__name__


def _warn_if_slow(player: Player, what: str, started: float) -> None:
    ms = (time.perf_counter() - started) * 1000
    if ms > SLOW_MS:
        log.warning(f"Commander: {_name(player)}: {what} took {ms:.0f} ms")
