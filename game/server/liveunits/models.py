from __future__ import annotations

import logging
from functools import cache
from typing import TYPE_CHECKING
from uuid import UUID

from dcs import Point
from dcs.planes import plane_map
from pydantic import BaseModel

from game.ato.flighttype import FlightType
from game.dcs.aircrafttype import AircraftType
from game.server.leaflet import LeafletPoint
from game.sidc import (
    AirEntity,
    Entity,
    StandardIdentity,
    SymbolIdentificationCode,
    SymbolSet,
)

if TYPE_CHECKING:
    from game import Game
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit


_IDENTITY_BY_SIDE = {
    2: StandardIdentity.FRIEND,
    1: StandardIdentity.HOSTILE_FAKER,  # APP-6 "hostile/faker", as flights use
    0: StandardIdentity.UNKNOWN,
}

# Aircraft whose top task says what they are, whatever their role text says.
_AIR_ENTITY_BY_TOP_TASK = {
    FlightType.AEWC: AirEntity.AIRBORNE_EARLY_WARNING,
    FlightType.REFUELING: AirEntity.TANKER,
    FlightType.TRANSPORT: AirEntity.CARGO,
}

# Keywords of an aircraft type's role text ("Multirole Fighter", "Close Air
# Support/Attack"), tried in order on each part of the role in turn.
_AIR_ENTITY_BY_ROLE_WORD = [
    ("aew", AirEntity.AIRBORNE_EARLY_WARNING),
    ("tanker", AirEntity.TANKER),
    ("refuel", AirEntity.TANKER),
    ("electronic", AirEntity.ELECTRONIC_COMBAT_JAMMER),
    ("fighter-bomber", AirEntity.FIGHTER_BOMBER),
    ("fighter bomber", AirEntity.FIGHTER_BOMBER),
    ("strike fighter", AirEntity.FIGHTER_BOMBER),
    ("bomber", AirEntity.BOMBER),
    ("fighter", AirEntity.FIGHTER),
    ("interceptor", AirEntity.FIGHTER),
    ("attack", AirEntity.ATTACK_STRIKE),
    ("strike", AirEntity.ATTACK_STRIKE),
    ("close air support", AirEntity.ATTACK_STRIKE),
    ("transport", AirEntity.CARGO),
    ("cargo", AirEntity.CARGO),
    ("recon", AirEntity.RECONNAISSANCE),
    ("observation", AirEntity.RECONNAISSANCE),
    ("patrol", AirEntity.PATROL),
]


def _plane_entity(type_name: str) -> Entity:
    aircraft = next(AircraftType.for_dcs_type(plane_map[type_name]))
    if aircraft.task_priorities:
        top = max(aircraft.task_priorities, key=aircraft.task_priorities.__getitem__)
        if top in _AIR_ENTITY_BY_TOP_TASK:
            return _AIR_ENTITY_BY_TOP_TASK[top]
    for part in aircraft.role.lower().replace(",", "/").split("/"):
        for word, entity in _AIR_ENTITY_BY_ROLE_WORD:
            if word in part:
                return entity
    return AirEntity.UNSPECIFIED


@cache
def _air_entity(category: str, type_name: str) -> Entity:
    """The entity of a DCS aircraft type; the generic air symbol when the type
    table does not know it. Cached: a snapshot holds hundreds of units of a
    few dozen types."""
    if category == "helicopter":
        return AirEntity.ROTARY_WING
    try:
        return _plane_entity(type_name)
    except Exception:  # an unknown type, or no data for it: the generic symbol
        logging.debug("No symbol for live plane type %s", type_name)
        return AirEntity.UNSPECIFIED


def live_unit_sidc(unit: LiveUnit) -> SymbolIdentificationCode:
    """The NATO symbol code of a live aircraft: its side's affiliation, the
    air dimension and, where Retribution knows its type, its function."""
    return SymbolIdentificationCode(
        standard_identity=_IDENTITY_BY_SIDE.get(unit.side, StandardIdentity.UNKNOWN),
        symbol_set=SymbolSet.AIR,
        entity=_air_entity(unit.category, unit.type),
    )


class LiveUnitJs(BaseModel):
    name: str
    group: str
    category: str
    type: str
    side: int
    position: LeafletPoint
    altitude: float  # metres
    heading: float
    speed: float  # m/s
    in_air: bool
    player: str | None
    sidc: str  # NATO symbol code (APP-6), see live_unit_sidc
    # The launched flight (`Flight.id`) whose group this unit is in, if any.
    flight_id: UUID | None

    class Config:
        title = "LiveUnit"

    @staticmethod
    def all_for(snapshot: LiveSnapshot | None, game: Game) -> list[LiveUnitJs]:
        """Every plane and helicopter of the snapshot with its position on the
        map and the flight it was launched as (its group is that flight's
        `live_group_name`, in either ATO); [] for None. Ground units, ships
        and statics show as Retribution's own markers."""
        if snapshot is None:
            return []
        terrain = game.theater.terrain
        flight_ids = {
            flight.live_group_name: flight.id
            for coalition in game.coalitions
            for package in coalition.ato.packages
            for flight in package.flights
            if flight.live_group_name is not None
        }
        return [
            LiveUnitJs(
                name=u.name,
                group=u.group,
                category=u.category,
                type=u.type,
                side=u.side,
                position=LeafletPoint.from_latlng(Point(u.x, u.y, terrain).latlng()),
                altitude=u.alt,
                heading=u.heading,
                speed=u.speed,
                in_air=u.in_air,
                player=u.player,
                sidc=str(live_unit_sidc(u)),
                flight_id=flight_ids.get(u.group),
            )
            for u in snapshot.units
            if u.category in ("plane", "helicopter")
        ]
