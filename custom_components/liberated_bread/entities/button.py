"""Button entities for Liberated Bread."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from ..ble.manager import LiberatedBreadManager
from ..wifi.manager import LiberatedBreadWifiManager
from .base import LiberatedBreadEntity


async def async_setup_entry_entities(
    manager: LiberatedBreadManager | LiberatedBreadWifiManager,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create button entities from spec declarations."""
    if isinstance(manager, LiberatedBreadWifiManager):
        # No bundled Wi-Fi spec declares a button yet.
        return
    async_add_entities(
        LiberatedBreadButtonEntity(address, device.name, device.spec, entity_def, manager)
        for address, device in manager.devices.items()
        for entity_def in device.spec.entities
        # A button whose command was withheld for safety would do nothing.
        if entity_def.platform == "button" and entity_def.commands.get("press")
    )


class LiberatedBreadButtonEntity(LiberatedBreadEntity, ButtonEntity):
    """Spec-driven BLE button entity."""

    async def async_press(self) -> None:
        """Send the button's command."""
        await self.async_send_role("press")
