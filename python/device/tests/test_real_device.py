# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0
"""Tests against a real device, for example the sample samples/rpc of bridle on native_sim.

Set ASSAY_TEST_DEVICE to "host" or "host:port". The tests call only methods that read, and ask
for one parameter that does not exist. A service can switch things off at the end of a session.
"""

import os

import pytest
from assay_device import BadParameter, Description, Device, NoMethod, Refused

ADDRESS = os.environ.get("ASSAY_TEST_DEVICE")
pytestmark = pytest.mark.skipif(not ADDRESS, reason="ASSAY_TEST_DEVICE is not set")


@pytest.fixture
def device():
    # A client before this test can have ended without "bye".
    with Device.connect(ADDRESS, refused_wait=8.0) as device:
        yield device


def test_description_and_session(device, tmp_path):
    assert device.description.groups
    device.description.save(tmp_path / "api.json")
    assert Description.load(tmp_path / "api.json") == device.description
    with pytest.raises(Refused):
        Device.connect(ADDRESS)


def test_calls(device):
    methods = [m for g in device.description.groups.values() for m in g.methods.values()]
    reading = [m for m in methods if m.access == "reads" and not any(p.required for p in m.params)]
    assert reading, "the device has no method that only reads"
    result = device.call(reading[0].full_name)
    assert list(result) == [f.name for f in reading[0].result]
    # The errors of the device, without the checks of the library
    with pytest.raises(NoMethod):
        device.client.call("no_such", "method", {})
    with pytest.raises(BadParameter) as raised:
        device.client.call(reading[0].group, reading[0].name, {"no_such": 1})
    assert raised.value.parameter == "no_such"
