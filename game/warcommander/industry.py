"""What a side's factories, ammo depots and fuel targets do in a dynamic campaign.

The share of them that works (`share`) sets how fast lost aircraft come back
(`supply.py`), how fast launchers do (`repairs.py`), and how long landed aircraft are
not free (`turnaround`). It is their number now against that when the side was first
counted (`note_start`), at most 1: captured ones make up for lost ones, no more. A side
that had none has lost nothing.
"""

from __future__ import annotations

from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from game import Game
    from game.theater.player import Player

#: Mission time from a flight's end until its landed aircraft are free again, with
#: all of the side's fuel targets working and with none.
TURNAROUND = timedelta(minutes=30)
TURNAROUND_WITHOUT_FUEL = timedelta(minutes=75)


class Industry(Enum):
    """The kinds, each with the categories of its ground objects."""

    FACTORY = frozenset({"factory"})
    AMMO = frozenset({"ammo"})
    FUEL = frozenset({"fuel", "oil", "derrick"})


def working(game: Game, player: Player, kind: Industry) -> int:
    """The side's targets of the kind of which any building stands."""
    return sum(
        tgo.category in kind.value and not tgo.is_dead
        for cp in game.theater.control_points_for(player)
        for tgo in cp.connected_objectives
    )


def note_start(game: Game, player: Player) -> None:
    """Counts what the side has, the first time only."""
    side = game.war.side(player)
    if side.industry_at_start is None:
        side.industry_at_start = {
            kind: working(game, player, kind) for kind in Industry
        }


def share(game: Game, player: Player, kind: Industry) -> float:
    """How much of what the side had works now, 0 to 1; 1 when it had none or is not
    counted yet."""
    at_start = (game.war.side(player).industry_at_start or {}).get(kind)
    if not at_start:
        return 1.0
    return min(1.0, working(game, player, kind) / at_start)


def turnaround(game: Game, player: Player) -> timedelta:
    """How long the aircraft of a flight that ends now are not free."""
    lost = 1 - share(game, player, Industry.FUEL)
    return TURNAROUND + (TURNAROUND_WITHOUT_FUEL - TURNAROUND) * lost
