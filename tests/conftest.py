"""What the tests share: the fakes of the companion's two ports, the saved
games folder, and games generated headless as the new game wizard does.

The link fake (`FakeCompanion`) serves `GET /v1/hello`, `GET /v1/stream` and
`GET /v1/events` from a real HTTP server on 127.0.0.1, one script per stream
connection, with the field names of the companion's minute snapshots and of
its event log. The command fake (`FakeCommands`) answers `POST /v1/spawn`,
`GET /v1/spawns`, `GET /v1/spawns/{id}`, `POST /v1/despawn`, `POST /v1/damage`,
`POST /v1/repair`, `POST /v1/mission/load` and `POST /v1/ask` as the companion does
(`docs/reference/campaign.md`, Command port).

A game is generated from a campaign shipped with Retribution, created as the
new game wizard does: the flag first, then `begin_turn_0`.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Union
from urllib.parse import parse_qs, urlsplit

import pytest

from game import persistency
from game.ato.flight import Flight
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.ato.starttype import StartType
from game.campaignloader.campaign import Campaign, DEFAULT_BUDGET
from game.companionlink.commands import SpawnInfo
from game.factions import FACTIONS
from game.game import Game
from game.migrator import Migrator
from game.settings import Settings
from game.sim.missionsimulation import MissionSimulation
from game.squadrons import Squadron
from game.theater import ControlPoint, Player
from game.theater.start_generator import GameGenerator, GeneratorSettings, ModSettings
from game.warcommander.army import BattleGroup
from game.warcommander.convoys import Production
from game.warcommander.tactics import weight
from pydcs_extensions import load_mods

# Games.

#: The campaign `new_game` generates when given none.
CAMPAIGN = Path("resources/campaigns/battle_of_abu_dhabi.yaml")


@pytest.fixture(scope="module")
def saved_games(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from qt_ui.main import inject_custom_payloads

    folder = tmp_path_factory.mktemp("saved_games")
    # persistency creates missing folders with mode 755 *decimal*, which leaves
    # them unlistable; mission generation lists the kneeboards folder.
    (folder / "Retribution" / "Kneeboards").mkdir(parents=True)
    persistency.setup(str(folder), False, 16880)
    load_mods()
    inject_custom_payloads(folder)
    return folder


def new_game(
    dynamic: bool,
    squadrons_start_full: bool,
    campaign_file: Path = CAMPAIGN,
    player_faction: Optional[str] = None,
) -> Game:
    """A new game of the campaign, the player's faction the campaign's
    recommended one unless named."""
    campaign = Campaign.from_file(campaign_file)
    theater = campaign.load_theater(False)
    game = GameGenerator(
        FACTIONS[player_faction or campaign.recommended_player_faction],
        FACTIONS[campaign.recommended_enemy_faction],
        theater,
        campaign.load_air_wing_config(theater),
        Settings(),
        GeneratorSettings(
            start_date=datetime(2015, 6, 1),
            start_time=campaign.recommended_start_time,
            player_budget=DEFAULT_BUDGET,
            enemy_budget=DEFAULT_BUDGET,
            inverted=False,
            advanced_iads=theater.iads_network.advanced_iads,
            no_carrier=False,
            no_lha=False,
            no_player_navy=False,
            no_enemy_navy=False,
            squadrons_start_full=squadrons_start_full,
            tgo_config=campaign.load_ground_forces_config(),
            carrier_config=campaign.load_carrier_config(),
        ),
        ModSettings(**{f: False for f in ModSettings.__dataclass_fields__}),
    ).generate()
    game.dynamic_campaign = dynamic
    game.begin_turn_0(squadrons_start_full=squadrons_start_full)
    return game


def squadrons(game: Game) -> list[Squadron]:
    return [s for c in (game.blue, game.red) for s in c.air_wing.iter_squadrons()]


def plan_by_hand(game: Game, count: int, squadron: Squadron | None = None) -> Flight:
    if squadron is None:
        squadron = next(
            s
            for s in game.blue.air_wing.iter_squadrons()
            if s.untasked_aircraft >= 2 * count
        )
    package = Package(squadron.location, game.db.flights, auto_asap=True)
    flight = Flight(package, squadron, count, FlightType.BARCAP, StartType.COLD, None)
    package.add_flight(flight)
    flight.recreate_flight_plan()
    package.set_tot_asap(game.conditions.start_time)
    squadron.coalition.ato.add_package(package)
    return flight


def save_and_load(game: Game, path: Path) -> Game:
    """Saves the game to `path` and loads it again, as opening a save does."""
    game.savepath = str(path)
    assert persistency.save_game(game)
    loaded = persistency.load_game(game.savepath)
    assert loaded is not None
    Migrator(loaded, is_liberation=False)
    return loaded


def generate_starting_mission(game: Game, folder: Path) -> MissionSimulation:
    """Writes the mission as Begin Campaign does."""
    sim = MissionSimulation(game)
    sim.begin_simulation()
    sim.generate_miz(folder / "start.miz")
    return sim


# The supply of a dynamic campaign's armies.


def short_of_vehicles(game: Game, player: Player) -> ControlPoint:
    """One of the side's bases at the front misses 12 vehicles, and 10 are made: a
    convoy for it is due at the next look, and no other, as the bases in the rear have
    nothing in reserve. The base."""
    bases = list(game.theater.control_points_for(player))
    for cp in bases:
        if not cp.has_frontline:
            cp.base.armor = {}
    base = next(cp for cp in bases if cp.has_frontline)
    base.base.armor = game.war.army.count_at(base)
    fighting = next(t for t in base.base.armor if weight(t) > 0)
    base.base.commission_units({fighting: 18})
    game.war.army.production[player] = Production(progress=10.0)
    return base


def convoy_of(game: Game, player: Player) -> BattleGroup:
    [group] = [
        g for g in game.war.army.groups if g.convoy is not None and g.player is player
    ]
    return group


def group_in_mission(group: BattleGroup, group_id: int = 700) -> dict[str, Any]:
    """The snapshot's group of a battle group, its units at their places."""
    units = []
    for i, unit in enumerate(group.units, start=1):
        assert unit.place is not None
        units.append(
            {
                "name": unit.name,
                "id": 10 * group_id + i,
                "type": unit.unit_type.dcs_unit_type.id,
                "x": unit.place.x,
                "y": unit.place.y,
            }
        )
    side = 2 if group.player.is_blue else 1
    return {
        "name": group.name,
        "cat": 2,
        "id": group_id,
        "side": side,
        "units": units,
    }


# The link: the companion's data port.

TOKEN = "tok-1"

#: Ends the stream connection that reads it.
CLOSE = object()

#: What a stream connection sends: event text, CLOSE, or an Event to wait for.
Item = Union[str, object, threading.Event]


class FakeCompanion:
    """The companion's data port: hello, the stream (one script per stream
    connection) and the event log's `entries`, recording each `after` and
    `limit` asked."""

    def __init__(self, scripts: Optional[list[list[Item]]] = None) -> None:
        self.scripts: list[list[Item]] = scripts or []
        self.entries: list[dict[str, Any]] = []
        self.afters: list[int] = []
        self.limits: list[int] = []
        self.closing = threading.Event()
        self.lock = threading.Lock()
        self.streams = 0
        self.refused = 0
        #: How many hellos, from the first, leave out `lastSeq`.
        self.hellos_without_last = 0
        #: The hello's `linked` (the hook link is up), `boot` and `session`.
        self.linked = True
        self.boot = "b1"
        self.session = 1
        self.server: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self, port: int = 0) -> None:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    with fake.lock:
                        fake.refused += 1
                    self.answer(401, {"error": "unauthorized"})
                    return
                url = urlsplit(self.path)
                if url.path == "/v1/hello":
                    hello: dict[str, Any] = {
                        "protocol": 1,
                        "boot": fake.boot,
                        "session": fake.session,
                        "modelTime": 5,
                        "linked": fake.linked,
                        "lastSeq": fake.last_seq(),
                    }
                    with fake.lock:
                        if fake.hellos_without_last > 0:
                            fake.hellos_without_last -= 1
                            del hello["lastSeq"]
                    self.answer(200, hello)
                elif url.path == "/v1/events":
                    query = parse_qs(url.query)
                    after = int(query.get("after", ["0"])[0])
                    limit = int(query.get("limit", ["500"])[0])
                    with fake.lock:
                        fake.afters.append(after)
                        fake.limits.append(limit)
                        page = [e for e in fake.entries if e["seq"] > after][:limit]
                    self.answer(
                        200,
                        {
                            "boot": "b1",
                            "session": 1,
                            "modelTime": 5,
                            "lastSeq": fake.last_seq(),
                            "entries": page,
                        },
                    )
                elif url.path == "/v1/stream":
                    with fake.lock:
                        n = fake.streams
                        fake.streams += 1
                    script = fake.scripts[n] if n < len(fake.scripts) else []
                    self.stream(script)
                else:
                    self.answer(404, {"error": "not found"})

            def answer(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                if status == 401:
                    self.send_header("WWW-Authenticate", "Bearer")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def stream(self, script: list[Item]) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for item in script:
                        if item is CLOSE:
                            return
                        if isinstance(item, threading.Event):
                            while not item.wait(0.02):
                                if fake.closing.is_set():
                                    return
                            continue
                        assert isinstance(item, str)
                        self.wfile.write(item.encode())
                        self.wfile.flush()
                    fake.closing.wait()
                except OSError:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        server.daemon_threads = False
        self.server = server
        self.thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    def last_seq(self) -> int:
        with self.lock:
            return self.entries[-1]["seq"] if self.entries else 0

    def add(self, *seqs: int) -> None:
        with self.lock:
            self.entries.extend(entry(n) for n in seqs)

    @property
    def address(self) -> str:
        assert self.server is not None
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.closing.set()
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join()


def event(kind: str, data: str) -> str:
    return f"event: {kind}\ndata: {data}\n\n"


def entry(seq: int, kind: str = "dead", **extra: Any) -> dict[str, Any]:
    e: dict[str, Any] = {
        "seq": seq,
        "kind": kind,
        "boot": "b1",
        "session": 1,
        "modelTime": 2334.5 + seq,
        "time": "2026-11-21T19:40:12.345Z",
        "hookN": seq,
        "unit": {"name": f"Tank-{seq}", "type": "T-55", "side": 1},
        "pos": {"x": 100.0, "y": 200.0, "alt": 12.3, "lat": 26.1, "lon": 56.2},
    }
    e.update(extra)
    return e


@pytest.fixture
def fakes() -> Iterator[list[FakeCompanion]]:
    made: list[FakeCompanion] = []
    yield made
    for fake in made:
        fake.close()


@pytest.fixture
def serve(
    fakes: list[FakeCompanion],
) -> Callable[..., FakeCompanion]:
    def start(*scripts: list[Item], port: int = 0) -> FakeCompanion:
        fake = FakeCompanion(list(scripts))
        fake.start(port)
        fakes.append(fake)
        return fake

    return start


# The command port.

COMMAND_TOKEN = "tok-c"


def listed(spawn: SpawnInfo, boot: str, session: int) -> dict[str, Any]:
    """A spawn as `GET /v1/spawns` lists it: `done` and `result` only when
    set, `done` UTC to the millisecond."""
    entry: dict[str, Any] = {
        "id": f"s-{spawn.number}",
        "name": spawn.name,
        "country": spawn.country,
        "category": "plane",
        "mission": {"boot": boot, "session": session},
        "status": spawn.status,
        "asked": "2026-11-22T09:14:00.000Z",
    }
    if spawn.done is not None:
        entry["done"] = (
            spawn.done.astimezone(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
    if spawn.units:
        entry["result"] = {
            "group": spawn.name,
            "id": 7000 + spawn.number,
            "units": [
                {"name": name, "id": 9000 + i} for i, name in enumerate(spawn.units)
            ],
        }
    return entry


class FakeCommands:
    """The companion's command port: spawn requests and their records,
    damage, mission loads and prompts for the model."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[tuple[dict[str, Any], dict[str, str]]] = []
        #: The answer to the next POST /v1/spawn, or None for 202 `spawn_id`. With the
        #: status 0 the connection closes without an answer.
        self.refuse: Optional[tuple[int, str]] = None
        #: The id every spawn is given.
        self.spawn_id = "s-1"
        #: The statuses GET /v1/spawns/<spawn_id> gives, in turn; the last
        #: repeats.
        #: "http:503" answers that HTTP status with an error instead.
        self.statuses: list[str] = []
        #: The groups POST /v1/despawn removes, with their units; others 404.
        self.groups: dict[str, int] = {}
        #: The status every POST /v1/despawn answers with an error, or None.
        self.despawn_refuse: Optional[int] = None
        #: POST /v1/despawn answers only once this is set, if there is one.
        self.despawn_gate: Optional[threading.Event] = None
        #: The bodies and headers of POST /v1/despawn, in order.
        self.despawns: list[tuple[dict[str, Any], dict[str, str]]] = []
        #: The spawns GET /v1/spawns lists.
        self.spawns: list[SpawnInfo] = []
        #: The mission GET /v1/spawns describes: (boot, session, modelTime).
        self.spawns_mission: tuple[str, int, float] = ("b1", 1, 2401.2)
        #: The headers of GET /v1/spawns, in order.
        self.lists: list[dict[str, str]] = []
        #: The files POST /v1/mission/load was asked for, in order.
        self.loads: list[str] = []
        #: The answer to every POST /v1/mission/load, or None for 202.
        self.load_refuse: Optional[tuple[int, str]] = None
        #: The bodies of POST /v1/damage, in order.
        self.damages: list[dict[str, Any]] = []
        #: The names POST /v1/damage applies; the others are skipped `full`.
        self.damageable: set[str] = set()
        #: The answer to POST /v1/damage once `damage_ok` calls were
        #: answered 200, or None for 200 always.
        self.damage_refuse: Optional[tuple[int, str]] = None
        self.damage_ok = 0
        #: The bodies of POST /v1/repair, in order.
        self.repairs: list[dict[str, Any]] = []
        #: The answer to every POST /v1/repair, or None for 200.
        self.repair_refuse: Optional[tuple[int, str]] = None
        #: POST /v1/repair answers only once this is set, if there is one.
        self.repair_gate: Optional[threading.Event] = None
        #: The bodies of POST /v1/order, in order.
        self.orders: list[dict[str, Any]] = []
        #: The answer to every POST /v1/order for a group of that name, else 200.
        self.order_refuse: dict[str, tuple[int, str]] = {}
        #: POST /v1/order answers only once this is set, if there is one.
        self.order_gate: Optional[threading.Event] = None
        #: The bodies of POST /v1/ask, in order.
        self.asks: list[dict[str, Any]] = []
        #: What the model answers to such a body, or the status and error the
        #: companion does. It runs on the request's thread, so it may wait.
        self.model: Callable[[dict[str, Any]], Union[tuple[int, str], Any]] = (
            lambda _body: {"assessment": "", "plan": "", "orders": []}
        )
        self.server: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    def start(self, port: int = 0) -> None:
        """Serves on `port` (0: any free one); started again after `close`
        on the same port, the companion is back."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                pass

            def authorized(self) -> bool:
                if self.headers.get("Authorization") == f"Bearer {COMMAND_TOKEN}":
                    return True
                self.answer(401, {"error": "unauthorized"})
                return False

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if not self.authorized():
                    return
                if self.path == "/v1/despawn":
                    self.despawn(json.loads(raw))
                    return
                if self.path == "/v1/mission/load":
                    self.load_mission(json.loads(raw))
                    return
                if self.path == "/v1/damage":
                    self.damage(json.loads(raw))
                    return
                if self.path == "/v1/repair":
                    self.repair(json.loads(raw))
                    return
                if self.path == "/v1/order":
                    self.order(json.loads(raw))
                    return
                if self.path == "/v1/ask":
                    self.ask(json.loads(raw))
                    return
                if self.path != "/v1/spawn":
                    self.answer(404, {"error": "not found"})
                    return
                with fake.lock:
                    fake.requests.append((json.loads(raw), dict(self.headers)))
                    refuse = fake.refuse
                if refuse is not None:
                    if refuse[0]:
                        self.answer(refuse[0], {"error": refuse[1]})
                    return
                self.answer(202, {"id": fake.spawn_id})

            def do_GET(self) -> None:
                if not self.authorized():
                    return
                if self.path == "/v1/spawns":
                    self.list_spawns()
                    return
                if self.path != f"/v1/spawns/{fake.spawn_id}":
                    self.answer(
                        404, {"error": f"no spawn {self.path.rsplit('/', 1)[-1]}"}
                    )
                    return
                with fake.lock:
                    status = (
                        fake.statuses.pop(0)
                        if len(fake.statuses) > 1
                        else fake.statuses[0]
                    )
                if status.startswith("http:"):
                    self.answer(int(status[5:]), {"error": "not now"})
                    return
                spawn: dict[str, Any] = {
                    "id": fake.spawn_id,
                    "name": "LINK 1",
                    "country": 2,
                    "category": "plane",
                    "mission": {"boot": "b1", "session": 1},
                    "status": status,
                    "asked": "2026-11-22T10:00:00.000Z",
                }
                if status == "failed":
                    spawn["reason"] = "campaign_spawn: group name in use"
                self.answer(
                    200,
                    {"boot": "b1", "session": 1, "modelTime": 2401.2, "spawn": spawn},
                )

            def list_spawns(self) -> None:
                with fake.lock:
                    fake.lists.append(dict(self.headers))
                    boot, session, model_time = fake.spawns_mission
                    spawns = [listed(s, boot, session) for s in fake.spawns]
                self.answer(
                    200,
                    {
                        "boot": boot,
                        "session": session,
                        "modelTime": model_time,
                        "spawns": spawns,
                    },
                )

            def load_mission(self, body: dict[str, Any]) -> None:
                with fake.lock:
                    fake.loads.append(str(body.get("file")))
                    refuse = fake.load_refuse
                if refuse is not None:
                    self.answer(refuse[0], {"error": refuse[1]})
                    return
                self.answer(202, {"file": body.get("file"), "boot": "b1", "session": 1})

            def ask(self, body: dict[str, Any]) -> None:
                with fake.lock:
                    fake.asks.append(body)
                answer = fake.model(body)
                try:
                    if isinstance(answer, tuple):
                        self.answer(answer[0], {"error": answer[1]})
                    else:
                        self.answer(
                            200, {"answer": answer, "model": "m-1", "seconds": 2.2}
                        )
                except OSError:
                    pass  # the client waits no longer

            def damage(self, body: dict[str, Any]) -> None:
                with fake.lock:
                    fake.damages.append(body)
                    refuse = fake.damage_refuse
                    if len(fake.damages) <= fake.damage_ok:
                        refuse = None
                    damageable = set(fake.damageable)
                if refuse is not None:
                    self.answer(refuse[0], {"error": refuse[1]})
                    return
                entries: list[dict[str, Any]] = []
                for e in body["entries"]:
                    if e["name"] in damageable:
                        life = e["life"]
                        entries.append(
                            {
                                "name": e["name"],
                                "before": life + 2.0,
                                "aim": life,
                                "power": 0.8,
                                "after": life,
                            }
                        )
                    else:
                        entries.append({"name": e["name"], "skipped": "full"})
                applied = sum(1 for e in entries if "skipped" not in e)
                self.answer(
                    200,
                    {
                        "boot": body["boot"],
                        "session": body["session"],
                        "modelTime": 31.4,
                        "applied": applied,
                        "skipped": len(entries) - applied,
                        "entries": entries,
                    },
                )

            def repair(self, body: dict[str, Any]) -> None:
                with fake.lock:
                    fake.repairs.append(body)
                    refuse = fake.repair_refuse
                    gate = fake.repair_gate
                if gate is not None:
                    gate.wait(10)
                if refuse is not None:
                    self.answer(refuse[0], {"error": refuse[1]})
                    return
                known = body["kind"] == "group" or "skynet" in body
                self.answer(
                    200,
                    {
                        "boot": body["boot"],
                        "session": body["session"],
                        "modelTime": 3601.2,
                        "name": body["name"],
                        "skynet": "done" if known else "none",
                    },
                )

            def order(self, body: dict[str, Any]) -> None:
                with fake.lock:
                    fake.orders.append(body)
                    refuse = fake.order_refuse.get(body["name"])
                    gate = fake.order_gate
                if gate is not None:
                    gate.wait(10)
                if refuse is not None:
                    self.answer(refuse[0], {"error": refuse[1]})
                    return
                self.answer(
                    200,
                    {
                        "boot": body["boot"],
                        "session": body["session"],
                        "modelTime": 3601.2,
                        "name": body["name"],
                    },
                )

            def despawn(self, body: dict[str, Any]) -> None:
                with fake.lock:
                    fake.despawns.append((body, dict(self.headers)))
                    gate = fake.despawn_gate
                if gate is not None:
                    gate.wait(10)
                with fake.lock:
                    refuse = fake.despawn_refuse
                    name = str(body.get("name"))
                    units = None if refuse else fake.groups.pop(name, None)
                if refuse is not None:
                    self.answer(refuse, {"error": "hook link down"})
                    return
                if units is None:
                    self.answer(404, {"error": f"campaign_despawn: no group {name}"})
                    return
                self.answer(
                    200,
                    {
                        "boot": "b1",
                        "session": 1,
                        "modelTime": 2410.5,
                        "group": name,
                        "units": units,
                    },
                )

            def answer(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode()
                self.send_response(status)
                if status == 401:
                    self.send_header("WWW-Authenticate", "Bearer")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server = server
        self.thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    @property
    def address(self) -> str:
        assert self.server is not None
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join()


# Waiting.


def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Polls `predicate` until it holds; fails the test after `timeout` s."""
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.01)
