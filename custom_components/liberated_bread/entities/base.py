"""Base Home Assistant entity for Liberated Bread devices."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ..ble.manager import LiberatedBreadManager
from ..const import DOMAIN
from ..spec.models import DeviceSpec, EntityDef, Parameter


class LiberatedBreadEntity(CoordinatorEntity[LiberatedBreadManager], Entity):
    """Base entity for OpenGreenIoT devices."""

    _attr_has_entity_name = True

    def __init__(
        self,
        device_address: str,
        device_name: str,
        device_spec: DeviceSpec,
        entity_def: EntityDef,
        manager: LiberatedBreadManager,
    ) -> None:
        super().__init__(manager)
        self._device_address = device_address
        self._device_name = device_name
        self._spec = device_spec
        self._entity_def = entity_def
        slug = entity_def.name.lower().replace(" ", "_")
        self._attr_unique_id = f"{DOMAIN}_{device_address}_{slug}"
        self._attr_name = entity_def.name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_address)},
            name=device_name,
            manufacturer=device_spec.device.manufacturer,
            model=device_spec.device.name,
        )

    @property
    def available(self) -> bool:
        device = self.coordinator.devices.get(self._device_address)
        return (
            device is not None
            and device.service_info is not None
            and getattr(device, "available", True)
        )

    def mapped_state(self, key: str = "value") -> object:
        """Return a decoded mapped state value for this entity."""
        return self.coordinator.state_for(self._device_address, self._entity_def.name, key)

    def mapped_is_on(self) -> bool | None:
        """Return the mapped value as on/off, honouring a declared ``on_value``."""
        value = self.mapped_state("value")
        if value is None:
            return None
        on_value = self._entity_def.state_mapping.get("on_value")
        return bool(value) if on_value is None else value == on_value

    async def async_send_role(
        self, role: str, params: dict[str, Any] | None = None
    ) -> None:
        """Send the command bound to ``role``.

        Values fixed by the binding win over ``params``.  Parameters listed in
        the ``param_sources`` override are read back from another entity's
        state, for commands that rewrite a whole record to change one field.
        """
        command = self._entity_def.commands[role]
        values = dict(params or {})
        for name, source in self._param_sources().items():
            current = self.coordinator.state_for(self._device_address, source, "value")
            if current is not None:
                values.setdefault(name, current)
        values.update(self._entity_def.command_values.get(role, {}))
        await self.coordinator.write_command(
            self._device_address, None, None, command, values
        )

    def _param_sources(self) -> dict[str, str]:
        return self._entity_def.extensions.get("param_sources") or {}

    def _user_parameter(self, role: str) -> tuple[str, Parameter | None]:
        """Return the one parameter of ``role`` that the entity's value sets."""
        command_name = self._entity_def.commands.get(role)
        _, _, command = (
            self._spec.find_command(command_name) if command_name else (None, None, None)
        )
        params = command.parameters.params if command and command.parameters else {}
        if "value" in params:
            return "value", params["value"]
        fixed = self._entity_def.command_values.get(role, {})
        candidates = [
            name
            for name, parameter in params.items()
            if not parameter.auto
            and parameter.default is None
            and name not in fixed
            and name not in self._param_sources()
        ]
        if len(candidates) == 1:
            return candidates[0], params[candidates[0]]
        return "value", None
