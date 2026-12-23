"""A dynamic campaign's commanders at work in the window, against a fake
companion.

`WarCommander` runs red's and blue's passes by the mission clock, which the
test sets with the snapshots it sends, and changes the ATO through its Qt
models. What is checked is what comes out: which side had a pass and when,
the rows of the ATO's models and the events sent to the map. What a pass
plans is tested in `tests/warcommander`; here the sides may only plan CAPs,
which the campaign's bases always need and its full squadrons can always fly.
"""

from __future__ import annotations

import os
import threading
from datetime import timedelta
from typing import Callable

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


from game.ato.flight import Flight  # noqa: E402
from game.ato.flighttype import FlightType  # noqa: E402
from game.ato.package import Package  # noqa: E402
from game.ato.starttype import StartType  # noqa: E402
from game.companionlink.livestate import LiveStateContext  # noqa: E402
from game.game import Game  # noqa: E402
from game.theater import Player  # noqa: E402
from game.theater.theatergroundobject import (  # noqa: E402
    SamGroundObject,
    TheaterGroundObject,
)
from game.warcommander.needs import NeedKey, NeedKind  # noqa: E402
from qt_ui import uiconstants, warcommander  # noqa: E402
from qt_ui.dialogs import Dialog  # noqa: E402
from qt_ui.flightlauncher import FlightLauncher  # noqa: E402
from qt_ui.models import AtoModel, PackageModel  # noqa: E402
from qt_ui.warcommander import WarCommander  # noqa: E402
from qt_ui.widgets.ato import QPackageList  # noqa: E402
from tests.conftest import (  # noqa: E402
    FakeCompanion,
    entry,
    event,
    plan_by_hand,
)
from tests.test_dynamic_campaign_live_gui import (  # noqa: E402,F401
    Feed,
    Window,
    app,
    following,
    game,
    state,
    window,
)

BLUE, RED = Player.BLUE, Player.RED


class War(Feed):
    """The window with its commanders, whose timer stands still: `at` moves the
    mission clock on and lets them check."""

    def __init__(self, game: Game, fake: FakeCompanion, w: Window) -> None:
        super().__init__(game, fake, w)
        self.launcher = FlightLauncher(w.link)
        self.commander = WarCommander(self.launcher, w.losses)
        self.commander.set_game(w.game_model)
        #: The sides that had a pass since they were last asked for.
        self.passes: list[Player] = []
        self.commander.passed.connect(self.passes.append)

    def at(self, seconds: float) -> list[Player]:
        """The sides that have a pass `seconds` after the mission's first
        snapshot, in order."""
        self.send(seconds)
        return self.check()

    def send(self, seconds: float) -> None:
        """Sends the mission's snapshot of that time and waits for it."""
        self.minute += 1
        minute = self.minute
        start = self.game.conditions.start_time - timedelta(minutes=minute)
        self._next(
            event(
                "state",
                state(self.game, minute, start=start + timedelta(seconds=seconds)),
            )
        )
        self.w.wait_for(
            lambda: (s := LiveStateContext.get()) is not None and s.minute == minute
        )

    def check(self) -> list[Player]:
        """A few seconds' checks; the sides that had a pass, in order."""
        for _ in range(4):
            self.commander.check()
            self.w.pump()
        passes = self.passes[:]
        self.passes.clear()
        return passes

    def kill(self, seq: int, site: TheaterGroundObject) -> int:
        """Every unit of the site dies, in the event log from `seq` on; the
        next number."""
        names = [
            name
            for name, unit in self.game.live.name_map.theater_objects.items()
            if unit.theater_unit.ground_object is site
        ]
        assert names
        self.entries(
            *(
                entry(n, "dead", unit={"name": name, "type": "SAM", "side": 1})
                for n, name in enumerate(names, start=seq)
            )
        )
        assert site.is_dead
        return seq + len(names)

    def model(self, player: Player) -> AtoModel:
        return self.w.game_model.ato_model_for(player)


@pytest.fixture
def war(
    serve: Callable[..., FakeCompanion],
    window: Callable[[FakeCompanion], Window],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], War]:
    """Opens the window on the campaign's mission before its first snapshot;
    both sides may plan CAPs only."""
    monkeypatch.setattr(warcommander, "CHECK_INTERVAL_MS", 3_600_000)
    for player in (BLUE, RED):
        game.war.side(player).forbidden_kinds = set(NeedKind) - {NeedKind.CAP}

    def open_war() -> War:
        fake = serve([threading.Event()])
        w = window(fake)
        return War(game, fake, w)

    return open_war


def rows(model: AtoModel) -> list[Package]:
    """The packages the model's rows show."""
    return [
        model.data(model.index(row, 0), AtoModel.PackageRole)
        for row in range(model.rowCount())
    ]


def sam_sites(game: Game, count: int) -> list[SamGroundObject]:
    """Red's living SAM sites whose units the mission has."""
    mapped = {
        id(unit.theater_unit.ground_object)
        for unit in game.live.name_map.theater_objects.values()
    }
    sites = [
        tgo
        for cp in game.theater.control_points_for(RED)
        for tgo in cp.ground_objects
        if isinstance(tgo, SamGroundObject)
        and tgo.has_aa
        and not tgo.is_dead
        and id(tgo) in mapped
    ]
    assert len(sites) >= count
    return sites[:count]


def test_commanders_plan_when_the_mission_is_followed(
    war: Callable[[], War], game: Game
) -> None:
    w = war()
    by_hand = plan_by_hand(game, 2, next(iter(game.red.air_wing.iter_squadrons())))
    red, blue = w.model(RED), w.model(BLUE)
    shown = QPackageList(w.w.game_model, red)
    shown.setCurrentIndex(red.index(0, 0))
    inserted: list[int] = []
    # (PySide6 6.4's stub lacks the signal.)
    red.rowsInserted.connect(  # type: ignore[attr-defined]
        lambda _parent, first, _last: inserted.append(first)
    )
    assert w.check() == []
    assert game.red.ato.packages == [by_hand.package]

    assert w.at(0) == [RED]
    planned = game.red.ato.packages[1:]
    assert planned and all(p.need.kind is NeedKind.CAP for p in planned if p.need)
    assert rows(red) == game.red.ato.packages
    assert inserted == list(range(1, len(planned) + 1))
    on_map = {f.id for e in w.w.map_events for f in e.new_flights}
    assert on_map == {f.id for p in planned for f in p.flights}
    assert shown.selected_item is by_hand.package, "the user's selection stays"

    assert w.at(135) == []
    assert rows(blue) == game.blue.ato.packages == []
    assert w.at(165) == [BLUE]
    assert rows(blue) == game.blue.ato.packages != []

    assert w.at(285) == []
    assert w.at(315) == [RED]
    assert w.at(465) == [BLUE]


def test_switched_off(war: Callable[[], War], game: Game) -> None:
    game.settings.commander_blue = False
    w = war()
    w.send(0)
    w.commander.decide_now(RED)
    assert w.check() == [RED], "not another one a second later"
    assert w.at(200) == []
    assert game.red.ato.packages and not game.blue.ato.packages

    game.settings.commander_blue = True
    assert w.check() == [BLUE]
    assert game.blue.ato.packages


def test_pass_after_a_loss(war: Callable[[], War], game: Game) -> None:
    w = war()
    lead = plan_by_hand(game, 1)
    pair: PackageModel = w.model(BLUE).package_models.acquire(lead.package)
    second_flight = Flight.clone_flight(lead)
    pair.add_flight(second_flight)
    second_flight.recreate_flight_plan()
    assert w.at(0) == [RED]
    first, second = sam_sites(game, 2)

    seq = w.kill(1, first)
    assert w.at(10) == [RED, BLUE]
    needed = {s.need.key.target for s in game.war.side(BLUE).statuses}
    assert str(second.id) in needed and str(first.id) not in needed

    w.kill(seq, second)
    assert w.at(40) == [], "at most once a minute"
    assert w.at(85) == [RED, BLUE]

    # The user cancels one flight of a package: one pass again, not one after
    # another.
    pair.cancel_or_abort_flight(second_flight)
    assert lead.package in game.blue.ato.packages
    assert w.at(200) == [RED, BLUE]
    assert w.at(220) == []


def test_timer_survives_a_failed_pass(
    war: Callable[[], War],
    game: Game,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(*_args: object) -> None:
        raise RuntimeError("a bad pass")

    run_pass = warcommander.run_pass
    monkeypatch.setattr(warcommander, "run_pass", fail)
    monkeypatch.setattr(warcommander, "CHECK_INTERVAL_MS", 20)
    w = war()
    w.send(0)
    w.w.wait_for(lambda: "Commander: the pass of red failed" in caplog.text)
    assert w.passes == [] and not game.red.ato.packages

    monkeypatch.setattr(warcommander, "run_pass", run_pass)
    w.send(310)
    w.w.wait_for(lambda: RED in w.passes)


def test_package_in_a_dialog_is_left(
    war: Callable[[], War], game: Game, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = war()
    assert w.at(0) == [RED]
    game.settings.commander_red = False
    game.war.side(BLUE).forbidden_kinds = set(NeedKind)
    [site] = sam_sites(game, 1)
    squadron = next(
        s for s in game.blue.air_wing.iter_squadrons() if s.untasked_aircraft >= 2
    )
    free = squadron.untasked_aircraft, len(squadron.available_pilots)
    package = Package(site, game.db.flights)
    package.need = NeedKey(NeedKind.DEAD, str(site.id))
    flight = Flight(package, squadron, 2, FlightType.DEAD, StartType.COLD, None)
    package.add_flight(flight)
    flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time + timedelta(hours=1))
    w.model(BLUE).add_package(package)
    monkeypatch.setattr(Dialog, "game_model", w.w.game_model)
    monkeypatch.setattr(Dialog, "edit_package_dialog", None)
    uiconstants.load_event_icons()  # the dialog's window icon
    Dialog.open_edit_package_dialog(w.model(BLUE).package_models.acquire(package))
    dialog = Dialog.edit_package_dialog
    assert dialog is not None and dialog.isVisible()

    w.kill(1, site)
    assert w.at(10) == [BLUE]
    assert rows(w.model(BLUE)) == [package]

    dialog.reject()
    w.w.pump()
    assert w.at(155) == [BLUE]
    assert rows(w.model(BLUE)) == game.blue.ato.packages == []
    assert any(flight.id in e.deleted_flights for e in w.w.map_events)
    assert (squadron.untasked_aircraft, len(squadron.available_pilots)) == free
