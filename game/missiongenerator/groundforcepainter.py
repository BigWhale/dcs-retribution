from __future__ import annotations

import logging
import random
from functools import lru_cache
from typing import Any, Optional

from dcs.unit import Ship
from dcs.unitgroup import Vehicle

from game.factions.faction import Faction


@lru_cache(maxsize=None)
def _warn(message: str) -> None:
    """Logs the warning once per run: a dynamic campaign generates every unit again
    at each launch."""
    logging.warning(message)


def _warn_missing_livery(faction: Faction, kind: str, unit_type: str) -> None:
    _warn(f"Faction {faction.name} is missing livery for {kind} unit {unit_type}")


class GroundForcePainter:
    def __init__(self, faction: Faction, vehicle: Vehicle) -> None:
        self.faction = faction
        self.vehicle = vehicle

    def livery_from_faction(self) -> Optional[str]:
        faction = self.faction
        try:
            if (
                choices := faction.liveries_overrides_ground_forces.get(
                    self.vehicle.type
                )
            ) is not None:
                return random.choice(choices)
        except AttributeError:
            _warn_missing_livery(self.faction, "ground", self.vehicle.type)
            return None
        _warn_missing_livery(self.faction, "ground", self.vehicle.type)
        return None

    def determine_livery(self) -> Optional[str]:
        if (livery := self.livery_from_faction()) is not None:
            return livery
        return None

    def apply_livery(self) -> None:
        livery = self.determine_livery()
        if livery is None:
            return
        self.vehicle.livery_id = livery


class NavalForcePainter:
    def __init__(self, faction: Faction, vessel: Ship) -> None:
        self.faction = faction
        self.vessel = vessel

    def livery_from_faction(self) -> Optional[str]:
        faction = self.faction
        try:
            if (
                choices := faction.liveries_overrides_ground_forces.get(
                    self.vessel.type
                )
            ) is not None:
                return random.choice(choices)
        except AttributeError:
            _warn_missing_livery(self.faction, "naval", self.vessel.type)
            return None
        _warn_missing_livery(self.faction, "naval", self.vessel.type)
        return None

    def determine_livery(self) -> Optional[str]:
        if (livery := self.livery_from_faction()) is not None:
            return livery
        return None

    def apply_livery(self) -> None:
        livery = self.determine_livery()
        if livery is None:
            return
        self.vessel.livery_id = livery
