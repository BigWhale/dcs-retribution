"""What a capture deletes, removed from the running mission too.

A captured base's ground objects that cannot be captured (air defences, vehicle
groups, ships) leave Retribution at once (`ControlPoint.capture`), while their groups
would fight on in DCS. `apply_entries` notes their units in
`game.live.deleted_units`, saved with the game. Every followed snapshot that still
shows a group of them has it despawned (`POST /v1/despawn`), so one that failed
(the link was down, a player was in the group) is asked for again at the next
snapshot, after a pick-up too. A mission written later does not have them.

The same removes the battle groups that are lost behind the enemy's line
(`game.companionlink.livelosses.write_off`).

Buildings go over to the new owner and stay. So do a motorpool's vehicles, which are
the base's armor, and what a site has as statics: a despawn takes groups only.
"""

from __future__ import annotations

import logging
from typing import Iterable, Sequence, TYPE_CHECKING

from game.companionlink.commands import CommandError, CompanionCommands
from game.companionlink.liveunitmap import LiveUnitMap
from game.companionlink.snapshot import LiveSnapshot
from game.theater import ControlPoint, TheaterUnit

if TYPE_CHECKING:
    from game import Game

log = logging.getLogger("game.companionlink")


def units_at(
    name_map: LiveUnitMap, bases: Sequence[ControlPoint]
) -> dict[str, TheaterUnit]:
    """The units of the bases' ground objects, by their names in the mission."""
    return {
        name: mapping.theater_unit
        for name, mapping in name_map.theater_objects.items()
        if any(mapping.theater_unit.ground_object.control_point is b for b in bases)
        and not is_deleted(mapping.theater_unit)
    }


def is_deleted(unit: TheaterUnit) -> bool:
    """Whether the unit's ground object does not have it any more."""
    return not any(u is unit for u in unit.ground_object.units)


def groups_to_remove(game: Game, snapshot: LiveSnapshot) -> list[str]:
    """The groups in the snapshot whose units a capture deleted."""
    deleted = game.live.deleted_units
    return sorted({u.group for u in snapshot.units if u.group and u.name in deleted})


def remove_groups(
    commands: CompanionCommands, names: Iterable[str], told: dict[str, str]
) -> None:
    """Despawns the groups, in order; blocks (run on a worker thread). A refused
    one (`409`) is passed over, any other failure ends it. `told` has the last
    failure of each group, so that asking again does not log it again."""
    for name in names:
        try:
            commands.despawn(name)
        except CommandError as e:
            if told.get(name) != str(e):
                told[name] = str(e)
                log.warning(
                    "Capture: %r was not removed from the mission (%s); asking again "
                    "at the next snapshot",
                    name,
                    e,
                )
            if e.status != 409:
                return
