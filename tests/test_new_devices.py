"""Tests for notification-only devices, encoder auto fields and newly bundled specs."""

from __future__ import annotations

import asyncio
import importlib
import re
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bleak.exc import BleakError
from test_ble_manager import _manager

from custom_components.liberated_bread.ble.manager import (
    LiberatedBreadDevice,
    LiberatedBreadManager,
    has_working_entities,
    is_broadcast_only,
)
from custom_components.liberated_bread.ble.scanner import service_info_matches_spec
from custom_components.liberated_bread.codec.decoder import decode_fields
from custom_components.liberated_bread.codec.encoder import encode_command
from custom_components.liberated_bread.entities.binary_sensor import (
    LiberatedBreadBinarySensorEntity,
)
from custom_components.liberated_bread.entities.button import (
    LiberatedBreadButtonEntity,
    async_setup_entry_entities,
)
from custom_components.liberated_bread.entities.light import LiberatedBreadLightEntity
from custom_components.liberated_bread.entities.number import LiberatedBreadNumberEntity
from custom_components.liberated_bread.entities.select import LiberatedBreadSelectEntity
from custom_components.liberated_bread.spec import loader
from custom_components.liberated_bread.spec.loader import load_specs
from custom_components.liberated_bread.spec.models import Command, DeviceSpec, FormatField
from custom_components.liberated_bread.wifi import discovery as wifi_discovery
from custom_components.liberated_bread.wifi.http_client import (
    CommandRefusedError,
    LiberatedBreadHttpClient,
)
from custom_components.liberated_bread.wifi.manager import LiberatedBreadWifiManager

PM5 = "Concept2 Performance Monitor 5 (PM5)"
SHT31 = "Sensirion SHT31 Smart Gadget (Smart Humigadget)"
SLEEPBUDS = "Bose Sleepbuds II"
SPECTRA = "EmazingLights Spectra Smart Hub"
RGBIC = "Govee RGBIC / DreamColor Lights (segmented)"
FAIRY = "Hello Fairy Fairy/Curtain/Tree Lights"
BOOSTED = "Boosted boards (2nd/3rd gen) and Boosted Rev — app BLE profile"
AUDIO_UUID = "1cbd5f8f-6c18-4309-9354-703e7d42a74e"


@pytest.fixture(scope="module")
def specs() -> dict[str, DeviceSpec]:
    return load_specs()


def _entity(cls, spec: DeviceSpec, name: str, manager=None):
    entity_def = next(item for item in spec.entities if item.name == name)
    manager = manager or MagicMock()
    manager.write_command = AsyncMock()
    entity = cls("AA:BB", spec.device.name, spec, entity_def, manager)
    entity.async_write_ha_state = MagicMock()
    return entity, manager.write_command


def _sent(spec: DeviceSpec, write: AsyncMock, index: int = 0) -> bytes:
    """Encode what an entity asked the manager to send."""
    name, params = write.await_args_list[index].args[3:5]
    return encode_command(spec.find_command(name)[2], params)


def _command(auto: str, template: list, value_type: str = "uint8", **extra) -> Command:
    return Command.from_dict(
        {"template": template, "parameters": {"c": {"type": value_type, "auto": auto, **extra}}}
    )


# --- encoder ---------------------------------------------------------------


def test_checksum_roles_match_known_vectors() -> None:
    digits = list(b"123456789")
    whole = {"checksum_start": 0}
    # Published check values for CRC-8/SMBUS and CRC-16/MODBUS.
    assert encode_command(_command("crc8", [*digits, "{c}"], **whole))[-1] == 0xF4
    assert encode_command(_command("crc16_modbus", [*digits, "{c}"], "uint16", **whole))[
        -2:
    ] == bytes([0x37, 0x4B])
    assert encode_command(_command("xor_checksum", [0x33, 1, 1, "{c}"], **whole))[-1] == 0x33
    # The span starts at byte 1 unless the spec says otherwise.
    assert encode_command(_command("checksum", [0xF7, 1, 2, "{c}"]))[-1] == 3
    assert encode_command(_command("checksum", [0xF7, 1, 2, "{c}"], checksum_xor=0x5A))[
        -1
    ] == 3 ^ 0x5A
    assert (
        encode_command(
            _command("subtract_checksum", [1, 2, "{c}"], checksum_xor=0x5A, **whole)
        )[-1]
        == 0x57
    )


def test_length_and_sequence_are_filled_before_the_checksum() -> None:
    command = Command.from_dict(
        {
            "template": ["{sn}", "{len}", 7, "{sum}"],
            "parameters": {
                "sn": {"type": "uint16", "endianness": "big", "auto": "sequence"},
                "len": {"type": "uint8", "auto": "packet_length"},
                "sum": {"type": "uint8", "auto": "checksum", "checksum_start": 0},
            },
        }
    )
    assert encode_command(command, {}, 0x0102) == bytes([1, 2, 5, 7, 15])
    assert encode_command(command, {}, 0x10000)[:2] == b"\x00\x00"


def test_unknown_auto_role_blocks_only_that_command() -> None:
    with pytest.raises(ValueError, match="crc32_bzip2"):
        encode_command(_command("crc32_bzip2", [1, "{c}"], "uint32"))


def test_declared_range_is_enforced(specs) -> None:
    volume = specs[SLEEPBUDS].find_command("set_volume")[2]
    with pytest.raises(ValueError, match="outside range"):
        encode_command(volume, {"volume": 101, "file_id": 20000})


def test_wide_and_float_scalars_decode() -> None:
    fields = [
        FormatField.from_dict({"offset": 0, "length": 3, "name": "wide", "type": "uint24"}),
        FormatField.from_dict({"offset": 3, "length": 4, "name": "real", "type": "float32"}),
    ]
    assert decode_fields(b"\x01\x02\x03" + struct.pack("<f", 21.5), fields) == {
        "wide": 0x030201,
        "real": 21.5,
    }
    # NaN is how a sensor says "no reading"; Home Assistant rejects it as a state.
    assert decode_fields(b"\x01\x02\x03" + struct.pack("<f", float("nan")), fields) == {
        "wide": 0x030201
    }


# --- matching and gating -----------------------------------------------------


@pytest.mark.parametrize(
    ("spec_name", "advertised", "expected"),
    [
        (SLEEPBUDS, "Sleepbuds left", True),
        (SHT31, "Smart Humigadget", True),
        (SHT31, "Smart Humigadget 2", False),  # exact names, not prefixes
        (SPECTRA, "anything", False),
    ],
)
def test_name_aliases(specs, spec_name, advertised, expected) -> None:
    info = SimpleNamespace(name=advertised, service_uuids=[])
    assert service_info_matches_spec(info, specs[spec_name]) is expected


def test_identify_only_specs_get_no_entities() -> None:
    raw = {
        "device": {
            "name": "Switch",
            "manufacturer": "Maker",
            "manufacturer_status": "active",
            "protocol": "wifi",
            "integration": "identify_only",
        },
        "entities": [{"platform": "switch", "name": "Port"}],
    }
    assert DeviceSpec.from_dict(raw).entities == []


def test_deferred_commands_stay_blocked(specs) -> None:
    board = specs[BOOSTED]
    lights = next(entity for entity in board.entities if entity.name == "Lights")
    assert lights.commands == {} and lights.command_values == {}
    for spec_name, command in (
        (BOOSTED, "set_lights_power"),
        (SLEEPBUDS, "phone_free_on"),
        (SLEEPBUDS, "activate_firmware"),
        (FAIRY, "ota_enter"),
        (RGBIC, "telink_ota_start"),
    ):
        assert specs[spec_name].find_command(command)[2] is not None
        assert command in specs[spec_name].extensions["hazardous_commands"]


def test_hand_picked_device_is_managed_without_a_matcher(specs) -> None:
    manager, device = _manager(specs[SPECTRA])
    manager._track_unavailable = MagicMock()
    info = SimpleNamespace(
        address=device.address,
        name="renamed",
        service_uuids=[],
        manufacturer_data={},
        service_data={},
    )
    device.service_info = None
    manager._handle_service_info(info)
    assert device.service_info is None

    manager.selected_addresses = {device.address}
    manager._handle_service_info(info)
    assert manager.devices[device.address].service_info is info


# --- notification lifecycle --------------------------------------------------


def _pm5(specs) -> tuple:
    manager, device = _manager(specs[PM5])
    client = MagicMock(is_connected=True)
    client.start_notify = AsyncMock()
    client.disconnect = AsyncMock()

    async def connect(target: LiberatedBreadDevice, subscribe: bool):
        manager._clients[target.address] = client
        if subscribe:
            await manager._subscribe_notifications(target, client)
        return client

    manager._connect_unlocked = AsyncMock(side_effect=connect)
    return manager, device, client


@pytest.mark.asyncio
async def test_notify_only_device_is_subscribed_once_and_decodes(specs) -> None:
    manager, device, client = _pm5(specs)

    await manager._async_update_data()
    await manager._async_update_data()

    manager._connect_unlocked.assert_awaited_once()
    handlers = {call.args[0]: call.args[1] for call in client.start_notify.await_args_list}
    assert len(handlers) == client.start_notify.await_count
    handlers["ce060031-43e5-11e4-916c-0800200c9a66"](
        0, bytearray(3) + (12345).to_bytes(3, "little") + bytearray(13)
    )
    handlers["ce060032-43e5-11e4-916c-0800200c9a66"](0, bytearray([0] * 5 + [28] + [0] * 11))
    assert device.state["Distance"]["value"] == 1234.5
    assert device.state["Stroke Rate"]["value"] == 28


@pytest.mark.asyncio
async def test_failed_subscription_backs_off_then_recovers(specs) -> None:
    manager, device, client = _pm5(specs)
    client.start_notify.side_effect = BleakError("refused")

    await manager._async_update_data()
    await manager._async_update_data()

    manager._connect_unlocked.assert_awaited_once()
    client.disconnect.assert_awaited_once()
    assert device.available is False

    device.next_connect = 0.0
    client.start_notify.side_effect = None
    await manager._async_update_data()
    assert device.available is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("spec_name", "retried"), [(SLEEPBUDS, True), (FAIRY, False)])
async def test_write_type_fallback_is_opt_in(specs, spec_name, retried) -> None:
    manager, device = _manager(specs[spec_name])
    client = MagicMock(is_connected=True)
    client.write_gatt_char = AsyncMock(side_effect=[BleakError("0x42"), None])
    manager._client_for_operation = AsyncMock(return_value=(client, True))
    manager._schedule_idle_disconnect = MagicMock()
    command = "stop" if spec_name == SLEEPBUDS else "power_on"

    if retried:
        await manager.write_command(device.address, None, None, command)
        assert [c.kwargs["response"] for c in client.write_gatt_char.await_args_list] == [
            True,
            False,
        ]
    else:
        with pytest.raises(BleakError):
            await manager.write_command(device.address, None, None, command)
        assert client.write_gatt_char.await_count == 1


# --- entities ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_sleepbuds_entities(specs) -> None:
    spec = specs[SLEEPBUDS]
    manager, device = _manager(spec)
    raw = bytes([1, 40]) + (20000).to_bytes(2, "little") + bytes(8)
    manager._decode_into_state(device, AUDIO_UUID, raw)

    sound, write = _entity(LiberatedBreadSelectEntity, spec, "Sound", manager)
    assert sound.current_option == "Rinse"
    await sound.async_select_option("Shower")
    assert _sent(spec, write)[:4] == bytes([1, 50]) + (43402).to_bytes(2, "little")

    # Changing the volume has to restate the sound that is already playing.
    volume, write = _entity(LiberatedBreadNumberEntity, spec, "Volume", manager)
    assert (volume.native_value, volume.native_max_value) == (40, 100)
    await volume.async_set_native_value(25)
    assert _sent(spec, write)[:4] == bytes([1, 25]) + (20000).to_bytes(2, "little")

    stop, write = _entity(LiberatedBreadButtonEntity, spec, "Stop", manager)
    await stop.async_press()
    assert _sent(spec, write)[0] == 0

    phone_free = next(item for item in spec.entities if item.name == "Phone-Free Mode")
    assert phone_free.platform == "binary_sensor" and phone_free.commands == {}
    playing, _ = _entity(LiberatedBreadBinarySensorEntity, spec, "Playing", manager)
    assert playing.is_on is True


@pytest.mark.asyncio
async def test_button_platform_creates_buttons(specs) -> None:
    manager, _ = _manager(specs[SLEEPBUDS])
    added: list = []
    await async_setup_entry_entities(manager, added.extend)
    assert [entity.name for entity in added] == ["Stop"]


@pytest.mark.asyncio
async def test_govee_colour_and_temperature_frames(specs) -> None:
    spec = specs[RGBIC]
    light, write = _entity(LiberatedBreadLightEntity, spec, "Light")

    await light.async_turn_on(rgb_color=(255, 0, 16))
    frame = _sent(spec, write)
    assert len(frame) == 20 and frame[:7] == bytes([0x33, 5, 0x15, 1, 255, 0, 16])
    assert frame[-1] == 0x33 ^ 5 ^ 0x15 ^ 1 ^ 255 ^ 16  # the two 0xFF fillers cancel

    write.reset_mock()
    await light.async_turn_on(color_temp_kelvin=4000)
    assert _sent(spec, write)[:6] == bytes([0x33, 5, 0x15, 4, 0x0F, 0xA0])
    assert light.color_temp_kelvin == 4000

    write.reset_mock()
    await light.async_turn_on(brightness=1)
    assert _sent(spec, write)[2] == 1  # dimmest, not off


@pytest.mark.asyncio
async def test_hello_fairy_takes_hsv(specs) -> None:
    spec = specs[FAIRY]
    light, write = _entity(LiberatedBreadLightEntity, spec, "Fairy Lights")

    await light.async_turn_on(rgb_color=(0, 0, 255))
    frame = _sent(spec, write)
    assert frame[:10] == bytes([0xAA, 3, 7, 1]) + struct.pack(">HHH", 240, 1000, 1000)
    assert frame[-1] == sum(frame[:-1]) & 0xFF

    # No separate brightness command: the last colour is resent, dimmer.
    write.reset_mock()
    await light.async_turn_on(brightness=51)
    assert _sent(spec, write)[4:10] == struct.pack(">HHH", 240, 1000, 200)


@pytest.mark.asyncio
async def test_every_bundled_ble_entity_can_be_built(specs) -> None:
    """One malformed declaration would otherwise take down its whole platform."""
    built = 0
    for spec in specs.values():
        if spec.device.protocol != "ble":
            continue
        manager, _ = _manager(spec)
        for platform in (
            "binary_sensor", "button", "climate", "light", "number", "select", "sensor", "switch"
        ):
            module = importlib.import_module(
                f"custom_components.liberated_bread.entities.{platform}"
            )
            added: list = []
            await module.async_setup_entry_entities(manager, added.extend)
            built += len(added)
        for entity in spec.entities:
            on_value = entity.state_mapping.get("on_value", 1)
            assert isinstance(on_value, int), (spec.device.name, entity.name, on_value)
    assert built > 200


# --- polling, placeholders and Wi-Fi commands --------------------------------


def test_placeholder_values_decode_as_no_reading() -> None:
    field = FormatField.from_dict(
        {
            "offset": 0,
            "length": 2,
            "name": "co2",
            "type": "uint16",
            "scale": 0.1,
            "no_reading": {"values": {65535: "not fitted"}, "bits": {"0x8000": "calibrating"}},
        }
    )
    assert decode_fields(b"\xff\xff", [field]) == {"co2": None}
    assert decode_fields(b"\x01\x80", [field]) == {"co2": None}
    assert decode_fields(b"\x64\x00", [field]) == {"co2": 10.0}


@pytest.mark.asyncio
async def test_poll_interval_backoff_and_advertised_readings(specs) -> None:
    manager, device = _manager(specs["Xiaomi Mi Flora Plant Sensor"])
    manager._refresh_characteristics = AsyncMock()
    await manager._refresh_device(device)
    assert manager._refresh_characteristics.await_count == 1

    # Read ten minutes ago: a 20 minute interval is not up yet.
    for characteristic in manager._readable_bound_characteristics(device):
        manager._last_read[(device.address, characteristic.uuid)] = time.monotonic() - 600
    await manager._refresh_device(device)
    assert manager._refresh_characteristics.await_count == 1

    manager._last_read.clear()
    manager._refresh_characteristics.side_effect = BleakError("busy")
    await manager._refresh_device(device)
    await manager._refresh_device(device)
    assert manager._refresh_characteristics.await_count == 2

    # A device that broadcasts its readings is not connected to at all.
    device.next_connect = 0.0
    device.last_advertised = time.monotonic()
    await manager._refresh_device(device)
    assert manager._refresh_characteristics.await_count == 2


def test_only_harmless_devices_are_polled(specs) -> None:
    polled = {
        name for name, spec in specs.items() if spec.extensions.get("gatt_poll")
    }
    assert len(polled) == 8
    assert BOOSTED not in polled
    ride_mode = [e for e in specs[BOOSTED].entities if e.name == "Ride Mode"]
    assert ride_mode and all(e.platform == "sensor" and not e.commands for e in ride_mode)


@pytest.mark.asyncio
async def test_refused_wifi_command_keeps_the_device_available(specs) -> None:
    manager = object.__new__(LiberatedBreadWifiManager)
    manager.spec = specs["Roku External Control Protocol"]
    manager.device_id = "tv"
    manager._uses_soap = False
    manager.rediscover = AsyncMock()
    response = MagicMock(status=403)
    response.text = AsyncMock(return_value="ECP command not allowed in Limited mode.")
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.request.return_value = context
    manager.client = LiberatedBreadHttpClient("192.0.2.1", 8060, MagicMock(), session)
    power = next(e for e in manager.spec.entities if e.platform == "switch")

    with pytest.raises(CommandRefusedError, match="Limited mode"):
        await manager.execute_command(power, "turn_off")

    assert session.request.call_args.args == (
        "POST",
        "http://192.0.2.1:8060/keypress/PowerOff",
    )
    assert manager._available is True
    manager.rediscover.assert_not_awaited()


def test_bundled_specs_do_not_name_a_private_network() -> None:
    """Upstream scrubs captures of real homes; a stale copy would undo that."""
    root = Path(loader.__file__).parents[1] / "protocol_specs/device-specs"
    leaked = [
        path.name for path in root.rglob("*.yaml") if re.search(r"\b10\.69\.\d", path.read_text())
    ]
    assert leaked == []


@pytest.mark.asyncio
async def test_roku_identity_comes_from_its_query_document(specs, monkeypatch) -> None:
    discovery = specs["Roku External Control Protocol"].device.discovery
    method = next(item for item in discovery.methods if item.type == "ssdp")
    assert method.extensions["query_path"] == "/query/device-info"
    fetched = []

    async def fetch(location: str) -> str:
        fetched.append(location)
        return (
            "<device-info><serial-number>SN1</serial-number><device-id>ID1</device-id>"
            "<user-device-name>Den</user-device-name><model-name>50S525</model-name>"
            "</device-info>"
        )

    monkeypatch.setattr(wifi_discovery, "_fetch_location_xml", fetch)
    replies = [
        b"HTTP/1.1 200 OK\r\nST: roku:ecp\r\nUSN: uuid:a\r\nLOCATION: http://192.0.2.1:8060/\r\n",
        b"HTTP/1.1 200 OK\r\nST: upnp:rootdevice\r\nUSN: b\r\nLOCATION: http://192.0.2.9/\r\n",
    ]

    async def receive(_sock, _size):
        if replies:
            return replies.pop(0), ("192.0.2.1", 1900)
        raise TimeoutError

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "sock_sendto", AsyncMock(), raising=False)
    monkeypatch.setattr(loop, "sock_recvfrom", receive, raising=False)
    monkeypatch.setattr(wifi_discovery.socket, "socket", MagicMock())

    (tv,) = await wifi_discovery.SSDPScanner(discovery).discover(method, 1)

    assert fetched == ["http://192.0.2.1:8060/query/device-info"]
    assert (tv.display_name, tv.host, tv.port) == ("Den", "192.0.2.1", 8060)
    assert tv.identity == {"serial": "SN1", "device_id": "ID1"}


# --- broadcast-only sensors --------------------------------------------------


def _broadcast(manufacturer_data=None, service_data=None) -> SimpleNamespace:
    return SimpleNamespace(
        address="AA:BB",
        name="Tag",
        manufacturer_data=manufacturer_data or {},
        service_data=service_data or {},
        service_uuids=[],
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # Ruuvi's published valid-data vector for format 5.
        (
            "0512fc5394c37c0004fffc040cac364200cdcbb8334c884f",
            {"temperature": 24.3, "humidity": 53.49, "pressure": 100044, "battery_voltage": 2977},
        ),
        # Ruuvi's published invalid-data vector for format 5.
        (
            "058000ffffffff800080008000ffffffffffffffffffffff",
            {"temperature": None, "humidity": None, "pressure": None, "battery_voltage": None},
        ),
        # The format 3 example quoted in the spec, then its negative temperature.
        (
            "03291a1ece1efc18f94202ca0b53",
            {"temperature": 26.3, "humidity": 20.5, "pressure": 102766, "battery_voltage": 2899},
        ),
        (
            "03298145ce1efc18f94202ca0b53",
            {"temperature": -1.69, "humidity": 20.5, "pressure": 102766, "battery_voltage": 2899},
        ),
    ],
)
def test_ruuvi_broadcasts_reach_the_sensors(specs, payload, expected) -> None:
    manager, device = _manager(specs["RuuviTag Environmental Sensor"])
    manager._decode_advertisement(device, _broadcast({0x0499: bytes.fromhex(payload)}))
    assert {
        name.lower().replace(" ", "_"): state["value"] for name, state in device.state.items()
    } == expected


def test_ruuvi_ignores_other_companies(specs) -> None:
    manager, device = _manager(specs["RuuviTag Environmental Sensor"])
    raw = bytes.fromhex("03291a1ece1efc18f94202ca0b53")
    manager._decode_advertisement(device, _broadcast({0x004C: raw}))
    assert device.state == {}


def test_xiaomi_battery_comes_from_the_broadcast(specs) -> None:
    manager, device = _manager(specs["Xiaomi Mijia LYWSD03MMC Thermometer/Hygrometer"])
    raw = bytes.fromhex("a4c138000001") + struct.pack(">hBBHB", 215, 48, 87, 2950, 1)
    uuid = "0000181a-0000-1000-8000-00805f9b34fb"
    manager._decode_advertisement(device, _broadcast(service_data={uuid: raw}))
    assert device.state["Temperature"]["value"] == 21.5
    assert device.state["Battery"]["value"] == 87


@pytest.mark.asyncio
async def test_frequent_broadcasts_do_not_postpone_polling(hass, specs) -> None:
    manager = LiberatedBreadManager(hass, specs)
    unsub = manager.async_add_listener(lambda: None)
    try:
        scheduled = manager._unsub_refresh
        assert scheduled is not None
        for _ in range(3):
            manager._async_publish_state()
        assert manager._unsub_refresh is scheduled
    finally:
        unsub()


def test_setup_leaves_out_sensors_nothing_can_fill(specs) -> None:
    withheld = {
        name
        for name, spec in specs.items()
        if spec.device.protocol == "ble" and not has_working_entities(spec)
    }
    assert "Aranet4 CO2 Sensor (and Aranet2 / Radiation / Radon family)" in withheld
    assert "Victron Energy Instant Readout (BLE broadcast)" in withheld
    assert withheld.isdisjoint(
        {
            "RuuviTag Environmental Sensor",
            "Govee H5075 Thermometer/Hygrometer",
            "b-parasite Soil Moisture Sensor",
            "Xiaomi Mijia LYWSD03MMC Thermometer/Hygrometer",
        }
    )
    assert is_broadcast_only(specs["RuuviTag Environmental Sensor"])
    assert not is_broadcast_only(specs["Xiaomi Mijia LYWSD03MMC Thermometer/Hygrometer"])
