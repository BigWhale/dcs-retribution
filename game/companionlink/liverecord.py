"""A dynamic campaign's live record: which live mission is its own, and the
event log entries waiting for it.

Begin Campaign's mission carries a hidden marker static named
`MARKER_PREFIX + uuid`, a new uuid per written mission. The first snapshot of
a mission (a `boot`/`session` pair) decides it: the campaign's own when it
names the static of the uuid written last, someone else's otherwise. Only
the campaign's own mission is followed; entries of the event log wait until
their mission is decided, and only the accepted mission's are applied.

The record keeps the newest snapshot of the campaign's own mission under the
name map's uuid as its tick (compressed), so the tick and the name map always
belong to the same mission; a restored mission is written from it.

The names of the units a capture deleted, and of supply convoys that are to leave the
mission (`deleted_units`), are saved too, until another mission's name map replaces
theirs.

The campaign's mission loaded again from its start (a new `boot`/`session`
pair with a marker already followed: DCS restarted with the file) is not
followed; the dead would live again in DCS.

The record is saved with the game: its campaign's uuid (`campaign`, made
with the record), the marker, the name map, the verdicts, the log cursor,
the names already counted dead (with their killers) or seen landing or in the
air, the tick (a save from before the tick loads with none), where the save
stood (`saved_at`), the highest spawn asked, the reason a picked-up mission was
held (a mismatch) and the newest mission file written. The current mission is
not saved: a
reloaded game follows none until a snapshot decides one, as after a lost
link. Entries held for a mission not yet decided are not saved; the link
reads them again from the cursor.

Planning (creating and editing packages and flights) is open only once the
campaign's own mission is followed (`planning_open`): closed after a load
and whenever a new mission is about to be written (Begin, Continue), opened
by the first snapshot of the campaign's own mission decided since. Once
open it stays open for the session: a lost link does not close it. Not saved.

Whether this load has followed the campaign's own mission or written a new
one (`followed_since_load`): set when the campaign's own mission is followed
(not while a picked-up mission is checked) or a new marker is made (Begin,
Continue). The quit autosave and the first cursor's are skipped without it,
so a save opened while nothing of the campaign runs does not overwrite the
autosave. Not saved: a loaded game starts without it.

Begin and Continue write under a new marker inside `writing`: a write that
fails puts the record back exactly as it was (the marker, the written name
map, a pick-up's check, planning, `followed_since_load`, the damage).

A restore keeps the ground units and statics of the restored mission to be
damaged again (`damage`); the first snapshot of the campaign's own mission
followed takes it (`take_damage`), so it is sent once. A new marker clears
it. Not saved: a Retribution restarted before the restored mission is
followed brings no damage back, and a save loaded later never sends it.

A loaded game awaits a pick-up check (`pick_up`) before it follows anything:
its saved verdicts may name a mission that has moved on without it. Until the
check decides, no entry is handed out and no snapshot kept. The check picks
the running mission up when it is the save's own (`PickUpKind.SAME`: the
mission followed at the save, or the one written last and never followed),
however long after the save; the file of the save's mission loaded again
from its start (`LOADED_AGAIN`) or anything else (`DIFFERENT`) is not picked
up. Whatever it decides, every other mission the save knows, the save's own
included, is not followed any more (`MOVED_ON`), so none of their entries is
applied. A picked-up mission's entries since the save are handed out while
its check runs (`checking`), but it is not followed (no launch, no tick,
planning locked) until `end_check`, which follows it or, on a mismatch,
makes it `MOVED_ON` too. `checking` is not saved, nor how many entries were
handed out while it ran (`replayed`).

A loaded save that followed a mission at the save has its crashed-mission
check open (`replay_due`) until it decides. The save's own mission ended
without it (`replay_crashed`: the companion's hello or the pick-up shows
another mission, or Continue is clicked first): unless a later mission of the
campaign replaced it (the save index's `superseded`), it gets the replay-only
verdict `REPLAY`, whose entries are handed out as a followed mission's, even
while the pick-up is awaited, but whose snapshots are not kept and into which
nothing is launched; `pick_up` leaves it as it is, `retire` makes it
`FOREIGN`. Replaced, it is `MOVED_ON` and its entries are dropped, even
while the pick-up is awaited. A pick-up of the running mission (`SAME`)
closes the check: the pick-up replays the save's mission itself. The
replay's drain ends once the log was read up to the companion's `lastSeq`
(unknown: once a batch was read after the replay began) and no entry of it
is held (`replaying` until then). None of this is saved.
"""

from __future__ import annotations

import logging
import uuid as uuidlib
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Optional, TYPE_CHECKING

from game.companionlink.damage import DamageEntry
from game.companionlink.eventlog import EventBatch, LogEntry
from game.companionlink.linkstatus import LinkStatus
from game.companionlink.liveunitmap import LiveUnitMap
from game.companionlink.snapshot import LiveSnapshot, parse_snapshot

if TYPE_CHECKING:
    # Not at run time: the game loads without httpx.
    from game.companionlink.commands import SpawnsView
    from game.companionlink.taxiin import Arrival

log = logging.getLogger("game.companionlink")

#: The marker static's name, before the uuid of the mission written.
MARKER_PREFIX = "dcs-companion-mission|"
#: The most missions whose verdicts are kept: the newest, the current one
#: always. An older mission's entries are far behind the cursor.
VERDICTS_KEPT = 64


class MissionVerdict(Enum):
    OWN = "own"
    #: The campaign's own mission, loaded again from its start (a DCS restart
    #: with its file): units killed earlier are alive again in DCS. Not
    #: followed; Continue loads it as it stood.
    OWN_AGAIN = "own again"
    #: A mission the save knew that a loaded save's pick-up did not pick up
    #: (another one ran, or the check found a mismatch). Not followed.
    MOVED_ON = "moved on"
    #: The save's own mission, ended without it and not replaced: its
    #: entries are handed out, but it is not followed (no snapshot kept,
    #: nothing launched).
    REPLAY = "replay"
    FOREIGN = "foreign"
    #: A mission that ran and ended while this load saw none of it (between
    #: the save and the load): an entry of a decided mission comes after its
    #: entries. Another mission; its entries are dropped, also while a pick-up
    #: is awaited.
    UNSEEN = "ended unseen"

    @property
    def followed(self) -> bool:
        """Whether a mission of this verdict is followed: its snapshots kept,
        its entries applied, flights launched into it."""
        return self in _FOLLOWED

    @property
    def handed_out(self) -> bool:
        """Whether a mission of this verdict has its entries handed out."""
        return self in _HANDED_OUT


_FOLLOWED = (MissionVerdict.OWN,)
_HANDED_OUT = (MissionVerdict.OWN, MissionVerdict.REPLAY)


@dataclass
class _Replay:
    """The drain of a crashed mission's replay."""

    mission: tuple[str, int]
    #: The event log's last seq at the hello; None when it gave none.
    through: Optional[int]
    #: The entries handed out.
    count: int = 0
    #: A batch of the log was read since the replay began.
    read: bool = False


@dataclass(frozen=True)
class SavedAt:
    """Where a save stood, for the pick-up check of a loaded game."""

    #: The mission (boot, session) followed at the save; None when none was.
    mission: Optional[tuple[str, int]]
    #: Its model time at the save; None when none was followed or the clock
    #: had no sample.
    model_time: Optional[float]
    #: The highest spawn id number asked for (`s-N` is N); None before the
    #: first.
    spawn: Optional[int]


class PickUpKind(Enum):
    """What the running mission is to a loaded save."""

    #: The save's own mission: picked up.
    SAME = "same"
    #: The save's mission file loaded again from its start (a new session).
    LOADED_AGAIN = "loaded again"
    #: Any other mission.
    DIFFERENT = "different"


@dataclass(frozen=True)
class PickUp:
    """What the pick-up check made of the running mission."""

    #: Whether it decided: False when the companion's spawns describe another
    #: mission than the snapshot (the check waits for the next snapshot).
    decided: bool
    #: What the running mission is; None when nothing was decided.
    kind: Optional[PickUpKind]
    #: The running mission's model time past the save's; 0 unless picked up.
    seconds: float

    @property
    def picked(self) -> bool:
        """Whether the running mission is picked up."""
        return self.kind is PickUpKind.SAME


@dataclass(frozen=True)
class LiveTick:
    """The newest snapshot of the campaign's own mission, kept compressed."""

    boot: str
    session: int
    minute: int
    model_time: float
    abs_time: datetime
    #: The snapshot's envelope, zlib-compressed.
    packed: bytes = field(repr=False)

    def snapshot(self) -> LiveSnapshot:
        """The snapshot, parsed again from its envelope."""
        return parse_snapshot(zlib.decompress(self.packed).decode("utf-8"))


class LiveRecord:
    def __init__(self) -> None:
        #: The campaign's uuid, made with the record.
        self.campaign = str(uuidlib.uuid4())
        #: The uuid of the mission written last.
        self.marker: Optional[str] = None
        #: The name map of the mission written last.
        self.written_map: Optional[LiveUnitMap] = None
        #: The name map losses are debriefed against.
        self.name_map = LiveUnitMap()
        #: The uuid `name_map` belongs to.
        self.map_marker: Optional[str] = None
        #: The missions decided, oldest first, at most `VERDICTS_KEPT`:
        #: (boot, session) -> (verdict, its uuid).
        self.verdicts: dict[tuple[str, int], tuple[MissionVerdict, Optional[str]]] = {}
        #: The mission the newest snapshot came from; None while the link is
        #: lost or stale.
        self.current: Optional[tuple[str, int]] = None
        #: The newest seq of the event log dealt with.
        self.cursor: Optional[int] = None
        #: Unit names already counted dead.
        self.dead: set[str] = set()
        #: Who killed a dead unit, where the event log says it: its name -> its
        #: killer's unit name.
        self.killers: dict[str, str] = {}
        #: Aircraft names last seen landing.
        self.landed: set[str] = set()
        #: Aircraft names a followed snapshot has had in the air.
        self.flown: set[str] = set()
        #: The mission's planes in the air, and those landed until they have parked, by
        #: their names (`taxiin.follow_landings`).
        self.arrivals: dict[str, Arrival] = {}
        #: Airfields whose runway this mission destroyed (an airfield's death)
        #: -> the mission time until which it is closed
        #: (`flightstatus.runway_destroyed`).
        self.cratered: dict[str, datetime] = {}
        #: Scenery zones in which a new building stands on the rubble in this mission:
        #: only its death counts there, not those of the map's objects.
        self.rebuilt: set[str] = set()
        #: Units of `name_map` a capture deleted from the campaign: their groups
        #: are to leave the mission too (`game.companionlink.captures`).
        self.deleted_units: set[str] = set()
        #: The newest snapshot of the mission `name_map` belongs to.
        self.tick: Optional[LiveTick] = None
        #: Where the newest save stood.
        self.saved_at = SavedAt(None, None, None)
        #: The highest spawn id number asked for; None before the first.
        self.last_spawn: Optional[int] = None
        #: Why the running mission the pick-up check held was not followed
        #: (a mismatch); None after any other decision.
        self.moved_on_reason: Optional[str] = None
        #: The file name of the newest mission written.
        self.mission_file: Optional[str] = None
        #: A loaded game: nothing is followed until the pick-up check decides.
        self.awaiting_pickup = False
        #: The campaign's own mission has been followed since the load or
        #: since the newest mission was written: planning is open.
        self.planning_open = True
        #: The campaign's own mission has been followed, or a new mission
        #: written, since the load.
        self.followed_since_load = False
        #: The restored mission's ground units and statics to be damaged
        #: again, sent once it is followed (`take_damage`).
        self.damage: list[DamageEntry] = []
        # The pick-up of this load refused the running mission.
        self._pickup_refused = False
        # The picked-up mission being checked.
        self._checked: Optional[tuple[str, int]] = None
        #: The entries handed out while the newest pick-up's check ran.
        self.replayed = 0
        # The crashed-mission check is open: a loaded save that followed a
        # mission at the save, not decided, replayed or picked up yet.
        self._crash_open = False
        # The save's mission the crashed-mission check of this load decided
        # (replayed or dropped); None before.
        self._crashed: Optional[tuple[str, int]] = None
        # The crashed mission's replay while it drains.
        self._replay: Optional[_Replay] = None
        # The highest seq of the event log read (`receive`).
        self._read_to: Optional[int] = None
        self._pending: list[LogEntry] = []
        self._told_no_marker = False

    def __getstate__(self) -> dict[str, Any]:
        state = self.__dict__.copy()
        del state["current"]
        del state["awaiting_pickup"]
        del state["planning_open"]
        del state["followed_since_load"]
        del state["damage"]
        del state["_pickup_refused"]
        del state["_checked"]
        del state["replayed"]
        del state["_crash_open"]
        del state["_crashed"]
        del state["_replay"]
        del state["_read_to"]
        del state["_pending"]
        del state["_told_no_marker"]
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        state.setdefault("tick", None)  # a save from before the tick
        self.__dict__.update(state)
        self.current = None
        self.awaiting_pickup = True
        self.planning_open = False
        self.followed_since_load = False
        self.damage = []
        self._pickup_refused = False
        self._checked = None
        self.replayed = 0
        self._crash_open = self.saved_at.mission is not None
        self._crashed = None
        self._replay = None
        self._read_to = None
        self._pending = []
        self._told_no_marker = False

    def new_marker(self) -> str:
        """A fresh uuid for the mission about to be written; planning closes
        until that mission is followed, no damage waits for it, no picked-up
        mission is checked any more, and this load counts as having followed
        the campaign (`followed_since_load`)."""
        self.marker = str(uuidlib.uuid4())
        self.written_map = None
        self._checked = None
        self.planning_open = False
        self.followed_since_load = True
        self.damage = []
        return self.marker

    @contextmanager
    def writing(self) -> Iterator[str]:
        """A new marker (`new_marker`) for the mission written inside the
        block; when the block raises, the record is put back exactly as it
        was (the marker, the written name map, the check running, planning,
        `followed_since_load` and the damage) and the error goes on."""
        before = (
            self.marker,
            self.written_map,
            self._checked,
            self.planning_open,
            self.followed_since_load,
            self.damage,
        )
        try:
            yield self.new_marker()
        except BaseException:
            (
                self.marker,
                self.written_map,
                self._checked,
                self.planning_open,
                self.followed_since_load,
                self.damage,
            ) = before
            raise

    def take_damage(self) -> list[DamageEntry]:
        """The damage list, emptied: it is sent once."""
        damage, self.damage = self.damage, []
        return damage

    def written(self, name_map: LiveUnitMap) -> None:
        """The name map of the mission written under `marker`."""
        self.written_map = name_map

    def decide(self, snapshot: LiveSnapshot) -> MissionVerdict:
        """The verdict on the snapshot's mission, which becomes the current
        one; a mission is decided once, by its first snapshot. Planning opens
        when the campaign's own mission is followed."""
        verdict = self._decide(snapshot)
        self._note_followed()
        return verdict

    def _note_followed(self) -> None:
        """Planning opens, and this load has followed the campaign, when its
        own mission is followed."""
        if self.following_own_mission:
            self.planning_open = True
            self.followed_since_load = True

    def _decide(self, snapshot: LiveSnapshot) -> MissionVerdict:
        pair = (snapshot.boot, snapshot.session)
        self.current = pair
        known = self.verdicts.get(pair)
        if known is not None:
            return known[0]
        verdict: MissionVerdict
        uuid: Optional[str] = None
        if self.marker is None:
            if not self._told_no_marker:
                log.warning(
                    "Live losses: this save has no mission marker; "
                    "start a new dynamic campaign"
                )
                self._told_no_marker = True
            verdict = MissionVerdict.FOREIGN
        elif MARKER_PREFIX + self.marker in snapshot.names:
            uuid = self.marker
            # The name map's uuid is the marker of the mission followed last.
            if uuid == self.map_marker:
                verdict = MissionVerdict.OWN_AGAIN
                log.warning(
                    "Live losses: the campaign's mission was loaded again from "
                    "its start (boot %s, session %d); not followed",
                    *pair,
                )
            else:
                verdict = MissionVerdict.OWN
                log.info(
                    "Live losses: the campaign's mission is running "
                    "(boot %s, session %d)",
                    *pair,
                )
            if uuid != self.map_marker:
                self.name_map = (
                    self.written_map if self.written_map is not None else LiveUnitMap()
                )
                self.map_marker = uuid
                self.dead.clear()
                self.killers.clear()
                self.landed.clear()
                self.flown.clear()
                self.arrivals.clear()
                self.cratered.clear()
                self.rebuilt.clear()
                self.deleted_units.clear()
                # The old map's tick goes with it: the new mission's first
                # snapshot that can be kept is the tick again.
                self.tick = None
        else:
            verdict = MissionVerdict.FOREIGN
            log.info(
                "Live losses: boot %s, session %d is not this campaign's mission",
                *pair,
            )
        self.verdicts[pair] = (verdict, uuid)
        self._forget_old_verdicts()
        return verdict

    def keep(self, snapshot: LiveSnapshot) -> bool:
        """Keeps the snapshot as the tick when its mission is followed under
        the name map's uuid, no pick-up is awaited or checked, it has its
        absolute time and its envelope, and it is later in mission time than
        the tick held; whether it did."""
        if self.awaiting_pickup or self.checking:
            return False
        known = self.verdicts.get((snapshot.boot, snapshot.session))
        if known is None:
            return False
        verdict, uuid = known
        if not verdict.followed or uuid != self.map_marker:
            return False
        if snapshot.abs_time is None or not snapshot.packed:
            return False
        if self.tick is not None and snapshot.abs_time <= self.tick.abs_time:
            return False
        self.tick = LiveTick(
            boot=snapshot.boot,
            session=snapshot.session,
            minute=snapshot.minute,
            model_time=snapshot.model_time,
            abs_time=snapshot.abs_time,
            packed=snapshot.packed,
        )
        return True

    def retire(self) -> None:
        """The campaign's missions decided so far are no longer its own: a
        restored mission replaces them. Each becomes another mission (its
        uuid kept), so none is followed or launched into again and their
        entries are dropped; the restored mission's first snapshot is decided
        the campaign's own by its new marker. A crashed mission replayed is
        retired too, and the crashed-mission check closes: the restored
        mission was written from what it left."""
        self._crash_open = False
        self._replay = None
        for pair, (verdict, uuid) in self.verdicts.items():
            if verdict.handed_out:
                self.verdicts[pair] = (MissionVerdict.FOREIGN, uuid)

    def forget_units(self, names: Iterable[str]) -> None:
        """New aircraft of these names are spawned: what is known of earlier ones
        (a flight removed from the mission frees its names) is not theirs."""
        names = set(names)
        for known in (self.dead, self.landed, self.flown):
            known.difference_update(names)
        for name in names:
            self.killers.pop(name, None)

    def spawn_asked(self, number: int) -> None:
        """The companion gave the spawn id `s-<number>`; the highest is kept."""
        if self.last_spawn is None or number > self.last_spawn:
            self.last_spawn = number

    def mark_saved(self, model_time: Optional[float]) -> None:
        """The game is about to be saved, the mission clock at `model_time`
        (None without a sample): records where the save stands. Not while a
        pick-up is awaited or checked, or after one refused the running
        mission in this load: the save keeps where it stood, so loading it
        again gives the same answer."""
        if self.awaiting_pickup or self.checking or self._pickup_refused:
            return
        following = self.following_own_mission
        self.saved_at = SavedAt(
            self.current if following else None,
            model_time if following else None,
            self.last_spawn,
        )

    def pick_up(self, snapshot: LiveSnapshot, view: SpawnsView) -> PickUp:
        """The pick-up check of a loaded game, on the running mission's
        snapshot and the companion's view of its spawns.

        `SAME` when the running mission is the save's own: the mission
        followed at the save, under the name map's marker, its time past the
        save's model time (a save made while the link was lost: the mission
        it holds followed, its time past the tick's, else from 0); or the
        mission written last and never followed, its clock counting from 0. No time limit, and spawns the save does
        not know are left to the check after the replay. `LOADED_AGAIN` when
        it carries the name map's marker in another session, `DIFFERENT`
        otherwise. A view of another mission than the snapshot's decides
        nothing.

        Once decided, the gate is off and every mission the save knows other
        than a picked-up one is `MOVED_ON`, the save's own included, so
        their held entries are dropped, but for the crashed mission this
        load replays (`replay_crashed`); a running mission it does not know
        is left to `decide`. The save's own picked up is `OWN` again under
        the name map's marker, the one written and never followed is left to
        `decide`; either is checked (`checking`) until `end_check`.
        """
        pair = (snapshot.boot, snapshot.session)
        if (view.boot, view.session) != pair:
            return PickUp(False, None, 0.0)
        saved = self.saved_at
        # It carries the marker of the mission the name map belongs to.
        map_marked = (
            self.map_marker is not None
            and MARKER_PREFIX + self.map_marker in snapshot.names
        )
        kind: PickUpKind
        seconds = 0.0
        # The picked-up mission's verdict: OWN under the name map's marker,
        # or (written, never followed) left to `decide`.
        own: Optional[tuple[MissionVerdict, Optional[str]]] = None
        known = self.verdicts.get(pair)
        if map_marked and (
            saved.mission == pair
            # Saved while the link was lost: the mission followed is the one
            # the save holds followed.
            or (saved.mission is None and known is not None and known[0].followed)
        ):
            kind = PickUpKind.SAME
            base = saved.model_time
            if base is None:
                base = self.tick.model_time if self.tick is not None else 0.0
            seconds = max(0.0, view.model_time - base)
            own = (MissionVerdict.OWN, self.map_marker)
        elif (
            self.marker is not None
            and self.marker != self.map_marker
            and MARKER_PREFIX + self.marker in snapshot.names
        ):
            kind = PickUpKind.SAME
            seconds = max(0.0, view.model_time)
        elif map_marked:
            kind = PickUpKind.LOADED_AGAIN
        else:
            kind = PickUpKind.DIFFERENT
        self.awaiting_pickup = False
        self.moved_on_reason = None
        for mission, (verdict, uuid) in self.verdicts.items():
            if verdict is MissionVerdict.REPLAY and mission == self._crashed:
                continue
            self.verdicts[mission] = (MissionVerdict.MOVED_ON, uuid)
        if kind is PickUpKind.SAME:
            if own is not None:
                self.verdicts[pair] = own
            else:
                self.verdicts.pop(pair, None)
            # The pick-up replays the save's mission itself.
            self._crash_open = False
            if self._replay is not None and self._replay.mission == pair:
                # The mission replayed runs after all: the pick-up follows it.
                self._log_replayed(self._replay)
                self._replay = None
            self._checked = pair
            self.replayed = 0
            log.info(
                "Pick-up: checking boot %s session %d, %.0f s after the save",
                *pair,
                seconds,
            )
        else:
            self._pickup_refused = True
            if kind is PickUpKind.LOADED_AGAIN:
                log.info("Pick-up: the campaign's mission was loaded again")
            else:
                log.info("Pick-up: another mission is running")
        return PickUp(True, kind, seconds)

    def end_check(self, mismatch: Optional[str]) -> None:
        """The check of a picked-up mission ends: it is followed, or, with a
        mismatch (the status line's words), `MOVED_ON` with that reason and
        the save keeps where it stood."""
        checked, self._checked = self._checked, None
        if mismatch is not None:
            self._pickup_refused = True
            self.moved_on_reason = mismatch
            known = self.verdicts.get(checked) if checked is not None else None
            if checked is not None and known is not None:
                self.verdicts[checked] = (MissionVerdict.MOVED_ON, known[1])
        else:
            self._note_followed()

    @property
    def replay_due(self) -> bool:
        """The crashed-mission check of this load is open: a loaded save that
        followed a mission at the save, its check not decided, the running
        mission not picked up, no mission written since."""
        return self._crash_open and self.saved_at.mission is not None

    def replay_crashed(self, superseded: bool, through: Optional[int] = None) -> bool:
        """The save's mission (`saved_at.mission`) ended without it: the
        companion's hello or the pick-up shows another mission, or Continue
        writes before anything showed it running. Not replaced by a later
        mission (`superseded` False), it is replayed (`REPLAY`): its entries
        are handed out until the log, read up to `through` (the companion's
        `lastSeq`; unknown: a batch read), holds none of it any more;
        replaced, it is `MOVED_ON` and its entries are dropped. Decided once
        per load, only while `replay_due`; whether a replay started."""
        mission = self.saved_at.mission
        if not self.replay_due or mission is None:
            return False
        self._crash_open = False
        self._crashed = mission
        known = self.verdicts.get(mission)
        uuid = known[1] if known is not None else self.map_marker
        if superseded:
            self.verdicts[mission] = (MissionVerdict.MOVED_ON, uuid)
            log.info(
                "Pick-up: crashed mission boot %s session %d superseded, "
                "entries dropped",
                *mission,
            )
            return False
        self.verdicts[mission] = (MissionVerdict.REPLAY, uuid)
        self._replay = _Replay(mission, through)
        self._end_replay_when_drained()
        return True

    @property
    def replaying(self) -> bool:
        """A crashed mission's replay drains: the log was not read up to the
        companion's `lastSeq` yet (unknown: no batch read since it began), or
        an entry of it is held."""
        return self._replay is not None

    def _end_replay_when_drained(self) -> None:
        """Ends the replay's drain, logging how many entries it handed out,
        once the log was read up to its `through` (unknown: once a batch was
        read since it began) and none of it is held."""
        replay = self._replay
        if replay is None:
            return
        if replay.through is None:
            if not replay.read:
                return
        else:
            read = [s for s in (self.cursor, self._read_to) if s is not None]
            if not read or max(read) < replay.through:
                return
        if any(e.mission == replay.mission for e in self._pending):
            return
        self._replay = None
        self._log_replayed(replay)

    @staticmethod
    def _log_replayed(replay: _Replay) -> None:
        log.info(
            "Pick-up: crashed mission boot %s session %d: %d entries replayed",
            *replay.mission,
            replay.count,
        )

    def end_pickup(self) -> None:
        """Continue loads the campaign's mission: no pick-up is awaited any
        more, and the next save records where it stands again. Decides
        nothing; the crashed-mission check closes."""
        self._crash_open = False
        self.awaiting_pickup = False
        self._checked = None
        self._pickup_refused = False

    def _forget_old_verdicts(self) -> None:
        """Drops the oldest verdicts past `VERDICTS_KEPT`, never the current
        mission's."""
        excess = len(self.verdicts) - VERDICTS_KEPT
        if excess <= 0:
            return
        old = [p for p in self.verdicts if p != self.current][:excess]
        for pair in old:
            del self.verdicts[pair]

    def lose(self) -> None:
        """The link is lost or stale: no mission is current. Verdicts stay."""
        self.current = None

    def verdict_of(self, mission: tuple[str, int]) -> Optional[MissionVerdict]:
        """The verdict on the mission (boot, session); None when it is not
        decided (or long forgotten)."""
        known = self.verdicts.get(mission)
        return known[0] if known is not None else None

    @property
    def current_verdict(self) -> Optional[MissionVerdict]:
        """The current mission's verdict; None when there is none."""
        if self.current is None:
            return None
        return self.verdict_of(self.current)

    @property
    def checking(self) -> bool:
        """A picked-up mission is checked: its entries are handed out, but it
        is not followed until `end_check`. Not saved."""
        return self._checked is not None

    @property
    def following_own_mission(self) -> bool:
        """The current mission is the campaign's own, followed; never while a
        pick-up is awaited or checked."""
        verdict = self.current_verdict
        return (
            not self.awaiting_pickup
            and not self.checking
            and verdict is not None
            and verdict.followed
        )

    @property
    def has_held(self) -> bool:
        """Entries are held: waiting for their mission's verdict or for
        `ready`."""
        return bool(self._pending)

    def receive(self, batch: EventBatch) -> None:
        """Holds a batch's entries until their mission is decided.

        An empty batch starts the cursor at its `through` when there is none
        yet; entries at or below the cursor were dealt with already.
        """
        if self._read_to is None or batch.through > self._read_to:
            self._read_to = batch.through
        if self._replay is not None:
            self._replay.read = True
        if not batch.entries:
            if self.cursor is None:
                self.cursor = batch.through
            self._end_replay_when_drained()
            return
        held = {e.seq for e in self._pending}
        for e in batch.entries:
            if (self.cursor is None or e.seq > self.cursor) and e.seq not in held:
                self._pending.append(e)
                held.add(e.seq)
        self._pending.sort(key=lambda e: e.seq)
        self._end_replay_when_drained()

    def ready(self, limit: Optional[int] = None) -> list[LogEntry]:
        """The held entries of the accepted mission, oldest first, at most
        `limit` of them; while a pick-up is awaited, only those of the
        crashed mission this load decided (replayed or dropped), stopping
        at any other.

        Stops at the first entry of a mission not yet decided, unless an entry
        of a decided mission comes after it: that mission ended unseen and is
        another mission (`_ended_unseen`), dropped even while a pick-up is
        awaited. Entries of a
        mission decided against, or of one of the campaign's earlier missions,
        are dropped and the cursor moves past them, but only before any entry
        is handed out: after one, the call stops at the next entry to drop,
        which waits for the next call, once `applied` has moved the cursor. So
        the cursor never passes an entry handed out and not applied yet.
        """
        out: list[LogEntry] = []
        taken = 0
        # The newest held entry of a decided mission: one mission runs at a
        # time, so an undecided mission with entries before it has ended.
        last_decided = max(
            (e.seq for e in self._pending if e.mission in self.verdicts),
            default=None,
        )
        for e in self._pending:
            if limit is not None and len(out) >= limit:
                break
            known = self.verdicts.get(e.mission)
            if known is None and last_decided is not None and e.seq < last_decided:
                known = self._ended_unseen(e.mission)
            if (
                self.awaiting_pickup
                and e.mission != self._crashed
                and (known is None or known[0] is not MissionVerdict.UNSEEN)
            ):
                break
            if known is None:
                break
            verdict, uuid = known
            if not verdict.handed_out or uuid != self.map_marker:
                if out:
                    break
                self.applied(e.seq)
            else:
                out.append(e)
                if e.mission == self._checked:
                    self.replayed += 1
                if self._replay is not None and e.mission == self._replay.mission:
                    self._replay.count += 1
            taken += 1
        del self._pending[:taken]
        return out

    def _ended_unseen(
        self, mission: tuple[str, int]
    ) -> tuple[MissionVerdict, Optional[str]]:
        """A mission that ran and ended while this load saw none of it (between
        the save and the load): it can never be decided, so it is another
        mission and its entries are dropped."""
        known: tuple[MissionVerdict, Optional[str]] = (MissionVerdict.UNSEEN, None)
        self.verdicts[mission] = known
        log.info(
            "Live losses: boot %s, session %d ended unseen; its entries dropped",
            *mission,
        )
        return known

    def applied(self, seq: int) -> None:
        """Entries up to `seq` are dealt with."""
        self.cursor = seq if self.cursor is None else max(self.cursor, seq)
        self._end_replay_when_drained()


def _minutes(seconds: float) -> str:
    """`N minute(s)`, N the whole minutes of `seconds`, rounded down."""
    n = max(0, int(seconds // 60))
    return f"{n} {'minute' if n == 1 else 'minutes'}"


def picked_up_note(seconds: float, overdue: int = 0) -> str:
    """The status's lines under the mission time after a pick-up `seconds`
    past the save that deleted `overdue` flights."""
    note = f"Picked up the running mission, {_minutes(seconds)} after the save"
    if overdue > 0:
        note += f"\n{overdue} overdue flights deleted"
    return note


#: The tail of a status line whose mission is not followed.
_CONTINUE = "; Continue to load the campaign's mission"
#: The tail of a status line whose picked-up mission was held (a mismatch).
_BRING_BACK = (
    "; Continue to bring the server back to this save (the running mission is lost)"
)


def companion_status(
    status: LinkStatus,
    snapshot: Optional[LiveSnapshot],
    stale: bool,
    verdict: Optional[MissionVerdict],
    *,
    note: Optional[str] = None,
    reason: Optional[str] = None,
    loading: Optional[str] = None,
    load_failed: Optional[str] = None,
    awaiting: bool = False,
    matching: Optional[str] = None,
    checking: bool = False,
) -> str:
    """The companion's status in the top panel; `verdict` is the current
    mission's, None when undecided. `note` is a line under the mission time
    (`picked_up_note`); `reason` why a `MOVED_ON` mission was not picked up;
    `loading` the mission file a load waits for, `load_failed` the one that
    did not load; `awaiting` while the pick-up waits for the command port;
    `matching` the file name of a save of the running mission, a second line
    while it is not followed; `checking` while a picked-up mission is checked
    (`LiveRecord.checking`), not followed yet."""
    if status is LinkStatus.WAITING:
        return "Companion: not running"
    if status is LinkStatus.REFUSED:
        return "Companion: refused (token)"
    if loading is not None:
        return f"Companion: loading {loading} on the server…"
    if load_failed is not None:
        return (
            f"Companion: {load_failed} was not loaded on the server; "
            "Continue to try again"
        )
    if status is LinkStatus.LINKED or snapshot is None or stale:
        return "Companion: waiting for a mission on the server"
    if awaiting:
        return "Companion: waiting for the command port to check the running mission"
    if verdict is None:
        return "Companion: waiting for a mission on the server"
    if not verdict.followed:
        if verdict is MissionVerdict.OWN_AGAIN:
            text = (
                "Companion: the campaign's mission was loaded again from its "
                "start; Continue to load it as it stood"
            )
        elif verdict is MissionVerdict.MOVED_ON and reason is not None:
            text = f"Companion: {reason}{_BRING_BACK}"
        else:
            text = (
                f"Companion: another mission is running{_CONTINUE} "
                "(the running mission ends)"
            )
        if matching is not None:
            text += (
                f"\nThe server's mission matches {matching}; "
                "open it to carry on from there"
            )
        return text
    if checking:
        return "Companion: checking the running mission against this save"
    text = f"DCS Companion time: {_minutes(snapshot.model_time)}"
    if note is not None:
        text += "\n" + note
    return text
