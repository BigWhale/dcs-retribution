"""The flight plan of fighters sent against an incursion (`Flight.intercepts`).

It is that of a CAP over the package's target, the base nearest to the incursion. The
attack on the incursion's groups is added when the flight is launched
(`game.companionlink.flightspawn`).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Type

from . import barcap

#: How long fighters from the ground stay over the base.
HOLD = timedelta(minutes=20)


class InterceptionFlightPlan(barcap.BarCapFlightPlan):
    @staticmethod
    def builder_type() -> Type[Builder]:
        return Builder

    @property
    def patrol_duration(self) -> timedelta:
        return HOLD if self.flight.station_end is None else super().patrol_duration


class Builder(barcap.Builder):
    def build(self, dump_debug_info: bool = False) -> InterceptionFlightPlan:
        return InterceptionFlightPlan(self.flight, self.layout())
