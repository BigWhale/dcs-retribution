"""Stop conditions and commands in place of the triggers a launched group lacks.

Retribution's generator ends orbits and escorts with mission triggers: one sets
the flag an orbit stops on when its time is up, one sends a SEAD escort to its
split point when the flight it protects splits or is dead. A group spawned into
a running mission brings no triggers, so `replace_triggers` writes the same
into the group's table: Lua conditions, which DCS evaluates itself, and a
command after the escort task.

DCS suspends an escort task while the escorted flight attacks, and the escort
then flies its own route. One that passes its hold point meanwhile would go on
to the split point and home, so the escort task stands at the hold point too.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Optional

#: The split point's name, which `STRUCTURAL_WAYPOINT_NAMES` keeps from renames.
_SPLIT = "SPLIT"


def replace_triggers(
    group: dict[str, Any],
    *,
    flag: str,
    escorted: Optional[str],
    escort_hold: Optional[int] = None,
) -> None:
    """Makes the tasks of a pydcs group table end without mission triggers.

    `flag` is the user flag the escorted flight sets at its split point, and
    `escorted` its group's name in the running mission, None when the group has
    no `Escort` task. `escort_hold` is the number of the point an escort holds
    at, None when it has none or is to have no task there. The table's times
    are the running mission's model times, and its ids that mission's.
    - An orbit stops at its time, by a condition: the plain `time`, which it
      keeps, does not work in DCS.
    - An escort stops once the flag is set or the escorted group is gone, and
      the group then switches to its split point. Both the task and the switch
      are copied to `escort_hold`, after the tasks there.
    - The `SwitchWaypoint` that a trigger would push goes from the group's own
      tasks.
    """
    points: dict[int, dict[str, Any]] = group["route"]["points"]
    split = next((n for n, p in points.items() if p.get("name") == _SPLIT), None)
    escort: list[dict[str, Any]] = []
    for point in points.values():
        combo = point["task"]["params"]
        tasks: list[dict[str, Any]] = []
        for task in combo["tasks"].values():
            tasks.append(task)
            if task["id"] != "ControlledTask":
                continue
            kind = task["params"]["task"]["id"]
            if kind == "Orbit":
                stop = task["params"]["stopCondition"]
                _stop_if(task, f"return timer.getTime() >= {stop['time']}")
            elif kind == "Escort" and escorted is not None:
                _stop_if(task, _escort_over(flag, escorted))
                escort = [task]
                if split is not None:
                    escort.append(_switch_to(split))
                tasks.extend(escort[1:])
        combo["tasks"] = _numbered(tasks)

    if escort_hold is not None:
        combo = points[escort_hold]["task"]["params"]
        combo["tasks"] = _numbered([*combo["tasks"].values(), *deepcopy(escort)])

    group["tasks"] = _numbered(
        [t for t in group["tasks"].values() if not _is_switch(t)]
    )


def _stop_if(task: dict[str, Any], condition: str) -> None:
    """The controlled task stops on the Lua condition, not on a user flag."""
    stop = task["params"]["stopCondition"]
    stop.pop("userFlag", None)
    stop.pop("userFlagValue", None)
    stop["condition"] = condition


def _escort_over(flag: str, escorted: str) -> str:
    name = escorted.replace("\\", "\\\\").replace("'", "\\'")
    return (
        f"local g = Group.getByName('{name}') "
        f"local f = trigger.misc.getUserFlag('{flag}') "
        "return f == 1 or f == true or g == nil or g:getSize() == 0"
    )


def _switch_to(waypoint: int) -> dict[str, Any]:
    """The command to go on to a waypoint, counted from 1 as the generator's."""
    return {
        "id": "WrappedAction",
        "auto": False,
        "enabled": True,
        "params": {
            "action": {
                "id": "SwitchWaypoint",
                "params": {"goToWaypointIndex": waypoint},
            }
        },
    }


def _is_switch(task: dict[str, Any]) -> bool:
    return (
        task["id"] == "WrappedAction"
        and task["params"]["action"]["id"] == "SwitchWaypoint"
    )


def _numbered(tasks: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """The tasks as a pydcs list, each with its place in it."""
    for number, task in enumerate(tasks, 1):
        task["number"] = number
    return dict(enumerate(tasks, 1))
