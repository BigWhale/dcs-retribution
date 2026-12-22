"""A pick-up's spawns after the save adopted by name, and the launched
flights gone from the mission without a record.

The game is a generated dynamic campaign with flights planned by hand; each
test starts from empty ATOs and an empty name map. A spawn's name is the one
Retribution's generator gives the flight, with another `<n>`.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

import pytest

from game.ato.flight import Flight
from game.companionlink.commands import SpawnInfo, SpawnsView
from game.companionlink.flightspawn import generate_flight_table
from game.companionlink.liveunitmap import LiveUnitMap
from game.companionlink.pickup import Adoption, adopt_spawns, vanished_flights
from game.companionlink.snapshot import LiveSnapshot
from game.game import Game
from tests.conftest import new_game, plan_by_hand

TAKEN = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def base(saved_games: Path) -> Game:
    return new_game(dynamic=True, squadrons_start_full=True)


@pytest.fixture
def game(base: Game) -> Iterator[Game]:
    saved = [(c.ato, c.ato.packages) for c in (base.blue, base.red)]
    name_map = base.live.name_map
    for ato, _ in saved:
        ato.packages = []
    base.live.name_map = LiveUnitMap()
    yield base
    for ato, packages in saved:
        ato.packages = packages
    base.live.name_map = name_map


def generated_name(game: Game, flight: Flight, n: int) -> str:
    """The flight's group name as the generator writes it, `<n>` set to n."""
    generated = generate_flight_table(game, flight, flight.flight_plan.startup_time())
    return re.sub(r"\|\d+\|([^|]*\|)$", rf"|{n}|\1", generated.table["name"])


def spawn(
    number: int,
    name: str,
    status: str = "spawned",
    done: datetime | None = TAKEN - timedelta(minutes=10),
    units: tuple[str, ...] = (),
) -> SpawnInfo:
    return SpawnInfo(number, name, 2, status, done, units)


def view(*spawns: SpawnInfo) -> SpawnsView:
    return SpawnsView("b1", 1, 600.0, tuple(spawns))


def snapshot(
    *names: str,
    taken_at: datetime = TAKEN,
    model_time: float = 600.0,
    read_since: float | None = None,
) -> LiveSnapshot:
    """A snapshot of the names; read in one go at `model_time` unless
    `read_since` says its records go back further."""
    return LiveSnapshot(
        minute=10,
        boot="b1",
        session=1,
        model_time=model_time,
        units=(),
        size=0,
        names=frozenset(names),
        taken_at=taken_at,
        read_since=model_time if read_since is None else read_since,
    )


def test_adopt_one_match(game: Game, caplog: pytest.LogCaptureFixture) -> None:
    flight = plan_by_hand(game, 2)
    name = generated_name(game, flight, 37)
    units = (f"{name}-1", f"{name}-2")

    with caplog.at_level(logging.INFO, logger="game.companionlink"):
        adoption = adopt_spawns(game, view(spawn(12, name, units=units)), after=11)

    assert adoption.adopted == (flight,)
    assert adoption.unmatched == ()
    assert flight.launched
    assert flight.live_group_name == name
    assert game.live.name_map.flight_units(flight) == list(units)
    assert f"Pick-up: adopted spawn s-12 as {flight}" in caplog.messages


def test_adopt_ambiguous_is_unmatched(game: Game) -> None:
    first = plan_by_hand(game, 1)
    second = plan_by_hand(game, 1, squadron=first.squadron)
    name = generated_name(game, first, 37)
    assert generated_name(game, second, 37) == name
    ambiguous = spawn(12, name)

    adoption = adopt_spawns(game, view(ambiguous), after=None)

    assert adoption.adopted == ()
    assert adoption.unmatched == (ambiguous,)
    assert not first.launched and not second.launched
    assert first.live_group_name is None and second.live_group_name is None


def test_adopt_unknown_is_unmatched(game: Game) -> None:
    flight = plan_by_hand(game, 2)
    unknown = spawn(12, "Somewhere else BARCAP|2|37|F-16C_50|")

    adoption = adopt_spawns(game, view(unknown), after=None)

    assert adoption == Adoption(adopted=(), unmatched=(unknown,))
    assert not flight.launched


def test_adopt_skips_failed_and_old(game: Game) -> None:
    flight = plan_by_hand(game, 2)
    name = generated_name(game, flight, 37)

    adoption = adopt_spawns(
        game,
        view(spawn(11, name), spawn(12, name, status="failed")),
        after=11,
    )

    assert adoption.adopted == ()
    assert adoption.unmatched == ()
    assert not flight.launched


def launched(game: Game, group: str) -> Flight:
    flight = plan_by_hand(game, 1)
    flight.launched = True
    flight.live_group_name = group
    return flight


def test_vanished_skips_pending_and_late_confirmed(game: Game) -> None:
    gone = launched(game, "Gone|2|1|F-16C_50|")
    waiting = launched(game, "Waiting|2|2|F-16C_50|")
    late = launched(game, "Late|2|3|F-16C_50|")
    despawned = launched(game, "Despawned|2|4|F-16C_50|")
    flying = launched(game, "Flying|2|5|F-16C_50|")
    written = launched(game, "Written|2|6|F-16C_50|")  # by Continue, no spawn
    spawns = view(
        spawn(1, "Gone|2|1|F-16C_50|", done=TAKEN - timedelta(minutes=30)),
        spawn(2, "Waiting|2|2|F-16C_50|", status="waiting", done=None),
        spawn(3, "Late|2|3|F-16C_50|", done=TAKEN + timedelta(seconds=5)),
        spawn(4, "Despawned|2|4|F-16C_50|", status="despawned"),
        spawn(5, "Flying|2|5|F-16C_50|"),
    )

    vanished = vanished_flights(game, snapshot("Flying|2|5|F-16C_50|"), spawns)

    assert vanished == [gone, written]
    assert waiting not in vanished and late not in vanished
    assert despawned not in vanished and flying not in vanished


def test_vanished_goes_by_the_oldest_read(game: Game) -> None:
    taken = datetime(2026, 11, 29, 20, 50, tzinfo=timezone.utc)
    unread = launched(game, "Unread|2|1|F-16C_50|")
    gone = launched(game, "Gone|2|2|F-16C_50|")
    spawns = view(
        spawn(1, "Unread|2|1|F-16C_50|", done=taken - timedelta(seconds=30)),
        spawn(2, "Gone|2|2|F-16C_50|", done=taken - timedelta(seconds=90)),
    )
    # Records read from model time 2340 on, a minute before it was taken.
    mixed = snapshot(taken_at=taken, model_time=2400.0, read_since=2340.0)

    vanished = vanished_flights(game, mixed, spawns)

    assert vanished == [gone]
    assert unread not in vanished
