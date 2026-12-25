-- skynet_config_test.lua
--
-- Standalone test for resources/plugins/skynetiads/skynetiads-config.lua under a mocked DCS
-- environment and a small fake of Skynet. Run by test_skynet_config.py where lua is
-- installed, or from the repository's root:
--
--   lua tests/missiongenerator/skynet_config_test.lua
--
-- Buildings and SAM groups respawned in the running mission are told to Skynet.

env = { info = function() end }
local tasks = {} -- the running mist tasks by id
mist = { removeFunction = function(id) tasks[id] = nil end }

---------------------------------------------------------------------------------------------
-- DCS: a handle is a new table at each getByName, and dies with the object it was given for.

local function registry()
    local living = {}
    return {
        spawn = function(name, coalition, extra)
            if living[name] then living[name].exists = false end
            living[name] = { exists = true, coalition = coalition, extra = extra }
        end,
        kill = function(name) living[name].exists = false end,
        getByName = function(name)
            local object = living[name]
            if not object then return nil end
            return {
                getName = function() return name end,
                getCoalition = function() return object.coalition end,
                isExist = function() return object.exists end,
                nato = object.extra,
            }
        end,
    }
end

local statics, groups = registry(), registry()
StaticObject = { getByName = statics.getByName }
Group = { getByName = groups.getByName }

---------------------------------------------------------------------------------------------
-- Skynet: what the configuration uses of it.

local log = {}

local Element = {}
Element.__index = Element
function Element.new(representation)
    return setmetatable({
        representation = representation, powerSources = {}, connectionNodes = {}, pointDefences = {},
        options = {}, informed = 0,
    }, Element)
end
function Element:addPowerSource(object) table.insert(self.powerSources, object) end
function Element:addConnectionNode(object) table.insert(self.connectionNodes, object) end
function Element:getPowerSources() return self.powerSources end
function Element:getConnectionNodes() return self.connectionNodes end
function Element:getPointDefences() return self.pointDefences end
function Element:addPointDefence(site)
    table.insert(self.pointDefences, site)
    site.isPointDefence = true
end
function Element:getDCSRepresentation() return self.representation end
function Element:setDCSRepresentation(object) self.representation = object end
function Element:informChildrenOfStateChange() self.informed = self.informed + 1 end
function Element:getNatoName() return self.representation.nato end
function Element:setActMobile(on, emission)
    self.options.mobile = on and emission
    self.mobilePhaseEvaluateTaskID = #tasks + 1
    tasks[self.mobilePhaseEvaluateTaskID] = self
end
function Element:setGoLiveRangeInPercent(percent) self.options.range = percent end
function Element:setActAsEW(on) self.options.ew = on end
function Element:setCanEngageHARM(on) self.options.harm = on end
function Element:cleanUp()
    for _, site in ipairs(self.pointDefences) do site:cleanUp() end
    self.cleaned = true
    log[#log + 1] = "cleanUp"
end

local networks = {}
SkynetIADS = {}
SkynetIADS.__index = SkynetIADS
function SkynetIADS:create()
    local iads = setmetatable({ samSites = {}, earlyWarningRadars = {}, commandCenters = {} }, SkynetIADS)
    networks[#networks + 1] = iads
    return iads
end
function SkynetIADS:addSAMSite(name)
    local group = Group.getByName(name)
    -- as Skynet does with a group that lacks a radar or launchers
    if not group or not group.nato then return nil end
    local site = Element.new(group)
    table.insert(self.samSites, site)
    log[#log + 1] = "add " .. name
    return site
end
function SkynetIADS:addEarlyWarningRadar(name)
    local radar = Element.new({ getName = function() return name end })
    table.insert(self.earlyWarningRadars, radar)
    return radar
end
function SkynetIADS:addCommandCenter(object)
    local centre = Element.new(object)
    table.insert(self.commandCenters, centre)
    return centre
end
function SkynetIADS:getSAMSites() return self.samSites end
function SkynetIADS:getEarlyWarningRadars() return self.earlyWarningRadars end
function SkynetIADS:getCommandCenters() return self.commandCenters end
function SkynetIADS:activate() end
function SkynetIADS:buildRadarCoverage() log[#log + 1] = "coverage" end

---------------------------------------------------------------------------------------------

local BLUE, RED = 2, 1
local red, blue, skynet

local function load()
    networks, log, tasks = {}, {}, {}
    for _, name in ipairs({ "Power 1", "Power 2", "Comms", "Command 1", "Command 2" }) do
        statics.spawn(name .. " object", RED)
    end
    statics.spawn("Blue power object", BLUE)
    groups.spawn("SA-10", RED, "SA-10")
    groups.spawn("SA-15 PD", RED, "SA-15")
    groups.spawn("SA-6", RED, "SA-6")
    groups.spawn("No launcher", RED, nil)
    groups.spawn("Hawk", BLUE, "HAWK")
    local power, comms = { "Power 1", "Power 2" }, { "Comms" }
    dcsRetribution = {
        plugins = { skynetiads = {
            createRedIADS = true, createBlueIADS = true,
            actMobile = true, actMobileMaxEmissionTime = 30,
            actMobile_merad = true, actMobileMaxEmissionTime_merad = 120,
            adjustGoLiveRange = true, adjustGoLiveRange_SA10 = 80,
        } },
        IADS = {
            RED = {
                Ewr = { { dcsGroupName = "EWR", PowerSource = power, ConnectionNode = comms } },
                Sam = {
                    { dcsGroupName = "SA-6", PowerSource = power, ConnectionNode = comms },
                    { dcsGroupName = "No launcher", PowerSource = power },
                },
                SamAsEwr = { {
                    dcsGroupName = "SA-10", can_engage_harm = true,
                    PowerSource = power, ConnectionNode = comms, PD = { "SA-15 PD" },
                } },
                CommandCenter = {
                    { dcsGroupName = "Command 1", PowerSource = power },
                    { dcsGroupName = "Command 2", PowerSource = power },
                },
            },
            BLUE = { Sam = { { dcsGroupName = "Hawk", PowerSource = { "Blue power" } } } },
        },
    }
    dofile("resources/plugins/skynetiads/skynetiads-config.lua")
    red, blue = networks[1], networks[2]
    skynet = dcsRetribution.Skynet
    log = {}
end

local function sites(iads, name)
    local found = {}
    for _, site in ipairs(iads.samSites) do
        if site.representation.getName() == name then found[#found + 1] = site end
    end
    return found
end

local function site(iads, name)
    local found = sites(iads, name)
    assert(#found == 1, name .. ": " .. #found .. " sites")
    return found[1]
end

local function names(objects)
    local list = {}
    for i, object in ipairs(objects) do
        list[i] = object.getName() .. (object.isExist() and "" or " (dead)")
    end
    return table.concat(list, ", ")
end

local function equal(got, want)
    assert(got == want, "got " .. tostring(got) .. ", want " .. tostring(want))
end

local tests = {}

function tests.static_replaces_a_building_everywhere()
    statics.kill("Power 2 object")
    statics.spawn("Power 2 new", RED)
    statics.spawn("Comms object", RED) -- the same name again
    equal(skynet.static("Power 2", "Power 2 new"), true)
    equal(skynet.static("Comms", "Comms object"), true)
    for _, element in ipairs({ site(red, "SA-10"), site(red, "SA-6"), red.earlyWarningRadars[1] }) do
        equal(names(element.powerSources), "Power 1 object, Power 2 new")
        equal(names(element.connectionNodes), "Comms object")
        equal(element.informed, 2)
    end
    equal(names(red.commandCenters[1].powerSources), "Power 1 object, Power 2 new")
    equal(site(red, "SA-15 PD").informed, 0)

    -- destroyed and repaired once more
    statics.kill("Power 2 new")
    statics.spawn("Power 2 third", RED)
    equal(skynet.static("Power 2", "Power 2 third"), true)
    equal(names(site(red, "SA-6").powerSources), "Power 1 object, Power 2 third")
end

function tests.static_replaces_a_command_centre()
    local other = red.commandCenters[2].representation
    statics.kill("Command 1 object")
    statics.spawn("Command 1 new", RED)
    equal(skynet.static("Command 1", "Command 1 new"), true)
    equal(#red.commandCenters, 2)
    equal(names({ red.commandCenters[1].representation }), "Command 1 new")
    equal(red.commandCenters[1].informed, 1)
    equal(red.commandCenters[2].representation, other)
end

function tests.static_refuses_what_is_not_the_networks()
    statics.kill("Power 1 object")
    statics.spawn("Power 1 new", BLUE)
    equal(skynet.static("Power 1", "Power 1 new"), false)
    equal(skynet.static("Power 1", "not spawned"), false)
    equal(skynet.static("Factory", "Power 2 object"), false)
    equal(names(site(red, "SA-6").powerSources), "Power 1 object (dead), Power 2 object")
    equal(names(site(blue, "Hawk").powerSources), "Blue power object")
    equal(site(red, "SA-6").informed, 0)
end

function tests.group_is_added_again_as_it_was()
    statics.kill("Power 2 object")
    statics.spawn("Power 2 new", RED)
    skynet.static("Power 2", "Power 2 new")
    local old, defence = site(red, "SA-10"), site(red, "SA-15 PD")
    groups.spawn("SA-10", RED, "SA-10")
    log = {}
    equal(skynet.group("SA-10"), true)

    equal(table.concat(log, ", "), "cleanUp, add SA-10, coverage")
    equal(old.cleaned, true)
    local new = site(red, "SA-10")
    assert(new ~= old)
    equal(new.representation.isExist(), true)
    equal(names(new.powerSources), "Power 1 object, Power 2 new")
    equal(names(new.connectionNodes), "Comms object")
    equal(new.options.ew, true)
    equal(new.options.harm, true)
    equal(new.options.range, 80)
    equal(new.options.mobile, nil)
    -- the same point defence, still at work
    equal(#new.pointDefences, 1)
    equal(new.pointDefences[1], defence)
    equal(site(red, "SA-15 PD"), defence)
    equal(defence.cleaned, nil)

    local oldMobile = site(red, "SA-6")
    local oldTask = oldMobile.mobilePhaseEvaluateTaskID
    equal(tasks[oldTask], oldMobile)
    groups.spawn("SA-6", RED, "SA-6")
    equal(skynet.group("SA-6"), true)
    local newMobile = site(red, "SA-6")
    equal(newMobile.options.mobile, 120)
    -- the old site gives no more orders to move
    for _, element in pairs(tasks) do assert(element ~= oldMobile, "the old mobile task runs") end
    equal(tasks[newMobile.mobilePhaseEvaluateTaskID], newMobile)
end

function tests.group_replaces_a_point_defence()
    local owner, old = site(red, "SA-10"), site(red, "SA-15 PD")
    groups.spawn("SA-15 PD", RED, "SA-15")
    equal(skynet.group("SA-15 PD"), true)
    local new = site(red, "SA-15 PD")
    assert(new ~= old)
    equal(old.cleaned, true)
    equal(site(red, "SA-10"), owner)
    equal(#owner.pointDefences, 1)
    equal(owner.pointDefences[1], new)
    equal(new.isPointDefence, true)
    equal(new.options.mobile, 30)
end

function tests.group_that_skynet_could_not_use_before()
    equal(#sites(red, "No launcher"), 0)
    statics.spawn("Power 1 new", RED)
    skynet.static("Power 1", "Power 1 new")
    groups.spawn("No launcher", RED, "SA-2")
    equal(skynet.group("No launcher"), true)
    equal(names(site(red, "No launcher").powerSources), "Power 1 new, Power 2 object")
end

function tests.group_unknown()
    equal(skynet.group("SA-99"), false)
    groups.spawn("SA-6", BLUE, "SA-6")
    equal(skynet.group("SA-6"), false)
    equal(#log, 0)
end

local failed = 0
for name, test in pairs(tests) do
    load()
    local ok, message = pcall(test)
    if not ok then
        failed = failed + 1
        print("FAILED " .. name .. ": " .. tostring(message))
    end
end
if failed > 0 then os.exit(1) end
print("skynet_config_test.lua: ok")
