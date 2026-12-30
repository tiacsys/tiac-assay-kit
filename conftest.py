# SPDX-FileCopyrightText: 2026 TiaC Systems
# SPDX-License-Identifier: Apache-2.0

import pytest
from fake_device import FakeDevice


@pytest.fixture
def fake():
    device = FakeDevice()
    yield device
    device.close()
