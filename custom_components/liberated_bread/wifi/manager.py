"""WiFi manager for Liberated Bread devices."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

try:
    from homeassistant.helpers.device_registry import DeviceInfo as HADeviceInfo
except ModuleNotFoundError:  # pragma: no cover - standalone import outside HA.
    HADeviceInfo = dict

from ..const import (
    CONF_CONTROL_URLS,
    CONF_HOST,
    CONF_PORT,
    CONF_WIFI_DEVICES,
    CONF_WIFI_IDENTITY,
    DOMAIN,
)
from ..spec.models import DeviceSpec, EntityDef, HttpEndpoint
from .http_client import CommandRefusedError, LiberatedBreadHttpClient
from .identity import identity_matches
from .soap_client import SoapClient

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_REDISCOVERY_COOLDOWN = 300  # seconds before another SSDP re-resolution attempt.

# Wemo's catch-all service, used when a spec entity declares no explicit one.
_DEFAULT_SOAP_SERVICE = "urn:Belkin:service:basicevent:1"

# Wemo dimmers take 1-100; Home Assistant uses 0-255.
_SOAP_BRIGHTNESS_MAX = 100
_HA_BRIGHTNESS_MAX = 255


@dataclass
class LiberatedBreadWifiDevice:
    """A configured WiFi device and its cached state."""

    device_id: str
    name: str
    spec: DeviceSpec
    host: str
    port: int
    control_urls: dict[str, str] = field(default_factory=dict)
    state: dict[str, dict[str, Any]] = field(default_factory=dict)
    variant_entities: list[EntityDef] = field(default_factory=list)

    @property
    def entities(self) -> list[EntityDef]:
        """Return variant-filtered entities, or spec.entities as fallback."""
        return self.variant_entities if self.variant_entities else self.spec.entities


class LiberatedBreadWifiManager:
    """Manages WiFi device connections and state polling."""

    def __init__(
        self,
        hass: HomeAssistant,
        spec: DeviceSpec,
        device_id: str,
        host: str,
        port: int,
        control_urls: dict[str, str],
        identity: dict[str, str] | None = None,
        variant_key: str | None = None,
        entry: ConfigEntry | None = None,
    ) -> None:
        self.hass = hass
        self.spec = spec
        self.device_id = device_id
        self.port = port
        self.control_urls = control_urls
        self._identity: dict[str, str] = dict(identity or {})
        self._variant_key: str | None = variant_key
        self._entry: ConfigEntry | None = entry
        self._uses_soap = _spec_uses_soap(spec, control_urls)
        if self._uses_soap:
            self.soap = SoapClient(host, port, hass, control_urls)
        else:
            self.soap = None
        self.client = LiberatedBreadHttpClient(host, port, hass)
        self.host = self.client.host
        self._soap_cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._soap_cache_ttl: float = 3.0
        # Resolve variant entities from the matched variant, falling back to spec.entities.
        variant_entities = _resolve_variant_entities(
            spec, variant_key, self._identity.get("udn")
        )
        self.devices = {
            device_id: LiberatedBreadWifiDevice(
                device_id,
                spec.device.name,
                spec,
                host,
                port,
                control_urls,
                variant_entities=variant_entities,
            )
        }
        self._ready = False
        self._available = False
        self._last_success: datetime | None = None
        self._last_error: str | None = None
        # None means "never attempted" — the first retry is always allowed.
        self._last_rediscovery: float | None = None

    async def async_start(self) -> None:
        """Start the WiFi manager."""
        self._ready = True
        self._available = True
        self._last_rediscovery = None

    async def async_stop(self) -> None:
        """Stop the WiFi manager."""
        self._ready = False
        self._available = False

    @property
    def device_info(self) -> HADeviceInfo:
        return self.device_info_for(self.device_id)

    def device_info_for(self, device_id: str) -> HADeviceInfo:
        """Return Home Assistant device info for a managed WiFi device."""
        return HADeviceInfo(
            identifiers={(DOMAIN, self.device_id)},
            name=self.spec.device.name,
            manufacturer=self.spec.device.manufacturer,
            model=self.spec.device.name,
            configuration_url=f"{self._scheme}://{self.host}:{self.port}",
        )

    @property
    def ready(self) -> bool:
        return self._ready and self._available

    @property
    def _scheme(self) -> str:
        return "https" if self.client.use_ssl else "http"

    @property
    def last_success(self) -> datetime | None:
        """Return the last successful HTTP request timestamp."""
        return self._last_success

    @property
    def last_error(self) -> str | None:
        """Return the last WiFi request error."""
        return self._last_error

    async def request_state(
        self, device_id_or_entity: str | EntityDef, entity: EntityDef | None = None
    ) -> Any:
        """Read state for a spec entity and update the local state cache."""
        device_id = (
            self.device_id if isinstance(device_id_or_entity, EntityDef) else device_id_or_entity
        )
        entity = device_id_or_entity if isinstance(device_id_or_entity, EntityDef) else entity
        if entity is None:
            return None

        async def read_and_map() -> Any:
            raw = await self._read_state(entity, device_id)
            mapped = self._map_state(entity, raw)
            self.devices[device_id].state[entity.name] = mapped
            return mapped

        mapped = await self._with_rediscovery(read_and_map, "Request")
        self._mark_success()
        return mapped

    async def execute_command(
        self, entity: EntityDef, command_name: str, **params: Any
    ) -> bool:
        """Execute a command for a spec entity."""
        command = entity.commands.get(command_name, command_name)
        params.update(entity.command_values.get(command_name, {}))
        if self._uses_soap and command == "SetBinaryState":
            # Both directions share one SOAP action, so the state has to come
            # from which command was asked for.
            params.setdefault("value", 0 if command_name == "turn_off" else 1)
        await self._with_rediscovery(
            lambda: self._send_command(entity, command, params), "Command"
        )
        self._mark_success()
        return True

    async def _read_state(self, entity: EntityDef, device_id: str) -> Any:
        """Read raw state for *entity* over SOAP or HTTP."""
        if self._uses_soap and self.soap is not None:
            return await self._request_soap_state(entity)
        endpoint = self._endpoint_for_state(entity, device_id)
        if endpoint is not None:
            return await self.client.request(endpoint, **self._path_params(device_id))
        return await self._request_state_fallback(entity, device_id)

    async def _send_command(
        self, entity: EntityDef, command: str, params: dict[str, Any]
    ) -> None:
        """Dispatch *command* for *entity* over SOAP or HTTP."""
        if self._uses_soap and self.soap is not None:
            await self._execute_soap_command(entity, command, params)
            return
        endpoint = self._endpoint_for_command(command)
        if endpoint is None:
            await self.client.send_command(entity, command, **params)
        else:
            await self.client.request(
                endpoint, **self._path_params(self.device_id), payload=params
            )

    async def _with_rediscovery(
        self, action: Callable[[], Awaitable[Any]], what: str
    ) -> Any:
        """Run *action*, retrying once after SSDP re-resolution on failure.

        A device that has moved to a new IP or port fails the first attempt;
        :meth:`rediscover` re-resolves it from stored identity keys and the
        action is replayed against the new address.
        """
        try:
            return await action()
        except CommandRefusedError:
            # It is reachable and at the right address; looking again won't help.
            self._mark_success()
            raise
        except Exception as err:
            if not self._can_attempt_rediscovery():
                self._mark_failure(err)
                raise
            self._last_rediscovery = time.monotonic()
            _LOGGER.debug(
                "%s failed for %s; attempting rediscovery", what, self.device_id
            )
            if not await self.rediscover():
                self._mark_failure(err)
                raise
            try:
                return await action()
            except Exception as retry_err:
                self._mark_failure(retry_err)
                raise

    async def write_command(
        self,
        device_id: str,
        service_uuid: str | None,
        char_uuid: str | None,
        command: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Protocol-compatible command entry point."""
        entity = self._entity_for_command(command)
        if entity is None:
            raise ValueError(f"unknown command: {command}")
        await self.execute_command(entity, command, **(params or {}))

    def state_for(
        self, device_id_or_entity_name: str, entity_name_or_key: str, key: str | None = None
    ) -> Any:
        """Return a cached mapped state value."""
        if key is None:
            device_id = self.device_id
            entity_name = device_id_or_entity_name
            state_key = entity_name_or_key
        else:
            device_id = device_id_or_entity_name
            entity_name = entity_name_or_key
            state_key = key
        device = self.devices.get(device_id)
        if device is None:
            return None
        return device.state.get(entity_name, {}).get(state_key)

    def _endpoint_for_state(self, entity: EntityDef, device_id: str | None = None):
        if not entity.state_topic:
            return None
        state_path = entity.state_topic.format(device_id=device_id or self.device_id)
        normalized_state_path = _normalize_path(state_path)
        entity_name = _normalize_name(entity.name)
        for endpoint in self.spec.http_endpoints:
            endpoint_name = _normalize_name(endpoint.name)
            endpoint_path = _normalize_path(endpoint.path)
            if endpoint.name == entity.state_topic or endpoint.path == state_path:
                return endpoint
            if endpoint_path == normalized_state_path:
                return endpoint
            if endpoint_name == entity_name:
                return endpoint
            if "state" in entity_name and "state" in endpoint_name:
                return endpoint
        return None

    async def _request_state_fallback(self, entity: EntityDef, device_id: str) -> Any:
        if not entity.state_topic:
            return None
        if _looks_like_relative_state_topic(entity.state_topic):
            _LOGGER.debug(
                "No HTTP endpoint maps state topic %s for entity %s",
                entity.state_topic,
                entity.name,
            )
            return self.devices[device_id].state.get(entity.name, {})
        return await self.client.request(
            HttpEndpoint(
                method="GET",
                path=entity.state_topic.format(device_id=device_id),
                name=entity.name,
            )
        )

    def _endpoint_for_command(self, command: str):
        for endpoint in self.spec.http_endpoints:
            if endpoint.name == command or endpoint.path == command:
                return endpoint
        declared = (self.spec.extensions.get("commands") or {}).get(command)
        if not isinstance(declared, dict):
            return None
        path = str(declared.get("path") or "")
        if (
            declared.get("transport") != "http"
            or not path
            or "{" in path
            or declared.get("arguments")
        ):
            # Guessing at the missing parts would send the device nonsense.
            raise ValueError(f"command {command} is not supported yet")
        return HttpEndpoint(method=str(declared.get("method", "POST")), path=path, name=command)

    def _entity_for_command(self, command: str) -> EntityDef | None:
        for entity in self.spec.entities:
            if command in entity.commands.values() or command in entity.commands:
                return entity
        return None

    def _map_state(self, entity: EntityDef, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {"value": raw}
        if not entity.state_mapping:
            return dict(raw)
        mapped = {
            target: raw.get(source)
            for target, source in entity.state_mapping.items()
            if isinstance(target, str) and isinstance(source, str) and source in raw
        }
        if not mapped and "value" in raw:
            mapped["value"] = raw["value"]
        return mapped

    def _path_params(self, device_id: str) -> dict[str, str]:
        return {
            "device_id": device_id,
            "applianceId": device_id,
        }

    def _mark_success(self) -> None:
        self._available = True
        self._last_success = datetime.now(UTC)
        self._last_error = None
        self._last_rediscovery = None

    def _mark_failure(self, err: Exception) -> None:
        self._available = False
        self._last_error = str(err)

    def mark_unavailable(self, err: Exception) -> None:
        """Mark this WiFi device unavailable after an entity-level failure."""
        self._mark_failure(err)

    def _can_attempt_rediscovery(self) -> bool:
        """Return True when enough time has passed since the last rediscovery attempt."""
        if self._last_rediscovery is None:
            return True
        return (time.monotonic() - self._last_rediscovery) >= _REDISCOVERY_COOLDOWN

    async def rediscover(self) -> bool:
        """Attempt SSDP re-resolution using stored identity keys.

        Returns True if a new host:port was found and applied.
        """
        if not self._identity:
            _LOGGER.debug("No identity keys stored; cannot rediscover %s", self.device_id)
            return False
        discovery = self.spec.device.discovery
        if discovery is None:
            _LOGGER.debug("No discovery config for %s; cannot rediscover", self.device_id)
            return False
        try:
            from .discovery import WifiDiscovery

            found = await WifiDiscovery(discovery, self.hass).discover(timeout=15)
        except Exception:  # noqa: BLE001 - discovery must never break a poll.
            _LOGGER.warning(
                "SSDP re-resolution failed for %s", self.device_id, exc_info=True
            )
            return False

        matched = self._match_identity(found)
        if matched is None:
            _LOGGER.debug(
                "Rediscovery could not match identity %s for %s",
                self._identity,
                self.device_id,
            )
            return False

        new_host = matched.host
        new_port = int(matched.port)
        if new_host == self.host and new_port == self.port:
            _LOGGER.debug(
                "Rediscovery for %s found same host:port %s:%s",
                self.device_id,
                new_host,
                new_port,
            )
            return False

        _LOGGER.info(
            "Rediscovered %s at %s:%s (was %s:%s)",
            self.device_id,
            new_host,
            new_port,
            self.host,
            self.port,
        )
        self.host = new_host
        self.port = new_port
        self.client = LiberatedBreadHttpClient(new_host, new_port, self.hass)
        self.control_urls = dict(matched.control_urls)
        self._rebuild_soap_client(new_host, new_port)
        device = self.devices.get(self.device_id)
        if device is not None:
            device.host = new_host
            device.port = new_port
            device.control_urls = dict(matched.control_urls)
        self._available = True
        self._last_error = None

        # Persist the new host:port to the config entry so the next restart
        # uses the resolved address without re-discovering.
        if self._entry is not None:
            new_data = dict(self._entry.data)
            new_data[CONF_HOST] = new_host
            new_data[CONF_PORT] = new_port
            new_data[CONF_CONTROL_URLS] = dict(matched.control_urls)
            new_identity = dict(self._identity)
            for key in ("udn", "serial", "mac"):
                if key in matched.identity and key not in new_identity:
                    new_identity[key] = str(matched.identity[key])
            new_data[CONF_WIFI_IDENTITY] = new_identity
            # Update the wifi_devices list too.
            # Copy the list before editing — dict(entry.data) is shallow, so
            # mutating it in place would also mutate the live entry data.
            wifi_devices = list(new_data.get(CONF_WIFI_DEVICES) or [])
            if wifi_devices:
                wifi_devices[0] = {
                    **wifi_devices[0],
                    "host": new_host,
                    "port": new_port,
                    "control_urls": matched.control_urls,
                    "needs_resolution": False,
                }
                new_data[CONF_WIFI_DEVICES] = wifi_devices
            self.hass.config_entries.async_update_entry(self._entry, data=new_data)

        return True

    def _match_identity(self, devices: list[Any]) -> Any | None:
        """Match a list of discovered devices against stored identity.

        Uses canonical keys (udn, serial, mac) with normalization so that
        ``94:10:3e:aa:bb:cc`` matches ``94103EAABBCC`` and case differences
        in UDN/serial values are handled correctly.
        """
        if not devices:
            return None
        for device in devices:
            dev_identity: dict[str, str] = getattr(device, "identity", {})
            if identity_matches(self._identity, dev_identity):
                return device
        return None

    # -- SOAP routing -----------------------------------------------------------

    async def _request_soap_state(self, entity: EntityDef) -> Any:
        """Poll state for a SOAP-based entity.

        Routes based on *entity.extensions.soap_action* or falls back to the
        entity's *state_topic* as a SOAP action name.
        """
        soap = self.soap
        soap_action = entity.extensions.get("soap_action") or entity.state_topic
        if soap is None or not soap_action:
            return {}
        # Default to basicevent if no explicit service declared.
        soap_service = (
            entity.extensions.get("soap_service") or _DEFAULT_SOAP_SERVICE
        )

        # Check response cache to avoid duplicate SOAP calls for the same poll cycle.
        cache_key = (soap_service, soap_action)
        now = time.monotonic()
        if cache_key in self._soap_cache:
            cached_at, cached_val = self._soap_cache[cache_key]
            if now - cached_at < self._soap_cache_ttl:
                return cached_val

        if soap_action == "GetInsightParams":
            result = await soap.get_insight_params()
        elif soap_action == "GetBinaryState":
            result = await soap.get_binary_state()
            if "brightness" in result:
                result["brightness"] = _soap_to_ha_brightness(result["brightness"])
        elif soap_action == "GetAttributes":
            result = await soap.get_attributes()
        else:
            # Generic SOAP action call — return raw response text.
            raw = await soap.call_action(soap_service, soap_action)
            result = {"value": raw}

        self._soap_cache[cache_key] = (now, result)
        return result

    async def _execute_soap_command(
        self, entity: EntityDef, command: str, params: dict[str, Any]
    ) -> None:
        """Execute a SOAP command for the given entity.

        Maps HA command names to Wemo SOAP actions.
        *command* is already resolved from entity.commands (e.g. "SetBinaryState").
        """
        soap = self.soap
        if soap is None:
            return
        soap_service = (
            entity.extensions.get("soap_service") or _DEFAULT_SOAP_SERVICE
        )

        # Clear SOAP response cache so the next poll sees the just-issued command's effect.
        self._soap_cache.clear()

        if command == "SetBinaryState":
            value = params.get("value", 1)
            brightness = params.get("brightness")
            if brightness is not None:
                brightness = _ha_to_soap_brightness(brightness)
            await soap.set_binary_state(value, brightness=brightness)
        elif command == "GetBinaryState":
            # A read-only command (e.g., for "refresh").
            await soap.get_binary_state()
        else:
            # Generic SOAP action dispatch.
            await soap.call_action(soap_service, command, params)

    def _rebuild_soap_client(self, host: str, port: int) -> None:
        """Re-create the SOAP client after rediscovery changes host:port."""
        if self._uses_soap:
            self.soap = SoapClient(host, port, self.hass, self.control_urls)


# -- Module helpers -------------------------------------------------------------

def _resolve_variant_entities(
    spec: DeviceSpec, variant_key: str | None, udn: str | None = None
) -> list[EntityDef]:
    """Return the matched variant's entities, or ``spec.entities`` if none match."""
    variant = match_variant(spec, variant_key, udn)
    raw_entities = (variant or {}).get("entities") or []
    if not raw_entities:
        return list(spec.entities)
    return [
        item if isinstance(item, EntityDef) else EntityDef.from_dict(item)
        for item in raw_entities
    ]


def match_variant(
    spec: DeviceSpec, device_type: str | None, udn: str | None = None
) -> dict[str, Any] | None:
    """Match a spec variant by deviceType first and UDN prefix second.

    A variant's own ``device_type`` beats another's ``alternate_device_types``.
    Among variants sharing a type (the two dimmer generations), the longest
    matching UDN prefix wins, then spec order.
    """
    wanted = (device_type or "").strip().lower()
    udn_lower = (udn or "").strip().lower()
    best: dict[str, Any] | None = None
    best_score = (0, 0)
    for variant in spec.device.variants or []:
        ident = variant.get("identification") or {}
        primary = str(ident.get("device_type") or "").strip().lower()
        alternates = {
            str(item).strip().lower() for item in ident.get("alternate_device_types") or []
        }
        type_score = 0
        if wanted:
            type_score = 2 if wanted == primary else int(wanted in alternates)
        prefix_score = max(
            (
                len(prefix)
                for prefix in ident.get("udn_prefixes") or []
                if udn_lower.startswith(prefix.lower())
            ),
            default=0,
        )
        score = (type_score, prefix_score)
        if score > best_score:
            best, best_score = variant, score
    return best


def _ha_to_soap_brightness(value: int) -> int:
    """Scale 0-255 to 1-100; Wemo ignores a brightness of 0."""
    scaled = round(int(value) * _SOAP_BRIGHTNESS_MAX / _HA_BRIGHTNESS_MAX)
    return min(max(scaled, 1), _SOAP_BRIGHTNESS_MAX)


def _soap_to_ha_brightness(value: int) -> int:
    """Scale 0-100 to 0-255."""
    return round(min(int(value), _SOAP_BRIGHTNESS_MAX) * _HA_BRIGHTNESS_MAX / _SOAP_BRIGHTNESS_MAX)


def _spec_uses_soap(spec: DeviceSpec, control_urls: dict[str, str]) -> bool:
    """Return True when the device spec and discovered control URLs indicate SOAP.

    Checks the device.transport extension (set to ``"upnp"`` for Wemo) and
    whether the control_urls dict contains SOAP service URNs.
    """
    if getattr(spec.device, "transport", "") == "upnp":
        return True
    # Fallback: if control_urls keys look like URNs, assume SOAP.
    return any(key.startswith("urn:") for key in control_urls)


def _normalize_name(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


def _normalize_path(value: str) -> str:
    return value.strip("/")


def _looks_like_relative_state_topic(value: str) -> bool:
    return not value.startswith(("/", "http://", "https://"))
