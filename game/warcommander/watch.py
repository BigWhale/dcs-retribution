"""What a general is told about, found by comparing the war with how it was at the
last look.

A look finds bases that changed hands, air-defence sites and warships of both sides
that died, CAPs and AWACS that were lost, left early (a CAP low on fuel too) or whose
relief is due, and attacks that are over. All of them ask for a call. The first look
finds nothing, but notes how everything stands. What it tells of the enemy's aircraft
comes from its `IncursionTracker`. How an interception ends is not told.

Packages are watched from their first launch on, those planned by hand too when they
cover a need. One whose main flights never flew has no event when it ends: that its
launch failed is the launcher's to tell. But one of the commander's, waiting or begun,
that lost them all on the ground as their base fell is told of once. Neither has one
whose main flights were all taken out of the mission on purpose (`Flight.taken_away`);
such an attack is no attempt. A CAP that is redirected is watched afresh, for what it is
sent to: its old station is not told of any more.

An attack is over when none of its main flights has a living aircraft in the ATO any
more, or when each that has is past its target: seen within `NEAR_TARGET` of it on a
leg up to its last target waypoint, then on a later leg for `PAST_FOR` without coming
nearer to it. A late flight on its way in may be taken for one on its way out where
the two run close together, but it comes nearer all the time. A CAS is over when its
patrol time has ended. From then on the package covers its need no more
(`Package.attack_over`), and how the attack ended is kept for the menu
(`GeneralState.attempts`).

Of a target that was not destroyed it is told what was hit of it since the package left,
and how far a site still reaches; and how many of the main flights' aircraft came away
without having fired anything (`_Watched.weapons`). A shot at a fighter counts as fired.
Neither is told of a package that had begun before the first look: what it did until then
is not known.

Losses are those of the whole package, escorts too: its launched aircraft that died
without having landed. They are read from the live record, so those from before the
mission was restored are not among them.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING
from uuid import UUID

from game.ato.flightwaypointtype import FlightWaypointType
from game.companionlink.flightstatus import runway_destroyed
from game.companionlink.resume import flown_to_index
from game.theater import ControlPoint, FrontLine, Player
from game.theater.theatergroundobject import (
    IadsGroundObject,
    NavalGroundObject,
    TheaterGroundObject,
)
from game.transfers import MultiGroupTransport
from game.utils import Distance, meters, nautical_miles
from game.warcommander.contacts import IncursionTracker
from game.warcommander.convoys import SupplyConvoy
from game.warcommander.general import GeneralEvent
from game.warcommander.limit import has_begun
from game.warcommander.menu import package_label
from game.warcommander.needs import (
    SCRAMBLED,
    STATIONS,
    NeedKey,
    NeedKind,
    describe_package,
    find_needs,
    is_for,
    is_main_flight,
    relief_due,
    station_of,
)

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit

#: How close to its target an attack must have been seen on its way in.
NEAR_TARGET = nautical_miles(40)
#: How long a flight is on its way out before it counts as past its target.
PAST_FOR = timedelta(seconds=60)
#: How many attempts at a target are kept.
ATTEMPTS = 2

_TARGET_WAYPOINTS = frozenset(
    {
        FlightWaypointType.TARGET_POINT,
        FlightWaypointType.TARGET_GROUP_LOC,
        FlightWaypointType.TARGET_SHIP,
    }
)


@dataclass
class _Run:
    """How far a main flight of an attack has come."""

    #: It was seen near its target on the way in.
    came_in: bool = False
    #: When it was first seen on a later leg, and its distance to the target then,
    #: in metres.
    turned: Optional[tuple[datetime, float]] = None
    past: bool = False


@dataclass
class _Watched:
    package: Package
    #: The package's when the watch began.
    need: Optional[NeedKey]
    #: None when there is nothing to tell of it: planned by hand it covers no need, or
    #: only its escort is left.
    key: Optional[NeedKey]
    #: An attack's main flights, by `id()`.
    runs: dict[int, _Run] = field(default_factory=dict)
    #: When a station's last flight leaves it; `datetime.max` when that is not known.
    end: datetime = datetime.max
    relief_told: bool = False
    #: It was watched from its first launch on.
    from_start: bool = True
    #: When the watch began, how many units of a ground object lived, and how far it
    #: reached.
    living: int = 0
    reach: Distance = meters(0)
    #: By the names of an attack's main aircraft: the weapons but guns each had when it
    #: was first seen in the air, and when it was last.
    weapons: dict[str, tuple[Counter[str], Counter[str]]] = field(default_factory=dict)


class WarWatch:
    """One side's watch, not saved. It expects each snapshot after its losses were
    applied and its units in the air noted (`update_statuses`)."""

    def __init__(self, player: Player) -> None:
        self.player = player
        self.tracker = IncursionTracker()
        self._first = True
        #: Whose each base was, by its id.
        self._owners: dict[UUID, Player] = {}
        #: The air-defence sites and warships that lived, by their ids.
        self._living: set[UUID] = set()
        #: By the package's `id()`.
        self._watched: dict[int, _Watched] = {}
        #: The commander's packages in the ATO.
        self._planned: list[Package] = []

    def look(
        self, game: Game, now: datetime, snapshot: LiveSnapshot
    ) -> list[GeneralEvent]:
        """What happened since the last look, `now` being the mission's time."""
        texts = [*self._look_at_bases(game), *self._look_at_stranded(game)]
        texts += self._look_at_packages(game, now)
        texts += self._look_at_attacks(game, now, snapshot)
        if self._first:
            self._first = False
            texts = []
        incursions = self.tracker.follow(game, self.player, snapshot, now)
        return [*(GeneralEvent(now, text) for text in texts), *incursions]

    def _look_at_bases(self, game: Game) -> list[str]:
        """The bases, and the sites and warships that belong to them."""
        texts = []
        fallen = []
        living: set[UUID] = set()
        for cp in game.theater.controlpoints:
            before = self._owners.get(cp.id, cp.captured)
            self._owners[cp.id] = cp.captured
            if cp.captured is not before:
                if cp.captured is self.player:
                    texts.append(f"we took {cp.name}")
                elif before is self.player:
                    texts.append(f"we lost {cp.name}")
                else:
                    texts.append(f"the enemy took {cp.name}")
            for site in cp.ground_objects:
                if not isinstance(site, (IadsGroundObject, NavalGroundObject)):
                    continue
                if not site.is_dead:
                    living.add(site.id)
                elif site.id in self._living and cp.captured is before:
                    # Those of a base that fell go with it.
                    verb = "lost" if cp.captured is self.player else "destroyed"
                    fallen.append(f"we {verb} {site.name}")
        self._living = living
        return texts + fallen

    def _look_at_stranded(self, game: Game) -> list[str]:
        """The packages whose main flights waited at a base that fell."""
        texts = []
        packages = game.coalition_for(self.player).ato.packages
        gone = [p for p in self._planned if not any(p is other for other in packages)]
        self._planned = [package for package in packages if package.need is not None]
        for package in [*gone, *self._planned]:
            need = package.need
            if package.stranded_at is None or need is None:
                continue
            if any(is_main_flight(flight, need.kind) for flight in package.flights):
                continue  # still in a dialog, or launched all the same
            if not _has_flown(game, package, need.kind):
                texts.append(
                    f"{self._label(game, package)} {describe_package(package, need)} "
                    f"was lost with its base {package.stranded_at}"
                )
                # What is left of it covers the need no more.
                package.attack_over = package.attackers_gone = True
            package.stranded_at = None
        return texts

    def _look_at_packages(self, game: Game, now: datetime) -> list[str]:
        """Finds the packages to watch, and looks at those that keep a station."""
        packages = {id(p): p for p in game.coalition_for(self.player).ato.packages}
        for n, package in packages.items():
            watched_for = self._watched.get(n)
            # A CAP that was redirected has another need now.
            if (
                watched_for is not None
                and package.need is not None
                and package.need != watched_for.need
            ):
                del self._watched[n]
            if n not in self._watched and has_begun(package, ()):
                self._begin(game, now, package)

        texts = []
        for n, watched in list(self._watched.items()):
            key = watched.key
            if key is None:
                if n not in packages:
                    del self._watched[n]
                continue
            if key.kind not in STATIONS:
                continue
            package = watched.package
            what = f"{key.kind.name} {package.target.name}"
            if _living_main_flights(game, package, key.kind):
                station = station_of(key.kind, package)
                if station is None:
                    watched.key = None
                    if now < watched.end:
                        label = self._label(game, package)
                        texts.append(f"{label} {what} goes home early, low on fuel")
                    continue
                watched.end = station[0]
                if not watched.relief_told and relief_due(*station) <= now < station[0]:
                    watched.relief_told = True
                    texts.append(
                        f"{self._label(game, package)} {what} leaves at "
                        f"{watched.end:%H:%M}"
                    )
                continue
            watched.key = None
            if not _has_flown(game, package, key.kind) or now >= watched.end:
                continue
            # An escort that lives keeps no station.
            aircraft, lost = _losses(game, package, key.kind)
            if len(lost) == len(aircraft):
                how = "was lost"
            elif watched.end == datetime.max:
                continue  # its route was edited: it may have left in time
            else:
                how = f"left early, {_count_lost(len(lost), len(aircraft))}"
            texts.append(f"{self._label(game, package)} {what} {how}")
        return texts

    def _begin(self, game: Game, now: datetime, package: Package) -> None:
        """Watches the package from now on."""
        if package.attack_over:
            return
        key = package.need
        if key is None:
            key = next(
                (
                    need.key
                    for need in find_needs(game, self.player, now)
                    if is_for(package, need)
                ),
                None,
            )
        if key is not None and key.kind in SCRAMBLED:
            key = None
        watched = _Watched(package, package.need, key, from_start=not self._first)
        self._watched[id(package)] = watched
        if isinstance(package.target, TheaterGroundObject):
            watched.living = _living(package.target)
            watched.reach = package.target.max_threat_range()
        if key is not None and key.kind in STATIONS:
            station = station_of(key.kind, package)
            if station is None:
                watched.key = None  # an AWACS is gone, its escort on the way home
            else:
                watched.relief_told = self._first and relief_due(*station) <= now

    def _look_at_attacks(
        self, game: Game, now: datetime, snapshot: LiveSnapshot
    ) -> list[str]:
        units = {u.name: u for u in snapshot.units if u.in_air}
        at = snapshot.abs_time or now
        for watched in self._watched.values():
            if watched.key is not None and watched.key.kind not in STATIONS:
                _note_weapons(game, watched, watched.key.kind, units)
        over = [
            watched
            for watched in self._watched.values()
            if watched.key is not None
            and watched.key.kind not in STATIONS
            and self._is_over(game, watched, watched.key.kind, units, now, at)
        ]
        if not over or self._first:
            return []

        texts = []
        needs = {need.key for need in find_needs(game, self.player, now)}
        attempts = game.war.side(self.player).general.attempts
        for watched in over:
            package, key = watched.package, watched.key
            assert key is not None
            del self._watched[id(package)]
            package.attack_over = True
            if not _has_flown(game, package, key.kind):
                package.attackers_gone = True
                continue
            # A repaired site needs no `FINISH` any more, but it stands.
            kind = NeedKind.DEAD if key.kind is NeedKind.FINISH else key.kind
            still_needed = NeedKey(kind, key.target) in needs
            outcome = self._outcome(game, watched, key.kind, still_needed)
            if watched.from_start and outcome != "destroyed":
                outcome += _not_fired(game, watched)
            aircraft, lost = _losses(game, package)
            outcome += f", {_count_lost(len(lost), len(aircraft))}"
            kept = attempts.setdefault(key, [])
            kept.append(f"{now:%H:%M}: {outcome}")
            del kept[:-ATTEMPTS]
            text = f"{self._label(game, package)} {key.kind.name} "
            text += f"{package.target.name}: {outcome}"
            if killers := _killers(game, lost):
                text += f" to {', '.join(killers)}"
            texts.append(text)
        return texts

    def _is_over(
        self,
        game: Game,
        watched: _Watched,
        kind: NeedKind,
        units: dict[str, LiveUnit],
        now: datetime,
        at: datetime,
    ) -> bool:
        """`units` are those in the air `at` the snapshot's time."""
        flights = _living_main_flights(game, watched.package, kind)
        if not flights:
            return True
        if kind is NeedKind.CAS:
            station = station_of(kind, watched.package)
            return station is not None and now >= station[0]
        for flight in flights:
            run = watched.runs.setdefault(id(flight), _Run())
            lead = next(
                (units[n] for n in living_names(game, flight) if n in units), None
            )
            if lead is not None and not run.past:
                _follow(run, flight, lead, at)
        return all(watched.runs[id(flight)].past for flight in flights)

    def _outcome(
        self, game: Game, watched: _Watched, kind: NeedKind, still_needed: bool
    ) -> str:
        target = watched.package.target
        if isinstance(target, FrontLine):
            if not any(target is front for front in game.theater.conflicts()):
                return "the front has moved"
            enemy = target.control_point_hostile_to(self.player)
            return f"{enemy.deployable_front_line_units} enemy units left at the front"
        if still_needed:
            return "not destroyed" + _damage(watched)
        if isinstance(target, SupplyConvoy) and target.is_cut_off:
            return "not destroyed, but it was cut off from its side"
        if isinstance(target, MultiGroupTransport) and target.size:
            return "not destroyed, it has arrived"
        if target.is_friendly(self.player):
            return "not destroyed, it is ours now"
        if (
            kind is NeedKind.RUNWAY
            and isinstance(target, ControlPoint)
            and target.runway_is_operational()
            and not runway_destroyed(game, target)
        ):
            return "not destroyed"  # no need any more: few aircraft are left there
        return "destroyed"

    def _label(self, game: Game, package: Package) -> str:
        return package_label(game, self.player, package)


def _living(target: TheaterGroundObject) -> int:
    return sum(unit.alive for unit in target.units)


def _damage(watched: _Watched) -> str:
    """What was done to the ground object since the package left."""
    target = watched.package.target
    if not isinstance(target, TheaterGroundObject) or not watched.from_start:
        return ""
    hit = watched.living - _living(target)
    if hit <= 0:
        return ", nothing of it hit"
    text = f", {hit} of its {watched.living} units destroyed"
    reach = target.max_threat_range()
    if reach < watched.reach:
        now, before = reach.nautical_miles, watched.reach.nautical_miles
        text += f", it reaches {now:.0f} NM and no longer {before:.0f}"
    return text


def _note_weapons(
    game: Game, watched: _Watched, kind: NeedKind, units: dict[str, LiveUnit]
) -> None:
    """`units` are those in the air."""
    for flight in watched.package.flights:
        if not is_main_flight(flight, kind):
            continue
        for name in game.live.name_map.flight_units(flight):
            if name not in units:
                continue
            has = Counter(
                {
                    weapon: count
                    for weapon, count in units[name].ammo or ()
                    if not weapon.startswith("weapons.shells.")
                }
            )
            first, _ = watched.weapons.get(name, (has, has))
            watched.weapons[name] = first, has


def _not_fired(game: Game, watched: _Watched) -> str:
    """How many of the main aircraft that came away have all their weapons left."""
    dead = _not_back(game, watched.weapons)
    away = [has for name, has in watched.weapons.items() if has[0] and name not in dead]
    kept = sum(first == last for first, last in away)
    if not kept:
        return ""
    return f", {kept} of the {len(away)} that came away fired nothing"


def _follow(run: _Run, flight: Flight, lead: LiveUnit, at: datetime) -> None:
    """Notes where the flight is on its route."""
    waypoints = flight.flight_plan.waypoints
    targets = [
        i for i, w in enumerate(waypoints) if w.waypoint_type in _TARGET_WAYPOINTS
    ]
    if not targets:
        return  # a route edited by hand: the attack is over when the flight is
    target = waypoints[targets[-1]].position
    distance = target.distance_to_point(target.new_in_same_map(lead.x, lead.y))
    if flown_to_index(flight, lead.x, lead.y, at) <= targets[-1]:
        run.turned = None
        if meters(distance) <= NEAR_TARGET:
            run.came_in = True
    elif run.came_in:
        if run.turned is None or distance < run.turned[1]:
            run.turned = at, distance
        elif at - run.turned[0] >= PAST_FOR:
            run.past = True


def _living_main_flights(game: Game, package: Package, kind: NeedKind) -> list[Flight]:
    """The package's main flights in the ATO that wait or have a living aircraft."""
    if not any(package is p for c in game.coalitions for p in c.ato.packages):
        return []
    return [
        flight
        for flight in package.flights
        if is_main_flight(flight, kind)
        and (not flight.launched or living_names(game, flight))
    ]


def living_names(game: Game, flight: Flight) -> list[str]:
    record = game.live
    return [n for n in record.name_map.flight_units(flight) if n not in record.dead]


def _has_flown(game: Game, package: Package, kind: NeedKind) -> bool:
    """Whether an aircraft of the package's main flights was in the air or died, not
    counting the flights that were taken away."""
    record = game.live
    return any(
        name in record.flown or name in record.landed or name in record.dead
        for name, unit in record.name_map.aircraft.items()
        if unit.flight.package is package
        and is_main_flight(unit.flight, kind)
        and not unit.flight.taken_away
    )


def _losses(
    game: Game, package: Package, kind: Optional[NeedKind] = None
) -> tuple[list[str], list[str]]:
    """The package's launched aircraft, those of flights that have left it too, and
    which of them did not come away. With `kind` only those of its main flights."""
    record = game.live
    aircraft = [
        name
        for name, unit in record.name_map.aircraft.items()
        if unit.flight.package is package
        and (kind is None or is_main_flight(unit.flight, kind))
    ]
    return aircraft, _not_back(game, aircraft)


def _not_back(game: Game, aircraft: Iterable[str]) -> list[str]:
    """Those of the aircraft that died without having landed."""
    record = game.live
    return [n for n in aircraft if n in record.dead and n not in record.landed]


def _count_lost(lost: int, aircraft: int) -> str:
    if not lost:
        return "none lost"
    if lost == aircraft:
        return "all lost"
    return f"{lost} of {aircraft} lost"


def _killers(game: Game, lost: Iterable[str]) -> list[str]:
    """What shot them down, each once, where the event log says it: the site, or the
    type of any other unit."""
    record = game.live
    name_map = record.name_map
    names: dict[str, None] = {}
    for victim in lost:
        killer = record.killers.get(victim)
        if killer is None:
            continue
        if site := name_map.theater_objects.get(killer):
            names[site.theater_unit.ground_object.name] = None
        elif aircraft := name_map.aircraft.get(killer):
            names[aircraft.flight.unit_type.display_name] = None
        elif unit := (
            name_map.front_line_units.get(killer)
            or name_map.motorpool_units.get(killer)
            or name_map.convoys.get(killer)
        ):
            names[unit.unit_type.display_name] = None
    return list(names)
