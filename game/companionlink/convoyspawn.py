"""The request that puts a supply convoy into the running mission.

`request_for` makes it from a battle group that is not in the mission yet
(`BattleGroup.in_mission`), with the table Retribution writes into a mission for it
(`ArmyGenerator`, from a throwaway mission): each unit at its place, under its own name.
Its ids are free ones of the running mission.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dcs import Mission

from game.companionlink.commands import SpawnRequest
from game.companionlink.flightspawn import IdAllocator, plain, set_group_id
from game.companionlink.snapshot import LiveSnapshot
from game.missiongenerator.armygenerator import ArmyGenerator
from game.missiongenerator.missiondata import MissionData
from game.unitmap import UnitMap
from game.warcommander.army import BattleGroup

if TYPE_CHECKING:
    from game import Game


def request_for(
    game: Game, group: BattleGroup, snapshot: LiveSnapshot, ids: IdAllocator
) -> SpawnRequest:
    """`ids` is the snapshot's mission's, which the launches take theirs from too."""
    place = group.place
    assert place is not None  # A convoy is made with its units' places.
    mission = Mission(game.theater.terrain)
    generator = ArmyGenerator(mission, game, UnitMap(), MissionData())
    table = plain(generator.vehicle_group(group, place).dict())

    set_group_id(table, ids.reserve_group(snapshot))
    units = table["units"].values()
    for unit, unit_id in zip(units, ids.take_units(snapshot, len(units))):
        unit["unitId"] = unit_id
    return SpawnRequest(
        name=group.name,
        country=game.faction_for(group.player).country.id,
        category="ground",
        group=table,
    )
