"""A restored mission's damage, given back by DCS Companion.

DCS cannot spawn a unit damaged. A restore (`game.companionlink.restore`)
keeps, for each ground unit and static it places where the tick saw it, the
restored unit's name and the life the tick had for it (`DamageEntry`): a
ground unit when the tick has it below `DAMAGED` of its initial life, a
static whenever the tick gives its life (the tick has no initial life for
statics; the companion skips those at full life); either only above life 1,
where a unit dies. Ships, aircraft and helicopters come back at full life.
The names are the restored mission's, the lives the tick's. An entry the
companion would refuse (a life over `MAX_LIFE`, a name over `MAX_NAME_BYTES`)
is left out: a refused entry costs its whole call.

Once the restored mission is followed, the list is sent to the companion
(`POST /v1/damage`, `send_damage`), which brings each one back down to that
life, once, whatever the answer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, Sequence, TYPE_CHECKING

from game.companionlink.snapshot import LiveUnit

if TYPE_CHECKING:
    # Not at run time: the game loads without httpx.
    from game.companionlink.commands import CompanionCommands

log = logging.getLogger("game.companionlink")

#: A ground unit at this fraction of its initial life or more is left out.
DAMAGED = 0.98
#: The most entries one `POST /v1/damage` takes.
DAMAGE_CHUNK = 500
#: The highest life the companion takes.
MAX_LIFE = 1_000_000.0
#: The longest name the companion takes, in UTF-8 bytes.
MAX_NAME_BYTES = 128


@dataclass(frozen=True)
class DamageEntry:
    #: The unit's or static's name in the restored mission.
    name: str
    #: Its life at the tick, absolute as the snapshot gives it.
    life: float


def life_to_restore(unit: LiveUnit) -> Optional[float]:
    """The life the tick unit is brought back down to; None for none."""
    life = unit.life
    if life is None or life <= 1:
        return None
    if unit.category == "static":
        return life
    if unit.category == "ground" and unit.life0 is not None:
        return life if life < DAMAGED * unit.life0 else None
    return None


def damage_entry(name: str, life: float) -> Optional[DamageEntry]:
    """The entry for the restored unit `name` and the tick's `life`; None
    when the companion would refuse it."""
    if life > MAX_LIFE or not 1 <= len(name.encode("utf-8")) <= MAX_NAME_BYTES:
        return None
    return DamageEntry(name, life)


def send_damage(
    commands: CompanionCommands,
    boot: str,
    session: int,
    entries: Sequence[DamageEntry],
) -> None:
    """Sends the entries to the mission (boot, session), `DAMAGE_CHUNK` at a
    time, in order; blocks (run on a worker thread). A chunk refused, or
    failing in any other way, stops it: the entries not sent stay at full
    life."""
    total = len(entries)
    applied = skipped = 0
    for start in range(0, total, DAMAGE_CHUNK):
        try:
            answer = commands.damage(
                boot, session, entries[start : start + DAMAGE_CHUNK]
            )
        except Exception as e:  # a CommandError, or anything else
            log.warning(
                "Damage: failed (%s) after %d applied; %d of %d units not sent, "
                "they stay at full life",
                e,
                applied,
                total - start,
                total,
            )
            return
        applied += answer.applied
        skipped += answer.skipped
    log.info("Damage: %d units sent, %d applied, %d skipped", total, applied, skipped)
