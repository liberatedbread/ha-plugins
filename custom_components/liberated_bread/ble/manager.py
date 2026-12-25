"""Central BLE manager for Liberated Bread devices."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import yaml
from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo as HADeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from ..codec.crypto import encrypt_aes_128_ecb
from ..codec.decoder import (
    can_decode_payload_format,
    decode_fields,
    decode_payload_format,
)
from ..codec.encoder import encode_command
from ..const import DOMAIN
from ..spec.models import Characteristic, DeviceSpec, EntityDef
from .scanner import service_info_matches_spec

_LOGGER = logging.getLogger(__name__)
_READ_INTERVAL_SECONDS = 15.0
_CONNECTION_TIMEOUT_SECONDS = 10.0
_DEVICE_REFRESH_TIMEOUT_SECONDS = 20.0
_OPERATION_TIMEOUT_SECONDS = 30.0
_IDLE_DISCONNECT_SECONDS = 60.0
_CONNECT_ATTEMPTS = 3
_CONNECT_RETRY_SECONDS = 60.0
_ADVERTISED_STATE_FRESH_SECONDS = 900.0


@dataclass
class LiberatedBreadDevice:
    """A discovered BLE device and its decoded state."""

    address: str
    name: str
    spec: DeviceSpec
    service_info: BluetoothServiceInfoBleak | None = None
    state: dict[str, Any] = field(default_factory=dict)
    available: bool = True
    last_error: str | None = None
    sequence: int = 0
    next_connect: float = 0.0
    last_advertised: float | None = None


class LiberatedBreadManager(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Manage discovery, connections, commands, and decoded BLE state."""

    def __init__(
        self,
        hass: HomeAssistant,
        specs: dict[str, DeviceSpec],
        selected_addresses: set[str] | None = None,
        selected_spec_name: str | None = None,
        aes_keys: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Liberated Bread",
            update_interval=timedelta(seconds=15),
        )
        self.specs = specs
        self.selected_addresses = selected_addresses or set()
        self.selected_spec_name = selected_spec_name
        self.aes_keys = aes_keys or {}
        self.devices: dict[str, LiberatedBreadDevice] = {}
        self._entities_by_state_char: dict[str, dict[str, list[str]]] = {}
        self._clients: dict[str, BleakClient] = {}
        self._unsub: CALLBACK_TYPE | None = None
        self._unavailable_unsubs: dict[str, CALLBACK_TYPE] = {}
        self._notification_unsubs: dict[tuple[str, str], Callable[[], Any]] = {}
        self._connection_locks: dict[str, asyncio.Lock] = {}
        self._idle_disconnects: dict[str, asyncio.TimerHandle] = {}
        self._last_read: dict[tuple[str, str], float] = {}
        if selected_spec_name and selected_spec_name in specs:
            spec = specs[selected_spec_name]
            for address in self.selected_addresses:
                self.devices[address] = LiberatedBreadDevice(address, spec.device.name, spec)
                self._index_state_entities(address, spec)

    async def async_start(self) -> None:
        """Start receiving BLE advertisements."""
        if self._unsub is not None:
            return
        self._unsub = bluetooth.async_register_callback(
            self.hass,
            self._advertisement_callback,
            {"connectable": self._needs_connectable},
            BluetoothScanningMode.ACTIVE,
        )
        for service_info in bluetooth.async_discovered_service_info(
            self.hass, self._needs_connectable
        ):
            self._handle_service_info(service_info)
        for address in self.devices:
            self._track_unavailable(address)

    async def async_stop(self) -> None:
        """Stop discovery and disconnect active clients."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        for unsub in self._unavailable_unsubs.values():
            unsub()
        self._unavailable_unsubs.clear()
        for timer in self._idle_disconnects.values():
            timer.cancel()
        self._idle_disconnects.clear()
        await asyncio.gather(
            *(self.disconnect(address) for address in list(self._clients)),
            return_exceptions=True,
        )

    @callback
    def _advertisement_callback(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        self._handle_service_info(service_info)

    @callback
    def _unavailable_callback(self, service_info: BluetoothServiceInfoBleak) -> None:
        device = self.devices.get(service_info.address)
        if device is not None:
            device.service_info = None
            self._mark_failure(device, "Bluetooth device is unavailable")
            self._async_publish_state()

    def _track_unavailable(self, address: str) -> None:
        if address in self._unavailable_unsubs:
            return
        self._unavailable_unsubs[address] = bluetooth.async_track_unavailable(
            self.hass, self._unavailable_callback, address, self._needs_connectable
        )

    @property
    def _needs_connectable(self) -> bool:
        spec = self.specs.get(self.selected_spec_name) if self.selected_spec_name else None
        return spec is None or not is_broadcast_only(spec)

    @callback
    def _handle_service_info(self, service_info: BluetoothServiceInfoBleak) -> None:
        address = service_info.address
        if self.selected_addresses and address not in self.selected_addresses:
            return
        candidate_specs = (
            [self.specs[self.selected_spec_name]]
            if self.selected_spec_name and self.selected_spec_name in self.specs
            else self.specs.values()
        )
        for spec in candidate_specs:
            # A device the user picked by address stays managed even if it was
            # renamed or its spec has no automatic matcher.
            picked = bool(self.selected_addresses) and spec.device.name == self.selected_spec_name
            if not picked and not service_info_matches_spec(service_info, spec):
                continue
            name = service_info.name or spec.device.name
            existing = self.devices.get(address)
            if existing is not None and existing.spec is spec:
                existing.name = name
                existing.service_info = service_info
                device = existing
            else:
                device = LiberatedBreadDevice(
                    address,
                    name,
                    spec,
                    service_info,
                    existing.state if existing is not None else {},
                    existing.available if existing is not None else True,
                    existing.last_error if existing is not None else None,
                )
                self.devices[address] = device
            self._track_unavailable(address)
            if not _gatt_polling_enabled(spec) and not _gatt_subscribe_enabled(spec):
                self._mark_success(device)
            self._index_state_entities(address, spec)
            self._decode_advertisement(device, service_info)
            self._async_publish_state()
            return

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        refreshes = [
            self._refresh_device(device)
            for device in list(self.devices.values())
            if device.service_info is not None and _gatt_polling_enabled(device.spec)
        ]
        refreshes.extend(
            self._ensure_subscribed(device)
            for device in list(self.devices.values())
            if device.service_info is not None and _gatt_subscribe_enabled(device.spec)
        )
        if refreshes:
            await asyncio.gather(*refreshes)
        return {address: device.state for address, device in self.devices.items()}

    async def _ensure_subscribed(self, device: LiberatedBreadDevice) -> None:
        """Hold a connection open for a device that only reports by notification."""
        address = device.address
        if time.monotonic() < device.next_connect:
            return
        client = self._clients.get(address)
        if (
            client is not None
            and client.is_connected
            and any(key[0] == address for key in self._notification_unsubs)
        ):
            return
        try:
            async with asyncio.timeout(_DEVICE_REFRESH_TIMEOUT_SECONDS):
                async with self._connection_locks.setdefault(address, asyncio.Lock()):
                    await self._client_for_operation(device, subscribe=True)
                    if not any(key[0] == address for key in self._notification_unsubs):
                        await self._disconnect_unlocked(address)
                        raise ValueError("device accepted no notification subscriptions")
        except Exception as err:  # noqa: BLE001 - isolate each device in the sweep.
            device.next_connect = time.monotonic() + _CONNECT_RETRY_SECONDS
            self._mark_failure(device, err)
            _LOGGER.debug("Subscribing failed for %s", address, exc_info=True)
        else:
            self._mark_success(device)

    async def _refresh_device(self, device: LiberatedBreadDevice) -> None:
        address = device.address
        characteristics = self._readable_bound_characteristics(device)
        now = time.monotonic()
        if now < device.next_connect:
            return
        if (
            device.last_advertised is not None
            and now - device.last_advertised < _ADVERTISED_STATE_FRESH_SECONDS
        ):
            # Its broadcasts already carry the readings; connecting would only
            # cost battery, and custom firmware may not serve them over GATT.
            return
        interval = _gatt_poll_interval(device.spec)
        due = [
            characteristic
            for characteristic in characteristics
            if (last_read := self._last_read.get((address, characteristic.uuid))) is None
            or now - last_read >= interval
        ]
        if not due:
            return

        try:
            async with asyncio.timeout(_DEVICE_REFRESH_TIMEOUT_SECONDS):
                async with self._connection_locks.setdefault(address, asyncio.Lock()):
                    await self._refresh_characteristics(device, due)
        except Exception as err:  # noqa: BLE001 - isolate each device in the sweep.
            device.next_connect = time.monotonic() + _CONNECT_RETRY_SECONDS
            self._mark_failure(device, err)
            _LOGGER.debug("GATT refresh failed for %s", address, exc_info=True)

    async def _refresh_characteristics(
        self, device: LiberatedBreadDevice, characteristics: list[Characteristic]
    ) -> None:
        client, temporary = await self._client_for_operation(device, subscribe=False)
        errors: list[Exception] = []
        succeeded = False
        try:
            for characteristic in characteristics:
                try:
                    await self._read_once(client, device, characteristic)
                    succeeded = True
                except Exception as err:  # noqa: BLE001 - try remaining characteristics.
                    errors.append(err)
                finally:
                    self._last_read[(device.address, characteristic.uuid)] = time.monotonic()
        finally:
            if temporary:
                await self._disconnect_unlocked(device.address)

        if succeeded:
            self._mark_success(device)
            if not temporary:
                self._schedule_idle_disconnect(device.address)
        elif errors:
            self._mark_failure(device, errors[0])

    def _readable_bound_characteristics(
        self, device: LiberatedBreadDevice
    ) -> list[Characteristic]:
        bound = {
            entity.state_characteristic.lower()
            for entity in device.spec.entities
            if entity.state_characteristic and _entity_applies_to_device(entity, device)
        }
        return [
            characteristic
            for service in device.spec.services
            for characteristic in service.characteristics
            if characteristic.uuid.lower() in bound
            and "read" in {prop.value for prop in characteristic.properties}
        ]

    async def connect(self, device_address: str) -> BleakClient:
        """Connect to a device by address."""
        device = self._device_for_operation(device_address)
        try:
            async with asyncio.timeout(_OPERATION_TIMEOUT_SECONDS):
                async with self._connection_locks.setdefault(device_address, asyncio.Lock()):
                    client = await self._connect_unlocked(device, subscribe=True)
                    self._mark_success(device)
                    self._schedule_idle_disconnect(device_address)
                    return client
        except Exception as err:
            self._mark_failure(device, err)
            self._async_publish_state()
            raise

    def _device_for_operation(self, device_address: str) -> LiberatedBreadDevice:
        device = self.devices.get(device_address)
        if device is None:
            raise ValueError(f"unknown device: {device_address}")
        return device

    async def _client_for_operation(
        self, device: LiberatedBreadDevice, subscribe: bool
    ) -> tuple[BleakClient, bool]:
        client = self._clients.get(device.address)
        if client is not None and client.is_connected:
            if subscribe:
                await self._subscribe_notifications(device, client)
            return client, False
        if client is not None:
            await self._disconnect_unlocked(device.address)
        return await self._connect_unlocked(device, subscribe=subscribe), True

    async def _connect_unlocked(
        self, device: LiberatedBreadDevice, subscribe: bool
    ) -> BleakClient:
        client = self._clients.get(device.address)
        if client is not None and client.is_connected:
            return client
        if device.service_info is None:
            raise ValueError(f"device has not advertised yet: {device.address}")
        bleak_device = bluetooth.async_ble_device_from_address(
            self.hass, device.address, connectable=True
        )
        if bleak_device is None:
            raise ValueError(f"no connectable BLE device for address: {device.address}")

        def _disconnected(disconnected_client: BleakClient) -> None:
            self._handle_unexpected_disconnect(device.address, disconnected_client)

        client = await establish_connection(
            BleakClient,
            bleak_device,
            device.name or device.address,
            disconnected_callback=_disconnected,
            max_attempts=_CONNECT_ATTEMPTS,
            timeout=_CONNECTION_TIMEOUT_SECONDS,
        )
        self._clients[device.address] = client
        if subscribe:
            await self._subscribe_notifications(device, client)
        return client

    @callback
    def _handle_unexpected_disconnect(
        self, device_address: str, client: BleakClient
    ) -> None:
        if self._clients.get(device_address) is not client:
            return
        self._clients.pop(device_address, None)
        self._clear_notification_records(device_address)
        timer = self._idle_disconnects.pop(device_address, None)
        if timer is not None:
            timer.cancel()
        device = self.devices.get(device_address)
        if device is not None:
            self._mark_failure(device, "BLE connection lost")
        self._async_publish_state()

    async def disconnect(self, device_address: str) -> None:
        """Disconnect from a device."""
        async with self._connection_locks.setdefault(device_address, asyncio.Lock()):
            await self._disconnect_unlocked(device_address)

    async def _disconnect_unlocked(self, device_address: str) -> None:
        timer = self._idle_disconnects.pop(device_address, None)
        if timer is not None:
            timer.cancel()
        for key in list(self._notification_unsubs):
            address, _ = key
            if address != device_address:
                continue
            unsub = self._notification_unsubs.pop(key)
            try:
                result = unsub()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001 - disconnect must still proceed.
                _LOGGER.debug("Unable to stop notifications for %s", key[1], exc_info=True)
        client = self._clients.pop(device_address, None)
        if client is not None and client.is_connected:
            await client.disconnect()

    def _clear_notification_records(self, device_address: str) -> None:
        for key in list(self._notification_unsubs):
            if key[0] == device_address:
                self._notification_unsubs.pop(key, None)

    def _schedule_idle_disconnect(self, device_address: str) -> None:
        timer = self._idle_disconnects.pop(device_address, None)
        if timer is not None:
            timer.cancel()
        if any(key[0] == device_address for key in self._notification_unsubs):
            return
        self._idle_disconnects[device_address] = asyncio.get_running_loop().call_later(
            _IDLE_DISCONNECT_SECONDS,
            lambda: self.hass.async_create_background_task(
                self.disconnect(device_address),
                f"{DOMAIN} idle disconnect {device_address}",
            ),
        )

    async def write_command(
        self,
        device_address: str,
        service_uuid: str | None,
        char_uuid: str | None,
        command_name: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Encode and write a named command to a BLE characteristic."""
        device = self._device_for_operation(device_address)
        hazardous = device.spec.extensions.get("hazardous_commands") or []
        if command_name in hazardous:
            raise ValueError(f"command is disabled for safety: {command_name}")
        if char_uuid:
            _, characteristic = device.spec.find_characteristic(char_uuid)
            if characteristic is None or not characteristic.commands:
                raise ValueError(f"unknown command characteristic: {char_uuid}")
            command = characteristic.commands.get(command_name)
            if command is None:
                raise ValueError(f"unknown command: {command_name}")
            target_char_uuid = characteristic.uuid
        else:
            _, characteristic, command = device.spec.find_command(command_name)
            if characteristic is None or command is None:
                raise ValueError(f"unknown command: {command_name}")
            target_char_uuid = characteristic.uuid
        payload = encode_command(command, params or {}, device.sequence)
        device.sequence += 1
        if _uses_aes_ecb(characteristic):
            key = self._resolve_encryption_key(characteristic)
            payload = encrypt_aes_128_ecb(payload, key)
        properties = {prop.value for prop in characteristic.properties}
        response = "write" in properties or "write_without_response" not in properties

        try:
            async with asyncio.timeout(_OPERATION_TIMEOUT_SECONDS):
                async with self._connection_locks.setdefault(device_address, asyncio.Lock()):
                    client, _ = await self._client_for_operation(device, subscribe=True)
                    try:
                        await client.write_gatt_char(
                            target_char_uuid, payload, response=response
                        )
                    except BleakError:
                        # Some units reject one of the two write types they declare.
                        if (
                            not device.spec.extensions.get("write_fallback")
                            or not client.is_connected
                            or "write_without_response" not in properties
                        ):
                            raise
                        await client.write_gatt_char(
                            target_char_uuid, payload, response=False
                        )
                    self._mark_success(device)
                    self._schedule_idle_disconnect(device_address)
        except Exception as err:
            async with self._connection_locks.setdefault(device_address, asyncio.Lock()):
                await self._disconnect_unlocked(device_address)
            self._mark_failure(device, err)
            self._async_publish_state()
            raise

    async def read_characteristic(
        self, device_address: str, service_uuid: str | None, char_uuid: str
    ) -> bytes:
        """Read a BLE characteristic and update decoded state when possible."""
        device = self._device_for_operation(device_address)
        _, characteristic = device.spec.find_characteristic(char_uuid)
        if characteristic is None:
            raise ValueError(f"unknown characteristic: {char_uuid}")
        try:
            async with asyncio.timeout(_OPERATION_TIMEOUT_SECONDS):
                async with self._connection_locks.setdefault(device_address, asyncio.Lock()):
                    client, temporary = await self._client_for_operation(device, subscribe=False)
                    try:
                        raw = await self._read_once(client, device, characteristic)
                        self._mark_success(device)
                        if not temporary:
                            self._schedule_idle_disconnect(device_address)
                        return raw
                    finally:
                        if temporary:
                            await self._disconnect_unlocked(device_address)
        except Exception as err:
            self._mark_failure(device, err)
            self._async_publish_state()
            raise

    async def _read_once(
        self,
        client: BleakClient,
        device: LiberatedBreadDevice,
        characteristic: Characteristic,
    ) -> bytes:
        await self._apply_read_precondition(client, device, characteristic)
        raw = bytes(await client.read_gatt_char(characteristic.uuid))
        self._decode_into_state(device, characteristic.uuid, raw)
        return raw

    async def _apply_read_precondition(
        self,
        client: BleakClient,
        device: LiberatedBreadDevice,
        characteristic: Characteristic,
    ) -> None:
        preconditions = device.spec.extensions.get("read_preconditions") or {}
        precondition = preconditions.get(characteristic.uuid.lower())
        if not isinstance(precondition, dict):
            return
        _, mode_characteristic = device.spec.find_characteristic(
            str(precondition["characteristic"])
        )
        if mode_characteristic is None or not mode_characteristic.commands:
            raise ValueError("read precondition characteristic is unavailable")
        command = mode_characteristic.commands.get(str(precondition["command"]))
        if command is None:
            raise ValueError("read precondition command is unavailable")
        properties = {prop.value for prop in mode_characteristic.properties}
        await client.write_gatt_char(
            mode_characteristic.uuid,
            encode_command(command, {}),
            response="write" in properties or "write_without_response" not in properties,
        )

    def state_for(self, device_address: str, entity_name: str, key: str) -> Any:
        """Return a decoded entity state value."""
        device = self.devices.get(device_address)
        if device is None:
            return None
        return device.state.get(entity_name, {}).get(key)

    def device_info_for(self, device_address: str) -> HADeviceInfo:
        """Return Home Assistant device info for a managed BLE device."""
        device = self.devices[device_address]
        return HADeviceInfo(
            identifiers={(DOMAIN, device_address)},
            name=device.name,
            manufacturer=device.spec.device.manufacturer,
            model=device.spec.device.name,
        )

    async def request_state(self, device_address: str, entity: Any) -> Any:
        """Refresh state for an entity if it has a readable characteristic."""
        if not getattr(entity, "state_characteristic", None):
            return None
        await self.read_characteristic(device_address, None, entity.state_characteristic)
        device = self.devices.get(device_address)
        if device is None:
            return None
        return device.state.get(entity.name, {})

    async def _subscribe_notifications(
        self, device: LiberatedBreadDevice, client: BleakClient
    ) -> None:
        bound = {
            entity.state_characteristic.lower()
            for entity in device.spec.entities
            if entity.state_characteristic and _entity_applies_to_device(entity, device)
        }
        for service in device.spec.services:
            for characteristic in service.characteristics:
                if characteristic.format is None and characteristic.uuid.lower() not in bound:
                    continue
                if "notify" not in {prop.value for prop in characteristic.properties}:
                    continue
                if not _client_has_characteristic(client, characteristic.uuid):
                    continue
                key = (device.address, characteristic.uuid)
                if key in self._notification_unsubs:
                    continue

                def _handler(
                    _: int,
                    data: bytearray,
                    char_uuid: str = characteristic.uuid,
                    device_address: str = device.address,
                ) -> None:
                    current_device = self.devices.get(device_address)
                    if current_device is not None:
                        self._decode_into_state(current_device, char_uuid, bytes(data))

                try:
                    await client.start_notify(characteristic.uuid, _handler)
                except Exception:  # noqa: BLE001 - other subscriptions remain usable.
                    _LOGGER.warning(
                        "Unable to subscribe to %s on %s; continuing",
                        characteristic.uuid,
                        device.address,
                        exc_info=True,
                    )
                    continue
                self._notification_unsubs[key] = (
                    lambda c=client, uuid=characteristic.uuid: c.stop_notify(uuid)
                )

    @callback
    def _decode_into_state(
        self, device: LiberatedBreadDevice, char_uuid: str, raw: bytes
    ) -> None:
        _, characteristic = device.spec.find_characteristic(char_uuid)
        if characteristic is None:
            return
        try:
            if characteristic.format:
                values = decode_fields(raw, characteristic.format)
            else:
                values = self._decode_payload_formats(device, raw)
                if not values and len(raw) == 1:
                    values = {"value": raw[0]}
            if values:
                self._store_entity_values(
                    device,
                    values,
                    self._entities_for_characteristic(device, char_uuid),
                )
        except Exception:  # noqa: BLE001 - malformed notifications must not escape callbacks.
            _LOGGER.debug("Unable to decode notification on %s", char_uuid, exc_info=True)
            return
        self._async_publish_state()

    def _decode_advertisement(
        self, device: LiberatedBreadDevice, service_info: BluetoothServiceInfoBleak
    ) -> None:
        payload_formats = device.spec.extensions.get("payload_formats") or {}
        if not isinstance(payload_formats, dict):
            return
        payloads = [
            (bytes(data), None, int(company_id))
            for company_id, data in (
                getattr(service_info, "manufacturer_data", None) or {}
            ).items()
            if data is not None
        ]
        payloads.extend(
            (bytes(data), str(uuid).lower(), None)
            for uuid, data in (getattr(service_info, "service_data", None) or {}).items()
            if data is not None
        )
        for raw, source_uuid, company_id in payloads:
            for name, payload_format in payload_formats.items():
                if not isinstance(payload_format, dict) or not _payload_format_matches_source(
                    name, source_uuid
                ):
                    continue
                values = decode_payload_format(
                    raw, name, payload_format, company_id=company_id
                )
                if values and self._store_entity_values(
                    device, values, device.spec.entities, advertisement=True
                ):
                    device.last_advertised = time.monotonic()
                    self._mark_success(device)

    def _decode_payload_formats(
        self, device: LiberatedBreadDevice, raw: bytes
    ) -> dict[str, Any]:
        payload_formats = device.spec.extensions.get("payload_formats") or {}
        if not isinstance(payload_formats, dict):
            return {}
        for name, payload_format in payload_formats.items():
            if not isinstance(payload_format, dict):
                continue
            values = decode_payload_format(raw, name, payload_format)
            if values:
                return values
        return {}

    def _store_entity_values(
        self,
        device: LiberatedBreadDevice,
        values: dict[str, Any],
        entities: list[EntityDef],
        advertisement: bool = False,
    ) -> bool:
        """Update entity state; return whether any entity took a value."""
        stored = False
        for entity in entities:
            mapped = _map_entity_values(entity, values, advertisement)
            if mapped:
                device.state.setdefault(entity.name, {}).update(mapped)
                stored = True
        return stored

    def _index_state_entities(self, device_address: str, spec: DeviceSpec) -> None:
        index: dict[str, list[str]] = {}
        for entity in spec.entities:
            if entity.state_characteristic:
                index.setdefault(entity.state_characteristic.lower(), []).append(entity.name)
        self._entities_by_state_char[device_address] = index

    def _entities_for_characteristic(
        self, device: LiberatedBreadDevice, char_uuid: str
    ) -> list[EntityDef]:
        index = self._entities_by_state_char.get(device.address)
        if not index:
            entities = [
                entity
                for entity in device.spec.entities
                if not entity.state_characteristic
                or entity.state_characteristic.lower() == char_uuid.lower()
            ]
        else:
            names = set(index.get(char_uuid.lower(), []))
            entities = [entity for entity in device.spec.entities if entity.name in names]
        return [entity for entity in entities if _entity_applies_to_device(entity, device)]

    def _resolve_encryption_key(self, characteristic: Characteristic) -> str:
        encryption = characteristic.encryption or {}
        key = encryption.get("static_key") or self.aes_keys.get(
            encryption.get("algorithm", "aes-128-ecb")
        )
        if not key:
            raise ValueError(
                f"no AES key configured for encrypted characteristic {characteristic.uuid}"
            )
        if isinstance(key, str) and key.startswith("secrets://"):
            return self._read_secret(key.removeprefix("secrets://"))
        return str(key)

    def _read_secret(self, secret_name: str) -> str:
        secrets_path = self.hass.config.path("secrets.yaml")
        try:
            with open(secrets_path, encoding="utf-8") as file:
                secrets = yaml.safe_load(file) or {}
        except FileNotFoundError as err:
            raise ValueError(f"secrets.yaml not found for secret {secret_name}") from err
        value = secrets.get(secret_name)
        if value is None:
            raise ValueError(f"secret {secret_name} not found in secrets.yaml")
        return str(value)

    def _mark_success(self, device: LiberatedBreadDevice) -> None:
        device.available = True
        device.last_error = None

    def _mark_failure(self, device: LiberatedBreadDevice, error: Exception | str) -> None:
        message = str(error) or type(error).__name__
        if device.last_error != message:
            _LOGGER.warning("BLE operation failed for %s: %s", device.address, message)
        device.available = False
        device.last_error = message

    def _async_publish_state(self) -> None:
        # Not async_set_updated_data: it restarts the refresh timer, so a device
        # advertising faster than the interval would never be polled.
        self.data = {address: device.state for address, device in self.devices.items()}
        self.last_update_success = True
        self.async_update_listeners()


def _uses_aes_ecb(characteristic: Characteristic) -> bool:
    encryption = characteristic.encryption or {}
    return encryption.get("algorithm") == "aes-128-ecb"


def is_broadcast_only(spec: DeviceSpec) -> bool:
    """Return whether every entity depends on advertisements alone."""
    return bool(spec.entities) and not any(
        entity.state_characteristic or entity.commands for entity in spec.entities
    )


def has_working_entities(spec: DeviceSpec) -> bool:
    """Return false when a spec's sensors have nothing that could fill them."""
    if not is_broadcast_only(spec) or not any(
        entity.platform in {"sensor", "binary_sensor"} for entity in spec.entities
    ):
        return True
    payload_formats = spec.extensions.get("payload_formats") or {}
    return isinstance(payload_formats, dict) and any(
        isinstance(payload_format, dict) and can_decode_payload_format(name, payload_format)
        for name, payload_format in payload_formats.items()
    )


def _gatt_polling_enabled(spec: DeviceSpec) -> bool:
    polling = spec.extensions.get("gatt_poll", False)
    if isinstance(polling, dict):
        return polling.get("enabled") is True
    return polling is True


def _gatt_poll_interval(spec: DeviceSpec) -> float:
    polling = spec.extensions.get("gatt_poll")
    if isinstance(polling, dict):
        return float(polling.get("interval", _READ_INTERVAL_SECONDS))
    return _READ_INTERVAL_SECONDS


def _gatt_subscribe_enabled(spec: DeviceSpec) -> bool:
    return spec.extensions.get("gatt_subscribe") is True


def _payload_format_matches_source(name: str, source_uuid: str | None) -> bool:
    normalized_name = name.lower()
    if normalized_name == "h5075_advertisement":
        return source_uuid is None
    if normalized_name in {"atc_atc1441", "custom_unencrypted"}:
        return _service_uuid_matches(source_uuid, "181a")
    if "bthome_v2" in normalized_name:
        return _service_uuid_matches(source_uuid, "fcd2")
    if source_uuid is None:
        return "history" not in normalized_name and "notification" not in normalized_name
    return True


def _service_uuid_matches(source_uuid: str | None, short_uuid: str) -> bool:
    if source_uuid is None:
        return False
    normalized = source_uuid.lower()
    short = short_uuid.lower().removeprefix("0x")
    return normalized == short or normalized == f"0000{short}-0000-1000-8000-00805f9b34fb"


def _map_entity_values(
    entity: EntityDef, values: dict[str, Any], advertisement: bool
) -> dict[str, Any]:
    mappings = [
        (target, source)
        for target, source in entity.state_mapping.items()
        if isinstance(target, str) and isinstance(source, str)
    ]
    if advertisement and "battery" in values:
        # Broadcast decoders say "battery"; specs name the GATT field instead.
        values = {
            "battery_level": values["battery"],
            "battery_percent": values["battery"],
            **values,
        }
    mapped = {target: values[source] for target, source in mappings if source in values}
    if not mapped and mappings:
        return mapped
    if not mapped and entity.state_field:
        value = _state_field_value(values, entity.state_field)
        if value is not None:
            mapped["value"] = value
    if not mapped:
        for key in _entity_value_keys(entity):
            if key in values:
                mapped["value"] = values[key]
                break
    if (
        not mapped
        and values
        and not advertisement
        and not entity.state_mapping
        and entity.platform not in {"switch", "button"}
    ):
        mapped = dict(values)
        mapped.setdefault("value", next(iter(values.values())))
    return mapped


def _state_field_value(values: dict[str, Any], state_field: str) -> Any:
    if state_field in values:
        return values[state_field]
    value: Any = values
    for part in state_field.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _entity_value_keys(entity: EntityDef) -> tuple[str, ...]:
    keys = [_normalize_field_name(entity.name)]
    if entity.device_class:
        keys.append(_normalize_field_name(entity.device_class))
    aliases = {
        "battery": ("battery_percent", "battery_level"),
        "temperature": ("temp",),
        "illuminance": ("light",),
    }
    for key in list(keys):
        keys.extend(aliases.get(key, ()))
    return tuple(dict.fromkeys(keys))


def _normalize_field_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def _matched_variants(device: LiberatedBreadDevice) -> set[str]:
    name = device.name.lower()
    matches = set()
    for variant in device.spec.device.variants or []:
        if not isinstance(variant, dict):
            continue
        identification = variant.get("identification") or {}
        prefix = identification.get("local_name_prefix")
        if prefix and name.startswith(str(prefix).lower()):
            matches.add(str(variant.get("model")))
    return matches


def _entity_applies_to_device(entity: EntityDef, device: LiberatedBreadDevice) -> bool:
    allowed = entity.extensions.get("variants")
    if not allowed:
        return True
    matched = _matched_variants(device)
    return not matched or bool(matched.intersection(map(str, allowed)))


def _client_has_characteristic(client: BleakClient, char_uuid: str) -> bool:
    services = getattr(client, "services", None)
    if services is None or not hasattr(services, "get_characteristic"):
        return True
    return services.get_characteristic(char_uuid) is not None
