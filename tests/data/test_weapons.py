import pytest
import re
from types import SimpleNamespace
from datetime import date
from pathlib import Path

from dcs.payloads import PayloadDirectories
from dcs.planes import F_16C_50
from dcs.unittype import FlyingType

from game.ato.loadouts import Loadout
from game.data.weapons import Pylon, Weapon, WeaponGroup, WeaponType
from game.dcs.aircrafttype import AircraftType


def _bare_weapon(clsid: str) -> Weapon:
    group = WeaponGroup(
        name=f"test-{clsid}",
        type=WeaponType.UNKNOWN,
        introduction_year=None,
        fallback_name=None,
    )
    return Weapon(clsid=clsid, weapon_group=group)


@pytest.mark.parametrize(
    "clsid",
    [
        "{LAU-131 - 7 AGR-20A}",
        "{LAU-131 - 7 AGR-20 M282}",
        "{BRU-32 GBU-12}",
        "DIS_GBU_12",
    ],
)
def test_accepts_laser_code_true_for_laser_guided_weapons(clsid: str) -> None:
    assert _bare_weapon(clsid).accepts_laser_code() is True


@pytest.mark.parametrize(
    "clsid",
    [
        "<CLEAN>",
        "{AUF2_MK82}",
        "definitely-not-a-real-clsid",
    ],
)
def test_accepts_laser_code_false_for_non_laser_or_unknown(clsid: str) -> None:
    assert _bare_weapon(clsid).accepts_laser_code() is False


def test_aaq_33_has_era_data_and_degrades_on_pre_intro_f16() -> None:
    weapon = Weapon.with_clsid("{AN_AAQ_33}")

    assert weapon is not None
    assert weapon.weapon_group.name == "AN/AAQ-33 - Advanced Targeting Pod"
    assert weapon.weapon_group.introduction_year == 2005

    faction = SimpleNamespace(weapons_introduction_year_overrides={})
    assert weapon.available_on(date(2004, 1, 1), faction) is False  # type: ignore[arg-type]
    assert weapon.available_on(date(2005, 1, 1), faction) is True  # type: ignore[arg-type]

    loadout = Loadout("Test", {11: weapon}, date=None)
    degraded = loadout.degrade_for_date(
        SimpleNamespace(dcs_unit_type=F_16C_50), date(2004, 1, 1), faction  # type: ignore[arg-type]
    )

    degraded_weapon = degraded.pylons.get(11)
    assert degraded_weapon is not None
    assert degraded_weapon.weapon_group.name == "AN/AAQ-28 LITENING"


@pytest.mark.parametrize(
    ("clsid", "group_name", "introduction_year"),
    [
        ("{F-15E_AAQ-33_XR_ATP-SE}", "AN/AAQ-33 - Advanced Targeting Pod", 2005),
        ("{F-15E_AAQ-28_LITENING}", "AN/AAQ-28 LITENING", 1999),
        ("{SUPERHORNET_PYLON_05_TP_ASQ228}", "AN/ASQ-228 ATFLIR", 2003),
        ("{SUPERHORNET_PYLON_06_CN_TP_AAQ28}", "AN/AAQ-28 LITENING", 1999),
        ("_NiteHawk_FLIR", "AN/AAS-38 Nite Hawk", 1984),
        ("{HB_PAVE_SPIKE_FAST_TRACK}", "AN/AVQ-23 Pave Spike", 1974),
        ("{HB_PAVE_SPIKE_FAST_ON_ADAPTER_IN_AERO7}", "AN/AVQ-23 Pave Spike", 1974),
        ("{JAS39_Litening}", "AN/AAQ-28 LITENING", 1999),
        ("{JAS39_FLIR}", "AN/AAQ-28 LITENING", 1999),
        ("{LITENING_POD}", "AN/AAQ-28 LITENING", 1999),
        ("{DAMOCLES}", "DAMOCLES", 2009),
        ("{F111C_FLIR}", "AN/AVQ-26 Pave Tack", 1982),
        ("DIS_WMD7", "AVIC WMD-7", 2007),
    ],
)
def test_targeting_pod_variants_have_era_data(
    clsid: str, group_name: str, introduction_year: int
) -> None:
    weapon = Weapon.with_clsid(clsid)

    assert weapon is not None
    assert weapon.weapon_group.type is WeaponType.TGP
    assert weapon.weapon_group.name == group_name
    assert weapon.weapon_group.introduction_year == introduction_year


def test_custom_payload_targeting_pods_do_not_fall_back_to_unknown() -> None:
    payload_clsids: set[str] = set()
    for path in Path("resources/customized_payloads").glob("*.lua"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        payload_clsids.update(re.findall(r'\["CLSID"\]\s*=\s*"([^"]+)"', text))

    def is_targeting_pod(weapon: Weapon) -> bool:
        name = weapon.name.upper()
        return "NAV POD" not in name and any(
            token in name
            for token in [
                "TARGETING POD",
                "ATFLIR",
                "LITENING",
                "LANTIRN",
                "SNIPER",
                "DAMOCLES",
                "WMD7",
                "FLIR/LDT POD",
                "TARGETING POD FLIR",
            ]
        )

    targeting_pods = [
        w
        for clsid in sorted(payload_clsids)
        if (w := Weapon.with_clsid(clsid)) is not None and is_targeting_pod(w)
    ]

    assert targeting_pods
    assert all(weapon.weapon_group.type is WeaponType.TGP for weapon in targeting_pods)
    assert all(
        weapon.weapon_group.introduction_year is not None for weapon in targeting_pods
    )


# Loadouts of stock aircraft with a pylon that is not corrected, and why. One
# that starts to fit has to leave this list.
UNCORRECTED = {
    # pydcs lacks these: DCS has the ids on these pylons.
    ("Mi-8MT", "Retribution Air Assault"): {3, 4},
    # pydcs has the Mistrals but no weapon on these pylons: DCS loads them.
    ("SA342Mistral", "CAP"): {1, 2, 3, 4},
    ("SA342Mistral", "CAS"): {1, 2, 3, 4},
    ("SA342Mistral", "SEAD"): {1, 2, 3, 4},
    ("SA342Mistral", "STRIKE"): {1, 2, 3, 4},
    ("SA342Mistral", "ANTISHIP"): {1, 2, 3, 4},
    # The aircraft never carried the HARM in pydcs.
    ("F-16A", "SEAD"): {3, 8},
    ("F-16A", "Retribution SEAD Sweep"): {4, 7},
    ("F-16A MLU", "SEAD"): {3, 8},
    ("F-16A MLU", "Retribution SEAD Sweep"): {4, 7},
    # DCS took the weapon off the pylon: only another weapon or number fits.
    ("MQ-9 Reaper", "CAS"): {1, 4},  # 4 Hellfires, now 2
    ("MiG-25RBT", "Retribution BARCAP"): {1, 4},  # 1 R-60M, now 2
    ("Mi-28N", "CAS"): {1, 4},  # 8 Shturm, now 8 Ataka
    ("Mi-28N", "ANTISHIP"): {1, 4},
    ("Mi-28N", "SEAD"): {1, 4},
    ("Mi-28N", "CAP"): {1, 4},  # gun pods, now on the inner pylons only
    # An empty id instead of a weapon.
    ("MosquitoFBMkVI", "Retribution Anti-ship"): {1, 2},
    ("MosquitoFBMkVI", "Retribution BAI"): {1, 2},
    ("MosquitoFBMkVI", "Retribution CAS"): {1, 2},
    ("MosquitoFBMkVI", "Retribution DEAD"): {1, 2},
    ("MosquitoFBMkVI", "Retribution OCA/Aircraft"): {1, 2},
    ("Tornado GR4", "Retribution DEAD"): {4, 9},
    ("Tornado GR4", "Retribution SEAD"): {5, 6, 7, 8},
    ("Tornado IDS", "STRIKE"): {5, 6, 7, 8},
}


def test_stock_loadouts_fit_their_pylons(
    saved_games: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = Path("resources/customized_payloads")
    monkeypatch.setattr(PayloadDirectories, "payload_dirs", lambda: [folder])
    monkeypatch.setattr(FlyingType, "_payload_cache", None)
    stock = {
        a.dcs_unit_type.id: a
        for a in AircraftType.iter_all()
        if a.dcs_unit_type.__module__ in ("dcs.planes", "dcs.helicopters")
    }

    # Not through Loadout: it skips a whole loadout with an unknown id in it.
    seen = set()
    wrong: dict[tuple[str, str], set[int]] = {}
    for dcs_id, aircraft in stock.items():
        monkeypatch.setattr(aircraft.dcs_unit_type, "payloads", None)
        for name, payload in aircraft.dcs_unit_type.load_payloads().items():
            seen.add(dcs_id)
            for entry in payload["pylons"].values():
                weapon = Weapon.with_clsid(entry["CLSID"])
                pylon = Pylon.for_aircraft(aircraft, entry["num"])
                if weapon is None or not pylon.can_equip(weapon):
                    wrong.setdefault((dcs_id, name), set()).add(entry["num"])

    assert {"Mi-24P", "Su-17M4", "MiG-29 Fulcrum", "Mirage-F1CE"} <= seen
    assert wrong == UNCORRECTED


def test_corrected_loadout_keeps_its_era(saved_games: Path) -> None:
    fulcrum = next(
        a for a in AircraftType.iter_all() if a.dcs_unit_type.id == "MiG-29 Fulcrum"
    )
    bomb = Weapon.with_clsid("{AB_BETAB-500SHP_BDZ-UMK2-B}")
    faction = SimpleNamespace(weapons_introduction_year_overrides={})

    degraded = Loadout("Test", {3: bomb}, date=None).degrade_for_date(
        fulcrum, date(1985, 1, 1), faction  # type: ignore[arg-type]
    )

    assert degraded.pylons[3] == Weapon.with_clsid("{AB_FAB-500_BDZ-UMK2-B}")
