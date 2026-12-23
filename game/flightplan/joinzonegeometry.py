from __future__ import annotations

from typing import TYPE_CHECKING

import shapely.ops
from dcs import Point
from shapely.geometry import (
    MultiLineString,
    MultiPolygon,
    Point as ShapelyPoint,
    Polygon,
)
from shapely.geometry.base import BaseGeometry

from game.utils import nautical_miles

if TYPE_CHECKING:
    from game.coalition import Coalition

#: How far the join point keeps from the enemy's threat zone, where there is room near.
THREAT_MARGIN = nautical_miles(5)
#: How far the margin may move the join point. Along the edge of a threat zone it is
#: moved by 5 to 20 NM, the more the flatter the edge meets the ring around home; by
#: more it has jumped to another gap, which can be 100 NM away.
MAX_MARGIN_SHIFT = nautical_miles(20)


class JoinZoneGeometry:
    """Defines the zones used for finding optimal join point placement.

    The zones themselves are stored in the class rather than just the resulting join
    point so that the zones can be drawn in the map for debugging purposes.
    Join placement is additionally randomized to keep join points closer to home than
    the target (25% to 40% of the home-to-target distance).
    """

    excluded_zones: MultiPolygon
    permissible_zones: MultiPolygon
    preferred_lines: MultiLineString

    def __init__(
        self, target: Point, home: Point, ip: Point, coalition: Coalition
    ) -> None:
        self._target = target
        # Normal join placement is based on the path from home to the IP. If no path is
        # found it means that the target is on a direct path. In that case we instead
        # want to enforce that the join point is:
        #
        # * Not closer to the target than the IP.
        # * Not too close to the home airfield.
        # * Not threatened.
        # * A minimum distance from the IP.
        # * Not too sharp a turn at the ingress point.
        self.ip = ShapelyPoint(ip.x, ip.y)
        self.threat_zone = coalition.opponent.threat_zone.all
        self.home = ShapelyPoint(home.x, home.y)

        # Randomize join distance between 25% and 40% of the home-to-target leg.
        total_distance = home.distance_to_point(target)
        min_join_distance = total_distance * 0.35
        max_join_distance = total_distance * 0.36
        self.min_distance_bubble = self.home.buffer(min_join_distance)
        self.max_distance_bubble = self.home.buffer(max_join_distance)
        self.distance_ring = self.max_distance_bubble.difference(
            self.min_distance_bubble
        )

        self.ip_bubble = self.ip.buffer(coalition.doctrine.join_distance.meters)

        ip_distance = ip.distance_to_point(target)
        self.target_bubble = ShapelyPoint(target.x, target.y).buffer(ip_distance)

        # The minimum distance between the home location and the IP.
        min_distance_from_home = nautical_miles(5)

        self.home_bubble = self.home.buffer(min_distance_from_home.meters)

        ip_heading = target.heading_between_point(ip)

        # Arbitrarily large since this is later constrained by the map boundary, and
        # we'll be picking a location close to the IP anyway. Just used to avoid real
        # distance calculations to project to the map edge.
        large_distance = nautical_miles(400).meters
        turn_limit = 40
        ip_limit_ccw = ip.point_from_heading(ip_heading - turn_limit, large_distance)
        ip_limit_cw = ip.point_from_heading(ip_heading + turn_limit, large_distance)

        self.ip_direction_limit_wedge = Polygon(
            [
                (ip.x, ip.y),
                (ip_limit_ccw.x, ip_limit_ccw.y),
                (ip_limit_cw.x, ip_limit_cw.y),
            ]
        )

        self._set_zones(self.threat_zone)
        on_edge = self.find_best_join_point()
        # A join on the edge of the threat zone may be moved into it by the random
        # shift that follows (`WaypointBuilder.perturb`, up to 1 NM each way).
        self._set_zones(self.threat_zone.buffer(THREAT_MARGIN.meters))
        no_room = self.preferred_lines.is_empty and self.permissible_zones.is_empty
        shift = self.find_best_join_point().distance_to_point(on_edge)
        if no_room or shift > MAX_MARGIN_SHIFT.meters:
            self._set_zones(self.threat_zone)

    def _set_zones(self, threat_zone: BaseGeometry) -> None:
        """The zones and lines the join point may lie in, out of `threat_zone`."""
        excluded_zones = shapely.ops.unary_union(
            [self.ip_bubble, self.target_bubble, threat_zone]
        )

        if not isinstance(excluded_zones, MultiPolygon):
            excluded_zones = MultiPolygon([excluded_zones])
        self.excluded_zones = excluded_zones

        permissible_zones = (
            self.ip_direction_limit_wedge.difference(self.excluded_zones)
            .difference(self.home_bubble)
            .intersection(self.distance_ring)
        )
        if permissible_zones.is_empty:
            permissible_zones = MultiPolygon([])
        if not isinstance(permissible_zones, MultiPolygon):
            permissible_zones = MultiPolygon([permissible_zones])
        self.permissible_zones = permissible_zones

        preferred_lines = (
            self.ip_direction_limit_wedge.intersection(self.excluded_zones.boundary)
            .difference(self.home_bubble)
            .intersection(self.distance_ring)
        )

        if preferred_lines.is_empty:
            preferred_lines = MultiLineString([])
        if not isinstance(preferred_lines, MultiLineString):
            preferred_lines = MultiLineString([preferred_lines])
        self.preferred_lines = preferred_lines

    def find_best_join_point(self) -> Point:
        # Choose the best available geometry for nearest point computation.
        # Prefer preferred_lines when available; fall back to permissible_zones.
        if not self.preferred_lines.is_empty:
            search_geometry = self.preferred_lines
        elif not self.permissible_zones.is_empty:
            search_geometry = self.permissible_zones
        else:
            # No usable geometry; fall back deterministically to the IP position.
            join = self.ip
            return self._target.new_in_same_map(join.x, join.y)

        join, _ = shapely.ops.nearest_points(search_geometry, self.ip)
        return self._target.new_in_same_map(join.x, join.y)
