"""Fixtures for QA cases that do not depend on the host network."""

import pytest

from server import network


@pytest.fixture
def fake_network_inventory(monkeypatch):
    monkeypatch.setattr(network, "list_addresses", lambda: [
        network.InterfaceAddress("Wi-Fi", "192.0.2.10", True, "physical"),
    ])
