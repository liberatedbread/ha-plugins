"""Tests for config flow helpers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.ha

from custom_components.liberated_bread.config_flow import (
    LiberatedBreadConfigFlow,
    _default_wifi_port,
    _is_mac_address,
    _spec_needs_aes_ecb_key,
)
from custom_components.liberated_bread.const import (
    CONF_AES_ECB_KEY,
    CONF_DEVICE_ADDRESSES,
    CONF_HOST,
    CONF_SPEC_NAME,
    CONF_WIFI_DEVICES,
)
from custom_components.liberated_bread.spec.models import (
    Characteristic,
    CharacteristicProperty,
    DeviceInfo,
    DeviceSpec,
    Discovery,
    DiscoveryMethod,
    ManufacturerStatus,
    Protocol,
    Service,
)


def _spec(protocol=Protocol.BLE, discovery=None, encryption=None) -> DeviceSpec:
    return DeviceSpec(
        device=DeviceInfo(
            name="Device",
            manufacturer="Maker",
            manufacturer_status=ManufacturerStatus.ACTIVE,
            protocol=protocol,
            discovery=discovery,
        ),
        services=[
            Service(
                uuid="svc",
                name="svc",
                characteristics=[
                    Characteristic(
                        uuid="char",
                        name="char",
                        properties=[CharacteristicProperty.WRITE],
                        encryption=encryption,
                    )
                ],
            )
        ],
    )


async def _executor_result(result):
    return result


@pytest.mark.asyncio
async def test_user_step_with_empty_specs_aborts(hass, monkeypatch) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    monkeypatch.setattr("custom_components.liberated_bread.config_flow.load_specs", lambda: {})
    result = await flow.async_step_user()
    assert result["type"] == "abort"
    assert result["reason"] == "no_specs"


@pytest.mark.asyncio
async def test_user_step_with_valid_specs_shows_form(hass, monkeypatch) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    monkeypatch.setattr("custom_components.liberated_bread.config_flow.load_specs", lambda: {"Device": _spec()})
    result = await flow.async_step_user()
    assert result["type"] == "form"
    assert result["step_id"] == "user"


@pytest.mark.asyncio
async def test_scan_step_with_no_matches(hass, monkeypatch) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._spec_name = "Device"
    flow._specs = {"Device": _spec()}
    monkeypatch.setattr(
        "custom_components.liberated_bread.config_flow._scan_for_matches",
        AsyncMock(return_value={}),
    )
    nearby: list = []
    monkeypatch.setattr(
        "custom_components.liberated_bread.config_flow.bluetooth.async_discovered_service_info",
        lambda _hass, _connectable: nearby,
    )
    result = await flow.async_step_scan()
    assert result["type"] == "form"
    assert result["step_id"] == "scan"
    assert result["errors"] == {"base": "no_devices_found"}

    # Something is nearby but unrecognised: offer it by address, with a warning.
    nearby.append(SimpleNamespace(address="AA:BB", name=None))
    result = await flow.async_step_scan()
    assert result["errors"] == {"base": "pick_unrecognized"}
    options = next(iter(result["data_schema"].schema.values())).config["options"]
    assert options == [{"value": "AA:BB", "label": "Unnamed device (AA:BB)"}]


@pytest.mark.asyncio
async def test_safety_advisory_must_be_acknowledged(hass) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    name = "BLE Fingertip Pulse Oximeter (SP001 / \"F7\")"
    flow.async_step_scan = AsyncMock(return_value={"type": "scanning"})

    form = await flow.async_step_user({CONF_SPEC_NAME: name})
    assert form["step_id"] == "safety"
    assert form["description_placeholders"]["summary"]
    refused = await flow.async_step_safety({"acknowledge": False})
    assert refused["errors"] == {"base": "not_acknowledged"}
    flow.async_step_scan.assert_not_awaited()

    assert await flow.async_step_safety({"acknowledge": True}) == {"type": "scanning"}


@pytest.mark.asyncio
async def test_scan_step_with_matched_devices_and_selection(hass, monkeypatch) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._spec_name = "Device"
    flow._specs = {"Device": _spec()}
    monkeypatch.setattr(
        "custom_components.liberated_bread.config_flow._scan_for_matches",
        AsyncMock(return_value={"AA:BB": type("Info", (), {"name": "Device"})()}),
    )
    form = await flow.async_step_scan()
    assert form["type"] == "form"
    entry = await flow.async_step_scan({CONF_DEVICE_ADDRESSES: ["AA:BB"]})
    assert entry["type"] == "create_entry"
    assert entry["data"][CONF_DEVICE_ADDRESSES] == ["AA:BB"]


@pytest.mark.asyncio
async def test_wifi_discovery_manual_host_entry(hass) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._spec_name = "Device"
    flow._specs = {"Device": _spec(protocol=Protocol.WIFI)}
    result = await flow.async_step_wifi_discovery({CONF_HOST: "192.0.2.10"})
    assert result["type"] == "create_entry"
    assert result["data"][CONF_WIFI_DEVICES][0]["host"] == "192.0.2.10"


@pytest.mark.asyncio
async def test_wifi_discovery_mac_manual_entry_sets_resolution(hass) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._spec_name = "Device"
    flow._specs = {"Device": _spec(protocol=Protocol.WIFI)}
    result = await flow.async_step_wifi_discovery({CONF_HOST: "AA:BB:CC:DD:EE:FF"})
    device = result["data"][CONF_WIFI_DEVICES][0]
    # A MAC is not routable, so it is stored as identity rather than as the
    # host.  The empty host is what triggers SSDP re-resolution on setup.
    assert device["host"] == ""
    assert device["needs_resolution"] is True
    assert device["identity"] == {"mac": "aa:bb:cc:dd:ee:ff"}


@pytest.mark.asyncio
async def test_encryption_step_collects_key_and_continues_to_scan(hass, monkeypatch) -> None:
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._spec_name = "Device"
    monkeypatch.setattr(flow, "async_step_scan", AsyncMock(return_value={"type": "form", "step_id": "scan"}))
    result = await flow.async_step_encryption({CONF_AES_ECB_KEY: "00112233445566778899aabbccddeeff"})
    assert result["step_id"] == "scan"
    assert flow._aes_keys["aes-128-ecb"] == "00112233445566778899aabbccddeeff"


def test_wifi_helpers() -> None:
    discovery = Discovery(methods=[DiscoveryMethod(type="ssdp", port_fallback=[49153])])
    assert _default_wifi_port(_spec(protocol=Protocol.WIFI, discovery=discovery)) == 49153
    assert _is_mac_address("aa:bb:cc:dd:ee:ff") is True
    assert _is_mac_address("not-a-mac") is False


def test_spec_needs_aes_ecb_key_helper() -> None:
    assert _spec_needs_aes_ecb_key(_spec(encryption={"algorithm": "aes-128-ecb"})) is True
    assert _spec_needs_aes_ecb_key(_spec(encryption={"algorithm": "aes-128-ecb", "static_key": "x"})) is False
    assert _spec_needs_aes_ecb_key(_spec()) is False


_SETUP_XML = """<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
<deviceType>urn:Belkin:device:insight:1</deviceType>
<friendlyName>Desk</friendlyName><serialNumber>S1</serialNumber>
<UDN>uuid:Insight-1_0-S1</UDN>
<serviceList><service><serviceType>urn:Belkin:service:basicevent:1</serviceType>
<controlURL>/upnp/control/basicevent1</controlURL></service></serviceList>
</device></root>"""


async def _wemo_manual_flow(hass, monkeypatch, fetch):
    from custom_components.liberated_bread.spec.loader import load_specs
    from custom_components.liberated_bread.wifi import discovery

    monkeypatch.setattr(discovery, "_fetch_location_xml", fetch)
    monkeypatch.setattr(
        discovery.DiscoveryRouter, "discover_all", AsyncMock(return_value=[])
    )
    flow = LiberatedBreadConfigFlow()
    flow.hass = hass
    flow.context = {}
    flow._spec_name = "Belkin Wemo Smart Devices"
    flow._specs = load_specs()
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = lambda: None
    return await flow.async_step_wifi_discovery({CONF_HOST: "192.0.2.7"})


async def test_manual_wemo_host_resolves_upnp_metadata(hass, monkeypatch) -> None:
    async def fetch(url):
        # Wemo ports drift; only a fallback port answers.
        return _SETUP_XML if url == "http://192.0.2.7:49152/setup.xml" else None

    result = await _wemo_manual_flow(hass, monkeypatch, fetch)
    data = result["data"]
    assert data["port"] == 49152
    assert data["control_urls"] == {
        "urn:Belkin:service:basicevent:1": "http://192.0.2.7:49152/upnp/control/basicevent1"
    }
    assert data["wifi_identity"]["udn"] == "uuid:Insight-1_0-S1"
    assert data["wifi_variant"] == "urn:Belkin:device:insight:1"


async def test_manual_wemo_host_unreachable_shows_error(hass, monkeypatch) -> None:
    result = await _wemo_manual_flow(hass, monkeypatch, AsyncMock(return_value=None))
    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}
