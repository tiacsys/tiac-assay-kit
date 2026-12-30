-- SPDX-FileCopyrightText: 2026 TiaC Systems
-- SPDX-License-Identifier: Apache-2.0

-- Warm up, hold the temperature for a short time, and switch the heater off.

local WARM = 37
local HOLD = 10 -- s

function setup()
    print("start at " .. heater.temperature() .. " C")
end

function main()
    heater.set(WARM) -- returns at once
    wait_until(heater.reached, { timeout = 60 })
    print("warm: " .. heater.temperature() .. " C")
    sleep(HOLD)
end

-- Also after an error and after "script stop".
function teardown()
    heater.off()
end
