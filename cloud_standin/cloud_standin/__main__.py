"""Entry point: start the enabled services and run until stopped."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import sys
from pathlib import Path

import aiohttp
from aiohttp import web

from .config import Config, ConfigError, load_config
from .dns import DnsServer, Resolver
from .hass import Publisher, state_topic
from .juicebox import JuiceBoxProtocol, Status
from .ntp import NtpProtocol
from .web import build_app

_LOGGER = logging.getLogger("cloud_standin")

_JUICEBOX_SENSORS = {
    "status": {"name": "Status"},
    "voltage": {
        "name": "Voltage",
        "device_class": "voltage",
        "state_class": "measurement",
        "unit_of_measurement": "V",
    },
    "current": {
        "name": "Current",
        "device_class": "current",
        "state_class": "measurement",
        "unit_of_measurement": "A",
    },
    "frequency": {
        "name": "Frequency",
        "device_class": "frequency",
        "state_class": "measurement",
        "unit_of_measurement": "Hz",
        "entity_category": "diagnostic",
    },
    "temperature": {
        "name": "Temperature",
        "device_class": "temperature",
        "state_class": "measurement",
        "unit_of_measurement": "°C",
        "entity_category": "diagnostic",
    },
    "lifetime_energy": {
        "name": "Lifetime energy",
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "Wh",
    },
    "session_energy": {
        "name": "Session energy",
        "device_class": "energy",
        "state_class": "total_increasing",
        "unit_of_measurement": "Wh",
    },
    "online_limit": {
        "name": "Online current limit",
        "device_class": "current",
        "unit_of_measurement": "A",
        "entity_category": "diagnostic",
    },
    "offline_limit": {
        "name": "Offline current limit",
        "device_class": "current",
        "unit_of_measurement": "A",
        "entity_category": "diagnostic",
    },
    "rating": {
        "name": "Rated current",
        "device_class": "current",
        "unit_of_measurement": "A",
        "entity_category": "diagnostic",
    },
}
# Idle units report every 30 s; well past that, the reading is stale.
_JUICEBOX_EXPIRE_SECONDS = 300


def detect_lan_address() -> str | None:
    """Return the source address of the default route.  Sends no traffic."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return None
        return probe.getsockname()[0]


def juicebox_handler(publisher: Publisher):
    """Return a callback that publishes each decoded charger status."""
    announced: set[str] = set()

    def on_status(status: Status) -> None:
        device_id = f"juicebox_{status.unit_id}"
        if device_id not in announced:
            sensors = {
                key: {**config, "expire_after": _JUICEBOX_EXPIRE_SECONDS}
                for key, config in _JUICEBOX_SENSORS.items()
            }
            publisher.announce(device_id, "JuiceBox", f"JuiceBox ({status.version})", sensors)
            announced.add(device_id)
        publisher.publish(state_topic(device_id), status.values)

    return on_status


async def serve(config: Config, session: aiohttp.ClientSession, state_dir: Path) -> None:
    """Start every enabled service, then wait to be cancelled."""
    loop = asyncio.get_running_loop()
    publisher = Publisher(
        session,
        os.environ.get("HASS_API_URL", "http://supervisor/core/api"),
        os.environ.get("HASS_TOKEN") or os.environ.get("SUPERVISOR_TOKEN", ""),
        state_dir,
    )
    if config.dns_enabled:
        resolver = Resolver(
            list(config.rules), list(config.upstream_dns), frozenset({config.lan_address})
        )
        with _binding("DNS", 53):
            await DnsServer(resolver).start()
        for rule in config.rules:
            _LOGGER.info("DNS: %s -> %s", rule.host, rule.target or "blocked")
        if not config.upstream_dns:
            _LOGGER.info("DNS: no upstream_dns set, so every other name is refused")
    if config.ntp_enabled:
        with _binding("NTP", 123):
            await loop.create_datagram_endpoint(NtpProtocol, local_addr=("0.0.0.0", 123))
    if config.juicebox_enabled:
        on_status = juicebox_handler(publisher)
        for port in config.juicebox_ports:
            with _binding("JuiceBox", port):
                await loop.create_datagram_endpoint(
                    lambda: JuiceBoxProtocol(on_status), local_addr=("0.0.0.0", port)
                )
    if config.http_enabled:
        # No access log: the scale puts its token and Wi-Fi name in query strings.
        runner = web.AppRunner(build_app(config, publisher, state_dir), access_log=None)
        await runner.setup()
        with _binding("HTTP", config.http_port):
            await web.TCPSite(runner, "0.0.0.0", config.http_port).start()
    _LOGGER.info("Ready on %s", config.lan_address)
    await publisher.run()


class _binding:  # noqa: N801 - reads as a statement at the call site
    """Turn a failed bind into an error that names the service and port."""

    def __init__(self, service: str, port: int) -> None:
        self._what = f"{service} port {port}"

    def __enter__(self) -> None:
        return None

    def __exit__(self, _type: object, err: BaseException | None, _tb: object) -> None:
        if isinstance(err, OSError):
            raise ConfigError(
                f"cannot listen on {self._what}: {err.strerror or err}. "
                "Another add-on may be using it"
            ) from err


async def main() -> int:
    """Run the add-on."""
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    options = json.loads((data_dir / "options.json").read_text(encoding="utf-8"))
    logging.basicConfig(
        level=logging.DEBUG if options.get("debug_logging") else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        config = load_config(options, detect_lan_address())
        async with aiohttp.ClientSession() as session:
            task = asyncio.create_task(serve(config, session, data_dir))
            for number in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(number, task.cancel)
            await task
    except ConfigError as err:
        _LOGGER.error("%s", err)
        return 1
    except asyncio.CancelledError:
        _LOGGER.info("Stopped")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
