"""Offscreen Qt tests for ATO package and flight selection / deselection."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QContextMenuEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QListView  # noqa: E402

from game.ato.flight import Flight  # noqa: E402
from game.ato.flighttype import FlightType  # noqa: E402
from game.ato.package import Package  # noqa: E402
from game.ato.starttype import StartType  # noqa: E402
from game.game import Game  # noqa: E402
from game.server import EventStream  # noqa: E402
from game.server.dependencies import QtCallbacks  # noqa: E402
from game.server.qt.routes import deselect_flight  # noqa: E402
from game.sim import GameUpdateEvents  # noqa: E402
from qt_ui.models import GameModel  # noqa: E402
from qt_ui.simcontroller import SimController  # noqa: E402
from qt_ui.widgets.ato import QAirTaskingOrderPanel  # noqa: E402
from tests.conftest import new_game, plan_by_hand  # noqa: E402

CAMPAIGN = Path("resources/campaigns/golan_heights_lite.yaml")


@pytest.fixture(scope="module")
def app() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


@pytest.fixture
def game(saved_games: Path) -> Game:
    g = new_game(dynamic=True, squadrons_start_full=True, campaign_file=CAMPAIGN)
    g.pass_turn(no_action=True)
    # Mark planning open so Edit/Clone buttons reflect selection state.
    g.live.planning_open = True
    plan_by_hand(g, count=2)
    red_sq = next(
        s for s in g.red.air_wing.iter_squadrons() if s.untasked_aircraft >= 4
    )
    plan_by_hand(g, count=2, squadron=red_sq)
    return g


@pytest.fixture
def ato_harness(
    app: QApplication, game: Game, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]]]:
    events: list[GameUpdateEvents] = []
    monkeypatch.setattr(EventStream, "put_nowait", events.append)
    game_model = GameModel(game, SimController(game))
    panel = QAirTaskingOrderPanel(game_model)
    panel.resize(400, 600)
    panel.show()
    app.processEvents()
    try:
        yield panel, events
    finally:
        panel.close()
        app.processEvents()


def _blank_point(view: QListView) -> QPoint:
    viewport = view.viewport()
    point = QPoint(viewport.width() // 2, viewport.height() - 10)
    assert not view.indexAt(point).isValid()
    return point


def _selected_flight(panel: QAirTaskingOrderPanel) -> Flight | None:
    return panel.flight_panel.flight_list.selected_item


def _last_selection_event(events: list[GameUpdateEvents]) -> GameUpdateEvents:
    for ev in reversed(events):
        if ev.selected_flight is not None or ev.deselected_flight:
            return ev
    raise AssertionError("No flight selection or deselection event emitted")


def test_blank_click_in_package_list_deselects_package_flights_and_map(
    app: QApplication,
    ato_harness: tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]],
) -> None:
    panel, events = ato_harness
    pkg_list = panel.package_panel.package_list
    flt_list = panel.flight_panel.flight_list

    # Select the first package by clicking it.
    first_pkg = pkg_list.model().index(0, 0)
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pkg_list.visualRect(first_pkg).center(),
    )
    app.processEvents()

    assert pkg_list.currentIndex().isValid()
    assert flt_list.model().rowCount() == 1
    first_flight = _selected_flight(panel)
    assert first_flight is not None
    assert panel.package_panel.edit_button.isEnabled()
    assert panel.flight_panel.edit_button.isEnabled()
    selected = _last_selection_event(events)
    assert selected.selected_flight == first_flight.id
    assert not selected.deselected_flight

    # Click in the blank area below packages -> deselects everything and map.
    events.clear()
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=_blank_point(pkg_list),
    )
    app.processEvents()

    assert not pkg_list.currentIndex().isValid()
    assert pkg_list.selectedIndexes() == []
    assert pkg_list.selected_item is None
    assert flt_list.model().rowCount() == 0
    assert not flt_list.currentIndex().isValid()
    assert _selected_flight(panel) is None
    assert not panel.package_panel.edit_button.isEnabled()
    assert not panel.package_panel.clone_button.isEnabled()
    assert not panel.package_panel.delete_button.isEnabled()
    assert not panel.flight_panel.edit_button.isEnabled()
    assert not panel.flight_panel.clone_button.isEnabled()
    assert not panel.flight_panel.delete_button.isEnabled()
    deselected = _last_selection_event(events)
    assert deselected.deselected_flight
    assert deselected.selected_flight is None

    # Clicking the package again selects it and its flight again.
    events.clear()
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pkg_list.visualRect(first_pkg).center(),
    )
    app.processEvents()

    assert pkg_list.currentIndex().isValid()
    assert flt_list.model().rowCount() == 1
    again = _selected_flight(panel)
    assert again is not None
    reselected = _last_selection_event(events)
    assert reselected.selected_flight == again.id
    assert not reselected.deselected_flight


def test_blank_click_in_flight_list_deselects_flight_and_map_only(
    app: QApplication,
    ato_harness: tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]],
) -> None:
    panel, events = ato_harness
    pkg_list = panel.package_panel.package_list
    flt_list = panel.flight_panel.flight_list

    first_pkg = pkg_list.model().index(0, 0)
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pkg_list.visualRect(first_pkg).center(),
    )
    app.processEvents()
    assert _selected_flight(panel) is not None

    events.clear()
    QTest.mouseClick(
        flt_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=_blank_point(flt_list),
    )
    app.processEvents()

    # Package remains selected and its flights remain visible, but none selected.
    assert pkg_list.currentIndex().isValid()
    assert flt_list.model().rowCount() == 1
    assert not flt_list.currentIndex().isValid()
    assert flt_list.selectedIndexes() == []
    assert _selected_flight(panel) is None
    assert not panel.flight_panel.edit_button.isEnabled()
    assert not panel.flight_panel.clone_button.isEnabled()
    assert not panel.flight_panel.delete_button.isEnabled()
    deselected = _last_selection_event(events)
    assert deselected.deselected_flight
    assert deselected.selected_flight is None


def test_blank_click_deselects_in_opfor_ato(
    app: QApplication,
    ato_harness: tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]],
) -> None:
    panel, events = ato_harness
    pkg_list = panel.package_panel.package_list
    flt_list = panel.flight_panel.flight_list

    panel.red_ato_checkbox.setChecked(True)
    app.processEvents()

    first_pkg = pkg_list.model().index(0, 0)
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pkg_list.visualRect(first_pkg).center(),
    )
    app.processEvents()
    assert flt_list.selected_item is not None
    assert panel.package_panel.edit_button.isEnabled()

    events.clear()
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=_blank_point(pkg_list),
    )
    app.processEvents()

    assert not pkg_list.currentIndex().isValid()
    assert flt_list.model().rowCount() == 0
    assert not panel.package_panel.edit_button.isEnabled()
    assert not panel.flight_panel.edit_button.isEnabled()
    deselected = _last_selection_event(events)
    assert deselected.deselected_flight
    assert deselected.selected_flight is None


def test_context_menu_on_blank_area_is_ignored(
    app: QApplication,
    ato_harness: tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]],
) -> None:
    panel, _events = ato_harness
    pkg_list = panel.package_panel.package_list
    flt_list = panel.flight_panel.flight_list

    for view in (pkg_list, flt_list):
        blank = _blank_point(view)
        event = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, blank, view.mapToGlobal(blank)
        )
        view.contextMenuEvent(event)


def test_new_package_replaces_selection_and_selects_its_first_flight(
    app: QApplication,
    ato_harness: tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]],
) -> None:
    panel, _events = ato_harness
    pkg_list = panel.package_panel.package_list
    flt_list = panel.flight_panel.flight_list
    game = panel.game_model.game
    assert game is not None

    first_pkg = pkg_list.model().index(0, 0)
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pkg_list.visualRect(first_pkg).center(),
    )
    app.processEvents()
    assert pkg_list.selectedIndexes() == [first_pkg]

    # A new package of two flights, saved as the package dialog saves it.
    squadron = next(
        s for s in game.blue.air_wing.iter_squadrons() if s.untasked_aircraft >= 4
    )
    package = Package(squadron.location, game.db.flights, auto_asap=True)
    flights = [
        Flight(package, squadron, 2, FlightType.BARCAP, StartType.COLD, None)
        for _ in range(2)
    ]
    for flight in flights:
        package.add_flight(flight)
        flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    panel.ato_model.add_package(package)
    app.processEvents()

    new_row = pkg_list.model().rowCount() - 1
    assert [i.row() for i in pkg_list.selectedIndexes()] == [new_row]
    assert pkg_list.selected_item is package
    assert [i.row() for i in flt_list.selectedIndexes()] == [0]
    assert flt_list.selected_item is flights[0]


def test_blank_map_click_deselects_flight_and_keeps_package(
    app: QApplication,
    ato_harness: tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]],
) -> None:
    panel, events = ato_harness
    pkg_list = panel.package_panel.package_list
    flt_list = panel.flight_panel.flight_list

    first_pkg = pkg_list.model().index(0, 0)
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pkg_list.visualRect(first_pkg).center(),
    )
    app.processEvents()
    assert _selected_flight(panel) is not None

    # The web map posts /qt/deselect-flight on a click where nothing is.
    events.clear()
    unused = lambda *_: None  # noqa: E731
    deselect_flight(
        QtCallbacks(
            unused, unused, unused, unused, panel.deselect_flight_on_map, unused
        )
    )
    app.processEvents()

    assert pkg_list.selectedIndexes() == [first_pkg]
    assert flt_list.model().rowCount() == 1
    assert not flt_list.currentIndex().isValid()
    assert flt_list.selectedIndexes() == []
    assert not panel.flight_panel.edit_button.isEnabled()
    deselected = _last_selection_event(events)
    assert deselected.deselected_flight
    assert deselected.selected_flight is None


def test_game_update_clearing_the_ato_deselects_the_map_flight(
    app: QApplication,
    ato_harness: tuple[QAirTaskingOrderPanel, list[GameUpdateEvents]],
) -> None:
    panel, events = ato_harness
    pkg_list = panel.package_panel.package_list

    first_pkg = pkg_list.model().index(0, 0)
    QTest.mouseClick(
        pkg_list.viewport(),
        Qt.MouseButton.LeftButton,
        pos=pkg_list.visualRect(first_pkg).center(),
    )
    app.processEvents()
    assert _selected_flight(panel) is not None

    # A dialog closing (a base's, say) updates the game, which resets the ATO
    # models and with them the package and flight selection.
    events.clear()
    panel.game_model.set(panel.game_model.game)
    app.processEvents()

    assert not pkg_list.currentIndex().isValid()
    assert _selected_flight(panel) is None
    assert not panel.package_panel.edit_button.isEnabled()
    deselected = _last_selection_event(events)
    assert deselected.deselected_flight
    assert deselected.selected_flight is None
