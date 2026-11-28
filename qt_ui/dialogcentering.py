"""Centers every top-level QDialog on the screen when it opens.

Installed once on the QApplication in `qt_ui.main.run_ui`. Covers both
parented and parentless dialogs (QDialog subclasses, QMessageBox, QInputDialog,
QProgressDialog, QErrorMessage, QWizard), and re-centers a QWizard whenever a
page change resizes it (such as NewGameWizard growing from its intro page to
TheaterConfiguration or GeneratorOptions).
"""

from __future__ import annotations

import weakref
from typing import Optional

import shiboken6
from PySide6.QtCore import QEvent, QObject, QSize, QTimer
from PySide6.QtGui import QGuiApplication, QScreen
from PySide6.QtWidgets import QApplication, QDialog, QMainWindow, QWidget, QWizard


def target_screen(dialog: QWidget) -> Optional[QScreen]:
    """Screen to center `dialog` on.

    Prefers the parent window's screen, then the active window's or a visible
    main window's screen (so parentless dialogs open on the same monitor as
    the app), falling back to the dialog's own screen or the primary screen.
    """
    parent = dialog.parentWidget()
    if parent is not None:
        screen: Optional[QScreen] = parent.window().screen()
        if screen is not None:
            return screen
    active = QApplication.activeWindow()
    if active is not None and active is not dialog:
        active_screen: Optional[QScreen] = active.screen()
        if active_screen is not None:
            return active_screen
    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, QMainWindow) and widget.isVisible():
            main_screen: Optional[QScreen] = widget.screen()
            if main_screen is not None:
                return main_screen
    own_screen: Optional[QScreen] = dialog.screen()
    return own_screen or QGuiApplication.primaryScreen()


def center_on_screen(
    dialog: QWidget, screen: Optional[QScreen] = None
) -> None:
    """Moves `dialog` to the centre of `screen`'s available geometry.

    When the dialog is larger than the screen, the top-left corner is clamped
    to `availableGeometry().topLeft()` so the title bar stays reachable.
    """
    target = screen if screen is not None else target_screen(dialog)
    if target is None:
        return
    available = target.availableGeometry()
    size = dialog.frameGeometry().size()
    if not size.isValid() or size.isEmpty():
        size = dialog.sizeHint()
    if not size.isValid() or size.isEmpty():
        return
    x = available.x() + (available.width() - size.width()) // 2
    y = available.y() + (available.height() - size.height()) // 2
    x = max(available.x(), min(x, available.x() + available.width() - size.width()))
    y = max(available.y(), min(y, available.y() + available.height() - size.height()))
    dialog.move(x, y)


class DialogCenteringFilter(QObject):
    """Application event filter that centers every top-level QDialog on open."""

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._wizard_sizes: weakref.WeakKeyDictionary[QWizard, QSize] = (
            weakref.WeakKeyDictionary()
        )

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.Show
            and not event.spontaneous()
            and isinstance(watched, QDialog)
            and watched.isWindow()
        ):
            screen = target_screen(watched)
            center_on_screen(watched, screen)
            if isinstance(watched, QWizard):
                self._watch_wizard(watched)
            dialog_ref = weakref.ref(watched)
            screen_ref = weakref.ref(screen) if screen is not None else None
            QTimer.singleShot(
                0, lambda: self._center_after_show(dialog_ref, screen_ref)
            )
        return False

    def _center_after_show(
        self,
        dialog_ref: weakref.ref[QDialog],
        screen_ref: Optional[weakref.ref[QScreen]],
    ) -> None:
        dialog = dialog_ref()
        if dialog is None or not shiboken6.isValid(dialog) or not dialog.isVisible():
            return
        screen = screen_ref() if screen_ref is not None else None
        if screen is not None and not shiboken6.isValid(screen):
            screen = None
        center_on_screen(dialog, screen)
        if isinstance(dialog, QWizard) and dialog in self._wizard_sizes:
            self._wizard_sizes[dialog] = QSize(dialog.size())

    def _watch_wizard(self, wizard: QWizard) -> None:
        already_watched = wizard in self._wizard_sizes
        self._wizard_sizes[wizard] = QSize(wizard.size())
        if not already_watched:
            wizard_ref = weakref.ref(wizard)
            wizard.currentIdChanged.connect(  # type: ignore[attr-defined]
                lambda _page_id, ref=wizard_ref: self._on_wizard_page_changed(ref)
            )

    def _on_wizard_page_changed(self, wizard_ref: weakref.ref[QWizard]) -> None:
        self._recenter_wizard_if_resized(wizard_ref)
        QTimer.singleShot(0, lambda: self._recenter_wizard_if_resized(wizard_ref))

    def _recenter_wizard_if_resized(
        self, wizard_ref: weakref.ref[QWizard]
    ) -> None:
        wizard = wizard_ref()
        if wizard is None or not shiboken6.isValid(wizard) or not wizard.isVisible():
            return
        current_size = QSize(wizard.size())
        if self._wizard_sizes.get(wizard) != current_size:
            self._wizard_sizes[wizard] = current_size
            center_on_screen(wizard, screen=wizard.screen())


def install_dialog_centering(app: QApplication) -> DialogCenteringFilter:
    """Installs a `DialogCenteringFilter` owned by `app`."""
    centering = DialogCenteringFilter(app)
    app.installEventFilter(centering)
    return centering
