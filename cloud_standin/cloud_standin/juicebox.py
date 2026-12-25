"""Enel X / eMotorWerks JuiceBox telemetry receiver.

Read-only on purpose.  Answering the charger is what sets its charging current,
so this never sends a byte: an unanswered unit stays at the offline limit its
installer configured, exactly as it has since the vendor servers went away.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .dns import is_local_client

_LOGGER = logging.getLogger(__name__)

HOSTS = (
    "jbv1.emotorwerks.com",
    "juicenet-udp-prod3-usa.enelx.com",
    "juicenet-udp-prod4-exw.enelx.com",
)
# Its reply is what switches a unit to the encrypted, undecodable protocol.
BLOCKED_HOSTS = ("directory-api.emotorwerks.com",)

# Digit 24 is Z; the letter O never appears.
_CRC_ALPHABET = "0123456789ABCDEFGHIJKLMNZPQRSTUVWXY"
_LINE = re.compile(r"(?P<payload>(?P<id>\d{28}):(?P<body>[^!]*))!(?P<crc>[0-9A-Z]{3})[:$]?\s*")
_TOKEN = re.compile(r"(?P<key>[A-Za-z])(?P<value>-?\d+)")
_ENCRYPTED = re.compile(rb"^\d{28}:(v09e|v08)")
_STATUS = {0: "unplugged", 1: "plugged_in", 2: "charging", 5: "error"}
_SCALED = {
    "V": ("voltage", 0.1, 1),
    "A": ("current", 0.1, 1),
    "f": ("frequency", 0.01, 2),
    "T": ("temperature", 1, 0),
    "L": ("lifetime_energy", 1, 0),
    "E": ("session_energy", 1, 0),
    "M": ("online_limit", 1, 0),
    "C": ("offline_limit", 1, 0),
    "m": ("rating", 1, 0),
}


class JuiceBoxError(ValueError):
    """A datagram that is not a valid plaintext status line."""


@dataclass(frozen=True)
class Status:
    """One decoded status line."""

    unit_id: str
    version: str
    values: dict[str, Any]


def crc(payload: str) -> str:
    """Return the three base-35 characters that protect *payload*."""
    value = 0
    for char in payload:
        value = (value ^ ((value << 5) + (value >> 2) + ord(char))) & 0xFFFF
    value %= 35**3
    digits = ""
    for _ in range(3):
        value, digit = divmod(value, 35)
        digits += _CRC_ALPHABET[digit]
    return digits


def parse_status(datagram: bytes) -> Status:
    """Decode a status line, rejecting anything whose hash does not match."""
    try:
        line = datagram.decode("ascii")
    except UnicodeDecodeError as err:
        raise JuiceBoxError("not ASCII") from err
    match = _LINE.fullmatch(line)
    if match is None:
        raise JuiceBoxError("not a status line")
    if crc(match["payload"]) != match["crc"]:
        raise JuiceBoxError("hash mismatch")
    version, *tokens = match["body"].split(",")
    if not version.startswith("v"):
        raise JuiceBoxError("not a status line")
    raw = {
        token["key"]: int(token["value"])
        for token in map(_TOKEN.fullmatch, tokens)
        if token is not None
    }
    if "S" not in raw:
        raise JuiceBoxError("no status field")
    values: dict[str, Any] = {"status": _STATUS.get(raw["S"], f"unknown_{raw['S']}")}
    for key, (name, scale, digits) in _SCALED.items():
        if key in raw:
            value = raw[key] * scale
            values[name] = round(value, digits) if digits else value
    if raw["S"] == 0:
        values.setdefault("current", 0.0)  # Omitted on the wire while unplugged.
    return Status(match["id"], version, values)


class JuiceBoxProtocol(asyncio.DatagramProtocol):
    """UDP listener that decodes status lines and never replies."""

    def __init__(self, on_status: Callable[[Status], None]) -> None:
        self._on_status = on_status
        self._warned: set[str] = set()

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        client = addr[0]
        if not is_local_client(client):
            return
        if _ENCRYPTED.match(data):
            if client not in self._warned:
                self._warned.add(client)
                _LOGGER.warning(
                    "JuiceBox at %s is sending the encrypted protocol, which cannot be "
                    "decoded. Cut its internet access and power-cycle it.",
                    client,
                )
            return
        try:
            status = parse_status(data)
        except JuiceBoxError as err:
            _LOGGER.debug("Ignoring datagram from %s: %s", client, err)
            return
        self._on_status(status)
