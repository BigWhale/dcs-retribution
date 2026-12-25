-- drones_test.lua
--
-- Standalone test for resources/plugins/base/drones.lua under a mocked DCS environment.
-- Not run by CI (CI has no Lua); run locally from the repository's root:
--
--   lua tests/missiongenerator/drones_test.lua
--
-- A drone that is gone comes back after 30 minutes, once, as the mission file has it, and
-- its laser is started again.

local now, scheduled, living, added, lased = 0, {}, {}, {}, {}

local function deepCopy(value)
    if type(value) ~= "table" then return value end
    local copy = {}
    for k, v in pairs(value) do copy[k] = deepCopy(v) end
    return copy
end

mist = { utils = { deepCopy = deepCopy } }
env = { info = function() end, error = function(text) error(text) end }
timer = {
    getTime = function() return now end,
    scheduleFunction = function(f, arg, at) scheduled[#scheduled + 1] = { f = f, arg = arg, at = at } end,
}
Group = {
    Category = { AIRPLANE = 0, HELICOPTER = 1 },
    getByName = function(name)
        if living[name] == nil then return nil end
        return {
            isExist = function() return true end,
            getSize = function() return living[name] end,
        }
    end,
}
coalition = {
    addGroup = function(country, category, group)
        added[#added + 1] = { now, country, category, group }
        living[group.name] = 1
    end,
}
local original = { name = "JTAC Alpha", groupId = 7, units = { { name = "JTAC Alpha Unit #1" } } }
local heli = { name = "JTAC Red Alpha", groupId = 8, units = {} }
env.mission = {
    coalition = {
        blue = { country = { { id = 2, vehicle = { group = {} }, plane = { group = { original } } } } },
        red = { country = { { id = 0, helicopter = { group = { heli } } } } },
        neutrals = {},
    },
}
dcsRetribution = {
    Drones = { { dcsGroupName = "JTAC Alpha" }, { dcsGroupName = "JTAC Red Alpha" } },
    restartAutolase = function(name) lased[#lased + 1] = name end,
}
living = { ["JTAC Alpha"] = 1, ["JTAC Red Alpha"] = 1 }

local function run(untilTime)
    while true do
        table.sort(scheduled, function(a, b) return a.at < b.at end)
        if not scheduled[1] or scheduled[1].at > untilTime then break end
        local job = table.remove(scheduled, 1)
        now = job.at
        job.at = job.f(job.arg, job.at)
        if job.at then scheduled[#scheduled + 1] = job end
    end
    now = untilTime
end

dofile("resources/plugins/base/drones.lua")
run(600)
assert(#added == 0, "both fly")

living["JTAC Alpha"] = 0 -- a dead group may still be there, without units
run(600 + 1790)
assert(#added == 0, "not before 30 minutes")
run(600 + 1820)
assert(#added == 1 and added[1][2] == 2 and added[1][3] == 0)
assert(added[1][4].groupId == 7 and added[1][4].units[1].name == "JTAC Alpha Unit #1")
assert(added[1][4].start_time == 0 and original.start_time == nil, "a copy")
assert(#lased == 1 and lased[1] == "JTAC Alpha")

run(10000)
assert(#added == 1, "once")
living["JTAC Alpha"], living["JTAC Red Alpha"] = nil, nil
run(12000)
assert(#added == 3, "again, and red's helicopter")
print("drones_test.lua: ok")
