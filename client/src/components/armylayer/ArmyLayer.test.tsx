import { gameUnloaded } from "../../api/actions";
import { handleStreamedEvents } from "../../api/eventstream";
import { ArmyGroup } from "../../api/liberationApi";
import { setupStore } from "../../app/store";
import { renderWithProviders } from "../../testutils";
import ArmyLayer from "./ArmyLayer";
import { act, screen } from "@testing-library/react";
import { PropsWithChildren } from "react";

const mockOverlay = jest.fn();
const mockMarker = jest.fn();
jest.mock("react-leaflet", () => ({
  LayersControl: {
    Overlay: (props: PropsWithChildren<any>) => {
      mockOverlay(props);
      return <>{props.children}</>;
    },
  },
  LayerGroup: (props: PropsWithChildren<any>) => <>{props.children}</>,
  Marker: (props: PropsWithChildren<any>) => {
    mockMarker(props);
    return <div data-testid="marker">{props.children}</div>;
  },
  Tooltip: (props: PropsWithChildren<any>) => <>{props.children}</>,
}));

beforeEach(() => {
  mockOverlay.mockClear();
  mockMarker.mockClear();
});

const group = (
  name: string,
  blue: boolean,
  tactic: string,
  units: number,
): ArmyGroup => ({
  name: name,
  blue: blue,
  tactic: tactic,
  position: { lat: 50.6, lng: 9.9 },
  units: units,
});

// An event of the server with news of the army alone; null is no news.
const armyEvent = (army_groups: ArmyGroup[] | null) => ({
  updated_flight_positions: {},
  new_combats: [],
  updated_combats: [],
  ended_combats: [],
  navmesh_updates: [],
  updated_unculled_zones: [],
  threat_zones_updated: [],
  new_flights: [],
  updated_flights: [],
  deleted_flights: [],
  selected_flight: null,
  deselected_flight: false,
  updated_front_lines: [],
  deleted_front_lines: [],
  updated_tgos: [],
  updated_control_points: [],
  updated_iads: [],
  deleted_iads: [],
  updated_supply_routes: [],
  live_units: null,
  army_groups: army_groups,
  reset_on_map_center: null,
  game_unloaded: false,
  new_turn: false,
});

const markers = () =>
  screen.queryAllByTestId("marker").map((marker) => marker.textContent);

test("a marker for each battle group, moved by each event", async () => {
  const store = setupStore();
  const tell = (groups: ArmyGroup[] | null) =>
    act(() => handleStreamedEvents(store.dispatch, armyEvent(groups)));
  renderWithProviders(<ArmyLayer />, { store });
  // Without groups the layer has no switch in the control.
  expect(mockOverlay).not.toHaveBeenCalled();

  tell([
    group("Fulda A", true, "ADVANCE", 9),
    group("Bindersleben D", false, "LINE", 1),
  ]);
  expect(mockOverlay).toHaveBeenLastCalledWith(
    expect.objectContaining({ name: "Battle groups", checked: true }),
  );
  expect(markers()).toEqual([
    "Fulda A: ADVANCE, 9 units",
    "Bindersleben D: LINE, 1 unit",
  ]);
  const [[ours], [theirs]] = mockMarker.mock.calls;
  expect(ours.position).toEqual({ lat: 50.6, lng: 9.9 });
  expect(ours.icon.options.iconUrl).not.toEqual(theirs.icon.options.iconUrl);

  tell(null);
  expect(markers()).toHaveLength(2);
  tell([group("Fulda A", true, "SPEARHEAD", 8)]);
  expect(markers()).toEqual(["Fulda A: SPEARHEAD, 8 units"]);

  act(() => {
    store.dispatch(gameUnloaded());
  });
  expect(markers()).toEqual([]);
});
