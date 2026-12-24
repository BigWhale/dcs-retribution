"""The flight plan of fighters sent against a raid (`Flight.intercepts`).

They fly to where they meet it (`Flight.intercept_at`), hold there for `HOLD` as a CAP
does, and go home. The attack on the raid's groups themselves is added when the flight
is launched (`game.companionlink.flightspawn`).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Type

from dcs import Point

from game.utils import Distance, Speed
from .capbuilder import cap_engagement_distance
from .ibuilder import IBuilder
from .patrolling import PatrollingFlightPlan, PatrollingLayout
from .planningerror import PlanningError
from .waypointbuilder import WaypointBuilder

#: How long the fighters stay where they met the raid.
HOLD = timedelta(minutes=20)


class InterceptionFlightPlan(PatrollingFlightPlan[PatrollingLayout]):
    @staticmethod
    def builder_type() -> Type[Builder]:
        return Builder

    @property
    def patrol_duration(self) -> timedelta:
        return HOLD

    @property
    def patrol_speed(self) -> Speed:
        return self.flight.unit_type.preferred_patrol_speed(
            self.layout.patrol_start.alt
        )

    @property
    def engagement_distance(self) -> Distance:
        return cap_engagement_distance(self.flight, self.layout)


class Builder(IBuilder[InterceptionFlightPlan, PatrollingLayout]):
    def _generate_package_waypoints_if_needed(self, dump_debug_info: bool) -> None:
        """It uses none, though its target may be a front line, which is no friendly
        target."""

    def layout(self) -> PatrollingLayout:
        if self.flight.intercept_at is None:
            raise PlanningError(f"{self.flight} has no raid to meet")
        start_pos = self.flight.intercept_at

        builder = WaypointBuilder(self.flight)
        patrol_alt = builder.get_patrol_altitude
        start, end = builder.race_track(
            start_pos, self._track_end(start_pos), patrol_alt
        )

        return PatrollingLayout(
            departure=builder.takeoff(self.flight.departure),
            nav_to=builder.nav_path(
                self.flight.departure.position, start.position, patrol_alt
            ),
            nav_from=builder.nav_path(
                end.position, self.flight.arrival.position, patrol_alt
            ),
            patrol_start=start,
            patrol_end=end,
            arrival=builder.land(self.flight.arrival),
            divert=builder.divert(self.flight.divert),
            bullseye=builder.bullseye(),
            custom_waypoints=list(),
        )

    def _track_end(self, start: Point) -> Point:
        """The racetrack runs back the way the raid goes, towards its goal, or towards
        the fighters' field when the goal is nearer than the track is long."""
        length = self.doctrine.cap_min_track_length.meters
        towards = self.package.target.position
        if start.distance_to_point(towards) < length:
            towards = self.flight.departure.position
        return start.point_from_heading(start.heading_between_point(towards), length)

    def build(self, dump_debug_info: bool = False) -> InterceptionFlightPlan:
        return InterceptionFlightPlan(self.flight, self.layout())
