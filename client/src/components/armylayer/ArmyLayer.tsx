import { selectArmyGroups } from "../../api/armyGroupsSlice";
import { ArmyGroup } from "../../api/liberationApi";
import { useAppSelector } from "../../app/hooks";
import { Icon, Point } from "leaflet";
import ms from "milsymbol";
import { LayerGroup, LayersControl, Marker, Tooltip } from "react-leaflet";

// NATO symbol codes (APP-6) of an armored company, by side.
const BLUE_SIDC = "10031000151205000000";
const RED_SIDC = "10061000151205000000";

function iconFor(sidc: string) {
  const symbol = new ms.Symbol(sidc, { size: 24 });
  return new Icon({
    iconUrl: symbol.toDataURL(),
    iconAnchor: new Point(symbol.getAnchor().x, symbol.getAnchor().y),
  });
}

// Made once: with the same object react-leaflet leaves a marker's icon alone.
const BLUE_ICON = iconFor(BLUE_SIDC);
const RED_ICON = iconFor(RED_SIDC);

function ArmyGroupMarker(props: { group: ArmyGroup }) {
  const { name, blue, tactic, position, units } = props.group;
  return (
    <Marker position={position} icon={blue ? BLUE_ICON : RED_ICON}>
      <Tooltip>
        {`${name}: ${tactic}, ${units} ${units === 1 ? "unit" : "units"}`}
      </Tooltip>
    </Marker>
  );
}

// The battle groups with their switch in the map's layer control. Only a
// dynamic campaign has any; without them there is no switch.
export default function ArmyLayer() {
  const groups = useAppSelector(selectArmyGroups).groups;
  if (groups.length === 0) {
    return null;
  }
  return (
    <LayersControl.Overlay name="Battle groups" checked>
      <LayerGroup>
        {groups.map((group) => (
          <ArmyGroupMarker key={group.name} group={group} />
        ))}
      </LayerGroup>
    </LayersControl.Overlay>
  );
}
