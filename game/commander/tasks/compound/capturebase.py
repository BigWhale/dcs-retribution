from collections.abc import Iterator
from dataclasses import dataclass

from game.commander.tasks.compound.destroyenemygroundunits import (
    DestroyEnemyGroundUnits,
)
from game.commander.tasks.compound.reduceenemyfrontlinecapacity import (
    ReduceEnemyFrontLineCapacity,
)
from game.commander.tasks.primitive.breakthroughattack import BreakthroughAttack
from game.commander.theaterstate import TheaterState
from game.htn import CompoundTask, Method
from game.theater import ControlPoint, FrontLine


@dataclass(frozen=True)
class CaptureBase(CompoundTask[TheaterState]):
    front_line: FrontLine

    def each_valid_method(self, state: TheaterState) -> Iterator[Method[TheaterState]]:
        yield [BreakthroughAttack(self.front_line, state.context.coalition.player)]
        yield [DestroyEnemyGroundUnits(self.front_line)]
        if self.worth_destroying_ammo_depots(state):
            yield [ReduceEnemyFrontLineCapacity(self.enemy_cp(state))]

    def enemy_cp(self, state: TheaterState) -> ControlPoint:
        return self.front_line.control_point_hostile_to(state.context.coalition.player)

    def worth_destroying_ammo_depots(self, state: TheaterState) -> bool:
        enemy_cp = self.enemy_cp(state)
        # Only the depots the planner's state still has: one already planned against
        # this turn no longer supplies the enemy. A depot counts by its living units,
        # as it does for the control point's own limit.
        enemy_depots = sum(
            depot.alive_unit_count for depot in state.ammo_dumps_at(enemy_cp)
        )
        if not enemy_depots:
            return False

        friendly_cp = self.front_line.control_point_friendly_to(
            state.context.coalition.player
        )
        friendly_cap = friendly_cp.frontline_unit_count_limit
        enemy_deployable = enemy_cp.deployable_front_line_units_with(enemy_depots)

        # If the enemy can currently deploy 50% more units than we possibly could, it's
        # worth killing an ammo depot.
        return enemy_deployable / friendly_cap > 1.5
