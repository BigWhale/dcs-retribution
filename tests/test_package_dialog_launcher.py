"""A package dialog follows the flight launcher's signals while it lives, its
list showing the package's flights as they are."""

from __future__ import annotations

import os
import sys
import traceback
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Optional

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from game.ato.flight import Flight  # noqa: E402
from game.ato.flighttype import FlightType  # noqa: E402
from game.ato.starttype import StartType  # noqa: E402
from game.server import EventStream  # noqa: E402
from qt_ui import uiconstants  # noqa: E402
from qt_ui.companionlinkcontroller import CompanionLinkController  # noqa: E402
from qt_ui.dialogs import Dialog  # noqa: E402
from qt_ui.flightlauncher import FlightLauncher  # noqa: E402
from qt_ui.models import GameModel, PackageModel  # noqa: E402
from qt_ui.simcontroller import SimController  # noqa: E402
from tests.conftest import new_game  # noqa: E402

Raised = tuple[type[BaseException], BaseException, Optional[TracebackType]]


@pytest.fixture(scope="module")
def app() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


@pytest.fixture
def raised(monkeypatch: pytest.MonkeyPatch) -> list[Raised]:
    """What a slot raised: Qt hands it to `sys.excepthook`, as the app logs
    'Uncaught exception'."""
    caught: list[Raised] = []
    monkeypatch.setattr(sys, "excepthook", lambda *e: caught.append(e))
    return caught


@pytest.fixture
def game_model(
    app: QApplication, saved_games: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[GameModel]:
    monkeypatch.setattr(EventStream, "put_nowait", lambda _events: None)
    uiconstants.load_event_icons()  # the dialog's window icon
    game = new_game(dynamic=False, squadrons_start_full=True)
    model = GameModel(game, SimController(game))
    monkeypatch.setattr(Dialog, "game_model", model)
    monkeypatch.setattr(Dialog, "new_package_dialog", None)
    yield model
    dialog = Dialog.new_package_dialog
    if dialog is not None:
        dialog.close()
        dialog.deleteLater()
    app.processEvents()


def test_saved_new_package_dialog_after_flight_cancelled(
    game_model: GameModel, raised: list[Raised]
) -> None:
    """As on lake (2026-11-23): a package made in the new package dialog, its
    flight selected and saved, the flight later cancelled from the ATO panel;
    the next launch ended in an IndexError in the dialog."""
    link = CompanionLinkController()
    launcher = FlightLauncher(link)
    game = game_model.game
    assert game is not None
    squadron = next(
        s for s in game.blue.air_wing.iter_squadrons() if s.untasked_aircraft >= 4
    )
    Dialog.open_new_package_dialog(squadron.location)
    dialog = Dialog.new_package_dialog
    assert dialog is not None
    package = dialog.package_model.package
    flight = Flight(package, squadron, 2, FlightType.BARCAP, StartType.COLD, None)
    dialog.add_flight(flight)
    view = dialog.package_view
    view.setCurrentIndex(view.model().index(0, 0))
    assert view.selected_item is flight
    dialog.accept()
    assert package in game.blue.ato.packages

    # The ATO panel's Cancel on the flight.
    shared: PackageModel = game_model.ato_model.package_models.acquire(package)
    shared.cancel_or_abort_flight(flight)
    assert flight not in package.flights

    launcher.launch_failed.emit(flight, "not launched")
    assert raised == [], "".join(traceback.format_exception(*raised[0]))
    link.stop()
