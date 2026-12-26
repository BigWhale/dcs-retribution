"""The staff's rules for a front, without any state: what a vehicle is worth, which
tactic the odds give, who spearheads, who attacks which enemy group, and who clears the
enemy base."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional, TYPE_CHECKING

from game.data.units import UnitClass

if TYPE_CHECKING:
    from dcs.mapping import Point

    from game.dcs.groundunittype import GroundUnitType
    from game.warcommander.army import BattleGroup

#: What a vehicle of each fighting class counts in a side's strength.
WEIGHTS: dict[UnitClass, float] = {
    UnitClass.TANK: 1.0,
    UnitClass.IFV: 0.7,
    UnitClass.ATGM: 0.7,
    UnitClass.APC: 0.4,
    UnitClass.RECON: 0.3,
}

#: The odds that begin a tactic, and those below which it ends.
ADVANCE_FROM, ADVANCE_ENDS = 1.5, 1.2
SPEARHEAD_FROM, SPEARHEAD_ENDS = 3.0, 2.0
#: One group attacks alone when it is this many times as strong as the enemy group.
ALONE_FROM = 1.5

#: An enemy group this near to one of ours is attacked,
ATTACK_WITHIN = 5000
#: and left again when it is this far.
LEAVE_BEYOND = 7500
#: An enemy group this far on our side of the line is behind it,
BEHIND_THE_LINE = 2000
#: and is attacked by groups this near. So far away a second group helps, too.
HELP_WITHIN = 15000

#: From this distance to the enemy base a group clears it, and those near help it,
CLEAR_WITHIN = 5000
#: until it is this far again.
CLEAR_UNTIL = 7500
#: Who holds a base has a ground unit this near to it.
HOLDS_A_BASE = 3000


class Tactic(Enum):
    #: Holds a line where it stands.
    LINE = auto()
    #: Moves up in steps with its neighbours.
    ADVANCE = auto()
    #: Drives for the enemy base.
    SPEARHEAD = auto()
    #: Goes for one enemy group.
    ATTACK = auto()
    #: Falls back to a named place.
    WITHDRAW = auto()


@dataclass(frozen=True)
class EnemyGroup:
    """A ground group of the other side in the mission."""

    name: str
    place: Point
    units: tuple[Point, ...]
    #: Its units without the soldiers.
    vehicles: tuple[Point, ...]
    #: 0 for one that is only infantry, artillery, air defence and the like.
    strength: float
    #: That of all its units.
    life: float = 0.0


def is_soldier(unit_type: GroundUnitType) -> bool:
    return unit_type.unit_class in (UnitClass.INFANTRY, UnitClass.MANPAD)


def weight(unit_type: GroundUnitType) -> float:
    """What a vehicle of that type counts; 0 for one that does not fight."""
    return WEIGHTS.get(unit_type.unit_class, 0.0)


def odds_of(ours: float, theirs: float) -> float:
    """Our strength against theirs: 0 without any of ours, infinite when only they
    have none."""
    if ours <= 0:
        return 0.0
    return ours / theirs if theirs > 0 else math.inf


def tactic_for(current: Tactic, odds: float) -> Tactic:
    """The tactic of a front's side after `current`. One that ends gives `LINE`; the
    next look picks anew."""
    if current is Tactic.SPEARHEAD:
        return current if odds >= SPEARHEAD_ENDS else Tactic.LINE
    if odds >= SPEARHEAD_FROM:
        return Tactic.SPEARHEAD
    if current is Tactic.ADVANCE:
        return current if odds >= ADVANCE_ENDS else Tactic.LINE
    return Tactic.ADVANCE if odds >= ADVANCE_FROM else Tactic.LINE


def spearheads_of(groups: Sequence[BattleGroup]) -> list[BattleGroup]:
    """A third of the groups, at least one, the strongest first."""
    count = max(1, len(groups) // 3)
    return sorted(groups, key=lambda g: (-g.strength, g.name))[:count]


def assign_attacks(
    groups: Sequence[BattleGroup],
    enemies: Sequence[EnemyGroup],
    spearheads: Collection[str],
    behind_the_line: Callable[[EnemyGroup], float],
) -> list[tuple[BattleGroup, EnemyGroup]]:
    """Which of the groups attacks which enemy group, each at most one. Who attacks
    already goes on first; then come the enemies behind the line, then the nearest.
    `behind_the_line` tells how far on our side of the line an enemy is; no spearhead
    is called back for one there."""
    free = list(groups)
    assigned: list[tuple[BattleGroup, EnemyGroup]] = []

    def assign(sent: list[BattleGroup], enemy: EnemyGroup) -> None:
        for group in sent:
            free.remove(group)
            assigned.append((group, enemy))

    fighting = [e for e in enemies if e.strength > 0]
    attacked = {g.target for g in groups}
    for enemy in fighting:
        if enemy.name in attacked:
            limit = HELP_WITHIN if behind_the_line(enemy) > 0 else LEAVE_BEYOND
            assign(_still_attacking(enemy, free, spearheads, limit), enemy)

    behind, near = [], []
    for enemy in fighting:
        # One that was just given up is looked at again at the next look.
        nearest = _nearest(enemy, free)
        if enemy.name in attacked or not nearest:
            continue
        entry = (nearest[0][0], enemy.name, enemy)
        if behind_the_line(enemy) > BEHIND_THE_LINE:
            behind.append(entry)
        elif nearest[0][0] <= ATTACK_WITHIN:
            near.append(entry)
    for _, _, enemy in sorted(behind, key=lambda e: e[:2]):
        steady = [g for g in free if g.name not in spearheads]
        assign(_attackers(enemy, steady, HELP_WITHIN), enemy)
    for _, _, enemy in sorted(near, key=lambda e: e[:2]):
        assign(_attackers(enemy, free, ATTACK_WITHIN), enemy)
    return assigned


def _attackers(
    enemy: EnemyGroup, free: Sequence[BattleGroup], within: float
) -> list[BattleGroup]:
    """The nearest group within that distance that can do it alone, else the two
    nearest, one of them within it, if they are strong enough together."""
    nearest = _nearest(enemy, free)
    if not nearest or nearest[0][0] > within:
        return []
    for distance, group in nearest:
        if distance <= within and group.strength >= ALONE_FROM * enemy.strength:
            return [group]
    return _if_strong_enough([group for _, group in nearest[:2]], enemy)


def _still_attacking(
    enemy: EnemyGroup,
    free: Sequence[BattleGroup],
    spearheads: Collection[str],
    limit: float,
) -> list[BattleGroup]:
    """Those that attack it, with one more where one alone is not strong enough. One
    of them must be within the limit; the other may be as far as it was picked at."""
    nearest = _nearest(enemy, free)
    attacking = [(d, g) for d, g in nearest if g.target == enemy.name]
    if not attacking or attacking[0][0] > limit:
        return []
    sent = [g for _, g in attacking]
    if len(sent) == 1 and sent[0].strength < ALONE_FROM * enemy.strength:
        sent += [g for _, g in nearest if g not in sent and g.name not in spearheads][
            :1
        ]
    return _if_strong_enough(sent, enemy)


def _if_strong_enough(
    groups: list[BattleGroup], enemy: EnemyGroup
) -> list[BattleGroup]:
    return groups if sum(g.strength for g in groups) >= enemy.strength else []


def _nearest(
    enemy: EnemyGroup, groups: Sequence[BattleGroup]
) -> list[tuple[float, BattleGroup]]:
    """The fighting groups near enough to go for the enemy, by their distance."""
    distances = [
        (place.distance_to_point(enemy.place), g)
        for g in groups
        if g.strength > 0 and g.gave_up != enemy.name and (place := g.place) is not None
    ]
    return sorted(
        (entry for entry in distances if entry[0] <= HELP_WITHIN),
        key=lambda entry: (entry[0], entry[1].name),
    )


def who_clears(
    groups: Sequence[BattleGroup], clearing: Collection[BattleGroup], base: Point
) -> list[BattleGroup]:
    """The groups to clear the enemy base: all in its surroundings once one is near.
    `clearing` are those that do so already."""
    distances = [
        (place.distance_to_point(base), g)
        for g in groups
        if (place := g.place) is not None
    ]
    if not any(
        distance <= (CLEAR_UNTIL if g in clearing else CLEAR_WITHIN)
        for distance, g in distances
    ):
        return []
    return [g for distance, g in distances if distance <= HELP_WITHIN]


def next_to_clear(
    place: Point, current: Optional[str], enemies: Sequence[EnemyGroup], base: Point
) -> Optional[tuple[str, Point]]:
    """The enemy group to go for of those that hold the base, `current` as long as it
    does, else the one with the nearest unit; and that unit's place. None when nobody
    holds it."""
    holding = {
        enemy.name: min(units, key=place.distance_to_point)
        for enemy in enemies
        if (
            units := [
                u for u in enemy.units if u.distance_to_point(base) <= HOLDS_A_BASE
            ]
        )
    }
    if not holding:
        return None
    if current in holding:
        return current, holding[current]
    return min(
        holding.items(), key=lambda entry: (place.distance_to_point(entry[1]), entry[0])
    )
