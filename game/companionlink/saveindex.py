"""The save index beside a dynamic campaign's saves: `dynamic-saves.json` in
`persistency.save_dir()`, a JSON list, newest last, of what was written.

- A save (every manual save and autosave of a dynamic campaign that has
  begun): `kind: "save"`, `path` (as saved), `campaign`, `marker` (the
  record's `map_marker`: the mission followed), `written` (the record's
  `marker`: the newest mission written), `boot`, `session` (the save's
  `saved_at.mission`, null when none was followed), `model_time`
  (`saved_at.model_time`) and `wall` (UTC, ISO 8601).
- A mission written (Begin and Continue, after the file is written):
  `kind: "mission"`, `campaign`, `marker`, `file`, `wall`.

An entry for the same `path` replaces the older one; at most `INDEX_KEPT`
entries are kept, the oldest dropped. The index is written through
`<name>.tmp` and a rename, after the save itself succeeded. A missing index
is empty; an unreadable or malformed one is treated as empty and written
again whole on the next save. Nothing here raises: a failure is logged
(`Save index: …`, once per distinct error) and never fails the save.

A pick-up asks it for the newest save of a running mission (`matching_save`)
and whether a save's mission was replaced by a later Begin or Continue
(`superseded`: also when the save's record holds a newer mission written than
the one it followed); when the index cannot tell, the mission counts as
replaced.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from game.companionlink.liverecord import LiveRecord

log = logging.getLogger("game.companionlink")

#: The index file's name, in the saves folder.
INDEX_NAME = "dynamic-saves.json"
#: The most entries kept.
INDEX_KEPT = 200

# The error told last; cleared by a write that succeeded.
_told: Optional[str] = None


def record_save(folder: Path, path: str, record: LiveRecord, wall: datetime) -> None:
    """Notes the save written to `path` of the game whose live record is
    `record`, at `wall`; it replaces an older entry for the same path."""
    mission = record.saved_at.mission
    entry = {
        "kind": "save",
        "path": path,
        "campaign": record.campaign,
        "marker": record.map_marker,
        "written": record.marker,
        "boot": mission[0] if mission is not None else None,
        "session": mission[1] if mission is not None else None,
        "model_time": record.saved_at.model_time,
        "wall": _utc(wall),
    }
    same = _same_path(path)
    entries = [
        e
        for e in _read(folder)
        if not (e["kind"] == "save" and _same_path(e["path"]) == same)
    ]
    _write(folder, entries + [entry])


def record_mission(folder: Path, record: LiveRecord, file: str, wall: datetime) -> None:
    """Notes the mission written to `file` under the record's newest marker,
    at `wall`."""
    entry = {
        "kind": "mission",
        "campaign": record.campaign,
        "marker": record.marker,
        "file": file,
        "wall": _utc(wall),
    }
    _write(folder, _read(folder) + [entry])


def matching_save(folder: Path, marker: str, exclude: Optional[str]) -> Optional[str]:
    """The file name of the newest save of the mission carrying `marker`
    (followed or written last at the save), by its mission (`boot`,
    `session`), then its model time, then its wall time; only a save whose
    file still exists and is not `exclude` (the save open now). None when
    there is none."""
    excluded = _same_path(exclude) if exclude is not None else None
    found = [
        e
        for e in _read(folder)
        if e["kind"] == "save"
        and marker in (e["marker"], e["written"])
        and _same_path(e["path"]) != excluded
        and Path(e["path"]).exists()
    ]
    if not found:
        return None
    newest = max(found, key=_progress)
    return Path(newest["path"]).name


def saved_wall(folder: Path, path: str) -> Optional[datetime]:
    """When the save at `path` was written, as the index has it; None when
    the index has no entry for it."""
    same = _same_path(path)
    for e in reversed(_read(folder)):
        if e["kind"] == "save" and _same_path(e["path"]) == same:
            return datetime.fromisoformat(e["wall"])
    return None


def superseded(
    folder: Path, record: LiveRecord, saved_wall: Optional[datetime]
) -> bool:
    """Whether the save's mission (the record's `map_marker`) was replaced: the
    record itself holds a later mission written (its `marker` differs from
    its `map_marker`), or a mission of the record's campaign under another
    marker was written after the save (`saved_wall`). True also when the
    index cannot tell: it is missing, unreadable, malformed or holds no entry
    of the campaign, or the save's wall time is not known."""
    if record.marker != record.map_marker:
        # Written after the mission followed, whatever the walls say (a
        # manual save during a hold gets a later wall).
        return True
    own = [e for e in _read(folder) if e["campaign"] == record.campaign]
    if not own or saved_wall is None:
        return True
    return any(
        e["kind"] == "mission"
        and e["marker"] != record.map_marker
        and datetime.fromisoformat(e["wall"]) > saved_wall
        for e in own
    )


def _progress(entry: dict[str, Any]) -> tuple[Any, ...]:
    """How far a save's game had come: its mission (`boot` is the DCS run's
    start in Unix seconds), then its model time, then its wall time; a save
    following no mission comes first."""
    model_time = entry["model_time"]
    return (
        entry["boot"] is not None,
        entry["boot"] or "",
        entry["session"] if entry["session"] is not None else -1,
        model_time if model_time is not None else -math.inf,
        datetime.fromisoformat(entry["wall"]),
    )


def _utc(wall: datetime) -> str:
    return wall.astimezone(timezone.utc).isoformat()


def _same_path(path: str) -> str:
    """`path` in a form two spellings of the same file share."""
    return os.path.normcase(os.path.abspath(path))


def _read(folder: Path) -> list[dict[str, Any]]:
    """The index's entries; empty when it is missing, unreadable or
    malformed (the latter two told)."""
    index = folder / INDEX_NAME
    try:
        text = index.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as e:
        _tell(f"Save index: reading {index} failed: {e}; treated as empty")
        return []
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, list) or not all(_valid(e) for e in data):
        _tell(f"Save index: {index} is malformed; treated as empty")
        return []
    return data


def _valid(entry: Any) -> bool:
    """Whether `entry` is a whole save or mission entry."""
    if not isinstance(entry, dict):
        return False
    common = (
        isinstance(entry.get("campaign"), str)
        and _optional(entry, "marker", str)
        and _wall(entry.get("wall"))
    )
    if not common:
        return False
    if entry.get("kind") == "mission":
        return isinstance(entry.get("file"), str)
    if entry.get("kind") != "save":
        return False
    return (
        isinstance(entry.get("path"), str)
        and _optional(entry, "written", str)
        and _optional(entry, "boot", str)
        and _optional(entry, "session", int)
        and _optional(entry, "model_time", (int, float))
    )


def _optional(entry: dict[str, Any], key: str, kind: Any) -> bool:
    """Whether `entry[key]` is present and null or of `kind` (a bool is not a
    number here)."""
    if key not in entry:
        return False
    value = entry[key]
    return value is None or (isinstance(value, kind) and not isinstance(value, bool))


def _wall(value: Any) -> bool:
    """Whether `value` is a wall time with its zone."""
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _write(folder: Path, entries: list[dict[str, Any]]) -> None:
    """Writes the index whole, the newest `INDEX_KEPT` entries, through a
    temporary file and a rename; a failure is told."""
    global _told
    index = folder / INDEX_NAME
    temporary = folder / (INDEX_NAME + ".tmp")
    try:
        with open(temporary, "w", encoding="utf-8") as f:
            json.dump(entries[-INDEX_KEPT:], f, indent=1)
        os.replace(temporary, index)
    except (OSError, TypeError, ValueError) as e:
        _tell(f"Save index: writing {index} failed: {e}")
        with contextlib.suppress(OSError):
            temporary.unlink(missing_ok=True)
        return
    _told = None


def _tell(message: str) -> None:
    """Logs `message` unless it is the error told last."""
    global _told
    if message != _told:
        log.warning("%s", message)
        _told = message
