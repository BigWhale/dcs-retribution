"""New orders for a CAP in the air.

DCS takes no new orders for a group through the companion, so the flight is removed
from the mission and spawned again where a snapshot saw it, with the fuel and weapons it
had there and another route: against a raid, as an interception from the air, or to the
CAP of another base. `may_redirect` says which CAPs may be.

It stays the same flight in the same package, so its aircraft and pilots are never given
back. `plan_against_raid` and `plan_to_base` make the new plan and leave the flight as it
was. The `Redirect` they return is used in this order:

1. within `in_place` the flight has its new plan, for its group to be generated
   (`generate_flight_table` with `resumed`), named (`reserve_package`) and made fit for
   the mission (`prepare_spawn`). Afterwards it is as before again;
2. the group `old_name` is removed from the mission. Unless that is sure to have
   happened, nothing more is done, and the flight goes on as before;
3. `apply` gives the flight its new orders for good, and its new names;
4. what `apply` returned is spawned.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional, TYPE_CHECKING

from dcs.mapping import Point

from game.ato.flightplans.ibuilder import IBuilder
from game.ato.flightplans.patrolling import PatrollingFlightPlan
from game.ato.flightplans.planningerror import PlanningError
from game.ato.flightplans.waypointbuilder import WaypointBuilder
from game.ato.flighttype import FlightType
from game.ato.packagewaypoints import PackageWaypoints
from game.ato.traveltime import GroundSpeed
from game.companionlink.commands import SpawnRequest
from game.companionlink.flightspawn import Reservation, unit_names, without_units
from game.companionlink.flightstatus import oldest_read
from game.companionlink.resume import Resumed, ResumedUnit, ResumePlan, plan_resume
from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.navmesh import NavMeshError
from game.theater import MissionTarget, Player
from game.utils import Distance, meters, nautical_miles
from game.warcommander.contacts import Raid, known_aircraft
from game.warcommander.decide import AtoPort, end_handovers
from game.warcommander.intercept import interception_need, meeting_point
from game.warcommander.needs import (
    Need,
    NeedKey,
    NeedKind,
    describe_package,
    find_needs,
)
from game.warcommander.planner import side_name

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package

log = logging.getLogger("game.warcommander")

#: A CAP this close to a known enemy aircraft deals with it by itself.
ENEMY_WITHIN = nautical_miles(40)
#: A player this close would see it vanish.
PLAYER_WITHIN = nautical_miles(10)
#: Mission time between two redirects of a flight.
AGAIN_AFTER = timedelta(minutes=10)
#: The internal fuel each aircraft must have, as a fraction.
LEAST_FUEL = 0.4
#: The oldest snapshot that says where the flight is.
FRESH = timedelta(seconds=15)

#: Where the flight is, in its new plan's waypoints: the first after the takeoff.
_HERE = 1


class RedirectRefused(RuntimeError):
    """The flight cannot be redirected so; the text says why, for a report."""


@dataclass(frozen=True)
class _Orders:
    """All of a flight and its package that a redirect changes, but for its roster and
    what it is called in the mission."""

    need: Optional[NeedKey]
    target: MissionTarget
    time_over_target: datetime
    takes_over: bool
    waypoints: Optional[PackageWaypoints]
    task: FlightType
    plan: IBuilder[Any, Any]
    intercepts: tuple[str, ...]
    intercept_at: Optional[Point]

    @classmethod
    def of(cls, flight: Flight) -> _Orders:
        package = flight.package
        return cls(
            package.need,
            package.target,
            package.time_over_target,
            package.takes_over,
            package.waypoints,
            flight.flight_type,
            flight._flight_plan_builder,
            flight.intercepts,
            flight.intercept_at,
        )

    def give(self, flight: Flight) -> None:
        package = flight.package
        package.need = self.need
        package.target = self.target
        package.time_over_target = self.time_over_target
        package.takes_over = self.takes_over
        package.waypoints = self.waypoints
        flight.flight_type = self.task
        flight._flight_plan_builder = self.plan
        flight.intercepts = self.intercepts
        flight.intercept_at = self.intercept_at


class Redirect:
    """A flight's new orders, not given yet."""

    def __init__(
        self, flight: Flight, need: Need, orders: _Orders, resumed: ResumePlan
    ) -> None:
        assert flight.live_group_name is not None
        self.flight = flight
        self.need = need
        #: The flight's group in the mission, to be removed.
        self.old_name: str = flight.live_group_name
        #: For `generate_flight_table`.
        self.resumed = resumed
        self._orders = orders
        self._reservation: Optional[Reservation] = None

    @property
    def arrives(self) -> datetime:
        """When it is where it is sent."""
        return self._orders.time_over_target

    @contextmanager
    def in_place(self) -> Iterator[None]:
        """The flight has its new orders meanwhile, and is not launched: it has no name
        in the mission until one is reserved, which is kept for `apply`."""
        flight = self.flight
        orders = _Orders.of(flight)
        reservation = flight.reservation
        try:
            self._orders.give(flight)
            flight.reservation = self._reservation
            flight.launched = False
            flight.live_group_name = None
            yield
            self._reservation = flight.reservation
        finally:
            orders.give(flight)
            flight.reservation = reservation
            flight.launched = True
            flight.live_group_name = self.old_name

    def apply(
        self,
        game: Game,
        request: SpawnRequest,
        now: datetime,
        ato: AtoPort,
        launching: Collection[Flight],
        not_saved: Sequence[Flight] = (),
    ) -> Optional[SpawnRequest]:
        """Gives the flight its new orders for good, its old group being gone; what is
        to be spawned now, `request` without the aircraft that died since. None when
        all have: then nothing changes.

        The roster has only the aircraft that go on, the name map only the new names.
        A package that was to relieve the CAP may go at once. `launching` holds the
        flights on their way into the mission, `not_saved` those of a package that is
        in no ATO yet."""
        flight, package = self.flight, self.flight.package
        record = game.live
        gone = {
            n
            for n, unit in enumerate(self.resumed.state.units)
            if unit.name in record.dead
        }
        members = [m for n, m in enumerate(self.resumed.members) if n not in gone]
        if not members:
            return None
        request = without_units(request, gone)

        player = flight.blue
        packages = game.war.side(player).packages
        before = package.need
        assert before is not None
        was = describe_package(package, before)
        if packages.get(before) is package:
            del packages[before]
        self._orders.give(flight)
        packages[self.need.key] = package

        dropped = [m for m in flight.roster.members if m not in members]
        flight.roster.members = members
        for member in dropped:
            if member.tgp_laser_code is not None:
                member.release_tgp_laser_code()
        if dropped:
            held = [f for p in flight.coalition.ato.packages for f in p.flights]
            flight.squadron.return_all_but_held_by([*held, *not_saved])

        flight.redirected_at = now
        flight.reservation = self._reservation
        flight.live_group_name = request.name
        names = unit_names(request)
        record.forget_units(names)
        record.name_map.add_launched(flight, names)

        needs = find_needs(game, player, now)
        end_handovers(game, player, now, ato, needs, launching)
        log.info(
            f"Commander: {side_name(player)}: redirected {was} to "
            f"{describe_package(package, self.need.key)}: {flight.count} x "
            f"{flight.unit_type}, there at {self.arrives:%H:%M:%S}"
        )
        return request


def may_redirect(
    game: Game,
    player: Player,
    package: Package,
    snapshot: LiveSnapshot,
    now: datetime,
) -> bool:
    """Whether the package, one of the player's side, is a CAP that may get new orders
    where the snapshot, one of the followed mission, saw it."""
    if (
        package.need is None
        or package.need.kind is not NeedKind.CAP
        or len(package.flights) != 1
    ):
        return False
    [flight] = package.flights
    if (
        not flight.launched
        or flight.live_group_name is None
        or flight.flight_type is not FlightType.BARCAP
        or flight.client_count
    ):
        return False
    if flight.redirected_at is not None and now < flight.redirected_at + AGAIN_AFTER:
        return False
    read = oldest_read(snapshot)
    if read is None or now - read > FRESH:
        return False

    living = set(game.live.name_map.flight_units(flight)) - game.live.dead
    units = [u for u in snapshot.units if u.name in living]
    if not units or len(units) < len(living):
        return False
    if not all(
        u.in_air and u.player is None and u.fuel is not None and u.fuel >= LEAST_FUEL
        for u in units
    ):
        return False
    players = [u for u in snapshot.units if u.player is not None]
    return not _near(units, players, PLAYER_WITHIN) and not _near(
        units, known_aircraft(game, player, snapshot), ENEMY_WITHIN
    )


def plan_against_raid(
    game: Game, flight: Flight, raid: Raid, snapshot: LiveSnapshot, now: datetime
) -> Redirect:
    """The flight, one that may be redirected, meets the raid. `RedirectRefused` when
    it cannot."""
    seen = _seen(game, flight, snapshot, now)
    aircraft = flight.unit_type
    speed = GroundSpeed.for_aircraft(aircraft, aircraft.preferred_patrol_altitude)
    place = meeting_point(raid, _place(flight, seen.state.lead), speed, timedelta())
    if place is None:
        raise RedirectRefused("too late")
    need = interception_need(raid)
    return _plan(
        game, flight, need, FlightType.INTERCEPTION, seen, now, raid.groups, place
    )


def plan_to_base(
    game: Game, flight: Flight, need: Need, snapshot: LiveSnapshot, now: datetime
) -> Redirect:
    """The flight, one that may be redirected, flies the CAP of another base.
    `RedirectRefused` when it cannot."""
    seen = _seen(game, flight, snapshot, now)
    return _plan(game, flight, need, FlightType.BARCAP, seen, now)


def _plan(
    game: Game,
    flight: Flight,
    need: Need,
    task: FlightType,
    seen: ResumePlan,
    now: datetime,
    intercepts: tuple[str, ...] = (),
    intercept_at: Optional[Point] = None,
) -> Redirect:
    package = flight.package
    before = _Orders.of(flight)
    try:
        package.need = need.key
        package.target = need.target
        package.takes_over = False
        package.waypoints = None
        flight.intercepts = intercepts
        flight.intercept_at = intercept_at
        flight.set_flight_type(task)
        _fly_from_here(flight, seen.state.lead, now)
        state = Resumed(flight, game.settings, _HERE, seen.state.units)
        orders = _Orders.of(flight)
    except (PlanningError, NavMeshError) as ex:
        what = f"{side_name(flight.blue)}: no way for {flight} to {need.target.name}"
        log.info(f"Commander: {what}: {ex}")
        raise RedirectRefused("no route") from ex
    finally:
        before.give(flight)
    return Redirect(flight, need, orders, ResumePlan(seen.members, state))


def _fly_from_here(flight: Flight, lead: ResumedUnit, now: datetime) -> None:
    """Has the flight's new plan lead from where it is at `now` to its station."""
    plan = flight.flight_plan
    assert isinstance(plan, PatrollingFlightPlan)
    station = plan.layout.patrol_start
    here = _place(flight, lead)
    builder = WaypointBuilder(flight)
    plan.layout.nav_to = [
        builder.nav(here, meters(lead.alt)),
        *builder.nav_path(here, station.position, station.alt),
    ]
    way = plan.waypoints[_HERE : plan.waypoints.index(station) + 1]
    travel = sum(
        (plan.total_time_between_waypoints(a, b) for a, b in zip(way, way[1:])),
        timedelta(),
    )
    flight.package.time_over_target = now + travel - plan.tot_offset


def _seen(
    game: Game, flight: Flight, snapshot: LiveSnapshot, now: datetime
) -> ResumePlan:
    """The flight's aircraft as the snapshot has them."""
    seen = plan_resume(game, flight, snapshot, now)
    if seen is None:
        raise RedirectRefused("it is not in the air")
    return seen


def _place(flight: Flight, unit: ResumedUnit) -> Point:
    return flight.departure.position.new_in_same_map(unit.x, unit.y)


def _near(
    ours: Sequence[LiveUnit], others: Sequence[LiveUnit], within: Distance
) -> bool:
    return any(
        math.hypot(a.x - b.x, a.y - b.y) <= within.meters for a in ours for b in others
    )
