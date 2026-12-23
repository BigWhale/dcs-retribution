"""Where a package joins: by the enemy's threat zone, but not on its edge.

Home is at the origin and the target 100 NM north of it, the ingress point 25 NM
short of the target; the join is on the ring 35 to 36 NM from home. All in NM.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from dcs import Point
from dcs.terrain import Caucasus
from shapely.geometry import Point as ShapelyPoint, box
from shapely.geometry.base import BaseGeometry

from game.coalition import Coalition
from game.flightplan import JoinZoneGeometry
from game.utils import nautical_miles

NM = nautical_miles(1).meters


def join_point(threat: BaseGeometry) -> ShapelyPoint:
    terrain = Caucasus()
    coalition: Any = SimpleNamespace(
        opponent=SimpleNamespace(threat_zone=SimpleNamespace(all=threat)),
        doctrine=SimpleNamespace(join_distance=nautical_miles(20)),
    )
    join = JoinZoneGeometry(
        target=Point(100 * NM, 0, terrain),
        home=Point(0, 0, terrain),
        ip=Point(75 * NM, 0, terrain),
        coalition=cast(Coalition, coalition),
    ).find_best_join_point()
    return ShapelyPoint(join.x, join.y)


def threat_box(near: float, left: float, far: float, right: float) -> BaseGeometry:
    return box(near * NM, left * NM, far * NM, right * NM)


def test_join_keeps_its_distance_from_the_threat() -> None:
    threat = threat_box(30, -10, 150, 60)

    join = join_point(threat)

    assert join.distance(threat) / NM == pytest.approx(5, abs=0.1)
    assert 35 <= join.distance(ShapelyPoint(0, 0)) / NM <= 36.1


def test_join_on_the_edge_where_there_is_no_room() -> None:
    """A gap of 6 NM between two threat zones."""
    threat = threat_box(-50, -90, 150, -3).union(threat_box(-50, 3, 150, 90))

    join = join_point(threat)

    assert join.distance(threat) / NM < 0.1
    assert 35 <= join.distance(ShapelyPoint(0, 0)) / NM <= 36.1


def test_join_stays_near_when_the_margin_leaves_only_a_far_place() -> None:
    """A gap of 6 NM ahead, and open country 25 NM and more to the right."""
    threat = threat_box(-50, -90, 150, -3).union(threat_box(-50, 3, 150, 20))

    join = join_point(threat)

    assert join.distance(threat) / NM < 0.1
    assert abs(join.y) / NM < 4
