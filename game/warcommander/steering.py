"""Keeps the war on the ground moving: who stands idle, and who was left behind.

Both sides know where every ground unit is, so nobody has to see an enemy to be sent to
it. What the staff cannot know is why a group does nothing: DCS's vehicles may not see
each other over a rise, or find no way. So it does not ask why. `watch` notes at each
look whether a group moves and whether it or its target is hurt; `steer` gives one that
stands idle another place to go, `gives_up` ends an attack that comes to nothing, and
`is_left_behind` finds those with no future behind the enemy's line.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING

from game.warcommander.army import BattleGroup, Duty, Move
from game.warcommander.tactics import EnemyGroup, HOLDS_A_BASE, Tactic

if TYPE_CHECKING:
    from dcs.mapping import Point

log = logging.getLogger("game.warcommander")

#: A group stands when it moved less than this
STANDS_WITHIN = 200
#: in that time, without a fight. Then it is steered; standing on, it gives up.
IDLE_AFTER = timedelta(minutes=10)
#: An attack this near to its target
NEAR = 2000
#: for that long in which nobody was hurt is given up, too.
GIVES_UP_AFTER = timedelta(minutes=20)
#: Who is steered goes this far beyond where it was sent.
BEYOND = 500

#: A group this far behind the line of an enemy with a clear advantage
LEFT_BEHIND = 5000
#: for that long, without a fight, is lost.
LOST_AFTER = timedelta(minutes=20)

#: Between two looks with a longer gap nobody knows what happened.
LOOKS_WITHIN = timedelta(minutes=5)

#: What a group in these duties does, it does on its way to somewhere.
GOING = frozenset({Duty.ATTACK, Duty.CLEAR, Duty.STEP, Duty.DRIVE, Duty.WAY})


@dataclass
class Watch:
    """What the staff remembers of a group from look to look."""

    seen_at: datetime
    #: The life of all its vehicles, and that of its target.
    life: float
    target: Optional[str]
    target_life: float
    #: When it or its target was last hurt, or since when it is watched.
    hurt_at: datetime
    #: Where it has stood since then.
    still_from: Point
    still_since: datetime
    #: Since when it is near its target.
    near_since: Optional[datetime] = None
    #: Whether it was steered since it last moved.
    steered: bool = False
    #: Since when it is behind the enemy's line.
    behind_since: Optional[datetime] = None


def watch(
    group: BattleGroup,
    lives: Mapping[str, float],
    enemies: Mapping[str, EnemyGroup],
    now: datetime,
) -> None:
    """Notes how the group does at this look; `lives` has the life of each unit."""
    place = group.place
    if place is None:
        return
    life = sum(lives.get(u.name, 0.0) for u in group.units)
    enemy = enemies.get(group.target) if group.target is not None else None
    target_life = 0.0 if enemy is None else enemy.life
    seen = group.watch
    if seen is None or not timedelta(0) <= now - seen.seen_at <= LOOKS_WITHIN:
        seen = group.watch = Watch(
            now, life, group.target, target_life, now, place, now
        )
    same_target = seen.target == group.target
    if life < seen.life or (same_target and target_life < seen.target_life):
        seen.hurt_at = now
    if place.distance_to_point(seen.still_from) > STANDS_WITHIN:
        seen.still_from, seen.still_since, seen.steered = place, now, False
    near = enemy is not None and place.distance_to_point(enemy.place) <= NEAR
    if not near or not same_target:
        seen.near_since = None
    if near and seen.near_since is None:
        seen.near_since = now
    seen.seen_at, seen.life = now, life
    seen.target, seen.target_life = group.target, target_life


def _is_idle(seen: Watch, now: datetime) -> bool:
    return now - max(seen.hurt_at, seen.still_since) >= IDLE_AFTER


def gives_up(group: BattleGroup, now: datetime) -> bool:
    """Whether its attack comes to nothing: it stands idle though it was steered, or is
    near its target for long and nobody is hurt. It then leaves that target alone until
    it gives up another one."""
    seen = group.watch
    if group.duty is not Duty.ATTACK or group.target is None or seen is None:
        return False
    in_vain = (
        seen.near_since is not None
        and now - max(seen.hurt_at, seen.near_since) >= GIVES_UP_AFTER
    )
    if not in_vain and not (seen.steered and _is_idle(seen, now)):
        return False
    log.info(f"Army: {group.name} gives up on {group.target}")
    group.gave_up, group.target = group.target, None
    seen.near_since, seen.steered, seen.still_since = None, False, now
    return True


def steer(
    group: BattleGroup,
    enemies: Mapping[str, EnemyGroup],
    is_on_land: Callable[[Point], bool],
    now: datetime,
) -> Optional[Move]:
    """The new order for a group that stands idle on its way: past its target, or past
    the end of its order. None for one that does not, that holds a line, waits for its
    neighbours or is in a column, which has a rule of its own (`staff.py`)."""
    seen, order, place = group.watch, group.wanted, group.place
    if seen is None or place is None or not isinstance(order, Move) or order.road:
        return None
    if group.duty not in GOING or not _is_idle(seen, now):
        return None
    if group.duty is Duty.STEP and group.tactic is Tactic.LINE:
        return None
    goal = place.new_in_same_map(*order.points[-1])
    if group.duty is Duty.STEP and place.distance_to_point(goal) <= STANDS_WITHIN:
        return None
    if group.target is not None and group.target in enemies:
        goal = enemies[group.target].place
    heading = place.heading_between_point(goal)
    beyond = goal.point_from_heading(heading, BEYOND)
    seen.steered, seen.still_since = True, now
    if not is_on_land(beyond):
        return None
    log.info(f"Army: {group.name} stands idle and is steered")
    return replace(order, points=((beyond.x, beyond.y),))


def is_left_behind(
    group: BattleGroup, behind: float, enemy_wins: bool, now: datetime
) -> bool:
    """Whether the group is lost: `behind` metres on the enemy's side of the line for
    long, with an enemy who has a clear advantage and without a fight. Not at a base of
    its own, which has to be taken from it."""
    seen, place = group.watch, group.place
    if seen is None or place is None:
        return False
    if behind <= LEFT_BEHIND or not enemy_wins or _is_at_own_base(group, place):
        seen.behind_since = None
        return False
    if seen.behind_since is None:
        seen.behind_since = now
    return now - max(seen.behind_since, seen.hurt_at) >= LOST_AFTER


def _is_at_own_base(group: BattleGroup, place: Point) -> bool:
    theater = group.home.coalition.game.theater
    return any(
        place.distance_to_point(base.position) <= HOLDS_A_BASE
        for base in theater.control_points_for(group.player)
    )
