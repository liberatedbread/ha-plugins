"""Tests for integration setup lifecycle helpers."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.ha

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.liberated_bread.const import (
    CONF_SPEC_NAME,
    CONF_WIFI_DEVICES,
    DATA_MANAGER,
    DATA_SPECS,
    DOMAIN,
)
from custom_components.liberated_bread.spec.models import (
    DeviceInfo,
    DeviceSpec,
    ManufacturerStatus,
    Protocol,
)


def _spec(protocol=Protocol.BLE) -> DeviceSpec:
    return DeviceSpec(
        device=DeviceInfo(
            name="Device",
            manufacturer="Maker",
            manufacturer_status=ManufacturerStatus.ACTIVE,
            protocol=protocol,
        )
    )


@pytest.mark.asyncio
async def test_async_setup_entry_unknown_spec_returns_false(hass, config_entry, monkeypatch) -> None:
    from custom_components.liberated_bread import async_setup_entry

    monkeypatch.setattr("custom_components.liberated_bread.spec.loader.load_specs", lambda: {})
    assert await async_setup_entry(hass, config_entry) is False


@pytest.mark.asyncio
async def test_async_setup_entry_basic_setup(hass, monkeypatch) -> None:
    from custom_components.liberated_bread import async_setup_entry

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SPEC_NAME: "Device"}, entry_id="entry-1")
    monkeypatch.setattr("custom_components.liberated_bread.spec.loader.load_specs", lambda: {"Device": _spec()})

    # Mock the BLE manager to avoid BluetoothManager init in tests.
    mock_mgr = MagicMock()
    mock_mgr.async_start = AsyncMock()
    monkeypatch.setattr(
        "custom_components.liberated_bread.ble.manager.LiberatedBreadManager",
        lambda *a, **kw: mock_mgr,
    )
    # Mock forward_entry_setups — HA loader can't find integration in test env.
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=None)

    assert await async_setup_entry(hass, entry) is True
    assert DOMAIN in hass.data
    mock_mgr.async_start.assert_awaited_once()
    entry_data = hass.data[DOMAIN][entry.entry_id]
    assert isinstance(entry_data[DATA_SPECS], dict) and entry_data[DATA_SPECS]
    assert entry_data[DATA_MANAGER] is mock_mgr
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()


@pytest.mark.asyncio
async def test_async_unload_entry(hass, config_entry) -> None:
    from custom_components.liberated_bread import async_unload_entry
    from custom_components.liberated_bread.const import DATA_MANAGER

    manager = MagicMock()
    manager.async_stop = AsyncMock()
    hass.data[DOMAIN] = {config_entry.entry_id: {DATA_MANAGER: manager}}
    assert await async_unload_entry(hass, config_entry) is True
    manager.async_stop.assert_awaited_once()
    assert DOMAIN not in hass.data


@pytest.mark.asyncio
async def test_async_migrate_entry_v1_to_v2(hass) -> None:
    from custom_components.liberated_bread import async_migrate_entry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SPEC_NAME: "Device",
            "wifi_devices": [{"device_id": "old", "identity": {"mac": "AA:BB:CC:DD:EE:FF"}, "host": "1.2.3.4", "port": 80}],
        },
        version=1,
    )
    # Register the entry so async_update_entry can find it.
    hass.config_entries._entries[entry.entry_id] = entry
    assert await async_migrate_entry(hass, entry) is True
    assert entry.version == 2
    assert entry.unique_id == f"{DOMAIN}_Device_aabbccddeeff"
    # Entity unique_ids embed device_id, so it must survive the migration.
    assert entry.data[CONF_WIFI_DEVICES][0]["device_id"] == "old"


@pytest.mark.asyncio
async def test_async_setup_entry_wifi(hass, monkeypatch) -> None:
    """Test WiFi protocol path for async_setup_entry."""
    from custom_components.liberated_bread import async_setup_entry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SPEC_NAME: "WiFiDevice",
            CONF_WIFI_DEVICES: [{"host": "1.2.3.4", "port": 80, "device_id": "wifi-1"}],
        },
        entry_id="wifi-entry",
    )
    spec = _spec(Protocol.WIFI)
    monkeypatch.setattr(
        "custom_components.liberated_bread.spec.loader.load_specs",
        lambda: {"WiFiDevice": spec},
    )

    mock_mgr = MagicMock()
    mock_mgr.async_start = AsyncMock()
    monkeypatch.setattr(
        "custom_components.liberated_bread.wifi.manager.LiberatedBreadWifiManager",
        lambda *a, **kw: mock_mgr,
    )
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=None)

    assert await async_setup_entry(hass, entry) is True
    mock_mgr.async_start.assert_awaited_once()
    entry_data = hass.data[DOMAIN][entry.entry_id]
    assert entry_data[DATA_MANAGER] is mock_mgr
    assert isinstance(entry_data[DATA_SPECS], dict)
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()


@pytest.mark.asyncio
async def test_wifi_manager_accepts_setup_metadata(hass) -> None:
    from custom_components.liberated_bread.wifi.manager import LiberatedBreadWifiManager

    entry = MockConfigEntry(domain=DOMAIN, data={})
    spec = _spec(Protocol.WIFI)
    manager = LiberatedBreadWifiManager(
        hass,
        spec,
        "wifi-id",
        "192.0.2.1",
        80,
        {},
        identity={"usn": "device-id"},
        variant_key="variant",
        entry=entry,
    )

    assert manager._identity == {"usn": "device-id"}
    assert manager._variant_key == "variant"
    assert manager._entry is entry
    assert manager.devices["wifi-id"].entities == spec.entities


@pytest.mark.asyncio
async def test_async_setup_entry_wifi_matches_manager_signature(hass, monkeypatch) -> None:
    """Setup must call the WiFi manager with kwargs its __init__ accepts.

    Regression guard: async_setup_entry passed identity=/variant_key=/entry=
    to a manager whose __init__ accepted none of them, so every WiFi config
    entry raised TypeError at setup.  test_async_setup_entry_wifi above mocks
    the manager with ``lambda *a, **kw``, which swallows any signature
    mismatch — so bind the call against the real signature here instead.
    """
    import inspect

    from custom_components.liberated_bread import async_setup_entry
    from custom_components.liberated_bread.wifi.manager import LiberatedBreadWifiManager

    real_signature = inspect.signature(LiberatedBreadWifiManager)
    captured: dict = {}

    def _signature_checked(*args, **kwargs):
        # Raises TypeError if setup passes anything __init__ cannot accept.
        real_signature.bind(*args, **kwargs)
        captured.update(kwargs)
        manager = MagicMock()
        manager.async_start = AsyncMock()
        return manager

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SPEC_NAME: "WiFiDevice",
            CONF_WIFI_DEVICES: [{"host": "1.2.3.4", "port": 80, "device_id": "wifi-1"}],
        },
        entry_id="wifi-sig-entry",
    )
    monkeypatch.setattr(
        "custom_components.liberated_bread.spec.loader.load_specs",
        lambda: {"WiFiDevice": _spec(Protocol.WIFI)},
    )
    monkeypatch.setattr(
        "custom_components.liberated_bread.wifi.manager.LiberatedBreadWifiManager",
        _signature_checked,
    )
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=None)

    assert await async_setup_entry(hass, entry) is True
    # The kwargs that were missing from __init__ and broke WiFi setup.
    assert set(captured) >= {"identity", "variant_key", "entry"}


def test_match_device_by_identity() -> None:
    from custom_components.liberated_bread import _match_device_by_identity

    device = type("Device", (), {"identity": {"mac": "AA:BB:CC:DD:EE:FF"}})()
    assert _match_device_by_identity([device], {"mac": "aabbccddeeff"}) is device
    assert _match_device_by_identity([], {"mac": "aabbccddeeff"}) is None


@pytest.mark.asyncio
async def test_async_migrate_entry_noop(hass) -> None:
    """Test that migration with current version returns False."""
    from custom_components.liberated_bread import async_migrate_entry

    entry = MockConfigEntry(domain=DOMAIN, data={}, version=2)
    assert await async_migrate_entry(hass, entry) is False


def test_service_registration(hass) -> None:
    from custom_components.liberated_bread import _async_register_services

    _async_register_services(hass)
    assert hass.services.has_service(DOMAIN, "send_command") is True



@pytest.mark.asyncio
async def test_async_setup_entry_resolves_historical_spec_alias(hass, monkeypatch) -> None:
    from custom_components.liberated_bread import async_setup_entry

    old_name = "SP107E/SP110E LED Controller"
    canonical_name = "LEDs2RAVE4 / Lunchbox Dream LED (SP107E/SP110E/SPOTLED)"
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SPEC_NAME: old_name}, entry_id="alias-entry")
    spec = _spec()
    spec.device.name = canonical_name
    monkeypatch.setattr(
        "custom_components.liberated_bread.spec.loader.load_specs",
        lambda: {canonical_name: spec},
    )
    mock_mgr = MagicMock()
    mock_mgr.async_start = AsyncMock()
    manager_args = []

    def _manager(*args, **kwargs):
        manager_args.append(args)
        return mock_mgr

    monkeypatch.setattr(
        "custom_components.liberated_bread.ble.manager.LiberatedBreadManager",
        _manager,
    )
    hass.config_entries.async_forward_entry_setups = AsyncMock(return_value=None)

    assert await async_setup_entry(hass, entry) is True
    assert manager_args[0][3] == canonical_name


def test_declared_http_commands_resolve_to_endpoints() -> None:
    from custom_components.liberated_bread.spec.loader import load_specs
    from custom_components.liberated_bread.wifi.manager import LiberatedBreadWifiManager

    specs = load_specs()
    manager = object.__new__(LiberatedBreadWifiManager)
    manager.spec = specs["Roku External Control Protocol"]
    endpoint = manager._endpoint_for_command("press_power_off")
    assert (endpoint.method, endpoint.path) == ("POST", "/keypress/PowerOff")

    # Hue needs a paired username in the path, which setup does not collect.
    manager.spec = specs["Philips Hue Bridge"]
    with pytest.raises(ValueError, match="not supported yet"):
        manager._endpoint_for_command("light_turn_on")
