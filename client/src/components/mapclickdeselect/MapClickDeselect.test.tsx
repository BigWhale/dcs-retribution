import { renderWithProviders } from "../../testutils";
import MapClickDeselect from "./MapClickDeselect";

// The map's click handler, captured from useMapEvent.
let mockClick: (e: any) => void = () => {};
jest.mock("react-leaflet", () => ({
  useMapEvent: (type: string, handler: (e: any) => void) => {
    if (type === "click") {
      mockClick = handler;
    }
  },
}));

const mockDeselectFlight = jest.fn();
jest.mock("../../api/liberationApi", () => ({
  ...jest.requireActual("../../api/liberationApi"),
  useDeselectFlightMutation: () => [mockDeselectFlight],
}));

beforeEach(() => {
  mockDeselectFlight.mockClear();
});

const flightsState = (selected: string | null) => ({
  flights: { flights: {}, selected: selected },
});

// A click on `target` inside a map container holding `container`.
const click = (target: Element, container: HTMLElement) =>
  mockClick({
    originalEvent: { target: target },
    target: { getContainer: () => container },
  });

describe("MapClickDeselect", () => {
  it("deselects the selected flight on a blank click", () => {
    renderWithProviders(<MapClickDeselect />, {
      preloadedState: flightsState("foo"),
    });
    const container = document.createElement("div");
    click(container, container);
    expect(mockDeselectFlight).toHaveBeenCalledTimes(1);
  });

  it("does nothing without a selected flight", () => {
    renderWithProviders(<MapClickDeselect />, {
      preloadedState: flightsState(null),
    });
    const container = document.createElement("div");
    click(container, container);
    expect(mockDeselectFlight).not.toHaveBeenCalled();
  });

  it("leaves a click on an interactive item alone", () => {
    renderWithProviders(<MapClickDeselect />, {
      preloadedState: flightsState("foo"),
    });
    const container = document.createElement("div");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.classList.add("leaflet-interactive");
    container.appendChild(path);
    click(path, container);
    expect(mockDeselectFlight).not.toHaveBeenCalled();
  });

  it("leaves a click made while the ruler measures alone", () => {
    renderWithProviders(<MapClickDeselect />, {
      preloadedState: flightsState("foo"),
    });
    const container = document.createElement("div");
    const ruler = document.createElement("div");
    ruler.classList.add("leaflet-ruler-clicked");
    container.appendChild(ruler);
    click(container, container);
    expect(mockDeselectFlight).not.toHaveBeenCalled();
  });
});
