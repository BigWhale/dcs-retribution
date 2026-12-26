"""New vehicles for the armies of a dynamic campaign: how many a side makes, how many its
bases at the front need, and the convoys that bring them.

Only fighting vehicles count. A base with a front needs its stock (`STOCK`) and the full
strength of each of its fronts (`full_strength`).

`supply` looks once a minute of mission time, between the staff's `follow` and `command`.
Convoys of 5 to 10 vehicles drive from the bases in the rear to those at the front that
miss as many: first what the rear has in reserve, then new ones at the side's rate, which
leave from a base with an airfield or a working factory. A base that no such base reaches
by own roads gets its new ones without a convoy. While nothing is missing nothing is
made, and no more waits than one convoy. From the stock of a base convoys drive on to
its fronts.

A convoy is a `BattleGroup`. Its vehicles count in the armor of its `home` from the
start: the base it drives to, or for one to the line the base it leaves. It is made with
its starting place, and does nothing until it is in the mission (`in_mission`).

When a base falls that a convoy drives to or has yet to pass, it turns at once
(`SupplyConvoy.stops_without`, called by `Army.leave`). One that is not in the mission
yet is lost with its source.
"""

from __future__ import annotations

import logging
import random
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from heapq import heappop, heappush
from itertools import count as count_up, pairwise
from typing import Optional, TYPE_CHECKING

from dcs.mapping import Point
from shapely.geometry import LineString, MultiPoint

from game.ground_forces.ai_ground_planner import reserve_armor_for
from game.theater import Airfield
from game.theater.missiontarget import MissionTarget
from game.theater.player import Player
from game.transfers import Convoy
from game.unitmap import FrontLineUnit
from game.utils import dcs_to_shapely_point, kph
from game.warcommander.army import (
    ArmyUnit,
    BattleGroup,
    begin_anew,
    gathering_place,
    GROUP_SIZE,
    length_of,
    letters,
    main_body,
    make_vehicles,
    STOCK,
)
from game.warcommander.industry import fronts, note_start, pace
from game.warcommander.staff import ARRIVED_WITHIN
from game.warcommander.tactics import odds_of, weight
from game.warcommander.ways import distance_to, point_at, rest_of, THERE_WITHIN

if TYPE_CHECKING:
    from game import Game
    from game.coalition import Coalition
    from game.companionlink.snapshot import LiveSnapshot
    from game.dcs.groundunittype import GroundUnitType
    from game.theater import ControlPoint, FrontLine

log = logging.getLogger("game.warcommander")

#: The share of its full strength that a front loses with all ammo depots of its base.
LOST_WITHOUT_AMMO = 0.5

#: The vehicles of a convoy.
SMALLEST_CONVOY = 5
LARGEST_CONVOY = 10
#: From one vehicle of a convoy to the next at its start, and at least as far from
#: everything that stands there.
IN_THE_ROW = 20
#: No convoy leaves while an own battle group or another convoy is this near.
CLEAR_OF_THE_START = 200
#: A convoy to a base is there from this distance to the end of its way.
AT_THE_END = 2000

#: How fast a convoy drives, for the time it arrives.
SPEED = kph(40)

#: What `Production.progress` may be short of whole vehicles by, for rounding.
_ROUNDING = 1e-9


class SupplyConvoy(Convoy):
    """A convoy as the air sees it: a target named as its DCS group. What it has and
    where it goes is its group's; `position` follows the group at every look."""

    def __init__(
        self, group: BattleGroup, stops: tuple[ControlPoint, ...], start: Point
    ) -> None:
        # Not a transport of a turn: it has no transfers, and its number is the army's.
        MissionTarget.__init__(self, group.name, start)
        self.group = group
        #: The bases of its way, the first and the last included: at the start from its
        #: source to its home. One that turned round has the base it drove towards as
        #: the first. For one to the line only its home.
        self.stops = stops
        #: The base it leaves, whatever becomes of its way.
        self.source = stops[0]
        self.transfers = []
        #: Where the row began that it formed up in.
        self.start = start
        #: Whether its side lost it as a base fell.
        self.is_cut_off = False

    @property
    def is_to_the_line(self) -> bool:
        return len(self.stops) == 1

    @property
    def origin(self) -> ControlPoint:  # type: ignore[override]
        return self.stops[0]

    @property
    def destination(self) -> ControlPoint:  # type: ignore[override]
        return self.group.home

    @property
    def way(self) -> tuple[Point, ...]:
        """All of the roads between its stops, for one to a base."""
        return _way_along(self.stops)

    @property
    def route_start(self) -> Point:
        return self.start

    @property
    def route_end(self) -> Point:
        if self.group.way:
            return self.group.way[-1]
        front = self.group.front
        return self.group.home.position if front is None else front.position

    @property
    def units(self) -> dict[GroundUnitType, int]:
        return dict(Counter(u.unit_type for u in self.group.units))

    @property
    def size(self) -> int:
        return len(self.group.units)

    @property
    def player_owned(self) -> Player:
        return self.group.player

    @property
    def coalition(self) -> Coalition:
        return self.group.home.coalition.game.coalition_for(self.group.player)

    def is_friendly(self, to_player: Player) -> bool:
        return self.group.player is to_player

    def description(self) -> str:
        if self.is_to_the_line:
            return f"In a convoy from {self.origin} to the front"
        return super().description()

    def has_ahead(self, base: ControlPoint) -> bool:
        """Whether it has yet to come to the base; for one to a base."""
        return base in self.stops[self._road() + 1 :]

    def stops_without(self, fallen: ControlPoint) -> Optional[tuple[ControlPoint, ...]]:
        """The bases of its new way when one ahead of it falls, which still belongs to
        its side; for one to a base. The first two are those of the road it is on.

        By own roads it goes on to its home, or when that falls to the nearest own base
        connected to it that they lead to; else back to the last base it passed. Between
        two lost bases it goes on through the falling one to the nearest own base
        connected to that, as its battle groups do. None without any."""

        def is_own(cp: ControlPoint) -> bool:
            return cp is not fallen and cp.captured is self.group.player

        left = self.stops[self._road() :]
        behind, ahead = left[:2]
        turns = ((ahead, behind), (behind, ahead))
        roads = fallen.convoy_routes
        connected = sorted(
            (cp for cp, road in roads.items() if is_own(cp) and len(road) > 1),
            key=lambda cp: length_of(roads[cp]),
        )
        home = self.group.home
        for goal in connected if home is fallen else [home]:
            ways = {stops[0]: stops for stops in _ways_to(goal, without=fallen)}
            routes = [
                (first, *ways[then])
                for first, then in turns
                # One that comes back over this road is no better than the other turn.
                if then in ways and ways[then][1:2] != (first,)
            ]
            if routes:
                return min(routes, key=self._left_of)
        for first, then in turns:
            if is_own(then):
                return first, then
        if not connected:
            return None
        goal = connected[0]
        if goal in left[: left.index(fallen)]:
            return left[: left.index(goal) + 1]
        return *left[: left.index(fallen) + 1], goal

    def _road(self) -> int:
        """Which of the roads between its stops it is on; at a base the one that leaves
        it."""
        place = self.group.place
        if place is None:
            return 0
        distances = [
            distance_to(a.convoy_route_to(b), place) for a, b in pairwise(self.stops)
        ]
        nearest = min(distances)
        return max(i for i, distance in enumerate(distances) if distance == nearest)

    def _left_of(self, stops: Sequence[ControlPoint]) -> float:
        """How far it has to drive to the last of the bases from where it is."""
        way, place = _way_along(stops), self.group.place
        return length_of(way if place is None else rest_of(way, place))


@dataclass
class Production:
    """How far the next vehicles of a side are."""

    #: The vehicles made and not sent yet.
    progress: float = 0.0
    #: The latest mission time counted so far.
    counted_to: Optional[datetime] = None


def vehicle_rate(game: Game, player: Player) -> float:
    """How many vehicles the side makes an hour now, for all its fronts: by those it had
    when it was first counted (`note_start`), until then by those of now."""
    settings = game.settings
    rate = settings.vehicle_rate_blue if player.is_blue else settings.vehicle_rate_red
    at_start = game.war.side(player).fronts_at_start
    if at_start is None:
        at_start = fronts(game, player)
    return rate * at_start * pace(game, player)


def full_strength(front: FrontLine, player: Player) -> int:
    """The fighting vehicles that the side's battle groups there should have: those of
    its starting groups, and fewer with the ammo depot buildings of its base that are
    dead."""
    base = front.control_point_friendly_to(player)
    groups = base.coalition.game.war.army.groups_at_start[player]
    depots = base.total_ammo_depots_count
    dead = 1 - base.active_ammo_depots_count / depots if depots else 0.0
    return round(GROUP_SIZE * groups * (1 - LOST_WITHOUT_AMMO * dead))


def stock_at(cp: ControlPoint) -> int:
    """The fighting vehicles in the base's reserve."""
    return _fighting(reserve_armor_for(cp))


def missing_at(cp: ControlPoint) -> int:
    """The fighting vehicles that a base with a front still needs, without those on
    their way to it."""
    full = STOCK + sum(full_strength(f, cp.captured) for f in cp.front_lines.values())
    return max(0, full - _fighting(cp.base.armor))


def _fighting(armor: Mapping[GroundUnitType, int]) -> int:
    return sum(count for unit_type, count in armor.items() if weight(unit_type) > 0)


def arrives_at(group: BattleGroup, now: datetime) -> Optional[datetime]:
    """About when the convoy is at its base, or at its side's main body at the front, by
    the rest of its way; None when nobody knows where it is."""
    place = group.place
    if place is None:
        return None
    route = rest_of(group.way, place) if group.way else [place]
    left = length_of(route)
    if (front := group.front) is not None:
        body = main_body(front, group.player)
        if body is None:
            body = gathering_place(front, group.player)
        left += abs(front.progress_of(route[-1]) - body)
    return now + timedelta(seconds=left / SPEED.meters_per_second)


def book_units(game: Game, group: BattleGroup) -> None:
    """The group's home loses its units when they die in the mission from now on."""
    for unit in group.units:
        game.live.name_map.front_line_units[unit.name] = FrontLineUnit(
            unit.unit_type, group.home
        )


def supply(game: Game, snapshot: LiveSnapshot, now: datetime) -> None:
    """Takes in the convoys of both sides that have arrived, and sends those that are
    due."""
    sides = (Player.BLUE, Player.RED)
    for player in sides:
        note_start(game, player)
    for player in sides:
        # A side without an army has no types of vehicles to make.
        if not game.war.army.groups_at_start[player]:
            continue
        try:
            _Supply(game, player, snapshot, now).run()
        except Exception:
            log.exception(f"Army: the supply of {player.name.lower()} failed")


@dataclass(frozen=True)
class _Row:
    """Where a convoy forms up."""

    #: Its place nearest to where the road begins.
    start: Point
    #: One for each vehicle, the leader's first.
    places: list[Point]


class _Supply:
    """The supply of one side at this look."""

    def __init__(
        self, game: Game, player: Player, snapshot: LiveSnapshot, now: datetime
    ) -> None:
        self.game = game
        self.army = game.war.army
        self.player = player
        self.now = now
        terrain = game.theater.terrain
        #: Everything that stands on the ground in the mission.
        self.standing = [
            Point(u.x, u.y, terrain)
            for u in snapshot.units
            if not u.in_air
            and u.name not in game.live.dead
            and (u.life is None or u.life > 0)
        ]

    def run(self) -> None:
        self._take_in()
        for base in self._front_bases():
            self._supply_the_line(base)
        self._send_reserves()
        self._send_new_ones()

    # Arrivals.

    def _take_in(self) -> None:
        for group in list(self.army.groups):
            if (
                group.convoy is None
                or not group.in_mission
                or group.player is not self.player
                or (place := group.place) is None
            ):
                continue
            if group.goes_to_a_base:
                # Without a way it has nowhere left to go.
                if (
                    not group.way
                    or place.distance_to_point(group.way[-1]) <= AT_THE_END
                ):
                    self._store(group)
            elif (front := group.front) is None:
                # Its side has no front left that it could go to.
                if not group.way:
                    self._store(group)
            elif _is_at_the_line(group, group.convoy, place, front):
                self._join(group, front)

    def _store(self, group: BattleGroup) -> None:
        """The convoy leaves the mission, and its vehicles are in the reserve."""
        self.army.groups.remove(group)
        for unit in group.units:
            self.game.live.name_map.front_line_units.pop(unit.name, None)
            self.game.live.deleted_units.add(unit.name)
        log.info(
            f"Army: {group.name} reached {group.home.name} with {len(group.units)} "
            f"vehicles, stock {stock_at(group.home)}"
        )

    def _join(self, group: BattleGroup, front: FrontLine) -> None:
        """The convoy joins the weakest battle group there, or becomes one while the
        front has fewer than at the start and the two would be too big. While all of
        that number are still on their way it waits for them."""
        groups = self.army.at_front(front, self.player)
        full = len(groups) >= self.army.groups_at_start[self.player]
        weakest = min(
            (g for g in groups if g.arrived), key=lambda g: g.strength, default=None
        )
        if weakest is not None and (
            weakest.fighting_units + group.fighting_units <= GROUP_SIZE or full
        ):
            weakest.units += group.units
            self.army.groups.remove(group)
            log.info(f"Army: {group.name} joined {weakest.name}")
            return
        if full:
            return
        taken = {g.name for g in self.army.groups}
        names = (f"{group.home.name} {letters(i)}" for i in count_up())
        name = next(n for n in names if n not in taken)
        log.info(f"Army: {group.name} is {name} now")
        group.name, group.convoy = name, None
        group.arrived, group.way = True, ()
        begin_anew(group)

    # Departures.

    def _front_bases(self) -> list[ControlPoint]:
        return [
            cp
            for cp in self.game.theater.control_points_for(self.player)
            if cp.has_frontline
        ]

    def _supply_the_line(self, base: ControlPoint) -> None:
        by_need = sorted(
            base.front_lines.items(),
            key=lambda front: self.army.need_at(base, front[0], self.player),
        )
        for enemy, front in by_need:
            missing = full_strength(front, self.player) - self.army.fighting_units_of(
                front, self.player
            )
            size = min(LARGEST_CONVOY, missing, stock_at(base))
            if size < SMALLEST_CONVOY:
                continue
            row = self._row(base, enemy, size)
            if row is None:
                continue
            types = _some_of(_fighting_reserve(base), size)
            group = self._form(row, types, home=base, enemy=enemy, stops=(base,))
            log.info(
                f"Army: {group.name} leaves {base.name} for the front with "
                f"{enemy.name} with {size} vehicles"
            )

    def _in_need(self) -> list[ControlPoint]:
        """The bases that miss enough for a convoy, the one with the worst odds
        first."""
        bases = [cp for cp in self._front_bases() if missing_at(cp) >= SMALLEST_CONVOY]
        return sorted(bases, key=lambda cp: (self._odds_at(cp), -missing_at(cp)))

    def _odds_at(self, base: ControlPoint) -> float:
        """All that the base has, on its way or not, against the enemy's battle groups
        at its fronts."""
        ours = sum(weight(t) * n for t, n in base.base.armor.items())
        theirs = sum(
            group.strength
            for front in base.front_lines.values()
            for group in self.army.at_front(front, self.player.opponent)
        )
        return odds_of(ours, theirs)

    def _send_reserves(self) -> None:
        """What the bases in the rear have costs nothing of the rate."""
        for base in self._in_need():
            stops = _nearest(base, lambda cp: stock_at(cp) >= SMALLEST_CONVOY)
            if stops is None:
                continue
            source = stops[0]
            size = min(LARGEST_CONVOY, missing_at(base), stock_at(source))
            row = self._row(source, stops[1], size)
            if row is None:
                continue
            types = _some_of(_fighting_reserve(source), size)
            source.base.commit_losses(Counter(types))
            base.base.commission_units(Counter(types))
            self._send(row, types, stops)

    def _send_new_ones(self) -> None:
        state = self.army.production.setdefault(self.player, Production())
        if state.counted_to is None:
            state.counted_to = self.now
        hours = max(0.0, (self.now - state.counted_to) / timedelta(hours=1))
        state.counted_to = max(state.counted_to, self.now)
        state.progress += hours * vehicle_rate(self.game, self.player)

        while in_need := self._in_need():
            if not self._serve_one_of(in_need, state):
                return
        state.progress = 0.0

    def _serve_one_of(self, in_need: list[ControlPoint], state: Production) -> bool:
        """Sends the first of the bases that can be reached now its vehicles, when
        enough are made; whether it did. One whose road is held up is passed over."""
        for base in in_need:
            size = min(LARGEST_CONVOY, missing_at(base))
            stops = _nearest(base, _sends_new_ones)
            row = None if stops is None else self._row(stops[0], stops[1], size)
            if stops is not None and row is None:
                continue
            if state.progress < size - _ROUNDING:
                return False
            state.progress = max(0.0, state.progress - size)
            types = make_vehicles(base, size)
            if stops is not None and row is not None:
                self._send(row, types, stops)
            else:
                log.info(
                    f"Army: {base.name} gets {size} vehicles directly, stock "
                    f"{stock_at(base)}"
                )
            return True
        # All of them wait, and no more is made than the first one's convoy.
        first = min(LARGEST_CONVOY, missing_at(in_need[0]))
        state.progress = min(state.progress, first)
        return False

    def _send(
        self, row: _Row, types: list[GroundUnitType], stops: tuple[ControlPoint, ...]
    ) -> None:
        """A convoy to a base; its vehicles are in that base's armor already."""
        group = self._form(row, types, home=stops[-1], enemy=None, stops=stops)
        group.way = _way_along(stops)
        log.info(
            f"Army: {group.name} leaves {stops[0].name} for {stops[-1].name} with "
            f"{len(types)} vehicles"
        )

    def _form(
        self,
        row: _Row,
        types: list[GroundUnitType],
        home: ControlPoint,
        enemy: Optional[ControlPoint],
        stops: tuple[ControlPoint, ...],
    ) -> BattleGroup:
        self.army.convoys_made += 1
        name = f"{self.player.name.capitalize()} Supply {self.army.convoys_made}"
        group = BattleGroup(
            name,
            self.player,
            home,
            enemy,
            support=False,
            units=[
                ArmyUnit(f"{name}-{i}", unit_type, dcs_group=name, place=place)
                for i, (unit_type, place) in enumerate(zip(types, row.places), start=1)
            ],
            arrived=False,
            in_mission=False,
        )
        group.convoy = SupplyConvoy(group, stops, row.start)
        book_units(self.game, group)
        self.army.groups.append(group)
        return group

    # The start.

    def _row(self, base: ControlPoint, to: ControlPoint, size: int) -> Optional[_Row]:
        """Where a convoy of that size forms up at the road to the other base; None
        while it cannot."""
        road = base.convoy_routes.get(to, ())
        if len(road) < 2:
            return None
        # Also what is not in the snapshot: convoys that are not in the mission yet.
        units = [(g, u.place) for g in self.army.groups for u in g.units if u.place]
        taken = MultiPoint(
            [dcs_to_shapely_point(p) for p in self.standing + [p for _, p in units]]
        )
        row = _campaigns_row(base.convoy_spawns.get(to, ()), size, taken)
        if row is None:
            row = _row_on(road, size, taken)
        if row is None:
            return None
        held_up = any(
            group.player is self.player
            and not group.support
            and row.start.distance_to_point(place) < CLEAR_OF_THE_START
            for group, place in units
        )
        return None if held_up else row


def _is_at_the_line(
    group: BattleGroup, convoy: SupplyConvoy, place: Point, front: FrontLine
) -> bool:
    """Whether the convoy is near enough to its side's main body, or without one at the
    place where that gathers. It clears its start first, or it would hold up the next
    one for as long as the battle group stays."""
    body, within = main_body(front, group.player), ARRIVED_WITHIN
    if body is None:
        body, within = gathering_place(front, group.player), THERE_WITHIN
    distance = place.distance_to_point(point_at(front, body))
    if distance <= THERE_WITHIN:
        return True
    left = place.distance_to_point(convoy.start) > 2 * CLEAR_OF_THE_START
    return left and distance <= within


def _sends_new_ones(cp: ControlPoint) -> bool:
    return isinstance(cp, Airfield) or cp.has_factory


def _nearest(
    base: ControlPoint, is_source: Callable[[ControlPoint], bool]
) -> Optional[tuple[ControlPoint, ...]]:
    """The bases on the way from the nearest source in the rear to the base, both
    included; None when no own roads lead there from any."""
    return next(
        (
            stops
            for stops in _ways_to(base)
            if not stops[0].has_frontline and is_source(stops[0])
        ),
        None,
    )


def _ways_to(
    base: ControlPoint, without: Optional[ControlPoint] = None
) -> Iterator[tuple[ControlPoint, ...]]:
    """The shortest way to the base from each own base that has one over own bases, the
    nearest first, all without that one. A road without points is none."""
    order = count_up()
    ways: list[tuple[float, int, tuple[ControlPoint, ...]]] = [
        (0.0, next(order), (base,))
    ]
    seen = {without}
    while ways:
        length, _, stops = heappop(ways)
        first = stops[0]
        if first in seen:
            continue
        seen.add(first)
        yield stops
        for cp in first.connected_points:
            road = cp.convoy_routes.get(first, ())
            if cp.captured is base.captured and cp not in seen and len(road) > 1:
                heappush(ways, (length + length_of(road), next(order), (cp, *stops)))


def _way_along(stops: Sequence[ControlPoint]) -> tuple[Point, ...]:
    """The roads from each of the bases to the next, as one."""
    way: list[Point] = []
    for a, b in zip(stops, stops[1:]):
        road = a.convoy_route_to(b)
        way += road[1:] if way and way[-1] == road[0] else road
    return tuple(way)


def _campaigns_row(
    spawns: Sequence[Point], size: int, taken: MultiPoint
) -> Optional[_Row]:
    """The places that the campaign has for convoys on that road, which lead back from
    its first point; None when they are too few or not free."""
    places = list(spawns[:size])
    if len(places) < size or any(
        taken.distance(dcs_to_shapely_point(p)) < IN_THE_ROW for p in places
    ):
        return None
    return _Row(places[0], places)


def _row_on(road: Sequence[Point], size: int, taken: MultiPoint) -> Optional[_Row]:
    """The nearest free places on the road one after the other, the leader's farthest
    on; None when the road has no such stretch."""
    line = LineString([dcs_to_shapely_point(p) for p in road])
    row: list[Point] = []
    at = 0.0
    while at <= line.length:
        here = line.interpolate(at)
        place = road[0].new_in_same_map(here.x, here.y)
        if taken.distance(here) < IN_THE_ROW:
            row = []
            at += 5
        elif any(place.distance_to_point(p) < IN_THE_ROW - 0.001 for p in row):
            # Around a bend.
            at += 1
        else:
            row.append(place)
            if len(row) == size:
                return _Row(row[0], row[::-1])
            at += IN_THE_ROW
    return None


def _fighting_reserve(cp: ControlPoint) -> dict[GroundUnitType, int]:
    return {t: n for t, n in reserve_armor_for(cp).items() if weight(t) > 0}


def _some_of(vehicles: Mapping[GroundUnitType, int], size: int) -> list[GroundUnitType]:
    return random.sample(list(vehicles), size, counts=list(vehicles.values()))
