"""Centers every top-level QDialog on the screen when it opens.

Installed once in `qt_ui.main.run_ui`. Covers parented and parentless dialogs
(QDialog subclasses, QMessageBox, QInputDialog, QProgressDialog, QErrorMessage,
QWizard), and centers a QWizard again whenever a page change resizes it (such
as NewGameWizard growing from its intro page to TheaterConfiguration).

No event filter on the QApplication: one there hands every event of every
object to Python, and wrapping the objects QtWebEngine makes and destroys as
the map starts segfaulted Retribution on Linux. A dialog is found instead when
its window first takes focus (`QGuiApplication.focusWindowChanged`, a signal
that carries only windows), centered then, and given an event filter of its
own, on that dialog alone, that centers it again each time it is shown again.
"""

from __future__ import annotations

import weakref
from typing import Optional

import shiboken6
from PySide6.QtCore import QEvent, QObject, QSize, QTimer
from PySide6.QtGui import QGuiApplication, QScreen, QWindow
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


def center_on_screen(dialog: QWidget, screen: Optional[QScreen] = None) -> None:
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


def _dialog_of(window: QWindow) -> Optional[QDialog]:
    """The top-level QDialog whose native window is `window`, if any."""
    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, QDialog) and widget.windowHandle() == window:
            return widget
    return None


class DialogCentering(QObject):
    """Centers each top-level QDialog when it opens; see the module."""

    def __init__(self, app: QApplication) -> None:
        super().__init__(app)
        self._app = app
        self._dialogs: weakref.WeakSet[QDialog] = weakref.WeakSet()
        self._wizard_sizes: weakref.WeakKeyDictionary[QWizard, QSize] = (
            weakref.WeakKeyDictionary()
        )
        app.focusWindowChanged.connect(  # type: ignore[attr-defined]
            self._on_focus_window
        )

    def remove(self) -> None:
        """Stops centering dialogs (those already seen keep their filter
        until they are destroyed, but it no longer moves them)."""
        self._app.focusWindowChanged.disconnect(  # type: ignore[attr-defined]
            self._on_focus_window
        )
        for dialog in list(self._dialogs):
            if shiboken6.isValid(dialog):
                dialog.removeEventFilter(self)
        self._dialogs.clear()

    def _on_focus_window(self, window: Optional[QWindow]) -> None:
        if window is None:
            return
        dialog = _dialog_of(window)
        if dialog is None or dialog in self._dialogs:
            return
        self._dialogs.add(dialog)
        dialog.installEventFilter(self)
        self._center(dialog)
        if isinstance(dialog, QWizard):
            self._watch_wizard(dialog)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        # Only the dialogs `_on_focus_window` saw are filtered.
        if event.type() == QEvent.Type.Show and not event.spontaneous():
            if isinstance(watched, QDialog) and watched in self._dialogs:
                self._center(watched)
        return False

    def _center(self, dialog: QDialog) -> None:
        screen = target_screen(dialog)
        center_on_screen(dialog, screen)
        dialog_ref = weakref.ref(dialog)
        screen_ref = weakref.ref(screen) if screen is not None else None
        # Again once the window system has settled the frame (a message box
        # resizes itself as it shows).
        QTimer.singleShot(0, lambda: self._center_after_show(dialog_ref, screen_ref))

    def _center_after_show(
        self,
        dialog_ref: weakref.ref[QDialog],
        screen_ref: Optional[weakref.ref[QScreen]],
    ) -> None:
        dialog = dialog_ref()
        if dialog is None or not shiboken6.isValid(dialog) or not dialog.isVisible():
            return
        if dialog not in self._dialogs:
            return  # removed meanwhile
        screen = screen_ref() if screen_ref is not None else None
        if screen is not None and not shiboken6.isValid(screen):
            screen = None
        center_on_screen(dialog, screen)
        if isinstance(dialog, QWizard) and dialog in self._wizard_sizes:
            self._wizard_sizes[dialog] = QSize(dialog.size())

    def _watch_wizard(self, wizard: QWizard) -> None:
        self._wizard_sizes[wizard] = QSize(wizard.size())
        wizard_ref = weakref.ref(wizard)
        wizard.currentIdChanged.connect(  # type: ignore[attr-defined]
            lambda _page_id, ref=wizard_ref: self._on_wizard_page_changed(ref)
        )

    def _on_wizard_page_changed(self, wizard_ref: weakref.ref[QWizard]) -> None:
        self._recenter_wizard_if_resized(wizard_ref)
        QTimer.singleShot(0, lambda: self._recenter_wizard_if_resized(wizard_ref))

    def _recenter_wizard_if_resized(self, wizard_ref: weakref.ref[QWizard]) -> None:
        wizard = wizard_ref()
        if wizard is None or not shiboken6.isValid(wizard) or not wizard.isVisible():
            return
        if wizard not in self._dialogs:
            return  # removed meanwhile
        current_size = QSize(wizard.size())
        if self._wizard_sizes.get(wizard) != current_size:
            self._wizard_sizes[wizard] = current_size
            center_on_screen(wizard, screen=wizard.screen())


def install_dialog_centering(app: QApplication) -> DialogCentering:
    """Starts centering the dialogs of `app`; owned by `app`."""
    return DialogCentering(app)
