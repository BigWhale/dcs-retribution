"""A loaded dynamic save picking its running mission up, against a fake
companion and a fake command port.

The save (`FollowedSave`) was made while it followed its mission `b1`/1 at
model time 1000, `LIVE 1` launched as spawn `s-4`, another flight planned.
The window's link runs the pick-up at the first snapshot: the spawns after
the save adopted, the entries since the save replayed, then the mismatch
check, on a snapshot the event log has caught up with (an entry of the
mission later than it was read, or a later snapshot came); the mission is
followed, or held with the reason in the status. What is checked is what the
window shows and does: the status, the ATO, the name map, what is applied and
launched, and the log.

When the save's mission is not running (the companion's hello names another
mission, or its hook is not linked), its entries since the save are replayed
unless the save index says a later mission replaced it, and Continue writes
from what they left.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import zlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QMessageBox  # noqa: E402

from game import persistency  # noqa: E402
from game.companionlink import saveindex  # noqa: E402
from game.companionlink.commands import SpawnInfo  # noqa: E402
from game.companionlink.liverecord import (  # noqa: E402
    MARKER_PREFIX,
    LiveRecord,
    LiveTick,
    MissionVerdict,
    SavedAt,
)
from game.companionlink.livestate import LiveStateContext  # noqa: E402
from game.companionlink.snapshot import parse_snapshot  # noqa: E402
from game.game import Game  # noqa: E402
from game.theater import Player  # noqa: E402
from game.theater.theatergroundobject import SamGroundObject  # noqa: E402
from game.warcommander.convoys import supply  # noqa: E402
from qt_ui import flightlauncher  # noqa: E402
from qt_ui.campaignmission import CampaignMission  # noqa: E402
from qt_ui.dynamicautosave import DynamicAutosave  # noqa: E402
from tests.companionlink.test_pickup import generated_name  # noqa: E402
from tests.conftest import (  # noqa: E402
    FakeCommands,
    FakeCompanion,
    Item,
    convoy_of,
    entry,
    event,
    group_in_mission,
    short_of_vehicles,
    wait_until,
)
from tests.test_dynamic_campaign_begin_continue import (  # noqa: E402,F401
    clock,
    mission_of,
)
from tests.test_dynamic_campaign_live_gui import (  # noqa: E402,F401
    Boxes,
    FollowedSave,
    Window,
    app,
    ato_flights,
    boxes,
    commands,
    followed_save,
    following,
    game,
    launcher_on,
    plane,
    state,
    use_commands,
    window,
)
from tests.test_dynamic_campaign_restore import miz_objects  # noqa: E402

#: When the snapshots of these tests were taken.
TAKEN = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
#: The status while a picked-up mission is checked.
CHECKING = "Companion: checking the running mission against this save"
#: The line of a quit autosave skipped after a load that followed nothing.
QUIT_SKIPPED = (
    "Autosave: skipped on quit, this load followed no mission of the campaign"
)
#: The tail of a mismatch's status line.
BRING_BACK = (
    "; Continue to bring the server back to this save (the running mission is lost)"
)


def snapshot(
    text: str,
    taken_at: Optional[datetime] = None,
    marker: Optional[str] = None,
    groups: tuple[str, ...] = (),
    session: int = 1,
) -> str:
    """The `state` event of a snapshot (`state()`'s text) of `session`, taken
    at `taken_at`, its marker static that of `marker` when given, the air
    groups `groups` in it."""
    data = json.loads(text)
    data["session"] = session
    data["state"]["groups"] = [
        {"name": name, "id": i, "units": []} for i, name in enumerate(groups, 1)
    ]
    if taken_at is not None:
        data["takenAt"] = taken_at.isoformat().replace("+00:00", "Z")
    if marker is not None:
        data["state"]["statics"] = [{"name": MARKER_PREFIX + marker, "id": 9000}]
    return event("state", json.dumps(data))


def running(
    save: FollowedSave,
    minute: int,
    model_time: float,
    taken_at: Optional[datetime] = TAKEN,
    groups: tuple[str, ...] = (),
) -> str:
    """The saved mission's snapshot at `minute`, its model time
    `model_time`, taken at `taken_at`, the air groups `groups` in it."""
    text = state(save.game, minute, start=save.start, model_time=model_time)
    return snapshot(text, taken_at, groups=groups)


def later_save(tmp_path: Path, marker: str, name: str = "later.retribution") -> Path:
    """A save of the mission carrying `marker`, written after the save open
    now, in the save index."""
    path = tmp_path / name
    path.write_bytes(b"a later save")
    record = LiveRecord()
    record.map_marker = record.marker = marker
    record.saved_at = SavedAt(("b1", 1), 2400.0, 9)
    saveindex.record_save(
        persistency.save_dir(),
        str(path),
        record,
        datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    return path


def later(seq: int, model_time: float) -> dict[str, Any]:
    """An entry of the saved mission at `model_time` that changes nothing:
    once read, the log has caught up with the snapshots before it."""
    return entry(seq, "takeoff", unit={"name": f"Other-{seq}", "type": "Su-25"}) | {
        "modelTime": model_time
    }


def matches(path: Path) -> str:
    return f"\nThe server's mission matches {path.name}; open it to carry on from there"


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The log, the fixtures' setup included."""
    records = caplog.get_records("setup") + caplog.get_records("call")
    return [r.getMessage() for r in records]


def pickup_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [m for m in messages(caplog) if m.startswith("Pick-up: ")]


@pytest.fixture
def opened(
    window: Callable[..., Window],
    commands: FakeCommands,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> Callable[[FakeCompanion, Game], Window]:
    """Opens the window on a loaded save, its pick-up asking the fake command
    port; nothing is launched unless a test asks."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(flightlauncher, "CHECK_INTERVAL_MS", 3_600_000)
    use_commands(monkeypatch, commands)
    return window


def sam_unit(game: Game) -> str:
    """The name of a live unit of an enemy SAM site."""
    return next(
        name
        for name, m in game.live.name_map.theater_objects.items()
        if isinstance(m.theater_unit.ground_object, SamGroundObject)
        and m.theater_unit.alive
        and not m.theater_unit.ground_object.is_friendly(game.blue.player)
    )


def test_pickup_replays_then_follows(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Opened 30 minutes after the save: the entries since are applied (a SAM
    killed, the save's flight in the air landed and gone), the planned
    flight long overdue is deleted, then the mission is followed."""
    loaded = followed_save.game
    commands.spawns = [SpawnInfo(4, "LIVE 1", 2, "spawned", None, ())]
    commands.spawns_mission = ("b1", 1, 2800.0)
    sam = sam_unit(loaded)
    fake = serve([running(followed_save, 46, 2800.0)])
    with fake.lock:
        fake.entries.append(
            entry(1, "dead", unit={"name": sam, "side": 1, "category": "ground"})
        )
        fake.entries.append(plane(2, "land", "LIVE 1-1"))
        fake.entries.append(plane(3, "land", "LIVE 1-2"))
        fake.entries.append(later(4, 2810.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: following(loaded))

    assert sam in loaded.live.dead
    assert loaded.live.cursor == 4
    assert ato_flights(loaded) == [], "the landed flight and the overdue one left"
    assert w.link.status_text() == (
        "DCS Companion time: 46 minutes\n"
        "Picked up the running mission, 30 minutes after the save\n"
        "1 overdue flights deleted"
    )
    assert loaded.live.current_verdict is MissionVerdict.OWN
    assert pickup_lines(caplog)[-1] == (
        "Pick-up: picked up boot b1 session 1, 1800 s after the save, "
        "4 entries replayed, 0 spawns adopted, 1 overdue deleted"
    )
    assert f"Overdue: deleted 1 flights: {followed_save.planned}" in messages(caplog)


def test_pickup_adopts_spawn_after_save(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A spawn after the save, named for the planned flight: the flight is
    launched as it and followed."""
    loaded = followed_save.game
    planned = followed_save.planned
    name = generated_name(loaded, planned, 7)
    units = (f"{name}-1", f"{name}-2")
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", None, ()),
        SpawnInfo(5, name, 2, "spawned", TAKEN - timedelta(minutes=1), units),
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    fake = serve([running(followed_save, 3, 1180.0, groups=("LIVE 1", name))])
    with fake.lock:
        fake.entries.append(later(1, 1200.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: following(loaded))

    assert planned.launched and planned.live_group_name == name
    assert loaded.live.name_map.flight_units(planned) == list(units)
    assert loaded.live.moved_on_reason is None
    assert w.link.status_text() == (
        "DCS Companion time: 19 minutes\n"
        "Picked up the running mission, 3 minutes after the save"
    )
    assert pickup_lines(caplog)[-1] == (
        "Pick-up: picked up boot b1 session 1, 180 s after the save, "
        "1 entries replayed, 1 spawns adopted, 0 overdue deleted"
    )


class WaitingSpawn:
    """The planned flight adopted by spawn `s-5`, still waiting at the first
    snapshot (minute 3, taken at TAKEN); each later snapshot comes at a gate
    (`next_snapshot`)."""

    def __init__(
        self,
        serve: Callable[..., FakeCompanion],
        opened: Callable[[FakeCompanion, Game], Window],
        save: FollowedSave,
        commands: FakeCommands,
    ) -> None:
        self.save = save
        self.commands = commands
        self.planned = save.planned
        self.name = generated_name(save.game, self.planned, 7)
        self.units = (f"{self.name}-1", f"{self.name}-2")
        commands.spawns = [SpawnInfo(5, self.name, 2, "waiting", None, ())]
        commands.spawns_mission = ("b1", 1, 1180.0)
        self.gates = [threading.Event(), threading.Event()]
        self.script: list[Item] = [
            running(save, 3, 1180.0, groups=("LIVE 1",)),
            self.gates[0],
            "",
            self.gates[1],
            "",
        ]
        fake = serve(self.script)
        with fake.lock:
            fake.entries.append(later(1, 1200.0))
        self.w = opened(fake, save.game)
        self.minute = 3
        self.w.wait_for(lambda: len(commands.lists) == 1 and self.planned.launched)
        self.w.pump()

    def spawn(self, status: str) -> None:
        """The companion's spawn turns `status`, 30 s after the newest
        snapshot was taken (spawned with its units)."""
        units = self.units if status == "spawned" else ()
        taken = TAKEN + timedelta(minutes=self.minute - 3)
        done = taken + timedelta(seconds=30) if status != "waiting" else None
        with self.commands.lock:
            self.commands.spawns = [SpawnInfo(5, self.name, 2, status, done, units)]

    def next_snapshot(self, groups: tuple[str, ...]) -> None:
        n = self.minute - 3
        self.minute += 1
        self.script[2 + 2 * n] = running(
            self.save,
            self.minute,
            1180.0 + 60 * (self.minute - 3),
            taken_at=TAKEN + timedelta(minutes=self.minute - 3),
            groups=groups,
        )
        lists = len(self.commands.lists)
        self.gates[n].set()
        self.w.wait_for(lambda: len(self.commands.lists) == lists + 1)
        self.w.pump()


@pytest.fixture
def waiting_spawn(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
) -> WaitingSpawn:
    return WaitingSpawn(serve, opened, followed_save, commands)


def test_pickup_waits_for_adopted_spawn(
    waiting_spawn: WaitingSpawn, caplog: pytest.LogCaptureFixture
) -> None:
    """A spawn adopted while still waiting has no unit names: the check waits,
    asking the spawns again at each snapshot, until it spawned; its units
    are then mapped and the mission followed."""
    o = waiting_spawn
    loaded = o.save.game
    assert loaded.live.checking and not following(loaded)
    assert loaded.live.name_map.flight_units(o.planned) == []

    o.next_snapshot(groups=("LIVE 1",))
    assert loaded.live.checking and not following(loaded)
    assert pickup_lines(caplog).count("Pick-up: waiting for spawn s-5") == 1

    o.spawn("spawned")
    o.next_snapshot(groups=("LIVE 1", o.name))
    o.w.wait_for(lambda: following(loaded))
    assert loaded.live.name_map.flight_units(o.planned) == list(o.units)
    assert o.planned.launched and o.planned.live_group_name == o.name
    assert pickup_lines(caplog)[-1].endswith("1 spawns adopted, 0 overdue deleted")


def test_pickup_adopted_spawn_failed(
    waiting_spawn: WaitingSpawn, caplog: pytest.LogCaptureFixture
) -> None:
    """An adopted spawn that failed gives its flight back, not launched; the
    check goes on, and the flight, overdue by then, is deleted."""
    o = waiting_spawn
    loaded = o.save.game
    o.spawn("failed")
    o.next_snapshot(groups=("LIVE 1",))
    o.w.wait_for(lambda: following(loaded))

    assert not o.planned.launched and o.planned.live_group_name is None
    assert loaded.live.name_map.flight_units(o.planned) == []
    assert f"Pick-up: spawn s-5 failed; {o.planned} is not launched" in (
        pickup_lines(caplog)
    )
    assert o.planned not in ato_flights(loaded)
    assert o.w.link.status_text().endswith("\n1 overdue flights deleted")
    assert pickup_lines(caplog)[-1].endswith("0 spawns adopted, 1 overdue deleted")


def test_pickup_check_outlives_link_restart(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The link stopped and started again while the check waits for a
    snapshot the log has caught up with: the check goes on with the new
    link, the spawn it adopted still adopted, and the mission is followed."""
    loaded = followed_save.game
    planned = followed_save.planned
    name = generated_name(loaded, planned, 7)
    units = (f"{name}-1", f"{name}-2")
    commands.spawns = [
        SpawnInfo(5, name, 2, "spawned", TAKEN - timedelta(minutes=1), units)
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    groups = ("LIVE 1", name)
    fake = serve(
        [running(followed_save, 3, 1180.0, groups=groups)],
        [
            running(followed_save, 4, 1240.0, TAKEN + timedelta(minutes=1), groups),
            running(followed_save, 5, 1300.0, TAKEN + timedelta(minutes=2), groups),
        ],
    )

    w = opened(fake, loaded)
    w.wait_for(lambda: planned.launched and w.link.status_text() == CHECKING)
    assert loaded.live.checking and not following(loaded)

    w.link.stop()
    w.link.set_game(loaded)
    w.wait_for(lambda: following(loaded))

    assert loaded.live.moved_on_reason is None
    assert planned.launched and planned.live_group_name == name
    assert pickup_lines(caplog)[-1] == (
        "Pick-up: picked up boot b1 session 1, 180 s after the save, "
        "0 entries replayed, 1 spawns adopted, 0 overdue deleted"
    )


def test_pickup_waits_for_entries_up_to_the_snapshot(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
) -> None:
    """The snapshot comes before the entries of the second before it (the
    save's flight landed and gone): the check waits for a snapshot the log
    has caught up with, and the flight is not taken for vanished."""
    loaded = followed_save.game
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", TAKEN - timedelta(minutes=20), ())
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    gate, second = threading.Event(), threading.Event()
    fake = serve(
        [
            running(followed_save, 3, 1180.0),
            gate,
            event("events", "{}"),
            second,
            running(followed_save, 4, 1240.0, TAKEN + timedelta(minutes=1)),
        ]
    )

    w = opened(fake, loaded)
    w.wait_for(lambda: len(commands.lists) == 1 and loaded.live.checking)
    w.pump()
    assert loaded.live.checking and not following(loaded)

    with fake.lock:
        fake.entries.append(plane(1, "land", "LIVE 1-1") | {"modelTime": 1179.0})
        fake.entries.append(plane(2, "land", "LIVE 1-2") | {"modelTime": 1179.5})
    gate.set()
    w.wait_for(lambda: loaded.live.cursor == 2)
    assert loaded.live.checking and not following(loaded)

    second.set()
    w.wait_for(lambda: following(loaded))
    assert loaded.live.moved_on_reason is None
    assert followed_save.launched not in ato_flights(loaded)


def test_pickup_gives_late_entries_time(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
) -> None:
    """With a snapshot each second the next one can come before the entries of
    the flight's death too: the check waits for one 5 s later."""
    loaded = followed_save.game
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", TAKEN - timedelta(minutes=20), ())
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)

    def snapshots(*seconds: int) -> list[str]:
        return [
            running(followed_save, 3, 1180.0 + s, TAKEN + timedelta(seconds=s))
            for s in seconds
        ]

    gate, late = threading.Event(), threading.Event()
    fake = serve(
        [*snapshots(0, 1, 4), gate, event("events", "{}"), late, *snapshots(5)]
    )

    w = opened(fake, loaded)
    w.wait_for(lambda: len(commands.lists) == 3)
    w.pump()
    assert loaded.live.checking and not following(loaded)

    with fake.lock:
        fake.entries.append(plane(1, "dead", "LIVE 1-1") | {"modelTime": 1179.0})
        fake.entries.append(plane(2, "dead", "LIVE 1-2") | {"modelTime": 1179.5})
    gate.set()
    w.wait_for(lambda: loaded.live.cursor == 2)
    late.set()
    w.wait_for(lambda: following(loaded))
    assert loaded.live.moved_on_reason is None


def test_pickup_unknown_spawn_holds(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A spawn after the save that names none of its flights: the mission is
    held, the status names the newer save of it, nothing is launched."""
    loaded = followed_save.game
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", None, ()),
        SpawnInfo(5, "Nobody|2|1|F-16C_50|", 2, "spawned", None, ("Nobody-1",)),
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    newer = later_save(tmp_path, str(loaded.live.map_marker))
    fake = serve([running(followed_save, 3, 1180.0)])
    with fake.lock:
        fake.entries.append(later(1, 1200.0))

    w = opened(fake, loaded)
    launcher = launcher_on(w, loaded)
    try:
        w.wait_for(lambda: "never planned" in w.link.status_text())
        assert w.link.status_text() == (
            "Companion: the server's mission has 1 flights this save never "
            f"planned{BRING_BACK}{matches(newer)}"
        )
        assert not following(loaded) and not loaded.live.checking
        assert loaded.live.current_verdict is MissionVerdict.MOVED_ON
        assert pickup_lines(caplog)[-1] == (
            "Pick-up: mismatch: the server's mission has 1 flights this save "
            "never planned"
        )

        w.wait_for(lambda: launcher.receiving)
        launcher.check()
        w.pump()
        assert commands.requests == []
        assert not followed_save.planned.launched
    finally:
        launcher.stop()


def test_pickup_vanished_flight_holds(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The save's flight in the air is not in the mission, with no record of
    it: the mission is held, and nothing of it is applied after that."""
    loaded = followed_save.game
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", TAKEN - timedelta(minutes=20), ())
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    gate = threading.Event()
    fake = serve([running(followed_save, 3, 1180.0), gate, event("events", "{}")])
    with fake.lock:
        fake.entries.append(later(1, 1200.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: "with no record" in w.link.status_text())
    assert w.link.status_text() == (
        "Companion: the server's mission lost 1 flights this save holds in the "
        f"air, with no record of them{BRING_BACK}"
    )
    assert not following(loaded)
    assert pickup_lines(caplog)[-1] == (
        "Pick-up: mismatch: the server's mission lost 1 flights this save holds "
        "in the air, with no record of them"
    )

    with fake.lock:
        fake.entries.append(plane(2, "dead", "LIVE 1-1"))
    gate.set()
    w.wait_for(lambda: loaded.live.cursor == 2)
    assert "LIVE 1-1" not in loaded.live.dead
    assert followed_save.launched in ato_flights(loaded)


@pytest.mark.parametrize(
    "status, done",
    [
        ("unknown", None),
        ("waiting", None),
        ("spawned", TAKEN + timedelta(seconds=5)),
    ],
    ids=["unknown", "waiting", "confirmed after the snapshot"],
)
def test_pickup_pending_spawn_not_vanished(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    status: str,
    done: Optional[datetime],
) -> None:
    """The save's flight is not in the snapshot, but its spawn is not known
    to be in the mission when the snapshot was taken: followed."""
    loaded = followed_save.game
    commands.spawns = [SpawnInfo(4, "LIVE 1", 2, status, done, ())]
    commands.spawns_mission = ("b1", 1, 1180.0)
    fake = serve([running(followed_save, 3, 1180.0)])
    with fake.lock:
        fake.entries.append(later(1, 1200.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: following(loaded))

    assert loaded.live.moved_on_reason is None
    assert w.link.status_text().endswith(
        "Picked up the running mission, 3 minutes after the save"
    )


def test_different_mission_names_matching_save(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    tmp_path: Path,
) -> None:
    """The server runs a later mission of the campaign, a later save's: the
    status says another mission runs and names that save."""
    loaded = followed_save.game
    commands.spawns = []
    commands.spawns_mission = ("b2", 1, 180.0)
    newer = later_save(tmp_path, "a-later-mission")
    other = state(loaded, 3, boot="b2", start=followed_save.start)
    fake = serve([snapshot(other, TAKEN, marker="a-later-mission")])

    w = opened(fake, loaded)
    w.wait_for(lambda: "another mission" in w.link.status_text())

    assert w.link.status_text() == (
        "Companion: another mission is running; Continue to load the campaign's "
        f"mission (the running mission ends){matches(newer)}"
    )
    assert not following(loaded)


#: Continue's warning while the running mission is not followed.
LOST = "The mission running on the server ends, and everything in it since this save is lost."


def crash(fake: FakeCompanion, sam: str, seqs: tuple[int, ...] = (1, 2, 3)) -> None:
    """The saved mission's entries after the save, of `seqs` in turn: the
    save's flight in the air lands (both aircraft), the SAM unit `sam` is
    killed."""
    made = [
        plane(1, "land", "LIVE 1-1"),
        plane(2, "land", "LIVE 1-2"),
        entry(3, "dead", unit={"name": sam, "side": 1, "category": "ground"}),
    ]
    with fake.lock:
        fake.entries.extend(e for e in made if e["seq"] in seqs)


def replaced(save: FollowedSave) -> None:
    """The save index notes a later mission of the save's campaign: a
    Continue after the save replaced its mission."""
    record = LiveRecord()
    record.campaign = save.game.live.campaign
    record.marker = "a-later-mission"
    saveindex.record_mission(
        persistency.save_dir(),
        record,
        "later.miz",
        datetime.now(timezone.utc) + timedelta(minutes=5),
    )


def continued(w: Window, mission: CampaignMission, boxes: Boxes) -> set[str]:
    """Continue, answered OK; the unit names of the mission it wrote."""
    boxes.answer = QMessageBox.StandardButton.Ok
    mission.continue_()
    file = w.game.live.mission_file
    assert file is not None
    groups, _ = miz_objects(persistency.mission_path_for(file))
    return {u["name"] for g in groups for u in g["units"]}


def test_crashed_mission_replayed_before_continue(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    mission_of: Callable[[Window], CampaignMission],
    followed_save: FollowedSave,
    boxes: Boxes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DCS went down in the save's mission while the companion ran on: its
    entries since the save are applied before Continue writes, even when
    Continue is clicked before the window took them in."""
    loaded = followed_save.game
    sam = sam_unit(loaded)
    fake = serve([])
    fake.boot, fake.linked = "b2", False
    crash(fake, sam)

    w = opened(fake, loaded)
    mission = mission_of(w)
    # The hello and the entries are on their way to the window, not taken in.
    wait_until(lambda: fake.streams == 1)
    names = continued(w, mission, boxes)

    assert sam in loaded.live.dead
    assert followed_save.launched not in ato_flights(loaded)
    assert sam not in names
    written = loaded.live.written_map
    assert written is not None
    assert written.flight_units(followed_save.launched) == []
    assert "Pick-up: crashed mission boot b1 session 1: 3 entries replayed" in (
        pickup_lines(caplog)
    )


def test_crashed_mission_superseded_dropped(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    mission_of: Callable[[Window], CampaignMission],
    followed_save: FollowedSave,
    boxes: Boxes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A later Continue replaced the save's mission: its entries since the
    save are dropped, and Continue writes the SAM alive."""
    loaded = followed_save.game
    sam = sam_unit(loaded)
    replaced(followed_save)
    fake = serve([])
    fake.boot, fake.linked = "b2", False
    crash(fake, sam)

    w = opened(fake, loaded)
    mission = mission_of(w)
    w.wait_for(lambda: loaded.live.cursor == 3)

    assert sam not in loaded.live.dead
    assert followed_save.launched in ato_flights(loaded)
    assert (
        "Pick-up: crashed mission boot b1 session 1 superseded, entries dropped"
    ) in pickup_lines(caplog)
    assert sam in continued(w, mission, boxes)
    written = loaded.live.written_map
    assert written is not None
    assert written.flight_units(followed_save.launched) != []


def test_crashed_mission_without_index_dropped(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With no save index, whether the save's mission was replaced is not
    known: its entries are dropped."""
    loaded = followed_save.game
    sam = sam_unit(loaded)
    (persistency.save_dir() / saveindex.INDEX_NAME).unlink()
    fake = serve([])
    fake.boot, fake.linked = "b2", False
    crash(fake, sam)

    w = opened(fake, loaded)
    w.wait_for(lambda: loaded.live.cursor == 3)

    assert sam not in loaded.live.dead
    assert followed_save.launched in ato_flights(loaded)
    assert (
        "Pick-up: crashed mission boot b1 session 1 superseded, entries dropped"
    ) in pickup_lines(caplog)


def test_loaded_again_replays_crashed_session(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DCS restarted with the save's mission file: the session it crashed
    in is replayed; the new session is not followed."""
    loaded = followed_save.game
    sam = sam_unit(loaded)
    commands.spawns = []
    commands.spawns_mission = ("b1", 2, 180.0)
    text = state(loaded, 3, start=followed_save.start, model_time=180.0)
    fake = serve([snapshot(text, TAKEN, session=2)])
    fake.session = 2
    crash(fake, sam)

    w = opened(fake, loaded)
    w.wait_for(lambda: "loaded again" in w.link.status_text())
    w.wait_for(lambda: loaded.live.cursor == 3)

    assert sam in loaded.live.dead
    assert followed_save.launched not in ato_flights(loaded)
    assert not following(loaded)
    assert w.link.status_text() == (
        "Companion: the campaign's mission was loaded again from its start; "
        "Continue to load it as it stood"
    )
    assert "Pick-up: crashed mission boot b1 session 1: 3 entries replayed" in (
        pickup_lines(caplog)
    )


def test_replay_survives_first_snapshot(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The replay started at the hello; the first snapshot, of another
    mission, drops the save's missions, not the one replayed: its entries
    read after it are applied too."""
    loaded = followed_save.game
    sam = sam_unit(loaded)
    commands.spawns = []
    commands.spawns_mission = ("b2", 1, 180.0)
    other = state(loaded, 3, boot="b2", own=False, start=followed_save.start)
    gate = threading.Event()
    fake = serve([snapshot(other, TAKEN), gate, event("events", "{}")])
    fake.boot = "b2"
    crash(fake, sam, seqs=(1,))

    w = opened(fake, loaded)
    w.wait_for(lambda: "another mission" in w.link.status_text())
    assert loaded.live.cursor == 1

    crash(fake, sam, seqs=(2, 3))
    gate.set()
    w.wait_for(lambda: loaded.live.cursor == 3)

    assert sam in loaded.live.dead
    assert followed_save.launched not in ato_flights(loaded)
    assert not following(loaded)
    assert pickup_lines(caplog)[-2:] == [
        "Pick-up: crashed mission boot b1 session 1: 1 entries replayed",
        "Pick-up: another mission is running",
    ]


def test_continue_question_warns_running_mission_lost(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    mission_of: Callable[[Window], CampaignMission],
    followed_save: FollowedSave,
    commands: FakeCommands,
    boxes: Boxes,
) -> None:
    """Another mission runs: Continue's question says what in it is lost."""
    loaded = followed_save.game
    commands.spawns = []
    commands.spawns_mission = ("b2", 1, 180.0)
    other = state(loaded, 3, boot="b2", own=False, start=followed_save.start)
    fake = serve([snapshot(other, TAKEN)])
    fake.boot = "b2"

    w = opened(fake, loaded)
    mission = mission_of(w)
    w.wait_for(lambda: "another mission" in w.link.status_text())

    boxes.answer = QMessageBox.StandardButton.Cancel
    mission.continue_()

    [(method, title, text)] = boxes.shown
    assert (method, title) == ("question", "Continue the campaign?")
    assert text.endswith(f" {LOST}")


def test_not_linked_hello_then_same_mission_picked_up(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The companion restarted: its hello names the save's mission before its
    hook link is up, and the mission still runs. Nothing is replayed before
    the pick-up: the flight launched after the save is adopted and its
    landing applied, and the mission is followed, not held."""
    loaded = followed_save.game
    planned = followed_save.planned
    name = generated_name(loaded, planned, 7)
    units = (f"{name}-1", f"{name}-2")
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", None, ()),
        SpawnInfo(5, name, 2, "spawned", TAKEN - timedelta(minutes=1), units),
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    fake = serve([running(followed_save, 3, 1180.0, groups=("LIVE 1",))])
    fake.linked = False
    with fake.lock:
        fake.entries.append(plane(1, "land", units[0]) | {"modelTime": 1100.0})
        fake.entries.append(plane(2, "land", units[1]) | {"modelTime": 1150.0})
        fake.entries.append(later(3, 1200.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: following(loaded))

    assert loaded.live.moved_on_reason is None
    assert planned not in ato_flights(loaded), "adopted, landed and gone"
    assert followed_save.launched in ato_flights(loaded)
    assert loaded.live.cursor == 3
    assert pickup_lines(caplog)[-1] == (
        "Pick-up: picked up boot b1 session 1, 180 s after the save, "
        "3 entries replayed, 1 spawns adopted, 0 overdue deleted"
    )
    assert not any("crashed mission" in line for line in pickup_lines(caplog))


def test_not_linked_hello_replayed_at_continue(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    mission_of: Callable[[Window], CampaignMission],
    followed_save: FollowedSave,
    boxes: Boxes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The hello names the save's mission, its hook not linked, and no
    snapshot ever comes: the replay waits, then Continue runs it before it
    writes."""
    loaded = followed_save.game
    sam = sam_unit(loaded)
    fake = serve([])
    fake.linked = False
    crash(fake, sam)

    w = opened(fake, loaded)
    mission = mission_of(w)
    w.wait_for(lambda: loaded.live.has_held)
    w.pump()
    assert sam not in loaded.live.dead and loaded.live.cursor == 0

    names = continued(w, mission, boxes)

    assert sam in loaded.live.dead
    assert sam not in names
    assert followed_save.launched not in ato_flights(loaded)
    assert "Pick-up: crashed mission boot b1 session 1: 3 entries replayed" in (
        pickup_lines(caplog)
    )


def quit_autosave(w: Window, game: Game) -> bool:
    """The main window's autosave on quit for `game`, no flight launching;
    whether it was written."""
    autosave = DynamicAutosave(w.link, lambda: False)
    autosave.set_game(game)
    return autosave.autosave_on_quit()


def test_checked_mission_not_followed_on_screen(waiting_spawn: WaitingSpawn) -> None:
    """While the picked-up mission is checked, the live map, the mission clock
    and the status do not follow it: the status says the check runs. Once it
    passes, they follow."""
    o = waiting_spawn
    loaded = o.save.game
    received: list[object] = []
    o.w.link.snapshot_received.connect(received.append)
    assert loaded.live.checking

    o.next_snapshot(groups=("LIVE 1",))
    assert o.w.link.status_text() == CHECKING
    assert o.w.live_maps() == [] and received == []
    assert LiveStateContext.get() is None

    o.spawn("spawned")
    o.next_snapshot(groups=("LIVE 1", o.name))
    o.w.wait_for(lambda: following(loaded))
    assert o.w.link.status_text().startswith("DCS Companion time: 21 minutes\n")
    assert len(o.w.live_maps()) == 1 and len(received) == 1
    snapshot_now = LiveStateContext.get()
    assert snapshot_now is not None and snapshot_now.minute == 5


@pytest.mark.parametrize("from_tick", [False, True], ids=["from game", "from tick"])
def test_failed_continue_keeps_the_check(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    mission_of: Callable[[Window], CampaignMission],
    followed_save: FollowedSave,
    commands: FakeCommands,
    boxes: Boxes,
    caplog: pytest.LogCaptureFixture,
    from_tick: bool,
) -> None:
    """Continue clicked while the pick-up's check waits for an adopted spawn,
    its write failing: the check still runs (nothing followed at the next
    snapshot), and the quit autosave is skipped, this load having followed
    nothing."""
    loaded = followed_save.game
    if from_tick:
        text = state(loaded, 16, start=followed_save.start, model_time=1000.0)
        tick = parse_snapshot(text)
        assert tick.abs_time is not None
        loaded.live.tick = LiveTick(
            tick.boot,
            tick.session,
            tick.minute,
            tick.model_time,
            tick.abs_time,
            zlib.compress(text.encode("utf-8")),
        )
    o = WaitingSpawn(serve, opened, followed_save, commands)
    mission = mission_of(o.w)
    autosave = persistency.dynamic_autosave_path()
    autosave.write_bytes(b"the autosave before")

    # DCS's `Missions/` read only: the write fails.
    missions = persistency.mission_path_for("x.miz").parent
    missions.mkdir(parents=True, exist_ok=True)
    mode = missions.stat().st_mode
    missions.chmod(0o555)
    try:
        boxes.answer = QMessageBox.StandardButton.Ok
        mission.continue_()
    finally:
        missions.chmod(mode)

    [_, (method, title, text)] = boxes.shown
    assert (method, title) == ("warning", "Mission not written")
    assert "Permission denied" in text
    assert loaded.live.checking and not following(loaded)

    o.next_snapshot(groups=("LIVE 1",))
    assert loaded.live.checking and not following(loaded)
    assert o.w.link.status_text() == CHECKING

    assert not quit_autosave(o.w, loaded)
    assert autosave.read_bytes() == b"the autosave before"
    assert QUIT_SKIPPED in messages(caplog)


def test_continue_on_a_load_that_followed_nothing_autosaves_on_quit(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    mission_of: Callable[[Window], CampaignMission],
    followed_save: FollowedSave,
    commands: FakeCommands,
    boxes: Boxes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A save opened while another mission runs, then Continue: the quit
    autosave is written, of the mission Continue wrote."""
    loaded = followed_save.game
    commands.spawns = []
    commands.spawns_mission = ("b2", 1, 180.0)
    other = state(loaded, 3, boot="b2", own=False, start=followed_save.start)
    fake = serve([snapshot(other, TAKEN)])
    fake.boot = "b2"
    w = opened(fake, loaded)
    mission = mission_of(w)
    w.wait_for(lambda: "another mission" in w.link.status_text())

    continued(w, mission, boxes)
    autosave = persistency.dynamic_autosave_path()
    autosave.unlink()  # Continue autosaved

    assert quit_autosave(w, loaded)
    saved = persistency.load_game(str(autosave))
    assert saved is not None and saved.live.marker == loaded.live.marker
    assert QUIT_SKIPPED not in messages(caplog)


def test_pickup_mismatch_gives_adopted_flight_back(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A spawn after the save adopted by the planned flight, and another that
    names none of the save's flights: the mission is held, and the adopted
    flight is not launched any more, its units not mapped."""
    loaded = followed_save.game
    planned = followed_save.planned
    name = generated_name(loaded, planned, 7)
    units = (f"{name}-1", f"{name}-2")
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", None, ()),
        SpawnInfo(5, name, 2, "spawned", TAKEN - timedelta(minutes=1), units),
        SpawnInfo(6, "Nobody|2|1|F-16C_50|", 2, "spawned", None, ("Nobody-1",)),
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    fake = serve([running(followed_save, 3, 1180.0, groups=("LIVE 1", name))])
    with fake.lock:
        fake.entries.append(later(1, 1200.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: "never planned" in w.link.status_text())

    assert f"Pick-up: adopted spawn s-5 as {planned}" in pickup_lines(caplog)
    assert loaded.live.current_verdict is MissionVerdict.MOVED_ON
    assert not planned.launched and planned.live_group_name is None
    assert loaded.live.name_map.flight_units(planned) == []
    assert followed_save.launched.launched


def test_first_cursor_not_autosaved_when_nothing_followed(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A save with no cursor opened while another mission runs: the batch
    that gives it its first cursor leaves the dynamic autosave as it was."""
    loaded = followed_save.game
    loaded.live.cursor = None  # saved before the event log was first read
    commands.spawns = []
    commands.spawns_mission = ("b2", 1, 180.0)
    other = state(loaded, 3, boot="b2", own=False, start=followed_save.start)
    autosave = persistency.dynamic_autosave_path()
    autosave.write_bytes(b"the autosave before")

    w = opened(serve([snapshot(other, TAKEN)]), loaded)
    w.wait_for(lambda: loaded.live.cursor is not None)

    assert autosave.read_bytes() == b"the autosave before"
    assert (
        "Autosave: skipped at the first cursor, this load followed no mission "
        "of the campaign"
    ) in messages(caplog)


def supply_at(save: FollowedSave, minute: int, player: Player) -> None:
    """A convoy of the side is made at that minute of the save's mission."""
    short_of_vehicles(save.game, player)
    shot = parse_snapshot(state(save.game, minute, start=save.start))
    assert shot.abs_time is not None
    supply(save.game, shot, shot.abs_time)


def test_pick_up_with_an_unknown_convoy(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
) -> None:
    """Three convoys were spawned after the save. The save's army has one of them, and
    the units of another in a battle group."""
    loaded = followed_save.game
    loaded.war.army.convoys_made = 7
    supply_at(followed_save, 2, Player.BLUE)
    known = convoy_of(loaded, Player.BLUE)
    battle_group = next(
        g for g in loaded.war.army.groups if g.player.is_blue and not g.support
    )
    joined = replace(battle_group.units[0], name="Blue Supply 7-1")
    joined.dcs_group = "Blue Supply 7"
    battle_group.units.append(joined)
    unknown = group_in_mission(known, 800) | {"name": "Blue Supply 9"}
    names = [f"Blue Supply 9-{i}" for i in range(1, 11)]
    for unit, name in zip(unknown["units"], names):
        unit["name"] = name
    commands.spawns = [
        SpawnInfo(4, "LIVE 1", 2, "spawned", None, ()),
        SpawnInfo(5, known.name, 2, "spawned", None, ()),
        SpawnInfo(7, "Blue Supply 7", 2, "spawned", None, (joined.name,)),
        SpawnInfo(6, "Blue Supply 9", 2, "spawned", None, tuple(names)),
    ]
    commands.spawns_mission = ("b1", 1, 1180.0)
    commands.groups = {known.name: 10, "Blue Supply 7": 1, "Blue Supply 9": 10}
    live = {"name": "LIVE 1", "cat": 0, "id": 1, "units": []}
    groups = [live, group_in_mission(known), unknown]

    def shot(minute: int, model_time: float) -> str:
        text = state(
            loaded,
            minute,
            start=followed_save.start,
            model_time=model_time,
            groups=groups,
        )
        return event("state", text)

    fake = serve([shot(3, 1180.0), shot(4, 1240.0)])
    with fake.lock:
        fake.entries.append(later(1, 1200.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: following(loaded) and bool(commands.despawns))

    assert [body["name"] for body, _ in commands.despawns] == ["Blue Supply 9"]
    assert loaded.live.deleted_units == set(names)
    assert known in loaded.war.army.groups and joined in battle_group.units
    supply_at(followed_save, 5, Player.RED)
    assert convoy_of(loaded, Player.RED).name == "Red Supply 10"


def test_pick_up_with_a_convoy_that_arrived(
    serve: Callable[..., FakeCompanion],
    opened: Callable[[FakeCompanion, Game], Window],
    followed_save: FollowedSave,
    commands: FakeCommands,
) -> None:
    """After the save it reached its base and left the mission. The save has it still on
    its way, so it is to be spawned again."""
    loaded = followed_save.game
    supply_at(followed_save, 2, Player.BLUE)
    convoy = convoy_of(loaded, Player.BLUE)
    convoy.in_mission = True
    commands.spawns = [SpawnInfo(4, "LIVE 1", 2, "spawned", None, ())]
    commands.spawns_mission = ("b1", 1, 1180.0)
    fake = serve([running(followed_save, 3, 1180.0, groups=("LIVE 1",))])
    with fake.lock:
        fake.entries.append(later(1, 1200.0))

    w = opened(fake, loaded)
    w.wait_for(lambda: following(loaded))

    assert convoy in loaded.war.army.groups and not convoy.in_mission
