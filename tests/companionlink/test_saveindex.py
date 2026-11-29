"""The save index beside a dynamic campaign's saves (`dynamic-saves.json`):
each save and autosave of a campaign that has begun, and each mission Begin
and Continue wrote, newest last. What is checked is the file written and what
the lookups answer from it."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QMessageBox  # noqa: E402

from game import persistency  # noqa: E402
from game.companionlink import saveindex  # noqa: E402
from game.companionlink.liverecord import (  # noqa: E402
    MARKER_PREFIX,
    LiveRecord,
    MissionVerdict,
    SavedAt,
)
from game.companionlink.livestate import LiveStateContext  # noqa: E402
from game.companionlink.liveunitmap import LiveUnitMap  # noqa: E402
from game.companionlink.snapshot import LiveSnapshot  # noqa: E402
from game.game import Game  # noqa: E402
from qt_ui.campaignmission import CampaignMission  # noqa: E402
from tests.conftest import FakeCommands, FakeCompanion, new_game  # noqa: E402
from tests.test_dynamic_campaign_begin_continue import (  # noqa: E402,F401
    clock,
    mission_of,
)
from tests.test_dynamic_campaign_live_gui import (  # noqa: E402,F401
    Boxes,
    Window,
    app,
    boxes,
    commands,
    window,
)

CAMPAIGN = Path("resources/campaigns/golan_heights_lite.yaml")
#: The first save's wall clock.
T0 = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def nothing_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no index error told yet."""
    monkeypatch.setattr(saveindex, "_told", None)


@pytest.fixture
def folder(saved_games: Path) -> Iterator[Path]:
    """The saves folder, without an index before and after."""
    folder = persistency.save_dir()
    index = folder / saveindex.INDEX_NAME
    index.unlink(missing_ok=True)
    yield folder
    index.unlink(missing_ok=True)


def entries(folder: Path) -> list[dict[str, Any]]:
    data = json.loads((folder / saveindex.INDEX_NAME).read_text())
    assert isinstance(data, list)
    return data


def running(boot: str, session: int, marker: str, model_time: float) -> LiveSnapshot:
    """A snapshot of the mission `boot`/`session` carrying `marker`'s static."""
    return LiveSnapshot(
        minute=0,
        boot=boot,
        session=session,
        model_time=model_time,
        units=(),
        size=0,
        abs_time=datetime(2015, 6, 1, 8, 0),
        names=frozenset({MARKER_PREFIX + marker}),
    )


@pytest.fixture
def begun(folder: Path) -> Iterator[Game]:
    """A dynamic campaign that has begun, following its mission `boot-a`,
    session 1, the mission clock at 1000 s."""
    LiveStateContext.set(None)
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    game.pass_turn(no_action=True)
    record = game.live
    marker = record.new_marker()
    record.written(LiveUnitMap())
    a = running("boot-a", 1, marker, 1000.0)
    assert record.decide(a) is MissionVerdict.OWN
    clock = LiveStateContext.clock()
    clock.update(a, 0.0)
    clock.hold(0.0)
    yield game
    LiveStateContext.set(None)


def record_followed(
    marker: str, mission: tuple[str, int], model_time: float
) -> LiveRecord:
    """A record of campaign `c` whose save follows `marker`'s mission."""
    record = LiveRecord()
    record.campaign = "c"
    record.marker = marker
    record.map_marker = marker
    record.saved_at = SavedAt(mission, model_time, None)
    return record


def test_save_and_autosave_recorded(begun: Game, folder: Path, tmp_path: Path) -> None:
    game = begun
    record = game.live
    manual = str(tmp_path / "manual.retribution")
    game.savepath = manual

    assert persistency.save_game(game)
    assert persistency.autosave(game)

    autosave = str(persistency.dynamic_autosave_path())
    saved = entries(folder)
    assert [e["path"] for e in saved] == [manual, autosave]
    for e in saved:
        assert e["kind"] == "save"
        assert e["campaign"] == record.campaign
        assert e["marker"] == record.map_marker == record.marker
        assert e["written"] == record.marker
        assert (e["boot"], e["session"], e["model_time"]) == ("boot-a", 1, 1000.0)
        wall = datetime.fromisoformat(e["wall"])
        assert wall.tzinfo is not None and wall.utcoffset() == timedelta(0)
    assert saveindex.saved_wall(folder, manual) == datetime.fromisoformat(
        saved[0]["wall"]
    )

    assert persistency.save_game(game)
    again = entries(folder)
    assert [e["path"] for e in again] == [autosave, manual], "replaced, newest last"


def test_normal_campaign_and_turn_zero_not_recorded(
    folder: Path, tmp_path: Path
) -> None:
    for dynamic, turn in ((False, 1), (True, 0)):
        game = new_game(
            dynamic=dynamic, squadrons_start_full=True, campaign_file=CAMPAIGN
        )
        game.turn = turn
        game.savepath = str(tmp_path / f"{dynamic}.retribution")
        assert persistency.save_game(game)
        assert persistency.autosave(game)
    assert not (folder / saveindex.INDEX_NAME).exists()


def test_matching_save_newest_existing(folder: Path, tmp_path: Path) -> None:
    def save(
        name: str,
        marker: str,
        written: str,
        at: float,
        minutes: int,
        boot: str = "1764400000",
    ) -> str:
        path = tmp_path / name
        path.write_bytes(b"save")
        record = record_followed(marker, (boot, 2), at)
        record.marker = written
        saveindex.record_save(
            folder, str(path), record, T0 + timedelta(minutes=minutes)
        )
        return str(path)

    save("earlier-boot.retribution", "M", "M", 900.0, 0, boot="1764300000")
    save("newer.retribution", "other", "M", 200.0, 1)  # written M, not followed
    gone = save("gone.retribution", "M", "M", 300.0, 2)
    open_now = save("open.retribution", "M", "M", 400.0, 3)
    save("elsewhere.retribution", "N", "N", 500.0, 4)
    Path(gone).unlink()

    assert saveindex.matching_save(folder, "M", open_now) == "newer.retribution"
    assert saveindex.matching_save(folder, "M", None) == "open.retribution"
    assert saveindex.matching_save(folder, "absent", None) is None


def test_superseded_by_later_mission(folder: Path, tmp_path: Path) -> None:
    path = str(tmp_path / "s.retribution")
    record = record_followed("S", ("1764400000", 4), 600.0)

    assert saveindex.superseded(folder, record, T0), "no index: cannot tell"
    saveindex.record_mission(folder, record, "first.miz", T0 - timedelta(hours=1))
    saveindex.record_save(folder, path, record, T0)
    wall = saveindex.saved_wall(folder, path)
    assert wall == T0
    assert not saveindex.superseded(folder, record, wall)

    other = record_followed("X", ("1764400000", 4), 600.0)
    other.campaign = "another campaign"
    saveindex.record_mission(folder, other, "theirs.miz", T0 + timedelta(minutes=5))
    assert not saveindex.superseded(folder, record, wall), "another campaign's"

    record.marker = "T"
    saveindex.record_mission(folder, record, "next.miz", T0 + timedelta(minutes=10))
    assert saveindex.superseded(folder, record, wall)
    assert entries(folder)[-1] == {
        "kind": "mission",
        "campaign": "c",
        "marker": "T",
        "file": "next.miz",
        "wall": (T0 + timedelta(minutes=10)).isoformat(),
    }

    stranger = record_followed("S", ("1764400000", 4), 600.0)
    stranger.campaign = "no entry"
    assert saveindex.superseded(folder, stranger, wall), "no entry of its campaign"
    (folder / saveindex.INDEX_NAME).write_text("[]")
    assert saveindex.superseded(folder, record, wall), "empty index: cannot tell"


def test_superseded_by_its_own_later_write(folder: Path, tmp_path: Path) -> None:
    """A record that wrote a mission after the one it followed (its marker not
    its map marker) has the followed one superseded, though its save's wall
    is later than the write: a manual save during a hold."""
    path = str(tmp_path / "held.retribution")
    record = record_followed("S", ("1764400000", 4), 600.0)
    saveindex.record_mission(folder, record, "first.miz", T0 - timedelta(hours=1))
    record.marker = "T"
    saveindex.record_mission(folder, record, "next.miz", T0)
    saveindex.record_save(folder, path, record, T0 + timedelta(minutes=10))

    assert saveindex.superseded(folder, record, saveindex.saved_wall(folder, path))


def test_broken_index_ignored_and_rewritten(
    begun: Game, folder: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    index = folder / saveindex.INDEX_NAME
    index.write_text('"junk"')
    game = begun
    game.savepath = str(tmp_path / "after-junk.retribution")

    with caplog.at_level(logging.WARNING):
        assert saveindex.matching_save(folder, str(game.live.marker), None) is None
        assert persistency.save_game(game)

    assert [e["path"] for e in entries(folder)] == [game.savepath]
    told = [r.getMessage() for r in caplog.records if "Save index" in r.getMessage()]
    assert told == [f"Save index: {index} is malformed; treated as empty"]


def test_index_unwritable_save_still_succeeds(
    begun: Game, folder: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    index = folder / saveindex.INDEX_NAME
    index.unlink()  # the turn's autosave wrote it
    temporary = folder / (saveindex.INDEX_NAME + ".tmp")
    temporary.mkdir()  # the index cannot be written through it
    game = begun
    game.savepath = str(tmp_path / "unindexed.retribution")
    try:
        with caplog.at_level(logging.WARNING):
            assert persistency.save_game(game)
            assert persistency.save_game(game)
    finally:
        temporary.rmdir()

    assert Path(game.savepath).exists() and not index.exists()
    told = [r.getMessage() for r in caplog.records if "Save index" in r.getMessage()]
    assert len(told) == 1 and told[0].startswith(f"Save index: writing {index} failed")


def test_index_failing_never_fails_save(
    begun: Game,
    folder: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(*_args: Any) -> None:
        raise RuntimeError("no saves folder")

    monkeypatch.setattr(saveindex, "record_save", fail)
    game = begun
    game.savepath = str(tmp_path / "still-saved.retribution")

    with caplog.at_level(logging.WARNING):
        assert persistency.save_game(game)
        assert persistency.autosave(game)

    assert Path(game.savepath).exists()
    told = [r.getMessage() for r in caplog.records if "Save index" in r.getMessage()]
    assert told == [
        f"Save index: noting {game.savepath} failed",
        f"Save index: noting {persistency.dynamic_autosave_path()} failed",
    ]


def test_begin_and_continue_recorded(
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],
    mission_of: Callable[[Window], CampaignMission],
    commands: FakeCommands,
    boxes: Boxes,
    folder: Path,
) -> None:
    # Refused, so Continue need not wait for Begin's mission.
    commands.load_refuse = (503, "campaign: hook link down")
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    w = window(serve([]), game)
    mission = mission_of(w)
    boxes.answer = QMessageBox.StandardButton.Ok

    mission.begin()
    first, begun_marker = game.live.mission_file, game.live.marker
    w.wait_for(lambda: mission.load_failed == first)
    mission.continue_()

    second = game.live.mission_file
    assert second is not None and second != first
    written = [
        (e["campaign"], e["marker"], e["file"])
        for e in entries(folder)
        if e["kind"] == "mission"
    ]
    campaign = game.live.campaign
    assert written == [
        (campaign, begun_marker, first),
        (campaign, game.live.marker, second),
    ]


def test_index_failing_never_fails_begin(
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],
    mission_of: Callable[[Window], CampaignMission],
    commands: FakeCommands,
    boxes: Boxes,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(*_args: Any) -> None:
        raise RuntimeError("no saves folder")

    monkeypatch.setattr(saveindex, "record_mission", fail)
    game = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    w = window(serve([]), game)
    mission = mission_of(w)
    boxes.answer = QMessageBox.StandardButton.Ok

    with caplog.at_level(logging.WARNING):
        mission.begin()

    file = game.live.mission_file
    assert file is not None and persistency.mission_path_for(file).exists()
    w.wait_for(lambda: commands.loads == [file])
    told = [r.getMessage() for r in caplog.records if "Save index" in r.getMessage()]
    assert told == [f"Save index: noting {file} failed"]


def test_index_trimmed(folder: Path, tmp_path: Path) -> None:
    record = record_followed("M", ("1764400000", 1), 0.0)
    for n in range(205):
        saveindex.record_save(
            folder, str(tmp_path / f"{n}.retribution"), record, T0 + timedelta(n)
        )

    kept = entries(folder)
    assert len(kept) == saveindex.INDEX_KEPT == 200
    assert kept[0]["path"] == str(tmp_path / "5.retribution")
    assert kept[-1]["path"] == str(tmp_path / "204.retribution")
