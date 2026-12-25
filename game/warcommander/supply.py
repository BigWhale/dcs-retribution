"""How the lost aircraft and pilots of a dynamic campaign come back.

Each side gets one aircraft at a time while the mission runs, at the rate of its
setting (`replacement_rate_blue`, `replacement_rate_red`) with all its factories
working, and at `FACTORY_FLOOR` of it with none (`replacement_rate`). It goes to the
squadron that misses the largest share of its aircraft (`next_squadron`), and is only a
number: it stands on no ramp and can be given a flight at once. Every squadron also has
as many living pilots as aircraft, whatever the rate.

`replace_lost` does it, by mission time: it counts the time since it was last called,
also when that is hours. Time counts only while a squadron can take an aircraft, so
nothing is stored up. A clock that was set back, by Continue or by a snapshot of a
mission that runs slower than real time, counts again once it is past where it was: no
time counts twice.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING

from game.companionlink.flightstatus import runway_destroyed
from game.theater import NavalControlPoint, ParkingType
from game.theater.player import Player

if TYPE_CHECKING:
    from game import Game
    from game.squadrons import Squadron

log = logging.getLogger("game.warcommander")

#: The share of the rate that is left to a side whose factories are all down.
FACTORY_FLOOR = 0.25

#: What `Replacements.progress` may be short of a whole aircraft by, for rounding.
_ROUNDING = 1e-9


@dataclass
class Replacements:
    """How far a side's replacements are."""

    #: The share of the next aircraft that is done.
    progress: float = 0.0
    #: The latest mission time counted so far.
    counted_to: Optional[datetime] = None
    #: The side's working factories when it was first counted.
    factories_at_start: Optional[int] = None


def working_factories(game: Game, player: Player) -> int:
    """The side's factories of which any building stands."""
    return sum(
        tgo.is_factory and not tgo.is_dead
        for cp in game.theater.control_points_for(player)
        for tgo in cp.connected_objectives
    )


def replacement_rate(game: Game, player: Player) -> float:
    """How many aircraft the side gets an hour now."""
    settings = game.settings
    rate = (
        settings.replacement_rate_blue
        if player.is_blue
        else settings.replacement_rate_red
    )
    at_start = game.war.side(player).replacements.factories_at_start
    if not at_start:
        # It had none, or is not counted yet.
        return rate
    share = min(1.0, working_factories(game, player) / at_start)
    return rate * (FACTORY_FLOOR + (1 - FACTORY_FLOOR) * share)


def next_squadron(game: Game, player: Player) -> Optional[Squadron]:
    """Who gets the side's next aircraft: of the squadrons that can take one, that
    which misses the largest share of its aircraft, then the most, then the first in
    the air wing."""
    missing = [
        squadron
        for squadron in game.coalition_for(player).air_wing.iter_squadrons()
        if squadron.missing_aircraft
    ]
    # (Sorting keeps the air wing's order among equals.)
    missing.sort(key=_need, reverse=True)
    return next((s for s in missing if _can_take_one(game, player, s)), None)


def next_at(game: Game, player: Player, now: datetime) -> Optional[datetime]:
    """When the side's next aircraft comes at today's rate; None when none does."""
    rate = replacement_rate(game, player)
    if not rate or next_squadron(game, player) is None:
        return None
    left = max(0.0, 1 - game.war.side(player).replacements.progress)
    return now + timedelta(hours=left / rate)


def replace_lost(game: Game, player: Player, now: datetime) -> list[Squadron]:
    """Gives the side the pilots its aircraft lack and the aircraft that are due at
    `now`. The squadrons that got one, once for each."""
    state = game.war.side(player).replacements
    if state.factories_at_start is None:
        state.factories_at_start = working_factories(game, player)
    for squadron in game.coalition_for(player).air_wing.iter_squadrons():
        squadron.crew_aircraft()

    if state.counted_to is None:
        state.counted_to = now
    if now <= state.counted_to:
        return []
    hours = (now - state.counted_to) / timedelta(hours=1)
    state.counted_to = now
    state.progress += hours * replacement_rate(game, player)

    replaced: list[Squadron] = []
    while (taker := next_squadron(game, player)) is not None:
        if state.progress < 1 - _ROUNDING:
            return replaced
        state.progress = max(0.0, state.progress - 1)
        taker.add_replacement()
        taker.crew_aircraft()
        replaced.append(taker)
        log.info(
            f"Commander: {player.name.lower()}: replacement for {taker.name} "
            f"({taker.aircraft.display_name}), {taker.owned_aircraft} of "
            f"{taker.owned_aircraft + taker.missing_aircraft}"
        )
    state.progress = 0.0
    return replaced


def _need(squadron: Squadron) -> tuple[float, int]:
    missing = squadron.missing_aircraft
    return missing / (squadron.owned_aircraft + missing), missing


def _can_take_one(game: Game, player: Player, squadron: Squadron) -> bool:
    """Whether its base is the side's, open to it, and has room."""
    base = squadron.location
    if base.captured is not player:
        return False
    # Helicopters need no runway, but the ship they are on.
    if isinstance(base, NavalControlPoint) or not squadron.aircraft.helicopter:
        if not base.runway_is_operational() or runway_destroyed(game, base):
            return False
    return base.unclaimed_parking(ParkingType().from_squadron(squadron)) > 0
