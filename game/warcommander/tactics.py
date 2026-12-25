"""The staff's rules for a front, without any state: what a vehicle is worth."""

from __future__ import annotations

from typing import TYPE_CHECKING

from game.data.units import UnitClass

if TYPE_CHECKING:
    from game.dcs.groundunittype import GroundUnitType

#: What a vehicle of each fighting class counts in a side's strength.
WEIGHTS: dict[UnitClass, float] = {
    UnitClass.TANK: 1.0,
    UnitClass.IFV: 0.7,
    UnitClass.ATGM: 0.7,
    UnitClass.APC: 0.4,
    UnitClass.RECON: 0.3,
}


def weight(unit_type: GroundUnitType) -> float:
    """What a vehicle of that type counts; 0 for one that does not fight."""
    return WEIGHTS.get(unit_type.unit_class, 0.0)
