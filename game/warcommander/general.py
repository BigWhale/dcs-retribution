"""What a side's general keeps from one call to the next, saved with the game
(`SideWar.general`)."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from game.warcommander.needs import NeedKey
    from game.warcommander.planner import Size

#: The most unreported events a side keeps.
MAX_EVENTS = 40


@dataclass(frozen=True)
class GeneralEvent:
    """Something that happened, for the report."""

    at: datetime
    #: One line of the report, without the time.
    text: str
    #: It asks for a call; otherwise it is only listed in the next report.
    urgent: bool
    #: The number of the incursion it is about, if any.
    incursion: Optional[int] = None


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

    def text(self) -> str:
        """All of it, for the user to read."""
        lines = [
            f"Asked {self.at:%Y-%m-%d %H:%M}: {self.reason}",
            "",
            "REPORT",
            self.report,
            "",
            f"ANSWER after {self.seconds:.1f} s" if self.seconds else "ANSWER",
        ]
        if self.answer is not None:
            orders = [f"{line_id} {size.value}" for line_id, size in self.answer.orders]
            lines += [
                f"Situation: {self.answer.assessment}",
                f"Plan: {self.answer.plan}",
                f"Orders: {', '.join(orders) or 'none'}",
                "",
                "WHAT BECAME OF THE ORDERS",
                *(self.results or ["none given"]),
            ]
        else:
            lines.append(f"None: {self.error}" if self.error else "Not here yet")
        return "\n".join(lines) + "\n"


@dataclass
class GeneralState:
    #: In its own words, as it gets it back in the next report.
    plan: str = ""
    #: What became of the last orders, for the report.
    results: list[str] = field(default_factory=list)
    #: Not reported yet (`add_events`).
    events: list[GeneralEvent] = field(default_factory=list)
    #: How the last 2 attacks for a need ended, the older first, such as
    #: "14:12: not destroyed, 3 of 8 lost".
    attempts: dict[NeedKey, list[str]] = field(default_factory=dict)
    #: The highest number a package of the side was given (`Package.number`).
    last_number: int = 0
    #: The incursion each enemy group belongs to, its number by the group's name in the
    #: mission (`IncursionTracker`).
    incursions: dict[str, int] = field(default_factory=dict)
    #: The highest number given.
    last_incursion: int = 0
    #: The incursions an interception was ordered of, which get no other however it
    #: ends, each with who was sent, such as "F5".
    intercepted: dict[int, str] = field(default_factory=dict)
    asked_at: Optional[datetime] = None
    #: Since when the fixed order stands in; None while the general commands.
    failed_at: Optional[datetime] = None
    #: Why it does.
    failure: str = ""
    #: From when to when it stood in, until that is reported.
    stood_in: Optional[tuple[datetime, datetime]] = None
    #: The newest, for the War window.
    exchange: Optional[Exchange] = None

    def add_events(self, events: Iterable[GeneralEvent]) -> None:
        """Keeps the newest `MAX_EVENTS`; the urgent ones go last."""
        self.events += events
        excess = max(0, len(self.events) - MAX_EVENTS)
        # The sort keeps the order of time.
        forgotten = sorted(self.events, key=lambda event: event.urgent)[:excess]
        self.events = [
            event for event in self.events if not any(event is f for f in forgotten)
        ]

    def forget_gone(self, known: Collection[int]) -> None:
        """Drops the events about incursions that are gone, `known` being the numbers of
        those that are not. Nobody was told of these, so they are new if they come back.
        """
        gone = {e.incursion for e in self.events if e.incursion is not None}
        gone.difference_update(known)
        self.events = [e for e in self.events if e.incursion not in gone]
        gone.difference_update(self.intercepted)
        self.incursions = {g: n for g, n in self.incursions.items() if n not in gone}
