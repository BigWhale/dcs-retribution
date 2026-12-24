"""What a side knows of the enemy's aircraft, and which of them are incursions.

Played on a generated game of Wargames, for red unless said otherwise: the enemy's
aircraft are placed by bearing and distance from a base of red's, and fly between
snapshots as their heading and speed say. A sensor of red's own sees them all.
"""

from __future__ import annotations

import math
from dataclasses import replace
from pathlib import Path

import pytest

from game.companionlink.snapshot import LiveSnapshot, LiveUnit
from game.game import Game
from game.theater import Airfield, ControlPoint, MissionTarget, Player
from game.theater.theatergroundobject import SamGroundObject
from game.utils import nautical_miles
from game.warcommander.contacts import BASE_SEES, IncursionTracker, known_aircraft
from tests.conftest import save_and_load
from tests.warcommander.test_decide import clock, game  # noqa: F401

RED = Player.RED
HORNET, EAGLE = "FA-18C_hornet", "F-15C"
NM = nautical_miles(1).meters
#: 480 knots, 8 NM a minute.
SPEED = 8 * NM / 60


def aircraft(
    name: str,
    type_: str,
    origin: MissionTarget,
    bearing: float,
    miles: float,
    heading: float,
    side: int = 2,
) -> LiveUnit:
    """One in the air so far from the origin."""
    x = origin.position.x + math.cos(math.radians(bearing)) * miles * NM
    y = origin.position.y + math.sin(math.radians(bearing)) * miles * NM
    return LiveUnit(
        name, name[:-2], "plane", type_, side, x, y, 6000, heading, SPEED, True, None
    )


def snapshot(
    game: Game, minutes: float, *units: LiveUnit  # noqa: F811
) -> LiveSnapshot:
    names = frozenset(name for unit in units for name in (unit.name, unit.group))
    return LiveSnapshot(
        0, "b1", 1, minutes * 60, units, 0, abs_time=clock(game, minutes), names=names
    )


class Sky:
    """Aircraft of blue's that fly on, and red's tracker."""

    def __init__(
        self, game: Game, *units: LiveUnit, player: Player = RED  # noqa: F811
    ) -> None:
        self.game = game
        self.player = player
        self.units = {u.name: u for u in units}
        self.tracker = IncursionTracker()
        self.minutes = 0.0
        #: Everything flies in range of this one.
        self.awacs = aircraft("AWACS-1", "A-50", red_base(game), 0, 0, 0, side=1)

    def turn(self, heading: float, *names: str) -> None:
        for name in names or list(self.units):
            self.units[name] = replace(self.units[name], heading=heading)

    def fly(self, minutes: float, sees: bool = True) -> list[str]:
        """The events of a snapshot every 10 s."""
        events = []
        for _ in range(round(minutes * 6)):
            self.minutes += 1 / 6
            for unit in self.units.values():
                angle = math.radians(unit.heading)
                self.units[unit.name] = replace(
                    unit,
                    x=unit.x + math.cos(angle) * unit.speed * 10,
                    y=unit.y + math.sin(angle) * unit.speed * 10,
                )
            events += self.look(sees)
        return events

    def look(self, sees: bool = True) -> list[str]:
        units = [*self.units.values(), *([self.awacs] if sees else [])]
        now = clock(self.game, self.minutes)
        found = self.tracker.follow(
            self.game, self.player, snapshot(self.game, self.minutes, *units), now
        )
        return [event.text for event in found]

    def known(self) -> dict[int, tuple[tuple[str, ...], bool]]:
        """The groups of each incursion, and whether it is here now."""
        return {i.number: (i.groups, i.here) for i in self.tracker.incursions}


def bases(game: Game) -> list[ControlPoint]:  # noqa: F811
    return [cp for cp in game.theater.controlpoints if isinstance(cp, Airfield)]


def red_base(game: Game) -> ControlPoint:  # noqa: F811
    return next(cp for cp in bases(game) if cp.captured is RED)


@pytest.fixture
def lone(game: Game) -> ControlPoint:  # noqa: F811
    """Red's only base, without sites. Blue's only one is 200 NM east of it."""
    base = red_base(game)
    keep_only(game, base)
    blue = [cp for cp in game.theater.controlpoints if cp.captured is Player.BLUE]
    for cp in blue[1:]:
        cp._coalition = game.neutral
    blue[0].position = base.position.point_from_heading(90, 200 * NM)
    return base


def keep_only(game: Game, *kept: ControlPoint) -> None:  # noqa: F811
    for cp in game.theater.controlpoints:
        if cp.captured is RED and cp not in kept:
            cp._coalition = game.neutral
    for cp in kept:
        cp.connected_objectives.clear()
    for cp in game.theater.controlpoints:
        cp.front_lines.clear()


def test_seen_only_by_a_living_sensor(game: Game) -> None:  # noqa: F811
    # One that sees much farther than the people of the base.
    base, site = next(
        (cp, s)
        for cp in bases(game)
        if cp.captured is RED
        for s in cp.ground_objects
        if isinstance(s, SamGroundObject)
        and s.max_detection_range().nautical_miles > 2 * BASE_SEES.nautical_miles
    )
    keep_only(game, base)
    base.connected_objectives.append(site)
    far = aircraft("H-1", HORNET, base, 0, 150, 180)
    awacs = aircraft("AWACS-1", "A-50", base, 0, 0, 0, side=1)

    def seen(*units: LiveUnit) -> list[str]:
        return [u.name for u in known_aircraft(game, RED, snapshot(game, 0, *units))]

    assert seen(far) == []
    assert seen(far, awacs) == ["H-1"]
    assert seen(replace(far, in_air=False), awacs) == []
    game.live.dead.add("AWACS-1")
    assert seen(far, awacs) == []

    # Beyond the site.
    reach = site.max_detection_range().nautical_miles
    bearing = base.position.heading_between_point(site.position)
    near = aircraft("H-1", HORNET, site, bearing, reach - 1, 180)
    assert seen(near) == ["H-1"]
    for unit in site.units:
        unit.alive = False
    assert seen(near) == []
    assert seen(aircraft("H-1", HORNET, base, 0, 14, 180)) == ["H-1"]


def test_incursion_is_told_once(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    """On our side only, whatever its type; flying apart, out and back is nothing new."""
    sky = Sky(
        game,
        aircraft("H-1", HORNET, lone, 90, 112, 270),
        aircraft("H-2", HORNET, lone, 90, 113, 270),
        aircraft("E-1", EAGLE, lone, 90, 118, 270),
    )
    assert sky.fly(1) == [] and sky.known() == {}
    assert sky.fly(1) == ["X1 detected"]
    assert sky.known() == {1: (("H",), True)}
    assert sky.fly(1) == []
    assert sky.known() == {1: (("E", "H"), True)}, "it came near it later"

    sky.turn(0, "E-1")
    assert sky.fly(3) == [], "far from the others"
    sky.turn(90)
    assert sky.fly(8) == []
    assert sky.known() == {1: (("E", "H"), False)}
    sky.turn(270)
    assert sky.fly(6) == []
    assert sky.known() == {1: (("E", "H"), True)}

    # Another one far from it.
    sky.units["T-1"] = aircraft("T-1", EAGLE, lone, 270, 60, 0)
    assert sky.fly(1) == ["X2 detected"]


def test_incursion_near_a_site(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    """Within 40 NM of a living site of ours, though nearer to the enemy's base."""
    site = next(
        s
        for cp in bases(game)
        for s in cp.ground_objects
        if isinstance(s, SamGroundObject)
    )
    lone.connected_objectives.append(site)
    site.position = lone.position.point_from_heading(90, 130 * NM)
    sky = Sky(game, aircraft("H-1", HORNET, lone, 90, 174, 270))
    assert sky.fly(0.4) == []
    assert sky.fly(0.4) == ["X1 detected"]

    for unit in site.units:
        unit.alive = False
    sky.units["E-1"] = aircraft("E-1", EAGLE, lone, 90, 150, 0)
    del sky.units["H-1"]
    assert sky.fly(1 / 6) == [], "the site is dead"


def test_incursion_is_gone(game: Game, lone: ControlPoint) -> None:  # noqa: F811
    sky = Sky(game, aircraft("H-1", HORNET, lone, 270, 80, 0))
    sky.units["E-1"] = aircraft("E-1", EAGLE, lone, 0, 80, 0)
    assert sky.fly(1 / 6) == ["X1 detected", "X2 detected"]
    game.live.dead.add("E-1")
    del sky.units["E-1"]
    assert sky.fly(1 / 6) == [] and sky.known() == {2: (("H",), True)}

    # While no snapshots come nothing changes.
    last = snapshot(game, sky.minutes, *sky.units.values())
    sky.tracker.follow(game, RED, last, clock(game, sky.minutes + 5))
    assert sky.known() == {2: (("H",), True)}

    assert sky.fly(2.9, sees=False) == []
    assert sky.known() == {2: (("H",), False)}
    assert sky.fly(0.4, sees=False) == [] and sky.known() == {}
    assert sky.fly(1) == [] and sky.known() == {2: (("H",), True)}


def test_incursions_after_a_load(
    game: Game, lone: ControlPoint, tmp_path: Path  # noqa: F811
) -> None:
    """The same one keeps its number and what was done about it; a new one gets its
    own."""
    sky = Sky(game, aircraft("H-1", HORNET, lone, 90, 60, 0))
    assert sky.fly(1) == ["X1 detected"]
    game.war.side(RED).general.intercepted[1] = "F5"
    loaded = save_and_load(game, tmp_path / "incursion.retribution")
    again = Sky(loaded, *sky.units.values())
    again.units["E-1"] = aircraft("E-1", EAGLE, lone, 270, 60, 0)
    assert again.fly(1) == ["X2 detected"]
    assert again.known() == {1: (("H",), True), 2: (("E",), True)}
    assert loaded.war.side(RED).general.intercepted == {1: "F5"}
