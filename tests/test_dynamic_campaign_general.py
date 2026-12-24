"""A dynamic campaign's generals at work in the window, against a fake companion.

Both sides have a general that may order CAPs only. The mission clock moves with the
snapshots the test sends; what the model answers is scripted for each side. What is
checked is what goes to the companion, the ATO and what is saved with the game.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QPlainTextEdit  # noqa: E402

from game import persistency  # noqa: E402
from game.ato.flighttype import FlightType  # noqa: E402
from game.ato.package import Package  # noqa: E402
from game.game import Game  # noqa: E402
from game.settings import CommanderMode  # noqa: E402
from game.theater import Player  # noqa: E402
from game.theater.controlpoint import Airfield  # noqa: E402
from game.warcommander import menu as menu_module  # noqa: E402
from game.warcommander.general import GeneralEvent, GeneralState  # noqa: E402
from game.warcommander.needs import NeedKind  # noqa: E402
from qt_ui import general  # noqa: E402
from qt_ui.models import GameModel  # noqa: E402
from qt_ui.simcontroller import SimController  # noqa: E402
from tests.conftest import (  # noqa: E402
    FakeCommands,
    FakeCompanion,
    entry,
    event,
    save_and_load,
)
from tests.test_dynamic_campaign_commander import (  # noqa: E402,F401
    Airborne,
    War,
    airborne,
    group_of,
    row_of,
    rows,
    table_rows,
    war,
    war_window,
)
from tests.test_dynamic_campaign_live_gui import (  # noqa: E402,F401
    Window,
    app,
    commands,
    game,
    state,
    use_commands,
    window,
)

BLUE, RED = Player.BLUE, Player.RED
#: What the model answers to a request, or the companion's status and error.
Reply = Callable[[dict[str, Any]], Any]


def orders(count: int, plan: str = "Hold.") -> Reply:
    """An answer that orders the first lines of the menu."""

    def answer(body: dict[str, Any]) -> dict[str, Any]:
        order = body["schema"]["properties"]["orders"]["items"]["properties"]
        return {
            "assessment": "Quiet.",
            "plan": plan,
            "orders": [
                {"id": n, "size": "NORMAL"} for n in order["id"]["enum"][:count]
            ],
        }

    return answer


class Model:
    """What each side's general answers, call by call; then no orders."""

    def __init__(self, fake: FakeCommands) -> None:
        self.fake = fake
        self.replies: dict[Player, list[Reply]] = {BLUE: [], RED: []}
        fake.model = self.answer

    def answer(self, body: dict[str, Any]) -> Any:
        replies = self.replies[RED if body["user"].startswith("SIDE RED") else BLUE]
        return (replies.pop(0) if replies else orders(0))(body)

    def reports(self, player: Player) -> list[str]:
        start = f"SIDE {player.name}"
        with self.fake.lock:
            return [b["user"] for b in self.fake.asks if b["user"].startswith(start)]

    def asked(self) -> tuple[int, int]:
        """How often blue and red were asked."""
        return len(self.reports(BLUE)), len(self.reports(RED))


@pytest.fixture
def model(
    game: Game, commands: FakeCommands, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> Model:
    use_commands(monkeypatch, commands)
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)
    game.settings.commander_mode_blue = CommanderMode.GENERAL
    game.settings.commander_mode_red = CommanderMode.GENERAL
    return Model(commands)


def asking() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("ask ")]


def at(w: War, seconds: float, held: int = 0) -> list[Player]:
    """The sides that have a pass in a few seconds' checks at that time, each call but
    those `held` followed to its end."""
    w.send(seconds)
    return checks(w, held)


def checks(w: War, held: int = 0) -> list[Player]:
    passes = []
    for _ in range(3):
        passes += w.check()
        w.w.wait_for(lambda: len(asking()) <= held)
    return passes


def held(gate: threading.Event, reply: Reply) -> Reply:
    def answer(body: dict[str, Any]) -> Any:
        gate.wait(10)
        return reply(body)

    return answer


def capture(w: War, seq: int) -> str:
    """Blue takes one of red's airfields; its name."""
    base = next(
        cp
        for cp in w.game.theater.controlpoints
        if isinstance(cp, Airfield) and cp.captured.is_red
    )
    w.entries(entry(seq, "base_captured", place=base.airport.name, side=2))
    assert base.captured.is_blue
    return base.name


def of(game: Game, player: Player = BLUE) -> GeneralState:  # noqa: F811
    return game.war.side(player).general


def test_event_leads_to_orders(
    war: Callable[[], War], game: Game, model: Model  # noqa: F811
) -> None:
    model.replies[BLUE] = [orders(1, "CAP first.")]
    w = war()
    at(w, 0)
    assert model.asked() == (1, 1)
    [package] = rows(w.model(BLUE))
    assert package is game.blue.ato.packages[0]
    assert package.need is not None and package.need.kind is NeedKind.CAP
    assert not game.red.ato.packages, "the staff plans no CAP"
    exchange = of(game).exchange
    assert exchange is not None and exchange.answer is not None
    assert (exchange.reason, exchange.error) == ("the commander starts", "")
    assert exchange.results == of(game).results
    assert exchange.results[0].endswith(": done")

    for minutes in (5, 10, 19):
        at(w, 60 * minutes)
    assert model.asked() == (1, 1)
    at(w, 60 * 20.5)
    assert model.asked() == (2, 2)
    assert "YOUR PLAN: CAP first." in model.reports(BLUE)[1]
    assert f"YOUR LAST ORDERS: {exchange.results[0]}" in model.reports(BLUE)[1]

    base = capture(w, 1)
    at(w, 60 * 21.5)
    assert model.asked() == (2, 2), "not within two minutes"
    at(w, 60 * 22.6)
    assert model.asked() == (3, 3)
    assert f"we took {base}" in model.reports(BLUE)[2]
    assert f"we lost {base}" in model.reports(RED)[2]
    at(w, 60 * 25)
    assert model.asked() == (3, 3), "told once"

    w.commander.decide_now(BLUE)
    checks(w)
    assert model.asked() == (4, 3)
    assert base not in model.reports(BLUE)[3].split("BASES")[0]


def test_one_call_at_a_time(
    war: Callable[[], War], game: Game, model: Model  # noqa: F811
) -> None:
    gate = threading.Event()
    model.replies[BLUE] = [held(gate, orders(0))]
    w = war()
    at(w, 0, held=1)
    base = capture(w, 1)
    at(w, 180, held=1)
    w.commander.decide_now(BLUE)
    checks(w, held=1)
    w.w.wait_for(lambda: model.asked() == (1, 2))
    gate.set()
    checks(w)
    assert model.asked() == (2, 2)
    assert f"we took {base}" in model.reports(BLUE)[1]


def test_nothing_to_order(
    war: Callable[[], War], game: Game, model: Model  # noqa: F811
) -> None:
    """With an empty menu nobody is asked; what happened is not lost."""
    game.settings.commander_mode_red = CommanderMode.OFF
    side = game.war.side(BLUE)
    side.forbidden_kinds.add(NeedKind.CAP)
    w = war()
    at(w, 0)
    base = capture(w, 1)
    at(w, 130)
    side.forbidden_kinds.discard(NeedKind.CAP)
    at(w, 200)
    assert model.asked() == (0, 0) and w.commander.general.in_command(BLUE)
    at(w, 260)
    assert model.asked() == (1, 0)
    assert f"we took {base}" in model.reports(BLUE)[0]


def refused(status: int, error: str) -> Reply:
    return lambda _body: (status, error)


@pytest.mark.parametrize(
    "reply, why",
    [
        (refused(404, "not found"), "too old for a general"),
        (refused(503, "no model is set up"), "no model is set up"),
        (refused(502, "the model failed"), "the model failed"),
        (None, "silent"),
        (lambda _body: {"orders": "all of them"}, "cannot be used"),
        (lambda _body: None, "no object"),
    ],
)
def test_falls_back_and_comes_back(
    war: Callable[[], War],
    game: Game,  # noqa: F811
    model: Model,
    monkeypatch: pytest.MonkeyPatch,
    reply: Optional[Reply],
    why: str,
) -> None:
    game.settings.commander_mode_red = CommanderMode.OFF
    gate = threading.Event()
    if reply is None:
        monkeypatch.setattr(general, "ANSWER_S", 0.3)
        reply = held(gate, orders(0))
    model.replies[BLUE] = [reply]
    w = war()
    assert at(w, 0) == [BLUE], "at once"
    gate.set()
    assert game.blue.ato.packages, "the fixed order plans CAPs"
    assert not w.commander.general.in_command(BLUE)
    assert why in of(game).failure
    exchange = of(game).exchange
    assert exchange is not None and exchange.error == of(game).failure

    # It has the passes of the fixed order, the extra ones too.
    base = capture(w, 1)
    assert at(w, 100) == [BLUE]
    at(w, 290)
    assert model.asked() == (1, 0)

    monkeypatch.setattr(general, "ANSWER_S", 30.0)
    at(w, 310)
    assert model.asked() == (2, 0)
    assert f"we took {base}" in model.reports(BLUE)[1]
    assert w.commander.general.in_command(BLUE) and not of(game).failure
    before = game.blue.ato.packages[:]
    capture(w, 2)
    assert at(w, 400) == [], "no pass because the war changed"
    at(w, 500)
    assert model.asked() == (3, 0)
    assert game.blue.ato.packages == before
    start = game.conditions.start_time
    assert f"Your staff commanded from {start:%H:%M} to " in model.reports(BLUE)[2]
    w.commander.decide_now(BLUE)
    checks(w)
    assert "Your staff commanded" not in model.reports(BLUE)[3], "told once"


@pytest.mark.parametrize("then", ["another mission", "another game", "off"])
def test_late_answers_are_dropped(
    war: Callable[[], War],
    game: Game,  # noqa: F811
    model: Model,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    then: str,
) -> None:
    caplog.set_level("INFO")
    game.settings.commander_mode_red = CommanderMode.OFF
    gate = threading.Event()
    model.replies[BLUE] = [held(gate, orders(1, "Too late."))]
    w = war()
    at(w, 0, held=1)
    w.w.wait_for(lambda: model.asked() == (1, 0))
    if then == "another mission":
        w._next(event("state", state(game, 9, boot="b2", own=False)))
        w.w.wait_for(lambda: game.live.current == ("b2", 1))
    elif then == "another game":
        other = save_and_load(game, tmp_path / "other.retribution")
        w.commander.set_game(GameModel(other, SimController(other)))
    else:
        game.settings.commander_mode_blue = CommanderMode.OFF
    gate.set()
    w.w.wait_for(lambda: "an answer was dropped: " in caplog.text)
    w.check()
    assert not game.blue.ato.packages
    assert of(game).plan == "" and of(game).failed_at is None
    exchange = of(game).exchange
    assert exchange is not None and exchange.error.startswith("dropped: ")


def test_save_with_a_call_open(
    war: Callable[[], War],
    game: Game,  # noqa: F811
    model: Model,
    serve: Callable[..., FakeCompanion],
    window: Callable[..., Window],  # noqa: F811
    tmp_path: Path,
) -> None:
    game.settings.commander_mode_red = CommanderMode.OFF
    gate = threading.Event()
    model.replies[BLUE] = [orders(0, "Take the north."), held(gate, orders(0))]
    w = war()
    at(w, 0)
    base = capture(w, 1)
    at(w, 130, held=1)
    w.w.wait_for(lambda: model.asked() == (2, 0))
    assert f"we took {base}" in model.reports(BLUE)[1]
    loaded = save_and_load(game, tmp_path / "open.retribution")
    gate.set()
    w.w.wait_for(lambda: not asking())
    w.w.link.stop()

    fake = serve([threading.Event()])
    again = War(loaded, fake, window(fake, loaded))
    exchange = of(loaded).exchange
    assert exchange is not None and "closed" in exchange.error
    loaded.live.awaiting_pickup = False
    at(again, 260)
    assert model.asked()[0] == 3
    report = model.reports(BLUE)[2]
    assert f"we took {base}" in report
    assert "YOUR PLAN: Take the north." in report
    assert not of(loaded).events


def test_switching_modes(
    war: Callable[[], War], game: Game, model: Model  # noqa: F811
) -> None:
    game.settings.commander_mode_red = CommanderMode.OFF
    w = war()
    at(w, 0)
    at(w, 160)
    assert model.asked() == (1, 0) and not game.blue.ato.packages

    game.settings.commander_mode_blue = CommanderMode.FIXED
    base = capture(w, 1)
    assert at(w, 200) == [BLUE]
    assert game.blue.ato.packages
    at(w, 60 * 30)
    assert model.asked() == (1, 0)

    game.settings.commander_mode_blue = CommanderMode.GENERAL
    checks(w)
    assert model.asked() == (2, 0)
    assert f"we took {base}" not in model.reports(BLUE)[1], "old news"


def test_told_what_became_of_its_flights(
    airborne: Airborne,  # noqa: F811
    game: Game,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A launch that fails twice, and a stuck flight that cannot be removed: each told
    once."""
    model = Model(commands)
    package = airborne.cap(0, 200, pairs=1)
    airborne.fly(205)
    [flight] = package.flights
    assert flight.launched
    failing = airborne.cap(1, 260, pairs=1)
    game.settings.commander_mode_blue = CommanderMode.GENERAL
    commands.refuse = (409, "not now")
    airborne.fly(265)
    airborne.fly(390)
    checks(airborne)
    assert failing not in game.blue.ato.packages
    told = "\n".join(model.reports(BLUE))
    assert told.count("its launch failed twice") == 1

    commands.despawn_refuse = 503
    for minutes in (48, 50.5, 53, 55.5):
        airborne.send(205 + 60 * minutes, group_of(game, flight, 0))
        airborne.commander.check()
        airborne.w.wait_for(lambda: not airborne.remover.removing)
        checks(airborne)
    assert len(commands.despawns) >= 2
    told = "\n".join(r.split("BASES")[0] for r in model.reports(BLUE))
    assert told.count("cannot be removed from the mission") == 1


@pytest.fixture
def scramble(
    airborne: Airborne,  # noqa: F811
    game: Game,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Model, Package]:
    """Two bombers come for the field of blue's fighters, seen by an AWACS. The general
    has ordered the interception, which is due."""
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)
    model = Model(commands)

    def order(body: dict[str, Any]) -> dict[str, Any]:
        menu = body["user"].split("\nMENU")[1]
        line_id, text = menu.split("\n")[1].split(maxsplit=1)
        assert text.startswith("INTERCEPT X1 | ")
        orders = [{"id": line_id, "size": "HEAVY"}]
        return {"assessment": "A raid.", "plan": "Meet it.", "orders": orders}

    model.replies[BLUE] = [orders(0), order]
    game.settings.commander_mode_blue = CommanderMode.GENERAL
    field = next(
        s.location
        for s in game.blue.air_wing.iter_squadrons()
        if s.can_auto_assign(FlightType.BARCAP)
        and s.untasked_aircraft >= 4
        and isinstance(s.location, Airfield)
    )

    def groups(seconds: float) -> list[dict[str, Any]]:
        def plane(name: str, type_: str, side: int, north: float) -> dict[str, Any]:
            return {
                "name": name,
                "type": type_,
                "x": field.position.x + north,
                "y": field.position.y,
                "hdg": 180,
                "spd": 200,
                "inAir": True,
            }

        north = 180_000 - 200 * (seconds - 200)
        raid = [plane(f"Raid 7-{n}", "Su-24M", 1, north + 100 * n) for n in (1, 2)]
        awacs = [plane("Eye-1", "E-3A", 2, 0)]
        return [
            {"name": "Raid 7", "id": 4711, "cat": 0, "side": 1, "units": raid},
            {"name": "Eye", "id": 4712, "cat": 0, "side": 2, "units": awacs},
        ]

    for seconds in range(200, 360, 20):
        airborne.send(seconds, *groups(seconds))
        checks(airborne)
    assert len(model.reports(BLUE)) == 2
    [result] = of(game).results
    assert result.startswith("INTERCEPT X1 HEAVY: ") and "refused" not in result
    [package] = rows(airborne.model(BLUE))
    return model, package


def test_scramble_is_launched(
    airborne: Airborne,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    scramble: tuple[Model, Package],
) -> None:
    """At once, and it names the raid from the start on."""
    [flight] = scramble[1].flights
    airborne.launcher.check()
    airborne.w.wait_for(lambda: not airborne.launcher.launching)
    assert flight.launched
    [(request, _)] = commands.requests
    route = request["group"]["route"]["points"]
    tasks = [
        list(point["task"]["params"]["tasks"].values()) for point in route.values()
    ]
    ids = [[task["id"] for task in of_point] for of_point in tasks]
    hold = next(n for n, of_point in enumerate(ids) if "EngageTargets" in of_point)
    assert "EngageGroup" in ids[0] and hold > 0
    assert ids[hold].index("EngageGroup") < ids[hold].index("EngageTargets")
    named = [t for of_point in tasks for t in of_point if t["id"] == "EngageGroup"]
    assert {task["params"]["groupId"] for task in named} == {4711}
    assert route["1"]["type"] == "TakeOff" and route["1"]["action"] == "From Runway"


@pytest.mark.parametrize("why", ["no room under the limit", "its launch failed"])
def test_scramble_does_not_wait(
    airborne: Airborne,  # noqa: F811
    game: Game,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    scramble: tuple[Model, Package],
    why: str,
) -> None:
    """Its meeting point is of now: it is cancelled at once, and the general told."""
    model, _ = scramble
    if why == "its launch failed":
        commands.refuse = (409, "not now")
    else:
        game.settings.commander_limit_blue = 0
    airborne.launcher.check()
    airborne.w.wait_for(lambda: not airborne.launcher.launching)
    game.settings.commander_limit_blue = 30
    airborne.commander.check()
    assert not game.blue.ato.packages
    assert len(commands.requests) == (why == "its launch failed")

    airborne.commander.decide_now(BLUE)
    checks(airborne)
    [line] = [r for r in model.reports(BLUE)[2].splitlines() if "cancelled" in r]
    assert " cancelled F1 INTERCEPT X1: " in line and line.endswith(why)


def test_failed_scramble_holds_no_place(
    airborne: Airborne,  # noqa: F811
    game: Game,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    scramble: tuple[Model, Package],
) -> None:
    """It stays in the ATO while the commander is switched off, but does not fly."""
    game.settings.commander_mode_blue = CommanderMode.OFF
    commands.refuse = (409, "not now")
    airborne.launcher.check()
    airborne.w.wait_for(lambda: not airborne.launcher.launching)
    commands.refuse = None
    cap = airborne.cap(0, 365, pairs=1)
    game.settings.commander_limit_blue = 0
    airborne.fly(370)
    assert cap.standby_since is not None and scramble[1] in game.blue.ato.packages

    game.settings.commander_limit_blue = 2
    airborne.fly(600)
    assert [f.launched for f in cap.flights] == [True]


def test_window_shows_the_general(
    war: Callable[[], War], game: Game, model: Model  # noqa: F811
) -> None:
    game.settings.commander_mode_red = CommanderMode.OFF
    model.replies[BLUE] = [
        orders(1, "CAP <b>first</b>.\nThen wait."),
        orders(1),
        refused(502, "the model failed"),
    ]
    w = war()
    win = war_window(w)
    panel = win.panels[BLUE]

    def shown() -> list[str]:
        labels = (panel.command, panel.situation, panel.plan, panel.orders)
        assert all(label.isVisible() for label in labels)
        return [label.text() for label in labels]

    at(w, 0)
    [package] = game.blue.ato.packages
    start = game.conditions.start_time
    base = package.target.name
    assert shown() == [
        f"General · asked {start:%H:%M} (the commander starts) · "
        f"next at an event, or {start + general.QUIET:%H:%M}",
        "Quiet.",
        "CAP <b>first</b>. Then wait.",
        f"CAP {base}: done",
    ]
    assert panel.plan.textFormat() is Qt.TextFormat.PlainText
    # The list is right before the staff's first pass.
    states = [row[2] for row in table_rows(panel)]
    assert states.pop(row_of(game, package.need)) == "Waiting"
    assert "Not ordered" in states

    panel.report_button.click()
    window = panel.exchange_window
    assert window is not None and window.isVisible()
    text = window.findChildren(QPlainTextEdit)[0].toPlainText()
    assert model.reports(BLUE)[0] in text
    assert "CAP <b>first</b>." in text and f"CAP {base}: done" in text

    need = package.need
    w.commander.decide_now(BLUE)
    checks(w)
    assert shown()[3] == f"CANCEL F1 (CAP {base}): done"
    assert table_rows(panel)[row_of(game, need)][2] == "Not ordered"

    w.commander.decide_now(BLUE)
    checks(w)
    assert shown()[0] == (
        f"Fixed order since {start:%H:%M}: "
        "the companion answered 502: the model failed"
    )

    game.settings.commander_debug = True
    game.settings.commander_mode_red = CommanderMode.GENERAL
    win.refresh()
    assert not panel.general_view.isHidden()
    assert win.tabs.isTabVisible(1)
    assert win.panels[RED].command.text() == "General · not asked yet"
    for mode in (CommanderMode.FIXED, CommanderMode.OFF):
        game.settings.commander_mode_blue = mode
        win.refresh()
        assert panel.general_view.isHidden() and panel.report_button.isHidden()
    game.settings.commander_debug = False
    win.refresh()
    assert not win.tabs.isTabVisible(1)


def test_log_file(
    war: Callable[[], War],
    game: Game,  # noqa: F811
    model: Model,
    caplog: pytest.LogCaptureFixture,
) -> None:
    game.settings.commander_mode_blue = CommanderMode.OFF
    model.replies[RED] = [orders(1, "Hold the north."), refused(502, "no luck")]
    path = persistency.save_dir() / f"{game.live.campaign}-general-red.log"
    w = war()
    at(w, 0)
    [result] = of(game, RED).results
    first = path.read_text(encoding="utf-8")
    at(w, 60 * 20.5)
    text = path.read_text(encoding="utf-8")
    assert text.startswith(first) and len(model.reports(RED)) == 2
    for part in (*model.reports(RED), "Quiet.", "Hold the north.", result, "no luck"):
        assert part in text

    path.unlink()
    path.mkdir()
    w.commander.decide_now(RED)
    checks(w)
    assert w.commander.general.in_command(RED), "carried out all the same"
    [warning] = [r for r in caplog.records if path.name in r.getMessage()]
    assert warning.levelname == "WARNING"


def test_old_events_are_forgotten(
    war: Callable[[], War], game: Game, model: Model  # noqa: F811
) -> None:
    """The newest 40 are kept; one that is only listed pushes no urgent one out."""
    game.settings.commander_mode_red = CommanderMode.OFF
    now = game.conditions.start_time
    of(game).events = [
        GeneralEvent(now, "the oldest", urgent=True),
        *(GeneralEvent(now, f"listed {n}.", urgent=False) for n in range(45)),
    ]
    gate = threading.Event()
    w = war()
    model.replies[BLUE] = [held(gate, refused(502, "no luck"))]
    at(w, 0, held=1)
    base = capture(w, 1)
    at(w, 10, held=1)
    gate.set()
    checks(w)
    told = [event.text for event in of(game).events]
    assert len(told) == 40
    assert told[0] == "the oldest" and told[-1] == f"we took {base}"
    assert told[1:-1] == [f"listed {n}." for n in range(7, 45)]
