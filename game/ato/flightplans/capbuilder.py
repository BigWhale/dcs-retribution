from __future__ import annotations

import math
import random
from abc import ABC
from typing import Any, TYPE_CHECKING, TypeVar

from dcs import Point
from shapely.geometry import LineString, Point as ShapelyPoint
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from game.utils import Distance, Heading, meters, nautical_miles
from .flightplan import FlightPlan
from .patrolling import PatrollingLayout
from ..closestairfields import ObjectiveDistanceCache
from ..flightplans.ibuilder import IBuilder
from ..flightplans.planningerror import PlanningError

if TYPE_CHECKING:
    from game.ato.flight import Flight
    from game.theater import ControlPoint, MissionTarget

FlightPlanT = TypeVar("FlightPlanT", bound=FlightPlan[Any])
LayoutT = TypeVar("LayoutT", bound=PatrollingLayout)

#: How far a CAP goes after an enemy even when the enemy's threat zone is nearer.
MIN_CAP_ENGAGEMENT_RANGE = nautical_miles(20)


def cap_engagement_distance(flight: Flight, layout: PatrollingLayout) -> Distance:
    """How far from its racetrack a CAP goes after enemies: the doctrine's range, but
    no further than the enemy's threat zone (the reach of its air defenses and
    airfields), so that it does not chase them deep into their territory."""
    start, end = layout.patrol_start.position, layout.patrol_end.position
    track = LineString([(start.x, start.y), (end.x, end.y)])
    threat_zone = flight.coalition.opponent.threat_zone.all
    doctrine_range = flight.coalition.doctrine.cap_engagement_range
    if threat_zone.is_empty:
        return doctrine_range
    to_threat = meters(track.distance(threat_zone))
    return min(doctrine_range, max(MIN_CAP_ENGAGEMENT_RANGE, to_threat))


class CapBuilder(IBuilder[FlightPlanT, LayoutT], ABC):
    def barcap_racetrack(self, location: MissionTarget) -> tuple[Point, Point]:
        """A racetrack across the line from the location to the nearest enemy airfield.

        It lies in front of the location, never behind it, and keeps out of the
        reach of the enemy's air defenses. How far the CAP goes after enemies
        is limited by `cap_engagement_distance`.
        """
        enemy_airfield = self._closest_enemy_airfield(location)
        heading = Heading.from_degrees(
            location.position.heading_between_point(enemy_airfield.position)
        )
        origin = ShapelyPoint(location.position.x, location.position.y)
        keep_out, room = self._barcap_keep_out(origin)

        # Less than half way to the enemy, so that the CAP does not become offensive.
        # ThreatZones.barcap_threat_range uses the same share.
        limit = min(room, 0.45 * location.distance_to(enemy_airfield))
        distance = random.randint(
            int(min(self.doctrine.cap_min_distance_from_cp.meters, limit)),
            int(min(self.doctrine.cap_max_distance_from_cp.meters, limit)),
        )
        min_length = self.doctrine.cap_min_track_length.meters
        length = random.randint(
            int(min_length), int(self.doctrine.cap_max_track_length.meters)
        )

        def clear_distance(center: Point, side: Heading) -> float:
            far = center.point_from_heading(side.degrees, length)
            blocked = LineString([(center.x, center.y), (far.x, far.y)]).intersection(
                keep_out
            )
            if blocked.is_empty:
                return length
            # A meter short of it, so that the track does not touch it.
            return max(0.0, blocked.distance(ShapelyPoint(center.x, center.y)) - 1)

        # Air defenses beside the track push it to the other side. Where they leave no
        # room for a track on both sides, it moves back toward the location, and it is
        # shortened when there is no room there either.
        best: tuple[float, Point, float, float] | None = None
        for share in (1.0, 0.75, 0.5, 0.25, 0.0):
            center = location.position.point_from_heading(
                heading.degrees, distance * share
            )
            left = clear_distance(center, heading.left)
            right = clear_distance(center, heading.right)
            if best is None or left + right > best[0]:
                best = left + right, center, left, right
            if left + right >= min_length:
                break
        assert best is not None
        clear, center, left, right = best

        track_length = min(length, clear)
        to_left = min(left, max(track_length / 2, track_length - right))
        return (
            center.point_from_heading(heading.left.degrees, to_left),
            center.point_from_heading(heading.right.degrees, track_length - to_left),
        )

    def _barcap_keep_out(self, origin: ShapelyPoint) -> tuple[BaseGeometry, float]:
        """The area a BARCAP's racetrack stays out of, and the room in front.

        The room is the distance in meters from the origin that is free of air
        defenses, with a 5nm buffer. An origin with less than that has no room, and
        its racetrack keeps out of the air defenses' reach without the buffer. An area
        that the origin itself lies in cannot be avoided and is left out.
        """
        air_defenses = self.threat_zones.air_defenses
        buffered = air_defenses.buffer(nautical_miles(5).meters)
        room = math.inf
        areas: list[BaseGeometry] = [self.threat_zones.airbases]
        if not air_defenses.is_empty:
            room = origin.distance(buffered)
            areas.append(buffered if room > 0 else air_defenses)
        return unary_union([a for a in areas if not a.intersects(origin)]), room

    def tarcap_racetrack(self, location: MissionTarget) -> tuple[Point, Point]:
        """A racetrack along the line from the location to the nearest enemy airfield."""
        enemy_airfield = self._closest_enemy_airfield(location)
        heading = Heading.from_degrees(
            location.position.heading_between_point(enemy_airfield.position)
        )

        # TARCAPs just try to keep some distance from the nearest enemy airbase, but
        # since they are by definition in enemy territory they can't avoid the threat
        # zone without being useless.
        min_distance_from_enemy = nautical_miles(
            self.coalition.game.settings.tarcap_threat_buffer_min_distance
        )
        distance_to_airfield = meters(
            enemy_airfield.position.distance_to_point(self.package.target.position)
        )
        distance_to_no_fly = distance_to_airfield - min_distance_from_enemy

        # TARCAPs fly short racetracks because they need to react faster.
        max_track_length = self.doctrine.cap_min_track_length + 0.3 * (
            self.doctrine.cap_max_track_length - self.doctrine.cap_min_track_length
        )

        min_cap_distance = min(
            self.doctrine.cap_min_distance_from_cp, distance_to_no_fly
        )
        max_cap_distance = min(
            self.doctrine.cap_max_distance_from_cp, distance_to_no_fly
        )

        end = location.position.point_from_heading(
            heading.degrees,
            random.randint(int(min_cap_distance.meters), int(max_cap_distance.meters)),
        )

        track_length = random.randint(
            int(self.doctrine.cap_min_track_length.meters),
            int(max_track_length.meters),
        )
        start = end.point_from_heading(heading.opposite.degrees, track_length)
        return start, end

    def _closest_enemy_airfield(self, location: MissionTarget) -> ControlPoint:
        closest_cache = ObjectiveDistanceCache.get_closest_airfields(location)
        for airfield in closest_cache.operational_airfields:
            # If the mission is a CAP of an enemy airfield, find the *next*
            # closest enemy airfield.
            if airfield == self.package.target:
                continue
            if airfield.captured != self.is_player:
                return airfield
        for airfield in closest_cache.closest_airfields:
            if airfield.captured != self.is_player:
                return airfield
        raise PlanningError("Could not find any enemy airfields")
