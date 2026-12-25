"""Add-on options, validated into the shapes the services use."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Any

from . import aria, juicebox
from .dns import IPNetwork, Rule


class ConfigError(ValueError):
    """An option the user needs to fix."""


@dataclass(frozen=True)
class Config:
    """Validated options."""

    lan_address: str
    dns_enabled: bool
    upstream_dns: tuple[tuple[str, int], ...]
    rules: tuple[Rule, ...]
    ntp_enabled: bool
    http_port: int
    aria_enabled: bool
    aria_clients: tuple[IPNetwork, ...]
    aria_units: str
    aria_users: tuple[aria.User, ...]
    juicebox_enabled: bool
    juicebox_ports: tuple[int, ...]
    sengled_enabled: bool
    sengled_broker_host: str
    sengled_broker_port: int
    debug: bool

    @property
    def http_enabled(self) -> bool:
        """Return True when any HTTP service is on."""
        return self.aria_enabled or self.sengled_enabled


def load_config(options: dict[str, Any], detected_address: str | None) -> Config:
    """Validate *options*; raise :class:`ConfigError` naming the bad one."""
    lan_address = options.get("lan_address") or detected_address
    if not lan_address:
        raise ConfigError("lan_address: could not detect this host's address, please set it")
    try:
        ipaddress.IPv4Address(lan_address)
    except ValueError as err:
        raise ConfigError(f"lan_address: {err}") from err

    aria_enabled = bool(options.get("aria_enabled"))
    juicebox_enabled = bool(options.get("juicebox_enabled"))
    ntp_enabled = bool(options.get("ntp_enabled"))
    aria_clients = _networks("aria_clients", options.get("aria_clients"))
    if aria_enabled and not aria_clients:
        raise ConfigError(
            "aria_clients: list the scale's address. www.fitbit.com is a live website, "
            "so it must only be redirected for the scale"
        )

    rules = [_rule(item, lan_address) for item in options.get("redirects") or []]
    if aria_enabled:
        rules.append(Rule(aria.HOST, lan_address, clients=aria_clients))
    if juicebox_enabled:
        rules += [Rule(host, lan_address) for host in juicebox.HOSTS]
        rules += [Rule(host, None) for host in juicebox.BLOCKED_HOSTS]
    if ntp_enabled:
        rules += [
            Rule(host, lan_address, subdomains=True) for host in options.get("time_hosts") or []
        ]

    upstreams = tuple(_upstream(item) for item in options.get("upstream_dns") or [])
    if any(host == lan_address or host.startswith("127.") for host, _ in upstreams):
        raise ConfigError("upstream_dns: must not point back at this server")

    return Config(
        lan_address=lan_address,
        dns_enabled=bool(options.get("dns_enabled", True)),
        upstream_dns=upstreams,
        rules=tuple(rules),
        ntp_enabled=ntp_enabled,
        http_port=int(options.get("http_port") or 80),
        aria_enabled=aria_enabled,
        aria_clients=aria_clients,
        aria_units=options.get("aria_units") or "kg",
        aria_users=tuple(_user(item) for item in options.get("aria_users") or []),
        juicebox_enabled=juicebox_enabled,
        juicebox_ports=tuple(options.get("juicebox_ports") or (8042, 8047)),
        sengled_enabled=bool(options.get("sengled_enabled")),
        sengled_broker_host=options.get("sengled_broker_host") or lan_address,
        sengled_broker_port=int(options.get("sengled_broker_port") or 8883),
        debug=bool(options.get("debug_logging")),
    )


def _networks(option: str, values: list[str] | None) -> tuple[IPNetwork, ...]:
    try:
        return tuple(ipaddress.ip_network(value.strip(), strict=False) for value in values or [])
    except ValueError as err:
        raise ConfigError(f"{option}: {err}") from err


def _rule(item: dict[str, Any], lan_address: str) -> Rule:
    target = (item.get("target") or lan_address).strip()
    clients = [part for part in (item.get("clients") or "").split(",") if part.strip()]
    try:
        return Rule(
            item["host"],
            None if target == "block" else target,
            subdomains=bool(item.get("subdomains")),
            clients=_networks("redirects", clients),
        )
    except ConfigError:
        raise
    except ValueError as err:
        raise ConfigError(f"redirects: {err}") from err


def _upstream(value: str) -> tuple[str, int]:
    try:
        return str(ipaddress.ip_address(value.strip())), 53
    except ValueError as err:
        raise ConfigError(f"upstream_dns: {err}") from err


def _user(item: dict[str, Any]) -> aria.User:
    try:
        return aria.User(
            user_id=int(item["id"]),
            name=item["name"],
            min_weight_g=round(item["min_weight_kg"] * 1000),
            max_weight_g=round(item["max_weight_kg"] * 1000),
            age=int(item["age"]),
            height_mm=round(item["height_cm"] * 10),
        )
    except ValueError as err:
        raise ConfigError(f"aria_users: {err}") from err
