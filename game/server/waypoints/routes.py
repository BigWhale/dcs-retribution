from uuid import UUID

from dcs.mapping import LatLng, Point
from fastapi import APIRouter, Depends, HTTPException, status
from starlette.responses import Response

from game import Game
from game.ato import Flight
from game.ato.flightwaypoint import FlightWaypoint
from game.ato.flightwaypointtype import FlightWaypointType
from game.server import GameContext
from game.server.dependencies import QtContext
from game.server.leaflet import LeafletPoint
from game.server.waypoints.models import FlightWaypointJs
from game.sim import GameUpdateEvents
from game.utils import meters

router: APIRouter = APIRouter(prefix="/waypoints")


def waypoints_for_flight(flight: Flight) -> list[FlightWaypointJs]:
    # A dynamic campaign shifts the takeoff of a flight from a ship that sailed
    # (game/companionlink/follow.py); the path starts where the plan does.
    position = flight.departure.position
    followed = flight.flight_plan.followed.get("departure")
    if followed is not None:
        position = followed.moved(position)
    departure = FlightWaypointJs.for_waypoint(
        FlightWaypoint(
            "TAKEOFF",
            FlightWaypointType.TAKEOFF,
            position,
            meters(0),
            "RADIO",
        ),
        flight,
        0,
    )
    return [departure] + [
        FlightWaypointJs.for_waypoint(w, flight, i)
        for i, w in enumerate(flight.flight_plan.waypoints, 1)
    ]


@router.get(
    "/{flight_id}",
    operation_id="list_all_waypoints_for_flight",
    response_model=list[FlightWaypointJs],
)
def all_waypoints_for_flight(
    flight_id: UUID, game: Game = Depends(GameContext.require)
) -> list[FlightWaypointJs]:
    return waypoints_for_flight(game.db.flights.get(flight_id))


@router.post(
    "/{flight_id}/{waypoint_idx}/position",
    operation_id="set_waypoint_position",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def set_position(
    flight_id: UUID,
    waypoint_idx: int,
    position: LeafletPoint,
    game: Game = Depends(GameContext.require),
) -> None:
    from game.server import EventStream

    flight = game.db.flights.get(flight_id)
    if waypoint_idx == 0:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    if game.dynamic_campaign and flight.launched:
        # In flight in the live mission: its route cannot change any more.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    waypoint = flight.flight_plan.waypoints[waypoint_idx - 1]
    waypoint.position = Point.from_latlng(
        LatLng(position.lat, position.lng), game.theater.terrain
    )
    package_model = (
        GameContext.get_model()
        .ato_model_for(flight.blue)
        .find_matching_package_model(flight.package)
    )
    if package_model is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Could not find PackageModel owning {flight}",
        )
    events = GameUpdateEvents()
    update_package_waypoints_if_primary_flight(waypoint, flight, events)
    package_model.update_tot()
    EventStream.put_nowait(events.update_flight(flight))
    if game.dynamic_campaign:
        # On the GUI thread, where the commanders plan.
        QtContext.get().flight_edited(flight)


def update_package_waypoints_if_primary_flight(
    waypoint: FlightWaypoint,
    flight: Flight,
    events: GameUpdateEvents,
) -> None:
    wpts = flight.package.waypoints
    if flight is flight.package.primary_flight and wpts:
        wpts.follow(flight.package.target)
        if waypoint.waypoint_type is FlightWaypointType.JOIN:
            wpts.join = waypoint.position
        elif waypoint.waypoint_type is FlightWaypointType.SPLIT:
            wpts.split = waypoint.position
        elif waypoint.waypoint_type is FlightWaypointType.REFUEL:
            wpts.refuel = waypoint.position
        elif "INGRESS" in waypoint.waypoint_type.name:
            wpts.ingress = waypoint.position
            wpts.initial = wpts.get_initial_point(
                waypoint.position, flight.package.target.position
            )
        else:
            return
        for f in flight.package.flights:
            if f is flight:
                continue
            for wpt in f.flight_plan.iter_waypoints():
                if wpt.waypoint_type == waypoint.waypoint_type or (
                    "INGRESS" in wpt.waypoint_type.name
                    and "INGRESS" in waypoint.waypoint_type.name
                ):
                    wpt.position = waypoint.position.new_in_same_map(
                        waypoint.position.x, waypoint.position.y
                    )
                    events.update_flight(f)
                    break
