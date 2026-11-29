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
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from game import persistency  # noqa: E402
from game.companionlink import saveindex  # noqa: E402
from game.companionlink.commands import SpawnInfo  # noqa: E402
from game.companionlink.liverecord import (  # noqa: E402
    MARKER_PREFIX,
    LiveRecord,
    MissionVerdict,
    SavedAt,
)
from game.game import Game  # noqa: E402
from game.theater.theatergroundobject import SamGroundObject  # noqa: E402
from qt_ui import flightlauncher  # noqa: E402
from tests.companionlink.test_pickup import generated_name  # noqa: E402
from tests.conftest import (  # noqa: E402
    FakeCommands,
    FakeCompanion,
    Item,
    entry,
    event,
)
from tests.test_dynamic_campaign_live_gui import (  # noqa: E402,F401
    FollowedSave,
    Window,
    app,
    ato_flights,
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

#: When the snapshots of these tests were taken.
TAKEN = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
#: The tail of a mismatch's status line.
BRING_BACK = (
    "; Continue to bring the server back to this save (the running mission is lost)"
)


def snapshot(
    text: str,
    taken_at: Optional[datetime] = None,
    marker: Optional[str] = None,
    groups: tuple[str, ...] = (),
) -> str:
    """The `state` event of a snapshot (`state()`'s text), taken at
    `taken_at`, its marker static that of `marker` when given, the air
    groups `groups` in it."""
    data = json.loads(text)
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
        "DCS Companion time: 3 minutes\n"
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
    w.wait_for(lambda: planned.launched and w.link.status_text().startswith("DCS"))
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
