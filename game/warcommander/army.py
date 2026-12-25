"""The battle groups of both sides in a dynamic campaign.

At its first turn after the start each side gets at each of its fronts the battle
groups of its setting (`battle_groups_blue`, `battle_groups_red`) and one support group
(`Army.raise_armies`). Their vehicles count in the armor of the group's `home`; what
the base has beyond them is its reserve.

The army is saved with the game. A group therefore names its front by the two bases,
as front lines come and go with captures. So does the state of a front (`FrontState`),
which the staff keeps (`staff.py`).
"""

from __future__ import annotations

import logging
import random
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from statistics import median
from typing import Any, Optional, TYPE_CHECKING, Union
from uuid import UUID

from game.data.units import UnitClass
from game.theater.player import Player
from game.warcommander.tactics import Tactic, WEIGHTS, weight

if TYPE_CHECKING:
    from dcs.mapping import Point

    from game import Game
    from game.dcs.groundunittype import GroundUnitType
    from game.factions.faction import Faction
    from game.theater import ControlPoint, FrontLine

log = logging.getLogger("game.warcommander")

#: The fighting vehicles of a battle group at the start.
GROUP_SIZE = 10
#: A battle group with fewer fighting vehicles joins another one of its front.
SMALLEST_GROUP = 3
#: The artillery, and as many air-defence vehicles, of a support group at the start.
SUPPORT_OF_EACH_KIND = 3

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
    #: As "Fulda A" or "Fulda Support".
    name: str
    player: Player
    #: Its vehicles count in this base's armor.
    home: ControlPoint
    #: With `home`, its front; None without one.
    enemy: Optional[ControlPoint]
    support: bool
    #: The living ones.
    units: list[ArmyUnit]
    #: Whether it counts for its front.
    arrived: bool = True
    tactic: Tactic = Tactic.LINE
    #: With `ATTACK`, the enemy DCS group.
    target: Optional[str] = None
    #: While it has not arrived, the route to its front.
    way: tuple[Point, ...] = ()
    duty: Duty = Duty.HOLD
    #: The order it should have; None while nothing was ordered.
    wanted: Optional[GroupOrder] = None
    #: Since when, and where it was then. For a group by road both start again every
    #: ten minutes that it has moved on.
    wanted_since: Optional[datetime] = None
    wanted_from: Optional[Point] = None
    #: Whether that order is off road because its column was stuck.
    was_stuck: bool = False

    @property
    def front(self) -> Optional[FrontLine]:
        if self.enemy is None:
            return None
        return self.home.front_lines.get(self.enemy)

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
    #: The tactic that the odds give each side.
    tactics: dict[Player, Tactic] = field(default_factory=dict)
    #: The names of the groups that each side picked for its `SPEARHEAD`.
    spearheads: dict[Player, list[str]] = field(default_factory=dict)


@dataclass
class Army:
    """The battle groups of both sides, and their fronts."""

    groups: list[BattleGroup] = field(default_factory=list)
    #: Whether the starting armies were made.
    raised: bool = False
    #: By the ids of blue's and of red's base.
    fronts: dict[tuple[UUID, UUID], FrontState] = field(default_factory=dict)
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
        groups first; what they lack is added to its armor."""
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
                f"{base.name} {_letters(i)}", player, base, enemy, False, units=[]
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
        self.groups += battle_groups
        self.groups += [g for g in support_groups if g.units]

    def at_front(self, front: FrontLine, player: Player) -> list[BattleGroup]:
        """The side's battle groups of the front, without its support."""
        return [g for g in self._of_front(front, player) if not g.support]

    def support_at(self, front: FrontLine, player: Player) -> Optional[BattleGroup]:
        return next((g for g in self._of_front(front, player) if g.support), None)

    def _of_front(self, front: FrontLine, player: Player) -> list[BattleGroup]:
        return [g for g in self.groups if g.player is player and g.front == front]

    def count_at(self, cp: ControlPoint) -> dict[GroundUnitType, int]:
        """The vehicles of all groups with that home, by type."""
        return dict(Counter(u.unit_type for g in self._with_home(cp) for u in g.units))

    def fighting_units_at(self, cp: ControlPoint) -> int:
        return sum(g.fighting_units for g in self._with_home(cp))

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
        its way. The units stay in their DCS groups."""
        for group in list(self.groups):
            front = group.front
            if group.support or front is None or group.fighting_units >= SMALLEST_GROUP:
                continue
            others = [
                g
                for g in self.at_front(front, group.player)
                if g is not group and g.arrived == group.arrived
            ]
            if not others:
                continue
            nearest = min(others, key=lambda other: _distance(group, other))
            nearest.units += group.units
            self.groups.remove(group)
            log.info(f"Army: {group.name} joined {nearest.name}")

    def written(self) -> None:
        """A mission was written from the army: each group is one DCS group in it."""
        for group in self.groups:
            for unit in group.units:
                unit.dcs_group = group.name


def middle_of(places: Sequence[Point]) -> Optional[Point]:
    """The median of the places; None without any."""
    if not places:
        return None
    return places[0].new_in_same_map(
        median(p.x for p in places), median(p.y for p in places)
    )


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


def _letters(index: int) -> str:
    """A to Z, then AA, AB and so on."""
    rest, last = divmod(index, 26)
    return (_letters(rest - 1) if rest else "") + chr(ord("A") + last)


def _distance(a: BattleGroup, b: BattleGroup) -> float:
    """Between two groups; a group not seen yet is farther than any other."""
    if (here := a.place) is None or (there := b.place) is None:
        return float("inf")
    return here.distance_to_point(there)
