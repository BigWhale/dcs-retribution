"""The altitude of an attack, as DCS counts it: from the ground at its target.

Retribution plans it above sea level, and DCS adds the target's ground (measured on
lake). So a flight meant to be below the clouds climbs into them, where its AI may drop
the attack. The target's ground, from a snapshot, is taken off: from a launched flight's
group table (`game.companionlink.flightspawn`), and from the flights a restored mission
puts back in the air (`above_ground_again`).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection
from typing import Any, TYPE_CHECKING

from dcs import Mission
from dcs.unitgroup import FlyingGroup

from game.companionlink.snapshot import LiveSnapshot
from game.utils import feet

if TYPE_CHECKING:
    from game.ato.flight import Flight

#: The lowest an attack is ordered above its target's ground, in metres, though the
#: clouds may be lower there.
_LOWEST_ATTACK = feet(500).meters

#: How far from a bombed place something may stand to tell the ground there, in metres.
_SAME_GROUND = 1000


class Ground:
    """The height of the ground, by what stands on it in a snapshot."""

    def __init__(self, snapshot: LiveSnapshot) -> None:
        self._standing = [
            u for u in snapshot.units if u.category in ("ground", "static")
        ]
        self._groups: dict[str, float] = {}
        for unit in self._standing:
            if unit.group:
                highest = self._groups.get(unit.group, unit.alt)
                self._groups[unit.group] = max(unit.alt, highest)

    def under(self, group: str) -> float:
        """Under the highest unit of the group; 0 when it is not there."""
        return self._groups.get(group, 0)

    def at(self, x: float, y: float) -> float:
        """Under what stands nearest; 0 when nothing is near."""
        near = [(math.hypot(u.x - x, u.y - y), u.alt) for u in self._standing]
        distance, alt = min(near, default=(math.inf, 0.0))
        return alt if distance <= _SAME_GROUND else 0


def attack_of(task: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The task's id and parameters, or those of the one it controls."""
    if task == "ControlledTask":
        return params["task"]["id"], params["task"]["params"]
    return task, params


def above_ground(
    task: str, params: dict[str, Any], ground: Ground, group_name: Callable[[int], str]
) -> None:
    """Makes the altitude of an `AttackGroup` or `Bombing` task one above the ground at
    its target. `group_name` tells a group's name by its id."""
    if task not in ("AttackGroup", "Bombing") or not params.get("altitudeEnabled"):
        return
    if task == "Bombing":
        height = ground.at(params["x"], params["y"])
    else:
        height = ground.under(group_name(params["groupId"]))
    altitude = params["altitude"]
    params["altitude"] = max(altitude - height, min(altitude, _LOWEST_ATTACK))


def above_ground_again(
    mission: Mission, flights: Collection[Flight], snapshot: LiveSnapshot
) -> None:
    """Does so for the generated groups of a restored mission's flights. A waypoint
    above the ground has its tasks so already."""
    ground = Ground(snapshot)

    def group_name(group_id: int) -> str:
        group = mission.find_group_by_id(group_id)
        return "" if group is None else str(group.name)

    for flight in flights:
        group = mission.find_group_by_id(flight.group_id)
        if not isinstance(group, FlyingGroup):
            continue
        for point in group.points:
            if point.alt_type == "BARO":
                for task in point.tasks:
                    inner = attack_of(task.id, task.params)
                    above_ground(*inner, ground, group_name)
