"""What a side of a dynamic campaign needs, worked out afresh from the game.

A need is a kind and a target (`NeedKey`). The targets are those of
Retribution's planner (`ObjectiveFinder`) and the flights those of its tasks
(`propose`); the tasks' preconditions and effects are not used.

Two things are read from the running mission: a runway it destroyed
(`runway_destroyed`), and where a convoy or cargo ship is. A transport's place
is that of its first living unit in the newest snapshot (`game.live.tick`),
found through the name map, or its origin without one. Within `ARRIVED` of the
end of its route it has arrived and is no target any more: nothing in a dynamic
campaign takes it off the map. A supply convoy (`SupplyConvoy`) is where its group is,
and a target for as long as the army has it as a convoy.

A need is covered while a package of any origin has its kind and target
(`covers`); `DEAD` and `FINISH`, the two attacks on a site, cover each other. One
that keeps a station (`CAP`, `AWACS`) covers its need until `HANDOVER` before its
station time ends, or half the station time when that is shorter, so that the next
package can be there when it leaves.

A target is blocked by every living air-defence site and warship whose weighted
threat range (`weighted_distance_to_threat`) reaches it. A site does not block its own
`FINISH`, whose `opens` are those of its `DEAD` and which stands in the `opens` of none.
"""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import Any, Optional, TYPE_CHECKING, Union

from dcs.mapping import Point

from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flighttype import FlightType
from game.ato.starttype import StartType
from game.commander.battlepositions import BattlePositions
from game.commander.missionproposals import EscortType, ProposedFlight
from game.commander.objectivefinder import ObjectiveFinder
from game.commander.tasks.packageplanningtask import (
    PackagePlanningTask,
    weighted_distance_to_threat,
)
from game.commander.tasks.primitive.aewc import PlanAewc
from game.commander.tasks.primitive.antiship import PlanAntiShip
from game.commander.tasks.primitive.antishipping import PlanAntiShipping
from game.commander.tasks.primitive.bai import PlanBai
from game.commander.tasks.primitive.barcap import PlanBarcap
from game.commander.tasks.primitive.cas import PlanCas
from game.commander.tasks.primitive.convoyinterdiction import PlanConvoyInterdiction
from game.commander.tasks.primitive.dead import PlanDead
from game.commander.tasks.primitive.oca import PlanOcaStrike
from game.commander.tasks.primitive.strike import PlanStrike
from game.companionlink.flightstatus import runway_destroyed
from game.theater import (
    Airfield,
    ControlPoint,
    FrontLine,
    MissionTarget,
    NavalControlPoint,
    OffMapSpawn,
    Player,
)
from game.theater.theatergroundobject import (
    IadsGroundObject,
    NavalGroundObject,
    TheaterGroundObject,
)
from game.transfers import CargoShip, Convoy, MultiGroupTransport
from game.utils import meters
from game.warcommander.condition import is_crippled
from game.warcommander.convoys import SupplyConvoy

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.warcommander.contacts import Drone, Incursion

#: The aircraft of a commander's CAP.
CAP_SIZE = 2
#: A convoy or cargo ship this close to the end of its route has arrived.
ARRIVED = meters(3000)
#: How long before a station's end its need opens again, at most.
HANDOVER = timedelta(minutes=40)


class NeedKind(Enum):
    AWACS = auto()
    CAP = auto()
    #: Only a general orders it, and `find_needs` finds none (`interception_need`): its
    #: packages are no pass's to cancel.
    INTERCEPT = auto()
    #: Shooting down a drone over a front; as `INTERCEPT` otherwise.
    DRONE = auto()
    CAS = auto()
    CONVOY = auto()
    SHIPPING = auto()
    DEAD = auto()
    #: A light attack on a crippled site (`is_crippled`), beside its `DEAD`. Only a
    #: general orders it: the fixed order plans none.
    FINISH = auto()
    ARMOR = auto()
    RUNWAY = auto()
    STRIKE = auto()
    ANTISHIP = auto()


#: The primary tasks of the packages that cover each kind.
_TASKS: dict[NeedKind, frozenset[FlightType]] = {
    NeedKind.AWACS: frozenset({FlightType.AEWC}),
    NeedKind.CAP: frozenset({FlightType.BARCAP}),
    NeedKind.INTERCEPT: frozenset({FlightType.INTERCEPTION}),
    NeedKind.DRONE: frozenset({FlightType.INTERCEPTION}),
    NeedKind.CAS: frozenset({FlightType.CAS}),
    NeedKind.CONVOY: frozenset({FlightType.BAI}),
    NeedKind.SHIPPING: frozenset({FlightType.ANTISHIP}),
    NeedKind.DEAD: frozenset({FlightType.DEAD}),
    NeedKind.FINISH: frozenset({FlightType.BAI}),
    NeedKind.ARMOR: frozenset({FlightType.BAI}),
    NeedKind.RUNWAY: frozenset({FlightType.OCA_RUNWAY, FlightType.OCA_AIRCRAFT}),
    NeedKind.STRIKE: frozenset({FlightType.STRIKE}),
    NeedKind.ANTISHIP: frozenset({FlightType.ANTISHIP}),
}

#: The kinds whose packages keep a station and hand it over.
STATIONS = frozenset({NeedKind.AWACS, NeedKind.CAP})

#: The kinds that fighters from the ground fly at once: a pass finds no need of them,
#: and their packages never wait on standby.
SCRAMBLED = frozenset({NeedKind.INTERCEPT, NeedKind.DRONE})

#: The kinds that stand for the enemy's air-defence sites and warships, one need each.
SITES = frozenset({NeedKind.DEAD, NeedKind.ANTISHIP})

#: The two kinds of attack on an air-defence site, of which one at a time is flown.
_OTHER_ATTACK = {NeedKind.DEAD: NeedKind.FINISH, NeedKind.FINISH: NeedKind.DEAD}

#: The kinds no air defence blocks.
_NEVER_BLOCKED = STATIONS | SITES

#: The buildings worth a strike, by category. Power plants, communications
#: towers and command centres are targets only while the Skynet plugin is on
#: (`ObjectiveFinder.strike_targets`).
_STRIKE_CATEGORIES = frozenset(
    {
        "ammo",
        "commandcenter",
        "comms",
        "derrick",
        "factory",
        "fuel",
        "oil",
        "power",
    }
)


@dataclass(frozen=True)
class NeedKey:
    """What makes a need the same need from pass to pass, and in a save."""

    kind: NeedKind
    #: The id of the base, ground object or front line, the name of the convoy
    #: or cargo ship, "" for AWACS, the incursion's label ("X4") for INTERCEPT, the
    #: name of the drone's group for DRONE.
    target: str


@dataclass
class Need:
    key: NeedKey
    target: MissionTarget
    #: The `DEAD` and `ANTISHIP` needs of the sites that block the target.
    blocked_by: tuple[NeedKey, ...]
    #: The needs whose targets this one's site blocks.
    opens: tuple[NeedKey, ...]
    #: The package that covers it now; None while it is open.
    cover: Optional[Package]
    #: An open `CAP` or `AWACS` with a package still on station: when that one
    #: leaves, which is when the next is to be there.
    on_station_until: Optional[datetime]


def find_needs(
    game: Game, player: Player, now: datetime, reattack: bool = False
) -> list[Need]:
    """Everything the side needs at `now`, covered and blocked needs included,
    each once; none for a side without bases. With `reattack` a package whose attack
    is over covers nothing any more. Changes nothing in the game."""
    finder = ObjectiveFinder(game, player)
    if next(finder.friendly_control_points(), None) is None:
        return []

    targets = {_key(kind, t): (t, place) for kind, t, place in _targets(game, finder)}
    sites = [
        (key, target)
        for key, (target, _) in targets.items()
        if key.kind in SITES
        and isinstance(target, (IadsGroundObject, NavalGroundObject))
    ]
    blocked_by: dict[NeedKey, tuple[NeedKey, ...]] = {}
    opens: dict[NeedKey, list[NeedKey]] = defaultdict(list)
    for key, (target, place) in targets.items():
        if key.kind in _NEVER_BLOCKED:
            continue
        blocked_by[key] = tuple(
            site_key
            for site_key, site in sites
            if site is not target and reaches(game, player, site, place)
        )
        if key.kind is NeedKind.FINISH:
            continue
        for site_key in blocked_by[key]:
            opens[site_key].append(key)
    for key in targets:
        if key.kind is NeedKind.FINISH:
            opens[key] = opens[NeedKey(NeedKind.DEAD, key.target)]

    needs = [
        Need(
            key=key,
            target=target,
            blocked_by=blocked_by.get(key, ()),
            opens=tuple(opens.get(key, ())),
            cover=None,
            on_station_until=None,
        )
        for key, (target, _) in targets.items()
    ]
    packages = [
        package
        for package in game.coalition_for(player).ato.packages
        if not (reattack and package.attack_over)
    ]
    for need in needs:
        covering = [package for package in packages if covers(package, need)]
        if need.key.kind in STATIONS:
            need.cover, need.on_station_until = _station_cover(
                need.key.kind, covering, now
            )
        elif covering:
            need.cover = covering[0]
    return needs


def reaches(
    game: Game,
    player: Player,
    site: IadsGroundObject | NavalGroundObject,
    place: Point,
) -> bool:
    """Whether the site, the enemy's, blocks the place for the player."""
    return weighted_distance_to_threat(site, place, player, game.settings) < meters(0)


def interception_need(incursion: Incursion) -> Need:
    """What a package against the incursion is for; no pass finds it."""
    return _scrambled_need(NeedKind.INTERCEPT, incursion)


def drone_need(drone: Drone) -> Need:
    """What a package against the drone is for; no pass finds it."""
    return _scrambled_need(NeedKind.DRONE, drone)


def _scrambled_need(kind: NeedKind, prey: Union[Incursion, Drone]) -> Need:
    key = NeedKey(kind, prey.label)
    return Need(key, prey.base, (), (), cover=None, on_station_until=None)


def propose(need: Need) -> list[ProposedFlight]:
    """The flights Retribution's planner proposes for the need; it knows no `FINISH`."""
    if need.key.kind is NeedKind.FINISH:
        return _finishing_flights(need.target)
    task = _planner_task(need)
    task.propose_flights()
    if need.key.kind is NeedKind.CAP:
        # The planner's CAPs are of a random size.
        return [dataclasses.replace(f, num_aircraft=CAP_SIZE) for f in task.flights]
    return task.flights


def _finishing_flights(site: MissionTarget) -> list[ProposedFlight]:
    """A few attackers and a light escort, as far as the route needs it. One of the
    SEAD flights goes (`PackagePlanner.proposals`), and no helicopters."""
    assert isinstance(site, TheaterGroundObject)
    attackers = min(4, max(2, site.alive_unit_count // 4 + 1))
    flights = [
        ProposedFlight(FlightType.BAI, attackers),
        ProposedFlight(FlightType.SEAD_ESCORT, 2, EscortType.Sead),
        ProposedFlight(FlightType.SEAD_SWEEP, 2, EscortType.Sead),
        ProposedFlight(FlightType.SEAD, 2, EscortType.Sead),
        ProposedFlight(FlightType.ESCORT, 2, EscortType.AirToAir),
    ]
    return [dataclasses.replace(f, no_helicopters=True) for f in flights]


def covers(package: Package, need: Need) -> bool:
    """Whether the need gets no other package while this one is under way: it is for the
    need, or for the other kind of attack on the same site. One planned by hand is for a
    `FINISH` only while the site is crippled."""
    if is_for(package, need):
        return True
    other_kind = _OTHER_ATTACK.get(need.key.kind)
    if other_kind is None:
        return False
    other, site = NeedKey(other_kind, need.key.target), need.target
    if package.need == other:
        return True
    return (
        isinstance(site, TheaterGroundObject)
        and is_crippled(site)
        and _is_for(package, other, site)
    )


def is_for(package: Package, need: Need) -> bool:
    """Whether the package, the commander's or planned by hand, is for the
    need. Every package with an AEW&C flight is for `AWACS`."""
    return _is_for(package, need.key, need.target)


def _is_for(package: Package, key: NeedKey, target: MissionTarget) -> bool:
    if package.need == key:
        return True
    if key.kind is NeedKind.AWACS:
        return any(f.flight_type is FlightType.AEWC for f in package.flights)
    return package.primary_task in _TASKS[key.kind] and _same_target(
        package.target, target
    )


def relieves(
    package: Package, need: Need, packages: Iterable[Package], now: datetime
) -> bool:
    """Whether one of the packages keeps the need's station at `now` until the
    given one, which is there later, takes over."""
    for other in packages:
        if other is package or not covers(other, need):
            continue
        if other.time_over_target < package.time_over_target:
            station = station_of(need.key.kind, other)
            if station is not None and now < station[0]:
                return True
    return False


def _key(kind: NeedKind, target: MissionTarget) -> NeedKey:
    if kind is NeedKind.AWACS:
        return NeedKey(kind, "")
    if isinstance(target, (ControlPoint, FrontLine, TheaterGroundObject)):
        return NeedKey(kind, str(target.id))
    return NeedKey(kind, target.name)


def _targets(
    game: Game, finder: ObjectiveFinder
) -> Iterator[tuple[NeedKind, MissionTarget, Point]]:
    """Each need's kind, its target and where that is."""
    for kind, target in _fixed_targets(game, finder):
        yield kind, target, target.position
    transports: list[tuple[NeedKind, Union[Convoy, CargoShip]]] = [
        *((NeedKind.CONVOY, convoy) for convoy in finder.convoys()),
        *((NeedKind.SHIPPING, ship) for ship in finder.cargo_ships()),
    ]
    if not transports:
        return
    places = _transport_places(game)
    for kind, transport in transports:
        if not transport.size:
            continue  # destroyed
        if isinstance(transport, SupplyConvoy):
            yield kind, transport, transport.position
            continue
        place = places.get(id(transport), transport.position)
        end = (
            transport.route_end
            if isinstance(transport, Convoy)
            else transport.route[-1]
        )
        if meters(place.distance_to_point(end)) > ARRIVED:
            yield kind, transport, place


def _fixed_targets(
    game: Game, finder: ObjectiveFinder
) -> Iterator[tuple[NeedKind, MissionTarget]]:
    """The kinds and targets of every need but those of convoys and ships
    under way."""
    player = finder.is_player
    # The orbit is planned by the enemy's threat zones: with none left there is
    # no farthest base, nor an orbit.
    if not game.threat_zone_for(player.opponent).all.is_empty and any(
        not isinstance(cp, OffMapSpawn) for cp in finder.friendly_control_points()
    ):
        yield NeedKind.AWACS, finder.farthest_friendly_control_point()

    for cp in finder.vulnerable_control_points(roll=False):
        if isinstance(cp, NavalControlPoint) and not cp.runway_is_operational():
            continue  # sunk
        yield NeedKind.CAP, cp

    for front_line in finder.front_lines():
        enemy_cp = front_line.control_point_hostile_to(player)
        if enemy_cp.deployable_front_line_units > 0:
            yield NeedKind.CAS, front_line

    for site in finder.enemy_air_defenses():
        yield NeedKind.DEAD, site
        if is_crippled(site):
            yield NeedKind.FINISH, site

    for cp in finder.enemy_control_points():
        for position in BattlePositions.for_control_point(cp).in_priority_order:
            yield NeedKind.ARMOR, position

    min_aircraft = game.settings.oca_target_autoplanner_min_aircraft_count
    for cp in finder.oca_targets(min_aircraft):
        if (
            isinstance(cp, Airfield)
            and cp.runway_is_operational()
            and not runway_destroyed(game, cp)
        ):
            yield NeedKind.RUNWAY, cp

    for building in finder.strike_targets():
        if building.category in _STRIKE_CATEGORIES:
            yield NeedKind.STRIKE, building

    for warships in finder.enemy_ships():
        yield NeedKind.ANTISHIP, warships


def _transport_places(game: Game) -> dict[int, Point]:
    """Where the first living unit of each convoy and cargo ship is in the
    newest snapshot, by the transport's `id()`; one with none in it is left
    out."""
    record = game.live
    if record.tick is None:
        return {}
    units = {u.name: u for u in record.tick.snapshot().units}
    mapped: Iterable[tuple[str, MultiGroupTransport]] = [
        *((name, unit.convoy) for name, unit in record.name_map.convoys.items()),
        *record.name_map.cargo_ships.items(),
    ]
    places: dict[int, Point] = {}
    for name, transport in mapped:
        unit = units.get(name)
        if unit is None or name in record.dead or id(transport) in places:
            continue
        places[id(transport)] = Point(unit.x, unit.y, game.theater.terrain)
    return places


def _station_cover(
    kind: NeedKind, covering: Iterable[Package], now: datetime
) -> tuple[Optional[Package], Optional[datetime]]:
    """The package that covers a station at `now`, if any; otherwise when the
    last of those on station leaves, None when there is none.

    A package without a flight of the station's task left (an AWACS shot down,
    its escort going home), or whose CAP goes home low on fuel, keeps no station. A flight plan edited by hand has
    no station time, so it covers for as long as it is in the ATO.
    """
    stations = [
        (*station, package)
        for package in covering
        if (station := station_of(kind, package)) is not None
    ]
    if not stations:
        return None, None
    end, duration, package = max(stations, key=lambda station: station[0])
    if now < relief_due(end, duration):
        return package, None
    return None, end if now < end else None


def relief_due(end: datetime, duration: timedelta) -> datetime:
    """When the need of a station kept for `duration` until `end` opens again."""
    return end - min(HANDOVER, duration / 2)


def describe_package(package: Package, key: NeedKey) -> str:
    """What the package for the need is there for, such as "DEAD Hawk Gori" or
    "INTERCEPT X4"."""
    if key.kind in SCRAMBLED:
        return f"{key.kind.name} {key.target}"
    return f"{key.kind.name} {package.target.name}"


def is_main_flight(flight: Flight, kind: NeedKind) -> bool:
    """Whether the flight does what a package for a need of the kind is there for;
    the others are its escorts."""
    return flight.flight_type in _TASKS[kind]


def station_of(
    kind: NeedKind, package: Package
) -> Optional[tuple[datetime, timedelta]]:
    """When the last of the package's flights leaves the station, and how long
    it stays there; None without such a flight. One that goes home early keeps none."""
    last: Optional[tuple[datetime, timedelta]] = None
    for flight in package.flights:
        if not is_main_flight(flight, kind) or flight.going_home:
            continue
        plan = flight.flight_plan
        if not isinstance(plan, PatrollingFlightPlan):
            return datetime.max, timedelta()
        if last is None or plan.patrol_end_time > last[0]:
            last = plan.patrol_end_time, plan.patrol_duration
    return last


def _same_target(a: MissionTarget, b: MissionTarget) -> bool:
    """Whether both are the same object; a carrier's base and its ship group,
    which the map shows as one, are too."""
    return _main_object(a) is _main_object(b)


def _main_object(target: MissionTarget) -> MissionTarget:
    if isinstance(target, NavalControlPoint):
        return target.find_main_tgo()
    return target


def _planner_task(need: Need) -> PackagePlanningTask[Any]:
    """The planner's task for the need, which proposes its flights."""
    target: Any = need.target
    match need.key.kind:
        case NeedKind.AWACS:
            return PlanAewc(target)
        case NeedKind.CAP:
            return PlanBarcap(target, max_orders=1)
        case NeedKind.INTERCEPT | NeedKind.DRONE:
            raise ValueError("Retribution's planner has no interceptions")
        case NeedKind.FINISH:
            raise ValueError("Retribution's planner has no light attack on a site")
        case NeedKind.CAS:
            return PlanCas(target)
        case NeedKind.CONVOY:
            return PlanConvoyInterdiction(target)
        case NeedKind.SHIPPING:
            return PlanAntiShipping(target)
        case NeedKind.DEAD:
            return PlanDead(target)
        case NeedKind.ARMOR:
            return PlanBai(target)
        case NeedKind.RUNWAY:
            settings = target.coalition.game.settings
            return PlanOcaStrike(
                target,
                aircraft_cold_start=settings.default_start_type is StartType.COLD,
            )
        case NeedKind.STRIKE:
            return PlanStrike(target)
        case NeedKind.ANTISHIP:
            return PlanAntiShip(target)
