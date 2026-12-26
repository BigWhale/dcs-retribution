from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel

from game.server.leaflet import LeafletPoint

if TYPE_CHECKING:
    from game import Game


class ArmyGroupJs(BaseModel):
    name: str
    blue: bool
    #: As `BattleGroup.activity`.
    tactic: str
    position: LeafletPoint
    #: The living vehicles.
    units: int

    class Config:
        title = "ArmyGroup"

    @staticmethod
    def all_in_game(game: Game) -> list[ArmyGroupJs]:
        """The battle and support groups and the convoys of both sides that have a place;
        none in a turn-based campaign."""
        return [
            ArmyGroupJs(
                name=group.name,
                blue=group.player.is_blue,
                tactic=group.activity,
                position=LeafletPoint.from_latlng(place.latlng()),
                units=len(group.units),
            )
            for group in game.war.army.groups
            if (place := group.place) is not None
        ]
