"""A minute snapshot of the running mission, as DCS Companion streams it.

The companion serves each snapshot as one JSON envelope: `minute`, `boot`,
`session`, `modelTime`, `readSince`, `takenAt` and the mission's state in
`state` (`meta`, `groups`, `statics`, `airbases`). The state is not one moment:
the companion reads the mission in slices, so a record can be up to about a
minute older than `modelTime`. `readSince` is the model time every group,
static and airbase was read at or after (`modelTime` on a snapshot read in one
go). Only what the map needs is kept: every unit of every group and every
static that still exists, with its position, motion, side and life; the
mission's absolute time (`meta.date` plus `meta.absTime`); when the companion
took it (`takenAt`) and its oldest read (`readSince`); and the ids and names
the mission already uses, so a spawn can pick new ones and name what is there
by its id.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple, Optional

log = logging.getLogger("game.companionlink")

#: A group's `cat` as a unit category; anything else (a train) is ground.
CATEGORIES = {0: "plane", 1: "helicopter", 2: "ground", 3: "ship"}


@dataclass(frozen=True)
class LiveUnit:
    name: str
    group: str  # "" for statics
    category: str  # "plane" | "helicopter" | "ground" | "ship" | "static"
    type: str
    side: int  # 0 neutral, 1 red, 2 blue
    x: float  # map metres, north
    y: float  # map metres, east
    alt: float  # metres
    heading: float  # degrees
    speed: float  # m/s
    in_air: bool
    player: Optional[str]
    #: Planes and helicopters: a fraction of internal fuel, over 1 with fuel
    #: in external tanks; None when the tick has none.
    fuel: Optional[float] = None
    #: Planes and helicopters: (DCS weapon type, count) per weapon; None when
    #: the tick has none, which means the unit carries none.
    ammo: Optional[tuple[tuple[str, int], ...]] = None
    #: The unit's life now; None when the snapshot has none.
    life: Optional[float] = None
    #: A group's unit: its initial life; None when the snapshot has none
    #: (statics never have it).
    life0: Optional[float] = None


@dataclass(frozen=True)
class LiveSnapshot:
    minute: int
    boot: str
    session: int
    model_time: float
    units: tuple[LiveUnit, ...]  # groups' units, then statics with exists true
    size: int  # bytes of the event's data
    #: meta.date + meta.absTime; None when meta lacks them.
    abs_time: Optional[datetime] = None
    #: The highest group id in the snapshot.
    max_group_id: int = 0
    #: The highest unit or static id (gone statics included).
    max_unit_id: int = 0
    #: Every group, unit and static name (gone statics included).
    names: frozenset[str] = frozenset()
    #: Every group's id by its name.
    group_ids: Mapping[str, int] = field(
        default_factory=dict, repr=False, compare=False
    )
    #: The id of every unit of a group, static (gone ones included) and
    #: airbase by its name. A ship or a pad that is an airbase too has the id
    #: of its unit or static.
    unit_ids: Mapping[str, int] = field(default_factory=dict, repr=False, compare=False)
    #: When the companion took it (`takenAt`, UTC); None when the envelope
    #: lacks it or it is not a time.
    taken_at: Optional[datetime] = None
    #: Every group, static and airbase in it was read at or after this model
    #: time (`readSince`); `model_time` when the envelope lacks it, or when
    #: not given (a snapshot read in one go).
    read_since: float = math.nan
    #: The envelope's bytes, zlib-compressed by the link on its thread; empty
    #: when the snapshot was not read by the link.
    packed: bytes = field(default=b"", repr=False, compare=False)

    def __post_init__(self) -> None:
        if math.isnan(self.read_since):
            object.__setattr__(self, "read_since", self.model_time)

    @property
    def unit_count(self) -> int:
        """The units that are not statics."""
        return sum(1 for u in self.units if u.category != "static")


def oldest_read(snapshot: LiveSnapshot) -> Optional[datetime]:
    """The mission time every record of the snapshot was read at or after."""
    if snapshot.abs_time is None:
        return None
    return snapshot.abs_time - timedelta(
        seconds=snapshot.model_time - snapshot.read_since
    )


def parse_snapshot(data: str) -> LiveSnapshot:
    """The snapshot in an envelope; ValueError on bad JSON or envelope.

    A group, unit or static that cannot be read is skipped (logged at debug),
    so one odd object never costs the whole minute.
    """
    env = json.loads(data)
    if not isinstance(env, dict):
        raise ValueError("snapshot: not a JSON object")
    minute = _envelope_int(env, "minute")
    boot = env.get("boot")
    if not isinstance(boot, str):
        raise ValueError("snapshot: missing boot")
    session = _envelope_int(env, "session")
    model_time = _number(env.get("modelTime"))
    if model_time is None:
        raise ValueError("snapshot: missing modelTime")
    read_since = _number(env.get("readSince"))
    state = env.get("state")
    if not isinstance(state, dict):
        raise ValueError("snapshot: missing state")

    units: list[LiveUnit] = []
    for g in _list(state, "groups"):
        try:
            units.extend(_group_units(g))
        except (KeyError, TypeError, ValueError) as e:
            log.debug("companion snapshot: group skipped: %s", e)
    for s in _list(state, "statics"):
        try:
            static = _static(s)
        except (KeyError, TypeError, ValueError) as e:
            log.debug("companion snapshot: static skipped: %s", e)
            continue
        if static is not None:
            units.append(static)

    used = _ids_and_names(state)
    return LiveSnapshot(
        minute=minute,
        boot=boot,
        session=session,
        model_time=model_time,
        units=tuple(units),
        size=len(data.encode("utf-8")),
        abs_time=_abs_time(state.get("meta")),
        max_group_id=used.max_group_id,
        max_unit_id=used.max_unit_id,
        names=used.names,
        group_ids=used.group_ids,
        unit_ids=used.unit_ids,
        taken_at=_utc(env.get("takenAt")),
        read_since=model_time if read_since is None else read_since,
    )


def _utc(v: Any) -> Optional[datetime]:
    """An ISO time such as `2026-11-21T19:40:12.345Z`, UTC; None for anything
    else. A time without an offset is taken as UTC."""
    if not isinstance(v, str):
        return None
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        return None
    if t.tzinfo is None:
        return t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc)


def _abs_time(meta: Any) -> Optional[datetime]:
    """meta.date plus meta.absTime; None when either is missing or bad."""
    if not isinstance(meta, dict):
        return None
    seconds = _number(meta.get("absTime"))
    date = meta.get("date")
    if seconds is None or not isinstance(date, dict):
        return None
    parts: list[int] = []
    for key in ("Year", "Month", "Day"):
        v = date.get(key)
        if not isinstance(v, int) or isinstance(v, bool):
            return None
        parts.append(v)
    try:
        year, month, day = parts
        return datetime(year, month, day) + timedelta(seconds=seconds)
    except (ValueError, OverflowError) as e:
        log.debug("companion snapshot: bad mission time: %s", e)
        return None


class _Used(NamedTuple):
    """The ids and names a mission uses (`LiveSnapshot`'s fields)."""

    max_group_id: int
    max_unit_id: int
    names: frozenset[str]
    group_ids: dict[str, int]
    unit_ids: dict[str, int]


def _ids_and_names(state: dict[str, Any]) -> _Used:
    """The highest group id, the highest unit or static id, every name, and
    the ids by name.

    Read from the raw lists, so an object the map skips still counts. An
    airbase counts only in the ids by name.
    """
    max_group = 0
    max_unit = 0
    names: set[str] = set()
    group_ids: dict[str, int] = {}
    unit_ids: dict[str, int] = {}

    def note(obj: dict[str, Any], ids: dict[str, int]) -> int:
        name = obj.get("name")
        i = obj.get("id")
        if not isinstance(i, int) or isinstance(i, bool):
            i = 0
        if isinstance(name, str):
            names.add(name)
            if i > 0:
                ids.setdefault(name, i)
        return i

    for g in _list(state, "groups"):
        if not isinstance(g, dict):
            continue
        max_group = max(max_group, note(g, group_ids))
        units = g.get("units")
        for u in units if isinstance(units, list) else []:
            if isinstance(u, dict):
                max_unit = max(max_unit, note(u, unit_ids))
    for s in _list(state, "statics"):
        if isinstance(s, dict):
            max_unit = max(max_unit, note(s, unit_ids))
    used = frozenset(names)
    # Last, so an airbase's id never replaces its ship's or pad's; not in
    # `names`, and the highest ids are DCS's units' only.
    for a in _list(state, "airbases"):
        if isinstance(a, dict):
            note(a, unit_ids)
    return _Used(max_group, max_unit, used, group_ids, unit_ids)


def _envelope_int(env: dict[str, Any], key: str) -> int:
    v = env.get(key)
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError(f"snapshot: missing {key}")
    return v


def _list(state: dict[str, Any], key: str) -> list[Any]:
    v = state.get(key)
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValueError(f"snapshot: state.{key} is not a list")
    return v


def _number(v: Any) -> Optional[float]:
    """v as a finite float; None for null, a missing field or anything else."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _required(obj: dict[str, Any], key: str) -> float:
    v = _number(obj.get(key))
    if v is None:
        raise ValueError(f"no {key}")
    return v


def _text(obj: dict[str, Any], key: str) -> str:
    v = obj.get(key)
    if not isinstance(v, str):
        raise ValueError(f"no {key}")
    return v


def _side(obj: dict[str, Any]) -> int:
    v = obj.get("side")
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def _group_units(g: Any) -> list[LiveUnit]:
    if not isinstance(g, dict):
        raise ValueError("group is not an object")
    name = _text(g, "name")
    cat = g.get("cat")
    category = CATEGORIES.get(cat, "ground") if isinstance(cat, int) else "ground"
    side = _side(g)
    units = g.get("units") or []
    if not isinstance(units, list):
        raise ValueError(f"group {name}: units is not a list")
    aircraft = category in ("plane", "helicopter")
    out: list[LiveUnit] = []
    for u in units:
        try:
            if not isinstance(u, dict):
                raise ValueError("unit is not an object")
            player = u.get("player")
            out.append(
                LiveUnit(
                    name=_text(u, "name"),
                    group=name,
                    category=category,
                    type=_text(u, "type"),
                    side=side,
                    x=_required(u, "x"),
                    y=_required(u, "y"),
                    alt=_number(u.get("alt")) or 0.0,
                    heading=_number(u.get("hdg")) or 0.0,
                    speed=_number(u.get("spd")) or 0.0,
                    in_air=u.get("inAir") is True,
                    player=player if isinstance(player, str) and player else None,
                    fuel=_number(u.get("fuel")) if aircraft else None,
                    ammo=_ammo(u.get("ammo")) if aircraft else None,
                    life=_number(u.get("life")),
                    life0=_number(u.get("life0")),
                )
            )
        except (KeyError, TypeError, ValueError) as e:
            log.debug("companion snapshot: unit of group %s skipped: %s", name, e)
    return out


def _ammo(v: Any) -> Optional[tuple[tuple[str, int], ...]]:
    """A unit's `ammo` as (weapon type, count) pairs; None when it is not a
    list. An entry that is not a [str, int] pair is skipped."""
    if not isinstance(v, list):
        return None
    return tuple(
        (w[0], w[1])
        for w in v
        if isinstance(w, list)
        and len(w) == 2
        and isinstance(w[0], str)
        and isinstance(w[1], int)
        and not isinstance(w[1], bool)
    )


def _static(s: Any) -> Optional[LiveUnit]:
    if not isinstance(s, dict):
        raise ValueError("static is not an object")
    if s.get("exists") is not True:
        return None
    return LiveUnit(
        name=_text(s, "name"),
        group="",
        category="static",
        type=_text(s, "type"),
        side=_side(s),
        x=_required(s, "x"),
        y=_required(s, "y"),
        alt=_number(s.get("alt")) or 0.0,
        heading=_number(s.get("hdg")) or 0.0,
        speed=0.0,
        in_air=False,
        player=None,
        life=_number(s.get("life")),
    )
