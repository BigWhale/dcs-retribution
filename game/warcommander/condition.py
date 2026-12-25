"""The condition of an air-defence site: in words, as the generals read it, and whether
it is crippled.

It is worked out from the site's units: all it has, the dead ones too, in all its groups.
"""

from __future__ import annotations

from collections import Counter
from enum import Enum
from typing import Optional

from game.data.radar_db import LAUNCHER_TRACKER_PAIRS, TELARS
from game.data.units import UnitClass
from game.theater.theatergroundobject import TheaterGroundObject
from game.theater.theatergroup import TheaterUnit
from game.utils import Distance, meters, nautical_miles

#: How far the radar-guided missiles of a crippled site reach at most.
_CRIPPLED_REACH = nautical_miles(5)


class _Kind(Enum):
    """What the units that matter are called, in the order they are told."""

    TRACK_RADAR = "track radar"
    SEARCH_RADAR = "search radar"
    #: It searches and tracks.
    RADAR = "radar"
    LAUNCHER = "launcher"
    #: A launcher that needs no other radar.
    OWN_RADAR = "launcher with its own radar"
    COMMAND_POST = "command post"


_RADARS = (_Kind.TRACK_RADAR, _Kind.SEARCH_RADAR, _Kind.RADAR)


def is_crippled(site: TheaterGroundObject) -> bool:
    """Whether losses left the site's radar-guided missiles little or no reach. A site
    that never had any is not; nor is one with point defence that reaches farther."""
    reach = _radar_guided_reach(site)
    return reach <= _CRIPPLED_REACH and reach < _radar_guided_reach(site, whole=True)


def _radar_guided_reach(site: TheaterGroundObject, whole: bool = False) -> Distance:
    return max(
        (g.max_threat_range(radar_only=True, whole=whole) for g in site.groups),
        default=meters(0),
    )


def what_is_missing(site: TheaterGroundObject) -> str:
    """Such as "no search radar, no command post"; "" when nothing it needs is gone."""
    living, total = _count(site)
    return ", ".join(
        f"no {kind.value}"
        for kind in (*_RADARS, _Kind.COMMAND_POST)
        if total[kind] and not living[kind]
    )


def what_is_left(site: TheaterGroundObject) -> str:
    """Such as "left: 1 of 1 track radar, 2 of 6 launchers, 9 of 14 units"; "" for a
    site that lost nothing."""
    if site.alive_unit_count == site.unit_count:
        return ""
    living, total = _count(site)
    parts = [
        _of(living[kind], total[kind], kind.value) for kind in _RADARS if living[kind]
    ]
    for kind in (_Kind.LAUNCHER, _Kind.OWN_RADAR):
        if total[kind]:
            # Beside others they are the site's point defence.
            mixed = kind is _Kind.OWN_RADAR and total[_Kind.LAUNCHER]
            noun = "point-defence launcher" if mixed else "launcher"
            parts.append(_of(living[kind], total[kind], noun))
            if kind is _Kind.OWN_RADAR:
                parts.append("each with its own radar")
    parts.append(_of(site.alive_unit_count, site.unit_count, "unit"))
    return f"left: {', '.join(parts)}"


def _of(living: int, total: int, noun: str) -> str:
    return f"{living} of {total} {noun}{'s' if total > 1 else ''}"


def _count(site: TheaterGroundObject) -> tuple[Counter[_Kind], Counter[_Kind]]:
    """How many units of each kind live, and how many the site has."""
    living: Counter[_Kind] = Counter()
    total: Counter[_Kind] = Counter()
    for unit in site.units:
        kind = _kind(unit)
        if kind is not None:
            total[kind] += 1
            living[kind] += unit.alive
    return living, total


def _kind(unit: TheaterUnit) -> Optional[_Kind]:
    if unit.is_track_radar:
        return _Kind.RADAR if unit.is_search_radar else _Kind.TRACK_RADAR
    if unit.is_search_radar:
        return _Kind.SEARCH_RADAR
    if unit.type in TELARS:
        return _Kind.OWN_RADAR
    if unit.type in LAUNCHER_TRACKER_PAIRS:
        return _Kind.LAUNCHER
    unit_type = unit.unit_type
    if unit_type is None:
        return None
    if unit_type.unit_class is UnitClass.LAUNCHER:
        return _Kind.LAUNCHER  # one without a pair, as of the IRIS-T
    if unit_type.unit_class is UnitClass.COMMAND_POST:
        return _Kind.COMMAND_POST
    return None
