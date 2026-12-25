"""New vehicles for the armies of a dynamic campaign: how many a side makes, and how many
its bases at the front need.

Only fighting vehicles count. A base with a front needs its stock (`STOCK`) and the full
strength of each of its fronts (`full_strength`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from game.ground_forces.ai_ground_planner import reserve_armor_for
from game.warcommander.army import GROUP_SIZE, STOCK
from game.warcommander.industry import fronts, pace
from game.warcommander.tactics import weight

if TYPE_CHECKING:
    from collections.abc import Mapping

    from game import Game
    from game.dcs.groundunittype import GroundUnitType
    from game.theater import ControlPoint, FrontLine
    from game.theater.player import Player

#: The share of its full strength that a front loses with all ammo depots of its base.
LOST_WITHOUT_AMMO = 0.5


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
    settings = base.coalition.game.settings
    groups = (
        settings.battle_groups_blue if player.is_blue else settings.battle_groups_red
    )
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
