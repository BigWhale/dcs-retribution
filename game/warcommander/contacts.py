"""What a side knows of the enemy's aircraft, and which of them are on its side.

`known_aircraft` is all a side sees: the enemy aircraft in the air within range of a
living sensor of its own. Terrain, altitude and jamming play no part.

The drones over the fronts are apart from all that: `known_drones` has those a side
sees, `known_aircraft` leaves them out, and they are no incursion.

An incursion is enemy aircraft that the side sees nearer to one of its bases than to any
base of the enemy, or within `CLOSE` of one of its bases, air defences, warships or
fronts, whatever their type and wherever they fly. `IncursionTracker` finds
them at each snapshot. Groups of the mission within `GROUP_WITHIN` of each other are one
incursion, also one that comes near later, until fighters were sent against it: who comes
then is new (`GeneralState.intercepted`). From then on a group belongs to it by its
name (`GeneralState.incursions`), so one that flies apart, out or back is nothing new: an
incursion is told once.

An aircraft lost from sight stays where it was last seen, for `REMEMBERED`; one known to
have landed or died is gone at once. All times are those of the snapshots: while none
come, nothing changes.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from typing import Optional, TYPE_CHECKING, TypeVar

from dcs.helicopters import helicopter_map
from dcs.planes import plane_map

from game.ato.flighttype import FlightType
from game.dcs.aircrafttype import AircraftType
from game.naming import is_drone_name
from game.theater import ControlPoint, MissionTarget, NavalControlPoint, OffMapSpawn
from game.theater.theatergroundobject import IadsGroundObject, NavalGroundObject
from game.utils import Distance, meters, nautical_miles
from game.warcommander.general import GeneralEvent

if TYPE_CHECKING:
    from game import Game
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit
    from game.theater import Player

#: How far an AWACS and a fighter in the air see, and the people of a base.
AWACS_SEES = nautical_miles(200)
FIGHTER_SEES = nautical_miles(40)
BASE_SEES = nautical_miles(15)

#: Enemy aircraft so near to anything of ours are on our side.
CLOSE = nautical_miles(40)
#: Groups so close together are one incursion.
GROUP_WITHIN = nautical_miles(10)
#: How long an aircraft lost from sight is remembered.
REMEMBERED = timedelta(minutes=3)


Place = TypeVar("Place", bound=MissionTarget)


@dataclass(frozen=True)
class Contact:
    """An enemy aircraft as it was last seen."""

    unit: LiveUnit
    #: Older than the snapshot: lost from sight.
    seen_at: datetime


@dataclass(frozen=True)
class Incursion:
    """One as a snapshot has it."""

    #: Shown as X4.
    number: int
    #: Those lost from sight too.
    contacts: list[Contact]
    #: The nearest of the side's bases.
    base: ControlPoint
    #: An aircraft of it is seen now, and on the side's side.
    here: bool

    @property
    def label(self) -> str:
        return f"X{self.number}"

    @property
    def groups(self) -> tuple[str, ...]:
        """The names of its groups in the mission."""
        return tuple(sorted({contact.unit.group for contact in self.contacts}))

    @property
    def last_seen(self) -> datetime:
        return max(contact.seen_at for contact in self.contacts)

    def distance_to(self, x: float, y: float) -> Distance:
        """From its nearest aircraft of those seen last to the place on the map."""
        newest = [c.unit for c in self.contacts if c.seen_at == self.last_seen]
        return meters(min(math.hypot(u.x - x, u.y - y) for u in newest))


@dataclass(frozen=True)
class Drone:
    """An enemy drone over a front, as a snapshot has it."""

    unit: LiveUnit
    #: The nearest of the side's bases.
    base: ControlPoint

    @property
    def label(self) -> str:
        return self.unit.group

    @property
    def groups(self) -> tuple[str, ...]:
        return (self.unit.group,)

    def distance_to(self, x: float, y: float) -> Distance:
        return meters(math.hypot(self.unit.x - x, self.unit.y - y))


class IncursionTracker:
    """One side's, not saved."""

    def __init__(self) -> None:
        #: Those that are not gone, as the last snapshot had them.
        self.incursions: list[Incursion] = []
        self._model_time = -math.inf

    def follow(
        self, game: Game, player: Player, snapshot: LiveSnapshot, now: datetime
    ) -> list[GeneralEvent]:
        """The new incursions at the snapshot's time (`now` when it has none)."""
        if snapshot.model_time <= self._model_time:
            return []
        self._model_time = snapshot.model_time
        at = snapshot.abs_time or now
        ours, theirs = _bases(game, player), _bases(game, player.opponent)
        if not ours:
            self.incursions = []
            return []

        places: list[MissionTarget] = [*ours, *game.theater.conflicts()]
        places += [s for s in _sites(ours) if not s.is_dead]
        contacts = [Contact(u, at) for u in known_aircraft(game, player, snapshot)]
        here = {
            c.unit.group
            for c in contacts
            if _nearest(ours, c.unit)[0] < _nearest(theirs, c.unit)[0]
            or _nearest(places, c.unit)[0] <= CLOSE.meters
        }
        groups: dict[str, list[Contact]] = {}
        for contact in [*contacts, *self._lost(game, snapshot, contacts, at)]:
            groups.setdefault(contact.unit.group, []).append(contact)

        general = game.war.side(player).general
        # The name of a group that is not in the mission any more may come again.
        numbers = general.incursions = {
            name: number
            for name, number in general.incursions.items()
            if name in groups or name in snapshot.names
        }
        events = []
        new = sorted(here - numbers.keys())
        while new:
            name, number = next(
                (
                    (name, numbers[other])
                    for name in new
                    for other in groups
                    if other in numbers
                    and numbers[other] not in general.intercepted
                    and _together(groups[name], groups[other])
                ),
                (new[0], 0),
            )
            if not number:
                number = general.last_incursion = general.last_incursion + 1
                events.append(GeneralEvent(at, f"X{number} detected", number))
            numbers[name] = number
            new.remove(name)

        members: dict[int, list[str]] = {}
        for name in groups:
            if name in numbers:
                members.setdefault(numbers[name], []).append(name)
        self.incursions = [
            _incursion(number, [c for n in names for c in groups[n]], ours, here)
            for number, names in sorted(members.items())
        ]
        return events

    def _lost(
        self,
        game: Game,
        snapshot: LiveSnapshot,
        seen: Iterable[Contact],
        at: datetime,
    ) -> list[Contact]:
        """The aircraft of the incursions that may still fly but are not seen now."""
        record = game.live
        names = {contact.unit.name for contact in seen}
        in_air = {u.name: u.in_air for u in _aircraft(snapshot)}
        return [
            contact
            for incursion in self.incursions
            for contact in incursion.contacts
            if (name := contact.unit.name) not in names
            and name not in record.dead
            and in_air.get(name, name not in record.landed)
            and at - contact.seen_at <= REMEMBERED
        ]


def known_aircraft(
    game: Game, player: Player, snapshot: LiveSnapshot
) -> list[LiveUnit]:
    """The enemy's aircraft in the air that the player's side sees now, but for its
    drones over the fronts."""
    return [u for u in _seen(game, player, snapshot) if not is_drone_name(u.group)]


def known_drones(game: Game, player: Player, snapshot: LiveSnapshot) -> list[Drone]:
    """The enemy's drones over the fronts that the player's side sees now."""
    bases = _bases(game, player)
    drones = []
    for unit in _seen(game, player, snapshot):
        _, base = _nearest(bases, unit)
        if base is not None and is_drone_name(unit.group):
            drones.append(Drone(unit, base))
    return drones


def _seen(game: Game, player: Player, snapshot: LiveSnapshot) -> list[LiveUnit]:
    dead = game.live.dead
    ours = _side_number(player)
    theirs = _side_number(player.opponent)
    flying = [u for u in _aircraft(snapshot) if u.in_air and u.name not in dead]
    enemies = [u for u in flying if u.side == theirs]
    if not enemies:
        return []

    sensors: list[tuple[float, float, float]] = []

    def add(x: float, y: float, sees: Distance) -> None:
        if sees:
            sensors.append((x, y, sees.meters))

    for unit in flying:
        if unit.side == ours:
            add(unit.x, unit.y, _sees(unit.type))
    bases = _bases(game, player)
    for cp in bases:
        add(cp.position.x, cp.position.y, BASE_SEES)
    for site in _sites(bases):
        add(site.position.x, site.position.y, site.max_detection_range())
    return [
        enemy
        for enemy in enemies
        if any(math.hypot(enemy.x - x, enemy.y - y) <= r for x, y, r in sensors)
    ]


def types_of(game: Game, player: Player, contacts: Iterable[Contact]) -> str:
    """How many aircraft of each type, for the player's report."""
    return types_of_units(game, player, [contact.unit for contact in contacts])


def types_of_units(game: Game, player: Player, units: Iterable[LiveUnit]) -> str:
    """As `types_of`."""
    # A DCS type may have several names: the one its squadrons have.
    air_wing = game.coalition_for(player.opponent).air_wing
    flown = {squadron.aircraft for squadron in air_wing.iter_squadrons()}
    counts: Counter[str] = Counter()
    for unit in units:
        types = _aircraft_types(unit.type)
        known = next((t for t in types if t in flown), types[0] if types else None)
        counts[known.display_name if known else unit.type] += 1
    return ", ".join(f"{count} {name}" for name, count in counts.most_common())


def _incursion(
    number: int,
    contacts: list[Contact],
    bases: Collection[ControlPoint],
    here: Collection[str],
) -> Incursion:
    last_seen = max(contact.seen_at for contact in contacts)
    newest = [c.unit for c in contacts if c.seen_at == last_seen]
    _, base = min((_nearest(bases, u) for u in newest), key=lambda found: found[0])
    assert base is not None
    return Incursion(number, contacts, base, any(u.group in here for u in newest))


def _nearest(places: Iterable[Place], unit: LiveUnit) -> tuple[float, Optional[Place]]:
    """The place nearest to the aircraft and how far it is, in metres."""
    return min(
        ((math.hypot(p.position.x - unit.x, p.position.y - unit.y), p) for p in places),
        key=lambda found: found[0],
        default=(math.inf, None),
    )


def _together(a: Iterable[Contact], b: Collection[Contact]) -> bool:
    return any(
        math.hypot(c.unit.x - d.unit.x, c.unit.y - d.unit.y) <= GROUP_WITHIN.meters
        for c in a
        for d in b
    )


def _bases(game: Game, player: Player) -> list[ControlPoint]:
    return [
        cp
        for cp in game.theater.controlpoints
        if cp.captured is player
        and not isinstance(cp, OffMapSpawn)
        and not (isinstance(cp, NavalControlPoint) and not cp.runway_is_operational())
    ]


def _sites(
    bases: Iterable[ControlPoint],
) -> list[IadsGroundObject | NavalGroundObject]:
    return [
        site
        for cp in bases
        for site in cp.ground_objects
        if isinstance(site, (IadsGroundObject, NavalGroundObject))
    ]


def _aircraft(snapshot: LiveSnapshot) -> list[LiveUnit]:
    return [u for u in snapshot.units if u.category in ("plane", "helicopter")]


def _side_number(player: Player) -> int:
    """The side in a snapshot."""
    return 2 if player.is_blue else 1


@cache
def _aircraft_types(dcs_type: str) -> tuple[AircraftType, ...]:
    """Retribution's types for the DCS type."""
    dcs = plane_map.get(dcs_type) or helicopter_map.get(dcs_type)
    return tuple(AircraftType.for_dcs_type(dcs)) if dcs else ()


@cache
def _sees(dcs_type: str) -> Distance:
    types = _aircraft_types(dcs_type)
    if any(t.capable_of(FlightType.AEWC) for t in types):
        return AWACS_SEES
    if any(t.capable_of(FlightType.BARCAP) for t in types):
        return FIGHTER_SEES
    return meters(0)
