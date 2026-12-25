import { RootState } from "../app/store";
import { gameLoaded, gameUnloaded } from "./actions";
import { ArmyGroup } from "./liberationApi";
import { PayloadAction, createSlice } from "@reduxjs/toolkit";

// The battle groups of both sides in a dynamic campaign. Each update has all
// of them, so groups gone from it disappear.
interface ArmyGroupsState {
  groups: ArmyGroup[];
}

const initialState: ArmyGroupsState = {
  groups: [],
};

export const armyGroupsSlice = createSlice({
  name: "armyGroups",
  initialState,
  reducers: {
    armyGroupsReplaced: (state, action: PayloadAction<ArmyGroup[]>) => {
      state.groups = action.payload;
    },
  },
  extraReducers: (builder) => {
    builder.addCase(gameLoaded, (state, action) => {
      state.groups = action.payload.army_groups;
    });
    builder.addCase(gameUnloaded, (state) => {
      state.groups = [];
    });
  },
});

export const { armyGroupsReplaced } = armyGroupsSlice.actions;

export const selectArmyGroups = (state: RootState) => state.armyGroups;

export default armyGroupsSlice.reducer;
