"""The attack of a DEAD flight.

A flight with anti-radar missiles aboard that is sent against a radar which does not
transmit waits for it for ever: DCS starts no attack, whatever weapons the order allows,
and the flight goes on straight ahead, over the target and away (measured on lake with
the F-4E and the F-16, on a group as on a unit). So such a flight has a short time for
its anti-radar missiles, for a radar that does transmit, and then attacks the places
where the site's living units stand. A place has no radar.

Every attack order also ends some minutes after the first began, so that a flight that
is stuck all the same goes home.
"""

import logging
import math
from collections.abc import Iterable, Iterator
from typing import Optional

from dcs.point import MovingPoint
from dcs.task import (
    AttackGroup,
    Bombing,
    ControlledTask,
    Expend,
    OptECMUsing,
    Task,
    WeaponType,
)

from game.ato.traveltime import GroundSpeed
from game.data.units import UnitClass
from game.data.weapons import WeaponType as LoadoutWeaponType
from game.theater import TheaterGroundObject, TheaterUnit
from game.theater.theatergroup import TheaterGroup
from .pydcswaypointbuilder import PydcsWaypointBuilder

#: How long a flight tries its anti-radar missiles on a group, in seconds. HARM went
#: within that time; a longer one kept the flight from its other weapons.
ANTI_RADAR_TIME = 30

#: How long after the time it takes to the target an attack may last, in seconds.
ATTACK_TIME = 240

#: What a flight attacks a place with: any guided weapon but an anti-radar missile.
#: `WeaponType.ASM` has those too.
_GUIDED = (WeaponType.ASM.value & ~WeaponType.ARM.value) | WeaponType.GuidedBombs.value

#: Unguided bombs and rockets, not the gun.
_UNGUIDED = WeaponType.Unguided.value & ~WeaponType.Cannon.value

_RADARS = (
    UnitClass.SEARCH_RADAR,
    UnitClass.SEARCH_TRACK_RADAR,
    UnitClass.TRACK_RADAR,
    UnitClass.SPECIALIZED_RADAR,
    UnitClass.EARLY_WARNING_RADAR,
)
_SHOOTERS = (UnitClass.TELAR, UnitClass.LAUNCHER, UnitClass.SHORAD, UnitClass.AAA)


class DeadIngressBuilder(PydcsWaypointBuilder):
    def add_tasks(self, waypoint: MovingPoint) -> None:
        self.register_special_strike_points(self.waypoint.targets)
        self.register_special_ingress_points()

        target = self.package.target
        if not isinstance(target, TheaterGroundObject):
            logging.error(
                "Unexpected target type for DEAD mission: %s",
                target.__class__.__name__,
            )
            return

        # Preemptively use ECM to better avoid getting swatted.
        ecm_option = OptECMUsing(value=OptECMUsing.Values.UseIfDetectedLockByRadar)
        waypoint.tasks.append(ecm_option)

        groups: list[tuple[TheaterGroup, int]] = []
        for group in target.groups:
            miz_group = self.mission.find_group(group.group_name)
            if miz_group is None:
                logging.error(
                    f"Could not find group for DEAD mission {group.group_name}"
                )
                continue
            groups.append((group, miz_group.id))

        over = self._attack_over(waypoint, target)
        for task in self._attacks(waypoint, target, groups):
            if not isinstance(task, ControlledTask):
                task = ControlledTask(task)
                task.stop_if_lua_predicate(over)
            waypoint.tasks.append(task)

    def _attacks(
        self,
        waypoint: MovingPoint,
        target: TheaterGroundObject,
        groups: list[tuple[TheaterGroup, int]],
    ) -> Iterator[Task]:
        """The attack orders, in their order. A controlled one ends by itself."""
        direction = math.radians(
            target.position.heading_between_point(waypoint.position)
        )
        # Ships move, so there is no place to attack.
        by_place = self.flight.any_member_has_weapon_of_type(
            LoadoutWeaponType.ARM
        ) and not any(u.is_ship for group, _ in groups for u in group.units)

        if by_place:
            for group, group_id in groups:
                if any(u.alive and _class(u) in _RADARS for u in group.units):
                    anti_radar = ControlledTask(
                        self._guided(waypoint, group_id, WeaponType.ARM)
                    )
                    anti_radar.stop_after_duration(ANTI_RADAR_TIME)
                    yield anti_radar
            units = _worst_first(u for group, _ in groups for u in group.units)
            for unit in units:
                yield self._on_place(waypoint, unit, _GUIDED, Expend.One)
            for unit in units:
                # In one pass: the first that lives gets them all.
                yield self._on_place(waypoint, unit, _UNGUIDED, Expend.All, direction)
            return

        for _, group_id in groups:
            yield self._guided(waypoint, group_id, WeaponType.ARM)
            yield self._guided(waypoint, group_id, WeaponType.ASM)
            yield AttackGroup(
                group_id, weapon_type=WeaponType.GuidedBombs, altitude=waypoint.alt
            )
            unguided = AttackGroup(
                group_id,
                weapon_type=WeaponType.Unguided,
                attack_limit=1,
                expend=Expend.All,
                direction=direction,
                altitude=waypoint.alt,
            )
            unguided.params["altitudeEnabled"] = False
            yield unguided

    @staticmethod
    def _guided(
        waypoint: MovingPoint, group_id: int, weapon_type: WeaponType
    ) -> AttackGroup:
        return AttackGroup(
            group_id,
            weapon_type=weapon_type,
            expend=Expend.All,
            altitude=waypoint.alt,
            group_attack=True,
        )

    def _on_place(
        self,
        waypoint: MovingPoint,
        unit: TheaterUnit,
        weapons: int,
        expend: Expend,
        direction: Optional[float] = None,
    ) -> Task:
        """An attack on the place where the unit stands, left out if it is dead by
        then."""
        bombing = Bombing(
            unit.position, expend=expend, altitude=waypoint.alt, group_attack=True
        )
        bombing.params["weaponType"] = weapons
        if direction is not None:
            bombing.params.update(
                direction=direction, directionEnabled=True, altitudeEnabled=False
            )
        task = ControlledTask(bombing)
        name = _lua(unit.unit_name)
        task.start_if_lua_predicate(
            f"return Unit.getByName({name}) ~= nil "
            f"or StaticObject.getByName({name}) ~= nil"
        )
        task.stop_if_lua_predicate(self._attack_over(waypoint, unit.ground_object))
        return task

    def _attack_over(self, waypoint: MovingPoint, target: TheaterGroundObject) -> str:
        """The Lua condition that the flight has had its time. The clock starts when
        DCS first asks, at the first attack order."""
        speed = GroundSpeed.for_flight(self.flight, self.waypoint.alt).meters_per_second
        distance = waypoint.position.distance_to_point(target.position)
        name = _lua(str(self.group.name))
        return (
            "DEAD_BEGAN = DEAD_BEGAN or {} "
            f"local n = {name} "
            "DEAD_BEGAN[n] = DEAD_BEGAN[n] or timer.getTime() "
            f"return timer.getTime() - DEAD_BEGAN[n] > {distance / speed + ATTACK_TIME:.0f}"
        )


def _worst_first(units: Iterable[TheaterUnit]) -> list[TheaterUnit]:
    """The living units: radars, then what shoots, then the rest."""

    def rank(unit: TheaterUnit) -> int:
        kind = _class(unit)
        return 0 if kind in _RADARS else 1 if kind in _SHOOTERS else 2

    return sorted((u for u in units if u.alive), key=rank)


def _class(unit: TheaterUnit) -> UnitClass:
    return UnitClass.UNKNOWN if unit.unit_type is None else unit.unit_type.unit_class


def _lua(text: str) -> str:
    """The text as a Lua string."""
    escaped = text.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"
