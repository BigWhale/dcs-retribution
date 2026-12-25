"""Places and ways along the route of a front, without any state.

A place on a front is its progress: how far it is from blue's base along the front's
route, in metres. Beside the route a place has an offset too, in metres to the right as
seen from blue's base.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Sequence
from itertools import accumulate
from typing import Optional, TYPE_CHECKING

from shapely.geometry import LineString, MultiPoint

from game.utils import Heading, dcs_to_shapely_point, pairwise

if TYPE_CHECKING:
    from dcs.mapping import Point

    from game.theater import ConflictTheater, FrontLine

log = logging.getLogger("game.warcommander")

#: The line comes no nearer to a base.
FROM_A_BASE = 3000
#: From one battle group to the next, across the road.
BETWEEN_GROUPS = 2000
#: The nearest two groups of a side come where there is little open land.
CLOSEST = 1500
#: From one vehicle of a group to the next, side by side.
BETWEEN_UNITS = 40
#: `beside` comes nearer to the road by this much at a time.
TOWARDS_THE_ROAD = 250
#: The road's direction at a place is taken this far before and behind it.
DIRECTION_OVER = 1000

#: No group goes by road with an enemy this near to the way.
ENEMY_NEAR_THE_WAY = 10000
#: A way by road ends this far, along it, before the first place with an enemy near.
STOP_BEFORE = 10000
#: A shorter way is not worth forming a column.
SHORTEST_BY_ROAD = 10000
#: The way is searched for enemies near it this far at a time.
SEARCH_EVERY = 250
#: The most points an order may have in the mission.
MOST_POINTS = 50

#: Where a group may stand when its place is not free, from that place: along the road
#: and across it, the nearest first; over 1 km along the road only when nothing else is
#: free.
SHIFTS = sorted(
    ((x, y) for x in range(-2000, 2001, 500) for y in range(-4000, 4001, 500)),
    key=lambda shift: (abs(shift[0]) > 1000, shift[0] ** 2 + shift[1] ** 2, shift),
)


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


def direction_at(front: FrontLine, progress: float) -> Heading:
    """Where the route leads there, as seen from blue's base."""
    progress = min(max(progress, 0), front.route_length)
    before = point_at(front, progress - DIRECTION_OVER)
    behind = point_at(front, progress + DIRECTION_OVER)
    return Heading.from_degrees(before.heading_between_point(behind))


def lanes(count: int) -> list[float]:
    """The offsets of that many groups side by side."""
    return [(i - (count - 1) / 2) * BETWEEN_GROUPS for i in range(count)]


def beside(
    theater: ConflictTheater, front: FrontLine, progress: float, offset_m: float
) -> Point:
    """The point beside the route there, as much nearer to it as open land needs."""
    offset = abs(offset_m)
    while offset > 0:
        point = _off_the_road(front, progress, math.copysign(offset, offset_m))
        if theater.is_on_land(point):
            return point
        offset -= TOWARDS_THE_ROAD
    return theater.nearest_land_pos(point_at(front, progress))


def place_for_group(
    theater: ConflictTheater,
    front: FrontLine,
    progress: float,
    offset_m: float,
    units: int,
    others: Sequence[Point],
    enemies: Sequence[Point] = (),
    from_enemies: float = 0,
) -> Optional[Point]:
    """Where that many vehicles find room side by side, as near as possible to the
    place beside the route, and not too near to the other groups. Where there is no such
    place the groups come closer to each other, and the log says so.

    No place is nearer than `from_enemies` to one of the enemies; None if that leaves
    none.
    """

    def clear_of_enemies(point: Point) -> bool:
        return all(point.distance_to_point(e) >= from_enemies for e in enemies)

    for along, sideways in SHIFTS:
        if not 0 <= progress + along <= front.route_length and along:
            continue
        point = _off_the_road(front, progress + along, offset_m + sideways)
        if (
            all(point.distance_to_point(o) >= CLOSEST for o in others)
            and clear_of_enemies(point)
            and _has_room(theater, point, direction_at(front, progress + along), units)
        ):
            return point
    point = beside(theater, front, progress, offset_m)
    if not clear_of_enemies(point):
        return None
    if any(point.distance_to_point(o) < CLOSEST for o in others):
        log.info(
            f"Army: {front.blue_cp.name}-{front.red_cp.name}: little open land "
            f"{progress / 1000:.0f} km from {front.blue_cp.name}, groups stand close "
            "together"
        )
    return point


def between(front: FrontLine, start: float, end: float) -> list[Point]:
    """The route from one place to another, in either direction."""
    points = list(front.points)
    lengths = (a.distance_to_point(b) for a, b in pairwise(points))
    nearest, farthest = sorted((start, end))
    passed = [
        point
        for point, progress in zip(points, accumulate(lengths, initial=0.0))
        if nearest < progress < farthest
    ]
    if end < start:
        passed.reverse()
    # Not `point_at`: its rounded headings lead up to some 100 m off a long segment.
    line = _line(points)
    ends = [line.interpolate(progress) for progress in (start, end)]
    first, last = [points[0].new_in_same_map(p.x, p.y) for p in ends]
    return [first, *passed, last]


def rest_of(route: Sequence[Point], place: Point) -> list[Point]:
    """The route from its nearest point to the place on."""
    if len(route) < 2:
        return [place, *route]
    line = _line(route)
    at = line.project(dcs_to_shapely_point(place))
    here = line.interpolate(at)
    lengths = (a.distance_to_point(b) for a, b in pairwise(route))
    left = [
        point
        for point, passed in zip(route, accumulate(lengths, initial=0.0))
        if passed > at
    ]
    return [place.new_in_same_map(here.x, here.y), *(left or route[-1:])]


def next_stretch(
    route: Sequence[Point], enemies: Sequence[Point]
) -> tuple[tuple[Point, ...], bool]:
    """The points of the next part of a route, without its start, and whether it goes
    by road: as far as no enemy is near, if that is worth a column. Otherwise the whole
    way goes off road."""
    points, road = list(route[1:]), False
    length = _line(route).length
    danger = _first_danger(route, enemies)
    end = length if danger is None else danger - STOP_BEFORE
    if end >= SHORTEST_BY_ROAD:
        road = True
        if danger is not None:
            points = _cut(route, end)
    return tuple(points[:MOST_POINTS]), road


def is_in_danger(route: Sequence[Point], enemies: Sequence[Point]) -> bool:
    """Whether an enemy is too near to the way to go there by road."""
    if not enemies:
        return False
    return bool(_line(route).distance(_points(enemies)) < ENEMY_NEAR_THE_WAY)


def _off_the_road(front: FrontLine, progress: float, offset: float) -> Point:
    right = direction_at(front, progress).right
    return point_at(front, progress).point_from_heading(right.degrees, offset)


def _has_room(
    theater: ConflictTheater, place: Point, direction: Heading, units: int
) -> bool:
    """Whether the place is on open land, and none of the units in water."""
    flank = (units - 1) / 2 * BETWEEN_UNITS
    return theater.is_on_land(place) and all(
        theater.is_on_land(
            place.point_from_heading(direction.right.degrees, side),
            ignore_exclusion=True,
        )
        for side in (-flank, flank)
    )


def _first_danger(route: Sequence[Point], enemies: Sequence[Point]) -> Optional[float]:
    """How far along the route the first place with an enemy near is."""
    if not is_in_danger(route, enemies):
        return None
    line, known = _line(route), _points(enemies)
    for at in range(0, math.ceil(line.length), SEARCH_EVERY):
        if line.interpolate(at).distance(known) < ENEMY_NEAR_THE_WAY:
            return at
    return line.length


def _cut(route: Sequence[Point], length: float) -> list[Point]:
    """The points of the route as far as that, without its start."""
    lengths = (a.distance_to_point(b) for a, b in pairwise(route))
    passed = accumulate(lengths, initial=0.0)
    end = _line(route).interpolate(length)
    return [point for point, at in list(zip(route, passed))[1:] if at < length] + [
        route[0].new_in_same_map(end.x, end.y)
    ]


def _line(route: Iterable[Point]) -> LineString:
    return LineString([dcs_to_shapely_point(p) for p in route])


def _points(places: Iterable[Point]) -> MultiPoint:
    return MultiPoint([dcs_to_shapely_point(p) for p in places])
