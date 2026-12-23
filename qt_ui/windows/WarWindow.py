"""The War window: what a dynamic campaign's commanders need, plan and may not.

It lists the needs of a side's last pass in the order they were decided in, blue's,
and in debug mode red's too. A need's state is as of now: what its package does, or
why the pass refused it, unless the user has changed that since. The rows are drawn
again after each pass, at each snapshot, when the link's status changes, when flights
were removed from the mission, and when the window comes to the front.

The user pins needs, forbids targets and kinds (`game.war`), which count from the next
pass on; what is forbidden also cancels the commander's waiting packages for it at
once (`WarCommander.cancel_forbidden`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from functools import partial
from typing import Optional

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

import qt_ui.uiconstants as CONST
from game import Game
from game.ato.flight import Flight
from game.ato.package import Package
from game.companionlink.livestate import LiveStateContext
from game.companionlink.missionclock import dated_time
from game.theater import Player
from game.warcommander.limit import has_begun
from game.warcommander.needs import NeedKey, NeedKind
from game.warcommander.warstate import NeedStatus, Reason, SideWar, escort_name
from qt_ui.companionlinkcontroller import CompanionLinkController
from qt_ui.flightlauncher import FlightLauncher
from qt_ui.flightremover import FlightRemover
from qt_ui.models import GameModel
from qt_ui.warcommander import WarCommander

COLUMNS = {"Need": 130, "Target": 250, "State": 230, "Opens": 230, "Package": 250}

_KINDS = {
    NeedKind.AWACS: "AWACS",
    NeedKind.CAP: "CAP",
    NeedKind.CAS: "CAS",
    NeedKind.CONVOY: "Convoy",
    NeedKind.SHIPPING: "Shipping",
    NeedKind.DEAD: "DEAD",
    NeedKind.ARMOR: "Armor",
    NeedKind.RUNWAY: "Runway",
    NeedKind.STRIKE: "Strike",
    NeedKind.ANTISHIP: "Anti-ship",
}

#: The refusals that hold until the next pass, but for `BLOCKED` and `NO_ESCORT`.
_REFUSALS = {
    Reason.SHARE: "Share used up",
    Reason.QUEUE: "Queue full",
    Reason.TOO_BIG: "Over the limit",
    Reason.NO_AIRCRAFT: "No aircraft",
    Reason.PLAN_FAILED: "No route",
    Reason.NOT_ORDERED: "Not ordered",
}


class SidePanel(QWidget):
    """One side's needs and the user's say in them."""

    def __init__(
        self,
        player: Player,
        game_model: GameModel,
        commander: WarCommander,
        launcher: FlightLauncher,
        remover: FlightRemover,
    ) -> None:
        super().__init__()
        self.player = player
        self.side_name = player.name.lower()
        self.game_model = game_model
        self.commander = commander
        self.launcher = launcher
        self.remover = remover

        # The theme's disabled buttons are white on light grey.
        self.setStyleSheet(
            "QPushButton:disabled { color: #B7C0C6; background: #435466; }"
        )
        layout = QVBoxLayout()
        self.setLayout(layout)

        kinds_row = QHBoxLayout()
        layout.addLayout(kinds_row)
        kinds_row.addWidget(QLabel("The commander may plan:"))
        self.kind_boxes: dict[NeedKind, QCheckBox] = {}
        for kind, text in _KINDS.items():
            box = QCheckBox(text)
            # (PySide6 6.4's stub lacks the signal.)
            box.toggled.connect(  # type: ignore[attr-defined]
                partial(self.allow_kind, kind)
            )
            kinds_row.addWidget(box)
            self.kind_boxes[kind] = box
        kinds_row.addStretch()

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(list(COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        for column, width in enumerate(COLUMNS.values()):
            self.table.setColumnWidth(column, width)
        # (PySide6 6.4's stub lacks the signal.)
        self.table.itemSelectionChanged.connect(  # type: ignore[attr-defined]
            self.update_buttons
        )
        layout.addWidget(self.table)

        self.hint = QLabel()
        layout.addWidget(self.hint)

        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.pin_button = QPushButton("Pin")
        self.pin_button.setToolTip(
            "Plans the need first, before all that are not pinned. Pinned needs may "
            "take more than their share of the aircraft: many of them at a low limit "
            "leave none for the CAPs."
        )
        self.forbid_button = QPushButton("Forbid target")
        self.forbid_button.setToolTip(
            "Nothing is planned for the target any more, and the commander's packages "
            "that wait for it are cancelled. Those planned by hand stay."
        )
        self.clear_button = QPushButton("Clear")
        self.clear_button.setToolTip("Neither pinned nor forbidden any more")
        self.decide_button = QPushButton("Decide now")
        self.remove_button = QPushButton("Remove all")
        self.remove_button.setProperty("style", "btn-danger")
        self.remove_button.setToolTip(
            "Removes the side's launched flights from the running mission, without "
            "losses. Its commander plans new ones soon after, unless it is switched "
            "off."
        )
        for button, clicked in (
            (self.pin_button, self.pin),
            (self.forbid_button, self.forbid_target),
            (self.clear_button, self.clear),
            (None, None),
            (self.decide_button, self.decide_now),
            (self.remove_button, self.remove_all),
        ):
            if button is None or clicked is None:
                buttons.addStretch()
                continue
            # (PySide6 6.4's stub lacks the signal.)
            button.clicked.connect(clicked)  # type: ignore[attr-defined]
            buttons.addWidget(button)

        # The needs in the rows.
        self._shown: list[NeedKey] = []

    @property
    def game(self) -> Optional[Game]:
        """The dynamic campaign on screen, if there is one."""
        game = self.game_model.game
        return game if game is not None and game.dynamic_campaign else None

    @property
    def side(self) -> Optional[SideWar]:
        return self.game.war.side(self.player) if self.game is not None else None

    @property
    def selected_need(self) -> Optional[NeedKey]:
        rows = self.table.selectionModel().selectedRows()
        return self._shown[rows[0].row()] if rows else None

    def refresh(self) -> None:
        """Shows the side as it is now; the selected need stays selected."""
        selected = self.selected_need
        side = self.side
        statuses = side.statuses if side is not None else []
        names = {s.need.key: s.need.target.name for s in statuses}
        blocked = self.table.blockSignals(True)
        try:
            self._shown = [s.need.key for s in statuses]
            self.table.setRowCount(len(statuses))
            for row, status in enumerate(statuses):
                for column, text in enumerate(self._texts(status, names)):
                    item = QTableWidgetItem(text)
                    item.setToolTip(text)
                    self.table.setItem(row, column, item)
            # Only when it has moved: this also scrolls to it.
            if selected not in self._shown:
                self.table.clearSelection()
            elif selected != self.selected_need:
                self.table.selectRow(self._shown.index(selected))
        finally:
            self.table.blockSignals(blocked)

        for kind, box in self.kind_boxes.items():
            blocked = box.blockSignals(True)
            box.setChecked(side is not None and kind not in side.forbidden_kinds)
            box.blockSignals(blocked)
        self.update_buttons()

    def _texts(self, status: NeedStatus, names: dict[NeedKey, str]) -> list[str]:
        """The row of the need, `names` its pass's targets by need."""
        game, side = self.game, self.side
        assert game is not None and side is not None
        need = status.need
        package = status.package
        if package is not None and not (
            package.flights
            and any(p is package for p in game.coalition_for(self.player).ato.packages)
        ):
            package = None  # it has left the ATO since
        return [
            _KINDS[need.key.kind] + (" (pinned)" if need.key in side.pins else ""),
            need.target.name,
            (
                self._package_state(package)
                if package is not None
                else _open_state(status, side, names)
            ),
            _listed(need.opens, names),
            _describe(package) if package is not None else "",
        ]

    def _package_state(self, package: Package) -> str:
        if has_begun(package, self.launcher.busy_flights()):
            return "Flying" if package.flown else "Launched"
        return "Waiting" if package.standby_since is None else "Standby"

    def update_buttons(self) -> None:
        """Enables the buttons that would do something; the hint says why no pass
        runs now."""
        game, side, need = self.game, self.side, self.selected_need
        chosen = side is not None and need is not None
        pinned = side is not None and need in side.pins
        forbidden = (
            side is not None
            and need is not None
            and need.target in side.forbidden_targets
        )
        self.pin_button.setEnabled(chosen and not pinned)
        self.forbid_button.setEnabled(chosen and not forbidden)
        self.clear_button.setEnabled(pinned or forbidden)

        why_no_pass = self.commander.why_no_pass(self.player)
        self.hint.setText(
            f"No pass now: {why_no_pass}." if why_no_pass is not None else ""
        )
        self.hint.setVisible(why_no_pass is not None)
        debug = game is not None and game.settings.commander_debug
        self.decide_button.setVisible(debug)
        self.decide_button.setEnabled(why_no_pass is None)
        self.remove_button.setVisible(debug)
        self.remove_button.setEnabled(bool(self._removable()))

    def allow_kind(self, kind: NeedKind, allowed: bool) -> None:
        side = self.side
        if side is None:
            return
        if allowed:
            side.forbidden_kinds.discard(kind)
        else:
            side.forbidden_kinds.add(kind)
            self.commander.cancel_forbidden(self.player)
        self.refresh()

    def pin(self) -> None:
        side, need = self.side, self.selected_need
        if side is None or need is None:
            return
        if need not in side.pins:
            side.pins.append(need)
        self.refresh()

    def forbid_target(self) -> None:
        side, need = self.side, self.selected_need
        if side is None or need is None:
            return
        side.forbidden_targets.add(need.target)
        self.commander.cancel_forbidden(self.player)
        self.refresh()

    def clear(self) -> None:
        """Undoes Pin and Forbid target; a kind stays forbidden."""
        side, need = self.side, self.selected_need
        if side is None or need is None:
            return
        if need in side.pins:
            side.pins.remove(need)
        side.forbidden_targets.discard(need.target)
        self.refresh()

    def decide_now(self) -> None:
        self.commander.decide_now(self.player)
        self.refresh()

    def _removable(self) -> list[Flight]:
        """The side's flights that can be removed from the mission now."""
        if self.game is None:
            return []
        return [
            flight
            for package in self.game.coalition_for(self.player).ato.packages
            for flight in package.flights
            if self.remover.may_remove(flight)
        ]

    def remove_all(self) -> None:
        flights = self._removable()
        if flights:
            answer = QMessageBox.question(
                self,
                "Remove all",
                f"Remove all {len(flights)} {self.side_name} flights from the running "
                "mission?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.remover.remove_all(flights)
        self.refresh()


class WarWindow(QDialog):
    def __init__(
        self,
        game_model: GameModel,
        commander: WarCommander,
        launcher: FlightLauncher,
        remover: FlightRemover,
        link: CompanionLinkController,
    ) -> None:
        super().__init__()
        self.game_model = game_model
        self.setWindowTitle("War")
        self.setWindowIcon(CONST.ICONS["Missile"])
        self.setMinimumSize(800, 400)
        self.resize(1150, 650)

        self.panels = {
            player: SidePanel(player, game_model, commander, launcher, remover)
            for player in (Player.BLUE, Player.RED)
        }
        self.tabs = QTabWidget()
        self.tabs.addTab(self.panels[Player.BLUE], "Blue")
        self.tabs.addTab(self.panels[Player.RED], "Red")
        layout = QVBoxLayout()
        layout.addWidget(self.tabs)
        self.setLayout(layout)

        commander.passed.connect(self.refresh)
        link.snapshot_received.connect(self.refresh)
        link.status_changed.connect(self.refresh)
        remover.removed.connect(self.refresh)
        remover.many_refused.connect(self.refresh)

    def set_game(self) -> None:
        """Follows the game on screen; closes without a dynamic campaign."""
        game = self.game_model.game
        if game is None or not game.dynamic_campaign:
            self.close()
        self.refresh()

    def refresh(self, *_args: object) -> None:
        """Shows both sides as they are now, unless the window is closed."""
        if not self.isVisible():
            return
        game = self.game_model.game
        debug = game is not None and game.settings.commander_debug
        self.tabs.setTabVisible(1, debug)
        for panel in self.panels.values():
            panel.refresh()

    def event(self, event: QEvent) -> bool:
        # Shown, or in front again: the settings may have changed meanwhile.
        if event.type() in (QEvent.Type.Show, QEvent.Type.WindowActivate):
            self.refresh()
        return super().event(event)


def _open_state(status: NeedStatus, side: SideWar, names: dict[NeedKey, str]) -> str:
    """Why the need has no package. What the user forbids and how long a need waits
    are as of now, the other reasons as of the pass."""
    need = status.need
    if side.forbids(need.key):
        return "Forbidden"
    if status.reason is Reason.BLOCKED:
        return f"Blocked by {_listed(need.blocked_by, names)}"
    if status.reason is Reason.NO_ESCORT:
        return f"No {' or '.join(map(escort_name, status.missing))}"
    if status.reason in _REFUSALS:
        return _REFUSALS[status.reason]
    until = side.cooldowns.get(need.key)
    now = LiveStateContext.clock().now()
    if until is not None and (now is None or now < until):
        return f"Cooldown until {dated_time(until, now)}"
    return "Open"


def _listed(needs: Iterable[NeedKey], names: dict[NeedKey, str]) -> str:
    """The needs' targets, each once."""
    return ", ".join(dict.fromkeys(names[key] for key in needs if key in names))


def _describe(package: Package) -> str:
    """The package's time over target, when that is fixed, and its aircraft."""
    parts = []
    if package.need is None:
        parts.append("by hand")
    if package.standby_since is None:
        now = LiveStateContext.clock().now()
        parts.append(f"TOT {dated_time(package.time_over_target, now)}")
    aircraft: Counter[str] = Counter()
    for flight in package.flights:
        aircraft[str(flight.unit_type)] += flight.count
    parts += [f"{count} x {name}" for name, count in aircraft.items()]
    return ", ".join(parts)
