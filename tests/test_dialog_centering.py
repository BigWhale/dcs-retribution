"""Offscreen Qt tests for application-wide dialog centering."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QVBoxLayout,
    QWizard,
    QWizardPage,
)

from qt_ui import liberation_install, liberation_theme, uiconstants  # noqa: E402
from qt_ui.dialogcentering import (  # noqa: E402
    DialogCenteringFilter,
    center_on_screen,
    install_dialog_centering,
)
from qt_ui.windows.newgame.QNewGameWizard import NewGameWizard  # noqa: E402


@pytest.fixture(scope="module")
def app() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


@pytest.fixture
def centering(app: QApplication) -> Iterator[DialogCenteringFilter]:
    filt = install_dialog_centering(app)
    try:
        yield filt
    finally:
        app.removeEventFilter(filt)
        filt.deleteLater()
        app.processEvents()


def _pump(app: QApplication) -> None:
    app.processEvents()
    app.processEvents()


def _assert_centered(widget: QDialog, available: QRect) -> None:
    frame = widget.frameGeometry()
    expected_x = available.x() + (available.width() - frame.width()) // 2
    expected_y = available.y() + (available.height() - frame.height()) // 2
    expected_x = max(
        available.x(), min(expected_x, available.x() + available.width() - frame.width())
    )
    expected_y = max(
        available.y(),
        min(expected_y, available.y() + available.height() - frame.height()),
    )
    assert frame.topLeft() == QPoint(expected_x, expected_y)


def test_parentless_and_stays_on_top_dialog_opens_centered(
    app: QApplication, centering: DialogCenteringFilter
) -> None:
    available = QGuiApplication.primaryScreen().availableGeometry()
    dialog = QDialog()
    dialog.setWindowFlags(Qt.WindowType.WindowStaysOnTopHint)
    dialog.resize(300, 200)
    dialog.move(0, 0)
    try:
        dialog.show()
        _pump(app)
        _assert_centered(dialog, available)
    finally:
        dialog.close()
        _pump(app)


def test_child_dialog_centers_on_screen_not_off_center_parent(
    app: QApplication, centering: DialogCenteringFilter
) -> None:
    available = QGuiApplication.primaryScreen().availableGeometry()
    parent = QDialog()
    parent.resize(260, 180)
    parent.show()
    _pump(app)
    # User drags the parent dialog to the top-left corner.
    parent.move(10, 15)
    _pump(app)

    child = QDialog(parent)
    child.resize(200, 140)
    try:
        child.show()
        _pump(app)
        _assert_centered(child, available)
    finally:
        child.close()
        parent.close()
        _pump(app)


def test_modal_message_box_centers_after_show_resize(
    app: QApplication, centering: DialogCenteringFilter
) -> None:
    available = QGuiApplication.primaryScreen().availableGeometry()
    box = QMessageBox(
        QMessageBox.Icon.Warning,
        "Warning",
        "Line one of the dialog\nLine two of the dialog\nLine three of the dialog",
        QMessageBox.StandardButton.Ok,
    )
    observed: list[QRect] = []

    def capture_and_accept() -> None:
        observed.append(box.frameGeometry())
        box.accept()

    QTimer.singleShot(20, capture_and_accept)
    box.exec()
    assert len(observed) == 1
    frame = observed[0]
    expected_x = available.x() + (available.width() - frame.width()) // 2
    expected_y = available.y() + (available.height() - frame.height()) // 2
    assert frame.topLeft() == QPoint(expected_x, expected_y)


def test_wizard_recenters_when_page_grows_but_keeps_user_pos_when_size_unchanged(
    app: QApplication, centering: DialogCenteringFilter
) -> None:
    available = QGuiApplication.primaryScreen().availableGeometry()

    wizard = QWizard()
    small_page = QWizardPage()
    small_page.setMinimumSize(200, 150)
    big_page = QWizardPage()
    big_page.setMinimumSize(500, 420)
    same_size_page = QWizardPage()
    same_size_page.setMinimumSize(200, 150)
    wizard.addPage(small_page)
    wizard.addPage(big_page)
    wizard.addPage(same_size_page)

    try:
        wizard.show()
        _pump(app)
        _assert_centered(wizard, available)

        # Advancing to a bigger page grows the wizard and re-centers it.
        wizard.next()
        _pump(app)
        _assert_centered(wizard, available)

        # User drags the wizard, then moves to a page that does not change size.
        wizard.move(25, 30)
        _pump(app)
        wizard.next()
        _pump(app)
        assert wizard.pos() == QPoint(25, 30)
    finally:
        wizard.close()
        _pump(app)


def test_new_game_wizard_stays_centered_across_pages(
    app: QApplication,
    centering: DialogCenteringFilter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    liberation_theme.init()
    liberation_install.setup(str(tmp_path), "", False, False, False)
    uiconstants.load_icons()
    uiconstants.load_event_icons()

    # Simulate a 2560x1440 screen so every NewGameWizard page fits comfortably.
    big_available = QRect(0, 25, 2560, 1415)
    screen = QGuiApplication.primaryScreen()
    monkeypatch.setattr(screen, "availableGeometry", lambda: big_available)

    main_window = QMainWindow()
    main_window.setGeometry(big_available)
    main_window.show()
    _pump(app)

    wizard = NewGameWizard(main_window)
    try:
        wizard.show()
        _pump(app)
        _assert_centered(wizard, big_available)

        for _ in range(5):
            wizard.next()
            _pump(app)
            _assert_centered(wizard, big_available)
    finally:
        wizard.close()
        main_window.close()
        _pump(app)


def test_oversized_dialog_clamps_top_left_to_available_screen(
    app: QApplication, centering: DialogCenteringFilter
) -> None:
    available = QGuiApplication.primaryScreen().availableGeometry()
    dialog = QDialog()
    dialog.resize(available.width() + 300, available.height() + 200)
    try:
        dialog.show()
        _pump(app)
        assert dialog.frameGeometry().topLeft() == available.topLeft()
    finally:
        dialog.close()
        _pump(app)


def test_center_on_screen_respects_secondary_monitor_offset(
    app: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialog = QDialog()
    dialog.resize(400, 300)
    dialog.show()
    _pump(app)
    try:
        secondary = MagicMock()
        secondary.availableGeometry.return_value = QRect(1920, 40, 1920, 1040)
        center_on_screen(dialog, screen=secondary)
        _pump(app)
        _assert_centered(dialog, QRect(1920, 40, 1920, 1040))

        # Check negative-origin (left-hand) monitor coordinates directly, since
        # Qt's offscreen QPA shifts negative top-level x by its 2 px border.
        moves: list[tuple[int, int]] = []
        orig_move = dialog.move

        def record_move(x: int, y: int) -> None:
            moves.append((x, y))
            orig_move(x, y)

        monkeypatch.setattr(dialog, "move", record_move)
        left_monitor = MagicMock()
        left_monitor.availableGeometry.return_value = QRect(-1920, 0, 1920, 1040)
        frame = dialog.frameGeometry()
        center_on_screen(dialog, screen=left_monitor)
        assert moves == [
            (-1920 + (1920 - frame.width()) // 2, (1040 - frame.height()) // 2)
        ]
    finally:
        dialog.close()
        _pump(app)


def test_main_window_not_moved_and_reopened_dialog_recenters(
    app: QApplication, centering: DialogCenteringFilter
) -> None:
    available = QGuiApplication.primaryScreen().availableGeometry()

    window = QMainWindow()
    window.resize(300, 200)
    window.move(12, 18)
    window.show()
    _pump(app)
    assert window.pos() == QPoint(12, 18)

    dialog = QDialog()
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel("Reusable dialog"))
    dialog.resize(260, 160)
    try:
        dialog.show()
        _pump(app)
        _assert_centered(dialog, available)

        # Calling show() on an already visible dialog leaves the user's position intact.
        dialog.move(15, 20)
        _pump(app)
        dialog.show()
        _pump(app)
        assert dialog.pos() == QPoint(15, 20)

        # Closing and opening again re-centers the dialog.
        dialog.close()
        _pump(app)
        dialog.show()
        _pump(app)
        _assert_centered(dialog, available)
    finally:
        dialog.close()
        window.close()
        _pump(app)
