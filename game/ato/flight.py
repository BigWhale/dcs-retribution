from __future__ import annotations

import random
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any, List, Optional, TYPE_CHECKING

from dcs import Point
from dcs.planes import C_101CC, C_101EB, Su_33, FA_18C_hornet, C_130J_30

from game.dcs.aircrafttype import AircraftType
from game.theater import ControlPoint, MissionTarget
from pydcs_extensions.hercules.hercules import Hercules
from .flightmembers import FlightMembers
from .flightroster import FlightRoster
from .flightstate import FlightState, Navigating, Uninitialized
from .flightstate.killed import Killed
from .flighttype import FlightType
from .loadouts import Weapon
from ..radio.CallsignContainer import CallsignContainer
from ..radio.RadioFrequencyContainer import RadioFrequencyContainer
from ..radio.TacanContainer import TacanContainer
from ..radio.radios import RadioFrequency
from ..radio.tacan import TacanChannel
from ..sidc import (
    Entity,
    SidcDescribable,
    StandardIdentity,
    Status,
    SymbolSet,
)

if TYPE_CHECKING:
    from dcs.terrain import ParkingSlot

    from game.companionlink.flightspawn import Reservation
    from game.companionlink.flightstatus import FlightStatus
    from game.sim.gameupdateevents import GameUpdateEvents
    from game.sim.simulationresults import SimulationResults
    from game.squadrons import Squadron, Pilot
    from game.theater.player import Player
    from game.transfers import TransferOrder
    from game.data.weapons import WeaponType
    from .flightmember import FlightMember
    from .flightplans.flightplan import FlightPlan
    from .flightwaypoint import FlightWaypoint
    from .package import Package
    from .starttype import StartType

F18_TGP_PYLON: int = 4


class Flight(
    SidcDescribable, RadioFrequencyContainer, TacanContainer, CallsignContainer
):
    def __init__(
        self,
        package: Package,
        squadron: Squadron,
        count: int,
        flight_type: FlightType,
        start_type: StartType,
        divert: Optional[ControlPoint],
        custom_name: Optional[str] = None,
        cargo: Optional[TransferOrder] = None,
        roster: Optional[FlightRoster] = None,
        frequency: Optional[RadioFrequency] = None,
        channel: Optional[TacanChannel] = None,
        callsign_tcn: Optional[str] = None,
        claim_inv: bool = True,
    ) -> None:
        self.id = uuid.uuid4()
        self.package = package
        self.coalition = squadron.coalition
        self.squadron = squadron
        self.flight_type = flight_type
        if claim_inv:
            self.squadron.claim_inventory(count)
        if roster is None:
            self.roster = FlightMembers(self, initial_size=count)
        else:
            self.roster = FlightMembers.from_roster(self, roster)
        self.divert = divert

        self.start_type = start_type
        self.custom_name = custom_name
        self.group_id: int = 0
        # A dynamic campaign's flight once it is spawned in the live mission.
        self.launched = False
        # The group name it was spawned as in the live mission, once launched.
        self.live_group_name: Optional[str] = None
        # The mission clock when its spawn was confirmed; None for one a pick-up
        # adopted, whose spawn nobody here saw.
        self.launched_at: Optional[datetime] = None
        # It was removed from the live mission on purpose, by the user or a commander:
        # that it is gone tells nothing of how it fared.
        self.taken_away = False
        # The groups of the incursion it is sent against, by their names in the mission
        # (`FlightType.INTERCEPTION`).
        self.intercepts: tuple[str, ...] = ()
        # When a general last gave it new orders in the air, and when it leaves its
        # station then: at the time it had before.
        self.redirected_at: Optional[datetime] = None
        self.station_end: Optional[datetime] = None
        # A CAP that has left its station low on fuel (`flightstatus`).
        self.going_home = False
        # When its landed aircraft are free again, once it has finished.
        self.turned_around_at: Optional[datetime] = None
        # It was due and had to wait for a landed plane to park
        # (`game.companionlink.taxiin`) or for its runway to be repaired: it is never
        # overdue.
        self.waited = False
        # It was removed from the live mission to let a landed plane pass, and is to
        # be launched again.
        self.made_way = False
        # The group id and name it has or will be launched with in one live
        # mission, taken when the first flight of its package is launched.
        self.reservation: Optional[Reservation] = None
        # What its aircraft are doing in the live mission, once launched: from
        # its start type at the spawn, then from each followed snapshot.
        self.live_status: Optional[FlightStatus] = None
        # The parking slots a dynamic campaign's launch generates the flight on,
        # set only while `generate_flight_table` runs (None in a save).
        self.parking_override: Optional[list[ParkingSlot]] = None

        self.frequency = frequency
        if self.unit_type.dcs_unit_type.tacan:
            self.tacan = channel
            self.tcn_name = callsign_tcn

        self.initialize_fuel()
        self.use_same_loadout_for_all_members = True
        self.use_same_livery_for_all_members = True

        # Only used by transport missions.
        self.cargo = cargo

        # Flight properties that can be set in the mission editor. This is used for
        # things like HMD selection, ripple quantity, etc. Any values set here will take
        # the place of the defaults defined by DCS.
        #
        # This is a part of the Flight rather than the Loadout because DCS does not
        # associate these choices with the loadout, and we don't want to reset these
        # options when players switch loadouts.
        self.props: dict[str, Any] = {}

        # Used for simulating the travel to first contact.
        self.state: FlightState = Uninitialized(self, squadron.settings)

        # Will be replaced with a more appropriate FlightPlan later, but start with a
        # cheaply constructed one since adding more flights to the package may affect
        # the optimal layout.
        from .flightplans.flightplanbuildertypes import FlightPlanBuilderTypes

        self._flight_plan_builder = FlightPlanBuilderTypes.for_flight(self)(self)

        is_f18 = self.squadron.aircraft.dcs_unit_type.id == FA_18C_hornet.id
        on_land = not self.squadron.location.is_fleet
        if on_land and is_f18 and self.coalition.game.settings.atflir_autoswap:
            for fm in self.roster.members:
                fm.loadout.pylons[F18_TGP_PYLON] = Weapon.with_clsid(
                    str(
                        FA_18C_hornet.Pylon4.AN_AAQ_28_LITENING___Targeting_Pod[1][
                            "clsid"
                        ]
                    )
                )

        # altitude offset for planes
        offset_factor = self.coalition.game.settings.max_plane_altitude_offset
        offset_factor = random.randint(0, offset_factor)
        self.plane_altitude_offset = 1000 * offset_factor * random.choice([-1, 1])

    @property
    def available_callsigns(self) -> List[str]:
        callsigns = set()
        dcs_unit = self.squadron.aircraft.dcs_unit_type
        category = dcs_unit.category
        category = "Air" if category == "Interceptor" else category
        for name in self.squadron.coalition.faction.country.callsign[category]:
            callsigns.add(name)
        if hasattr(dcs_unit, "callnames"):
            country_name = self.squadron.coalition.faction.country.name
            for c in dcs_unit.callnames:
                if "Combined Joint Task Forces" in country_name or c == country_name:
                    for name in dcs_unit.callnames[c]:
                        callsigns.add(name)
        return sorted(callsigns)

    @property
    def flight_plan(self) -> FlightPlan[Any]:
        return self._flight_plan_builder.get_or_build()

    def degrade_to_custom_flight_plan(self) -> None:
        from .flightplans.custom import Builder as CustomBuilder

        followed = self.flight_plan.followed
        target_was_at = self.flight_plan.target_was_at
        self._flight_plan_builder = CustomBuilder(self, self.flight_plan.waypoints[1:])
        self.recreate_flight_plan()
        # The waypoints kept carry their shifts; the takeoff is built anew.
        self.flight_plan.followed = {
            role: movement for role, movement in followed.items() if role != "departure"
        }
        self.flight_plan.target_was_at = target_was_at

    def __getstate__(self) -> dict[str, Any]:
        state = self.__dict__.copy()
        # Avoid persisting the flight state since that's not (currently) used outside
        # mission generation. This is a bit of a hack for the moment and in the future
        # we will need to persist the flight state, but for now keep it out of save
        # compat (it also contains a generator that cannot be pickled).
        del state["state"]
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        state["state"] = Uninitialized(self, state["squadron"].settings)
        if "use_same_loadout_for_all_members" not in state:
            state["use_same_loadout_for_all_members"] = True
        if "launched" not in state:
            state["launched"] = False
        if "live_group_name" not in state:
            state["live_group_name"] = None
        if "live_status" not in state:
            state["live_status"] = None
        if "parking_override" not in state:
            state["parking_override"] = None
        self.__dict__.update(state)
        if isinstance(self.roster, FlightRoster):
            self.roster = FlightMembers.from_roster(self, self.roster)

    @property
    def blue(self) -> Player:
        return self.squadron.player

    @property
    def standard_identity(self) -> StandardIdentity:
        if self.blue.is_blue:
            return StandardIdentity.FRIEND
        elif self.blue.is_red:
            return StandardIdentity.HOSTILE_FAKER
        else:
            return StandardIdentity.UNKNOWN

    @property
    def sidc_status(self) -> Status:
        return Status.PRESENT if self.alive else Status.PRESENT_DESTROYED

    @property
    def symbol_set_and_entity(self) -> tuple[SymbolSet, Entity]:
        return SymbolSet.AIR, self.flight_type.entity_type

    @property
    def departure(self) -> ControlPoint:
        return self.squadron.location

    @property
    def arrival(self) -> ControlPoint:
        return self.squadron.arrival

    @property
    def count(self) -> int:
        return self.roster.max_size

    @property
    def client_count(self) -> int:
        return self.roster.player_count

    def aircraft_in_use(self, ai_only: bool = False) -> int:
        """How many aircraft the flight holds, or with `ai_only` how many of them no
        human flies: all until it is launched, then those that are not dead. One that
        landed is held until the flight leaves the ATO."""
        count = self.count - (self.client_count if ai_only else 0)
        if not self.launched:
            return count
        live = self.coalition.game.live
        names = live.name_map.flight_units(self)
        if not names:
            return count
        living = 0
        for name in names:
            pilot = live.name_map.aircraft[name].pilot
            if name not in live.dead and not (ai_only and pilot and pilot.player):
                living += 1
        # After Continue the roster has only the aircraft that fly on, but the name map
        # is the old mission's until the new one is followed.
        return min(count, living)

    @property
    def unit_type(self) -> AircraftType:
        return self.squadron.aircraft

    @property
    def is_lha(self) -> bool:
        return self.unit_type.lha_capable

    @property
    def is_helo(self) -> bool:
        return self.unit_type.helicopter

    @property
    def is_hercules(self) -> bool:
        if self.unit_type == AircraftType.named("C-130J-30"):
            return True
        return self.unit_type == AircraftType.named("C-130J-30 Super Hercules")

    @property
    def points(self) -> List[FlightWaypoint]:
        return self.flight_plan.waypoints[1:]

    @property
    def custom_targets(self) -> List[MissionTarget]:
        return [
            MissionTarget(wpt.name, wpt.position)
            for wpt in self.flight_plan.layout.custom_waypoints
        ]

    def position(self) -> Point:
        return self.state.estimate_position()

    def resize(self, new_size: int) -> None:
        self.squadron.claim_inventory(new_size - self.count)
        self.roster.resize(new_size)

    def set_pilot(self, index: int, pilot: Optional[Pilot]) -> None:
        self.roster.set_pilot(index, pilot)

    @property
    def missing_pilots(self) -> int:
        return self.roster.missing_pilots

    def iter_members(self) -> Iterator[FlightMember]:
        yield from self.roster.members

    def set_flight_type(self, var: FlightType) -> None:
        self.flight_type = var

        # Update _flight_plan_builder so that the builder class remains relevant
        # to the flight type
        from .flightplans.flightplanbuildertypes import FlightPlanBuilderTypes

        self._flight_plan_builder = FlightPlanBuilderTypes.for_flight(self)(self)

    def return_pilots_and_aircraft(self) -> None:
        self.roster.clear()
        self.squadron.claim_inventory(-self.aircraft_in_use())

    def initialize_fuel(self) -> None:
        unit_type = self.unit_type.dcs_unit_type
        self.fuel = unit_type.fuel_max
        # Special cases where we want less fuel for takeoff
        if unit_type == Su_33:
            if self.flight_type.is_air_to_air:
                self.fuel = Su_33.fuel_max / 2.2
            else:
                self.fuel = Su_33.fuel_max * 0.8
        elif unit_type in {C_101EB, C_101CC}:
            self.fuel = unit_type.fuel_max * 0.5
        elif unit_type in {Hercules, C_130J_30}:
            self.fuel = unit_type.fuel_max * 0.75

    def any_member_has_weapon_of_type(self, weapon_type: WeaponType) -> bool:
        return any(
            m.loadout.has_weapon_of_type(weapon_type) for m in self.iter_members()
        )

    def __repr__(self) -> str:
        return self.__str__()

    def __str__(self) -> str:
        string = f"[{self.flight_type}] {self.count} x {self.unit_type} - {self.start_type.value}"
        if self.custom_name:
            return f"{self.custom_name} - {string}"
        return string

    def abort(self) -> None:
        from .flightplans.rtb import RtbFlightPlan

        self._flight_plan_builder = RtbFlightPlan.builder_type()(self)
        plan = self._flight_plan_builder.get_or_build()

        self.set_state(
            Navigating(
                self,
                self.squadron.settings,
                plan.abort_index,
                has_aborted=True,
            )
        )

    def set_state(self, state: FlightState) -> None:
        self.state = state

    def on_game_tick(
        self, events: GameUpdateEvents, time: datetime, duration: timedelta
    ) -> None:
        self.state.on_game_tick(events, time, duration)

    def should_halt_sim(self) -> bool:
        return self.state.should_halt_sim()

    @property
    def alive(self) -> bool:
        return self.state.alive

    def kill(self, results: SimulationResults, events: GameUpdateEvents) -> None:
        # This is a bit messy while we're in transition from turn-based to turnless
        # because we want the simulation to have minimal impact on the save game while
        # turns exist so that loading a game is essentially a way to reset the
        # simulation to the start of the turn. As such, we don't actually want to mark
        # pilots killed or reduce squadron aircraft availability, but we do still need
        # the UI to reflect that aircraft were lost and avoid generating those flights
        # when the mission is generated.
        #
        # For now we do this by logging the kill in the SimulationResults, which is
        # similar to the Debriefing. We also set the flight's state to Killed, which
        # will prevent it from being spawned in the mission and updates the SIDC.
        # This does leave an opportunity for players to cheat since the UI won't stop
        # them from cancelling a dead flight, returning the aircraft to the pool. Not a
        # big deal for now.
        # TODO: Support partial kills.
        self.set_state(
            Killed(self.state.estimate_position(), self, self.squadron.settings)
        )
        events.update_flight(self)
        for pilot in self.roster.iter_pilots():
            if pilot is not None:
                results.kill_pilot(self, pilot)

    def recreate_flight_plan(self, dump_debug_info: bool = False) -> None:
        self._flight_plan_builder.regenerate(dump_debug_info)

    @staticmethod
    def clone_flight(flight: Flight) -> Flight:
        clone = Flight(
            flight.package,
            flight.squadron,
            flight.count,
            flight.flight_type,
            flight.start_type,
            flight.divert,
        )
        clone.intercepts = flight.intercepts
        return clone
