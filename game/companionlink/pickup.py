"""What a dynamic campaign's pick-up checks against the running mission.

When a save is picked up, the companion may hold spawns the save does not know
of: Retribution launched them after the save and crashed or stopped before the
next. `adopt_spawns` gives each to the save's flight its group name was made
for (Retribution's `<flight>|<country>|<n>|<type>|`, `game/naming.py`), as the
launcher does when a spawn is confirmed; a spawn that names no flight, or more
than one, is unmatched. `vanished_flights` finds the launched flights the
mission no longer has. Either is a mismatch for the pick-up to report.

A supply convoy (`game.warcommander.convoys`) is no flight. One that the save's army has
is left alone, and one it does not know leaves the mission. The other way round, a convoy
of the save that the mission no longer has reached its base after the save;
`convoys_to_spawn_again` has it drive there once more.

Only a dynamic campaign's pick-up calls these.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Optional

from game.companionlink.commands import SpawnInfo, SpawnsView
from game.companionlink.snapshot import LiveSnapshot
from game.missiongenerator.countryassigner import CountryAssigner
from game.warcommander.convoys import LARGEST_CONVOY

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight

log = logging.getLogger("game.companionlink")

#: The name of a supply convoy's group, with its number.
_CONVOY = re.compile(r"(?:Blue|Red) Supply (\d+)")


@dataclass(frozen=True)
class Adoption:
    """The flights a pick-up's spawns made launched, and the spawns that
    named no flight, or more than one."""

    adopted: tuple[Flight, ...]
    unmatched: tuple[SpawnInfo, ...]


def adopt_spawns(game: Game, view: SpawnsView, after: Optional[int]) -> Adoption:
    """Each spawn after `after` (all when None) given to its flight.

    A spawn that is not failed is matched by its group name to the flights of
    both ATOs that are not launched: the flight's name (its custom name, else
    its package's target and its task), its country as the generator picks it
    and its aircraft type must give the name, whatever its `<n>`. With exactly
    one match, the flight is launched as the spawn's group, its units mapped by
    the spawn's unit names. With none or several, the spawn is unmatched and
    no flight changes. Spawns are taken in the view's order.

    A supply convoy is never unmatched. The units of one that the army does not have are
    to leave the mission, and no convoy gets its number again.
    """
    countries = CountryAssigner(game)
    adopted: list[Flight] = []
    unmatched: list[SpawnInfo] = []
    for spawn in view.spawns:
        if (after is not None and spawn.number <= after) or spawn.status == "failed":
            continue
        if (convoy := _CONVOY.fullmatch(spawn.name)) is not None:
            _note_convoy(game, spawn, int(convoy.group(1)))
            continue
        matches = [
            f
            for f in _flights(game)
            if not f.launched and _names(spawn.name, f, countries)
        ]
        if len(matches) != 1:
            unmatched.append(spawn)
            continue
        flight = matches[0]
        flight.launched = True
        flight.live_group_name = spawn.name
        game.live.name_map.add_launched(flight, spawn.units)
        adopted.append(flight)
        log.info("Pick-up: adopted spawn s-%d as %s", spawn.number, flight)
    return Adoption(tuple(adopted), tuple(unmatched))


def _note_convoy(game: Game, spawn: SpawnInfo, number: int) -> None:
    army = game.war.army
    army.convoys_made = max(army.convoys_made, number)
    # By their DCS group: the units of one that joined a battle group stay in it.
    if any(u.dcs_group == spawn.name for g in army.groups for u in g.units):
        return
    # The spawn has no units yet while it waits.
    game.live.deleted_units.update(
        f"{spawn.name}-{i}" for i in range(1, LARGEST_CONVOY + 1)
    )
    log.info(
        "Pick-up: this save does not know the convoy %s (spawn s-%d); it leaves",
        spawn.name,
        spawn.number,
    )


def convoys_to_spawn_again(game: Game, snapshot: LiveSnapshot) -> None:
    """The army's convoys that were in the mission at the save and are not in the
    snapshot are to be put into it again, where the save has them. For a mission picked
    up, once its losses since the save are applied."""
    for group in game.war.army.groups:
        if (
            group.convoy is not None
            and group.in_mission
            and group.name not in snapshot.names
        ):
            group.in_mission = False
            log.info("Pick-up: %s is not in the mission any more", group.name)


def vanished_flights(
    game: Game, snapshot: LiveSnapshot, view: SpawnsView
) -> list[Flight]:
    """The launched flights of both ATOs whose group the snapshot lacks.

    A flight is skipped when its group's newest spawn in `view` is not
    `spawned` (still waiting, unknown, or despawned), or became spawned after
    the snapshot's oldest read, or at an unknown time: the snapshot may not
    show it yet. The oldest read is `taken_at` less the snapshot's spread
    (`model_time` − `read_since`), since its records are read in slices. A
    launched flight without a spawn (written into the mission file) is
    checked.
    """
    spawns = {spawn.name: spawn for spawn in view.spawns}
    vanished: list[Flight] = []
    for flight in _flights(game):
        group = flight.live_group_name
        if not flight.launched or group is None or group in snapshot.names:
            continue
        spawn = spawns.get(group)
        if spawn is not None and not _shown(spawn, snapshot):
            continue
        vanished.append(flight)
    return vanished


def _shown(spawn: SpawnInfo, snapshot: LiveSnapshot) -> bool:
    """The spawn's group was in the mission when the snapshot's oldest record
    was read."""
    if spawn.status != "spawned" or spawn.done is None or snapshot.taken_at is None:
        return False
    spread = timedelta(seconds=snapshot.model_time - snapshot.read_since)
    return spawn.done <= snapshot.taken_at - spread


def _names(name: str, flight: Flight, countries: CountryAssigner) -> bool:
    """The flight's group would be called `name`, for some `<n>`."""
    if flight.custom_name:
        label = flight.custom_name
    else:
        label = f"{flight.package.target.name} {flight.flight_type}"
    country = countries.for_squadron(flight.squadron).id
    head = f"{label}|{country}|"
    tail = f"|{flight.unit_type.variant_id}|"
    if not (name.startswith(head) and name.endswith(tail)):
        return False
    n = name[len(head) : len(name) - len(tail)]
    return n.isdigit()


def _flights(game: Game) -> Iterator[Flight]:
    for coalition in (game.blue, game.red):
        for package in coalition.ato.packages:
            yield from package.flights
