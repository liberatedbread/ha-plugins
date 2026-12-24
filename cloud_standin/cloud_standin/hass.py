"""Publishes readings to Home Assistant as MQTT-discovery entities.

Goes through Home Assistant's own ``mqtt.publish`` action, so no broker address
or credentials are needed here, only the MQTT integration.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)
_RETRY_SECONDS = 60
_TIMEOUT = aiohttp.ClientTimeout(total=10)


def write_private_json(path: Path, data: Any) -> None:
    """Atomically write *data* so only this user can read it."""
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(data, file)
    temporary.replace(path)


def read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object, treating a missing or damaged file as empty."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        _LOGGER.warning("Ignoring unreadable state file %s", path)
        return {}
    return data if isinstance(data, dict) else {}


class Publisher:
    """Retained-message publisher with a latest-value-wins queue.

    Durable messages also wait on disk until Home Assistant has accepted them:
    a scale that was told its upload succeeded will not send it again.  Streamed
    telemetry stays in memory, to spare the SD card.
    """

    def __init__(
        self, session: aiohttp.ClientSession, api_url: str, token: str, state_dir: Path
    ) -> None:
        self._session = session
        self._url = f"{api_url.rstrip('/')}/services/mqtt/publish"
        self._headers = {"Authorization": f"Bearer {token}"}
        self._path = state_dir / "pending.json"
        self._pending: dict[str, str] = read_json(self._path)
        self._durable: set[str] = set(self._pending)
        self._failing = False
        self._wake = asyncio.Event()

    def publish(self, topic: str, payload: Any, durable: bool = False) -> None:
        """Queue a retained JSON message, replacing any unsent one."""
        # Re-insert so messages go out in the order they were last queued.
        self._pending.pop(topic, None)
        self._pending[topic] = json.dumps(payload)
        if durable:
            self._durable.add(topic)
            self._save()
        self._wake.set()

    def _save(self) -> None:
        write_private_json(
            self._path, {t: p for t, p in self._pending.items() if t in self._durable}
        )

    def announce(
        self,
        device_id: str,
        name: str,
        model: str,
        sensors: dict[str, dict[str, Any]],
        durable: bool = False,
    ) -> None:
        """Queue discovery configs for a device's sensors."""
        for key, config in sensors.items():
            self.publish(
                f"homeassistant/sensor/{device_id}/{key}/config",
                {
                    "unique_id": f"{device_id}_{key}",
                    "state_topic": state_topic(device_id),
                    "value_template": f"{{{{ value_json.{key} | default(none) }}}}",
                    "device": {"identifiers": [device_id], "name": name, "model": model},
                    **config,
                },
                durable,
            )

    async def run(self) -> None:
        """Send queued messages forever, retrying while Home Assistant is away."""
        while True:
            self._wake.clear()
            if await self.flush():
                await self._wake.wait()
            else:
                await asyncio.sleep(_RETRY_SECONDS)

    async def flush(self) -> bool:
        """Send everything queued; return False if anything has to wait."""
        for topic, payload in list(self._pending.items()):
            try:
                async with self._session.post(
                    self._url,
                    json={"topic": topic, "payload": payload, "retain": True},
                    headers=self._headers,
                    timeout=_TIMEOUT,
                ) as response:
                    response.raise_for_status()
            except (aiohttp.ClientError, TimeoutError) as err:
                _LOGGER.log(
                    logging.DEBUG if self._failing else logging.WARNING,
                    "Home Assistant did not accept a reading (%s); will retry. "
                    "Is the MQTT integration set up?",
                    getattr(err, "status", None) or type(err).__name__,
                )
                self._failing = True
                return False
            self._failing = False
            # A newer value may have been queued while this one was in flight.
            if self._pending.get(topic) == payload:
                del self._pending[topic]
                if topic in self._durable:
                    self._durable.discard(topic)
                    self._save()
        return True


def state_topic(device_id: str) -> str:
    """Return the topic carrying a device's JSON state."""
    return f"cloud_standin/{device_id}/state"
