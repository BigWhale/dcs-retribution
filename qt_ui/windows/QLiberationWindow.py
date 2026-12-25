import logging
import traceback
import webbrowser
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QIcon, QAction, QGuiApplication, QActionGroup
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMainWindow,
    QMessageBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

import qt_ui.uiconstants as CONST
from game import Game, VERSION, persistency, Migrator
from game.ato import Flight
from game.companionlink.linkstatus import LinkStatus
from game.debriefing import Debriefing
from game.game import TurnState
from game.layout import LAYOUTS
from game.server import EventStream, GameContext
from game.server.dependencies import QtCallbacks, QtContext
from game.theater import ControlPoint, MissionTarget, TheaterGroundObject
from game.theater.controlpoint import motorpools_inside_capture_zone
from qt_ui import liberation_install
from qt_ui.campaignmission import CampaignMission
from qt_ui.commandwatch import CommandWatch
from qt_ui.companionlinkcontroller import CompanionLinkController
from qt_ui.companionmenu import CompanionMenu
from qt_ui.dialogs import Dialog
from qt_ui import dynamicautosave
from qt_ui.dynamicautosave import DynamicAutosave, wait_while
from qt_ui.flightlauncher import FlightLauncher
from qt_ui.flightremover import FlightRemover
from qt_ui.livelosses import LiveLosses
from qt_ui.models import GameModel
from qt_ui.simcontroller import SimController
from qt_ui.uiconstants import URLS
from qt_ui.uiflags import UiFlags
from qt_ui.uncaughtexceptionhandler import UncaughtExceptionHandler
from qt_ui.warcommander import WarCommander, switched_on
from qt_ui.widgets.QTopPanel import QTopPanel, TopPanelScroller
from qt_ui.widgets.ato import QAirTaskingOrderPanel
from qt_ui.widgets.map.QLiberationMap import QLiberationMap
from qt_ui.windows.GameUpdateSignal import GameUpdateSignal
from qt_ui.windows.QDebriefingWindow import QDebriefingWindow
from qt_ui.windows.WarWindow import WarWindow
from qt_ui.windows.basemenu.QBaseMenu2 import QBaseMenu2
from qt_ui.windows.groundobject.QGroundObjectMenu import QGroundObjectMenu
from qt_ui.windows.infos.QInfoPanel import QInfoPanel
from qt_ui.windows.logs.QLogsWindow import QLogsWindow
from qt_ui.windows.newgame.QNewGameWizard import NewGameWizard
from qt_ui.windows.notes.QNotesWindow import QNotesWindow
from qt_ui.windows.preferences.QLiberationPreferencesWindow import (
    QLiberationPreferencesWindow,
)
from qt_ui.windows.settings.QSettingsWindow import QSettingsWindow
from qt_ui.windows.stats.QStatsWindow import QStatsWindow

#: The most refused removals that one message lists.
REFUSALS_SHOWN = 10


class QLiberationWindow(QMainWindow):
    new_package_signal = Signal(MissionTarget)
    tgo_info_signal = Signal(TheaterGroundObject)
    control_point_info_signal = Signal(ControlPoint)
    select_flight_signal = Signal(Flight)
    deselect_flight_signal = Signal()
    flight_edited_signal = Signal(Flight)

    def __init__(self, game: Game | None, ui_flags: UiFlags) -> None:
        super().__init__()

        self._uncaught_exception_handler = UncaughtExceptionHandler(self)

        self.game = game
        self.sim_controller = SimController(self.game)
        self.sim_controller.sim_update.connect(EventStream.put_nowait)
        self.game_model = GameModel(game, self.sim_controller)
        GameContext.set_model(self.game_model)
        self.new_package_signal.connect(
            lambda target: Dialog.open_new_package_dialog(target, self)
        )
        self.tgo_info_signal.connect(self.open_tgo_info_dialog)
        self.control_point_info_signal.connect(self.open_control_point_info_dialog)
        self.select_flight_signal.connect(self.on_select_flight)
        self.deselect_flight_signal.connect(self.on_deselect_flight)
        self.flight_edited_signal.connect(self.on_flight_edited)
        QtContext.set_callbacks(
            QtCallbacks(
                lambda target: self.new_package_signal.emit(target),
                lambda tgo: self.tgo_info_signal.emit(tgo),
                lambda cp: self.control_point_info_signal.emit(cp),
                lambda flight: self.select_flight_signal.emit(flight),
                lambda: self.deselect_flight_signal.emit(),
                lambda flight: self.flight_edited_signal.emit(flight),
            )
        )
        Dialog.set_game(self.game_model)
        self.companion_link = CompanionLinkController(self)
        self.flight_launcher = FlightLauncher(self.companion_link, self)
        self.flight_launcher.launch_failed.connect(self.on_launch_failed)
        self.live_losses = LiveLosses(self.companion_link, self)
        self.flight_remover = FlightRemover(self.live_losses, self)
        self.flight_remover.refused.connect(self.on_removal_refused)
        self.flight_remover.many_refused.connect(self.on_many_removals_refused)
        # A dynamic campaign's overdue flights are deleted, not launched late.
        self.flight_launcher.overdue.connect(self.live_losses.delete_overdue)
        # Red and blue plan by themselves in a dynamic campaign.
        self.war_commander = WarCommander(
            self.flight_launcher, self.live_losses, self.flight_remover, self
        )
        # Made when it is first opened.
        self.war_window: Optional[WarWindow] = None
        self.dynamic_autosave = DynamicAutosave(
            self.companion_link,
            lambda: self.flight_launcher.launching
            or self.flight_remover.removing
            or self.war_commander.redirector.busy,
            self,
        )
        # A dynamic campaign is autosaved after each launch, removal and redirect: a
        # save from before a removal would hold a flight the mission has not.
        self.flight_launcher.launched.connect(self.dynamic_autosave.autosave_now)
        self.flight_launcher.made_way.connect(self.dynamic_autosave.autosave_now)
        self.live_losses.removed_flight_left.connect(self.dynamic_autosave.autosave_now)
        self.war_commander.redirector.seen.connect(self.dynamic_autosave.autosave_now)
        # A dynamic campaign's Begin and Continue, and whether the companion's
        # command port answers for them.
        self.campaign_mission = CampaignMission(
            self.game_model,
            self.sim_controller,
            self.companion_link,
            self,
            redirecting=lambda: self.war_commander.redirector.busy,
        )
        self.command_watch = CommandWatch(self)
        self.ato_panel = QAirTaskingOrderPanel(
            self.game_model, self.flight_launcher, self.flight_remover
        )
        # Each snapshot moves the mission clock: the lists' times are dated
        # against it.
        self.companion_link.snapshot_received.connect(self.ato_panel.on_launch_changed)
        self.info_panel = QInfoPanel(self.game)
        self.liberation_map = QLiberationMap(
            self.game_model, ui_flags.dev_ui_webserver, self
        )

        self.setGeometry(300, 100, 270, 100)
        self.updateWindowTitle()
        self.setWindowIcon(QIcon("./resources/icon.png"))
        self.statusBar().showMessage("Ready")

        self.initUi(ui_flags)
        self.initActions()
        self.initToolbar()
        self.initMenuBar()
        self.connectSignals()

        # Default to maximized on the main display if we don't have any persistent
        # configuration.
        screen = QGuiApplication.primaryScreen().availableSize()
        self.setGeometry(0, 0, screen.width(), screen.height())
        self.setWindowState(Qt.WindowState.WindowMaximized)

        # But override it with the saved configuration if it exists.
        self._restore_window_geometry()

        if self.game is None:
            last_save_file = liberation_install.get_last_save_file()
            if last_save_file:
                logging.info("Loading last saved game : " + str(last_save_file))
                game = persistency.load_game(last_save_file)
                game = self.migrate_game(game, last_save_file)
                self.onGameGenerated(game)
                self.updateWindowTitle(last_save_file if game else None)
            else:
                logging.info("No existing save game")
        else:
            self.onGameGenerated(self.game)

    def initUi(self, ui_flags: UiFlags) -> None:
        hbox = QSplitter(Qt.Orientation.Horizontal)
        vbox = QSplitter(Qt.Orientation.Vertical)
        hbox.addWidget(self.ato_panel)
        hbox.addWidget(vbox)
        vbox.addWidget(self.liberation_map)
        vbox.addWidget(self.info_panel)

        # Will make the ATO sidebar as small as necessary to fit the content. In
        # practice this means it is sized by the hints in the panel.
        hbox.setSizes([1, 10000000])
        vbox.setSizes([600, 100])

        self.top_panel = QTopPanel(
            self.game_model, self.sim_controller, ui_flags, self.companion_link
        )
        vbox = QVBoxLayout()
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.addWidget(TopPanelScroller(self.top_panel))
        vbox.addWidget(hbox)

        central_widget = QWidget()
        central_widget.setLayout(vbox)
        self.setCentralWidget(central_widget)

    def connectSignals(self):
        GameUpdateSignal.get_instance().gameupdated.connect(self.setGame)
        self.command_watch.changed.connect(self.update_campaign_actions)
        self.campaign_mission.changed.connect(self.update_campaign_actions)
        GameUpdateSignal.get_instance().debriefingReceived.connect(self.onDebriefing)
        GameUpdateSignal.get_instance().game_state_changed.connect(self.onEndGame)

    def initActions(self):
        self.newGameAction = QAction("&New Game", self)
        self.newGameAction.setIcon(QIcon(CONST.ICONS["New"]))
        self.newGameAction.triggered.connect(self.newGame)
        self.newGameAction.setShortcut("CTRL+N")

        self.openAction = QAction("&Open", self)
        self.openAction.setIcon(QIcon(CONST.ICONS["Open"]))
        self.openAction.triggered.connect(self.openFile)
        self.openAction.setShortcut("CTRL+O")

        self.saveGameAction = QAction("&Save", self)
        self.saveGameAction.setIcon(QIcon(CONST.ICONS["Save"]))
        self.saveGameAction.triggered.connect(self.saveGame)
        self.saveGameAction.setShortcut("CTRL+S")

        self.saveAsAction = QAction("Save &As", self)
        self.saveAsAction.setIcon(QIcon(CONST.ICONS["Save"]))
        self.saveAsAction.triggered.connect(self.saveGameAs)
        self.saveAsAction.setShortcut("CTRL+A")

        self.showAboutDialogAction = QAction("&About DCS Retribution", self)
        self.showAboutDialogAction.setIcon(QIcon.fromTheme("help-about"))
        self.showAboutDialogAction.triggered.connect(self.showAboutDialog)

        self.showLiberationPrefDialogAction = QAction("&Preferences", self)
        self.showLiberationPrefDialogAction.setIcon(QIcon.fromTheme("help-about"))
        self.showLiberationPrefDialogAction.triggered.connect(self.showLiberationDialog)

        self.openDiscordAction = QAction("&Discord Server", self)
        self.openDiscordAction.setIcon(CONST.ICONS["Discord"])
        self.openDiscordAction.triggered.connect(
            lambda: webbrowser.open_new_tab(
                "https://" + "discord.gg" + "/" + "b4x34Bg" + "4We"
            )
        )

        self.openGithubAction = QAction("&Github Repo", self)
        self.openGithubAction.setIcon(CONST.ICONS["Github"])
        self.openGithubAction.triggered.connect(
            lambda: webbrowser.open_new_tab(URLS["Repository"])
        )

        self.ukraineAction = QAction("&Ukraine", self)
        self.ukraineAction.setIcon(CONST.ICONS["Ukraine"])
        self.ukraineAction.triggered.connect(
            lambda: webbrowser.open_new_tab("https://shdwp.github.io/ukraine/")
        )

        # A dynamic campaign's, shown by `update_campaign_actions`.
        self.beginAction = QAction("Begin", self)
        self.beginAction.setIcon(CONST.ICONS["Begin"])
        self.beginAction.triggered.connect(self.campaign_mission.begin)

        self.continueAction = QAction("Continue", self)
        self.continueAction.setIcon(CONST.ICONS["Continue"])
        self.continueAction.triggered.connect(self.campaign_mission.continue_)

        self.warAction = QAction("War", self)
        self.warAction.setIcon(CONST.ICONS["Missile"])
        self.warAction.setToolTip("What the commanders plan, and what they may not")
        # (PySide6 6.4's stub lacks the signal.)
        self.warAction.triggered.connect(  # type: ignore[attr-defined]
            self.show_war_window
        )

        self.openLogsAction = QAction("Show &logs", self)
        self.openLogsAction.triggered.connect(self.showLogsDialog)

        self.openSettingsAction = QAction("Settings", self)
        self.openSettingsAction.setIcon(CONST.ICONS["Settings"])
        self.openSettingsAction.triggered.connect(self.showSettingsDialog)

        self.openStatsAction = QAction("Stats", self)
        self.openStatsAction.setIcon(CONST.ICONS["Statistics"])
        self.openStatsAction.triggered.connect(self.showStatsDialog)

        self.openNotesAction = QAction("Notes", self)
        self.openNotesAction.setIcon(CONST.ICONS["Notes"])
        self.openNotesAction.triggered.connect(self.showNotesDialog)

        self.importTemplatesAction = QAction("Import Layouts", self)
        self.importTemplatesAction.triggered.connect(self.import_templates)

        self.enable_game_actions(False)

    def enable_game_actions(self, enabled: bool):
        self.openSettingsAction.setVisible(enabled)
        self.openStatsAction.setVisible(enabled)
        self.openNotesAction.setVisible(enabled)

        # Also Disable SaveAction to prevent Keyboard Shortcut
        self.saveGameAction.setEnabled(enabled)
        self.saveGameAction.setVisible(enabled)
        self.saveAsAction.setEnabled(enabled)
        self.saveAsAction.setVisible(enabled)

    def initToolbar(self):
        self.tool_bar = self.addToolBar("File")
        self.tool_bar.addAction(self.newGameAction)
        self.tool_bar.addAction(self.openAction)
        self.tool_bar.addAction(self.saveGameAction)

        self.links_bar = self.addToolBar("Links")
        self.links_bar.addAction(self.ukraineAction)

        self.actions_bar = self.addToolBar("Actions")
        self.actions_bar.addAction(self.openSettingsAction)
        self.actions_bar.addAction(self.openStatsAction)
        self.actions_bar.addAction(self.openNotesAction)
        self.actions_bar.addAction(self.warAction)
        self.campaignSeparator = self.actions_bar.addSeparator()
        self.actions_bar.addAction(self.beginAction)
        self.actions_bar.addAction(self.continueAction)
        self.update_campaign_actions()

    def update_campaign_actions(self, *_args: object) -> None:
        """Shows a dynamic campaign's War, and its Begin (before it has begun) or
        Continue (after). These two are enabled while the companion's command
        port answers and, for Continue, no load it asked for is waited for;
        their tooltips say why not."""
        game = self.game
        dynamic = game is not None and game.dynamic_campaign
        begun = game is not None and game.turn > 0
        self.campaignSeparator.setVisible(dynamic)
        self.beginAction.setVisible(dynamic and not begun)
        self.continueAction.setVisible(dynamic and begun)
        self.warAction.setVisible(dynamic)
        status = self.command_watch.status
        if status is LinkStatus.LINKED:
            why_not = None
        elif status is LinkStatus.REFUSED:
            why_not = "DCS Companion refused the command token"
        else:
            why_not = "DCS Companion is not running"
        loading = self.campaign_mission.loading
        self._enable_campaign_action(self.beginAction, why_not)
        self._enable_campaign_action(
            self.continueAction,
            f"Waiting for the server to load {loading}" if loading else why_not,
        )

    @staticmethod
    def _enable_campaign_action(action: QAction, why_not: Optional[str]) -> None:
        """Enabled without a reason not to be; the tooltip gives the reason,
        else the action's text."""
        action.setEnabled(why_not is None)
        action.setToolTip(why_not or "")

    def initMenuBar(self):
        self.menu = self.menuBar()

        file_menu = self.menu.addMenu("&File")
        file_menu.addAction(self.newGameAction)
        file_menu.addAction(self.openAction)
        file_menu.addSeparator()
        file_menu.addAction(self.saveGameAction)
        file_menu.addAction(self.saveAsAction)
        file_menu.addSeparator()
        file_menu.addAction(self.showLiberationPrefDialogAction)
        file_menu.addSeparator()
        file_menu.addAction("E&xit", self.close)

        tools_menu = self.menu.addMenu("&Developer tools")
        tools_menu.addAction(self.importTemplatesAction)

        self.companion_menu = CompanionMenu(self, lambda: self.companion_link.active)
        self.menu.addMenu(self.companion_menu)

        help_menu = self.menu.addMenu("&Help")
        help_menu.addAction(self.openDiscordAction)
        help_menu.addAction(self.openGithubAction)
        help_menu.addAction(self.ukraineAction)
        help_menu.addAction(
            "&Releases", lambda: webbrowser.open_new_tab(URLS["Releases"])
        )
        help_menu.addAction(
            "&Online Manual", lambda: webbrowser.open_new_tab(URLS["Manual"])
        )
        help_menu.addAction(
            "&ED Forum Thread", lambda: webbrowser.open_new_tab(URLS["ForumThread"])
        )
        help_menu.addAction(
            "Report an &issue", lambda: webbrowser.open_new_tab(URLS["Issues"])
        )
        help_menu.addAction(self.openLogsAction)

        help_menu.addSeparator()
        help_menu.addAction(self.showAboutDialogAction)

    @staticmethod
    def make_display_rule_action(
        display_rule, group: Optional[QActionGroup] = None
    ) -> QAction:
        def make_check_closure():
            def closure():
                display_rule.value = action.isChecked()

            return closure

        action = QAction(f"&{display_rule.menu_text}", group)

        if display_rule.menu_text in CONST.ICONS.keys():
            action.setIcon(CONST.ICONS[display_rule.menu_text])

        action.setCheckable(True)
        action.setChecked(display_rule.value)
        action.toggled.connect(make_check_closure())
        return action

    def newGame(self):
        wizard = NewGameWizard(self)
        wizard.show()
        wizard.accepted.connect(lambda: self.onGameGenerated(wizard.generatedGame))

    def openFile(self):
        if self.game is not None and self.game.savepath:
            save_dir = self.game.savepath
        else:
            save_dir = str(persistency.save_dir())
        file = QFileDialog.getOpenFileName(
            self,
            "Select game file to open",
            dir=save_dir,
            filter="*.retribution;;*.liberation",
        )
        if file is not None and file[0] != "":
            game = persistency.load_game(file[0])
            game = self.migrate_game(game, file[0])
            self._warn_motorpool_capture_zone(game)
            GameUpdateSignal.get_instance().game_loaded.emit(game)

            self.updateWindowTitle(file[0])

    def migrate_game(self, game, path):
        if game:
            is_liberation = ".liberation" in path
            try:
                Migrator(game, is_liberation)
                return game
            except Exception as e:
                logging.exception(e)
                self.incompatible_save_popup(path)
        else:
            self.incompatible_save_popup(path)
        return None

    def incompatible_save_popup(self, path):
        relative_path = Path(path)
        QMessageBox.critical(
            self,
            "Incompatible save",
            "Incompatible save file detected, please report the issue on GitHub or Discord.\n"
            f"Make sure to include the campaign that fails to load, i.e.:\n\n{relative_path}",
        )

    def saveGame(self):
        logging.info("Saving game")

        if self.game.savepath:
            if not self._may_save():
                return
            persistency.save_game(self.game)
            liberation_install.setup_last_save_file(self.game.savepath)
            liberation_install.save_config()
        else:
            self.saveGameAs()

    def saveGameAs(self):
        if self.game is not None and self.game.savepath:
            save_dir = self.game.savepath
        else:
            save_dir = str(persistency.save_dir())
        file = QFileDialog.getSaveFileName(
            self,
            "Save As",
            dir=save_dir,
            filter="*.retribution;;*.liberation",
        )
        if file is not None:
            if not self._may_save():
                return
            self.game.savepath = file[0]
            persistency.save_game(self.game)
            liberation_install.setup_last_save_file(self.game.savepath)
            liberation_install.save_config()

            self.updateWindowTitle(file[0])

    def _halfway(self) -> bool:
        return self.war_commander.redirector.halfway or self.flight_launcher.making_way

    def _may_save(self) -> bool:
        """Waits for a flight that is out of the mission (redirected, or making way for a
        landed plane), as the autosave on quit does; says so when that takes too
        long."""
        if wait_while(self._halfway, dynamicautosave.QUIT_WAIT_S):
            return True
        QMessageBox.warning(
            self,
            "Not saved",
            "A flight in the mission is being replaced just now. Save again in a few "
            "seconds.",
            QMessageBox.StandardButton.Ok,
        )
        return False

    def updateWindowTitle(self, save_path: Optional[str] = None) -> None:
        """
        Window title format: DCS Retribution - vX.X.X - campaign_name - file_name
        Campaign name is shown if a game is loaded and has a campaign_name.
        File name is appended only if save_path is provided.
        """
        window_title = f"DCS Retribution - v{VERSION}"

        if self.game and self.game.campaign_name:
            window_title += f" - {self.game.campaign_name}"

        if save_path:
            file_name = save_path.split("/")[-1].rsplit(".", 1)[0]
            window_title += f" - {file_name}"

        self.setWindowTitle(window_title)

    def onGameGenerated(self, game: Game):
        logging.info("On Game generated")
        self.game = game
        self._warn_motorpool_capture_zone(game)
        self.updateWindowTitle()
        GameUpdateSignal.get_instance().game_loaded.emit(self.game)

    def _warn_motorpool_capture_zone(self, game: Optional[Game]) -> None:
        if game is None or not game.settings.motorpool_enabled:
            return
        violations = motorpools_inside_capture_zone(game.theater.controlpoints)
        if not violations:
            return
        # Defer so the modal lands on top of the main window rather than racing
        # window setup during the startup auto-load.
        QTimer.singleShot(
            0,
            lambda: QMessageBox.warning(
                self,
                "Motorpool placement problem",
                "These motorpools are inside their control point's 3 km capture "
                "zone, so their parked reserve vehicles will block base capture. "
                "Move each Garage_A marker outside the capture radius:\n\n"
                + "\n".join(str(v) for v in violations),
            ),
        )

    def onEndGame(self, state: TurnState):
        if state == TurnState.CONTINUE:
            return

        for window in QApplication.topLevelWidgets():
            if window is not self:
                window.close()

        GameUpdateSignal.get_instance().updateGame(None)

        self.top_panel.setControls(False)

        title = "Victory!" if TurnState.WIN else "Defeat!"
        msgvar = "won" if TurnState.WIN else "lost"
        msg = f"You have {msgvar} the campaign, do you wish to start a new one?"
        result = QMessageBox.information(
            QApplication.focusWidget(),
            title,
            msg,
            QMessageBox.StandardButton.Yes,
            QMessageBox.StandardButton.No,
        )

        if result is not None and result == QMessageBox.StandardButton.Yes:
            self.newGame()

    def setGame(self, game: Optional[Game]):
        try:
            self.game = game
            if self.info_panel is not None:
                self.info_panel.setGame(game)
            self.sim_controller.set_game(game)
            self.game_model.set(self.game)
            self.game_model.init_comms_registry()
            self.companion_link.set_game(game)
            self.flight_launcher.set_game(game)
            self.live_losses.set_game(self.game_model)
            self.war_commander.set_game(self.game_model)
            if self.war_window is not None:
                self.war_window.set_game()
            self.dynamic_autosave.set_game(game)
            self.campaign_mission.set_game(game)
            self.command_watch.set_game(game)
        except AttributeError:
            logging.exception("Incompatible save game")
            QMessageBox.critical(
                self,
                "Could not load save game",
                "The save game you have loaded is incompatible with this "
                "version of DCS Retribution.\n"
                "\n"
                f"{traceback.format_exc()}",
                QMessageBox.StandardButton.Ok,
            )
            GameUpdateSignal.get_instance().updateGame(None)
        finally:
            self.enable_game_actions(self.game is not None)
            self.update_campaign_actions()

    def showAboutDialog(self):
        contributors = [
            "shdwp",
            "Khopa",
            "ColonelPanic",
            "RndName",
            "Roach",
            "Malakhit",
            "Wrycu",
            "calvinmorrow",
            "JohanAberg",
            "Deus",
            "SiKruger",
            "Mustang-25",
            "bgreman",
            "magwo",
            "SnappyComebacks",
            "kavinsky",
            "Schneefl0cke",
            "pbzweihander",
            "Raskil",
            "nosv1",
            "jake-lewis",
            "teamMOYA",
            "benedikt-wegmann",
            "movq",
            "bbirchnz",
            "eddiwood",
            "root0fall",
            "calvinmorrow",
            "UKayeF",
            "Captain Cody",
            "steveveepee",
            "pedromagueija",
            "parithon",
            "TheCandianVendingMachine",
            "bwRavencl",
            "davidp57",
            "Plob",
            "Hawkmoon",
            "alrik11es",
            "Starfire13",
            "Hornet2041/Lion",
            "SgtFuzzle17",
            "Doc_of_Mur",
            "NickJZX",
            "Sith1144",
            "Raffson",
            "MetalStormGhost",
            "HolyOrangeJuice (WRL)",
            "Adecarcer",
            "pande4360",
            "zhexu14",
            "ColonelAkirNakesh",
            "Nosajthedevil",
            "kivipe",
            "Turbolious",
            "ingax01",
            "M-Chimiste",
            "tmz42",
            "Drexyl",
            "Druss99",
            "Biggus22",
            "StillClock1",
        ]
        text = (
            "<h3>DCS Retribution " + VERSION + "</h3>" + "<b>Source code : </b>"
            "<a href='https://github.com/dcs-retribution/dcs-retribution' style='color:white'>"
            "https://github.com/dcs-retribution/dcs-retribution </a>"
            + "<h4>Authors</h4>"
            + "<p>DCS Retribution is an (independent) fork of DCS Liberation, "
            "which was originally developed by <b>shdwp</b>. "
            "DCS Liberation 2.0 is a partial rewrite based on this work by <b>Khopa</b>. "
            "DCS Retribution was forked during development of "
            "DCS Liberation v6.0.0 in 2022 by <b>Raffson</> & <b>MetalStormGhost</>."
            "<h4>Contributors</h4>"
            + ", ".join(contributors)
            + "<h4>Special Thanks  :</h4>"
            "<b>rp-</b> <i>for the pydcs framework</i><br/>"
            "<b>Grimes (mrSkortch)</b> & <b>Speed</b> <i>for the MIST framework</i><br/>"
            "<b>Ciribob </b> <i>for the JTACAutoLase.lua script</i><br/>"
            "<b>Walder </b> <i>for the Skynet-IADS script</i><br/>"
            "<b>Anubis Yinepu </b> <i>for the Hercules Cargo script</i><br/>"
            '<a href="https://www.flaticon.com/free-icons/bug" title="bug icons" style="color: #ffffff">Bug icons created by Freepik - Flaticon</a><br />'
            'Contains information from <a href="https://osmdata.openstreetmap.de/" style="color: #ffffff">OpenStreetMap © OpenStreetMap contributors</a>, which is made available here under the <a href="https://opendatacommons.org/licenses/odbl/1-0/" style="color: #ffffff">Open Database License (ODbL)</a>.<br />'
            '<a href="https://download.geofabrik.de/index.html/" style="color: #ffffff">OpenStreetMap Data Extracts from Geofabrik</a><br />'
            '<a href="https://www.earthdata.nasa.gov/" style="color: #ffffff">NASA EarthData</a><br />'
            + "<h4>Splash Screen  :</h4>"
            + "Artwork by Andriy Dankovych (CC BY-SA)"
            " <a href='https://www.facebook.com/AndriyDankovych' style='color:white'>"
            "[https://www.facebook.com/AndriyDankovych]</a>"
        )
        about = QMessageBox()
        about.setWindowTitle("About DCS Retribution")
        about.setIcon(QMessageBox.Icon.Information)
        about.setText(text)
        logging.info(about.textFormat())
        about.exec_()

    def showLiberationDialog(self):
        self.subwindow = QLiberationPreferencesWindow()
        self.subwindow.show()

    def showSettingsDialog(self) -> None:
        self.dialog = QSettingsWindow(self.game)
        # Re-sync transfer visibility when settings are successfully applied so
        # RED rows appear/disappear as enable_enemy_buy_sell changes.
        self.dialog.settings_applied.connect(
            self.game_model.transfer_model.sync_game_and_visibility
        )
        self.dialog.show()

    def showStatsDialog(self):
        self.dialog = QStatsWindow(self.game)
        self.dialog.show()

    def showNotesDialog(self):
        self.dialog = QNotesWindow(self.game)
        self.dialog.show()

    def show_war_window(self) -> None:
        if self.war_window is None:
            self.war_window = WarWindow(
                self.game_model,
                self.war_commander,
                self.flight_launcher,
                self.flight_remover,
                self.companion_link,
            )
        self.war_window.show()
        self.war_window.raise_()
        self.war_window.activateWindow()

    def import_templates(self):
        LAYOUTS.import_templates()

    def showLogsDialog(self):
        self.dialog = QLogsWindow(self)
        self.dialog.show()

    def onDebriefing(self, debrief: Debriefing):
        logging.info("On Debriefing")
        self.debriefing = QDebriefingWindow(debrief)
        self.debriefing.show()
        self.game_model.init_comms_registry()

    def open_tgo_info_dialog(self, tgo: TheaterGroundObject) -> None:
        QGroundObjectMenu(self, tgo, tgo.control_point, self.game_model).show()

    def open_control_point_info_dialog(self, cp: ControlPoint) -> None:
        self._cp_dialog = QBaseMenu2(None, cp, self.game_model)
        self._cp_dialog.show()

    def on_select_flight(self, flight: Flight) -> None:
        self.ato_panel.select_flight_on_map(flight)

    def on_deselect_flight(self) -> None:
        self.ato_panel.deselect_flight_on_map()

    def on_flight_edited(self, flight: Flight) -> None:
        """The user moved a waypoint of the flight on the map. Nothing for one of a
        game that was closed meanwhile: its package is not in the ATO."""
        ato_model = self.game_model.ato_model_for(flight.blue)
        package_model = ato_model.find_matching_package_model(flight.package)
        if package_model is not None:
            package_model.edited_by_user()

    def on_launch_failed(self, flight: Flight, message: str) -> None:
        """Shows a failed launch once, without blocking the launch check.

        Not one of a commander's package that nobody pressed Launch for: the
        commander sees to it, and the log has the reason. Switched off, it does
        not, and the flight waits for the user."""
        if (
            flight.package.need is not None
            and not self.flight_launcher.by_user(flight)
            and switched_on(flight.coalition.game, flight.blue)
        ):
            return
        self._show_warning("Flight not launched", message)

    def on_removal_refused(self, flight: Flight, message: str) -> None:
        """Shows why the flight the user removes from the mission stays in it; for
        one the commander removes the log has it."""
        if self.flight_remover.by_user(flight):
            self._show_warning("Flight not removed", message)

    def on_many_removals_refused(self, refusals: list[str]) -> None:
        """Shows once why flights that the user removes together stay in the
        mission."""
        lines = refusals[:REFUSALS_SHOWN]
        if len(refusals) > len(lines):
            lines.append(f"and {len(refusals) - len(lines)} more, in the log")
        self._show_warning("Flights not removed", "\n".join(lines))

    def _show_warning(self, title: str, message: str) -> None:
        """A message box that blocks nothing."""
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            title,
            message,
            QMessageBox.StandardButton.Ok,
            self,
        )
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setModal(False)
        box.show()

    def _qsettings(self) -> QSettings:
        return QSettings("DCS Retribution", "Qt UI")

    def _restore_window_geometry(self) -> None:
        settings = self._qsettings()
        self.restoreGeometry(settings.value("geometry"))
        self.restoreState(settings.value("windowState"))

    def _save_window_geometry(self) -> None:
        settings = self._qsettings()
        settings.setValue("geometry", self.saveGeometry())
        settings.setValue("windowState", self.saveState())

    def closeEvent(self, event: QCloseEvent) -> None:
        result = QMessageBox.question(
            self,
            "Quit Retribution?",
            "Would you like to save before quitting?",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if result in [QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No]:
            if result == QMessageBox.StandardButton.Yes:
                self.saveGame()
                if self._halfway():
                    event.ignore()  # it was not saved
                    return
            # A dynamic campaign that has begun keeps its own record, whatever
            # the answer: autosaved, after a launch on its way (up to
            # `QUIT_WAIT_S`), once this load has followed a mission of the
            # campaign or written one (skipped and logged otherwise).
            self.dynamic_autosave.autosave_on_quit()
            self.war_commander.stop()
            self.flight_launcher.stop()
            self.command_watch.stop()
            self.companion_link.stop()
            self._save_window_geometry()
            if self.war_window is not None:
                self.war_window.close()
            super().closeEvent(event)
            self.dialog = None
            self.debriefing = None
            for window in QApplication.topLevelWidgets():
                window.close()
        else:
            event.ignore()
