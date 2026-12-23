"""What a side's general keeps from one call to the next, saved with the game
(`SideWar.general`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from game.warcommander.needs import NeedKey
    from game.warcommander.planner import Size


@dataclass(frozen=True)
class GeneralEvent:
    """Something that happened, for the report."""

    at: datetime
    #: One line of the report, without the time.
    text: str
    #: It asks for a call; otherwise it is only listed in the next report.
    urgent: bool


@dataclass(frozen=True)
class Answer:
    """What the general answered."""

    assessment: str
    plan: str
    #: The ids of menu lines, the most important first.
    orders: list[tuple[str, Size]]


@dataclass
class Exchange:
    """One call of the general and what came of it."""

    at: datetime
    #: Why it was asked.
    reason: str
    report: str
    #: None while the call is open, and when it failed.
    answer: Optional[Answer]
    #: Why it failed, "" otherwise.
    error: str
    #: What became of the orders, one line each.
    results: list[str]
    #: How long the call took.
    seconds: float


@dataclass
class GeneralState:
    #: In its own words, as it gets it back in the next report.
    plan: str = ""
    #: What became of the last orders, for the report.
    results: list[str] = field(default_factory=list)
    #: Not reported yet.
    events: list[GeneralEvent] = field(default_factory=list)
    #: How the last 2 attacks for a need ended, the older first, such as
    #: "14:12: not destroyed, 3 of 8 lost".
    attempts: dict[NeedKey, list[str]] = field(default_factory=dict)
    #: The highest number a package of the side was given (`Package.number`).
    last_number: int = 0
    asked_at: Optional[datetime] = None
    #: Since when the fixed order stands in; None while the general commands.
    failed_at: Optional[datetime] = None
    #: Why it does.
    failure: str = ""
    #: From when to when it stood in, until that is reported.
    stood_in: Optional[tuple[datetime, datetime]] = None
    #: The newest, for the War window.
    exchange: Optional[Exchange] = None
