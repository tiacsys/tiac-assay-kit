-- SPDX-FileCopyrightText: 2026 TiaC Systems
-- SPDX-License-Identifier: Apache-2.0

-- Draw a volume and push it out in equal doses.
-- This script uses declarations and attributes of Lua 5.5.

global<const> * -- the functions of Lua and of the device are read-only
global doses = 0

local VOLUME <const> = 5 -- ml
local COUNT <const> = 5

local function wait_for_pump()
    wait_until(pump.finished, { timeout = 60 })
end

global function main()
    pump.home()
    wait_for_pump()
    pump.move(VOLUME)
    wait_for_pump()

    for _ = 1, COUNT do
        pump.move(-VOLUME / COUNT)
        wait_for_pump()
        doses = doses + 1
        print("dose " .. doses .. " of " .. COUNT)
    end
end

global function teardown()
    pump.stop()
end
