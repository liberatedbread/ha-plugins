"""HTTP listener standing in for the vendor web services."""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiohttp import web

from . import aria, sengled
from .config import Config
from .dns import client_in, is_local_client
from .hass import Publisher, read_json, state_topic, write_private_json

_LOGGER = logging.getLogger(__name__)
_MAX_BODY = 64 * 1024
_SERIAL = re.compile(r"[0-9A-F]{12}")

_SCALE_SENSORS = {
    "battery": {
        "name": "Battery",
        "device_class": "battery",
        "unit_of_measurement": "%",
        "entity_category": "diagnostic",
    },
    "last_upload": {
        "name": "Last upload",
        "device_class": "timestamp",
        "entity_category": "diagnostic",
    },
}
_PERSON_SENSORS = {
    "weight": {
        "name": "Weight",
        "device_class": "weight",
        "state_class": "measurement",
        "unit_of_measurement": "kg",
        "suggested_display_precision": 1,
    },
    "measured_at": {"name": "Last weigh-in", "device_class": "timestamp"},
}


class AriaService:
    """The register / validate / upload exchange of the original Aria scale."""

    def __init__(self, config: Config, publisher: Publisher, state_dir: Path) -> None:
        self._config = config
        self._publisher = publisher
        self._path = state_dir / "aria.json"
        self._last: dict[str, dict[str, int]] = read_json(self._path)
        self._announced: set[str] = set()

    def routes(self) -> list[web.RouteDef]:
        """Return the scale's three routes."""
        return [
            web.get("/scale/register", self._register),
            web.get("/scale/validate", self._validate),
            web.post("/scale/upload", self._upload),
        ]

    def _check_client(self, request: web.Request) -> None:
        if not client_in(request.remote or "0.0.0.0", self._config.aria_clients):
            _LOGGER.warning("Refused scale request from %s: not in aria_clients", request.remote)
            raise web.HTTPForbidden

    async def _register(self, request: web.Request) -> web.Response:
        self._check_client(request)
        self._check_serial(request)
        return web.Response()

    async def _validate(self, request: web.Request) -> web.StreamResponse:
        self._check_client(request)
        self._check_serial(request)
        # The original server answered this one chunked.
        response = web.StreamResponse()
        response.enable_chunked_encoding()
        await response.prepare(request)
        await response.write(b"T")
        await response.write_eof()
        return response

    @staticmethod
    def _check_serial(request: web.Request) -> None:
        if not _SERIAL.fullmatch(request.query.get("serialNumber", "")):
            raise web.HTTPBadRequest

    async def _upload(self, request: web.Request) -> web.Response:
        self._check_client(request)
        try:
            upload = aria.parse_upload(await request.read())
        except aria.AriaError as err:
            _LOGGER.warning("Rejected scale upload from %s: %s", request.remote, err)
            raise web.HTTPBadRequest from err
        now = int(time.time())
        self._record(upload, now)
        body = aria.build_response(now, self._config.aria_units, self._users())
        return web.Response(body=body, content_type="application/octet-stream")

    def _users(self) -> list[aria.User]:
        users = []
        for user in self._config.aria_users:
            last = self._last.get(str(user.user_id), {})
            users.append(
                aria.User(
                    user_id=user.user_id,
                    name=user.name,
                    min_weight_g=user.min_weight_g,
                    max_weight_g=user.max_weight_g,
                    age=user.age,
                    height_mm=user.height_mm,
                    last_weight_g=last.get("weight_g", 0),
                    last_timestamp=last.get("timestamp", 0),
                )
            )
        return users

    def _record(self, upload: aria.Upload, now: int) -> None:
        device_id = f"aria_{upload.serial.lower()}"
        if device_id not in self._announced:
            self._publisher.announce(
                device_id, "Aria scale", "Fitbit Aria FB201", _SCALE_SENSORS, durable=True
            )
            self._announced.add(device_id)
        self._publisher.publish(
            state_topic(device_id),
            {"battery": upload.battery_percent, "last_upload": _iso(now)},
            durable=True,
        )
        names = {user.user_id: user.name for user in self._config.aria_users}
        newest: dict[int, tuple[int, int]] = {}
        for item in upload.measurements:
            when = aria.measured_at(item, upload.device_clock, now)
            # Anyone the scale did not recognise shares the guest entity.
            user_id = item.user_id if item.user_id in names else 0
            if when >= newest.get(user_id, (0, 0))[0]:
                newest[user_id] = (when, item.weight_g)
        for user_id, (when, weight_g) in newest.items():
            if when < self._last.get(str(user_id), {}).get("timestamp", 0):
                continue  # A late upload must not replace a newer weigh-in.
            self._last[str(user_id)] = {"weight_g": weight_g, "timestamp": when}
            person_id = f"{device_id}_{user_id}"
            if person_id not in self._announced:
                name = f"Aria {names.get(user_id, 'guest')}"
                self._publisher.announce(
                    person_id, name, "Fitbit Aria FB201", _PERSON_SENSORS, durable=True
                )
                self._announced.add(person_id)
            self._publisher.publish(
                state_topic(person_id),
                {"weight": round(weight_g / 1000, 3), "measured_at": _iso(when)},
                durable=True,
            )
        if newest:
            write_private_json(self._path, self._last)
        _LOGGER.info("Scale uploaded %d weigh-in(s)", len(upload.measurements))


def _iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def build_app(config: Config, publisher: Publisher, state_dir: Path) -> web.Application:
    """Build the web application for the enabled services."""

    @web.middleware
    async def local_only(request: web.Request, handler: Any) -> web.StreamResponse:
        if not is_local_client(request.remote or "0.0.0.0"):
            raise web.HTTPForbidden
        return await handler(request)

    app = web.Application(client_max_size=_MAX_BODY, middlewares=[local_only])
    if config.aria_enabled:
        app.add_routes(AriaService(config, publisher, state_dir).routes())
    if config.sengled_enabled:

        async def bootstrap(request: web.Request) -> web.Response:
            reply = sengled.bootstrap_reply(
                request.path, config.sengled_broker_host, config.sengled_broker_port
            )
            if reply is None:
                raise web.HTTPNotFound
            return web.json_response(reply)

        app.router.add_route("*", "/{path:.*}", bootstrap)
    return app
