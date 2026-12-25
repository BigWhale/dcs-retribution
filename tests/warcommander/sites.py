"""Air-defence sites of known units: what those of a new game have is partly random."""

from __future__ import annotations

from typing import Type

from dcs.unittype import VehicleType
from dcs.vehicles import AirDefence, Unarmed

from game.game import Game
from game.theater import Player
from game.theater.theatergroundobject import SamGroundObject
from game.theater.theatergroup import TheaterUnit

#: The types of a site's units, group by group.
Layout = tuple[list[Type[VehicleType]], ...]

SA_2: Layout = (
    [
        AirDefence.p_19_s_125_sr,
        AirDefence.SNR_75V,
        *[AirDefence.S_75M_Volhov] * 6,
        Unarmed.UAZ_469,
    ],
    [AirDefence.ZSU_57_2],
)
SA_3: Layout = (
    [
        AirDefence.p_19_s_125_sr,
        AirDefence.snr_s_125_tr,
        *[AirDefence.x_5p73_s_125_ln] * 4,
    ],
)
SA_6: Layout = (
    [AirDefence.Kub_1S91_str, *[AirDefence.Kub_2P25_ln] * 4, Unarmed.Ural_375],
)
SA_10: Layout = (
    [
        *[AirDefence.S_300PS_40B6MD_sr_19J6] * 2,
        AirDefence.S_300PS_54K6_cp,
        AirDefence.S_300PS_40B6M_tr,
        *[AirDefence.S_300PS_5P85C_ln] * 3,
        *[AirDefence.S_300PS_5P85D_ln] * 3,
    ],
)
SA_11: Layout = (
    [
        AirDefence.SA_11_Buk_SR_9S18M1,
        AirDefence.SA_11_Buk_CC_9S470M1,
        *[AirDefence.SA_11_Buk_LN_9A310M1] * 4,
        *[Unarmed.Ural_375] * 2,
    ],
)
HAWK: Layout = (
    [
        AirDefence.Hawk_sr,
        AirDefence.Hawk_tr,
        AirDefence.Hawk_pcp,
        *[AirDefence.Hawk_ln] * 6,
        Unarmed.M_818,
    ],
    [AirDefence.Vulcan],
)
PATRIOT: Layout = (
    [
        *[AirDefence.Patriot_str] * 2,
        AirDefence.Patriot_AMG,
        AirDefence.Patriot_ECS,
        AirDefence.Patriot_cp,
        AirDefence.Patriot_EPP,
        *[AirDefence.Patriot_ln] * 8,
    ],
    [AirDefence.Vulcan],
)


def build_sites(game: Game, player: Player, *layouts: Layout) -> list[SamGroundObject]:
    """Gives the player's first missile sites these units, all of them living."""
    found = [
        tgo
        for cp in game.theater.control_points_for(player)
        for tgo in cp.ground_objects
        if isinstance(tgo, SamGroundObject) and len(tgo.groups) > 1
    ]
    sites = [site for _, site in zip(layouts, found, strict=False)]
    assert len(sites) == len(layouts)
    for site, layout in zip(sites, layouts):
        del site.groups[len(layout) :]
        for group, types in zip(site.groups, layout):
            group.units = [
                TheaterUnit(game.next_unit_id(), t.id, t, group.position, site)
                for t in types
            ]
        site.invalidate_threat_poly()
    return sites


def lose(site: SamGroundObject, dcs_type: Type[VehicleType], count: int = 99) -> None:
    """Destroys so many of the site's units of the type."""
    for unit in [u for u in site.units if u.type is dcs_type][:count]:
        unit.alive = False
