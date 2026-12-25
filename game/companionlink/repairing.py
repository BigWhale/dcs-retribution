"""The request that puts what was repaired back into the running mission.

`request_for` makes it from an order of `game.warcommander.repairs`: one building, or
one group of vehicles, with the table Retribution writes into a mission for it
(`GroundObjectGenerator`, into a throwaway mission), as its owner's now. The unit lives
in the game again only when the event log says so (`apply_entries`).

A building has the name it had in the mission; a map building cannot be made whole, so
a new one of the target's kind (`_ON_RUBBLE`) is put on its rubble, by the name that
`REBUILT` begins. A group is written whole, its living units and those that come back,
at their places in the campaign. It keeps its id and its living units theirs, by the
snapshot; every other id is a free one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any, Optional, TYPE_CHECKING, Type

from dcs import Mission
from dcs.country import Country
from dcs.statics import Fortification, Warehouse
from dcs.unittype import StaticType

from game.companionlink.captures import is_deleted
from game.companionlink.commands import RepairRequest
from game.companionlink.flightspawn import IdAllocator, plain, walk
from game.companionlink.livelosses import REBUILT
from game.companionlink.snapshot import LiveSnapshot
from game.missiongenerator.countryassigner import CountryAssigner
from game.missiongenerator.tgogenerator import GroundObjectGenerator
from game.theater.theatergroundobject import TheaterGroundObject
from game.theater.theatergroup import SceneryUnit, TheaterGroup, TheaterUnit
from game.unitmap import UnitMap
from game.warcommander.repairs import FOR_SKYNET, Order

if TYPE_CHECKING:
    from game import Game

#: What is built on the rubble of a map building, by the target's category.
_ON_RUBBLE: dict[str, Type[StaticType]] = {
    "factory": Fortification.Tech_combine,
    "power": Fortification.GeneratorF,
    "comms": Fortification.Comms_tower_M,
    "commandcenter": Fortification._Command_Center,
    "ammo": Warehouse._Ammunition_depot,
    "fuel": Fortification.Chemical_tank_A,
    "oil": Fortification.Chemical_tank_A,
    "derrick": Fortification.Oil_derrick,
}


class NotInMission(Exception):
    """The group to repair is not in the snapshot."""


def request_for(
    game: Game, order: Order, snapshot: LiveSnapshot, ids: IdAllocator
) -> Optional[RepairRequest]:
    """The request for what of the order is still dead; None when nothing is.
    Raises `NotInMission` for a group that the snapshot lacks. `ids` is the mission's, which the launches take
    theirs from too."""
    back = [unit for unit in order.units if not unit.alive and not is_deleted(unit)]
    if not back:
        return None
    if order.group is None:
        return _building(game, back[0], snapshot, ids)
    return _group(game, order.group, back, snapshot, ids)


def _building(
    game: Game, unit: TheaterUnit, snapshot: LiveSnapshot, ids: IdAllocator
) -> RepairRequest:
    target = unit.ground_object
    country = _owner(game, target)
    unit_map = UnitMap()
    generator = _generator(game, target, country, unit_map)
    if isinstance(unit, SceneryUnit):
        generator.create_static_group(replace(unit, type=_ON_RUBBLE[target.category]))
    else:
        generator.create_static_group(unit)
    [mapping] = unit_map.theater_objects.values()
    table: dict[str, Any] = plain(mapping.dcs_unit.dict())
    if isinstance(unit, SceneryUnit):
        table["name"] = f"{REBUILT}{unit.zone.name}"
    [table["unitId"]] = ids.take_units(snapshot, 1)
    return RepairRequest(
        kind="static",
        country=country.id,
        name=table["name"],
        table=table,
        skynet=unit.unit_name if target.category in FOR_SKYNET else None,
    )


def _group(
    game: Game,
    group: TheaterGroup,
    back: Sequence[TheaterUnit],
    snapshot: LiveSnapshot,
    ids: IdAllocator,
) -> RepairRequest:
    name = group.group_name
    group_id = snapshot.group_ids.get(name)
    if group_id is None:
        raise NotInMission(f"{name!r} is not in the mission")
    revived = tuple(unit.unit_name for unit in back)
    units = [
        unit
        for unit in group.units
        if unit.is_vehicle and (unit.alive or unit.unit_name in revived)
    ]
    country = _owner(game, group.ground_object)
    generator = _generator(game, group.ground_object, country, UnitMap())
    table = plain(generator.create_vehicle_group(name, units).dict())

    table["groupId"] = group_id
    for unit in table["units"].values():
        unit_id = snapshot.unit_ids.get(unit["name"])
        if unit_id is None or unit["name"] in revived:
            [unit_id] = ids.take_units(snapshot, 1)
        unit["unitId"] = unit_id

    def reid(_container: Any, key: Any, value: Any) -> None:
        # Only its own datalink names a group.
        if key == "params" and isinstance(value, dict) and "groupId" in value:
            value["groupId"] = group_id

    walk(table, reid)
    return RepairRequest(
        kind="group", country=country.id, name=name, table=table, revived=revived
    )


def _owner(game: Game, target: TheaterGroundObject) -> Country:
    countries = CountryAssigner(game)
    if target.control_point.captured.is_blue:
        return countries.primary_blue
    return countries.primary_red


def _generator(
    game: Game, target: TheaterGroundObject, country: Country, unit_map: UnitMap
) -> GroundObjectGenerator:
    mission = Mission(game.theater.terrain)
    return GroundObjectGenerator(target, country, game, mission, unit_map)
