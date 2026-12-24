from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime
from enum import Enum, auto
from typing import Dict, Iterable, Optional, Set, TYPE_CHECKING

from game.ato.airtaaskingorder import AirTaskingOrder
from game.ato.closestairfields import ObjectiveDistanceCache
from game.ato.flightplans.planningerror import PlanningError
from game.ato.flighttype import FlightType
from game.ato.package import Package
from game.commander.missionproposals import EscortType, ProposedFlight, ProposedMission
from game.commander.packagebuilder import PackageBuilder
from game.data.doctrine import Doctrine
from game.db import Database
from game.procurement import AircraftProcurementRequest
from game.profiling import MultiEventTracer
from game.settings import Settings
from game.squadrons import AirWing, Squadron
from game.theater import Airfield, ConflictTheater
from game.theater.theatergroundobject import TheaterGroundObject
from game.threatzones import ThreatZones

if TYPE_CHECKING:
    from game.ato import Flight
    from game.coalition import Coalition


class Refusal(Enum):
    """Why a package was not planned."""

    #: No aircraft for a main flight of the package.
    NO_AIRCRAFT = auto()
    #: Aircraft for the main flights, but none for an escort they need.
    NO_ESCORT = auto()
    #: A flight plan could not be made.
    PLAN_FAILED = auto()


#: What escorts the main flights need, by their target and squadrons: these decide the
#: route, whatever the number of aircraft.
EscortNeeds = dict[tuple[int, ...], dict[EscortType, bool]]


class PackageFulfiller:
    """Responsible for package aircraft allocation and flight plan layout."""

    def __init__(
        self,
        coalition: Coalition,
        theater: ConflictTheater,
        flight_db: Database[Flight],
        settings: Settings,
        escort_needs: Optional[EscortNeeds] = None,
    ) -> None:
        """With `escort_needs`, which it reads and adds to, a package is refused before
        its routes are planned, which takes long, when an escort it is sure to need has
        no aircraft. Such a package asks for no purchases."""
        self.escort_needs = escort_needs
        self.coalition = coalition
        self.theater = theater
        self.flight_db = flight_db
        self.player_missions_asap = settings.auto_ato_player_missions_asap
        self.default_start_type = settings.default_start_type
        #: Why the newest `plan_mission` planned no package; None if it did.
        self.refusal: Optional[Refusal] = None
        #: With `NO_ESCORT`, the tasks of the escorts there are no aircraft for.
        self.missing_escorts: tuple[FlightType, ...] = ()

    @property
    def is_player(self) -> bool:
        if self.coalition.player.is_blue:
            return True
        return False

    @property
    def ato(self) -> AirTaskingOrder:
        return self.coalition.ato

    @property
    def air_wing(self) -> AirWing:
        return self.coalition.air_wing

    @property
    def doctrine(self) -> Doctrine:
        return self.coalition.doctrine

    @property
    def threat_zones(self) -> ThreatZones:
        return self.coalition.opponent.threat_zone

    def add_procurement_request(self, request: AircraftProcurementRequest) -> None:
        self.coalition.add_procurement_request(request)

    def air_wing_can_plan(self, mission_type: FlightType) -> bool:
        """Returns True if it is possible for the air wing to plan this mission type.

        Not all mission types can be fulfilled by all air wings. Many factions do not
        have AEW&C aircraft, so they will never be able to plan those missions. It's
        also possible for the player to exclude mission types from their squadron
        designs.
        """
        return self.air_wing.can_auto_plan(mission_type)

    def plan_flight(
        self,
        mission: ProposedMission,
        flight: ProposedFlight,
        builder: PackageBuilder,
        missing_types: Set[FlightType],
        purchase_multiplier: int,
        ignore_range: bool = False,
    ) -> None:
        target = mission.location
        pf = builder.package.primary_flight
        if (
            pf
            and pf.flight_type in [FlightType.AEWC, FlightType.REFUELING]
            and flight.task is FlightType.ESCORT
        ):
            target = pf.departure
        if not builder.plan_flight(flight, ignore_range):
            heli = pf.is_helo if pf else False
            missing_types.add(flight.task)
            purchase_order = AircraftProcurementRequest(
                near=target,
                task_capability=flight.task,
                number=flight.num_aircraft * purchase_multiplier,
                heli=heli,
            )
            # Reserves are planned for critical missions, so prioritize those orders
            # over aircraft needed for non-critical missions.
            self.add_procurement_request(purchase_order)

    def scrub_mission_missing_aircraft(
        self,
        mission: ProposedMission,
        builder: PackageBuilder,
        missing_types: Set[FlightType],
        not_attempted: Iterable[ProposedFlight],
        purchase_multiplier: int,
    ) -> None:
        # Try to plan the rest of the mission just so we can count the missing
        # types to buy.
        for flight in not_attempted:
            self.plan_flight(
                mission, flight, builder, missing_types, purchase_multiplier
            )

        missing_types_str = ", ".join(sorted([t.name for t in missing_types]))
        builder.release_planned_aircraft()
        color = "Blue" if self.is_player else "Red"
        logging.debug(
            f"{color}: not enough aircraft in range for {mission.location.name} "
            f"capable of: {missing_types_str}"
        )

    def check_needed_escorts(self, builder: PackageBuilder) -> Dict[EscortType, bool]:
        threats = defaultdict(bool)
        for flight in builder.package.flights:
            if self.threat_zones.waypoints_threatened_by_aircraft(
                flight.flight_plan.escorted_waypoints()
            ):
                threats[EscortType.AirToAir] = True
            if self.threat_zones.waypoints_threatened_by_radar_sam(
                list(flight.flight_plan.escorted_waypoints())
            ):
                threats[EscortType.Sead] = True
        return threats

    def escorts_ruled_out(
        self,
        mission: ProposedMission,
        builder: PackageBuilder,
        escorts: Iterable[ProposedFlight],
    ) -> tuple[FlightType, ...]:
        """The tasks of the escorts that the main flights, which have no routes yet,
        are sure to need and that no aircraft are left for; none without `escort_needs`.
        """
        if self.escort_needs is None:
            return ()
        needs = self.escort_needs.get(_route_key(builder.package))
        if needs is None:
            needs = {}
            target = mission.location
            if isinstance(target, (Airfield, TheaterGroundObject)):
                # The way leads over it, whatever the route.
                zones = self.threat_zones
                place = zones.dcs_to_shapely_point(target.position)
                needs = {
                    EscortType.AirToAir: zones.threatened_by_aircraft(place),
                    EscortType.Sead: zones.threatened_by_radar_sam(place),
                }
        missing = []
        claimed: list[tuple[Squadron, int]] = []
        for escort in escorts:
            if (
                escort.optional
                or escort.escort_type is None
                or not needs.get(escort.escort_type)
                or not self.can_plan_escort(escort.escort_type)
            ):
                continue
            squadron = builder.squadron_for(escort)
            if squadron is None:
                missing.append(escort.task)
            else:
                # Not there for the next one.
                squadron.untasked_aircraft -= escort.num_aircraft
                claimed.append((squadron, escort.num_aircraft))
        for squadron, count in claimed:
            squadron.untasked_aircraft += count
        return tuple(missing)

    def can_plan_escort(self, type: EscortType) -> bool:
        if type == EscortType.AirToAir:
            return self.air_wing_can_plan(FlightType.ESCORT)
        elif type == EscortType.Sead:
            for task in [
                FlightType.SEAD,
                FlightType.SEAD_ESCORT,
                FlightType.SEAD_SWEEP,
            ]:
                if self.air_wing_can_plan(task):
                    return True
        elif type == EscortType.Refuel:
            return self.air_wing_can_plan(FlightType.REFUELING)
        return False

    def plan_mission(
        self,
        mission: ProposedMission,
        purchase_multiplier: int,
        now: datetime,
        tracer: MultiEventTracer,
        ignore_range: bool = False,
    ) -> Optional[Package]:
        """Allocates aircraft for a proposed mission and returns its package.

        Returns None if aircraft are missing. Raises PlanningError if a flight plan
        could not be made; any other error is raised too. Either way `refusal` says
        why, and no aircraft of the package's flights stay claimed.
        """
        self.refusal = None
        self.missing_escorts = ()
        builder = PackageBuilder(
            mission.location,
            ObjectiveDistanceCache.get_closest_airfields(mission.location),
            self.air_wing,
            self.coalition.laser_code_registry,
            self.flight_db,
            self.is_player,
            self.default_start_type,
            mission.asap,
        )
        try:
            return self._plan_package(
                mission, builder, purchase_multiplier, now, tracer, ignore_range
            )
        except Exception:
            builder.release_planned_aircraft()
            self.refusal = Refusal.PLAN_FAILED
            raise

    def _plan_package(
        self,
        mission: ProposedMission,
        builder: PackageBuilder,
        purchase_multiplier: int,
        now: datetime,
        tracer: MultiEventTracer,
        ignore_range: bool,
    ) -> Optional[Package]:
        # Attempt to plan all the main elements of the mission first. Escorts
        # will be planned separately so we can prune escorts for packages that
        # are not expected to encounter that type of threat.
        missing_types: Set[FlightType] = set()
        escorts = []
        for proposed_flight in mission.flights:
            if proposed_flight.escort_type is not None or proposed_flight.optional:
                # Escorts are planned after the primary elements of the package.
                # If the package does not need escorts they may be pruned.
                escorts.append(proposed_flight)
                continue
            if not self.air_wing_can_plan(proposed_flight.task):
                # This air wing can never plan this mission type because they do not
                # have compatible aircraft or squadrons. Skip fulfillment so that we
                # don't place the purchase request.
                missing_types.add(proposed_flight.task)
                break
            with tracer.trace("Flight planning"):
                self.plan_flight(
                    mission,
                    proposed_flight,
                    builder,
                    missing_types,
                    purchase_multiplier,
                    ignore_range,
                )

        if missing_types:
            self.scrub_mission_missing_aircraft(
                mission, builder, missing_types, escorts, purchase_multiplier
            )
            self.refusal = Refusal.NO_AIRCRAFT
            return None

        if not builder.package.flights:
            # The non-escort part of this mission is unplannable by this faction. Scrub
            # the mission and do not attempt planning escorts because there's no reason
            # to buy them because this mission will never be planned.
            self.refusal = Refusal.NO_AIRCRAFT
            return None

        missing = self.escorts_ruled_out(mission, builder, escorts)
        if missing:
            self.missing_escorts = missing
            builder.release_planned_aircraft()
            self.refusal = Refusal.NO_ESCORT
            return None

        # Create flight plans for the main flights of the package so we can
        # determine threats. This is done *after* creating all of the flights
        # rather than as each flight is added because the flight plan for
        # flights that will rendezvous with their package will be affected by
        # the other flights in the package. Escorts will not be able to
        # contribute to this.
        for flight in builder.package.flights:
            with tracer.trace("Flight plan population"):
                flight.recreate_flight_plan()

        needed_escorts = self.check_needed_escorts(builder)
        if self.escort_needs is not None:
            self.escort_needs[_route_key(builder.package)] = needed_escorts
        for escort in escorts:
            # Without a type it is an optional flight, wanted whatever the threat.
            if escort.escort_type is None or (
                needed_escorts[escort.escort_type]
                and self.can_plan_escort(escort.escort_type)
            ):
                with tracer.trace("Flight planning"):
                    self.plan_flight(
                        mission,
                        escort,
                        builder,
                        set() if escort.optional else missing_types,
                        purchase_multiplier,
                    )

        # Check again for unavailable aircraft. If the escort was required and
        # none were found, scrub the mission.
        if missing_types:
            # Before the scrub, which adds escorts that are not needed.
            self.missing_escorts = tuple(
                escort.task for escort in escorts if escort.task in missing_types
            )
            self.scrub_mission_missing_aircraft(
                mission, builder, missing_types, escorts, purchase_multiplier
            )
            self.refusal = Refusal.NO_ESCORT
            return None

        package = builder.build()
        optional = {escort.task for escort in escorts if escort.optional}
        # Add flight plans for escorts.
        for flight in list(package.flights):
            try:
                if not flight.flight_plan.waypoints:
                    with tracer.trace("Flight plan population"):
                        flight.recreate_flight_plan()
            except PlanningError:
                if flight.flight_type not in optional:
                    raise
                package.remove_flight(flight)

        if package.has_players and self.player_missions_asap:
            package.auto_asap = True
            package.set_tot_asap(now)

        return package


def _route_key(package: Package) -> tuple[int, ...]:
    return id(package.target), *(id(f.squadron) for f in package.flights)
