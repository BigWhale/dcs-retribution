"""The staff of both armies: its look at the war, once a minute of mission time.

`follow` notes from a snapshot of the campaign's own mission where the vehicles are,
which groups on their way have reached their front, and where the front lines stand:
in the middle between the main bodies of both sides. The arrival of a convoy is up to
`game.warcommander.convoys.supply`, which comes between `follow` and `command`.

`command` then picks the tactic of every battle group and works out the one order that
it should have (`BattleGroup.wanted`). An order stays the same by value until there is a
reason for another one, as each new one is sent to the mission
(`game.companionlink.ordering`). Nothing is sent here. Who stands idle is steered, and
who is left behind the enemy's line is given up (`game.warcommander.steering`). CAS and
the drones follow the lines in `game.warcommander.aircover`.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property, lru_cache
from statistics import median
from typing import Optional, TYPE_CHECKING

from dcs.mapping import Point
from dcs.vehicles import vehicle_map

from game.dcs.groundunittype import GroundUnitType
from game.theater.player import Player
from game.warcommander.army import (
    Army,
    ARTILLERY,
    BattleGroup,
    Duty,
    Fire,
    FrontState,
    gathering_place,
    GroupOrder,
    line_between_armies,
    main_body,
    middle_of,
    Move,
    steady_body,
    Tactic,
)
from game.warcommander.steering import gives_up, is_left_behind, steer, watch
from game.warcommander.tactics import (
    assign_attacks,
    EnemyGroup,
    is_soldier,
    next_to_clear,
    odds_of,
    spearheads_of,
    tactic_for,
    weight,
    who_clears,
)
from game.warcommander.ways import (
    between,
    beside,
    direction_at,
    is_clear_ahead,
    is_in_danger,
    lanes,
    next_stretch,
    place_for_group,
    point_at,
    rest_of,
    THERE_WITHIN,
    up_to,
)

if TYPE_CHECKING:
    from game import Game
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit
    from game.sim import GameUpdateEvents
    from game.theater import FrontLine

log = logging.getLogger("game.warcommander")

#: A group on its way counts for its front from this distance to the main body.
ARRIVED_WITHIN = 5000
#: The line is told anew when it is this far from where it was told.
TOLD_AFTER = 1000
#: The log tells of the line when it has moved this far since it last did.
LOGGED_AFTER = 5000
#: How far back the history of a front's line goes.
HISTORY = timedelta(hours=1)

#: A step goes this far on from the main body.
STEP = 5000
#: The next step begins without those that are not there by now.
STEP_WAITS = timedelta(minutes=20)
#: Main bodies farther apart than this close up, until they are as near as that.
CLOSE_UP_FROM = 15000
CLOSE_UP_TO = 10000
#: DCS's vehicles open fire at about 4 km: a group too weak for its enemy stays away.
KEEP_AWAY = 5000
#: Where a group that stops forms its line, ahead of its place.
STOP_AHEAD = 100

#: The order to attack is given anew when the enemy is this far from where it sent,
TARGET_MOVED = 1000
#: or this far from there when the group has come as near as that to it.
MISSED = 200

#: A group by road is stuck when it moved less than this in that time.
STUCK_WITHIN = 500
STUCK_AFTER = timedelta(minutes=20)

#: The support stands this far behind the main body, and follows it when it is farther
#: than that from there.
SUPPORT_BEHIND = 5000
SUPPORT_FOLLOWS = 2000
#: The artillery fires at no place with an own unit this near.
SAFE_FROM_FIRE = 1000
ROUNDS = 10
FIRE_AGAIN = timedelta(minutes=5)

#: A side in the snapshot.
SIDES = {Player.RED: 1, Player.BLUE: 2}


def follow(
    game: Game, snapshot: LiveSnapshot, now: datetime, events: GameUpdateEvents
) -> None:
    """Brings the armies' places, the arrivals and the front lines up to date."""
    _note_places(game, snapshot)
    _start_afresh(game.war.army, (snapshot.boot, snapshot.session), now)
    fronts = list(game.theater.conflicts())
    came = [
        group
        for front in fronts
        for player in (Player.BLUE, Player.RED)
        for group in _note_arrivals(game, front, player)
    ]
    if any(group.support for group in came):
        # It becomes one with the support that is there.
        game.war.army.join_small()
    states = game.war.army.fronts
    game.war.army.fronts = {
        (front.blue_cp.id, front.red_cp.id): _follow_line(
            front, states.get((front.blue_cp.id, front.red_cp.id)), now, events
        )
        for front in fronts
    }
    events.update_army()


def _note_places(game: Game, snapshot: LiveSnapshot) -> None:
    dead = game.live.dead
    seen = {u.name: u for u in snapshot.units if u.name not in dead}
    for group in game.war.army.groups:
        for unit in group.units:
            if (live := seen.get(unit.name)) is not None:
                unit.place = Point(live.x, live.y, game.theater.terrain)
                group.in_mission = True
        if group.convoy is not None and (place := group.place) is not None:
            group.convoy.position = place


def _start_afresh(army: Army, mission: tuple[str, int], now: datetime) -> None:
    """In another mission than the last one given orders, every group gets its order
    again: what is timed from an order starts now. The clock may have gone back."""
    if army.confirmed_in in (None, mission):
        return
    army.drones.clear()
    for group in army.groups:
        group.watch = None
        if group.wanted is not None:
            group.wanted_since, group.wanted_from = now, group.place
    for state in army.fronts.values():
        state.steps = {player: (at, now) for player, (at, _) in state.steps.items()}


def _note_arrivals(game: Game, front: FrontLine, player: Player) -> list[BattleGroup]:
    """Notes which of the side's groups have reached the front, without convoys; those
    that did now."""
    # Not of spearheads, which nobody behind them would ever catch up with.
    body = steady_body(front, player)
    came = []
    for group in game.war.army.groups:
        if group.arrived or group.player is not player or group.front != front:
            continue
        if group.convoy is not None:
            continue
        if _has_arrived(group, None if body is None else point_at(front, body)):
            group.arrived = True
            group.way = ()
            came.append(group)
    return came


def _has_arrived(group: BattleGroup, body: Optional[Point]) -> bool:
    place = group.place
    if place is None:
        return False
    goal = body or (group.way[-1] if group.way else None)
    # Without a way it has nowhere left to go.
    return goal is None or place.distance_to_point(goal) <= ARRIVED_WITHIN


def _follow_line(
    front: FrontLine,
    state: Optional[FrontState],
    now: datetime,
    events: GameUpdateEvents,
) -> FrontState:
    if state is None:
        start = front.progress_of(front.position)
        state = FrontState(start, history=[], steps={}, cas_at=start, logged=start)
    line = line_between_armies(front)
    if line is not None and abs(line - state.line) >= TOLD_AFTER:
        state.line = line
    # Nor what came later than now: a mission written again from a save goes back.
    state.history = [
        (at, was) for at, was in state.history if at < now and now - at < HISTORY
    ]
    state.history.append((now, state.line))

    # Also when it has not moved: the front may be a new one, made by a capture.
    front.live_progress = state.line
    told = front.position
    front.update_position()
    if front.position.distance_to_point(told) > 1:
        events.update_front_line(front)
    _log_line(front, state)
    return state


def _log_line(front: FrontLine, state: FrontState) -> None:
    moved = state.line - state.logged
    if abs(moved) < LOGGED_AFTER:
        return
    state.logged = state.line
    blue, red = front.blue_cp, front.red_cp
    log.info(
        f"Army: {blue.name}-{red.name}: the line moved {abs(moved) / 1000:.0f} km "
        f"towards {(red if moved > 0 else blue).name}, now {state.line / 1000:.0f} km "
        f"from {blue.name}"
    )


def command(game: Game, snapshot: LiveSnapshot, now: datetime) -> list[BattleGroup]:
    """Sets the tactic, the target and the wanted order of every group, after
    `follow`. The groups that are lost behind the enemy's line, for the caller to take
    out (`game.companionlink.livelosses.write_off`)."""
    groups = {side: _ground_groups(game, snapshot, side) for side in SIDES}
    known = {side: [p for g in groups[side] for p in g.units] for side in SIDES}
    # Soldiers keep nobody off the road: those that outlive their fight stay where they
    # are for good, and would block it for as long.
    vehicles = {side: [p for g in groups[side] for p in g.vehicles] for side in SIDES}
    by_name = {side: {g.name: g for g in groups[side]} for side in SIDES}
    lives = {
        u.name: _life_of(u) for u in snapshot.units if u.name not in game.live.dead
    }
    for group in game.war.army.groups:
        # A convoy that waits to be put into the mission does not stand idle.
        if group.in_mission:
            watch(group, lives, by_name[group.player.opponent], now)
    for group in game.war.army.groups:
        if not group.arrived and group.in_mission:
            with _logged(group.name):
                _go_to_the_front(group, vehicles[group.player.opponent], now)
    for front in game.theater.conflicts():
        for player in (Player.BLUE, Player.RED):
            with _logged(f"{player.name} at {front.blue_cp.name}-{front.red_cp.name}"):
                _Side(
                    game,
                    front,
                    player,
                    game.war.army.fronts[front.blue_cp.id, front.red_cp.id],
                    groups[player.opponent],
                    known[player.opponent],
                    vehicles[player.opponent],
                    known[player],
                    now,
                ).command()
    is_on_land = game.theater.is_on_land
    for group in game.war.army.groups:
        with _logged(group.name):
            enemies = by_name[group.player.opponent]
            if (order := steer(group, enemies, is_on_land, now)) is not None:
                _order(group, order, now)
    return _left_behind(game, now)


def _left_behind(game: Game, now: datetime) -> list[BattleGroup]:
    """The groups at a front that are lost behind the enemy's line there."""
    lost = []
    for group in game.war.army.groups:
        front, place = group.front, group.place
        if front is None or place is None or not group.arrived:
            continue
        state = game.war.army.fronts[front.blue_cp.id, front.red_cp.id]
        beyond = front.progress_of(place) - state.line
        enemy_wins = state.tactics.get(group.player.opponent) is Tactic.SPEARHEAD
        behind = beyond if group.player.is_blue else -beyond
        if is_left_behind(group, behind, enemy_wins, now):
            log.info(
                f"Army: {group.name} is lost behind the enemy's line, "
                f"{len(group.units)} vehicles"
            )
            lost.append(group)
    return lost


@contextmanager
def _logged(who: str) -> Iterator[None]:
    """An error with one of them is logged, and the others get their orders."""
    try:
        yield
    except Exception:
        log.exception(f"Army: commanding {who} failed")


def _ground_groups(
    game: Game, snapshot: LiveSnapshot, player: Player
) -> list[EnemyGroup]:
    dead = game.live.dead
    terrain = game.theater.terrain
    places: dict[str, list[Point]] = {}
    vehicles: dict[str, list[Point]] = {}
    strengths: dict[str, float] = {}
    lives: dict[str, float] = {}
    for unit in snapshot.units:
        if (
            unit.category != "ground"
            or unit.side != SIDES[player]
            or unit.name in dead
            or (unit.life is not None and unit.life <= 0)
        ):
            continue
        at = Point(unit.x, unit.y, terrain)
        places.setdefault(unit.group, []).append(at)
        if not _is_soldier(unit.type):
            vehicles.setdefault(unit.group, []).append(at)
        strengths[unit.group] = strengths.get(unit.group, 0) + _weight_of(unit.type)
        lives[unit.group] = lives.get(unit.group, 0) + _life_of(unit)
    groups = []
    for name, units in places.items():
        place = middle_of(units)
        assert place is not None
        groups.append(
            EnemyGroup(
                name,
                place,
                tuple(units),
                tuple(vehicles.get(name, ())),
                strengths[name],
                lives[name],
            )
        )
    return groups


def _life_of(unit: LiveUnit) -> float:
    return 1.0 if unit.life is None else unit.life


@lru_cache(maxsize=None)
def _type_of(dcs_type: str) -> Optional[GroundUnitType]:
    vehicle = vehicle_map.get(dcs_type)
    if vehicle is None:
        return None
    return next(GroundUnitType.for_dcs_type(vehicle), None)


def _weight_of(dcs_type: str) -> float:
    unit_type = _type_of(dcs_type)
    return 0.0 if unit_type is None else weight(unit_type)


def _is_soldier(dcs_type: str) -> bool:
    # One of a type not known here may be a vehicle.
    unit_type = _type_of(dcs_type)
    return unit_type is not None and is_soldier(unit_type)


@dataclass
class _Side:
    """One side of a front at this look."""

    game: Game
    front: FrontLine
    player: Player
    state: FrontState
    enemies: list[EnemyGroup]
    #: Every known enemy ground unit, those without the soldiers, and every own one.
    enemy_units: list[Point]
    enemy_vehicles: list[Point]
    own_units: list[Point]
    now: datetime

    def command(self) -> None:
        body = main_body(self.front, self.player)
        self._command_groups()
        self._command_support(body)

    @cached_property
    def groups(self) -> list[BattleGroup]:
        """The battle groups that are at the front."""
        army = self.game.war.army
        return [
            g
            for g in army.at_front(self.front, self.player)
            if g.arrived and g.place is not None
        ]

    @cached_property
    def odds(self) -> float:
        theirs = self.game.war.army.at_front(self.front, self.player.opponent)
        return odds_of(
            sum(g.strength for g in self.groups),
            sum(g.strength for g in theirs if g.arrived),
        )

    @property
    def tactic(self) -> Tactic:
        """The front's, by the odds."""
        return self.state.tactics.get(self.player, Tactic.LINE)

    @property
    def sign(self) -> int:
        """Which way along the route the enemy is."""
        return 1 if self.player.is_blue else -1

    @property
    def enemy_base(self) -> Point:
        return self.front.control_point_hostile_to(self.player).position

    # The battle groups.

    def _command_groups(self) -> None:
        before = self.tactic
        self.state.tactics[self.player] = tactic_for(before, self.odds)
        ended = before is not self.tactic and self.tactic is Tactic.LINE
        if before is Tactic.LINE is not self.tactic:
            # The step was only to close up.
            self.state.steps.pop(self.player, None)
        spearheads = self._spearheads()

        for group in self.groups:
            gives_up(group, self.now)
        free = self._attack(self._clear_the_base(), spearheads)
        for group in free:
            if group.name in spearheads:
                self._drive(group)
        others = [g for g in free if g.name not in spearheads]
        # Not from the main body: that counts the groups that attack elsewhere, and the
        # others would stand, or be sent back, for them.
        steps_from = (
            median(self.front.progress_of(_place(g)) for g in others)
            if others
            else None
        )
        if self.tactic is not Tactic.LINE:
            self._step(others, Tactic.ADVANCE, self._advance_to(steps_from))
        elif self.odds >= 1 and not ended:
            self._step(others, Tactic.LINE, self._close_up_to(steps_from))
        else:
            self._stop(others)

    def _spearheads(self) -> list[str]:
        """The names of the groups picked, which stay picked while the tactic does."""
        if self.tactic is not Tactic.SPEARHEAD:
            self.state.spearheads.pop(self.player, None)
            return []
        names = {g.name for g in self.groups}
        picked = [n for n in self.state.spearheads.get(self.player, []) if n in names]
        if not picked:
            picked = [g.name for g in spearheads_of(self.groups)]
        self.state.spearheads[self.player] = picked
        return picked

    def _do(
        self,
        group: BattleGroup,
        duty: Duty,
        tactic: Tactic,
        target: Optional[str] = None,
    ) -> bool:
        """Notes what the group does now; whether that is another duty than before."""
        if (group.tactic, group.target) != (tactic, target):
            log.info(
                f"Army: {group.name}: {tactic.name}{f' {target}' if target else ''}, "
                f"odds {self.odds:.1f}"
            )
        group.tactic, group.target = tactic, target
        changed = group.duty is not duty
        group.duty = duty
        return changed

    def _clear_the_base(self) -> list[BattleGroup]:
        """Sends the groups near the enemy base against its last ground units, then
        into it; returns the other groups."""
        base = self.enemy_base
        clearing = [g for g in self.groups if g.duty is Duty.CLEAR]
        sent = who_clears(self.groups, clearing, base)
        for group in sent:
            current = group.target if group in clearing else None
            found = next_to_clear(_place(group), current, self.enemies, base)
            if found is None:
                self._do(group, Duty.CLEAR, Tactic.SPEARHEAD)
                _order(group, _move_to(base), self.now)
            else:
                self._do(group, Duty.CLEAR, Tactic.ATTACK, found[0])
                self._go_for(group, *found)
        return [g for g in self.groups if g not in sent]

    def _attack(
        self, free: list[BattleGroup], spearheads: Collection[str]
    ) -> list[BattleGroup]:
        """Sends groups against the enemy groups behind the line and near; returns the
        others."""
        attacks = assign_attacks(free, self.enemies, spearheads, self._behind_the_line)
        for group, enemy in attacks:
            self._do(group, Duty.ATTACK, Tactic.ATTACK, enemy.name)
            self._go_for(group, enemy.name, enemy.place)
        sent = [group for group, _ in attacks]
        return [g for g in free if g not in sent]

    def _behind_the_line(self, enemy: EnemyGroup) -> float:
        """How far on our side of the line it is; 0 for one that is not. One that
        fights at another front is not behind this one."""
        if self._front_of.get(enemy.name, self.front) != self.front:
            return 0
        progress = self.front.progress_of(enemy.place)
        return max((self.state.line - progress) * self.sign, 0)

    @cached_property
    def _front_of(self) -> dict[str, FrontLine]:
        """The fronts of the DCS groups that have arrived there."""
        return {
            unit.dcs_group: front
            for group in self.game.war.army.groups
            if group.arrived and (front := group.front) is not None
            for unit in group.units
        }

    def _go_for(self, group: BattleGroup, target: str, at: Point) -> None:
        order = group.wanted
        if isinstance(order, Move) and order.attack == target:
            end = _end_of(group, order)
            # Also where no enemy is seen: the staff knows where it is.
            there = _place(group).distance_to_point(end) <= MISSED
            if end.distance_to_point(at) <= (MISSED if there else TARGET_MOVED):
                return
        _order(group, replace(_move_to(at), attack=target), self.now)

    # Along the front.

    def _drive(self, group: BattleGroup) -> None:
        fresh = self._do(group, Duty.DRIVE, Tactic.SPEARHEAD)
        end = self.front.route_length if self.player.is_blue else 0
        start = self.front.progress_of(_place(group))
        route = between(self.front, start, end)
        _drive_along(group, route, self.enemy_vehicles, self.now, fresh)

    def _advance_to(self, body: Optional[float]) -> Optional[float]:
        if body is None:
            return None
        return min(max(body + self.sign * STEP, 0), self.front.route_length)

    def _close_up_to(self, body: Optional[float]) -> Optional[float]:
        """Where the next step to an enemy too far away goes; None when it is near
        enough. The other side may be closing up as well."""
        theirs = main_body(self.front, self.player.opponent)
        if body is None or theirs is None:
            return None
        closing = self.player in self.state.steps
        if not closing and (theirs - body) * self.sign <= CLOSE_UP_FROM:
            return None
        if (step := self.state.steps.get(self.player.opponent)) is not None:
            theirs = step[0]
        room = (theirs - body) * self.sign - CLOSE_UP_TO
        # A group stops up to that far from its place anyway.
        if room < THERE_WITHIN:
            return None
        return body + self.sign * min(STEP, room)

    def _step(
        self, groups: list[BattleGroup], tactic: Tactic, onward: Optional[float]
    ) -> None:
        """Moves the groups to their places in the side's step, side by side. The
        places are worked out once: when a step begins, `onward`, or a group joins."""
        stepping = [g for g in groups if g.duty is Duty.STEP]
        step = self.state.steps.get(self.player)
        if (
            step is None
            or not stepping
            or all(_is_there(g) for g in stepping)
            or self.now - step[1] >= STEP_WAITS
        ):
            if onward is None or not groups:
                self._stop(groups)
                return
            if self._is_held_by_a_fight:
                for group in groups:
                    self._do(group, Duty.STEP, tactic)
                    if group not in stepping:
                        self._halt(group)
                return
            step = (onward, self.now)
            self.state.steps[self.player] = step
            stepping = []

        careful = tactic is Tactic.LINE
        taken = [_end_of(g, g.wanted) for g in stepping if isinstance(g.wanted, Move)]
        for group, offset in zip(groups, lanes(len(groups))):
            self._do(group, Duty.STEP, tactic)
            if group in stepping:
                if careful and self._heads_for_enemies(group):
                    self._halt(group)
                continue
            place = place_for_group(
                self.game.theater,
                self.front,
                step[0],
                offset,
                len(group.units),
                others=taken,
                enemies=self.enemy_units if careful else (),
                from_enemies=KEEP_AWAY,
            )
            if place is None:
                self._halt(group)
                continue
            taken.append(place)
            _order(group, _move_to(place), self.now)

    @property
    def _is_held_by_a_fight(self) -> bool:
        """Whether the front waits for the end of a fight: without a clear advantage no
        next step begins while a group of the side attacks."""
        return self.tactic is Tactic.ADVANCE and any(
            g.duty is Duty.ATTACK for g in self.groups
        )

    def _stop(self, groups: list[BattleGroup]) -> None:
        self.state.steps.pop(self.player, None)
        for group in groups:
            if self._do(group, Duty.HOLD, Tactic.LINE):
                self._halt(group)

    def _halt(self, group: BattleGroup) -> None:
        """Lets the group form a line where it is, unless it has done so."""
        order = group.wanted
        if order is None or (
            isinstance(order, Move)
            and not order.road
            and order.attack is None
            and _is_there(group)
        ):
            return
        place = _place(group)
        towards = direction_at(self.front, self.front.progress_of(place))
        ahead = place.point_from_heading(towards.degrees, self.sign * STOP_AHEAD)
        on_land = self.game.theater.is_on_land(ahead)
        _order(group, _move_to(ahead if on_land else place), self.now)

    def _heads_for_enemies(self, group: BattleGroup) -> bool:
        order = group.wanted
        return (
            isinstance(order, Move)
            and not _is_there(group)
            and _any_within(_end_of(group, order), KEEP_AWAY, self.enemy_units)
        )

    # The support.

    def _command_support(self, body: Optional[float]) -> None:
        group = self.game.war.army.support_at(self.front, self.player)
        if group is None or not group.arrived or group.place is None:
            return
        group.duty = Duty.HOLD
        careful = self.tactic is Tactic.LINE
        if careful and self._heads_for_enemies(group):
            self._halt(group)
        elif body is not None and self._follow_the_main_body(group, body, careful):
            return
        self._fire(group)

    def _follow_the_main_body(
        self, group: BattleGroup, body: float, careful: bool
    ) -> bool:
        """Whether the support is on its way to its place behind the main body."""
        order = group.wanted
        at = _end_of(group, order) if isinstance(order, Move) else _place(group)
        progress = body - self.sign * SUPPORT_BEHIND
        if at.distance_to_point(point_at(self.front, progress)) > SUPPORT_FOLLOWS:
            place = beside(self.game.theater, self.front, progress, 0)
            if at.distance_to_point(place) > SUPPORT_FOLLOWS and not (
                careful and _any_within(place, KEEP_AWAY, self.enemy_units)
            ):
                _order(group, _move_to(place), self.now)
                return True
        return (
            not _is_there(group)
            and group.wanted_since is not None
            and self.now - group.wanted_since < STEP_WAITS
        )

    def _fire(self, group: BattleGroup) -> None:
        """Fires at the nearest enemy group in range, for some minutes at a time."""
        order = group.wanted
        fired = isinstance(order, Fire)
        if isinstance(order, Fire) and group.wanted_since is not None:
            aim = Point(order.x, order.y, self.game.theater.terrain)
            if self.now - group.wanted_since < FIRE_AGAIN and self._is_safe(aim):
                return
        place = _place(group)
        ranges = [
            u.unit_type.dcs_unit_type.threat_range
            for u in group.units
            if u.unit_type.unit_class in ARTILLERY
        ]
        in_range = sorted(
            (distance, e.name, e.place)
            for e in self.enemies
            if (distance := place.distance_to_point(e.place)) <= max(ranges, default=0)
        )
        target = next((p for _, _, p in in_range if self._is_safe(p)), None)
        if target is None:
            if fired:
                self._halt(group)
            return
        guns = sum(r >= place.distance_to_point(target) for r in ranges)
        salvo = order.salvo + 1 if isinstance(order, Fire) else 1
        _order(group, Fire(target.x, target.y, ROUNDS * guns, salvo), self.now)

    def _is_safe(self, aim: Point) -> bool:
        return not _any_within(aim, SAFE_FROM_FIRE, self.own_units)


def _go_to_the_front(group: BattleGroup, enemies: list[Point], now: datetime) -> None:
    """Moves a group that has not arrived along its way, then along the front's route
    to the main body there, or without one to where that would gather."""
    place, front = group.place, group.front
    if place is None:
        return
    group.tactic, group.target = Tactic.LINE, None
    fresh = group.duty is not Duty.WAY
    group.duty = Duty.WAY
    route = rest_of(group.way, place) if group.way else []
    if not route or place.distance_to_point(route[-1]) <= THERE_WITHIN:
        # Driven to its end, or the group would come back to it.
        group.way = ()
        if front is None:
            return
        body = main_body(front, group.player)
        if body is None:
            body = gathering_place(front, group.player)
        route = between(front, front.progress_of(place), body)
    _drive_along(group, route, enemies, now, fresh)


def _drive_along(
    group: BattleGroup,
    route: list[Point],
    enemies: list[Point],
    now: datetime,
    fresh: bool,
) -> None:
    """Gives the group the next stretch of its route when it needs one: at the end of
    the last, when that goes by road and an enemy came near to it, or when it goes off
    road for an enemy that is gone."""
    order, place = group.wanted, _place(group)
    if not fresh and isinstance(order, Move) and not _is_there(group):
        if not order.road:
            if group.was_stuck or not is_clear_ahead(route, enemies):
                return
        else:
            if not is_in_danger(up_to(route, _end_of(group, order)), enemies):
                _leave_the_road_if_stuck(group, order, now)
                return
    if place.distance_to_point(route[-1]) <= THERE_WITHIN:
        return
    # Off road it was sent to where the road is clear, if only for a short rest. A
    # convoy is a column anyway.
    came_off_road = not fresh and isinstance(order, Move) and not order.road
    points, road = next_stretch(
        route,
        enemies,
        short_end_by_road=came_off_road or group.convoy is not None,
    )
    _order(group, Move(tuple((p.x, p.y) for p in points), road), now)


def _leave_the_road_if_stuck(group: BattleGroup, order: Move, now: datetime) -> None:
    place = _place(group)
    if group.wanted_since is None or group.wanted_from is None:
        return
    if now - group.wanted_since < STUCK_AFTER:
        return
    if place.distance_to_point(group.wanted_from) < STUCK_WITHIN:
        log.info(f"Army: {group.name} is stuck on the road and leaves it")
        _order(group, replace(order, road=False), now)
        group.was_stuck = True
    else:
        group.wanted_since, group.wanted_from = now, place


def _order(group: BattleGroup, order: GroupOrder, now: datetime) -> None:
    if group.wanted == order:
        return
    group.wanted = order
    group.wanted_since = now
    group.wanted_from = group.place
    group.was_stuck = False


def _move_to(place: Point) -> Move:
    return Move(((place.x, place.y),), road=False)


def _place(group: BattleGroup) -> Point:
    place = group.place
    assert place is not None
    return place


def _end_of(group: BattleGroup, order: Move) -> Point:
    return _place(group).new_in_same_map(*order.points[-1])


def _is_there(group: BattleGroup) -> bool:
    """Whether the group is where its order sends it; also without one."""
    order = group.wanted
    return (
        not isinstance(order, Move)
        or _place(group).distance_to_point(_end_of(group, order)) <= THERE_WITHIN
    )


def _any_within(place: Point, distance: float, others: Sequence[Point]) -> bool:
    return any(place.distance_to_point(o) < distance for o in others)
