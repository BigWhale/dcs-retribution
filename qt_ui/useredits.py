"""Tells the user's edits of a commander's package from what others change.

A package that a dynamic campaign's commander planned is the user's once they edit
it (`PackageModel.edited_by_user`). A dialog has many ways to edit one, so what the
user can change (`edit_signature`) is taken when the dialog opens (`watch`) and
compared when it ends, however it ends.

Others change packages too, also while a dialog is open: a launch, a flight that
lands or is lost, a ship that moves the plans of its flights. Whatever does so runs
under `not_the_users`, and does not count.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QDialog

from game.warcommander.warstate import edit_signature

if TYPE_CHECKING:
    # Not at run time: it imports the launcher, which imports this.
    from qt_ui.models import PackageModel


class _Watch:
    """A package in an open dialog."""

    def __init__(self, model: PackageModel) -> None:
        self.model = model
        self.edited = False
        self.signature = edit_signature(model.package)

    def compare(self) -> None:
        """Notes what the user has changed since the signature was taken."""
        if edit_signature(self.model.package) != self.signature:
            self.edited = True


_watches: list[_Watch] = []
#: How many `not_the_users` are running, one inside the other.
_depth = 0


def watch(dialog: QDialog, model: PackageModel) -> None:
    """The dialog has opened on the package: one that is a commander's is handed
    over when it ends, if the user has edited it."""
    if model.package.need is None:
        return
    watched = _Watch(model)
    _watches.append(watched)
    # It holds no reference to the dialog, which may also be dropped unclosed.
    # (PySide6 6.4's stub lacks the signals.)
    dialog.finished.connect(partial(_end, watched))  # type: ignore[attr-defined]
    dialog.destroyed.connect(partial(_end, watched))  # type: ignore[attr-defined]


def _end(watched: _Watch, *_args: object) -> None:
    if watched not in _watches:
        return
    _watches.remove(watched)
    if not _depth:
        watched.compare()
    if watched.edited:
        watched.model.edited_by_user()


@contextmanager
def not_the_users() -> Iterator[None]:
    """What is changed inside is not the user's edit. One may run inside another."""
    global _depth
    if not _depth:
        for watched in _watches:
            watched.compare()
    _depth += 1
    try:
        yield
    finally:
        _depth -= 1
        if not _depth:
            for watched in _watches:
                watched.signature = edit_signature(watched.model.package)
