"""What a side knows of the enemy's aircraft, and which of them come for it.

`known_aircraft` is all a side sees: the enemy aircraft in the air within range of a
living sensor of its own. Terrain, altitude and jamming play no part.

`RaidTracker` puts them into groups at each snapshot: those that fly close together in
about the same direction. A group with an aircraft whose type can attack is a raid once
it has flown towards the same goal for `STEADY_FOR`. Its goal is the nearest of the
side's bases, sites, warships and fronts ahead of it; with none ahead its course is
unclear, and the nearest base stands in for the goal. The enemy's orders are never read,
so a CAP of a type that can attack may count as a raid.

A raid is told once it is near enough, and once more for each other goal it turns to. It
is over when it has flown away from its goal for `AWAY_FOR`, or when none of its aircraft
that could attack is left. A group keeps its place in the tracker, and a raid its number,
while at least half of the aircraft seen stay together.

An aircraft lost from sight stays with its group where it was last seen, for
`REMEMBERED`; one known to have landed or died is gone at once. All times are those of
the snapshots: while none come, nothing changes.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cache
from typing import Optional, TYPE_CHECKING

from dcs.helicopters import helicopter_map
from dcs.planes import plane_map
from shapely.geometry import LineString, Point as ShapelyPoint

from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flighttype import FlightType
from game.dcs.aircrafttype import AircraftType
from game.theater import ControlPoint, MissionTarget, NavalControlPoint, OffMapSpawn
from game.theater.theatergroundobject import (
    IadsGroundObject,
    NavalGroundObject,
    TheaterGroundObject,
)
from game.utils import Distance, meters, nautical_miles
from game.warcommander.general import GeneralEvent, GeneralState

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.companionlink.snapshot import LiveSnapshot, LiveUnit
    from game.theater import Player

#: How far an AWACS and a fighter in the air see, and the people of a base.
AWACS_SEES = nautical_miles(200)
FIGHTER_SEES = nautical_miles(40)
BASE_SEES = nautical_miles(15)

#: Aircraft so close together, with headings so alike (degrees), are one group.
GROUP_WITHIN = nautical_miles(10)
GROUP_HEADINGS = 30.0
#: A group's goal is at most so many degrees off its heading.
GOAL_AHEAD = 20.0
#: How long a group flies towards the same goal before that counts.
STEADY_FOR = timedelta(minutes=1)
#: How long a raid flies away from its goal before it is over.
AWAY_FOR = timedelta(minutes=2)
#: How near a raid is told: to its goal, and to a base when its course is unclear.
TELL_WITHIN = nautical_miles(100)
TELL_UNCLEAR_WITHIN = nautical_miles(60)
#: How long an aircraft lost from sight is remembered.
REMEMBERED = timedelta(minutes=3)

_ATTACKS = (
    FlightType.CAS,
    FlightType.BAI,
    FlightType.STRIKE,
    FlightType.DEAD,
    FlightType.SEAD,
    FlightType.ANTISHIP,
    FlightType.OCA_RUNWAY,
)
_CAPS = (FlightType.BARCAP, FlightType.TARCAP)


@dataclass(frozen=True)
class Contact:
    """An enemy aircraft as it was last seen."""

    unit: LiveUnit
    #: Older than the snapshot: lost from sight.
    seen_at: datetime


@dataclass(eq=False)
class Raid:
    #: Shown as X4.
    number: int
    units: list[Contact]
    #: None when its course is unclear.
    goal: Optional[MissionTarget]
    #: The nearest base, which stands in for a goal.
    base: ControlPoint
    #: To the goal, or the base without one.
    distance: Distance
    #: When it is at its goal at its present speed.
    arrives: Optional[datetime]
    announced: bool = False

    @property
    def label(self) -> str:
        return f"X{self.number}"

    @property
    def target(self) -> MissionTarget:
        """Its goal, or the base that stands in for it."""
        return self.goal or self.base

    @property
    def groups(self) -> tuple[str, ...]:
        """The names of its groups in the mission."""
        return tuple(sorted({contact.unit.group for contact in self.units}))

    @property
    def last_seen(self) -> datetime:
        return max(contact.seen_at for contact in self.units)

    def course(self, now: datetime) -> str:
        """Where it goes, for a report."""
        miles = f"{self.distance.nautical_miles:.0f} NM"
        if self.goal is None:
            return f"course unclear, {miles} from {self.base.name}"
        text = f"goal {_name(self.goal)}, {miles}"
        if self.arrives is not None:
            minutes = max(0.0, (self.arrives - now).total_seconds() / 60)
            text += f", there in {minutes:.0f} min"
        return text


@dataclass(eq=False)
class _Group:
    contacts: list[Contact]
    #: What it flies towards since when.
    aim: Optional[MissionTarget]
    since: datetime
    #: Since when it flies away from its raid's goal.
    away_since: Optional[datetime] = None
    raid: Optional[Raid] = None
    #: The goals its raid was told with.
    told: list[Optional[MissionTarget]] = field(default_factory=list)


class RaidTracker:
    """One side's, not saved. The raids' numbers go on where the last one ended
    (`GeneralState.last_raid`), so each means one raid only."""

    def __init__(self) -> None:
        self._groups: list[_Group] = []
        self._model_time = -math.inf
        #: The time of the snapshot last followed.
        self.looked_at: Optional[datetime] = None

    @property
    def raids(self) -> list[Raid]:
        """Those that are not over, by their numbers."""
        raids = [group.raid for group in self._groups if group.raid is not None]
        return sorted(raids, key=lambda raid: raid.number)

    @property
    def others(self) -> list[list[Contact]]:
        """The known groups that are no raids."""
        return [group.contacts for group in self._groups if group.raid is None]

    def follow(
        self, game: Game, player: Player, snapshot: LiveSnapshot, now: datetime
    ) -> list[GeneralEvent]:
        """What is new at the snapshot's time (`now` when it has none). A new raid or
        goal is urgent, the end of a raid is not."""
        if snapshot.model_time <= self._model_time:
            return []
        self._model_time = snapshot.model_time
        self.looked_at = at = snapshot.abs_time or now
        seen = [Contact(u, at) for u in known_aircraft(game, player, snapshot)]
        ended = self._regroup(seen, self._lost(game, snapshot, at), at)

        events = [
            GeneralEvent(at, f"raid {raid.label} is over", urgent=False)
            for raid in ended
            if raid.announced
        ]
        goals: Optional[list[MissionTarget]] = None
        for group in self._groups:
            if group.contacts[0].seen_at != at:
                continue  # out of sight, all of it
            if not any(can_attack(c.unit.type) for c in group.contacts):
                over = group.raid
                group.raid = None
            else:
                if goals is None:
                    goals = _goals(game, player)
                general = game.war.side(player).general
                over = self._advance(group, goals, at, general)
            if over is not None and over.announced:
                text = f"raid {over.label} is over"
                events.append(GeneralEvent(at, text, urgent=False))
            if news := self._news(game, player, group, at):
                events.append(GeneralEvent(at, news, urgent=True))
        return events

    def _lost(
        self, game: Game, snapshot: LiveSnapshot, at: datetime
    ) -> dict[str, Contact]:
        """The contacts that may still fly, by name, if they are not seen now."""
        record = game.live
        states = {u.name: u.in_air for u in _aircraft(snapshot)}
        lost = {}
        for group in self._groups:
            for contact in group.contacts:
                name = contact.unit.name
                flies = states.get(
                    name, name not in record.dead and name not in record.landed
                )
                if flies and at - contact.seen_at <= REMEMBERED:
                    lost[name] = contact
        return lost

    def _regroup(
        self, seen: list[Contact], lost: dict[str, Contact], at: datetime
    ) -> list[Raid]:
        """Groups those seen afresh; the groups there were go on in the new ones, with
        those lost from sight. The raids that do not."""
        clusters = _clusters(seen)
        cluster_of = {
            contact.unit.name: n
            for n, cluster in enumerate(clusters)
            for contact in cluster
        }
        # Which group goes on in which cluster: raids first, then where most stay.
        claims: list[tuple[bool, int, int, _Group, int]] = []
        for order, group in enumerate(self._groups):
            stay = Counter(
                cluster_of[c.unit.name]
                for c in group.contacts
                if c.unit.name in cluster_of
            )
            claims += [
                (group.raid is None, -count, order, group, n)
                for n, count in stay.items()
                if 2 * count >= stay.total()
            ]
        claims.sort(key=lambda claim: claim[:3])
        taken: dict[int, _Group] = {}
        placed: set[int] = set()
        for *_, group, n in claims:
            if n not in taken and id(group) not in placed:
                taken[n] = group
                placed.add(id(group))

        groups = []
        ended = []
        for group in self._groups:
            unseen = [
                lost[c.unit.name]
                for c in group.contacts
                if c.unit.name in lost and c.unit.name not in cluster_of
            ]
            gone_on = id(group) in placed
            split = any(c.unit.name in cluster_of for c in group.contacts)
            if gone_on or (unseen and not split):
                group.contacts = unseen
                groups.append(group)
            elif group.raid is not None:
                ended.append(group.raid)
        for n, cluster in enumerate(clusters):
            known = taken.get(n)
            if known is None:
                groups.append(_Group(cluster, None, at))
            else:
                known.contacts = cluster + known.contacts
        for group in groups:
            if group.raid is not None:
                group.raid.units = group.contacts
        self._groups = groups
        return ended

    def _advance(
        self,
        group: _Group,
        goals: Sequence[MissionTarget],
        at: datetime,
        general: GeneralState,
    ) -> Optional[Raid]:
        """Follows the course of a group that is seen and can attack. Its raid, if that
        is over now."""
        seen = [c.unit for c in group.contacts if c.seen_at == at]
        x, y = place = place_of(seen)
        heading = _heading_of(seen)

        def distance(target: MissionTarget) -> float:
            return math.hypot(target.position.x - x, target.position.y - y)

        def off_course(target: MissionTarget) -> float:
            bearing = math.degrees(
                math.atan2(target.position.y - y, target.position.x - x)
            )
            return _turn(bearing, heading)

        base = nearest_base(goals, place)
        if base is None:
            over, group.raid = group.raid, None
            return over  # the side has no bases any more
        aim = min(
            (goal for goal in goals if off_course(goal) <= GOAL_AHEAD),
            key=distance,
            default=None,
        )
        if aim is not group.aim:
            group.aim = aim
            group.since = at

        raid = group.raid
        flies_to = base if raid is None or raid.goal is None else raid.goal
        away = aim is None and off_course(flies_to) > 90
        if not away:
            group.away_since = None
        elif group.away_since is None:
            group.away_since = at
        elif raid is not None and at - group.away_since >= AWAY_FOR:
            group.raid = None
            group.told = []
            return raid

        if at - group.since >= STEADY_FOR and not away:
            if raid is None:
                general.last_raid += 1
                raid = Raid(
                    general.last_raid, group.contacts, aim, base, meters(0), None
                )
                group.raid = raid
            raid.goal = aim
        if raid is not None:
            raid.base = base
            raid.distance = meters(distance(raid.goal or base))
            speed = sum(u.speed for u in seen) / len(seen)
            raid.arrives = None
            if raid.goal is not None and speed > 1:
                raid.arrives = at + timedelta(seconds=raid.distance.meters / speed)
        return None

    def _news(
        self, game: Game, player: Player, group: _Group, at: datetime
    ) -> Optional[str]:
        """What to tell of the group's raid, if anything."""
        raid = group.raid
        if raid is None or raid.goal in group.told:
            return None
        if raid.goal is None:
            # That it turned off its goal is no news before it has another.
            if group.told or raid.distance > TELL_UNCLEAR_WITHIN:
                return None
        elif raid.distance > TELL_WITHIN:
            return None
        group.told.append(raid.goal)
        what = f"raid {raid.label}"
        if raid.announced:
            return f"{what} has turned: {raid.course(at)}"
        raid.announced = True
        return f"{what}: {types_of(game, player, raid.units)}, {raid.course(at)}"


def known_aircraft(
    game: Game, player: Player, snapshot: LiveSnapshot
) -> list[LiveUnit]:
    """The enemy's aircraft in the air that the player's side sees now."""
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
    for cp in _bases(game, player):
        add(cp.position.x, cp.position.y, BASE_SEES)
        for site in cp.ground_objects:
            if isinstance(site, (IadsGroundObject, NavalGroundObject)):
                add(site.position.x, site.position.y, site.max_detection_range())
    return [
        enemy
        for enemy in enemies
        if any(math.hypot(enemy.x - x, enemy.y - y) <= r for x, y, r in sensors)
    ]


def met_by(game: Game, player: Player, raid: Raid) -> list[Flight]:
    """The side's flights that go for the raid already: those sent against it, waiting
    ones too, and the CAPs in the mission whose reach covers it or its goal; each until
    it leaves its station."""
    places = [ShapelyPoint(place_of([c.unit for c in raid.units]))]
    goal = raid.target
    places.append(ShapelyPoint(goal.position.x, goal.position.y))
    at = raid.last_seen
    groups = set(raid.groups)
    flights = []
    for package in game.coalition_for(player).ato.packages:
        for flight in package.flights:
            sent = not groups.isdisjoint(flight.intercepts)
            if not flight.launched:
                if sent:
                    flights.append(flight)
                continue
            if not (sent or flight.flight_type in _CAPS) or not _flies(game, flight):
                continue
            plan = flight.flight_plan
            if not isinstance(plan, PatrollingFlightPlan):
                # Its route was edited: when it goes home is not known.
                if sent:
                    flights.append(flight)
                continue
            if plan.patrol_end_time <= at:
                continue
            if sent:
                flights.append(flight)
                continue
            start, end = plan.layout.patrol_start, plan.layout.patrol_end
            track = LineString([(p.position.x, p.position.y) for p in (start, end)])
            reach = plan.engagement_distance.meters
            if any(track.distance(place) <= reach for place in places):
                flights.append(flight)
    return flights


def can_attack(dcs_type: str) -> bool:
    """Whether Retribution knows a task against ground or ships for the DCS type, or
    does not know the type."""
    types = _aircraft_types(dcs_type)
    return not types or any(t.capable_of(task) for t in types for task in _ATTACKS)


def types_of(game: Game, player: Player, contacts: Iterable[Contact]) -> str:
    """How many aircraft of each type, for the player's report."""
    # A DCS type may have several names: the one its squadrons have.
    air_wing = game.coalition_for(player.opponent).air_wing
    flown = {squadron.aircraft for squadron in air_wing.iter_squadrons()}
    counts: Counter[str] = Counter()
    for contact in contacts:
        types = _aircraft_types(contact.unit.type)
        known = next((t for t in types if t in flown), types[0] if types else None)
        counts[known.display_name if known else contact.unit.type] += 1
    return ", ".join(f"{count} {name}" for name, count in counts.most_common())


def place_of(units: Collection[LiveUnit]) -> tuple[float, float]:
    """The middle of them, in the map's metres."""
    return (
        sum(u.x for u in units) / len(units),
        sum(u.y for u in units) / len(units),
    )


def nearest_base(
    targets: Iterable[MissionTarget], place: tuple[float, float]
) -> Optional[ControlPoint]:
    x, y = place
    bases = [t for t in targets if isinstance(t, ControlPoint)]
    if not bases:
        return None
    return min(bases, key=lambda cp: math.hypot(cp.position.x - x, cp.position.y - y))


def _name(target: MissionTarget) -> str:
    # Most sites have code words for names.
    if isinstance(target, TheaterGroundObject):
        return f"{target.name} at {target.control_point.name}"
    return target.name


def _goals(game: Game, player: Player) -> list[MissionTarget]:
    """What a raid on the side may be after."""
    goals: list[MissionTarget] = []
    for cp in _bases(game, player):
        goals.append(cp)
        # The ship itself, for a carrier.
        ship = cp.find_main_tgo() if isinstance(cp, NavalControlPoint) else None
        goals += [
            site
            for site in cp.ground_objects
            if isinstance(site, (IadsGroundObject, NavalGroundObject))
            and site is not ship
            and not site.is_dead
        ]
    goals += game.theater.conflicts()
    return goals


def _bases(game: Game, player: Player) -> list[ControlPoint]:
    return [
        cp
        for cp in game.theater.controlpoints
        if cp.captured is player
        and not isinstance(cp, OffMapSpawn)
        and not (isinstance(cp, NavalControlPoint) and not cp.runway_is_operational())
    ]


def _clusters(contacts: list[Contact]) -> list[list[Contact]]:
    """Puts those together that a chain of neighbours links."""
    rest = list(contacts)
    clusters = []
    while rest:
        cluster = [rest.pop(0)]
        for one in cluster:  # which grows meanwhile
            near = [other for other in rest if _together(one.unit, other.unit)]
            cluster += near
            rest = [other for other in rest if other not in near]
        clusters.append(cluster)
    return clusters


def _together(a: LiveUnit, b: LiveUnit) -> bool:
    return (
        math.hypot(a.x - b.x, a.y - b.y) <= GROUP_WITHIN.meters
        and _turn(a.heading, b.heading) <= GROUP_HEADINGS
    )


def _turn(a: float, b: float) -> float:
    """The degrees between two headings, 0 to 180."""
    return abs((a - b + 180) % 360 - 180)


def _heading_of(units: Collection[LiveUnit]) -> float:
    headings = [math.radians(u.heading) for u in units]
    return math.degrees(
        math.atan2(sum(map(math.sin, headings)), sum(map(math.cos, headings)))
    )


def _aircraft(snapshot: LiveSnapshot) -> list[LiveUnit]:
    return [u for u in snapshot.units if u.category in ("plane", "helicopter")]


def _side_number(player: Player) -> int:
    """The side in a snapshot."""
    return 2 if player.is_blue else 1


def _flies(game: Game, flight: Flight) -> bool:
    """Whether an aircraft of the launched flight has neither died nor landed."""
    record = game.live
    return any(
        name not in record.dead and name not in record.landed
        for name in record.name_map.flight_units(flight)
    )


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
