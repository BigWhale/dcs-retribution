"""What a side's general is asked with: the report, the system text and the form of
the answer.

The report is plain text: the parts of the war the side knows, each under its heading,
one short line for each thing, in mission time. A part with nothing in it is left out.
Of the enemy's aircraft it names the incursions the side sees (`IncursionTracker`), and
nothing else: not its squadrons, how many are ready, nor what its flights are to do.

Most targets have code words for names, so the part on the enemy says what each is and
which base it belongs to. Menu and events use the names alone.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING, Union

from game.ato.flighttype import FlightType
from game.ato.packageschedule import package_start_time
from game.companionlink.flightstatus import runway_destroyed
from game.theater import (
    Airfield,
    ControlPoint,
    FrontLine,
    NavalControlPoint,
    OffMapSpawn,
    Player,
)
from game.theater.theatergroundobject import (
    IadsGroundObject,
    NavalGroundObject,
    SamGroundObject,
    TheaterGroundObject,
)
from game.transfers import MultiGroupTransport
from game.warcommander.army import STOCK
from game.warcommander.condition import what_is_left, what_is_missing
from game.warcommander.contacts import Incursion, types_of
from game.warcommander.convoys import (
    SupplyConvoy,
    arrives_at,
    full_strength,
    stock_at,
    vehicle_rate,
)
from game.warcommander.industry import Industry, TURNAROUND, turnaround, working
from game.warcommander.intercept import cap_on_it
from game.warcommander.limit import aircraft_committed, has_begun, limit_of
from game.warcommander.menu import cap_label, package_label, target_names
from game.warcommander.needs import (
    CAP_SIZE,
    SCRAMBLED,
    SITES,
    STATIONS,
    Need,
    NeedKind,
    describe_package,
    find_needs,
    is_for,
    reaches,
    station_of,
)
from game.warcommander.planner import Size, side_name
from game.warcommander.repairs import (
    done_at,
    held_back,
    launchers_left,
    next_launcher_at,
    radars_whole,
    sites_missing_launchers,
    waiting,
)
from game.warcommander.supply import (
    next_at,
    next_squadron,
    replacement_rate,
)
from game.warcommander.watch import living_names

if TYPE_CHECKING:
    from game import Game
    from game.ato.flight import Flight
    from game.ato.package import Package
    from game.companionlink.snapshot import LiveSnapshot
    from game.squadrons import Squadron
    from game.warcommander.army import BattleGroup
    from game.warcommander.menu import Menu
    from game.warcommander.repairs import Work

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

#: The attackers that cannot fly DEAD, in the report.
_NO_DEAD = "strike but not DEAD"

#: The kinds whose packages stay for a time.
_STAYING = STATIONS | SCRAMBLED | {NeedKind.CAS}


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
    incursions: Sequence[Incursion] = (),
) -> str:
    """The side's report at `now`, with what is not reported yet (`GeneralState`),
    which it leaves as it is. `launching` holds the flights on their way into the
    mission, `incursions` those that are not gone. Changes nothing in the game but the numbers of packages named for the first time (`package_label`).
    """
    return _Report(game, player, now, menu, snapshot, launching, incursions).write()


class _Report:
    def __init__(
        self,
        game: Game,
        player: Player,
        now: datetime,
        menu: Menu,
        snapshot: LiveSnapshot,
        launching: Collection[Flight],
        incursions: Sequence[Incursion],
    ) -> None:
        self.game = game
        self.player = player
        self.now = now
        self.menu = menu
        self.snapshot = snapshot
        self.launching = launching
        self.incursions = incursions
        self.coalition = game.coalition_for(player)
        self.general = game.war.side(player).general
        self.seen_at = snapshot.abs_time or now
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
            if need.key.kind in SITES
            and isinstance(need.target, (IadsGroundObject, NavalGroundObject))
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
            *_part("INCURSIONS", [self._incursion(i) for i in self.incursions]),
            *_part("BASES", list(map(self._base, self.bases))),
            *_part("FRONTS", self._fronts()),
            *_part("READY AIRCRAFT (+ landed, not ready yet)", self._ready()),
            *_part("REPLACEMENTS", self._replacements()),
            *_part("REPAIRS", self._repairs()),
            *_part("SUPPLY", self._supply()),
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

    def _incursion(self, incursion: Incursion) -> str:
        base, contacts = incursion.base, incursion.contacts
        distance = incursion.distance_to(base.position.x, base.position.y)
        parts = [
            f"{incursion.label} {types_of(self.game, self.player, contacts)}",
            f"{distance.nautical_miles:.0f} NM from {base.name}",
        ]
        if incursion.last_seen != self.seen_at:
            parts.append(f"lost from sight since {incursion.last_seen:%H:%M}")
        elif not incursion.here:
            parts.append("on the enemy's side now")
        who = self.general.intercepted.get(incursion.number)
        fighting = cap_on_it(
            self.game, self.player, incursion, self.snapshot, self.now, self.launching
        )
        if who:
            parts.append(f"intercepted by {who}")
        elif fighting is not None:
            parts.append(f"{cap_label(self.game, self.player, fighting)} is on it")
        else:
            parts.append("not intercepted")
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
        if under := [site.name for site, _, bases in self.sites if cp in bases]:
            parts.append(f"under {', '.join(under)}")
        return " | ".join(parts)

    def _fronts(self) -> list[str]:
        """Where each front's line is and which way it went, both sides' fighting
        vehicles there, and what our battle groups do."""
        # Said in so many words: that there is no front is easily overlooked.
        return [self._front(front) for front in self.game.theater.conflicts()] or [
            "We have no front with the enemy: no CAS, and our army cannot advance"
        ]

    def _front(self, front: FrontLine) -> str:
        army = self.game.war.army
        base = front.control_point_friendly_to(self.player)
        enemy = front.control_point_hostile_to(self.player)
        # All of it is measured from blue's base.
        line = front.blue_route_progress
        distance = line if self.player.is_blue else front.route_length - line
        where = f"line {distance / 1000:.0f} km from {base.name}"
        state = army.fronts.get((front.blue_cp.id, front.red_cp.id))
        if state is not None:
            won = line - state.history[0][1]
            if self.player.is_red:
                won = -won
            if abs(won) < 1000:
                went = "not moved"
            else:
                went = f"{abs(won) / 1000:.0f} km {'won' if won > 0 else 'lost'}"
            where += f", {went} in the last hour"
        ours, theirs = (
            sum(g.fighting_units for g in army.at_front(front, side) if g.arrived)
            for side in (self.player, self.player.opponent)
        )
        parts = [f"{base.name}-{enemy.name}", where, f"ours {ours}, theirs {theirs}"]
        if groups := army.at_front(front, self.player):
            parts.append(", ".join(f"{g.name} {g.activity}" for g in groups))
        return " | ".join(parts)

    def _ready(self) -> list[str]:
        """The aircraft that can fly now, and those that landed, by base."""
        roles = ("fighter", "strike", _NO_DEAD, "SEAD", "helicopter")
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

    def _replacements(self) -> list[str]:
        """How fast lost aircraft come back, and the next one; nothing when none do."""
        rate = replacement_rate(self.game, self.player)
        if not rate:
            return []
        parts = [f"{round(rate, 1):g} an hour{self._factories()}"]
        squadrons = self.coalition.air_wing.iter_squadrons()
        if missing := sum(squadron.missing_aircraft for squadron in squadrons):
            parts.append(f"{missing} aircraft missing")
            taker = next_squadron(self.game, self.player)
            at = next_at(self.game, self.player, self.now)
            if taker is None or at is None:
                parts.append("next: none, their bases are closed, lost or full")
            else:
                parts.append(
                    f"next: {taker.aircraft.display_name} at {taker.location.name} "
                    f"about {at:%H:%M}"
                )
        return [" | ".join(parts)]

    def _factories(self) -> str:
        """How many of the side's factories work, to stand after a rate; nothing for a
        side that had none."""
        side = self.game.war.side(self.player)
        at_start = (side.industry_at_start or {}).get(Industry.FACTORY)
        if not at_start:
            return ""
        works = working(self.game, self.player, Industry.FACTORY)
        # A captured one can make them more than there were.
        return f", {works} of {max(works, at_start)} factories work"

    def _supply(self) -> list[str]:
        """How fast new vehicles are made, the bases at the front that miss some, and the
        side's convoys; nothing for a side without an army."""
        if not self.game.war.army.groups_at_start[self.player]:
            return []
        bases = [cp for cp in self.bases if cp.captured is self.player]
        at_the_front = [cp for cp in bases if cp.has_frontline]
        lines = []
        # Without a front nothing is needed, and nothing made.
        if at_the_front and (rate := vehicle_rate(self.game, self.player)):
            lines.append(f"{round(rate, 1):g} vehicles an hour{self._factories()}")
        lines += filter(None, map(self._missing_at, at_the_front))
        return lines + [
            self._convoy(group)
            for group in self.game.war.army.groups
            if group.convoy is not None and group.player is self.player
        ]

    def _missing_at(self, base: ControlPoint) -> str:
        """What the base and its fronts have of what they should; nothing when that is
        all."""
        army = self.game.war.army
        stock = stock_at(base)
        parts, missing = [f"stock {stock} of {STOCK}"], stock < STOCK
        for enemy, front in base.front_lines.items():
            has = sum(g.fighting_units for g in army.at_front(front, self.player))
            full = full_strength(front, self.player)
            missing |= has < full
            which = f" with {enemy.name}" if len(base.front_lines) > 1 else ""
            parts.append(f"front{which} {has} of {full}")
        return f"{base.name}: {', '.join(parts)}" if missing else ""

    def _convoy(self, group: BattleGroup) -> str:
        units = len(group.units)
        text = f"{group.name}, {units} unit{'s' if units != 1 else ''}, to "
        if group.goes_to_a_base or group.enemy is None:
            text += group.home.name
        else:
            text += f"the front with {group.enemy.name}"
        at = arrives_at(group, self.now)
        return f"{text} about {at:%H:%M}" if at else text

    def _repairs(self) -> list[str]:
        """What of the side is down or damaged and when it is back, and how long its
        aircraft are not ready when that is longer than usual."""
        lines = []
        crews = [
            work
            for work in self.game.war.side(self.player).repairs.crews
            # (One just captured is the enemy's now.)
            if work.unit.ground_object.control_point.captured is self.player
        ]
        if crews:
            lines.append(" | ".join(self._under_repair(work) for work in crews))
        if targets := waiting(self.game, self.player):
            lines.append(f"waiting for a crew: {' | '.join(map(_where, targets))}")
        if sites := sites_missing_launchers(self.game, self.player):
            lines.append(f"launchers: {' | '.join(map(self._launchers, sites))}")
        time = turnaround(self.game, self.player)
        if time != TURNAROUND:
            at_start = self.game.war.side(self.player).industry_at_start or {}
            works = working(self.game, self.player, Industry.FUEL)
            verb = "works" if works == 1 else "work"
            lines.append(
                f"aircraft need {time / timedelta(minutes=1):.0f} min between flights, "
                f"{works} of {at_start[Industry.FUEL]} fuel targets {verb}"
            )
        return lines

    def _under_repair(self, work: Work) -> str:
        target = work.unit.ground_object
        buildings = list(target.units)
        if living := sum(unit.alive for unit in buildings):
            state = f"works, {living} of {len(buildings)} buildings left"
        else:
            at = done_at(self.game, self.player, work, self.now)
            state = f"back about {at:%H:%M}"
        return f"{_where(target)}: {state}"

    def _launchers(self, site: SamGroundObject) -> str:
        """The launchers of a site that misses some, and when the next one comes."""
        if not radars_whole(site):
            return f"{site.name} lost a radar, gets none"
        living, total = launchers_left(site)
        if held_back(self.game, self.player, site):
            when = "when no enemy is near"
        else:
            at = next_launcher_at(self.game, self.player, site, self.now)
            # (None: all of them are on their way.)
            when = f"about {at or self.now:%H:%M}"
        return f"{site.name} {living} of {total}, next {when}"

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
            if is_for(package, need):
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
        """The air defences that can shoot, each with its condition and all it covers;
        then the other targets by the base they belong to, and those under way."""
        names = {need.key: need.target.name for need in self.needs}
        lines = []
        #: The names by base and what they are.
        others: dict[str, dict[str, list[str]]] = {}

        def add(target: TheaterGroundObject, what: str, state: str = "") -> None:
            at_base = others.setdefault(target.control_point.name, {})
            name = f"{target.name} ({state})" if state else target.name
            at_base.setdefault(what, []).append(name)

        for site, need, bases in self.sites:
            reach = site.max_threat_range()
            missing, left = what_is_missing(site), what_is_left(site)
            if not reach:
                add(
                    site,
                    "Ship" if isinstance(site, NavalGroundObject) else str(site),
                    ", ".join(filter(None, (missing, left))),
                )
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
            miles = f"{reach.nautical_miles:.0f}"
            line += f"reaches {miles} NM"
            whole = f"{site.max_threat_range(whole=True).nautical_miles:.0f}"
            if whole != miles:
                line += f" ({whole} when whole)"
            if missing:
                line += f": {missing}"
            if left:
                line += f" | {left}"
            if covered:
                line += f" | covers {', '.join(covered)}"
            lines.append(line)

        under_way = []
        for need in self.needs:
            target = need.target
            if isinstance(target, MultiGroupTransport):
                what = "Convoy" if need.key.kind is NeedKind.CONVOY else "Cargo ship"
                base = target.destination.name
                where = f"to {base}"
                if isinstance(target, SupplyConvoy) and target.is_to_the_line:
                    where = f"from {base} to its front"
                    if (enemy := target.group.enemy) is not None:
                        where += f" with {enemy.name}"
                under_way.append(f"{what} {target.name} {where}")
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


def _where(target: TheaterGroundObject) -> str:
    return f"{target.name} ({target.category}) at {target.control_point.name}"


def _role(squadron: Squadron) -> Optional[str]:
    """What the squadron counts as, by its own primary task: many can fly them all.
    None for one that neither fights nor attacks. Attackers that no DEAD can be planned
    with are apart: a general without other targets would wait for them in vain."""
    task = squadron.primary_task
    if task.is_air_to_air:
        return "fighter"
    if not (task in _SEAD_TASKS or task.is_air_to_ground):
        return None
    if squadron.aircraft.helicopter:
        return "helicopter"
    if task in _SEAD_TASKS:
        return "SEAD"
    return "strike" if squadron.can_auto_assign(FlightType.DEAD) else _NO_DEAD


def _weapon(site: _AirDefence) -> str:
    """The living air-defence unit of the site that reaches farthest."""
    unit = max(
        (u for u in site.units if u.alive and u.is_anti_air),
        key=lambda u: u.threat_range,
    )
    assert unit.unit_type is not None  # it is one that shoots at aircraft
    return unit.unit_type.display_name.removeprefix("SAM ")
