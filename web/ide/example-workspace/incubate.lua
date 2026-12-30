-- SPDX-FileCopyrightText: 2026 TiaC Systems
-- SPDX-License-Identifier: Apache-2.0

-- Incubate with a heater that goes off at the end of the block, also after an error.

local <const> WARM, INCUBATE = 37, 30 -- C, s

-- The value switches the heater off when its variable goes out of scope.
local function heating(target)
    heater.set(target)
    return setmetatable({}, {
        __close = function()
            heater.off()
        end,
    })
end

function main()
    do
        local heat <close> = heating(WARM)
        wait_until(heater.reached, { timeout = 60 })
        sleep(INCUBATE)
    end
    print("done, heater is off")
end
