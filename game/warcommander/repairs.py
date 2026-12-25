"""What is repaired in a dynamic campaign, and when.

`repair` works it out for a side, by mission time, and only orders: a unit lives again
when the event log says so (`apply_entries`). Until then one that was ordered counts as
back here, and is ordered again every `ASK_AGAIN` while it stays dead.

Buildings: each side has `CREWS` crews. A crew repairs one building at a time, and the
two never work on the same target. The first building of a target that is down takes the
target's full time, one of a target that works `DAMAGED`. After each building the crew
takes the next target: those that are down first, then by kind (`_KINDS`), then the one
hit first. A hit on its target makes it start its building again.

Launchers need no crew: each air-defence site gets one an hour, more slowly without
ammo depots, as long as it has all the radars it began with (`radars_whole`), and only
in groups that have a living unit. While an enemy aircraft is near, a launcher that is
due waits, and the next one's time begins only when it is given.

Time is counted as in `supply.py`: from the last call, also when that is hours ago, and
never twice after the clock was set back; what comes when is told by the same count
(`_after`). A building found dead at a call is lost from that call on. For launchers the
time runs for the whole site, from the call that first finds one missing; one lost while
an older one is due may come back with it.

What culling keeps out of the mission is passed over (`_in_mission`).
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, TYPE_CHECKING
from uuid import UUID

from game.data.units import UnitClass
from game.naming import is_drone_name
from game.theater.theatergroundobject import SamGroundObject, TheaterGroundObject
from game.utils import nautical_miles
from game.warcommander.industry import Industry, note_start, share

if TYPE_CHECKING:
    from game import Game
    from game.companionlink.snapshot import LiveSnapshot
    from game.theater.player import Player
    from game.theater.theatergroup import TheaterGroup, TheaterUnit

log = logging.getLogger("game.warcommander")

#: The repair crews of a side.
CREWS = 2

#: How long a building of a target that works takes.
DAMAGED = timedelta(minutes=15)

#: What is repaired, by category: its place in the order, and how long the first
#: building takes when the target is down.
_KINDS: dict[str, tuple[int, timedelta]] = {
    "power": (0, timedelta(minutes=45)),
    "commandcenter": (0, timedelta(minutes=45)),
    "comms": (0, timedelta(minutes=45)),
    "factory": (1, timedelta(minutes=120)),
    "ammo": (2, timedelta(minutes=60)),
    "fuel": (3, timedelta(minutes=90)),
    "oil": (3, timedelta(minutes=90)),
    "derrick": (3, timedelta(minutes=90)),
}

#: Those that do nothing without the Skynet plugin.
FOR_SKYNET = frozenset({"power", "commandcenter", "comms"})

#: From one launcher of a site to the next, with all ammo depots working and with none.
LAUNCHER_EVERY = timedelta(hours=1)
LAUNCHER_EVERY_WITHOUT_AMMO = timedelta(hours=2)

#: No launcher comes back with an enemy aircraft in the air so near to the site.
ENEMY_NEAR = nautical_miles(30)

#: When what was ordered and is still dead is ordered again.
ASK_AGAIN = timedelta(minutes=2)

_LAUNCHER_CLASSES = frozenset({UnitClass.LAUNCHER, UnitClass.TELAR, UnitClass.SHORAD})

#: What a share may be short of a whole launcher by, for rounding.
_ROUNDING = 1e-9


@dataclass
class Work:
    """What a crew does."""

    unit: TheaterUnit
    needed: timedelta
    done: timedelta


@dataclass
class Repairs:
    """How far a side's repairs are."""

    #: The crews at work, at most `CREWS`.
    crews: list[Work] = field(default_factory=list)
    #: The share of the next launcher that is done, by the ground object's id; only
    #: of sites that miss one. 1 while the enemy keeps it from being given.
    launchers: dict[UUID, float] = field(default_factory=dict)
    #: When a building was first seen dead, by the unit's name in the mission. (Its id
    #: is not unique: a map building has that of its trigger zone.)
    hit_at: dict[str, datetime] = field(default_factory=dict)
    #: When the repair of a unit still dead was last asked for, by that name.
    asked: dict[str, datetime] = field(default_factory=dict)
    #: The latest mission time counted so far.
    counted_to: Optional[datetime] = None


@dataclass(frozen=True)
class Order:
    #: To come back: one building, or launchers of one group.
    units: tuple[TheaterUnit, ...]
    #: None for a building.
    group: Optional[TheaterGroup]


def repair(
    game: Game, player: Player, now: datetime, snapshot: LiveSnapshot
) -> list[Order]:
    """What the side gets back at `now`. Brings nothing to life itself."""
    note_start(game, player)
    state = game.war.side(player).repairs
    if state.counted_to is None:
        state.counted_to = now
    elapsed = max(timedelta(), now - state.counted_to)
    state.counted_to += elapsed

    targets = _targets(game, player)
    sites = _sites(game, player)
    hit = _note_losses(state, targets, sites, now)
    return [
        *_ask_again_for_buildings(state, targets, now),
        *_work(state, targets, hit, elapsed, now),
        *_bring_launchers(game, player, state, sites, elapsed, now, snapshot),
    ]


def note_repaired(game: Game, unit: TheaterUnit) -> None:
    """The unit lives again, by the event log. `repair` may never see it alive: destroyed
    again in the same batch, it is a new loss. Told to both sides, since the one that
    asked for it may have lost its base."""
    for coalition in game.coalitions:
        state = game.war.side(coalition.player).repairs
        state.asked.pop(unit.unit_name, None)
        state.hit_at.pop(unit.unit_name, None)


def describe(unit: TheaterUnit) -> str:
    """What comes back, such as "Tech combine of BONITO (factory) at Merseburg" or
    "launcher for STAGHORN at Bindersleben"."""
    site = unit.ground_object
    base = site.control_point.name
    if _is_launcher(unit):
        return f"launcher for {site.name} at {base}"
    return f"{unit.name} of {site.name} ({site.category}) at {base}"


def done_at(game: Game, player: Player, work: Work, now: datetime) -> datetime:
    """When the building that one of the side's crews works on is done, if its target
    is not hit again."""
    return _after(game.war.side(player).repairs, now, work.needed - work.done)


def log_repaired(unit: TheaterUnit) -> None:
    """Tells the user that the unit lives again."""
    site = unit.ground_object
    what = describe(unit)
    if _is_launcher(unit):
        living, total = launchers_left(site)
        what += f", {living} of {total}"
    else:
        what = f"repaired {what}"
    log.info(f"Commander: {site.control_point.captured.name.lower()}: {what}")


def waiting(game: Game, player: Player) -> list[TheaterGroundObject]:
    """The side's damaged targets without a crew, in the order they get one."""
    state = game.war.side(player).repairs
    return _without_crew(state, _targets(game, player))


def sites_missing_launchers(game: Game, player: Player) -> list[SamGroundObject]:
    """The side's sites with a dead launcher in a group that lives: it comes back if
    the site has its radars."""
    return [site for site in _sites(game, player) if _dead_launchers(site)]


def launchers_left(site: TheaterGroundObject) -> tuple[int, int]:
    """How many of the site's launchers live, and how many it began with."""
    launchers = [unit for unit in site.units if _is_launcher(unit)]
    return sum(unit.alive for unit in launchers), len(launchers)


def radars_whole(site: TheaterGroundObject) -> bool:
    """Whether the site has every search and track radar it began with."""
    return all(
        unit.alive or not (unit.is_track_radar or unit.is_search_radar)
        for unit in site.units
    )


def next_launcher_at(
    game: Game, player: Player, site: TheaterGroundObject, now: datetime
) -> Optional[datetime]:
    """When the site's next launcher comes at today's rate, if no enemy is near
    (`held_back`). None when none does, or when all that it misses are asked for
    already."""
    state = game.war.side(player).repairs
    if not radars_whole(site) or all(
        unit.unit_name in state.asked for _, unit in _dead_launchers(site)
    ):
        return None
    left = max(0.0, 1 - state.launchers.get(site.id, 0.0))
    return _after(state, now, left * _launcher_every(game, player))


def held_back(game: Game, player: Player, site: TheaterGroundObject) -> bool:
    """Whether the site's next launcher is due and waits for an enemy to leave."""
    return _is_whole(game.war.side(player).repairs.launchers.get(site.id, 0.0))


def _after(state: Repairs, now: datetime, left: timedelta) -> datetime:
    """When so much more time is counted. Where the clock was set back none counts
    until it is past `counted_to` again."""
    return max(now, (state.counted_to or now) + left)


def _is_whole(launcher: float) -> bool:
    return launcher >= 1 - _ROUNDING


def _in_mission(game: Game, player: Player) -> list[TheaterGroundObject]:
    """The side's ground objects, in the campaign's order, without the culled ones:
    the mission is written without them, so nothing of them can come back."""
    return [
        tgo
        for cp in game.theater.control_points_for(player)
        for tgo in cp.connected_objectives
        if not game.iads_considerate_culling(tgo)
    ]


def _targets(game: Game, player: Player) -> list[TheaterGroundObject]:
    """The side's targets that crews repair."""
    skynet = game.settings.plugin_option("skynetiads")
    return [
        tgo
        for tgo in _in_mission(game, player)
        if tgo.category in _KINDS and (skynet or tgo.category not in FOR_SKYNET)
    ]


def _sites(game: Game, player: Player) -> list[SamGroundObject]:
    return [
        tgo for tgo in _in_mission(game, player) if isinstance(tgo, SamGroundObject)
    ]


def _note_losses(
    state: Repairs,
    targets: Iterable[TheaterGroundObject],
    sites: Iterable[TheaterGroundObject],
    now: datetime,
) -> set[UUID]:
    """Forgets what lives again or is not the side's any more. The ids of the targets
    that lost a building since the last call; crews at work on them start again."""
    dead = [unit for tgo in targets for unit in tgo.units if not unit.alive]
    hit = {u.ground_object.id for u in dead if u.unit_name not in state.hit_at}
    state.hit_at = {u.unit_name: state.hit_at.get(u.unit_name, now) for u in dead}
    still_dead = state.hit_at.keys() | {
        unit.unit_name for site in sites for unit in site.units if not unit.alive
    }
    state.asked = {n: at for n, at in state.asked.items() if n in still_dead}
    state.crews = [
        work
        for work in state.crews
        if work.unit.unit_name in state.hit_at
        and work.unit.unit_name not in state.asked
    ]
    for work in state.crews:
        target = work.unit.ground_object
        if target.id in hit:
            work.needed = _time_for(state, target)
            work.done = timedelta()
    return hit


def _ask_again_for_buildings(
    state: Repairs, targets: Iterable[TheaterGroundObject], now: datetime
) -> list[Order]:
    orders = []
    for target in targets:
        for unit in target.units:
            if _unanswered(state, unit, now):
                state.asked[unit.unit_name] = now
                orders.append(Order((unit,), None))
    return orders


def _unanswered(state: Repairs, unit: TheaterUnit, now: datetime) -> bool:
    """Whether it was asked for long ago, or by a clock that was since set back."""
    asked_at = state.asked.get(unit.unit_name)
    return asked_at is not None and abs(now - asked_at) >= ASK_AGAIN


def _work(
    state: Repairs,
    targets: Collection[TheaterGroundObject],
    hit: Collection[UUID],
    left: timedelta,
    now: datetime,
) -> list[Order]:
    """The crews work for the time that passed, from one finished building to the
    next, but not on the targets just hit. Then each has the work it goes on with."""
    orders = []
    others = [target for target in targets if target.id not in hit]
    while left:
        _send_crews(state, others)
        busy = [w for w in state.crews if w.unit.ground_object.id not in hit]
        if not busy:
            break
        step = min(left, *(work.needed - work.done for work in busy))
        left -= step
        for work in busy:
            work.done += step
            if work.done >= work.needed:
                state.asked[work.unit.unit_name] = now
                orders.append(Order((work.unit,), None))
        state.crews = [w for w in state.crews if w.unit.unit_name not in state.asked]
    _send_crews(state, targets)
    return orders


def _send_crews(state: Repairs, targets: Iterable[TheaterGroundObject]) -> None:
    """Gives the free crews their next work."""
    free = CREWS - len(state.crews)
    if free <= 0:
        return
    for target in _without_crew(state, targets)[:free]:
        unit = _missing(state, target)[0]
        state.crews.append(Work(unit, _time_for(state, target), timedelta()))


def _without_crew(
    state: Repairs, targets: Iterable[TheaterGroundObject]
) -> list[TheaterGroundObject]:
    """Those with a building to repair and no crew, the most urgent first."""
    taken = {work.unit.ground_object.id for work in state.crews}
    found = [t for t in targets if t.id not in taken and _missing(state, t)]

    def urgency(target: TheaterGroundObject) -> tuple[bool, int, datetime]:
        # (One that `repair` has not seen yet was hit last.)
        hits = [
            state.hit_at.get(u.unit_name, datetime.max) for u in _missing(state, target)
        ]
        return not _is_down(state, target), _KINDS[target.category][0], min(hits)

    # (Sorting keeps the campaign's order among equals.)
    return sorted(found, key=urgency)


def _missing(state: Repairs, target: TheaterGroundObject) -> list[TheaterUnit]:
    """The dead buildings nobody has asked for yet."""
    return [u for u in target.units if not u.alive and u.unit_name not in state.asked]


def _is_down(state: Repairs, target: TheaterGroundObject) -> bool:
    return not any(u.alive or u.unit_name in state.asked for u in target.units)


def _time_for(state: Repairs, target: TheaterGroundObject) -> timedelta:
    """How long the target's next building takes."""
    return _KINDS[target.category][1] if _is_down(state, target) else DAMAGED


def _bring_launchers(
    game: Game,
    player: Player,
    state: Repairs,
    sites: Iterable[TheaterGroundObject],
    elapsed: timedelta,
    now: datetime,
    snapshot: LiveSnapshot,
) -> list[Order]:
    orders = []
    shares = state.launchers
    state.launchers = {}  # only those that still miss one
    for site in sites:
        dead = _dead_launchers(site)
        if not dead or not radars_whole(site):
            continue
        missing = [unit for _, unit in dead if unit.unit_name not in state.asked]
        before = shares.get(site.id)
        held = before is not None and _is_whole(before)
        done = before or 0.0
        if missing and before is not None and not held:
            done += elapsed / _launcher_every(game, player)
        due = min(len(missing), 1 if held else int(done + _ROUNDING))
        again = {unit.unit_name for _, unit in dead if _unanswered(state, unit, now)}
        if (due or again) and _enemy_near(game, player, site, snapshot):
            due, again, done = 0, set(), min(done, 1.0)
        if len(missing) > due:
            state.launchers[site.id] = 0.0 if held and due else max(0.0, done - due)

        ordered = again | {unit.unit_name for unit in missing[:due]}
        for group in site.groups:
            units = [unit for its_group, unit in dead if its_group is group]
            if not any(unit.unit_name in ordered for unit in units):
                continue
            # The group is spawned afresh, so with those asked for just before too.
            back = [
                u for u in units if u.unit_name in ordered or u.unit_name in state.asked
            ]
            state.asked.update((unit.unit_name, now) for unit in back)
            orders.append(Order(tuple(back), group))
    return orders


def _dead_launchers(
    site: TheaterGroundObject,
) -> list[tuple[TheaterGroup, TheaterUnit]]:
    """Those that may come back: of the groups with a living unit."""
    return [
        (group, unit)
        for group in site.groups
        if group.alive_units
        for unit in group.units
        if not unit.alive and _is_launcher(unit)
    ]


def _is_launcher(unit: TheaterUnit) -> bool:
    """A launcher, also one with its own radar, but no radar of a site."""
    return (
        unit.unit_type is not None
        and unit.unit_type.unit_class in _LAUNCHER_CLASSES
        and not unit.is_track_radar
        and not unit.is_search_radar
    )


def _launcher_every(game: Game, player: Player) -> timedelta:
    lost = 1 - share(game, player, Industry.AMMO)
    return LAUNCHER_EVERY + (LAUNCHER_EVERY_WITHOUT_AMMO - LAUNCHER_EVERY) * lost


def _enemy_near(
    game: Game, player: Player, site: TheaterGroundObject, snapshot: LiveSnapshot
) -> bool:
    """Whether an enemy aircraft is in the air near the site, seen by the side or not;
    the drones over the fronts do not count."""
    theirs = 1 if player.is_blue else 2
    return any(
        unit.side == theirs
        and unit.in_air
        and unit.category in ("plane", "helicopter")
        and math.hypot(unit.x - site.position.x, unit.y - site.position.y)
        <= ENEMY_NEAR.meters
        and unit.name not in game.live.dead
        and not is_drone_name(unit.group)
        for unit in snapshot.units
    )
