import { useDeselectFlightMutation } from "../../api/liberationApi";
import { selectSelectedFlightId } from "../../api/flightsSlice";
import { useAppSelector } from "../../app/hooks";
import { LeafletMouseEvent } from "leaflet";
import { useMapEvent } from "react-leaflet";

// Clicking the map where nothing is asks Qt, through the server, to deselect
// the flight selected in the ATO. Leaflet also fires the map's click for a
// click on a route line, so a click on anything interactive is not blank.
// Clicks made while the ruler measures are its points, not blank clicks.
export default function MapClickDeselect() {
  const selectedFlightId = useAppSelector(selectSelectedFlightId);
  const [deselectFlight] = useDeselectFlightMutation();
  useMapEvent("click", (e: LeafletMouseEvent) => {
    if (selectedFlightId == null) {
      return;
    }
    const target = e.originalEvent.target;
    if (target instanceof Element && target.closest(".leaflet-interactive")) {
      return;
    }
    if (e.target.getContainer().querySelector(".leaflet-ruler-clicked")) {
      return;
    }
    deselectFlight();
  });
  return null;
}
