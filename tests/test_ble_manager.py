"""Tests for BLE state decoding and refresh."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from homeassistant.components.bluetooth import BluetoothChange

from custom_components.liberated_bread.ble.manager import (
    LiberatedBreadDevice,
    LiberatedBreadManager,
    _service_uuid_matches,
)
from custom_components.liberated_bread.spec.loader import load_specs
from custom_components.liberated_bread.spec.models import DeviceSpec

MI_FLORA_DATA_UUID = "00001a01-0000-1000-8000-00805f9b34fb"
MI_FLORA_MODE_UUID = "00001a00-0000-1000-8000-00805f9b34fb"
MI_FLORA_RAW = bytes.fromhex("fd 00 00 39 30 00 00 37 c8 01 00 00 00 00 00 00")


@pytest.fixture(scope="module")
def bundled_specs() -> dict[str, DeviceSpec]:
    return load_specs()


def _raw_spec(
    services: list[dict[str, Any]],
    entities: list[dict[str, Any]],
    payload_formats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "device": {
            "name": "Test Device",
            "manufacturer": "Test Maker",
            "manufacturer_status": "active",
            "protocol": "ble",
        },
        "services": services,
        "entities": entities,
    }
    if payload_formats is not None:
        raw["payload_formats"] = payload_formats
    return raw


def _manager(
    raw: dict[str, Any] | DeviceSpec,
) -> tuple[LiberatedBreadManager, LiberatedBreadDevice]:
    manager = object.__new__(LiberatedBreadManager)
    spec = DeviceSpec.from_dict(raw) if isinstance(raw, dict) else raw
    device = LiberatedBreadDevice(
        "AA:BB",
        spec.device.name,
        spec,
        service_info=SimpleNamespace(manufacturer_data={}, service_data={}),
    )
    manager.devices = {device.address: device}
    manager.specs = {spec.device.name: spec}
    manager.selected_addresses = set()
    manager.selected_spec_name = spec.device.name
    manager.hass = MagicMock()
    manager._entities_by_state_char = {}
    manager._index_state_entities(device.address, spec)
    manager._connection_locks = {}
    manager._clients = {}
    manager._unsub = None
    manager._unavailable_unsubs = {}
    manager._notification_unsubs = {}
    manager._idle_disconnects = {}
    manager._last_read = {}
    manager.async_update_listeners = MagicMock()
    return manager, device


def _readable_service(*uuids: str, notify: bool = False) -> list[dict[str, Any]]:
    properties = ["read", "notify"] if notify else ["read"]
    return [
        {
            "uuid": "0000181a-0000-1000-8000-00805f9b34fb",
            "name": "Environmental",
            "characteristics": [
                {
                    "uuid": uuid,
                    "name": f"Characteristic {index}",
                    "properties": properties,
                    "format": [
                        {"offset": 0, "length": 1, "name": "value", "type": "uint8"}
                    ],
                }
                for index, uuid in enumerate(uuids)
            ],
        }
    ]


def test_miflora_state_mapping_and_scale_decode(bundled_specs) -> None:
    manager, device = _manager(bundled_specs["Xiaomi Mi Flora Plant Sensor"])

    manager._decode_into_state(device, MI_FLORA_DATA_UUID, MI_FLORA_RAW)

    assert device.state["Temperature"]["value"] == 25.3
    assert device.state["Soil Moisture"]["value"] == 55
    assert device.state["Light Intensity"]["value"] == 12345
    assert device.state["Soil Conductivity"]["value"] == 456


@pytest.mark.asyncio
async def test_miflora_realtime_write_precedes_every_read(bundled_specs) -> None:
    manager, device = _manager(bundled_specs["Xiaomi Mi Flora Plant Sensor"])
    client = MagicMock()
    client.read_gatt_char = AsyncMock(return_value=MI_FLORA_RAW)
    client.write_gatt_char = AsyncMock()
    manager._client_for_operation = AsyncMock(return_value=(client, True))
    manager._disconnect_unlocked = AsyncMock()

    for _ in range(2):
        assert (
            await manager.read_characteristic("AA:BB", None, MI_FLORA_DATA_UUID)
            == MI_FLORA_RAW
        )

    assert client.write_gatt_char.await_args_list == [
        call(MI_FLORA_MODE_UUID, b"\xa0\x1f", response=True),
        call(MI_FLORA_MODE_UUID, b"\xa0\x1f", response=True),
    ]
    operation_names = [call[0] for call in client.mock_calls if call[0]]
    assert operation_names == [
        "write_gatt_char",
        "read_gatt_char",
        "write_gatt_char",
        "read_gatt_char",
    ]
    assert device.state["Temperature"]["value"] == 25.3
    assert manager._disconnect_unlocked.await_count == 2


def test_dict_state_mapping_does_not_abort_other_entities() -> None:
    uuid = "00002a6e-0000-1000-8000-00805f9b34fb"
    raw = _raw_spec(
        [
            {
                "uuid": "0000181a-0000-1000-8000-00805f9b34fb",
                "name": "Environmental",
                "characteristics": [
                    {
                        "uuid": uuid,
                        "name": "Combined",
                        "properties": ["notify"],
                        "format": [
                            {"offset": 0, "length": 1, "name": "mode", "type": "uint8"},
                            {
                                "offset": 1,
                                "length": 1,
                                "name": "temperature",
                                "type": "uint8",
                            },
                        ],
                    }
                ],
            }
        ],
        [
            {
                "platform": "select",
                "name": "Mode",
                "state_characteristic": uuid,
                "state_mapping": {
                    "value": "mode",
                    "options": {0: "Off", 1: "On"},
                    1: 25,
                },
            },
            {
                "platform": "sensor",
                "name": "Temperature",
                "state_characteristic": uuid,
                "state_mapping": {"value": "temperature"},
            },
        ],
    )
    manager, device = _manager(raw)

    manager._decode_into_state(device, uuid, b"\x01\x16")

    assert device.state["Mode"]["value"] == 1
    assert device.state["Temperature"]["value"] == 22


def test_switchbot_reply_status_does_not_set_switch_state(bundled_specs) -> None:
    manager, device = _manager(bundled_specs["SwitchBot BLE Device Family"])
    bot = next(entity for entity in device.spec.entities if entity.name == "Bot Press")
    assert bot.state_characteristic is None
    assert "switch mode" in bot.extensions["notes"]

    manager._decode_into_state(
        device, "cba20003-224d-11e6-9fb8-0002a5d5c51b", b"\x01\x5a\x32"
    )

    assert "Bot Press" not in device.state


def test_govee_advertisement_decode() -> None:
    manager, device = _manager(
        _raw_spec(
            [],
            [
                {"platform": "sensor", "name": "Temperature", "device_class": "temperature"},
                {"platform": "sensor", "name": "Humidity", "device_class": "humidity"},
                {"platform": "sensor", "name": "Battery", "device_class": "battery"},
            ],
            {"H5075_Advertisement": {"fields": []}},
        )
    )
    service_info = SimpleNamespace(
        manufacturer_data={0xEC88: bytes.fromhex("00 04 18 87 61 00")},
        service_data={},
    )

    manager._decode_advertisement(device, service_info)

    assert device.state["Temperature"]["value"] == 26.8
    assert device.state["Humidity"]["value"] == 42.3
    assert device.state["Battery"]["value"] == 97


def test_govee_advertisement_rejects_other_company_ids() -> None:
    manager, device = _manager(
        _raw_spec(
            [],
            [{"platform": "sensor", "name": "Temperature"}],
            {"H5075_Advertisement": {"fields": []}},
        )
    )
    service_info = SimpleNamespace(
        manufacturer_data={0xFFFF: bytes.fromhex("00 04 18 87 61 00")},
        service_data={},
    )

    manager._decode_advertisement(device, service_info)

    assert device.state == {}


def test_live_advertisement_callback_decodes_and_recovers_device(monkeypatch) -> None:
    raw = _raw_spec(
        [],
        [{"platform": "sensor", "name": "Temperature", "device_class": "temperature"}],
        {"H5075_Advertisement": {"fields": []}},
    )
    raw["device"]["identification"] = {"local_name_prefix": "Govee"}
    manager, device = _manager(raw)
    track_unavailable = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(
        "custom_components.liberated_bread.ble.manager.bluetooth.async_track_unavailable",
        track_unavailable,
    )
    service_info = SimpleNamespace(
        address=device.address,
        name="Govee_H5075",
        service_uuids=[],
        manufacturer_data={0xEC88: bytes.fromhex("00 04 18 87 61 00")},
        service_data={},
    )
    device.available = False
    device.last_error = "failed write"
    device.service_info = None

    manager._advertisement_callback(service_info, BluetoothChange.ADVERTISEMENT)

    assert device.service_info is service_info
    assert device.available is True
    assert device.last_error is None
    assert device.state["Temperature"]["value"] == 26.8
    track_unavailable.assert_called_once_with(
        manager.hass, manager._unavailable_callback, device.address, False
    )

    manager._unavailable_callback(service_info)
    assert device.service_info is None
    assert device.available is False

    manager._advertisement_callback(service_info, BluetoothChange.ADVERTISEMENT)
    assert device.available is True
    assert device.state["Temperature"]["value"] == 26.8
    track_unavailable.assert_called_once()


@pytest.mark.asyncio
async def test_start_and_stop_manage_unavailable_tracking(monkeypatch) -> None:
    manager, device = _manager(_raw_spec([], []))
    unregister_advertisements = MagicMock()
    unregister_unavailable = MagicMock()
    track_unavailable = MagicMock(return_value=unregister_unavailable)
    monkeypatch.setattr(
        "custom_components.liberated_bread.ble.manager.bluetooth.async_register_callback",
        MagicMock(return_value=unregister_advertisements),
    )
    monkeypatch.setattr(
        "custom_components.liberated_bread.ble.manager.bluetooth.async_discovered_service_info",
        MagicMock(return_value=[]),
    )
    monkeypatch.setattr(
        "custom_components.liberated_bread.ble.manager.bluetooth.async_track_unavailable",
        track_unavailable,
    )

    await manager.async_start()
    await manager.async_stop()

    track_unavailable.assert_called_once_with(
        manager.hass, manager._unavailable_callback, device.address, True
    )
    unregister_advertisements.assert_called_once_with()
    unregister_unavailable.assert_called_once_with()
    assert manager._unavailable_unsubs == {}


def test_bthome_advertisement_uses_canonical_service_uuid() -> None:
    manager, device = _manager(
        _raw_spec(
            [],
            [
                {"platform": "sensor", "name": "Temperature"},
                {"platform": "sensor", "name": "Humidity"},
                {"platform": "sensor", "name": "Battery"},
            ],
            {"BTHome_v2": {"fields": []}},
        )
    )
    service_info = SimpleNamespace(
        manufacturer_data={},
        service_data={
            "0000fcd2-0000-1000-8000-00805f9b34fb": bytes.fromhex(
                "40 00 42 01 5c 02 4d 09 03 69 17"
            )
        },
    )

    manager._decode_advertisement(device, service_info)

    assert device.state["Temperature"]["value"] == 23.81
    assert device.state["Humidity"]["value"] == 59.93
    assert device.state["Battery"]["value"] == 92


def test_characteristic_without_format_decodes_single_byte() -> None:
    uuid = "00002a19-0000-1000-8000-00805f9b34fb"
    manager, device = _manager(
        _raw_spec(
            [
                {
                    "uuid": "0000180f-0000-1000-8000-00805f9b34fb",
                    "name": "Battery",
                    "characteristics": [
                        {"uuid": uuid, "name": "Battery Level", "properties": ["read"]}
                    ],
                }
            ],
            [{"platform": "sensor", "name": "Battery", "state_characteristic": uuid}],
        )
    )

    manager._decode_into_state(device, uuid, b"\x50")

    assert device.state["Battery"]["value"] == 80


@pytest.mark.asyncio
async def test_update_reads_opted_in_characteristics_once_and_disconnects() -> None:
    bound_uuid = "00002a6e-0000-1000-8000-00805f9b34fb"
    unbound_uuid = "00002a6f-0000-1000-8000-00805f9b34fb"
    raw = _raw_spec(
        _readable_service(bound_uuid, unbound_uuid),
        [
            {"platform": "sensor", "name": "Temperature", "state_characteristic": bound_uuid},
            {
                "platform": "sensor",
                "name": "Temperature Copy",
                "state_characteristic": bound_uuid,
            },
        ],
    )
    raw["gatt_poll"] = True
    manager, _device = _manager(raw)
    client = MagicMock()
    client.read_gatt_char = AsyncMock(return_value=b"\x50")
    manager._client_for_operation = AsyncMock(return_value=(client, True))
    manager._disconnect_unlocked = AsyncMock()

    await manager._async_update_data()
    await manager._async_update_data()

    manager._client_for_operation.assert_awaited_once()
    client.read_gatt_char.assert_awaited_once_with(bound_uuid)
    manager._disconnect_unlocked.assert_awaited_once_with("AA:BB")


@pytest.mark.asyncio
async def test_update_does_not_poll_specs_without_explicit_opt_in() -> None:
    bound_uuid = "00002a6e-0000-1000-8000-00805f9b34fb"
    manager, _device = _manager(
        _raw_spec(
            _readable_service(bound_uuid),
            [{"platform": "sensor", "name": "Temperature", "state_characteristic": bound_uuid}],
        )
    )
    manager._client_for_operation = AsyncMock()

    await manager._async_update_data()

    manager._client_for_operation.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_poll_marks_device_unavailable() -> None:
    bound_uuid = "00002a6e-0000-1000-8000-00805f9b34fb"
    raw = _raw_spec(
        _readable_service(bound_uuid),
        [{"platform": "sensor", "name": "Temperature", "state_characteristic": bound_uuid}],
    )
    raw["gatt_poll"] = True
    manager, device = _manager(raw)
    client = MagicMock()
    client.read_gatt_char = AsyncMock(side_effect=TimeoutError("unreachable"))
    manager._client_for_operation = AsyncMock(return_value=(client, True))
    manager._disconnect_unlocked = AsyncMock()

    await manager._async_update_data()

    assert device.available is False
    assert "unreachable" in device.last_error
    manager._disconnect_unlocked.assert_awaited_once_with("AA:BB")


@pytest.mark.asyncio
async def test_notification_failure_does_not_abort_other_subscriptions() -> None:
    first_uuid = "00002a6e-0000-1000-8000-00805f9b34fb"
    second_uuid = "00002a6f-0000-1000-8000-00805f9b34fb"
    manager, device = _manager(
        _raw_spec(_readable_service(first_uuid, second_uuid, notify=True), [])
    )
    client = MagicMock()
    client.services = None

    async def _start_notify(uuid, _handler):
        if uuid == first_uuid:
            raise RuntimeError("unsupported")

    client.start_notify = AsyncMock(side_effect=_start_notify)
    client.stop_notify = AsyncMock()
    manager._clients[device.address] = client

    await manager._subscribe_notifications(device, client)

    assert (device.address, first_uuid) not in manager._notification_unsubs
    assert (device.address, second_uuid) in manager._notification_unsubs
    assert manager._clients[device.address] is client


@pytest.mark.asyncio
async def test_unexpected_disconnect_clears_subscriptions_for_reconnect() -> None:
    uuid = "00002a6e-0000-1000-8000-00805f9b34fb"
    manager, device = _manager(_raw_spec(_readable_service(uuid, notify=True), []))
    client = MagicMock()
    client.services = None
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()
    manager._clients[device.address] = client
    await manager._subscribe_notifications(device, client)
    assert manager._notification_unsubs

    manager._handle_unexpected_disconnect(device.address, client)

    assert manager._notification_unsubs == {}
    assert manager._clients == {}
    assert device.available is False

    await manager._subscribe_notifications(device, client)
    assert (device.address, uuid) in manager._notification_unsubs
    assert client.start_notify.await_count == 2


@pytest.mark.asyncio
async def test_notifications_skip_characteristics_absent_from_variant_gatt_table() -> None:
    first_uuid = "00002a6e-0000-1000-8000-00805f9b34fb"
    second_uuid = "00002a6f-0000-1000-8000-00805f9b34fb"
    manager, device = _manager(
        _raw_spec(_readable_service(first_uuid, second_uuid, notify=True), [])
    )
    client = MagicMock()
    client.services.get_characteristic.side_effect = lambda uuid: (
        None if uuid == first_uuid else object()
    )
    client.start_notify = AsyncMock()
    client.stop_notify = AsyncMock()

    await manager._subscribe_notifications(device, client)

    client.start_notify.assert_awaited_once()
    assert client.start_notify.await_args.args[0] == second_uuid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spec_name", "command"),
    [
        ("Ember Mug", "set_target_temp"),
        ("Ember Mug", "set_target_temp_off"),
        ("HOTWIRED 12V Bluetooth Heated Gear", "set_heat"),
        ("Govee H5080 Smart Plug", "turn_on"),
        ("iBBQ / Inkbird BLE Meat Thermometer", "set_target_temp"),
    ],
)
async def test_hazardous_commands_are_denied(
    bundled_specs, spec_name: str, command: str
) -> None:
    manager, _device = _manager(bundled_specs[spec_name])

    with pytest.raises(ValueError, match="disabled for safety"):
        await manager.write_command("AA:BB", None, None, command)


def test_short_service_uuid_matching_is_exact() -> None:
    canonical = "0000fcd2-0000-1000-8000-00805f9b34fb"
    assert _service_uuid_matches(canonical, "fcd2")
    assert _service_uuid_matches("fcd2", "fcd2")
    assert not _service_uuid_matches("1234fcd2", "fcd2")
    assert not _service_uuid_matches(canonical + "abcd", "fcd2")



@pytest.mark.asyncio
async def test_idle_disconnect_uses_hass_background_task(monkeypatch) -> None:
    manager, device = _manager(_raw_spec([], []))
    manager.disconnect = AsyncMock()
    loop = MagicMock()
    timer = MagicMock()
    loop.call_later.return_value = timer
    monkeypatch.setattr(
        "custom_components.liberated_bread.ble.manager.asyncio.get_running_loop",
        lambda: loop,
    )
    background_tasks = []

    def _background_task(coroutine, name):
        background_tasks.append((coroutine, name))
        return MagicMock()

    manager.hass.async_create_background_task.side_effect = _background_task

    manager._schedule_idle_disconnect(device.address)
    loop.call_later.call_args.args[1]()

    assert len(background_tasks) == 1
    coroutine, name = background_tasks[0]
    assert device.address in name
    manager.disconnect.assert_called_once_with(device.address)
    coroutine.close()
