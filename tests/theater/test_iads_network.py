"""What Skynet is told of an advanced IADS network: `IadsNetwork.skynet_nodes`.

Units die as they do in a campaign, by `TheaterUnit.kill`, which updates the network.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional, Type

import pytest
from dcs.mapping import Point
from dcs.statics import Fortification
from dcs.terrain import Caucasus
from dcs.unittype import UnitType as DcsUnitType
from dcs.vehicles import AirDefence

from game.data.groups import GroupTask
from game.point_with_heading import PointWithHeading
from game.sim import GameUpdateEvents
from game.theater import Player
from game.theater.controlpoint import OffMapSpawn
from game.theater.iadsnetwork.iadsnetwork import IadsNetwork, SkynetNode
from game.theater.iadsnetwork.iadsrole import IadsRole
from game.theater.presetlocation import PresetLocation
from game.theater.theatergroundobject import (
    IadsBuildingGroundObject,
    SamGroundObject,
    TheaterGroundObject,
)
from game.theater.theatergroup import IadsGroundGroup, TheaterGroup, TheaterUnit
from game.utils import Heading

POWER = ["0011 | Power", "0012 | Power", "0013 | Power"]
COMMS = ["0021 | Comms"]
COMMAND = ["0031 | Command", "0032 | Command"]


class Theater:
    """Red's SAM site with a power, a communications and a command target in range."""

    def __init__(
        self,
        advanced: bool = True,
        config: Optional[list[str | dict[str, list[str]]]] = None,
        dynamic: bool = True,
    ) -> None:
        network = IadsNetwork(advanced, config or [])
        self.game: Any = SimpleNamespace(
            dynamic_campaign=dynamic,
            iads_considerate_culling=lambda tgo: False,
            theater=SimpleNamespace(iads_network=network),
        )
        self.position = Point(0, 0, Caucasus())
        self.control_point = OffMapSpawn(
            "Red", self.position, self.game.theater, Player.RED
        )
        coalition: Any = SimpleNamespace(player=Player.RED, game=self.game)
        self.control_point._coalition = coalition

        self.sam = self.populate(
            SamGroundObject(
                "SAM", self.location("SAM"), self.control_point, GroupTask.MERAD
            ),
            IadsRole.SAM,
            1,
            [AirDefence.Kub_1S91_str, AirDefence.Kub_2P25_ln],
        )
        self.power = self.target("Power", "power", IadsRole.POWER_SOURCE, 11, 3)
        self.comms = self.target("Comms", "comms", IadsRole.CONNECTION_NODE, 21, 1)
        self.command = self.target(
            "Command", "commandcenter", IadsRole.COMMAND_CENTER, 31, 2
        )
        network.initialize_network(
            iter([self.sam, self.power, self.comms, self.command])
        )

    def location(self, name: str) -> PresetLocation:
        return PresetLocation(name, self.position, Heading(0))

    def target(
        self, name: str, category: str, role: IadsRole, first_id: int, count: int
    ) -> TheaterGroundObject:
        tgo = IadsBuildingGroundObject(
            name, category, self.location(name), self.control_point, None
        )
        return self.populate(tgo, role, first_id, [Fortification.Workshop_A] * count)

    def populate(
        self,
        tgo: TheaterGroundObject,
        role: IadsRole,
        first_id: int,
        types: list[Type[DcsUnitType]],
    ) -> TheaterGroundObject:
        position = PointWithHeading.from_point(self.position, Heading(0))
        units = [
            TheaterUnit(first_id + i, tgo.name, dcs_type, position, tgo)
            for i, dcs_type in enumerate(types)
        ]
        group = IadsGroundGroup.from_group(
            TheaterGroup.from_template(first_id, tgo.name, units, tgo)
        )
        group.iads_role = role
        tgo.groups.append(group)
        return tgo

    def kill(self, tgo: TheaterGroundObject) -> None:
        for unit in tgo.units:
            unit.kill(GameUpdateEvents())

    def nodes(self, role: IadsRole) -> list[SkynetNode]:
        nodes = self.game.theater.iads_network.skynet_nodes(self.game)
        return [node for node in nodes if node.iads_role is role]


@pytest.fixture
def theater() -> Theater:
    return Theater()


def test_every_building_is_connected(theater: Theater) -> None:
    [sam] = theater.nodes(IadsRole.SAM)

    assert sam.dcs_name == "0001 | SAM"
    assert sam.connections == {"PowerSource": POWER, "ConnectionNode": COMMS}


def test_dead_buildings_stay_connected(theater: Theater) -> None:
    theater.kill(theater.power)
    theater.kill(theater.comms)

    [sam] = theater.nodes(IadsRole.SAM)
    assert sam.connections == {"PowerSource": POWER, "ConnectionNode": COMMS}


def test_each_command_building_is_a_centre(theater: Theater) -> None:
    def centres() -> list[tuple[str, dict[str, list[str]]]]:
        nodes = theater.nodes(IadsRole.COMMAND_CENTER)
        return [(node.dcs_name, dict(node.connections)) for node in nodes]

    connections = {"PowerSource": POWER, "ConnectionNode": COMMS}
    both = [(name, connections) for name in COMMAND]
    assert centres() == both

    theater.kill(theater.command)

    assert centres() == both


def test_turn_based_campaign_leaves_out_what_is_dead() -> None:
    """Nothing repairs it there: a site would stay dark for the rest of the campaign."""
    theater = Theater(dynamic=False)
    for tgo in (theater.power, theater.command):
        next(tgo.units).kill(GameUpdateEvents())
    theater.kill(theater.comms)

    [sam] = theater.nodes(IadsRole.SAM)
    [centre] = theater.nodes(IadsRole.COMMAND_CENTER)
    assert sam.connections == centre.connections == {"PowerSource": POWER[1:]}
    assert centre.dcs_name == COMMAND[1]

    theater.kill(theater.power)
    theater.kill(theater.command)

    [sam] = theater.nodes(IadsRole.SAM)
    assert sam.connections == {}
    assert theater.nodes(IadsRole.COMMAND_CENTER) == []


def test_repairs_connect_nothing_twice(theater: Theater) -> None:
    def connections() -> list[int]:
        return [len(n.connections) for n in theater.game.theater.iads_network.nodes]

    before = connections()
    assert before == [2, 2]
    for _ in range(3):
        for unit in (*theater.power.units, *theater.comms.units):
            unit.kill(GameUpdateEvents())
            unit.revive(GameUpdateEvents())
    assert connections() == before


@pytest.mark.parametrize(
    "theater",
    [Theater(advanced=False), Theater(config=[{"SAM": ["Power"]}])],
    ids=["basic", "not in the campaign's configuration"],
)
def test_command_target_outside_the_network_stays_out(theater: Theater) -> None:
    """Once it is dead, a center that the network never had would turn off the side's
    IADS."""

    def names() -> list[str]:
        network = theater.game.theater.iads_network
        return [node.dcs_name for node in network.skynet_nodes(theater.game)]

    assert names() == ["0001 | SAM"]
    for unit in theater.command.units:
        unit.kill(GameUpdateEvents())
        assert names() == ["0001 | SAM"]


def test_dead_sam_is_left_out(theater: Theater) -> None:
    theater.kill(theater.sam)

    assert theater.nodes(IadsRole.SAM) == []
