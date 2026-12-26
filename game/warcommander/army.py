"""The battle groups of both sides in a dynamic campaign.

At its first turn after the start each side gets at each of its fronts the battle
groups of its setting (`battle_groups_blue`, `battle_groups_red`) and one support group
(`Army.raise_armies`). Their vehicles count in the armor of the group's `home`; what
the base has beyond them is its reserve. Each base with a front begins with `STOCK`
fighting vehicles there.

What is lost comes back by convoy (`convoys.py`). A convoy is a `BattleGroup` too, with
`convoy` set until it arrives: one on its way to a base has no front, and becomes a part
of the base's reserve; one from there to the line has its front, and joins a battle
group or becomes one. Neither is a battle group of a front before that (`at_front`).

When a base falls, its groups leave for their side's nearest base (`Army.leave`), and
the groups that took it move in and get a front (`Army.settle_in`). A convoy to a base
turns when one ahead of it falls; one not in the mission yet is lost with its source.
At every step the vehicles that a base's groups have are part of its armor.

The army is saved with the game. A group therefore names its front by the two bases,
as front lines come and go with captures. So does the state of a front (`FrontState`),
which the staff keeps (`staff.py`).
"""

from __future__ import annotations

import logging
import random
from collections import Counter, deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from itertools import pairwise
from statistics import median
from typing import Any, Optional, TYPE_CHECKING, Union
from uuid import UUID

from game.data.units import UnitClass
from game.theater.player import Player
from game.warcommander.tactics import odds_of, Tactic, WEIGHTS, weight
from game.warcommander.ways import clear_of_bases, distance_to

if TYPE_CHECKING:
    from dcs.mapping import Point

    from game import Game
    from game.ato.package import Package
    from game.dcs.groundunittype import GroundUnitType
    from game.factions.faction import Faction
    from game.theater import ControlPoint, FrontLine
    from game.warcommander.convoys import Production, SupplyConvoy
    from game.warcommander.steering import Watch

log = logging.getLogger("game.warcommander")

#: The fighting vehicles of a battle group at the start.
GROUP_SIZE = 10
#: The fighting vehicles that a base with a front has in reserve when it is full, as it
#: is at the start.
STOCK = 30
#: A battle group with fewer fighting vehicles joins another one of its front.
SMALLEST_GROUP = 3
#: The artillery, and as many air-defence vehicles, of a support group at the start.
SUPPORT_OF_EACH_KIND = 3
#: A side without a main body gathers this far behind the line.
GATHERS_BEHIND = 5000
#: From this distance a group is at the base that its side took.
AT_THE_BASE = 15000

#: Groups with these tactics are away from the main body.
AWAY = frozenset({Tactic.SPEARHEAD, Tactic.WITHDRAW})

FIGHTING = frozenset(WEIGHTS)
ARTILLERY = frozenset({UnitClass.ARTILLERY})
AIR_DEFENCE = frozenset({UnitClass.SHORAD, UnitClass.AAA})


class Duty(Enum):
    """What a group is doing about its tactic. While it stays the same, the group keeps
    its order as long as that order's own rules allow."""

    #: Stands where it is.
    HOLD = auto()
    #: Goes to its place in the step of its side.
    STEP = auto()
    #: Drives along the front's route to the enemy base.
    DRIVE = auto()
    #: Goes for the enemy group in `target`.
    ATTACK = auto()
    #: Clears the enemy base, or drives into it.
    CLEAR = auto()
    #: Is on its way to its front.
    WAY = auto()


@dataclass(frozen=True)
class Move:
    #: Map metres, north and east; the last one is where the group ends.
    points: tuple[tuple[float, float], ...]
    road: bool
    #: An enemy DCS group.
    attack: Optional[str] = None


@dataclass(frozen=True)
class Fire:
    x: float
    y: float
    rounds: int
    #: Counts the orders to fire that follow each other, so that one more at the same
    #: place is another order.
    salvo: int = 1


@dataclass(frozen=True)
class Orbit:
    x: float
    y: float
    fac: Optional[Mapping[str, Any]]


GroupOrder = Union[Move, Fire, Orbit]


@dataclass
class ArmyUnit:
    #: Its name in the mission, as "Fulda A-3"; never used twice in a campaign.
    name: str
    unit_type: GroundUnitType
    #: The DCS group it is in.
    dcs_group: str
    #: Where it was last seen.
    place: Optional[Point] = None


# By identity: a group is one thing whatever becomes of its units.
@dataclass(eq=False)
class BattleGroup:
    #: As "Fulda A" or "Fulda Support"; a convoy's as "Blue Supply 7".
    name: str
    player: Player
    #: Its vehicles count in this base's armor.
    home: ControlPoint
    #: With `home`, its front; None without one, as for a convoy to a base.
    enemy: Optional[ControlPoint]
    support: bool
    #: The living ones.
    units: list[ArmyUnit]
    #: Whether it counts for its front.
    arrived: bool = True
    tactic: Tactic = Tactic.LINE
    #: With `ATTACK`, the enemy DCS group.
    target: Optional[str] = None
    #: While it has not arrived, the route to its front, or to its home for a convoy
    #: to a base.
    way: tuple[Point, ...] = ()
    duty: Duty = Duty.HOLD
    #: The order it should have; None while nothing was ordered.
    wanted: Optional[GroupOrder] = None
    #: Since when, and where it was then. For a group by road both start again every
    #: twenty minutes that it has moved on.
    wanted_since: Optional[datetime] = None
    wanted_from: Optional[Point] = None
    #: Whether that order is off road because its column was stuck.
    was_stuck: bool = False
    #: Whether it moves and fights, from look to look; None before the first one.
    watch: Optional[Watch] = None
    #: The enemy DCS group that it attacked in vain, until it gives up another one.
    gave_up: Optional[str] = None
    #: What the air sees of it while it is a convoy: until it arrives.
    convoy: Optional[SupplyConvoy] = None
    #: False for a convoy that is still to be put into the mission. Until then its
    #: units' places are where it is to start, and it does nothing.
    in_mission: bool = True

    @property
    def front(self) -> Optional[FrontLine]:
        if self.enemy is None:
            return None
        return self.home.front_lines.get(self.enemy)

    @property
    def goes_to_a_base(self) -> bool:
        """Whether it is a convoy that brings vehicles to a base, not to the line."""
        return self.convoy is not None and not self.convoy.is_to_the_line

    @property
    def activity(self) -> str:
        """What it does in a word, for the generals and the map."""
        return self.tactic.name if self.arrived else "on its way"

    @property
    def strength(self) -> float:
        return sum(weight(u.unit_type) for u in self.units)

    @property
    def fighting_units(self) -> int:
        return sum(weight(u.unit_type) > 0 for u in self.units)

    @property
    def place(self) -> Optional[Point]:
        """The median of its units' places; None when none was seen yet."""
        return middle_of([u.place for u in self.units if u.place is not None])


@dataclass
class FrontState:
    #: The line as told, in metres along the route from blue's base.
    line: float
    #: The line at each look of the last hour, one a minute, the oldest first.
    history: list[tuple[datetime, float]]
    #: Each side's step: the place it goes to, and since when.
    steps: dict[Player, tuple[float, datetime]]
    #: The line when CAS and drones were last planned.
    cas_at: float
    #: The line when the log last told of it.
    logged: float
    #: The CAS packages that could not be planned again at that move of the line yet.
    cas_left: list[Package] = field(default_factory=list)
    #: The tactic that the odds give each side.
    tactics: dict[Player, Tactic] = field(default_factory=dict)
    #: The names of the groups that each side picked for its `SPEARHEAD`.
    spearheads: dict[Player, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class DroneOrder:
    """The orbit that a drone should fly."""

    #: By the ids of blue's and of red's base.
    front: tuple[UUID, UUID]
    orbit: Orbit
    #: When it was last ordered there; None while it flies the mission file's orbit.
    since: Optional[datetime]


@dataclass
class Army:
    """The battle groups of both sides, and their fronts."""

    groups: list[BattleGroup] = field(default_factory=list)
    #: Whether the starting armies were made.
    raised: bool = False
    #: The battle groups that each side got at each of its fronts then; 0 for a side
    #: without an army.
    groups_at_start: dict[Player, int] = field(
        default_factory=lambda: {Player.BLUE: 0, Player.RED: 0}
    )
    #: How far each side's next vehicles are.
    production: dict[Player, Production] = field(default_factory=dict)
    #: The number of the newest convoy; both sides' are counted together.
    convoys_made: int = 0
    #: By the ids of blue's and of red's base.
    fronts: dict[tuple[UUID, UUID], FrontState] = field(default_factory=dict)
    #: By the drone's DCS group, in the mission below.
    drones: dict[str, DroneOrder] = field(default_factory=dict)
    #: The order that each DCS group has for certain, in the mission below. One whose
    #: order is on its way, or was not answered, is not in it.
    confirmed: dict[str, GroupOrder] = field(default_factory=dict)
    #: The mission (boot, session) last given orders.
    confirmed_in: Optional[tuple[str, int]] = None

    def __getstate__(self) -> dict[str, Any]:
        # A mission that runs on after the save gets orders that the save lacks, so
        # after a load every group is given its order again.
        return self.__dict__ | {"confirmed": {}}

    def raise_armies(self, game: Game) -> None:
        """Makes the starting armies of both sides. What a base has goes into its
        groups first, then into its stock; what these lack is added to its armor."""
        self.raised = True
        settings = game.settings
        for player, count in (
            (Player.BLUE, settings.battle_groups_blue),
            (Player.RED, settings.battle_groups_red),
        ):
            faction = game.coalition_for(player).faction
            if not _types_of(faction, FIGHTING):
                log.warning(
                    f"Army: {faction.name} has no fighting vehicles, so "
                    f"{player.name.lower()} has no army"
                )
                continue
            self.groups_at_start[player] = count
            for base in game.theater.control_points_for(player):
                if base.has_frontline:
                    self._raise_at(base, player, faction, count)

    def _raise_at(
        self, base: ControlPoint, player: Player, faction: Faction, count: int
    ) -> None:
        fronts = list(base.front_lines)
        pool = _Pool(base, faction)
        battle_groups = [
            BattleGroup(
                f"{base.name} {letters(i)}", player, base, enemy, False, units=[]
            )
            for i, enemy in enumerate(e for e in fronts for _ in range(count))
        ]
        _deal(pool.fighting(GROUP_SIZE * len(battle_groups)), battle_groups)
        support_groups = [
            BattleGroup(
                f"{base.name} Support" + (f" {i}" if i > 1 else ""),
                player,
                base,
                enemy,
                True,
                units=[],
            )
            for i, enemy in enumerate(fronts, start=1)
        ]
        _deal(pool.support(SUPPORT_OF_EACH_KIND * len(fronts)), support_groups)
        # In no group, so they are its reserve.
        pool.fighting(STOCK)
        self.groups += battle_groups
        self.groups += [g for g in support_groups if g.units]

    def at_front(self, front: FrontLine, player: Player) -> list[BattleGroup]:
        """The side's battle groups of the front, without its support and convoys."""
        return [
            g
            for g in self._of_front(front, player)
            if not g.support and g.convoy is None
        ]

    def fighting_units_of(self, front: FrontLine, player: Player) -> int:
        """The side's fighting vehicles of the front, those on their way there
        included."""
        return sum(g.fighting_units for g in self._of_front(front, player))

    def support_at(self, front: FrontLine, player: Player) -> Optional[BattleGroup]:
        """The side's support group of the front; one that is there before one on its
        way."""
        groups = [g for g in self._of_front(front, player) if g.support]
        there = [g for g in groups if g.arrived]
        return next(iter(there or groups), None)

    def _of_front(self, front: FrontLine, player: Player) -> list[BattleGroup]:
        return [g for g in self.groups if g.player is player and g.front == front]

    def count_at(self, cp: ControlPoint) -> dict[GroundUnitType, int]:
        """The vehicles of all groups with that home, by type."""
        return dict(Counter(u.unit_type for g in self._with_home(cp) for u in g.units))

    def fighting_units_at(self, cp: ControlPoint) -> int:
        """The fighting vehicles of the groups with that home, without the convoys that
        bring it some."""
        return sum(
            g.fighting_units for g in self._with_home(cp) if not g.goes_to_a_base
        )

    def _with_home(self, cp: ControlPoint) -> list[BattleGroup]:
        return [g for g in self.groups if g.home is cp]

    def forget(self, names: Collection[str]) -> None:
        """Takes the dead units out, and the groups that have none left."""
        dead = set(names)
        for group in self.groups:
            group.units = [u for u in group.units if u.name not in dead]
        self.groups = [g for g in self.groups if g.units]

    def join_small(self) -> None:
        """Puts the units of each battle group that got too small into the nearest
        other one of its front, if there is one. One on its way joins only another on
        its way. Support groups that came to the same front become one. The units stay
        in their DCS groups. A convoy is none of these, however small."""
        for group in list(self.groups):
            front = group.front
            if front is None or group.convoy is not None:
                continue
            if group.support:
                first = self.support_at(front, group.player)
                others = [first] if first and first.arrived and group.arrived else []
            elif group.fighting_units < SMALLEST_GROUP:
                others = self.at_front(front, group.player)
            else:
                continue
            others = [
                g for g in others if g is not group and g.arrived == group.arrived
            ]
            if not others:
                continue
            nearest = min(others, key=lambda other: _distance(group, other))
            nearest.units += group.units
            self.groups.remove(group)
            log.info(f"Army: {group.name} joined {nearest.name}")

    def leave(self, game: Game, cp: ControlPoint) -> None:
        """The base falls, and still belongs to its old side: its groups drive to the
        nearest connected base of theirs. Without one they fight on where they are,
        lost to the army. The base's reserve is lost, too, with the convoys that have
        not left it. Convoys that have the base ahead of them turn, wherever they drive
        to."""
        for group in list(self.groups):
            convoy = group.convoy
            if convoy is None or group.player is not cp.captured:
                continue
            if convoy.source is cp and not group.in_mission:
                self._lose(game, group, cp)
            elif group.goes_to_a_base:
                self._turn(game, group, cp)
        # On some maps a base has a road to itself.
        bases = [
            b for b in cp.connected_points if b is not cp and b.captured is cp.captured
        ]
        goal = min(bases, key=lambda b: length_of(cp.convoy_route_to(b)), default=None)
        for group in self._with_home(cp):
            if goal is None:
                self._lose(game, group, cp)
                continue
            group.enemy = None
            group.way = _continued(group, cp.convoy_route_to(goal))
            group.arrived = False
            begin_anew(group)
            _move_home(game, group, goal)
            log.info(f"Army: {group.name} goes to {goal.name}")
        cp.base.armor.clear()

    def _turn(self, game: Game, group: BattleGroup, fallen: ControlPoint) -> None:
        """Sends a convoy to a base another way if it has the falling one ahead."""
        convoy = group.convoy
        assert convoy is not None
        if not convoy.has_ahead(fallen):
            return
        stops = convoy.stops_without(fallen)
        if stops is None:
            self._lose(game, group, fallen)
            return
        convoy.stops = stops
        group.way = convoy.way
        begin_anew(group)
        if stops[-1] is not group.home:
            _move_home(game, group, stops[-1])
        log.info(f"Army: {group.name} turns and goes to {group.home.name}")

    def _lose(self, game: Game, group: BattleGroup, cp: ControlPoint) -> None:
        """The group is cut off as the base falls: neither the army nor its home has it
        any more."""
        self.groups.remove(group)
        if group.convoy is not None:
            group.convoy.is_cut_off = True
        group.home.base.commit_losses(Counter(u.unit_type for u in group.units))
        for unit in group.units:
            game.live.name_map.front_line_units.pop(unit.name, None)
        if not group.in_mission:
            # Its spawn may be under way.
            game.live.deleted_units.update(u.name for u in group.units)
        log.info(f"Army: {group.name} is cut off at {cp.name}")

    def settle_in(
        self, game: Game, captured: Sequence[ControlPoint]
    ) -> set[ControlPoint]:
        """After the bases changed hands: the groups that fought for them move in, every
        group without a front gets one, but for the convoys to a base, and the lines of
        the new fronts start from where the groups are. The bases whose numbers
        changed."""
        changed = set(captured)
        # A front that was there before between the same bases is another one now.
        ids = {cp.id for cp in captured}
        self.fronts = {
            bases: state
            for bases, state in self.fronts.items()
            if ids.isdisjoint(bases)
        }
        waiting = [g for g in self.groups if g.front is None and not g.goes_to_a_base]
        for cp in captured:
            takers = [g.name for g in waiting if g.enemy is cp and _is_at(g, cp)]
            log.info(
                f"Army: {cp.name} taken"
                + (f" by {', '.join(takers)}" if takers else "")
            )
        # Those who fled come first, as the odds of the others depend on them, and the
        # support last, as it goes with a battle group of its old front. Convoys come
        # after the battle groups, so that no support goes with them.
        waiting.sort(
            key=lambda g: (g.support, g.convoy is not None, g.enemy is not None)
        )
        led_to: dict[_Front, _Front] = {}
        for group in waiting:
            before = (group.home, group.enemy)
            changed.add(group.home)
            leader = led_to.get(before) if group.support else None
            self._find_a_front(game, group, leader)
            if not group.support:
                led_to.setdefault(before, (group.home, group.enemy))
            changed.add(group.home)
        for cp in captured:
            for front in cp.front_lines.values():
                front.live_progress = line_between_armies(front)
                front.update_position()
        return changed

    def _find_a_front(
        self, game: Game, group: BattleGroup, leader: Optional[_Front]
    ) -> None:
        """Gives the group the front of its leader, else the one with the worst odds at
        the nearest own base that has any, and the way there. That base becomes its
        home. A group whose enemy base was taken starts from that one."""
        taken = group.enemy
        group.arrived = False
        if taken is not None:
            if _is_at(group, taken):
                group.way = ()
                # A convoy arrives when it joins the others there.
                group.arrived = group.convoy is None
            else:
                leg = group.home.convoy_route_to(taken)
                group.way = _continued(group, leg)
            _move_home(game, group, taken)
            group.enemy = None
        path = _path_to_a_front(group.home)
        for a, b in pairwise(path):
            group.way = _continued(group, a.convoy_route_to(b))
            group.arrived = False
        if len(path) > 1:
            _move_home(game, group, path[-1])
        enemies = list(group.home.front_lines)
        if leader is not None and leader[1] in enemies:
            group.enemy = leader[1]
        elif enemies:
            group.enemy = min(
                enemies, key=lambda e: self.need_at(group.home, e, group.player)
            )
        begin_anew(group)
        if not group.arrived and (taken is not None or len(path) > 1):
            log.info(f"Army: {group.name} goes to {group.home.name}")

    def need_at(
        self, home: ControlPoint, enemy: ControlPoint, player: Player
    ) -> tuple[float, float, float]:
        """The lowest for the front with the worst odds for the side, those on their way
        there included; of two the same, for the one with more enemies."""
        front = home.front_line_with(enemy)
        ours, theirs = (
            sum(g.strength for g in self._of_front(front, side))
            for side in (player, player.opponent)
        )
        return odds_of(ours, theirs), -theirs, ours

    def written(self) -> None:
        """A mission was written from the army: each group is one DCS group in it, also
        a convoy that was not in the last mission yet."""
        for group in self.groups:
            group.in_mission = True
            for unit in group.units:
                unit.dcs_group = group.name


def main_body(front: FrontLine, player: Player) -> Optional[float]:
    """Where the side's main body is on the front's route: the median of its battle
    groups there, without those that spearhead or withdraw unless there are no others.
    None when it has none."""
    steady = steady_body(front, player)
    if steady is not None:
        return steady
    everybody = [progress for _, progress in _places(front, player)]
    return median(everybody) if everybody else None


def steady_body(front: FrontLine, player: Player) -> Optional[float]:
    """The main body of the groups that neither spearhead nor withdraw; None when all
    of them do. With a clear advantage the front goes on without those that attack, when
    there are others."""
    steady = [(t, p) for t, p in _places(front, player) if t not in AWAY]
    if _has_clear_advantage(front, player):
        steady = [s for s in steady if s[0] is not Tactic.ATTACK] or steady
    return median(progress for _, progress in steady) if steady else None


def _has_clear_advantage(front: FrontLine, player: Player) -> bool:
    fronts = front.coalition.game.war.army.fronts
    state = fronts.get((front.blue_cp.id, front.red_cp.id))
    return state is not None and state.tactics.get(player) is Tactic.SPEARHEAD


def _places(front: FrontLine, player: Player) -> list[tuple[Tactic, float]]:
    """The tactic and the progress of the side's battle groups there."""
    return [
        (group.tactic, front.progress_of(place))
        for group in front.coalition.game.war.army.at_front(front, player)
        if group.arrived and (place := group.place) is not None
    ]


def gathering_place(front: FrontLine, player: Player) -> float:
    """Where vehicles go that find no main body of their side at the front: behind the
    line, on the front's route."""
    behind = -GATHERS_BEHIND if player.is_blue else GATHERS_BEHIND
    return clear_of_bases(front, front.blue_route_progress + behind)


def line_between_armies(front: FrontLine) -> Optional[float]:
    """The middle between both main bodies, or where the only one is; None without
    any."""
    bodies = [
        body
        for player in (Player.BLUE, Player.RED)
        if (body := main_body(front, player)) is not None
    ]
    if not bodies:
        return None
    return clear_of_bases(front, sum(bodies) / len(bodies))


def middle_of(places: Sequence[Point]) -> Optional[Point]:
    """The median of the places; None without any."""
    if not places:
        return None
    return places[0].new_in_same_map(
        median(p.x for p in places), median(p.y for p in places)
    )


#: A front as a group names it: its own base and the enemy's.
_Front = tuple["ControlPoint", Optional["ControlPoint"]]


def begin_anew(group: BattleGroup) -> None:
    """At another front nothing of what the group did holds. Its duty is one that the
    staff does not give it next, as it keeps an order only while the duty stays."""
    group.tactic, group.target = Tactic.LINE, None
    group.duty = Duty.WAY if group.arrived else Duty.HOLD
    group.gave_up = None


def _move_home(game: Game, group: BattleGroup, to: ControlPoint) -> None:
    """The group belongs to that base from now on, and its vehicles count there."""
    vehicles = Counter(u.unit_type for u in group.units)
    group.home.base.commit_losses(vehicles)
    to.base.commission_units(vehicles)
    group.home = to
    if group.convoy is not None and group.convoy.is_to_the_line:
        group.convoy.stops = (to,)
    game.live.name_map.set_home((u.name for u in group.units), to)


def _path_to_a_front(base: ControlPoint) -> list[ControlPoint]:
    """The own bases by road from this one to the nearest with a front, both included;
    empty when there is none."""
    paths = deque([[base]])
    seen = {base}
    while paths:
        path = paths.popleft()
        if path[-1].has_frontline:
            return path
        for cp in path[-1].connected_points:
            if cp not in seen and cp.captured is base.captured:
                seen.add(cp)
                paths.append([*path, cp])
    return []


def _continued(group: BattleGroup, leg: Sequence[Point]) -> tuple[Point, ...]:
    """The group's way with the road to the next base after it. When that is the road
    it came by, the group turns round where it is; when it has not come to that road
    yet, its way ends where that begins."""
    way, place = group.way, group.place
    if tuple(way[-len(leg) :]) == tuple(reversed(leg)):
        before = way[: len(way) - len(leg) + 1]
        if (
            len(before) > 1
            and place is not None
            and distance_to(before, place) < distance_to(leg, place)
        ):
            return before
        return tuple(leg)
    if way and way[-1] == leg[0]:
        leg = leg[1:]
    return (*way, *leg)


def length_of(route: Sequence[Point]) -> float:
    return sum(a.distance_to_point(b) for a, b in pairwise(route))


def _is_at(group: BattleGroup, base: ControlPoint) -> bool:
    place = group.place
    return place is not None and place.distance_to_point(base.position) <= AT_THE_BASE


def make_vehicles(base: ControlPoint, count: int) -> list[GroundUnitType]:
    """That many new fighting vehicles, shared among the classes as in the doctrine's
    purchases; they are in the base's armor."""
    pool = _Pool(base, base.coalition.faction)
    pool.left.clear()
    return pool.fighting(count)


class _Pool:
    """What the groups of a base are made of: its armor, then new vehicles."""

    def __init__(self, base: ControlPoint, faction: Faction) -> None:
        self.base = base
        self.faction = faction
        self.ratios = faction.doctrine.ground_unit_procurement_ratios
        #: The base's armor that is in no group yet.
        self.left = Counter(base.base.armor)

    def fighting(self, count: int) -> list[GroundUnitType]:
        """That many fighting vehicles, their cost shared among the classes as in the
        doctrine's purchases."""
        cost: Counter[UnitClass] = Counter()
        taken = []
        for _ in range(count):
            types = self._types(FIGHTING)
            classes = {t.unit_class for t in types}
            wanted = [
                c for c in UnitClass if c in classes and self.ratios.for_unit_class(c)
            ]
            if wanted:
                neediest = min(
                    wanted, key=lambda c: cost[c] / self.ratios.for_unit_class(c)
                )
                types = [t for t in types if t.unit_class is neediest]
            unit_type = self._take(types)
            cost[unit_type.unit_class] += unit_type.price
            taken.append(unit_type)
        return taken

    def support(self, of_each_kind: int) -> list[GroundUnitType]:
        """That many of artillery and of air defence; one kind makes up for the other
        when there is none of it."""
        taken = []
        for kind, other in ((ARTILLERY, AIR_DEFENCE), (AIR_DEFENCE, ARTILLERY)):
            for _ in range(of_each_kind):
                types = self._types(kind) or self._types(other)
                if types:
                    taken.append(self._take(types))
        return taken

    def _types(self, classes: Collection[UnitClass]) -> list[GroundUnitType]:
        """What the base has left of the classes, else what the faction buys."""
        left = [t for t, n in self.left.items() if n > 0 and t.unit_class in classes]
        return left or _types_of(self.faction, classes)

    def _take(self, types: list[GroundUnitType]) -> GroundUnitType:
        unit_type = random.choice(types)
        if self.left[unit_type] > 0:
            self.left[unit_type] -= 1
        else:
            self.base.base.commission_units({unit_type: 1})
        return unit_type


def _types_of(faction: Faction, classes: Collection[UnitClass]) -> list[GroundUnitType]:
    """The types of the classes among those the faction buys for its bases."""
    types = faction.frontline_units | faction.artillery_units
    return [t for t in types if t.unit_class in classes]


def _deal(types: list[GroundUnitType], groups: list[BattleGroup]) -> None:
    """Gives each group its share of every type, one vehicle at a time."""
    types = sorted(types, key=lambda t: (t.unit_class.value, t.variant_id))
    for i, unit_type in enumerate(types):
        group = groups[i % len(groups)]
        name = f"{group.name}-{len(group.units) + 1}"
        group.units.append(ArmyUnit(name, unit_type, dcs_group=group.name))


def letters(index: int) -> str:
    """A to Z, then AA, AB and so on."""
    rest, last = divmod(index, 26)
    return (letters(rest - 1) if rest else "") + chr(ord("A") + last)


def _distance(a: BattleGroup, b: BattleGroup) -> float:
    """Between two groups; a group not seen yet is farther than any other."""
    if (here := a.place) is None or (there := b.place) is None:
        return float("inf")
    return here.distance_to_point(there)
