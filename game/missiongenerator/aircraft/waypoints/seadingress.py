"""The attack of a SEAD flight.

An order to attack a group ends at once when no radar of it transmits and the flight has
nothing but anti-radar missiles: the flight goes home from its ingress point, and the
radar comes on when the bombers are there (measured on lake). With other weapons too, the
order never ends (`deadingress`). So a flight with anti-radar missiles circles near the
site, and engages what transmits there, until the bombers turn for home.
"""

import logging
import math

from dcs.point import MovingPoint
from dcs.task import (
    AttackGroup,
    ControlledTask,
    EngageTargetsInZone,
    Expend,
    OptECMUsing,
    OrbitAction,
    Targets,
    WeaponType as DcsWeaponType,
    OptRestrictAfterburner,
)

from game.ato.traveltime import GroundSpeed
from game.data.weapons import WeaponType
from game.theater import TheaterGroundObject
from game.utils import nautical_miles
from .pydcswaypointbuilder import PydcsWaypointBuilder, lua_string

#: How far from the site a flight waits for its radars.
#: From here both HARM and Shrike were fired at one that came on; from 12 NM the flights
#: went in over the site.
WAIT_DISTANCE = nautical_miles(20)

#: How far around the site it engages what transmits. The site, not its neighbours.
ZONE = nautical_miles(2)


class SeadIngressBuilder(PydcsWaypointBuilder):
    def add_tasks(self, waypoint: MovingPoint) -> None:
        self.register_special_strike_points(self.waypoint.targets)
        self.register_special_ingress_points()

        target = self.package.target
        if not isinstance(target, TheaterGroundObject):
            logging.error(
                "Unexpected target type for SEAD mission: %s",
                target.__class__.__name__,
            )
            return

        # Preemptively use ECM to better avoid getting swatted.
        ecm_option = OptECMUsing(value=OptECMUsing.Values.UseIfDetectedLockByRadar)
        waypoint.tasks.append(ecm_option)

        # Avoid having AI burn all of its fuel while loitering until next weapon release
        burn_restrict = OptRestrictAfterburner(True)
        waypoint.tasks.append(burn_restrict)

        waits = self.flight.any_member_has_weapon_of_type(WeaponType.ARM) and not any(
            unit.is_ship for unit in target.units
        )
        for group in target.groups:
            miz_group = self.mission.find_group(group.group_name)
            if miz_group is None:
                logging.error(
                    f"Could not find group for SEAD mission {group.group_name}"
                )
                continue

            # Use decoys first
            attack_task = AttackGroup(
                miz_group.id,
                weapon_type=DcsWeaponType.Decoy,
                group_attack=True,
                expend=Expend.All,
                altitude=round(waypoint.alt * 1.5),  # 50% increase to force a climb
            )
            waypoint.tasks.append(attack_task)
            if waits:
                continue

            attack_task = AttackGroup(
                miz_group.id,
                weapon_type=DcsWeaponType.ARM,
                expend=Expend.All,
                altitude=waypoint.alt,
                group_attack=True,
            )
            waypoint.tasks.append(attack_task)

            attack_task = AttackGroup(
                miz_group.id,
                weapon_type=DcsWeaponType.ASM,
                expend=Expend.All,
                altitude=waypoint.alt,
                group_attack=True,
            )
            waypoint.tasks.append(attack_task)

            attack_task = AttackGroup(
                miz_group.id,
                weapon_type=DcsWeaponType.GuidedBombs,
                expend=Expend.All,
                altitude=waypoint.alt,
                group_attack=True,
            )
            waypoint.tasks.append(attack_task)

            dir = target.position.heading_between_point(waypoint.position)

            attack_task = AttackGroup(
                miz_group.id,
                weapon_type=DcsWeaponType.Unguided,
                attack_limit=1,
                expend=Expend.All,
                direction=math.radians(dir),
                altitude=waypoint.alt,
            )
            waypoint.tasks.append(attack_task)

        if waits:
            self.wait_for_radars(waypoint, target)

        burn_free = OptRestrictAfterburner(False)
        waypoint.tasks.append(burn_free)

    def wait_for_radars(
        self, waypoint: MovingPoint, target: TheaterGroundObject
    ) -> None:
        flag = lua_string(f"split-{self.package.flag}")
        over = (
            f"local f = trigger.misc.getUserFlag({flag}) "
            "if f == 1 or f == true then return true end "
            + self.attack_over(waypoint, target)
        )
        # The engagement comes first: with the orbit before it, nothing is engaged. It
        # ends too, as a flight with other weapons aboard is stuck in it.
        engagement = ControlledTask(
            EngageTargetsInZone(
                position=target.position,
                radius=int(ZONE.meters),
                targets=[Targets.All.GroundUnits.AirDefence],
            )
        )
        engagement.stop_if_lua_predicate(over)
        waypoint.tasks.append(engagement)
        orbit = OrbitAction(
            altitude=waypoint.alt,
            pattern=OrbitAction.OrbitPattern.Circle,
            speed=int(GroundSpeed.for_flight(self.flight, self.waypoint.alt).kph),
        )
        distance = min(
            WAIT_DISTANCE.meters, target.position.distance_to_point(waypoint.position)
        )
        place = target.position.point_from_heading(
            target.position.heading_between_point(waypoint.position), distance
        )
        orbit.params["point"] = {"x": place.x, "y": place.y}
        waiting = ControlledTask(orbit)
        waiting.stop_if_lua_predicate(over)
        waypoint.tasks.append(waiting)
