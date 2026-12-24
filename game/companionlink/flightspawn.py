"""A flight's group made for the live mission of a dynamic campaign.

`generate_flight_table` runs Retribution's mission generator at the mission
clock's time into a throwaway mission that holds only the flight's package,
with the flight in the start type it is launched with (on given parking slots
for a Cold or Warm start), and lifts the flight's pydcs group table out
(`Group.dict()`), with the names of everything the throwaway mission gave an
id and which of it is the package's.

A flight in the air that gets new orders is generated the same way, its aircraft
where a snapshot saw them (`resumed`).

The flights of a package name each other (an escort the flight it protects)
but are launched one by one, so `reserve_package` gives each a group id and a
name in the running mission when the first is launched. A `Reservation` is
saved with its flight and holds for that mission alone. `refresh_name` changes
a reserved name that was taken since.

`prepare_spawn` then makes the table fit the running mission: the flight's
reserved group id and name, new unit ids, the running mission's ids for what
it names there (the ids of the two missions differ once a group is dead), AI
skills, mission times turned into the live mission's model times, and
conditions in place of the mission triggers it leaves behind. The result is
the `POST /v1/spawn` request for DCS Companion; `unit_names` gives its unit
names, which a confirmed launch adds to the name map.

Only a dynamic campaign's launcher calls these.
"""

from __future__ import annotations

import logging
import math
import re
import tempfile
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from dcs.task import TargetType
from dcs.terrain import ParkingSlot
from dcs.unitgroup import FlyingGroup, Group

from game.ato.flightstate import Uninitialized, WaitingForStart
from game.ato.flighttype import FlightType
from game.ato.starttype import StartType
from game.companionlink.commands import SpawnRequest
from game.companionlink.engage import attack_places, attacks
from game.companionlink.resume import ResumePlan
from game.companionlink.snapshot import LiveSnapshot
from game.companionlink.stopconditions import replace_triggers
from game.utils import feet

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.missiongenerator import MissionGenerator

log = logging.getLogger("game.companionlink")

#: Retribution's group name: `<flight>|<country>|<n>|<type>|`.
_NAME = re.compile(r"^(?P<head>.*\|\d+\|)(?P<n>\d+)(?P<tail>\|[^|]*\|)$")

#: Skills a spawned group cannot have: nobody sits in its cockpits.
_HUMAN_SKILLS = ("Client", "Player")
_AI_SKILL = "High"

#: The task that names the group it protects, by its id.
_ESCORT = "Escort"

#: The lowest an attack is ordered above its target's ground, in metres.
_LOWEST_ATTACK = feet(500).meters

#: How far from a bombed place something may stand to tell the ground there, in metres.
_SAME_GROUND = 1000

#: The fields that hold a unit's or a static's id.
_UNIT_KEYS = ("unitId", "missionUnitId", "linkUnit", "helipadId")


class LaunchRefused(RuntimeError):
    """The flight has nothing left to do in the running mission; the text says
    why."""


class TargetGone(LaunchRefused):
    """None of the groups a flight was to attack is in the running mission."""

    def __init__(self) -> None:
        super().__init__("its target is not in the mission")


class EscortedGone(LaunchRefused):
    """The flight an escort was to protect has left the ATO, or was neither
    launched nor given a group id in the running mission."""

    def __init__(self) -> None:
        super().__init__("the flight it escorts is gone")


@dataclass(frozen=True)
class Reservation:
    """The group id and name a flight has in one mission, launched or not."""

    #: The mission they are for: the snapshot's boot and session.
    mission: tuple[str, int]
    group_id: int
    name: str


@dataclass(frozen=True)
class GeneratedGroup:
    """A flight's group in the throwaway mission: its id and names there."""

    group_id: int
    name: str
    unit_names: tuple[str, ...]


@dataclass(frozen=True)
class Generated:
    """A flight's group as the throwaway mission has it."""

    #: The pydcs group table (`Group.dict()`).
    table: dict[str, Any]
    #: The DCS country id.
    country: int
    #: "plane" or "helicopter".
    category: str
    #: The name of every group of the throwaway mission, by its id there.
    groups: Mapping[int, str]
    #: The name of every unit and static of the throwaway mission, by its id
    #: there.
    units: Mapping[int, str]
    #: The groups of the package's flights, this one's too. A flight the
    #: throwaway mission leaves out (its plan is over by then) is not here.
    package: Mapping[Flight, GeneratedGroup]


class IdAllocator:
    """Group and unit ids for the groups launched into one mission.

    One per mission (the snapshot's boot and session): a new mission gets a
    new allocator. Every id is above both the newest snapshot's highest and
    the highest this allocator handed out, plus `GAP`, since the snapshot can
    be a minute old and other spawns may have taken ids since.
    """

    GAP = 1000

    def __init__(self) -> None:
        self._group = 0
        self._unit = 0

    def above(self, group_id: int) -> None:
        """Every group id from now on is above `group_id`."""
        self._group = max(self._group, group_id)

    def reserve_group(self, snapshot: LiveSnapshot) -> int:
        """A group id, not handed out before."""
        self._group = max(snapshot.max_group_id, self._group) + self.GAP + 1
        return self._group

    def take_units(self, snapshot: LiveSnapshot, count: int) -> list[int]:
        """`count` unit ids, none of them handed out before."""
        first = max(snapshot.max_unit_id, self._unit) + self.GAP + 1
        unit_ids = list(range(first, first + count))
        if unit_ids:
            self._unit = unit_ids[-1]
        return unit_ids


def generate_flight_table(
    game: Game,
    flight: Flight,
    now: datetime,
    start_type: StartType = StartType.IN_FLIGHT,
    parking: list[ParkingSlot] | None = None,
    resumed: Optional[ResumePlan] = None,
) -> Generated:
    """The flight's group table, and what the ids in it name.

    Retribution's generator runs at `now` into a temporary .miz, its ATOs
    holding only the flight's package for the time, with the flight in
    `start_type` due at `now`, and without the parked untasked aircraft. A
    Cold or Warm flight from an airfield stands on `parking` (one slot per
    aircraft) when given, else on the generator's own choice. With `resumed` the
    flight is in the air instead: only those of its aircraft, each at the place and
    with the fuel and weapons it has there, on the way its state says; its runway
    does not matter then. The ATOs, those two settings, the package's flights'
    start types, states and group ids and the flight's roster are as they were
    afterwards, and the flight's `parking_override` is None.
    The table has no late activation and is not uncontrolled: the companion
    spawns it when asked and it starts up at once.
    """
    from game.missiongenerator import MissionGenerator

    package = flight.package
    for f in package.flights:
        if f is flight and resumed is not None:
            continue
        if not f.squadron.location.runway_is_operational():
            # The generator would skip the flight and send its pilots home.
            raise RuntimeError(
                f"{f} cannot be generated: the runway at "
                f"{f.squadron.location.name} is not operational"
            )

    atos = [game.blue.ato, game.red.ato]
    saved_packages = [ato.packages for ato in atos]
    saved_flights = [(f, f.start_type, f.state, f.group_id) for f in package.flights]
    saved_members = flight.roster.members
    settings = game.settings
    saved_untasked = (
        settings.perf_disable_untasked_blufor_aircraft,
        settings.perf_disable_untasked_opfor_aircraft,
    )
    try:
        # Parked untasked aircraft claim a pilot each, given back only when a
        # turn begins, which a dynamic campaign never does: leave them out.
        settings.perf_disable_untasked_blufor_aircraft = True
        settings.perf_disable_untasked_opfor_aircraft = True
        for ato in atos:
            ato.packages = [package] if package in ato.packages else []
        if not any(ato.packages for ato in atos):
            raise RuntimeError(f"{flight} is in neither coalition's ATO")
        for f in package.flights:
            if f is flight:
                continue
            if isinstance(f.state, Uninitialized):
                f.state.reinitialize(now)
        flight.start_type = start_type
        flight.parking_override = parking
        if resumed is None:
            flight.set_state(WaitingForStart(flight, flight.squadron.settings, now))
        else:
            flight.roster.members = list(resumed.members)
            flight.set_state(resumed.state)
        for f in package.flights:
            f.group_id = 0  # not an earlier mission's

        generator = MissionGenerator(game, now)
        with tempfile.TemporaryDirectory(prefix="retribution-launch-") as tmp:
            generator.generate_miz(Path(tmp) / "launch.miz")

        group = generator.mission.find_group_by_id(flight.group_id)
        if flight.group_id <= 0 or not isinstance(group, FlyingGroup):
            raise RuntimeError(f"{flight} was not generated")
        country, category = _country_and_category(generator, group)
        table = group.dict()
        groups, units = _names_by_id(generator)
        members = _package_groups(generator, package)
    finally:
        (
            settings.perf_disable_untasked_blufor_aircraft,
            settings.perf_disable_untasked_opfor_aircraft,
        ) = saved_untasked
        for ato, packages in zip(atos, saved_packages):
            ato.packages = packages
        for f, saved_type, state, group_id in saved_flights:
            f.start_type = saved_type
            f.set_state(state)
            f.group_id = group_id
        flight.roster.members = saved_members
        flight.parking_override = None

    table.pop("lateActivation", None)
    table.pop("uncontrolled", None)
    return Generated(table, country, category, groups, units, members)


def _package_groups(
    generator: MissionGenerator, package: Package
) -> dict[Flight, GeneratedGroup]:
    """The group of each of the package's flights that was generated."""
    members: dict[Flight, GeneratedGroup] = {}
    for f in package.flights:
        group = generator.mission.find_group_by_id(f.group_id) if f.group_id else None
        if group is not None:
            members[f] = GeneratedGroup(
                group.id, str(group.name), tuple(str(u.name) for u in group.units)
            )
    return members


def _country_and_category(
    generator: MissionGenerator, group: FlyingGroup[Any]
) -> tuple[int, str]:
    for coalition in generator.mission.coalition.values():
        for country in coalition.countries.values():
            if group in country.helicopter_group:
                return country.id, "helicopter"
            if group in country.plane_group:
                return country.id, "plane"
    raise RuntimeError(f"group {group.name} is in no country")


def _names_by_id(
    generator: MissionGenerator,
) -> tuple[dict[int, str], dict[int, str]]:
    """The names of the mission's groups and of their units, by id."""
    groups: dict[int, str] = {}
    units: dict[int, str] = {}
    for coalition in generator.mission.coalition.values():
        for country in coalition.countries.values():
            of_country: list[Group[Any, Any]] = [
                *country.plane_group,
                *country.helicopter_group,
                *country.vehicle_group,
                *country.ship_group,
                *country.static_group,
            ]
            for group in of_country:
                groups[group.id] = str(group.name)
                for unit in group.units:
                    units[unit.id] = str(unit.name)
    return groups, units


def reserve_package(
    package: Package,
    generated: Generated,
    *,
    mission: tuple[str, int],
    snapshot: LiveSnapshot,
    ids: IdAllocator,
    taken: set[str],
) -> None:
    """Reserves a group id and a name for each flight of the package that is
    not launched and has none for `mission`, the snapshot's.

    The names are the generated ones with Retribution's `<n>` raised until
    they are free of `taken`, which each joins: the names in the snapshot,
    those sent or held by the companion, and those reserved for `mission` in
    both ATOs (two packages on one target are generated with the same names).
    A flight edited since (its type, its custom name) keeps its reserved id
    under its new name, by which a pick-up knows its group.
    """
    for flight in package.flights:
        group = generated.package.get(flight)
        if flight.launched or group is None:
            continue
        reservation = _reservation(flight, mission)
        if reservation is None:
            group_id = ids.reserve_group(snapshot)
        elif _numberless(reservation.name) != _numberless(group.name):
            group_id = reservation.group_id
        else:
            continue
        name = _free_name(group.name, taken)
        taken.add(name)
        flight.reservation = Reservation(mission, group_id, name)


def refresh_name(flight: Flight, taken: Collection[str]) -> None:
    """Gives the flight's reservation the next free name when its own is in
    `taken` by now: the companion would refuse it at every try.

    `taken` is as for `reserve_package`, without the flight's own reservation.
    """
    reservation = flight.reservation
    if reservation is None:
        return
    name = _free_name(reservation.name, taken)
    flight.reservation = replace(reservation, name=name)


def _reservation(flight: Flight, mission: tuple[str, int]) -> Optional[Reservation]:
    """The flight's reservation, if it is for `mission`."""
    reservation = flight.reservation
    if reservation is None or reservation.mission != mission:
        return None
    return reservation


def prepare_spawn(
    generated: Generated,
    *,
    flight: Flight,
    snapshot: LiveSnapshot,
    ids: IdAllocator,
    model_time: float,
) -> SpawnRequest:
    """The spawn request for the flight's generated group table, at once (no
    `at`). The flight has a reservation for the snapshot's mission.

    The table is copied, never changed. In the copy:
    - the group gets its reserved id and its units new ones (`ids`), and
      references to them follow;
    - a reference to another flight of the package, or to its units, gets the
      id its `live_group_name` has in the snapshot when it is launched, else,
      for the group, its reserved id; an `Escort` task names the package's
      primary flight so, whatever the generator wrote;
    - a reference to any other group, unit or static of the throwaway mission
      gets the id its name has in the snapshot;
    - when neither gives an id, a task on such a group and a datalink entry
      are left out, while a ship or pad to land on stays as it is;
    - the group gets its reserved name, in every string that named it;
    - a Client or Player skill becomes an AI skill;
    - every waypoint ETA and every task condition's time move by `model_time`,
      from the generated mission's times to the live mission's;
    - orbits and escorts end by conditions of their own instead of mission
      triggers, an escort then going on to its split point
      (`replace_triggers`);
    - an attack on a group or a place is ordered above the ground there, as DCS counts it
      (`_attack_above_ground`);
    - an interception attacks the groups it is sent against (`Flight.intercepts`) that
      are in the snapshot, from its start on and again before it holds.
    Raises `TargetGone` when the flight had `AttackGroup` tasks and none is
    left, or when none of those it is to intercept is there, and
    `EscortedGone` when it has an `Escort` task and the flight to protect is
    gone; nothing is taken from `ids` then.
    """
    reservation = _reservation(flight, (snapshot.boot, snapshot.session))
    if reservation is None:
        raise RuntimeError(f"{flight} has no group id reserved")
    intercepted = _intercepted(flight, snapshot)
    group = _plain(generated.table)
    escorts = _escort_params(group)
    escorted = _escorted(flight, snapshot, ids) if escorts else None

    units = _units(group)
    group_map = _live_ids(generated.groups, snapshot.group_ids)
    unit_map = _live_ids(generated.units, snapshot.unit_ids)
    _map_package(generated, snapshot, group_map, unit_map)
    own_units = [u["unitId"] for u in units]
    _drop_gone_tasks(group, group_map)
    _drop_gone_members(group, {*own_units, *unit_map})

    # The flight's own ids go in the same maps, so that one pass translates
    # each id once: a live id may equal another of the throwaway mission's.
    unit_map.update(zip(own_units, ids.take_units(snapshot, len(units))))
    group["groupId"] = reservation.group_id

    def reid(container: Any, key: Any, value: Any) -> None:
        if key == "params" and isinstance(value, dict) and "groupId" in value:
            value["groupId"] = group_map.get(value["groupId"], value["groupId"])
        elif key in _UNIT_KEYS:
            if value in unit_map:
                container[key] = unit_map[value]
            elif key == "linkUnit":
                log.debug(
                    "Launch: %s: %s, where it is to land, is not in the snapshot; "
                    "its id %s is left as it is",
                    group["name"],
                    generated.units.get(value),
                    value,
                )

    _walk(group, reid)
    _attack_above_ground(group, snapshot)
    if escorted is not None:
        for params in escorts:
            params["groupId"] = escorted[0]
    if intercepted:
        _engage(group, intercepted)

    old_name = group["name"]
    name = reservation.name
    if name != old_name:

        def rename(container: Any, key: Any, value: Any) -> None:
            if isinstance(value, str) and old_name in value:
                container[key] = value.replace(old_name, name)

        _walk(group, rename)

    for u in units:
        if u.get("skill") in _HUMAN_SKILLS:
            u["skill"] = _AI_SKILL

    for point in _values(group.get("route", {}).get("points", [])):
        if _is_number(point.get("ETA")):
            point["ETA"] += model_time

    def shift(container: Any, key: Any, value: Any) -> None:
        if (
            key in ("condition", "stopCondition")
            and isinstance(value, dict)
            and _is_number(value.get("time"))
        ):
            value["time"] += model_time

    _walk(group, shift)

    replace_triggers(
        group,
        flag=f"split-{flight.package.flag}",
        escorted=escorted[1] if escorted is not None else None,
    )

    return SpawnRequest(
        name=name,
        country=generated.country,
        category=generated.category,
        group=group,
    )


def _in_mission(flight: Flight, snapshot: LiveSnapshot) -> Optional[tuple[int, str]]:
    """The id and name of the flight's group in the running mission: those it
    has in the snapshot when it is launched, else its reserved ones."""
    name = flight.live_group_name if flight.launched else None
    if name is not None and name in snapshot.group_ids:
        return snapshot.group_ids[name], name
    reservation = _reservation(flight, (snapshot.boot, snapshot.session))
    if reservation is None:
        return None
    return reservation.group_id, reservation.name


def _intercepted(flight: Flight, snapshot: LiveSnapshot) -> list[int]:
    """The ids of the groups an interception is sent against, none for another flight;
    raises `TargetGone` when none of them is in the running mission."""
    if flight.flight_type is not FlightType.INTERCEPTION:
        return []
    ids = [
        snapshot.group_ids[name]
        for name in flight.intercepts
        if name in snapshot.group_ids
    ]
    if not ids:
        raise TargetGone
    return ids


def _engage(group: dict[str, Any], group_ids: Sequence[int]) -> None:
    """Has the group attack these groups from its start on, and once more before it
    holds (`attack_places`)."""
    combos = [p["task"]["params"] for p in _values(group["route"]["points"])]
    route = [_values(combo["tasks"]) for combo in combos]
    for index, place in list(attack_places(route)):
        tasks = route[index]
        tasks[place:place] = [task.dict() for task in attacks(group_ids)]
        for number, t in enumerate(tasks, 1):
            t["number"] = number
        combos[index]["tasks"] = _like(combos[index]["tasks"], tasks)


def _escort_params(group: dict[str, Any]) -> list[dict[str, Any]]:
    """The parameters of the group's `Escort` tasks."""
    found: list[dict[str, Any]] = []

    def collect(container: Any, key: Any, value: Any) -> None:
        if key == "params" and container.get("id") == _ESCORT:
            found.append(value)

    _walk(group, collect)
    return found


def _escorted(
    escort: Flight, snapshot: LiveSnapshot, ids: IdAllocator
) -> tuple[int, str]:
    """The id and name of the group the escort protects, its package's primary
    flight's; raises `EscortedGone` when there is none.

    With only escorts left in the package, one of them is its primary flight.
    A flight launched into an earlier mission and not in this one's snapshot
    has only its name: it gets an id no group has, and the escort goes home by
    its stop condition.
    """
    primary = escort.package.primary_flight
    if primary is None or primary.flight_type.is_escort_type:
        raise EscortedGone
    in_mission = _in_mission(primary, snapshot)
    if in_mission is not None:
        return in_mission
    if primary.launched and primary.live_group_name is not None:
        return ids.reserve_group(snapshot), primary.live_group_name
    raise EscortedGone


def _live_ids(names: Mapping[int, str], live: Mapping[str, int]) -> dict[int, int]:
    """The running mission's id by the throwaway mission's, for each name the
    running mission has."""
    return {i: live[name] for i, name in names.items() if name in live}


def _map_package(
    generated: Generated,
    snapshot: LiveSnapshot,
    group_map: dict[int, int],
    unit_map: dict[int, int],
) -> None:
    """Puts the ids of the package's flights in the maps, which go by the
    throwaway mission's names: in the running mission a flight has a name of
    its own, and the generated one may be another flight's."""
    unit_ids = {name: i for i, name in generated.units.items()}
    for flight, group in generated.package.items():
        group_map.pop(group.group_id, None)
        in_mission = _in_mission(flight, snapshot)
        if in_mission is not None:
            group_map[group.group_id] = in_mission[0]
        live_name = flight.live_group_name if flight.launched else None
        for name in group.unit_names:
            unit_map.pop(unit_ids[name], None)
            if live_name is not None:
                live_unit = snapshot.unit_ids.get(name.replace(group.name, live_name))
                if live_unit is not None:
                    unit_map[unit_ids[name]] = live_unit


def _attack_above_ground(group: dict[str, Any], snapshot: LiveSnapshot) -> None:
    """Makes the altitude of each `AttackGroup` and `Bombing` task, planned above sea
    level, one above the ground at its target.

    DCS adds the target's ground to it (measured on lake), so a flight meant to be
    below the clouds would climb into them, where its AI may drop the attack. The
    ground is that of the group, or of what stands nearest to the bombed place, in the
    snapshot. The lowest is `_LOWEST_ATTACK`, though the clouds may be lower there. A
    waypoint above the ground has its tasks so already.
    """
    standing = [u for u in snapshot.units if u.category in ("ground", "static")]
    of_group: dict[int, float] = {}
    for unit in standing:
        if unit.group in snapshot.group_ids:
            group_id = snapshot.group_ids[unit.group]
            of_group[group_id] = max(unit.alt, of_group.get(group_id, unit.alt))

    def ground_at(x: float, y: float) -> float:
        near = [(math.hypot(u.x - x, u.y - y), u.alt) for u in standing]
        distance, alt = min(near, default=(math.inf, 0.0))
        return alt if distance <= _SAME_GROUND else 0

    for point in _values(group.get("route", {}).get("points")):
        if point.get("alt_type") != "BARO":
            continue
        for t in _values(point.get("task", {}).get("params", {}).get("tasks")):
            params = t["params"]
            if t["id"] not in ("AttackGroup", "Bombing"):
                continue
            if not params.get("altitudeEnabled"):
                continue
            if t["id"] == "Bombing":
                ground = ground_at(params["x"], params["y"])
            else:
                ground = of_group.get(params["groupId"], 0)
            altitude = params["altitude"]
            params["altitude"] = max(altitude - ground, min(altitude, _LOWEST_ATTACK))


def _drop_gone_tasks(group: dict[str, Any], there: Collection[int]) -> None:
    """Leaves out the waypoint tasks on a group whose id is not in `there`,
    but for an `Escort`; raises `TargetGone` when that takes the last attack."""
    attacks = attacks_left = 0
    for point in _values(group.get("route", {}).get("points")):
        combo = point.get("task", {}).get("params", {})
        tasks = _values(combo.get("tasks"))
        kept = []
        for t in tasks:
            inner = t["params"]["task"] if t["id"] == "ControlledTask" else t
            target = inner["params"].get("groupId")
            keep = target is None or inner["id"] == _ESCORT or target in there
            if keep:
                kept.append(t)
            if inner["id"] == "AttackGroup":
                attacks += 1
                attacks_left += keep
        if len(kept) < len(tasks):
            for number, t in enumerate(kept, 1):
                t["number"] = number
            combo["tasks"] = _like(combo["tasks"], kept)
    if attacks and not attacks_left:
        raise TargetGone


def _drop_gone_members(group: dict[str, Any], there: Collection[int]) -> None:
    """Leaves out the datalink entries of units whose id is not in `there`."""

    def drop(container: Any, key: Any, value: Any) -> None:
        if not isinstance(value, (dict, list)):
            return
        entries = _values(value)
        kept = [
            e
            for e in entries
            if not isinstance(e, dict)
            or "missionUnitId" not in e
            or e["missionUnitId"] in there
        ]
        if len(kept) < len(entries):
            container[key] = _like(value, kept)

    _walk(group, drop)


def unit_names(request: SpawnRequest) -> list[str]:
    """The names of the request's units, in the group table's unit order."""
    return [u["name"] for u in _units(request.group)]


def without_units(request: SpawnRequest, gone: Collection[int]) -> SpawnRequest:
    """The request without the units at these places of its group."""
    units = request.group["units"]
    left = [u for n, u in enumerate(_units(request.group)) if n not in gone]
    return replace(request, group={**request.group, "units": _like(units, left)})


def _numberless(name: str) -> str:
    """Retribution's group name without its `<n>`; another name as it is."""
    return _NAME.sub(r"\g<head>\g<tail>", name)


def _free_name(name: str, taken: Collection[str]) -> str:
    """`name`, or its next number that begins no name in `taken` (its units'
    names begin with the group's)."""
    m = _NAME.match(name)
    first = int(m.group("n")) if m else 1
    for n in range(first, first + 10000):
        if m:
            candidate = f"{m.group('head')}{n}{m.group('tail')}"
        else:
            candidate = name if n == 1 else f"{name} #{n}"
        if not any(x.startswith(candidate) for x in taken):
            return candidate
    raise RuntimeError(f"no free name for {name}")


def _plain(v: Any) -> Any:
    """A copy of a pydcs table with JSON values only.

    pydcs leaves a few Python objects in `Group.dict()` that its Lua writer
    turns into text (an `EngageTargets` task's target types); they become the
    same text here.
    """
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, Enum):
        return _plain(v.value)
    if isinstance(v, TargetType):
        return v.id
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    raise TypeError(f"a {type(v).__name__} in a group table: {v!r}")


def _walk(v: Any, fn: Callable[[Any, Any, Any], None]) -> None:
    """Calls fn(container, key, value) for every field at any depth."""
    items: Iterable[tuple[Any, Any]] = (
        v.items() if isinstance(v, dict) else enumerate(v)
    )
    for k, x in list(items):
        if isinstance(x, (dict, list)):
            _walk(x, fn)
        fn(v, k, x)


def _values(v: Any) -> list[Any]:
    """The values of a pydcs list, which is a dict keyed 1..n or a list."""
    if isinstance(v, dict):
        return list(v.values())
    return list(v) if isinstance(v, list) else []


def _like(v: Any, values: list[Any]) -> Any:
    """`values` as the pydcs list `v` is: a dict keyed 1..n or a list."""
    return dict(enumerate(values, 1)) if isinstance(v, dict) else values


def _units(group: dict[str, Any]) -> list[dict[str, Any]]:
    return [u for u in _values(group.get("units")) if isinstance(u, dict)]


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)
