"""Live losses: the companion's event log applied to a dynamic campaign.

A turn learns what died from the mission's debrief: name lists that
`Debriefing` looks up in the turn's `UnitMap`, applied by
`MissionResultsProcessor`. A dynamic campaign plays one mission for as long as
it runs, so it applies the event log's entries as they come, in batches: each
batch becomes the same name lists, debriefed against the saved name map
(`game.live.name_map`) and applied by the turn's loss steps
(`MissionResultsProcessor.commit_live`), once per batch.

A unit is lost once: the names counted dead are kept in `game.live.dead`, in
this batch and every later one, across saves, with their killers where a `kill`
names one (`game.live.killers`). Names the map does not know
(the marker, CTLD crates, a script's units) change nothing but the wrecks: as
a turn's script records every dead unit, each death with a position and a
type that is not a crash model leaves one, once per name. An airfield's death
(its runway destroyed) damages no runway, which is a turn's; it is kept in
`game.live.cratered` for this mission, so no plane starts there for
`RUNWAY_REPAIR` after its newest death: DCS repairs the runway by then, and tells
nobody.

A `repaired` entry says that a building or a site's launcher stands again. Its unit
lives again (`TheaterUnit.revive`), and its name is not counted dead any more, so it
can be lost once more. Within a batch the order of the entries holds: a death repaired
later in it is no loss of the batch, a death after the repair is. A building on the
rubble of a map building is a static of its own (`REBUILT`) and counts as the
target's building, which a later mission has again in its place, so it leaves no
wreck. While it stands (`game.live.rebuilt`), the deaths of map objects in its zone do
not count, only its own. A vehicle that was dead when the running mission was written
is not in the name map; its repair adds it. Repairs of what Retribution does not have,
or what a capture deleted from it, change nothing.

The dead leave their battle groups, and a group that got too small joins another
(`game.warcommander.army`). Losses move no front line: it stands between the armies,
where the staff finds them (`game.warcommander.staff`). After a capture the groups of
both sides get other bases and fronts, once all deaths of the batch are counted.

The units a capture deleted are noted for removal from the mission
(`game.companionlink.captures`). A launched flight whose every
unit is dead or landed is finished, and a flight not launched whose base was
captured is stranded (its package notes it, `Package.stranded_at`, when no main
flight is left); both are returned for the caller to remove (the GUI
through its models, `finish_flight` headless), then `settle` frees the
squadrons' aircraft and pilots and redraws the threat zones. A flight still
flying holds its dead aircraft no more (`Flight.aircraft_in_use`). A finished
flight's landed aircraft keep no pilot in the map: the pilots went home with
the flight, so one destroyed on the ramp later costs the aircraft only, as a
parked aircraft does. They are not free for a while (`begin_turnaround`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Optional, Sequence, TYPE_CHECKING, Union, cast

from dcs.unit import Unit

from game.ato.flight import Flight
from game.companionlink.captures import is_deleted, units_at
from game.companionlink.eventlog import LogEntry, LogPos, LogRef
from game.companionlink.liverecord import LiveRecord
from game.companionlink.livestate import LiveStateContext
from game.companionlink.liveunitmap import LiveUnitMap
from game.companionlink.taxiin import landed
from game.debriefing import Debriefing
from game.sim.gameupdateevents import GameUpdateEvents
from game.sim.missionresultsprocessor import MissionResultsProcessor
from game.squadrons import Squadron
from game.theater import Airfield, Carrier, ControlPoint, Lha, OffMapSpawn, TheaterUnit
from game.unitmap import FlyingUnit, TheaterUnitMapping
from game.warcommander.industry import turnaround
from game.warcommander.repairs import log_repaired, note_repaired

if TYPE_CHECKING:
    from game import Game
    from game.warcommander.army import BattleGroup

#: Kinds whose `unit` is lost; a `kill`'s victim is its `other`.
DEATHS = frozenset({"dead", "unit_lost", "crash", "pilot_dead", "ejection"})

#: A dead object whose type holds one of these is debris, not a wreck (as
#: Retribution's mission script filters its `destroyed_objects_positions`).
CRASH_MODELS = ("_CRASH", "GENERIC_CRASH_MODEL")

#: How a building that stands on the rubble of a map building is named: this and
#: the name of the target's zone.
REBUILT = "Rebuilt "

#: Mission time from a runway's destruction until DCS has repaired it (measured on
#: lake on 2026-12-25; no event tells of it, nor does the airfield's life).
RUNWAY_REPAIR = timedelta(minutes=60)

#: Control points Retribution cannot capture.
UNCAPTURABLE = (Carrier, Lha, OffMapSpawn)


@dataclass
class LiveBatch:
    """What one batch of entries did to the game."""

    entries: int
    #: Names counted dead in this batch (a scenery target by its zone's name).
    dead: list[str]
    captured: list[ControlPoint]
    #: Launched flights whose every unit is dead or landed; not removed yet.
    finished: list[Flight]
    #: Flights not launched whose departure was captured; not removed yet.
    stranded: list[Flight]
    #: Squadrons that lost an aircraft or have a finished or stranded flight;
    #: after a capture all of them, since a retreat costs aircraft too.
    squadrons: set[Squadron]
    #: A unit of an air-defence ground object died or was repaired, or a base was
    #: captured.
    threat_changed: bool
    events: GameUpdateEvents
    #: When each finished flight ended, by the mission's clock; without those
    #: whose time is not known.
    finished_at: dict[Flight, datetime] = field(default_factory=dict)
    #: Names repaired in this batch and alive at its end, as `dead` has them.
    revived: list[str] = field(default_factory=list)


def apply_entries(game: Game, entries: Sequence[LogEntry]) -> LiveBatch:
    """Applies the accepted mission's entries, oldest first, as a turn's
    results are applied; one `Debriefing` for the batch."""
    record = game.live
    name_map = record.name_map
    dead: list[str] = []
    wrecks: list[dict[str, Union[float, str]]] = []
    captures: list[str] = []
    # Aircraft dead or landed in this batch, and the model time of it.
    touched: dict[str, Optional[float]] = {}
    unknown_dead: set[str] = set()  # names the map does not know, dead here
    revived: list[str] = []
    aa_repaired = False
    events = GameUpdateEvents()
    for e in sorted(entries, key=lambda e: e.seq):
        if e.kind == "land":
            if e.unit is not None:
                landed(game, e.unit.name, _mission_time(game, [e.model_time]), e.pos)
            if e.unit is not None and e.unit.name in name_map.aircraft:
                record.landed.add(e.unit.name)
                touched[e.unit.name] = e.model_time
        elif e.kind == "takeoff":
            if e.unit is not None:
                record.landed.discard(e.unit.name)
        elif e.kind == "base_captured":
            capture = _capture(game, e)
            if capture is not None:
                captures.append(capture)
        elif e.kind == "repaired":
            repaired = _repaired(game, e)
            if repaired is None:
                continue
            back, unit = repaired
            note_repaired(game, unit)
            if back in name_map.scenery_objects:
                record.rebuilt.add(back)
            if back not in record.dead and unit.alive:
                continue
            record.dead.discard(back)
            record.killers.pop(back, None)
            if back in dead:
                # Not applied yet, so there is nothing to take back.
                dead.remove(back)
            if not unit.alive:
                unit.revive(events)
                aa_repaired |= unit.ground_object.has_aa
            log_repaired(unit)
            revived.append(back)
        else:
            lost = _lost(e, record)
            if lost is None:
                continue
            if lost.name in name_map.airfields:
                # Its runway is destroyed: no plane starts there until DCS has
                # repaired it. The game's runway damage is still a turn's.
                hit_at = _mission_time(game, [e.model_time])
                record.cratered[lost.name] = (
                    datetime.max if hit_at is None else hit_at + RUNWAY_REPAIR
                )
            name = _known_name(name_map, lost, e.pos)
            if name in record.rebuilt:
                if lost.category == "scenery":
                    continue  # another object of the map; the new building stands
                record.rebuilt.discard(name)
            if name is None:
                # Not the campaign's, but its wreck is recorded as a turn's
                # script records every dead unit; once per name in the batch.
                if lost.name in unknown_dead:
                    continue
                unknown_dead.add(lost.name)
            elif name in record.dead:
                # Its kill may come after its death.
                _note_killer(record, e, name)
                continue
            else:
                record.dead.add(name)
                dead.append(name)
                if name in revived:
                    revived.remove(name)
                _note_killer(record, e, name)
                if name in name_map.aircraft:
                    touched[name] = e.model_time
            if name is not None and name != lost.name and lost.category == "static":
                continue  # a building on rubble (`REBUILT`)
            if e.pos is not None and lost.type and not _crash_model(lost.type):
                wrecks.append(
                    {
                        "x": e.pos.x,
                        "y": e.pos.alt,
                        "z": e.pos.y,
                        "type": lost.type,
                        "orientation": 0.0,
                    }
                )

    debriefing = Debriefing(
        {
            "mission_ended": False,
            "dead_events": dead,
            "destroyed_objects_positions": wrecks,
            "base_capture_events": captures,
        },
        game,
        name_map,
    )
    captured = [c.control_point for c in debriefing.base_captures]
    # Before the losses: a squadron retreating from a captured base takes its
    # flights' departure with it, and a dead unit no longer counts as air
    # defence.
    stranded = [
        f
        for coalition in (game.blue, game.red)
        for package in coalition.ato.packages
        for f in package.flights
        if not f.launched and any(f.departure is cp for cp in captured)
    ]
    for flight in stranded:
        package = flight.package
        if all(
            f in stranded
            for f in package.flights
            if f.flight_type is package.primary_task
        ):
            package.stranded_at = flight.departure.name
    threat_changed = (
        bool(captured)
        or aa_repaired
        or any(
            loss.theater_unit.ground_object.has_aa
            for loss in debriefing.ground_object_losses
        )
    )
    squadrons = {loss.flight.squadron for loss in debriefing.air_losses.losses}

    at_captured = units_at(name_map, captured) if captured else {}
    # Before the losses: what of a base's armor is its reserve is counted without the
    # battle groups, so both have to go down together.
    game.war.army.forget(dead)
    MissionResultsProcessor(game).commit_live(debriefing, events)
    if captured:
        moved = game.war.army.settle_in(game, captured)
        game.refresh_motorpools(*moved, events=events)
    game.war.army.join_small()
    record.deleted_units.update(n for n, u in at_captured.items() if is_deleted(u))
    if captured:
        for coalition in (game.blue, game.red):
            squadrons.update(coalition.air_wing.iter_squadrons())
    _lose_in_turnaround(record, dead)

    finished = _finished(record, touched)
    finished_at: dict[Flight, datetime] = {}
    for flight in finished:
        for name in name_map.flight_units(flight):
            if name in record.landed:
                name_map.aircraft[name] = FlyingUnit(flight, None)
        times = [touched[n] for n in name_map.flight_units(flight) if n in touched]
        ended = _mission_time(game, times)
        if ended is not None:
            finished_at[flight] = ended
    squadrons.update(f.squadron for f in finished + stranded)
    return LiveBatch(
        entries=len(entries),
        dead=dead,
        captured=captured,
        finished=finished,
        stranded=stranded,
        squadrons=squadrons,
        threat_changed=threat_changed,
        events=events,
        finished_at=finished_at,
        revived=revived,
    )


def begin_turnaround(game: Game, flight: Flight, ended: datetime) -> None:
    """The aircraft with which the flight, finished at `ended`, came home are not
    free before the side's `turnaround` has passed, as it is now: fuel targets lost
    later change nothing. For a flight that leaves the ATO now: until then it holds
    them itself. The caller settles its squadron."""
    record = game.live
    home = [
        n
        for n in record.name_map.flight_units(flight)
        if n in record.landed and n not in record.dead
    ]
    if home:
        flight.turned_around_at = ended + turnaround(game, flight.squadron.player)
        flight.squadron.begin_turnaround(len(home), flight.turned_around_at)


def finish_flight(flight: Flight) -> None:
    """Removes a finished or stranded flight from its package, and the package
    from its ATO when it is left empty."""
    package = flight.package
    package.remove_flight(flight)
    ato = flight.squadron.coalition.ato
    if not package.flights and package in ato.packages:
        ato.remove_package(package)


def write_off(
    game: Game, groups: Sequence[BattleGroup], mission: tuple[str, int]
) -> LiveBatch:
    """The battle groups are lost, though nobody shot them: all their vehicles count as
    dead in the mission (boot, session), and are removed from it as those that a capture
    deleted (`game.companionlink.captures`)."""
    boot, session = mission
    entries = [
        LogEntry(
            seq=0,
            kind="dead",
            boot=boot,
            session=session,
            unit=LogRef(
                name=unit.name,
                type=unit.unit_type.dcs_unit_type.id,
                category="ground",
                group=unit.dcs_group,
            ),
        )
        for group in groups
        for unit in group.units
    ]
    batch = apply_entries(game, entries)
    game.live.deleted_units.update(batch.dead)
    return batch


def settle(game: Game, batch: LiveBatch, not_saved: Sequence[Flight] = ()) -> None:
    """After a batch's flights are removed: the squadrons' free aircraft and
    pilots are what neither their coalition's ATO holds nor `not_saved`, the
    flights of a package that is not in an ATO yet, and the threat zones are drawn
    again when they changed."""
    for squadron in batch.squadrons:
        ato = squadron.coalition.ato
        in_ato = [f for package in ato.packages for f in package.flights]
        squadron.return_all_but_held_by([*in_ato, *not_saved])
    if batch.threat_changed:
        game.compute_threat_zones(batch.events)


def _lost(e: LogEntry, record: LiveRecord) -> Optional[LogRef]:
    """The unit an entry says is lost, if any.

    A unit that vanished is lost unless it was last seen landing (it parked
    and DCS removed it) or a player flew it; a despawned group never is.
    """
    if e.kind in DEATHS:
        return e.unit
    if e.kind == "kill":
        return e.other
    if e.kind == "vanished":
        unit = e.unit
        if unit is None or unit.player or unit.name in record.landed:
            return None
        return unit
    return None


def _note_killer(record: LiveRecord, e: LogEntry, name: str) -> None:
    """Keeps who killed the dead unit, when the entry is its first kill."""
    if e.kind == "kill" and e.unit is not None and e.unit.name:
        record.killers.setdefault(name, e.unit.name)


def _repaired(game: Game, e: LogEntry) -> Optional[tuple[str, TheaterUnit]]:
    """The unit a `repaired` entry brought back, and the name the map knows it by;
    None when Retribution does not have it (any more)."""
    if e.unit is None:
        return None
    name_map = game.live.name_map
    name = _known_name(name_map, e.unit, e.pos)
    unit: Optional[TheaterUnit] = None
    if name is None:
        name = e.unit.name
        unit = _not_in_mission(game, name)
        if unit is not None:
            name_map.theater_objects[name] = TheaterUnitMapping(unit, cast(Unit, None))
    elif name in name_map.theater_objects:
        unit = name_map.theater_objects[name].theater_unit
    elif name in name_map.scenery_objects:
        unit = name_map.scenery_objects[name].ground_unit
    if unit is None or is_deleted(unit):
        return None
    return name, unit


def _not_in_mission(game: Game, name: str) -> Optional[TheaterUnit]:
    """The dead vehicle of this name: a mission is written without the dead ones, so
    its name map does not have it."""
    for tgo in game.theater.ground_objects:
        for unit in tgo.units:
            if unit.is_vehicle and not unit.alive and unit.unit_name == name:
                return unit
    return None


def _known_name(
    name_map: LiveUnitMap, ref: LogRef, pos: Optional[LogPos]
) -> Optional[str]:
    """The name the map knows a lost unit by: a scenery object by the zone
    that holds its position, a building on its rubble by the zone it is named
    after, anything else by its own name. Airfields are left out: runway damage is
    a turn's."""
    if ref.category == "scenery":
        return name_map.scenery_at(pos.x, pos.y) if pos is not None else None
    name = ref.name
    if ref.category == "static" and name.startswith(REBUILT):
        zone = name.removeprefix(REBUILT)
        if zone in name_map.scenery_objects:
            return zone
    if (
        name in name_map.aircraft
        or name in name_map.front_line_units
        or name in name_map.motorpool_units
        or name in name_map.theater_objects
        or name in name_map.convoys
        or name in name_map.cargo_ships
        or name in name_map.airlifts
    ):
        return name
    return None


def _crash_model(unit_type: str) -> bool:
    return any(m in unit_type for m in CRASH_MODELS)


def _capture(game: Game, e: LogEntry) -> Optional[str]:
    """A capture as the mission's trigger writes it, `"<cp.id>||<side>||<cp
    full name>"`; None for a place Retribution does not know or cannot
    capture, or a side that is not red or blue. A base the side already
    holds is left to `Debriefing`, which keeps the last capture of each."""
    if e.side not in (1, 2):
        return None
    cp = _control_point(game, e.place)
    if cp is None or isinstance(cp, UNCAPTURABLE):
        return None
    return f"{cp.id}||{e.side}||{cp.full_name}"


def _control_point(game: Game, place: str) -> Optional[ControlPoint]:
    """The control point DCS calls `place`: by name, or an airfield by its
    DCS airport's name."""
    if not place:
        return None
    for cp in game.theater.controlpoints:
        if cp.name == place or (isinstance(cp, Airfield) and cp.airport.name == place):
            return cp
    return None


def _lose_in_turnaround(record: LiveRecord, dead: Sequence[str]) -> None:
    """An aircraft of a finished flight destroyed on the ramp is not owned any
    more, so it is not in turnaround either."""
    for name in dead:
        unit = record.name_map.aircraft.get(name)
        if unit is None or name not in record.landed:
            continue
        until = unit.flight.turned_around_at
        if until is not None:
            unit.flight.squadron.lose_in_turnaround(until)


def _mission_time(
    game: Game, model_times: Sequence[Optional[float]]
) -> Optional[datetime]:
    """The latest of these model times of the name map's mission by its clock: read
    from the tick, which belongs to it, since a catch-up applies entries long
    past. Never later than now, which it is when a time is missing."""
    now = LiveStateContext.clock().now()
    tick = game.live.tick
    known = [t for t in model_times if t is not None]
    if tick is None or not known:
        return now
    at = tick.abs_time + timedelta(seconds=max(known) - tick.model_time)
    return at if now is None else min(at, now)


def _finished(record: LiveRecord, touched: Iterable[str]) -> list[Flight]:
    """Launched flights still in their package with a unit dead or landed in
    this batch, whose every unit is now dead or landed."""
    finished: list[Flight] = []
    for name in touched:
        flight = record.name_map.aircraft[name].flight
        if (
            not flight.launched
            or any(f is flight for f in finished)
            or not any(f is flight for f in flight.package.flights)
        ):
            continue
        units = record.name_map.flight_units(flight)
        if units and all(u in record.dead or u in record.landed for u in units):
            finished.append(flight)
    return finished
