"""The attack of fighters on the groups of the incursion they are sent against
(`Flight.intercepts`).

A waypoint's tasks start when the group reaches it. So that the fighters go for them
from the start on, the attack stands on the first two points of their route (a direct
route has no waypoint before the racetrack), and once more where they hold, before the
CAP's own tasks there. A launch puts it into the group table
(`game.companionlink.flightspawn`), a restored mission into the generated groups
(`engage_again`), where the groups have new names and ids.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from typing import Any, Optional, TYPE_CHECKING

from dcs import Mission
from dcs.task import EngageGroup
from dcs.unitgroup import FlyingGroup

from game.naming import is_drone_name

if TYPE_CHECKING:
    from game.ato.flight import Flight

#: A task as `Task.dict()` has it.
TaskTable = Mapping[str, Any]


def attacks(group_ids: Iterable[int]) -> list[EngageGroup]:
    """The tasks to attack the groups with these ids. The fighters are told where they
    are (`visible`)."""
    tasks = []
    for group_id in group_ids:
        task = EngageGroup(group_id, visible=True)
        task.params["priority"] = 0  # the highest, as the CAP's
        tasks.append(task)
    return tasks


def attack_places(route: Sequence[Sequence[TaskTable]]) -> Iterator[tuple[int, int]]:
    """Where the attack goes, given the tasks of each point of the route: the point's
    index, and that of the task it stands before."""
    for index, tasks in enumerate(route):
        hold = _hold(tasks)
        if hold is not None:
            yield index, hold
        elif index < 2:
            yield index, len(tasks)


def engage_again(mission: Mission, flights: Collection[Flight]) -> None:
    """Has those of the flights that are on their way to an incursion, or hold, attack
    its groups again, or a drone. `flights` are all that a restored mission has, both sides', generated,
    their `live_group_name` still that of the mission before."""
    ids = {flight.live_group_name: flight.group_id for flight in flights}
    for coalition in mission.coalition.values():
        for country in coalition.countries.values():
            for drone in [*country.plane_group, *country.helicopter_group]:
                if is_drone_name(str(drone.name)):
                    ids[str(drone.name)] = drone.id
    for flight in flights:
        targets = [ids[name] for name in flight.intercepts if name in ids]
        group = mission.find_group_by_id(flight.group_id)
        if not targets or not isinstance(group, FlyingGroup):
            continue
        route = [[task.dict() for task in point.tasks] for point in group.points]
        if all(_hold(tasks) is None for tasks in route):
            continue  # on its way home
        for index, place in attack_places(route):
            group.points[index].tasks[place:place] = attacks(targets)


def _hold(tasks: Sequence[TaskTable]) -> Optional[int]:
    """The index of the first of a CAP's tasks where it holds."""
    for index, task in enumerate(tasks):
        if task["id"] == "EngageTargets" or (
            task["id"] == "ControlledTask" and task["params"]["task"]["id"] == "Orbit"
        ):
            return index
    return None
