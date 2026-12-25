"""A dynamic campaign's ATO as its commanders change it: through the Qt models, so the
lists and the map follow."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from game.ato.package import Package
from game.server import EventStream
from game.sim import GameUpdateEvents
from qt_ui.livelosses import shown_in_dialog
from qt_ui.models import AtoModel, PackageModel


class ModelAto:
    """A side's ATO as a pass changes it (`AtoPort`): through its Qt model, the
    map told."""

    def __init__(self, model: AtoModel) -> None:
        self._model = model

    def add(self, package: Package) -> None:
        with EventStream.event_context() as events:
            for flight in package.flights:
                events.new_flight(flight)
        self._model.add_package(package)

    def may_change(self, package: Package) -> bool:
        return not shown_in_dialog(package)

    def cancel(self, package: Package) -> bool:
        if not self.may_change(package):
            return False
        # Gives back what its flights hold, and sends them to the map as deleted.
        self._model.cancel_or_abort_package(package)
        return True


def show_moved(ato_model: AtoModel, tots: list[tuple[Package, datetime]]) -> None:
    """Redraws the ATO's rows, and those packages a pass gave another time over
    target (`tots` has the times before it), also on the map."""
    in_ato = {id(package) for package in ato_model.ato.packages}
    events = GameUpdateEvents()
    for package, tot in tots:
        if id(package) in in_ato and package.time_over_target != tot:
            package_model: PackageModel = ato_model.package_models.acquire(package)
            package_model.update_tot()
            events.update_flights_in_package(package)
    if not events.empty:
        EventStream.put_nowait(events)
    ato_model.on_sim_update(GameUpdateEvents())


def show_replanned(ato_models: Sequence[AtoModel], packages: Sequence[Package]) -> None:
    """Redraws the ATOs' rows and these packages, also on the map: their flights have
    other plans, their times over target are the same."""
    events = GameUpdateEvents()
    for ato_model in ato_models:
        in_ato = {id(package) for package in ato_model.ato.packages}
        for package in packages:
            if id(package) in in_ato:
                package_model: PackageModel = ato_model.package_models.acquire(package)
                package_model.on_sim_update(events)
                events.update_flights_in_package(package)
        ato_model.on_sim_update(events)
    EventStream.put_nowait(events)
