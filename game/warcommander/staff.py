"""The staff of both armies: its look at the war, once a minute of mission time.

`follow` notes from a snapshot of the campaign's own mission where the vehicles are,
which groups on their way have reached their front, and where the front lines stand:
in the middle between the main bodies of both sides.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from statistics import median
from typing import Optional, TYPE_CHECKING

from dcs.mapping import Point

from game.theater.player import Player
from game.warcommander.army import BattleGroup, FrontState, Tactic
from game.warcommander.ways import clear_of_bases, point_at

if TYPE_CHECKING:
    from game import Game
    from game.companionlink.snapshot import LiveSnapshot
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

#: Groups with these tactics are away from the main body.
AWAY = frozenset({Tactic.SPEARHEAD, Tactic.WITHDRAW})


def follow(
    game: Game, snapshot: LiveSnapshot, now: datetime, events: GameUpdateEvents
) -> None:
    """Brings the armies' places, the arrivals and the front lines up to date."""
    _note_places(game, snapshot)
    fronts = list(game.theater.conflicts())
    for front in fronts:
        for player in (Player.BLUE, Player.RED):
            _note_arrivals(game, front, player)
    states = game.war.army.fronts
    game.war.army.fronts = {
        (front.blue_cp.id, front.red_cp.id): _follow_line(
            front, states.get((front.blue_cp.id, front.red_cp.id)), now, events
        )
        for front in fronts
    }


def main_body(front: FrontLine, player: Player) -> Optional[float]:
    """Where the side's main body is on the front's route: the median of its battle
    groups there, without those that spearhead or withdraw unless there are no others.
    None when it has none."""
    army = front.coalition.game.war.army
    places = [
        (group.tactic, front.progress_of(place))
        for group in army.at_front(front, player)
        if group.arrived and (place := group.place) is not None
    ]
    steady = [progress for tactic, progress in places if tactic not in AWAY]
    counted = steady or [progress for _, progress in places]
    return median(counted) if counted else None


def _note_places(game: Game, snapshot: LiveSnapshot) -> None:
    dead = game.live.dead
    seen = {u.name: u for u in snapshot.units if u.name not in dead}
    for group in game.war.army.groups:
        for unit in group.units:
            if (live := seen.get(unit.name)) is not None:
                unit.place = Point(live.x, live.y, game.theater.terrain)


def _note_arrivals(game: Game, front: FrontLine, player: Player) -> None:
    body = main_body(front, player)
    for group in game.war.army.groups:
        if group.arrived or group.player is not player or group.front != front:
            continue
        if _has_arrived(group, None if body is None else point_at(front, body)):
            group.arrived = True
            group.way = ()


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
    line = _line_between_armies(front)
    if line is not None and abs(line - state.line) >= TOLD_AFTER:
        state.line = line
    state.history = [(at, was) for at, was in state.history if now - at < HISTORY]
    state.history.append((now, state.line))

    # Also when it has not moved: the front may be a new one, made by a capture.
    front.live_progress = state.line
    told = front.position
    front.update_position()
    if front.position.distance_to_point(told) > 1:
        events.update_front_line(front)
    _log_line(front, state)
    return state


def _line_between_armies(front: FrontLine) -> Optional[float]:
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
