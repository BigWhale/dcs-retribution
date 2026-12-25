"""Dialogs for creating and editing ATO packages."""

import logging
from datetime import datetime
from functools import partial
from typing import Callable, Optional

from PySide6.QtCore import (
    QDate,
    QDateTime,
    QItemSelection,
    QTime,
    QTimer,
    Qt,
    Signal,
    SignalInstance,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QDateTimeEdit,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTimeEdit,
    QVBoxLayout,
    QLineEdit,
)

from game.ato.flight import Flight
from game.ato.flightplans.planningerror import PlanningError
from game.ato.airtaaskingorder import AirTaskingOrder
from game.ato.package import Package
from game.ato.packageschedule import keep_start, package_start_time, start_asap
from game.game import Game
from game.radio.radios import RadioFrequency
from game.server import EventStream
from game.sim import GameUpdateEvents
from game.theater.missiontarget import MissionTarget
from qt_ui.flightlauncher import FlightLauncher, flight_locked, package_locked
from qt_ui.models import GameModel, PackageModel
from qt_ui.uiconstants import EVENT_ICONS
from qt_ui.widgets.QFrequencyWidget import QFrequencyWidget
from qt_ui.widgets.ato import QFlightList
from qt_ui.windows.QRadioFrequencyDialog import QRadioFrequencyDialog
from qt_ui.windows.mission.QAutoCreateDialog import QAutoCreateDialog
from qt_ui.windows.mission.flight.QFlightCreator import QFlightCreator

#: How often a dynamic campaign's dialog with ASAP ticked shows the times as of
#: now again (the fields show minutes).
ASAP_REFRESH_MS = 5_000


class QPackageDialog(QDialog):
    """Base package management dialog.

    The dialogs for creating a new package and editing an existing dialog are
    very similar, and this implements the shared behavior.
    """

    #: Emitted when a change is made to the package.
    package_changed = Signal()

    def __init__(self, game_model: GameModel, model: PackageModel, parent=None) -> None:
        super().__init__(parent)
        self.game_model = game_model
        self.package_model = model
        self.add_flight_dialog: Optional[QFlightCreator] = None

        self.setMinimumSize(1000, 440)
        self.setWindowTitle(
            f"Mission Package: {self.package_model.mission_target.name}"
        )
        self.setWindowIcon(EVENT_ICONS["strike"])

        self.layout = QVBoxLayout()

        self.summary_row = QHBoxLayout()
        self.layout.addLayout(self.summary_row)

        self.package_type_column = QVBoxLayout()
        self.summary_row.addLayout(self.package_type_column)

        package_type_row = QHBoxLayout()
        self.package_type_label = QLabel("Package Type:")
        self.package_type_text = QLabel(self.package_model.description)
        # noinspection PyUnresolvedReferences
        self.package_changed.connect(self.on_package_changed)
        package_type_row.addWidget(self.package_type_label)
        package_type_row.addWidget(self.package_type_text)
        self.package_type_column.addLayout(package_type_row)

        self.summary_row.addStretch(1)

        self.package_name_column = QHBoxLayout()
        self.summary_row.addLayout(self.package_name_column)
        self.package_name_label = QLabel("Package Name:")
        self.package_name_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.package_name_text = QLineEdit(self.package_model.package.custom_name)
        self.package_name_text.textChanged.connect(self.on_change_name)
        self.package_name_column.addWidget(self.package_name_label)
        self.package_name_column.addWidget(self.package_name_text)

        self.summary_row.addStretch(1)

        self.tot_column = QHBoxLayout()
        self.summary_row.addLayout(self.tot_column)

        # A dynamic campaign plans against the live mission's clock: a Start
        # time and a TOT, each with its date, moved together.
        self.dynamic = self.package_model.dynamic_campaign
        if self.dynamic:
            self.start_label = QLabel("Start time:")
            self.tot_column.addWidget(self.start_label)
            self.start_edit = self.date_time_edit(self.on_start_edited)
            self.start_edit.setToolTip("When the package's first flight starts")
            self.tot_column.addWidget(self.start_edit)

        self.tot_label = QLabel("Time Over Target:")
        self.tot_column.addWidget(self.tot_label)

        if self.dynamic:
            self.tot_edit = self.date_time_edit(self.on_tot_edited)
            self.tot_edit.setToolTip("Package TOT")
            self.tot_column.addWidget(self.tot_edit)
        else:
            self.tot_spinner = QTimeEdit(self.tot_qtime())
            self.tot_spinner.setMinimumTime(QTime(0, 0))
            self.tot_spinner.setDisplayFormat("hh:mm:ss")
            self.tot_spinner.timeChanged.connect(self.save_tot)
            self.tot_spinner.setToolTip("Package TOT relative to mission TOT")
            self.tot_spinner.setEnabled(
                not self.package_model.package.auto_asap
                and self.package_model.package.all_flights_waiting_for_start()
            )
            self.tot_column.addWidget(self.tot_spinner)

        self.auto_asap = QCheckBox("ASAP")
        self.auto_asap.setToolTip(
            "Sets the package TOT to the earliest time that all flights can "
            "arrive at the target."
        )
        self.auto_asap.setChecked(self.package_model.package.auto_asap)
        self.auto_asap.setEnabled(
            self.package_model.package.all_flights_waiting_for_start()
        )
        self.auto_asap.toggled.connect(self.set_asap)
        self.tot_column.addWidget(self.auto_asap)

        self.tot_help_label = QLabel(
            '<a href="https://github.com/dcs-retribution/dcs-retribution/wiki/Mission-planning"><span style="color:#FFFFFF;">Help</span></a>'
        )
        self.tot_help_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.tot_help_label.setOpenExternalLinks(True)
        self.tot_column.addWidget(self.tot_help_label)

        if self.dynamic:
            # With ASAP the fields show the times as of now from the start: a
            # new package's TOT is a placeholder until it is worked out.
            if self.package_model.package.auto_asap:
                self.package_model.update_tot()
            self.update_times()

        self.package_view = QFlightList(self.game_model, self.package_model)
        self.package_view.selectionModel().selectionChanged.connect(
            self.on_selection_changed
        )
        self.layout.addWidget(self.package_view)

        self.button_layout = QHBoxLayout()
        self.layout.addLayout(self.button_layout)

        self.add_flight_button = QPushButton("Add Flight")
        self.add_flight_button.clicked.connect(self.on_add_flight)
        self.button_layout.addWidget(self.add_flight_button)

        self.delete_flight_button = QPushButton("Delete Selected")
        self.delete_flight_button.setProperty("style", "btn-danger")
        self.delete_flight_button.clicked.connect(self.on_delete_flight)
        self.button_layout.addWidget(self.delete_flight_button)
        self.has_selection = model.rowCount() > 0
        self.update_delete_buttons()

        self.auto_create_button = QPushButton("Auto Create")
        self.auto_create_button.setDisabled(len(list(self.package_model.flights)) > 0)
        self.auto_create_button.clicked.connect(self.on_auto_create)
        self.button_layout.addWidget(self.auto_create_button)

        self.button_layout.addStretch()

        self.freq_widget = QFrequencyWidget(self.package_model.package, game_model)
        self.button_layout.addWidget(self.freq_widget)

        self.button_layout.addStretch()

        self.setLayout(self.layout)

        self.package_model.tot_changed.connect(self.update_tot)

        self.accepted.connect(self.on_save)
        self.finished.connect(self.on_close)
        self.rejected.connect(self.on_cancel)

        if self.dynamic:
            # The mission clock runs on: a ticked ASAP keeps showing the
            # times as of now while the dialog is open.
            self.asap_timer = QTimer(self)
            self.asap_timer.setInterval(ASAP_REFRESH_MS)
            # (PySide6 6.4's stub lacks the signals.)
            self.asap_timer.timeout.connect(self.refresh_asap)  # type: ignore[attr-defined]
            self.finished.connect(self.asap_timer.stop)  # type: ignore[attr-defined]
            self.asap_timer.start()

        # A dynamic campaign's flight in flight or on its way there can be
        # neither deleted nor edited here, nor its package deleted. A flight
        # on its way locks the package's times.
        self.launcher_slots: list[tuple[SignalInstance, Callable[..., None]]] = []
        launcher = FlightLauncher.current()
        if launcher is not None:
            slots: list[Callable[..., None]] = [self.update_delete_buttons]
            if self.dynamic:
                slots.append(self.on_launch_changed)
            for signal in (
                launcher.launch_started,
                launcher.launched,
                launcher.launch_failed,
                launcher.made_way,
            ):
                for slot in slots:
                    signal.connect(slot)
                    self.launcher_slots.append((signal, slot))
            # A finished dialog is never shown again, but lives on (a new
            # package dialog with its window): its list may hold a flight its
            # package no longer has (the new package dialog's model is its
            # own, told nothing of the ATO's changes).
            # (PySide6 6.4's stub lacks the signal.)
            self.finished.connect(self.unfollow_launcher)  # type: ignore[attr-defined]

    @property
    def game(self) -> Game:
        return self.game_model.game

    def tot_qtime(self) -> QTime:
        tot = self.package_model.package.time_over_target
        return QTime(tot.hour, tot.minute, tot.second)

    def on_cancel(self) -> None:
        pass

    def on_close(self, _result) -> None:
        EventStream.put_nowait(
            GameUpdateEvents().update_flights_in_package(self.package_model.package)
        )

    def on_save(self) -> None:
        # TODO: Cache package start state and only update if valid
        if not self.package_valid():
            return
        if self.dynamic:
            # ASAP starts the package now, once: its later flights keep their
            # times. A package with a flight in the live mission keeps its TOT.
            package = self.package_model.package
            if package.auto_asap:
                if self.package_model.locked:
                    package.auto_asap = False
                else:
                    start_asap(package, self.package_model.now())
                self.package_model.update_tot()
            return
        self.save_tot()

    def save_tot(self) -> None:
        # TODO: This is going to break horribly around midnight.
        time = self.tot_spinner.time()
        self.package_model.set_tot(
            self.package_model.package.time_over_target.replace(
                hour=time.hour(), minute=time.minute(), second=time.second()
            )
        )

    def set_asap(self, checked: bool) -> None:
        self.package_model.set_asap(checked)
        if self.dynamic:
            # The model's tot_changed has shown the times and their state.
            return
        self.tot_spinner.setEnabled(not self.package_model.package.auto_asap)
        self.update_tot()

    def update_tot(self) -> None:
        if self.dynamic:
            self.update_times()
            return
        self.tot_spinner.setTime(self.tot_qtime())

    def date_time_edit(self, on_edited: Callable[[QDateTime], None]) -> QDateTimeEdit:
        """A dynamic campaign's time field: date and time, in mission time."""
        edit = QDateTimeEdit()
        # The theme greys it out when disabled (style-dcs.css).
        edit.setProperty("style", "campaign-time")
        edit.setTimeSpec(Qt.TimeSpec.UTC)
        edit.setDisplayFormat("dd MMM HH:mm")
        # Only a finished edit counts: no half-typed time moves the package.
        edit.setKeyboardTracking(False)
        # (PySide6 6.4's stub lacks the signal.)
        edit.dateTimeChanged.connect(on_edited)  # type: ignore[attr-defined]
        return edit

    def update_times(self) -> None:
        """Shows a dynamic campaign's Start time and TOT, signals blocked so
        the refresh is never taken for an edit.

        Each field's floor is the campaign's current time, or the time shown
        if that is earlier: a package already in the past is not moved until
        the user edits it. A package with a flight in the live mission or on
        its way there keeps its times: the fields and ASAP are disabled. The
        ASAP box shows the package's ASAP (an auto created package has it).
        """
        package = self.package_model.package
        now = self.package_model.now()
        movable = (
            package.all_flights_waiting_for_start() and not self.package_model.locked
        )
        editable = movable and not package.auto_asap
        blocked = self.auto_asap.blockSignals(True)
        try:
            self.auto_asap.setChecked(package.auto_asap)
        finally:
            self.auto_asap.blockSignals(blocked)
        self.auto_asap.setEnabled(movable)
        show_time(self.tot_edit, package.time_over_target, now)
        self.tot_edit.setEnabled(editable)
        start = package_start_time(package)
        if start is None:
            show_empty(self.start_edit)
            self.start_edit.setEnabled(False)
        else:
            show_time(self.start_edit, start, now)
            self.start_edit.setEnabled(editable)

    def refresh_asap(self) -> None:
        """A ticked ASAP's times, worked out again from the clock's now."""
        package = self.package_model.package
        if package.auto_asap and package.all_flights_waiting_for_start():
            self.package_model.update_tot()

    def unfollow_launcher(self, *_args: object) -> None:
        """The dialog finished: the launcher's signals no longer reach it."""
        for signal, slot in self.launcher_slots:
            signal.disconnect(slot)
        self.launcher_slots = []

    def on_launch_changed(self, flight: Flight, *_args: object) -> None:
        """A launch of this package's flight began or ended: its times locked
        or not (a lock ends a ticked ASAP)."""
        if flight in self.package_model.package.flights:
            self.package_model.update_tot()

    def on_start_edited(self, value: QDateTime) -> None:
        start = python_time(value)
        if start == shown(package_start_time(self.package_model.package)):
            return
        self.package_model.set_start(start)

    def on_tot_edited(self, value: QDateTime) -> None:
        tot = python_time(value)
        if tot == shown(self.package_model.package.time_over_target):
            return
        self.package_model.set_tot(tot)

    def on_selection_changed(
        self, selected: QItemSelection, _deselected: QItemSelection
    ) -> None:
        """Updates the state of the delete button."""
        self.has_selection = not selected.empty()
        self.update_delete_buttons()

    def update_delete_buttons(self, *_args: object) -> None:
        """Delete Selected only for a selection that is not a flight in flight
        nor on its way there."""
        flight = self.package_view.selected_item
        locked = flight is not None and flight_locked(flight)
        self.delete_flight_button.setEnabled(self.has_selection and not locked)

    def on_add_flight(self) -> None:
        """Opens the new flight dialog."""
        self.add_flight_dialog = QFlightCreator(
            self.game,
            self.package_model.package,
            is_ownfor=self.game_model.is_ownfor,
            parent=self.window(),
        )
        self.add_flight_dialog.created.connect(self.add_flight)
        self.add_flight_dialog.show()

    def add_flight(self, flight: Flight) -> None:
        """Adds the new flight to the package."""
        # A dynamic campaign's package keeps its Start time, and one with a
        # flight in the live mission its TOT.
        start = (
            package_start_time(self.package_model.package)
            if self.dynamic and not self.package_model.locked
            else None
        )
        self.package_model.add_flight(flight)
        try:
            flight.recreate_flight_plan()
            if self.dynamic:
                keep_start(self.package_model.package, start)
            self.package_model.update_tot()
            EventStream.put_nowait(GameUpdateEvents().new_flight(flight))
        except PlanningError as ex:
            self.package_model.delete_flight(flight)
            logging.exception("Could not create flight")
            QMessageBox.critical(
                self, "Could not create flight", str(ex), QMessageBox.StandardButton.Ok
            )
        self.auto_create_button.setDisabled(True)
        # noinspection PyUnresolvedReferences
        self.package_changed.emit()

    def on_delete_flight(self) -> None:
        """Removes the selected flight from the package."""
        flight = self.package_view.selected_item
        if flight is None:
            logging.error(f"Cannot delete flight when no flight is selected.")
            return
        if flight_locked(flight):
            return
        self.package_model.cancel_or_abort_flight(flight)
        if len(list(self.package_model.flights)) == 0:
            self.auto_create_button.setDisabled(False)
        # noinspection PyUnresolvedReferences
        self.package_changed.emit()

    def on_auto_create(self) -> None:
        """Opens the new flight dialog."""
        auto_create_dialog = QAutoCreateDialog(
            self.game,
            self.package_model,
            self.game_model.is_ownfor,
            parent=self.window(),
        )
        if auto_create_dialog.exec_() == QDialog.DialogCode.Accepted:
            for f in self.package_model.package.flights:
                EventStream.put_nowait(GameUpdateEvents().new_flight(f))
            self.package_model.update_tot()
            self.package_changed.emit()
            self.auto_create_button.setDisabled(True)

    def on_change_name(self) -> None:
        self.package_model.package.custom_name = self.package_name_text.text()

    def on_open_radio(self) -> None:
        self.package_frequency_dialog = QRadioFrequencyDialog(
            parent=self.window(), container=self.package_model.package
        )
        self.package_frequency_dialog.accepted.connect(self.assign_frequency)
        self.package_frequency_dialog.show()

    def assign_frequency(self):
        hz = round(self.package_frequency_dialog.frequency_input.value() * 10**6)
        self.package_model.package.frequency = RadioFrequency(hertz=hz)
        self.package_changed.emit()

    def on_package_changed(self):
        self.package_type_text.setText(self.package_model.description)
        self.freq_widget.check_freq()

    def on_reset_radio(self):
        self.package_model.package.frequency = None
        self.package_freq_text.setText("AUTO")

    def package_valid(self) -> bool:
        """Validates the package before saving.

        Returns:
            True if the package is valid, False otherwise.
        """
        # Validate the package has more than just escort flights but allow empty packages
        if len(self.package_model.package.flights) == 0:
            return True
        # A dynamic campaign's package with a flight in flight or on its way
        # there stays as it is: its flights cannot be deleted.
        if package_locked(self.package_model.package):
            return True
        if any(
            flight.flight_type.name not in {"ESCORT", "SEAD_ESCORT"}
            for flight in self.package_model.package.flights
        ):
            return True
        else:
            for flight in list(self.package_model.package.flights):
                self.package_model.cancel_or_abort_flight(flight)
            QMessageBox.critical(
                self,
                "Invalid Package",
                "Package cannot contain only escort flights.",
                QMessageBox.StandardButton.Ok,
            )
            return False


class QNewPackageDialog(QPackageDialog):
    """Dialog window for creating a new package.

    New packages do not affect the ATO model until they are saved.
    """

    def __init__(
        self, game_model: GameModel, target: MissionTarget, parent=None
    ) -> None:
        super().__init__(
            game_model,
            PackageModel(
                Package(target, game_model.game.db.flights, auto_asap=True), game_model
            ),
            parent=parent,
        )
        self.ato_model = (
            game_model.ato_model if game_model.is_ownfor else game_model.red_ato_model
        )

        # In the *new* package dialog, a package has been created and may have aircraft
        # assigned to it, but it is not a part of the ATO until the user saves it.
        #
        # Other actions (modifying settings, closing some other dialogs like the base
        # menu) can cause a Game update which will forcibly close this window without
        # either accepting or rejecting it, so we neither save the package nor release
        # any allocated units.
        #
        # While it would be preferable to be able to update this dialog as needed in the
        # event of game updates, the quick fix is to just not allow interaction with
        # other UI elements until the new package has either been finalized or canceled.
        self.setModal(True)

        self.save_button = QPushButton("Save")
        self.save_button.setProperty("style", "start-button")
        self.save_button.clicked.connect(self.accept)
        self.button_layout.addWidget(self.save_button)

    def on_save(self) -> None:
        """Saves the created package.

        Empty packages may be created. They can be modified later, and will have
        no effect if empty when the mission is generated.
        """
        if not super().package_valid():
            return
        super().on_save()
        self.ato_model.add_package(self.package_model.package)

    def on_cancel(self) -> None:
        super().on_cancel()
        for flight in list(self.package_model.package.flights):
            self.package_model.cancel_or_abort_flight(flight)


class QEditPackageDialog(QPackageDialog):
    """Dialog window for editing an existing package.

    Changes to existing packages occur immediately.
    """

    def __init__(self, gm: GameModel, package: PackageModel) -> None:
        super().__init__(gm, package)
        self.ato_model = gm.ato_model if gm.is_ownfor else gm.red_ato_model

        self.delete_button = QPushButton("Delete package")
        self.delete_button.setProperty("style", "btn-danger")
        self.delete_button.clicked.connect(self.on_delete)
        self.button_layout.addWidget(self.delete_button)
        self.update_delete_buttons()

        self.done_button = QPushButton("Done")
        self.done_button.setProperty("style", "start-button")
        self.done_button.clicked.connect(self.accept)
        self.button_layout.addWidget(self.done_button)

        if self.dynamic:
            # However the dialog ends (Done, its close button, a forced close,
            # or its window dropped unclosed), a ticked ASAP starts the
            # package now: no ASAP is left on it to slide its TOT later.
            settle = partial(settle_asap, self.package_model, self.ato_model.ato)
            # (PySide6 6.4's stub lacks the signals.)
            self.finished.connect(settle)  # type: ignore[attr-defined]
            self.destroyed.connect(settle)  # type: ignore[attr-defined]

    def update_delete_buttons(self, *_args: object) -> None:
        """Delete package only while no flight of it is in flight or on its
        way there."""
        super().update_delete_buttons()
        if hasattr(self, "delete_button"):
            self.delete_button.setEnabled(
                not package_locked(self.package_model.package)
            )

    def on_delete(self) -> None:
        """Removes the viewed package from the ATO."""
        if package_locked(self.package_model.package):
            return
        # The ATO model returns inventory for us when deleting a package.
        self.ato_model.cancel_or_abort_package(self.package_model.package)
        self.close()


def qt_time(t: datetime) -> QDateTime:
    """A mission time for a time field; UTC so no local DST shifts it."""
    return QDateTime(
        QDate(t.year, t.month, t.day),
        QTime(t.hour, t.minute, t.second),
        Qt.TimeSpec.UTC,
    )


def python_time(value: QDateTime) -> datetime:
    date, time = value.date(), value.time()
    return datetime(
        date.year(), date.month(), date.day(), time.hour(), time.minute(), time.second()
    )


def shown(t: Optional[datetime]) -> Optional[datetime]:
    """`t` as a time field holds it, to the second: a finished edit that
    changed nothing is not taken for a move."""
    return None if t is None else t.replace(microsecond=0)


def show_time(edit: QDateTimeEdit, t: datetime, now: datetime) -> None:
    """Shows `t` in a time field, its floor now or `t` if earlier."""
    blocked = edit.blockSignals(True)
    try:
        edit.setSpecialValueText("")
        edit.setMinimumDateTime(qt_time(min(t, now)))
        edit.setDateTime(qt_time(t))
    finally:
        edit.blockSignals(blocked)


def show_empty(edit: QDateTimeEdit) -> None:
    """Shows a time field with no time."""
    blocked = edit.blockSignals(True)
    try:
        # A spin box shows its special value text at its minimum.
        edit.setSpecialValueText(" ")
        edit.setDateTime(edit.minimumDateTime())
    finally:
        edit.blockSignals(blocked)


def settle_asap(model: PackageModel, ato: AirTaskingOrder, *_args: object) -> None:
    """A dynamic campaign's package left with ASAP ticked starts now, once.

    Holds no reference to the dialog: it also runs as the dialog is destroyed.
    The redraw waits for the event loop, after any dialog being destroyed is
    gone.
    """
    package = model.package
    if not package.auto_asap or package not in ato.packages:
        return
    if model.locked:
        # A flight of it is in the live mission: its TOT stays.
        package.auto_asap = False
        return
    start_asap(package, model.now())
    QTimer.singleShot(0, lambda: model.update_tot())
