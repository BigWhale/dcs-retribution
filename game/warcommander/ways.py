"""Places along the route of a front, without any state.

A place on a front is its progress: how far it is from blue's base along the front's
route, in metres.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dcs.mapping import Point

    from game.theater import FrontLine

#: The line comes no nearer to a base.
FROM_A_BASE = 3000


def point_at(front: FrontLine, progress: float) -> Point:
    """The point of the route there; an end of the route for a place beyond it."""
    if progress >= front.route_length:
        return front.red_cp.position
    return front.point_along_route_from_blue(max(progress, 0))


def clear_of_bases(front: FrontLine, progress: float) -> float:
    """The nearest place that is not too near to either base; the middle of a route
    too short for one."""
    length = front.route_length
    nearest = min(FROM_A_BASE, length / 2)
    return min(max(progress, nearest), length - nearest)
