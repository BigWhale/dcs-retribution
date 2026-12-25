"""A dynamic campaign's generals at work in the window, against a fake companion.

Both sides have a general that may order CAPs only. The mission clock moves with the
snapshots the test sends; what the model answers is scripted for each side. What is
checked is what goes to the companion, the ATO and what is saved with the game.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtWidgets import QMessageBox, QPlainTextEdit  # noqa: E402

from game import persistency  # noqa: E402
from game.ato.flight import Flight  # noqa: E402
from game.ato.flightplans.patrolling import PatrollingFlightPlan  # noqa: E402
from game.ato.flighttype import FlightType  # noqa: E402
from game.ato.package import Package  # noqa: E402
from game.companionlink.commands import (  # noqa: E402
    CommandError,
    CompanionCommands,
    SpawnInfo,
    SpawnRequest,
)
from game.game import Game  # noqa: E402
from game.settings import CommanderMode  # noqa: E402
from game.theater import Player  # noqa: E402
from game.theater.controlpoint import Airfield  # noqa: E402
from game.warcommander import menu as menu_module  # noqa: E402
from game.warcommander.general import GeneralEvent, GeneralState  # noqa: E402
from game.warcommander.needs import NeedKey, NeedKind, find_needs  # noqa: E402
from qt_ui import (  # noqa: E402
    dynamicautosave,
    general,
    liberation_install,
    redirector,
)
from qt_ui.campaignmission import CampaignMission  # noqa: E402
from qt_ui.dialogs import Dialog  # noqa: E402
from qt_ui.flightlauncher import flight_locked  # noqa: E402
from qt_ui.models import GameModel  # noqa: E402
from qt_ui.simcontroller import SimController  # noqa: E402
from qt_ui.windows.QLiberationWindow import QLiberationWindow  # noqa: E402
from tests.companionlink.test_flightspawn import points, tasks, units  # noqa: E402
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
    Boxes,
    Window,
    app,
    boxes,
    commands,
    following,
    game,
    launched_flight,
    main_window,
    mtime,
    pumped_until,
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
        assert text.startswith("INTERCEPT X1 | by fighters from ")
        orders = [{"id": line_id, "size": "HEAVY"}]
        return {"assessment": "They come.", "plan": "Meet them.", "orders": orders}

    model.replies[BLUE] = [order]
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

        north = 25_000 - 200 * (seconds - 200)
        them = [plane(f"Strike 7-{n}", "Su-24M", 1, north + 100 * n) for n in (1, 2)]
        awacs = [plane("Eye-1", "E-3A", 2, 0)]
        return [
            {"name": "Strike 7", "id": 4711, "cat": 0, "side": 1, "units": them},
            {"name": "Eye", "id": 4712, "cat": 0, "side": 2, "units": awacs},
        ]

    for seconds in (200, 220):
        airborne.send(seconds, *groups(seconds))
        checks(airborne)
    [report] = model.reports(BLUE)
    assert " X1 detected\n" in report
    [result] = of(game).results
    assert result.startswith("INTERCEPT X1 HEAVY: ") and "refused" not in result
    [package] = rows(airborne.model(BLUE))
    return model, package


def test_scramble_is_launched(
    airborne: Airborne,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    scramble: tuple[Model, Package],
) -> None:
    """At once, and it names their groups from the start on."""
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


def test_news_of_what_is_gone_is_dropped(
    airborne: Airborne, game: Game, model: Model  # noqa: F811
) -> None:
    """The general is not asked about an incursion that was shot down meanwhile. One
    that nobody was told of is new when it comes back."""
    game.settings.commander_mode_red = CommanderMode.OFF
    model.replies[BLUE] = [orders(0)]
    base = next(cp for cp in game.theater.controlpoints if cp.captured is BLUE)

    def look(seconds: float, *seen: str) -> list[str]:
        """What waits to be reported."""
        planes = [
            {
                "name": name,
                "type": "Su-24M",
                "x": base.position.x + 5000,
                "y": base.position.y,
                "spd": 200,
                "inAir": True,
            }
            for name in seen
        ]
        group = {"name": "S", "id": 4711, "cat": 0, "side": 1, "units": planes}
        airborne.send(seconds, *([group] if seen else []))
        checks(airborne)
        return [event.text for event in of(game).events]

    assert look(200) == [] and len(model.reports(BLUE)) == 1
    assert look(210, "S-1") == ["X1 detected"]
    assert look(220) == ["X1 detected"], "lost from sight"
    assert look(200 + 60 * 4) == [] and len(model.reports(BLUE)) == 1
    assert look(200 + 60 * 5, "S-1") == [] and len(model.reports(BLUE)) == 2
    assert " X2 detected\n" in model.reports(BLUE)[1]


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


def test_scramble_does_not_wait_for_room(
    airborne: Airborne,  # noqa: F811
    game: Game,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    scramble: tuple[Model, Package],
) -> None:
    """When the room it was ordered with is gone, it is given up at once."""
    game.settings.commander_limit_blue = 0
    airborne.launcher.check()
    airborne.commander.check()
    assert not game.blue.ato.packages and not commands.requests
    [told] = [e.text for e in of(game).events if "INTERCEPT X1" in e.text]
    assert told.endswith("no room under the limit")


@dataclass
class OnStation:
    """Blue's CAP, a pair in the mission as `name`, whose general sends it to another
    base when it is asked."""

    a: Airborne
    commands: FakeCommands
    model: Model
    package: Package
    name: str
    need: NeedKey
    gate: threading.Event = field(default_factory=threading.Event)
    #: Those that ran before: another test may have left some.
    others: list[threading.Thread] = field(default_factory=threading.enumerate)

    @property
    def flight(self) -> Flight:
        [flight] = self.package.flights
        return flight

    @property
    def sent(self) -> list[dict[str, Any]]:
        """The groups asked for since it is on station."""
        with self.commands.lock:
            return [body for body, _ in self.commands.requests]

    def busy(self) -> bool:
        return self.a.commander.redirector.busy

    def working(self) -> bool:
        """Whether a worker thread of its redirect still runs."""
        return any(
            t.name.startswith("redirect ") and t not in self.others
            for t in threading.enumerate()
        )

    def group(self, name: str) -> dict[str, Any]:
        """The flight's group as a snapshot has it: near the start of its track."""
        plan = self.flight.flight_plan
        assert isinstance(plan, PatrollingFlightPlan)
        start = plan.layout.patrol_start.position
        planes = [
            {
                "name": unit,
                "type": "Plane",
                "x": start.x + 500 * n,
                "y": start.y,
                "alt": 7000 + 100 * n,
                "hdg": 70,
                "spd": 220,
                "fuel": 0.8 - 0.2 * n,
                "inAir": True,
            }
            for n, unit in enumerate(
                self.a.game.live.name_map.flight_units(self.flight)
            )
        ]
        return {"name": name, "id": 500, "cat": 0, "side": 2, "units": planes}

    def order(self) -> None:
        """The general's order; the group is asked to leave the mission, which is not
        answered until the `gate` is set."""
        self.commands.despawn_gate = self.gate
        self.a.commander.check()
        self.a.w.wait_for(lambda: not asking())
        self.a.w.pump()  # the answer may have come since the last one
        self.a.commander.check()
        [result] = of(self.a.game).results
        assert " to CAP " in result and result.endswith(": done")
        self.a.w.wait_for(lambda: len(self.commands.despawns) == 1)

    def answered(self) -> None:
        """The removal is answered, and what follows from it is done."""
        self.gate.set()
        self.a.w.wait_for(lambda: not self.busy())

    def told(self) -> str:
        """What the general's next report says happened."""
        self.a.commander.decide_now(BLUE)
        checks(self.a)
        return self.model.reports(BLUE)[-1].split("BASES")[0]


@pytest.fixture
def on_station(
    airborne: Airborne,  # noqa: F811
    game: Game,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> OnStation:
    monkeypatch.setattr(menu_module, "MENU_BUDGET_S", 60)
    monkeypatch.setattr(redirector, "RETRY_MS", 50)
    package = airborne.cap(0, 200, pairs=1)
    airborne.fly(205)
    [flight] = package.flights
    assert flight.launched and flight.live_group_name and package.need
    model = Model(commands)

    def order(body: dict[str, Any]) -> dict[str, Any]:
        lines = body["user"].split("\nMENU")[1].splitlines()
        line = next(ln for ln in lines if " REDIRECT " in ln and " to CAP " in ln)
        ordered = [{"id": line.split()[0], "size": "NORMAL"}]
        return {"assessment": "", "plan": "Go east.", "orders": ordered}

    model.replies[BLUE] = [order]
    name = flight.live_group_name
    s = OnStation(airborne, commands, model, package, name, package.need)
    commands.groups[name] = 2
    commands.requests.clear()
    commands.lists.clear()
    airborne.send(1500, s.group(name))
    game.settings.commander_mode_blue = CommanderMode.GENERAL
    return s


def test_redirect_keeps_fuel_and_weapons(
    on_station: OnStation, game: Game, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The old group is removed, then the new one spawned where it was. Meanwhile
    nobody else takes the flight."""
    s, flight, package = on_station, on_station.flight, on_station.package
    squadron = flight.squadron
    books = squadron.untasked_aircraft, len(squadron.available_pilots)
    pilots = list(flight.roster.iter_pilots())
    seen = s.group(s.name)["units"]
    old_plan = flight.flight_plan
    s.commands.statuses = ["waiting"]

    s.order()
    assert s.commands.despawns[0][0] == {"name": s.name} and not s.sent
    assert flight.flight_plan is old_plan and package.need == s.need
    assert flight.live_group_name == s.name
    assert s.busy() and flight_locked(flight)
    assert not s.a.remover.may_remove(flight)
    redirector_ = s.a.commander.redirector
    assert redirector_.to_cap(flight, find_needs(game, BLUE, _now(s))[0]) is not None
    monkeypatch.setattr(Dialog, "game_model", s.a.w.game_model)
    monkeypatch.setattr(Dialog, "edit_package_dialog", None)
    model = s.a.model(BLUE)
    Dialog.open_edit_package_dialog(model.package_models.acquire(package))
    assert Dialog.edit_package_dialog is None

    s.gate.set()
    s.a.w.wait_for(lambda: len(s.sent) == 1)
    [request] = s.sent
    assert flight.live_group_name == request["name"] != s.name
    made = units(request["group"])
    full = flight.unit_type.dcs_unit_type.fuel_max
    for unit, was in zip(made, seen, strict=True):
        assert (unit["x"], unit["y"], unit["alt"]) == (was["x"], was["y"], was["alt"])
        assert unit["payload"]["fuel"] == pytest.approx(was["fuel"] * full)
    plan = flight.flight_plan
    assert isinstance(plan, PatrollingFlightPlan)
    track = plan.layout.patrol_start.position
    hold = next(
        p
        for p in points(request["group"])
        if "EngageTargets" in [t["id"] for t in tasks(p)]
    )
    assert (hold["x"], hold["y"]) == (track.x, track.y)
    assert package.need is not None and package.need != s.need
    needs = {n.key: n.cover for n in find_needs(game, BLUE, _now(s))}
    assert needs[s.need] is None and needs[package.need] is package
    assert list(flight.roster.iter_pilots()) == pilots
    assert books == (squadron.untasked_aircraft, len(squadron.available_pilots))
    assert flight.id in {f.id for e in s.a.w.map_events for f in e.updated_flights}
    assert s.busy() and not s.a.remover.may_remove(flight), "not in the mission yet"

    # A spawn confirmed is not over until a snapshot has it: Continue needs that.
    launched_at = flight.launched_at
    s.commands.statuses = ["spawned"]
    s.a.w.wait_for(lambda: flight.launched_at != launched_at)
    assert s.busy()
    s.a.send(1510, s.group(request["name"]))
    assert not s.busy() and s.a.remover.may_remove(flight)
    assert game.blue.ato.packages == [package] and len(s.commands.despawns) == 1
    assert "not redirected" not in s.told()


def test_window_after_a_redirect(on_station: OnStation) -> None:
    """The base it left and the one it goes to are right without a pass."""
    s = on_station
    s.order()
    window = war_window(s.a)
    panel = window.panels[BLUE]

    def state(need: Optional[NeedKey]) -> str:
        return table_rows(panel)[row_of(s.a.game, need)][2]

    assert state(s.need) == "Flying"
    s.gate.set()
    s.a.w.wait_for(lambda: state(s.need) == "Not ordered")
    assert state(s.package.need) == "Flying"


def _now(s: OnStation) -> datetime:
    return s.a.game.conditions.start_time + timedelta(seconds=1500)


def test_redirected_flight_ends(
    on_station: OnStation, game: Game
) -> None:  # noqa: F811
    s, flight = on_station, on_station.flight
    old = game.live.name_map.flight_units(flight)
    squadron = flight.squadron
    owned = squadron.owned_aircraft
    s.order()
    s.gate.set()
    s.a.w.wait_for(lambda: len(s.sent) == 1)
    s.a.entries(
        *(
            entry(n, "dead", unit={"name": name, "type": "Plane", "side": 2})
            for n, name in enumerate(old, start=1)
        )
    )
    assert squadron.owned_aircraft == owned and s.package.flights == [flight]
    s.a.land(3, flight)
    assert not game.blue.ato.packages
    s.a.send(1510)
    s.a.w.wait_for(lambda: not s.busy())
    s.a.commander.check()
    assert squadron.owned_aircraft == owned and len(s.commands.despawns) == 1


@pytest.mark.parametrize("there", [True, False])
@pytest.mark.parametrize("status", [404, 409, 503])
def test_redirect_failures_of_the_removal(
    on_station: OnStation, game: Game, status: int, there: bool  # noqa: F811
) -> None:
    """Nothing is spawned, and the flight goes on as before. When the next snapshot has
    no such group, it was removed after all, or is gone: its aircraft are free."""
    s, flight = on_station, on_station.flight
    plan = flight.flight_plan
    squadron = flight.squadron
    owned, free = squadron.owned_aircraft, squadron.untasked_aircraft
    s.order()
    if status == 404:
        s.commands.groups.clear()
    else:
        s.commands.despawn_refuse = status
    s.answered()
    assert flight.flight_plan is plan and s.package.need == s.need
    assert (flight.launched, flight.live_group_name) == (True, s.name)
    assert flight.redirected_at is None
    assert s.a.remover.may_remove(flight)

    s.commands.despawn_refuse = None
    s.a.commander.check()
    assert len(s.commands.despawns) == 1, "not by a snapshot from before"
    s.a.send(1510, *([s.group(s.name)] if there else []))
    s.a.commander.check()
    s.a.w.wait_for(lambda: not s.a.remover.removing)
    assert not s.sent
    assert game.blue.ato.packages == ([s.package] if there else [])
    assert squadron.owned_aircraft == owned
    assert squadron.untasked_aircraft == free + (0 if there else 2)
    told = s.told()
    assert told.count("was not redirected: ") == 1
    assert ("removed from the mission: " in told) is not there


@pytest.mark.parametrize("times", [1, 2])
@pytest.mark.parametrize("how", ["refused", "failed"])
def test_redirect_failures_of_the_spawn(
    on_station: OnStation, game: Game, how: str, times: int  # noqa: F811
) -> None:
    """It is tried once more. Then the aircraft are free, and none is lost."""
    s, flight = on_station, on_station.flight
    squadron = flight.squadron
    owned, free = squadron.owned_aircraft, squadron.untasked_aircraft
    if how == "refused":
        s.commands.refuse = (409, "not now")
    else:
        s.commands.statuses = ["failed", "spawned"][: 3 - times]
    s.order()
    s.gate.set()
    s.a.w.wait_for(lambda: len(s.sent) == 1)
    if times == 1:
        s.commands.refuse = None
    s.a.w.wait_for(lambda: len(s.sent) == 2)
    assert s.sent[0] == s.sent[1]
    if times == 1:
        s.a.send(1510, s.group(s.sent[1]["name"]))
        s.a.w.wait_for(lambda: not s.busy())
        assert game.blue.ato.packages == [s.package]
        assert "not redirected" not in s.told()
        return
    s.a.w.wait_for(lambda: not s.busy())
    assert not game.blue.ato.packages and flight.taken_away
    assert squadron.owned_aircraft == owned
    assert squadron.untasked_aircraft == free + 2
    told = s.told()
    assert told.count("was not redirected: ") == 1 and "was lost" not in told
    assert len(s.sent) == 2


@pytest.mark.parametrize("log", ["in time", "too late", "mission gone", "game gone"])
def test_loss_just_before_the_removal(
    on_station: OnStation,
    game: Game,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log: str,
) -> None:
    """The mission has one aircraft less than the event log says: it is not brought
    back, and it is a loss whenever the log has it."""
    monkeypatch.setattr(redirector, "DEATHS_WITHIN_S", 1 if log == "too late" else 5)
    s, flight = on_station, on_station.flight
    squadron = flight.squadron
    owned, free = squadron.owned_aircraft, squadron.untasked_aircraft
    _, second = game.live.name_map.flight_units(flight)
    first_pilot, second_pilot = flight.roster.iter_pilots()
    assert second_pilot is not None
    s.commands.groups[s.name] = 1
    s.order()
    s.gate.set()
    s.a.w.wait_for(lambda: not s.working())
    s.a.w.pump()
    assert s.busy() and not s.sent and flight.live_group_name == s.name

    if log == "mission gone":
        s.a._next(event("state", state(game, 9, boot="b2", own=False)))
    elif log == "game gone":
        other = save_and_load(game, tmp_path / "other.retribution")
        s.a.commander.set_game(GameModel(other, SimController(other)))
    if log != "in time":
        s.a.w.wait_for(lambda: not s.busy())
        s.a.w.pump()
        assert not s.sent and not s.working()
    if log.endswith("gone"):
        assert s.package.flights == [flight] and s.package.need == s.need
        return
    if log == "too late":
        assert not game.blue.ato.packages and squadron.owned_aircraft == owned

    s.a.entries(entry(1, "dead", unit={"name": second, "type": "Plane", "side": 2}))
    if log == "in time":
        s.a.w.wait_for(lambda: len(s.sent) == 1)
        [unit] = units(s.sent[0]["group"])
        assert unit["alt"] == 7000, "the first one"
        assert list(flight.roster.iter_pilots()) == [first_pilot]
        assert squadron.untasked_aircraft == free
    else:
        assert squadron.untasked_aircraft == free + 1
        assert s.told().count("was not redirected: ") == 1
    assert squadron.owned_aircraft == owned - 1
    assert not second_pilot.alive and len(s.sent) == (log == "in time")


@pytest.mark.parametrize("there", [True, False])
def test_redirect_not_confirmed(
    on_station: OnStation, game: Game, there: bool  # noqa: F811
) -> None:
    """It may still appear, so it is not sent twice; the next snapshot decides."""
    s = on_station
    s.commands.statuses = ["waiting"]
    s.a.launcher.confirm_cap_s = 0.1
    s.order()
    s.answered()
    [request] = s.sent
    assert game.blue.ato.packages == [s.package]
    s.a.send(1510, *([s.group(request["name"])] if there else []))
    s.a.commander.check()
    s.a.w.wait_for(lambda: not s.a.remover.removing)
    assert game.blue.ato.packages == ([s.package] if there else [])
    assert len(s.sent) == 1
    asked_to_go = [body["name"] for body, _ in s.commands.despawns]
    assert asked_to_go == [s.name] + ([] if there else [request["name"]])


def test_redirect_whose_spawn_is_not_answered(
    on_station: OnStation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The companion has accepted it: it is followed, not sent again."""
    s = on_station
    spawn = CompanionCommands.spawn

    def answer_lost(commands: CompanionCommands, request: SpawnRequest) -> str:
        spawn(commands, request)
        s.commands.spawns = [
            SpawnInfo(1, request.name, request.country, "waiting", None, ())
        ]
        raise CommandError(None, "the companion went silent")

    monkeypatch.setattr(CompanionCommands, "spawn", answer_lost)
    launched_at = s.flight.launched_at
    s.order()
    s.gate.set()
    s.a.w.wait_for(lambda: s.flight.launched_at != launched_at)
    assert len(s.sent) == 1 and s.flight.live_group_name == s.sent[0]["name"]


@pytest.mark.parametrize("when", ["removal", "spawn", "second spawn"])
@pytest.mark.parametrize("then", ["mission", "mission, not seen yet", "game"])
def test_redirect_ends_with_its_mission(
    on_station: OnStation,
    game: Game,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
    then: str,
) -> None:
    """Another mission or game comes while the flight is out of the mission: nothing is
    spawned into it, and the next redirect is not held up."""
    s = on_station
    if when == "second spawn":
        monkeypatch.setattr(redirector, "RETRY_MS", 300)
        s.commands.refuse = (409, "not now")
    elif when == "spawn":
        s.commands.statuses = ["waiting"]
    s.order()
    if when != "removal":
        s.gate.set()
        s.a.w.wait_for(lambda: len(s.sent) == 1)
    before = len(s.sent)
    s.commands.spawns_mission = ("b2", 1, 60.0)
    if then == "mission":
        s.a._next(event("state", state(game, 9, boot="b2", own=False)))
        s.a.w.wait_for(lambda: game.live.current == ("b2", 1))
    elif then == "game":
        other = save_and_load(game, tmp_path / "other.retribution")
        s.a.commander.set_game(GameModel(other, SimController(other)))
    s.commands.statuses = ["failed"]
    if then != "mission, not seen yet":
        assert not s.busy()
    s.gate.set()
    s.a.w.wait_for(lambda: not s.busy() and not s.working())
    s.a.w.pump()
    assert len(s.sent) == before
    assert not s.busy() and s.package.flights


def test_continue_waits_for_a_redirect(
    on_station: OnStation, game: Game, boxes: Boxes  # noqa: F811
) -> None:
    """The flight goes on from where it is, with its new orders: not from its field, nor
    with the old ones."""
    s, w = on_station, on_station.a.w
    w.top_panel()  # the window's side of each game update
    mission = CampaignMission(
        w.game_model,
        w.game_model.sim_controller,
        w.link,
        redirecting=s.busy,
    )
    s.order()
    boxes.answer = QMessageBox.StandardButton.Ok

    def go_on() -> None:
        s.gate.set()
        if s.sent and s.flight.live_group_name == s.sent[0]["name"]:
            group = s.group(s.sent[0]["name"])
            start = game.conditions.start_time - timedelta(minutes=50)
            now = state(game, 50, start=start + timedelta(seconds=1510), groups=[group])
            s.a._next(event("state", now))
            timer.stop()

    timer = QTimer()
    timer.timeout.connect(go_on)  # type: ignore[attr-defined]
    timer.start(50)
    mission.continue_()
    assert not s.busy()
    w.wait_for(lambda: len(s.commands.loads) == 1)
    assert game.blue.ato.packages == [s.package]
    assert s.package.need is not None and s.package.need != s.need
    assert s.flight.launched and s.flight.live_group_name is not None


def test_no_save_halfway(
    app: Any,  # noqa: F811
    serve: Callable[..., FakeCompanion],
    main_window: Callable[..., QLiberationWindow],  # noqa: F811
    game: Game,  # noqa: F811
    commands: FakeCommands,  # noqa: F811
    boxes: Boxes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Neither by hand nor by itself while the group is out of the mission."""
    use_commands(monkeypatch, commands)
    monkeypatch.setattr(dynamicautosave, "QUIT_WAIT_S", 0.2)
    commands.despawn_gate = gate = threading.Event()
    commands.groups["LIVE 1"] = 2
    commands.statuses = ["spawned"]
    plane = {"type": "F-16C_50", "x": 0, "y": 0, "alt": 7000, "spd": 200, "inAir": True}
    planes = [{"name": f"LIVE 1-{n}", **plane} for n in (1, 2)]
    group = {"name": "LIVE 1", "cat": 0, "side": 2, "units": planes}
    shown = event("state", state(game, 1, groups=[group]))
    fake = serve([shown, threading.Event()])
    win = main_window(fake, game)
    pumped_until(app, lambda: following(game) and game.live.cursor == 0)
    pumped_until(app, lambda: win.flight_launcher.receiving)
    flight = launched_flight(game)
    needs = find_needs(game, BLUE, game.conditions.start_time)
    caps = [n for n in needs if n.key.kind is NeedKind.CAP]
    flight.package.need = caps[0].key
    flight.set_flight_type(FlightType.BARCAP)
    game.savepath = str(tmp_path / "by-hand.retribution")
    # No preferences of the user are written.
    monkeypatch.setattr(liberation_install, "setup_last_save_file", lambda _path: None)
    monkeypatch.setattr(liberation_install, "save_config", lambda: None)
    autosave = mtime(persistency.dynamic_autosave_path())

    redirector_ = win.war_commander.redirector
    assert redirector_.to_cap(flight, caps[1]) is None
    win.saveGame()
    assert boxes.shown[-1][:2] == ("warning", "Not saved")
    assert not Path(game.savepath).exists()
    win.dynamic_autosave.autosave_now()
    assert mtime(persistency.dynamic_autosave_path()) == autosave

    gate.set()
    monkeypatch.setattr(dynamicautosave, "QUIT_WAIT_S", 5)
    win.saveGame()
    assert Path(game.savepath).exists() and len(commands.requests) == 1
    assert flight.live_group_name == commands.requests[0][0]["name"]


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
    """The newest 40 are kept."""
    game.settings.commander_mode_red = CommanderMode.OFF
    now = game.conditions.start_time
    of(game).events = [GeneralEvent(now, f"told {n}.") for n in range(45)]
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
    assert told == [*(f"told {n}." for n in range(6, 45)), f"we took {base}"]
