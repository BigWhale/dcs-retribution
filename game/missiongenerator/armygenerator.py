"""Writes the battle groups of a dynamic campaign into its mission.

Each group of `game.war.army` is one vehicle group with its name and its units' names.
A unit stands where the tick of a restored mission saw it, else where the army last
knew it, else with the others of its group. A group nobody has seen yet, as at the
start of the campaign, stands on its side of the front line: the battle groups side by
side, the support behind them. The groups get no orders here: the staff gives them.
"""

from __future__ import annotations

from typing import Optional, TYPE_CHECKING

from dcs import Mission
from dcs.country import Country
from dcs.mapping import Point
from dcs.task import EPLRS, OptAlarmState
from dcs.unit import Skill
from dcs.unitgroup import VehicleGroup

from game.data.units import UnitClass
from game.unitmap import UnitMap
from game.utils import Heading
from game.warcommander.army import ARTILLERY, BattleGroup, middle_of
from game.warcommander.ways import BETWEEN_UNITS, lanes, place_for_group
from .flotgenerator import FlotGenerator
from .groundforcepainter import GroundForcePainter
from .missiondata import FrontlineUnitGroupsInfo, MissionData

if TYPE_CHECKING:
    from game import Game
    from game.companionlink.restore import RestorePlacement

#: How far behind the line a battle group stands at the start, in metres.
BEHIND_THE_LINE = 5000
#: How far behind the line the support stands at the start.
SUPPORT_BEHIND_THE_LINE = 10000

WITH_INFANTRY = frozenset({UnitClass.APC, UnitClass.IFV})


class ArmyGenerator:
    def __init__(
        self,
        mission: Mission,
        game: Game,
        unit_map: UnitMap,
        mission_data: MissionData,
        restore: Optional[RestorePlacement] = None,
    ) -> None:
        self.mission = mission
        self.game = game
        self.theater = game.theater
        self.unit_map = unit_map
        self.mission_data = mission_data
        self.restore = restore
        #: Where the groups written so far stand.
        self._places: list[tuple[BattleGroup, Point]] = []

    def generate(self) -> None:
        for group in self.game.war.army.groups:
            self._generate_group(group)

    def _generate_group(self, group: BattleGroup) -> None:
        faction = self.game.faction_for(group.player)
        country = self.mission.country(faction.country.name)
        place = middle_of([p for p in self._seen_or_known(group) if p is not None])
        if place is None:
            place = self._starting_place(group)
        self._places.append((group, place))

        dcs_group = self.vehicle_group(group, place)
        country.add_vehicle_group(dcs_group)
        for unit in group.units:
            self.unit_map.add_front_line_unit(unit.name, group.home, unit.unit_type)
        if self.restore is not None:
            self.restore.place_front_line(dcs_group)
        self._add_infantry(group, dcs_group, country, _towards_the_enemy(group, place))
        self._note_group(group)

    def vehicle_group(self, group: BattleGroup, place: Point) -> VehicleGroup:
        """The group as the mission has it, in no country yet. Units that nobody has
        seen stand around `place`."""
        settings = self.game.settings
        faction = self.game.faction_for(group.player)
        seen = self._seen_or_known(group)
        forward = _towards_the_enemy(group, place)
        # A unit nobody saw comes behind the others, so that it stands on none of them.
        row = place
        if any(p is not None for p in seen):
            row = place.point_from_heading(forward.opposite.degrees, BETWEEN_UNITS)

        dcs_group = VehicleGroup(self.mission.next_group_id(), group.name)
        for i, unit in enumerate(group.units):
            vehicle = self.mission.vehicle(unit.name, unit.unit_type.dcs_unit_type)
            vehicle.position = seen[i] or row.point_from_heading(
                forward.right.degrees, _abreast(i, len(group.units)) * BETWEEN_UNITS
            )
            vehicle.heading = forward.degrees
            vehicle.player_can_drive = True
            GroundForcePainter(faction, vehicle).apply_livery()
            dcs_group.add_unit(vehicle)
        dcs_group.hidden_on_mfd = True
        dcs_group.set_skill(
            Skill(
                settings.player_skill
                if group.player.is_blue
                else settings.enemy_vehicle_skill
            )
        )
        start = dcs_group.add_waypoint(dcs_group.units[0].position, speed=0)
        start.ETA_locked = True
        if any(u.unit_type.dcs_unit_type.eplrs for u in group.units):
            start.tasks.append(EPLRS(self.mission.next_eplrs("vehicle")))
        start.tasks.append(OptAlarmState(2 if settings.perf_red_alert_state else 1))
        return dcs_group

    def _seen_or_known(self, group: BattleGroup) -> list[Optional[Point]]:
        """Where each unit stands, None for one that nobody has seen."""
        return [self._seen(unit.name) or unit.place for unit in group.units]

    def _seen(self, unit_name: str) -> Optional[Point]:
        return None if self.restore is None else self.restore.seen_at(unit_name)

    def _starting_place(self, group: BattleGroup) -> Point:
        """On its side of the line, not too near to another group of its side."""
        front = group.front
        if front is None:
            return group.home.position
        behind, offset = SUPPORT_BEHIND_THE_LINE, 0.0
        if not group.support:
            abreast = self.game.war.army.at_front(front, group.player)
            behind = BEHIND_THE_LINE
            offset = lanes(len(abreast))[abreast.index(group)]
        line = front.blue_route_progress
        place = place_for_group(
            self.theater,
            front,
            line - behind if group.player.is_blue else line + behind,
            offset,
            len(group.units),
            others=[p for g, p in self._places if g.player is group.player],
        )
        assert place is not None  # It is only refused for enemies near it.
        return place

    def _add_infantry(
        self,
        group: BattleGroup,
        dcs_group: VehicleGroup,
        country: Country,
        forward: Heading,
    ) -> None:
        if group.support or group.convoy is not None:
            return
        if any(u.unit_type.unit_class in WITH_INFANTRY for u in group.units):
            FlotGenerator.gen_infantry_group_for_group(
                self.mission, self.game, dcs_group, group.player, country, forward
            )

    def _note_group(self, group: BattleGroup) -> None:
        """For the mission's scripts, which want to know who has artillery."""
        types = [u.unit_type for u in group.units]
        artillery = [t for t in types if t.unit_class in ARTILLERY]
        info = FrontlineUnitGroupsInfo(group.name, (artillery or types)[0])
        if group.player.is_blue:
            self.mission_data.player_frontline_groups.append(info)
        else:
            self.mission_data.enemy_frontline_groups.append(info)


def _towards_the_enemy(group: BattleGroup, place: Point) -> Heading:
    front = group.front
    if front is None:
        return Heading.from_degrees(0)
    return Heading.from_degrees(place.heading_between_point(front.position))


def _abreast(index: int, count: int) -> float:
    """The place in a row of that many, counted from its middle."""
    return index - (count - 1) / 2
