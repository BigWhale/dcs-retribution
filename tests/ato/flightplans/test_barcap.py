"""Where the racetrack of a planned BARCAP lies."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point as ShapelyPoint

from game.ato.flight import Flight
from game.ato.flightplans.barcap import BarCapFlightPlan
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.coalition import Coalition
from game.theater import ControlPoint
from game.utils import nautical_miles
from tests.conftest import new_game

#: The heading to the enemy is in whole degrees, so the far end of a long track is
#: this many metres off the line at most.
ROUNDING = 1000


def barcap_flight(coalition: Coalition, target: ControlPoint) -> Flight:
    squadron = next(
        s
        for s in coalition.air_wing.iter_squadrons()
        if s.capable_of(FlightType.BARCAP)
    )
    package = Package(target, coalition.game.db.flights, auto_asap=True)
    flight = Flight(
        package,
        squadron,
        1,
        FlightType.BARCAP,
        StartType.COLD,
        None,
        claim_inv=False,
    )
    package.add_flight(flight)
    return flight


def replanned(flight: Flight) -> BarCapFlightPlan:
    flight.recreate_flight_plan()
    plan = flight.flight_plan
    assert isinstance(plan, BarCapFlightPlan)
    return plan


@pytest.mark.parametrize("campaign", ["TblisiGap", "golan_heights_lite"])
def test_barcap_lies_between_its_base_and_the_enemy(
    saved_games: Path, campaign: str
) -> None:
    game = new_game(True, True, Path(f"resources/campaigns/{campaign}.yaml"))
    in_front = 0
    inside_sam_reach = 0
    for coalition in (game.blue, game.red):
        sams = coalition.opponent.threat_zone.air_defenses
        enemies = list(game.theater.control_points_for(coalition.opponent.player))
        for base in game.theater.control_points_for(coalition.player):
            enemy = min(enemies, key=lambda cp: cp.distance_to(base))
            heading = base.position.heading_between_point(enemy.position)
            sam_distance = ShapelyPoint(base.position.x, base.position.y).distance(sams)
            flight = barcap_flight(coalition, base)
            # The distances are random, so look at several tracks.
            for _ in range(10):
                layout = replanned(flight).layout
                ends = [layout.patrol_start.position, layout.patrol_end.position]
                ahead = [
                    base.position.distance_to_point(end)
                    * math.cos(
                        math.radians(base.position.heading_between_point(end) - heading)
                    )
                    for end in ends
                ]
                where = f"{base.name}: {ahead}, SAM reach {sam_distance}"

                assert min(ahead) > -ROUNDING, where
                assert max(ahead) < base.distance_to(enemy) / 2 + ROUNDING, where
                assert abs(ahead[0] - ahead[1]) < 2 * ROUNDING, where
                length = ends[0].distance_to_point(ends[1])
                assert length <= coalition.doctrine.cap_max_track_length.meters + 1

                gap = LineString([(e.x, e.y) for e in ends]).distance(sams)
                margin = nautical_miles(5).meters
                if sam_distance > margin:
                    assert gap > margin - 100, where
                    assert length > coalition.doctrine.cap_min_track_length.meters - 1
                    if sam_distance > margin + 2 * ROUNDING:
                        assert min(ahead) > 0, where
                        in_front += 1
                elif sam_distance > 0:
                    assert gap > 0, where
                else:
                    inside_sam_reach += 1
    assert in_front
    if campaign == "golan_heights_lite":
        assert inside_sam_reach
