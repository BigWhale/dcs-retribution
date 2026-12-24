"""What a side's general is asked with: the report, the system text and the form of
the answer.

The report is plain text: the parts of the war the side knows, each under its heading,
one short line for each thing, in mission time. A part with nothing in it is left out.
Of the enemy's aircraft it names those the side's sensors see (`RaidTracker`), and
nothing else: not its squadrons, how many are ready, nor what its flights are to do.

Most targets have code words for names, so the part on the enemy says what each is and
which base it belongs to. Menu and events use the names alone.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING, Union

from game.ato.flighttype import FlightType
from game.ato.packageschedule import package_start_time
from game.companionlink.flightstatus import runway_destroyed
from game.theater import (
    Airfield,
    ControlPoint,
    NavalControlPoint,
    OffMapSpawn,
    Player,
)
from game.theater.theatergroundobject import (
    IadsGroundObject,
    NavalGroundObject,
    TheaterGroundObject,
)
from game.transfers import MultiGroupTransport
from game.utils import meters
from game.warcommander.contacts import (
    Contact,
    Raid,
    RaidTracker,
    met_by,
    nearest_base,
    place_of,
    types_of,
)
from game.warcommander.limit import aircraft_committed, has_begun, limit_of
from game.warcommander.menu import package_label, target_names
from game.warcommander.needs import (
    CAP_SIZE,
    STATIONS,
    Need,
    NeedKind,
    covers,
    describe_package,
    find_needs,
    reaches,
    station_of,
)
from game.warcommander.planner import Size, side_name
from game.warcommander.watch import living_names

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.companionlink.snapshot import LiveSnapshot
    from game.squadrons import Squadron
    from game.warcommander.menu import Menu

#: The most orders of one answer.
MAX_ORDERS = 8
#: The most characters of the answer's texts.
MAX_ASSESSMENT = 200
MAX_PLAN = 300

_SYSTEM_TEXT = Path("resources/commander/orders.md")

_AirDefence = Union[IadsGroundObject, NavalGroundObject]

#: The primary tasks of the squadrons that count as SEAD.
_SEAD_TASKS = frozenset(
    {
        FlightType.SEAD,
        FlightType.SEAD_ESCORT,
        FlightType.SEAD_SWEEP,
        FlightType.DEAD,
    }
)

#: The kinds whose packages stay for a time.
_STAYING = STATIONS | {NeedKind.CAS, NeedKind.INTERCEPT}


def system_text() -> str:
    """What a general is told once and for all, the same for both sides."""
    return _SYSTEM_TEXT.read_text(encoding="utf-8")


def answer_schema(menu: Menu) -> dict[str, Any]:
    """The JSON schema of the answer to a report with this menu. The model may break
    it all the same: Gemini, for one, ignores `maxLength`, so the descriptions name
    the limits too."""
    order = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "enum": [line.id for line in menu.lines]},
            "size": {"type": "string", "enum": [size.value for size in Size]},
        },
        "required": ["id", "size"],
        "propertyOrdering": ["id", "size"],
    }
    # The assessment comes first, so that the model thinks before it orders.
    parts = ["assessment", "plan", "orders"]
    return {
        "type": "object",
        "properties": {
            "assessment": {
                "type": "string",
                "description": f"At most {MAX_ASSESSMENT} characters.",
                "maxLength": MAX_ASSESSMENT,
            },
            "plan": {
                "type": "string",
                "description": f"At most {MAX_PLAN} characters.",
                "maxLength": MAX_PLAN,
            },
            "orders": {"type": "array", "maxItems": MAX_ORDERS, "items": order},
        },
        "required": parts,
        "propertyOrdering": parts,
    }


def write_report(
    game: Game,
    player: Player,
    now: datetime,
    menu: Menu,
    snapshot: LiveSnapshot,
    launching: Collection[Flight],
    tracker: Optional[RaidTracker] = None,
) -> str:
    """The side's report at `now`, with what is not reported yet (`GeneralState`),
    which it leaves as it is. `launching` holds the flights on their way into the
    mission, `tracker` what the side sees of the enemy's aircraft. Changes nothing in
    the game but the numbers of packages named for the first time (`package_label`)."""
    return _Report(
        game, player, now, menu, snapshot, launching, tracker or RaidTracker()
    ).write()


class _Report:
    def __init__(
        self,
        game: Game,
        player: Player,
        now: datetime,
        menu: Menu,
        snapshot: LiveSnapshot,
        launching: Collection[Flight],
        tracker: RaidTracker,
    ) -> None:
        self.game = game
        self.player = player
        self.now = now
        self.menu = menu
        self.launching = launching
        self.tracker = tracker
        self.coalition = game.coalition_for(player)
        self.general = game.war.side(player).general
        self.in_air = {u.name for u in snapshot.units if u.in_air}
        self.needs = find_needs(game, player, now)
        self.bases = [
            cp for cp in game.theater.controlpoints if not isinstance(cp, OffMapSpawn)
        ]
        #: The enemy's air defences, each with its need and the bases in its range.
        self.sites: list[tuple[_AirDefence, Need, list[ControlPoint]]] = [
            (
                need.target,
                need,
                [
                    cp
                    for cp in self.bases
                    if reaches(game, player, need.target, cp.position)
                ],
            )
            for need in self.needs
            if isinstance(need.target, (IadsGroundObject, NavalGroundObject))
        ]

    def write(self) -> str:
        since = self.general.asked_at
        lines = [
            f"SIDE {side_name(self.player).upper()} | TIME {self.now:%H:%M} | "
            f"aircraft up or waiting {aircraft_committed(self.game, self.player)} "
            f"of {limit_of(self.game, self.player)}",
            *_part(
                f"SINCE {since:%H:%M}" if since else "SINCE THE START",
                [f"{event.at:%H:%M} {event.text}" for event in self.general.events],
            ),
            *self._command(),
            *_part("RAIDS", self._raids()),
            *_part("BASES", [*map(self._base, self.bases), *self._no_front()]),
            *_part("READY AIRCRAFT (back within 30 min)", self._ready()),
            *_part(
                "OUR FLIGHTS",
                [self._package(p) for p in self.coalition.ato.packages if p.flights],
            ),
            *_part("ENEMY AIR DEFENCES AND TARGETS", self._targets()),
            *_part(self._menu_heading(), self._menu()),
        ]
        return "\n".join(lines)

    def _command(self) -> list[str]:
        """What the general said last and what became of it."""
        lines = []
        if self.general.stood_in is not None:
            start, end = self.general.stood_in
            lines.append(f"Your staff commanded from {start:%H:%M} to {end:%H:%M}")
        if self.general.plan:
            # In one line, whatever the model wrote.
            lines.append(f"YOUR PLAN: {' '.join(self.general.plan.split())}")
        if self.general.results:
            lines.append(f"YOUR LAST ORDERS: {' | '.join(self.general.results)}")
        return lines

    def _raids(self) -> list[str]:
        """The raids, and in one line the other enemy aircraft the side knows."""
        lines = [self._raid(raid) for raid in self.tracker.raids]
        others = []
        for contacts in self.tracker.others:
            text = types_of(self.game, self.player, contacts)
            place = place_of([contact.unit for contact in contacts])
            ours = [cp for cp in self.bases if cp.captured is self.player]
            if base := nearest_base(ours, place):
                x, y = place
                distance = meters(math.hypot(base.position.x - x, base.position.y - y))
                text += f" {distance.nautical_miles:.0f} NM from {base.name}"
            others.append(text)
        if others:
            lines.append(f"no raids: {' | '.join(others)}")
        return lines

    def _raid(self, raid: Raid) -> str:
        parts = [
            f"{raid.label} {types_of(self.game, self.player, raid.units)}",
            raid.course(self.now),
        ]
        if lost := _lost(raid.units, self.tracker.looked_at):
            parts.append(lost)
        labels = [
            package_label(self.game, self.player, flight.package)
            for flight in met_by(self.game, self.player, raid)
        ]
        parts.append(f"met by {', '.join(dict.fromkeys(labels)) or 'nothing'}")
        return " | ".join(parts)

    def _base(self, cp: ControlPoint) -> str:
        if cp.captured is self.player:
            owner = "ours"
        else:
            owner = "neutral" if cp.captured.is_neutral else "ENEMY"
        parts = [f"{cp.name} {owner}"]
        if isinstance(cp, NavalControlPoint):
            parts.append("ship" if cp.runway_is_operational() else "ship, sunk")
        else:
            if not isinstance(cp, Airfield):
                parts.append("no runway")
            elif cp.runway_is_operational() and not runway_destroyed(self.game, cp):
                parts.append("runway ok")
            else:
                parts.append("runway closed")
            parts.append(f"{cp.base.total_armor} units")
        if cp.captured is self.player:
            parts += [
                f"front with {enemy.name}, {cp.deployable_front_line_units} of our "
                f"units against {enemy.deployable_front_line_units}"
                for enemy in cp.front_lines
            ]
        if under := [site.name for site, _, bases in self.sites if cp in bases]:
            parts.append(f"under {', '.join(under)}")
        return " | ".join(parts)

    def _no_front(self) -> list[str]:
        """Said in so many words: that no base has a front is easily overlooked."""
        if any(cp.front_lines for cp in self.bases if cp.captured is self.player):
            return []
        return ["We have no front with the enemy: no CAS, and our army cannot advance"]

    def _ready(self) -> list[str]:
        """The aircraft that can fly now, and those that landed, by base."""
        roles = ("fighter", "strike", "SEAD")
        counts: dict[str, dict[str, list[int]]] = {}
        for squadron in self.coalition.air_wing.iter_squadrons():
            role = _role(squadron)
            ready = squadron.untasked_crewed_aircraft
            back = squadron.aircraft_in_turnaround
            if role is None or not ready + back:
                continue
            at_base = counts.setdefault(squadron.location.name, {})
            count = at_base.setdefault(role, [0, 0])
            count[0] += ready
            count[1] += back
        return [
            f"{base}: "
            + ", ".join(
                f"{role} {of_role[role][0]} (+{of_role[role][1]})"
                for role in roles
                if role in of_role
            )
            for base, of_role in counts.items()
        ]

    def _package(self, package: Package) -> str:
        kind = self._kind(package)
        what = f"{kind.name if kind else package.package_description} "
        what += package.target.name
        if package.need is not None:
            what = describe_package(package, package.need)
        aircraft: Counter[str] = Counter()
        for flight in package.flights:
            aircraft[flight.unit_type.display_name] += self._aircraft(flight)
        parts = [
            f"{package_label(self.game, self.player, package)} {what}",
            *(f"{count} {name}" for name, count in aircraft.items() if count),
            *self._progress(package, kind),
        ]
        if package.need is None:
            parts.append("planned by the player")
        return ", ".join(parts)

    def _kind(self, package: Package) -> Optional[NeedKind]:
        """The kind of need the package is for; None for one planned by hand that is
        for none."""
        if package.need is not None:
            return package.need.kind
        for need in self.needs:
            if covers(package, need):
                return need.key.kind
        # A CAP over a base that is not in danger covers no need.
        return NeedKind.CAP if package.primary_task is FlightType.BARCAP else None

    def _aircraft(self, flight: Flight) -> int:
        if flight.launched and self.game.live.name_map.flight_units(flight):
            return len(living_names(self.game, flight))
        return flight.count

    def _progress(self, package: Package, kind: Optional[NeedKind]) -> list[str]:
        """Whether the package waits or flies, and when it is where it is to be."""
        if package.attackers_gone:
            return ["its attackers are gone, the rest goes home"]
        if package.attack_over:
            return ["attack over, on its way home"]
        begun = has_begun(package, self.launching)
        station = None
        if kind is not None and kind in _STAYING:
            station = station_of(kind, package)
            if begun and (station is None or station[0] <= self.now):
                return ["on its way home"]

        parts = []
        if begun:
            flying = any(
                name in self.in_air
                for flight in package.flights
                for name in living_names(self.game, flight)
            )
            parts.append("in the air" if flying else "launched, still on the ground")
        elif package.standby_since is not None:
            return ["on standby: no room under the limit"]
        else:
            start = package_start_time(package)
            parts.append(f"waiting, leaves {start:%H:%M}" if start else "waiting")

        if station is None:
            parts.append(f"at its target {package.time_over_target:%H:%M}")
        elif station[0] != datetime.max:  # not known once its route was edited
            end, duration = station
            if begun and end - duration <= self.now:
                parts.append(f"on station until {end:%H:%M}")
            else:
                parts.append(f"on station {end - duration:%H:%M} to {end:%H:%M}")
        return parts

    def _targets(self) -> list[str]:
        """The air defences that can shoot, each with all it covers; then the other
        targets by the base they belong to, and those under way."""
        names = {need.key: need.target.name for need in self.needs}
        lines = []
        #: The names by base and what they are.
        others: dict[str, dict[str, list[str]]] = {}

        def add(target: TheaterGroundObject, what: str) -> None:
            at_base = others.setdefault(target.control_point.name, {})
            at_base.setdefault(what, []).append(target.name)

        for site, need, bases in self.sites:
            reach = site.max_threat_range()
            if not reach:
                add(site, "Ship" if isinstance(site, NavalGroundObject) else str(site))
                continue
            covered = [
                f"{cp.name} (ours)" if cp.captured is self.player else cp.name
                for cp in bases
            ]
            # Its bases are named already.
            opens = [key for key in need.opens if key.kind is not NeedKind.RUNWAY]
            if opens:
                covered.append(target_names(opens, names))
            line = f"{site.name} at {site.control_point.name}, {_weapon(site)}, "
            line += f"reaches {reach.nautical_miles:.0f} NM"
            if covered:
                line += f" | covers {', '.join(covered)}"
            lines.append(line)

        under_way = []
        for need in self.needs:
            target = need.target
            if isinstance(target, MultiGroupTransport):
                what = "Convoy" if need.key.kind is NeedKind.CONVOY else "Cargo ship"
                under_way.append(f"{what} {target.name} to {target.destination.name}")
            elif isinstance(target, TheaterGroundObject):
                if need.key.kind is NeedKind.ARMOR:
                    add(target, "Battle position")
                elif need.key.kind is NeedKind.STRIKE:
                    add(target, str(target))
        for base, by_kind in others.items():
            found = [f"{what} {', '.join(those)}" for what, those in by_kind.items()]
            lines.append(f"At {base}: {' | '.join(found)}")
        return lines + under_way

    def _menu_heading(self) -> str:
        if any(
            line.need is not None and line.need.key.kind is NeedKind.CAP
            for line in self.menu.lines
        ):
            return f"MENU (a CAP has no size: always {CAP_SIZE} aircraft)"
        return "MENU"

    def _menu(self) -> list[str]:
        lines = [f"{line.id} {line.text}" for line in self.menu.lines]
        if left_out := self.menu.left_out:
            targets = "target" if left_out == 1 else "targets"
            lines.append(f"({left_out} more {targets} left out)")
        if self.menu.missing:
            missing = " | ".join(self.menu.missing)
            lines.append(f"Attacked before, no order now: {missing}")
        return lines


def _part(heading: str, lines: list[str]) -> list[str]:
    return [heading, *(f"  {line}" for line in lines)] if lines else []


def _lost(contacts: Collection[Contact], at: Optional[datetime]) -> Optional[str]:
    """How many of them are lost from sight `at` the time of the look, None with
    none."""
    lost = sum(contact.seen_at != at for contact in contacts)
    if lost == len(contacts):
        since = max(contact.seen_at for contact in contacts)
        return f"lost from sight since {since:%H:%M}"
    return f"{lost} of {len(contacts)} lost from sight" if lost else None


def _role(squadron: Squadron) -> Optional[str]:
    """What the squadron counts as, by its own primary task: many can fly them all.
    None for one that neither fights nor attacks."""
    task = squadron.primary_task
    if task.is_air_to_air:
        return "fighter"
    if task in _SEAD_TASKS:
        return "SEAD"
    return "strike" if task.is_air_to_ground else None


def _weapon(site: _AirDefence) -> str:
    """The living air-defence unit of the site that reaches farthest."""
    unit = max(
        (u for u in site.units if u.alive and u.is_anti_air),
        key=lambda u: u.threat_range,
    )
    assert unit.unit_type is not None  # it is one that shoots at aircraft
    return unit.unit_type.display_name.removeprefix("SAM ")
