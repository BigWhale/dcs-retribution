-- Brings a front's drone back when it was lost, in dynamic campaigns only: no other
-- mission has dcsRetribution.Drones.
--
-- The group is the mission file's own, spawned again over its orbit 30 minutes later with
-- the same name and ids, so its laser code and frequency stay what the kneeboard says.

if dcsRetribution and dcsRetribution.Drones then
    local BACK_AFTER_S = 30 * 60
    local CHECK_EVERY_S = 10
    -- From the spawn until its laser is started again.
    local LASER_AFTER_S = 5

    -- When each lost drone was missed, by its group's name.
    local lostAt = {}

    -- The country, the category and the mission file's table of the group.
    local function fromMissionFile(name)
        for _, side in pairs(env.mission.coalition) do
            for _, country in pairs(side.country or {}) do
                for kind, category in pairs({
                    plane = Group.Category.AIRPLANE,
                    helicopter = Group.Category.HELICOPTER,
                }) do
                    for _, group in pairs((country[kind] or {}).group or {}) do
                        if group.name == name then
                            return country.id, category, mist.utils.deepCopy(group)
                        end
                    end
                end
            end
        end
    end

    local function flies(name)
        local group = Group.getByName(name)
        return group ~= nil and group:isExist() and group:getSize() > 0
    end

    local function bringBack(name)
        local country, category, group = fromMissionFile(name)
        if not group then
            env.error("DCSRetribution|Drones - no group " .. name .. " in the mission file")
            return
        end
        group.start_time = 0
        coalition.addGroup(country, category, group)
        env.info("DCSRetribution|Drones - " .. name .. " is back")
        timer.scheduleFunction(function()
            if dcsRetribution.restartAutolase then
                dcsRetribution.restartAutolase(name)
            end
        end, nil, timer.getTime() + LASER_AFTER_S)
    end

    local function check(_, now)
        for _, drone in pairs(dcsRetribution.Drones) do
            local name = drone.dcsGroupName
            if flies(name) then
                lostAt[name] = nil
            elseif not lostAt[name] then
                lostAt[name] = now
                env.info("DCSRetribution|Drones - " .. name .. " was lost")
            elseif now >= lostAt[name] + BACK_AFTER_S then
                lostAt[name] = nil
                local ok, err = pcall(bringBack, name)
                if not ok then
                    env.error("DCSRetribution|Drones - " .. name .. ": " .. tostring(err))
                end
            end
        end
        return now + CHECK_EVERY_S
    end

    timer.scheduleFunction(check, nil, timer.getTime() + CHECK_EVERY_S)
end
