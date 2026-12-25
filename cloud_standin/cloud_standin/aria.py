"""Original Fitbit Aria (FB201, protocol v3) wire format.

Layouts come from the ``fitbit-aria-fb201`` protocol spec.  The envelope is
capture-backed; the 32-byte measurement record is community-reported, so only
its weight, time and user fields are surfaced.
"""

from __future__ import annotations

import binascii
import struct
from dataclasses import dataclass

HOST = "www.fitbit.com"
UNITS = {"lb": 0, "st": 1, "kg": 2}

_PROTOCOL_VERSION = 3
_REQUEST_HEADER = struct.Struct("<II6s16sIIII")
_MEASUREMENT = struct.Struct("<8I")
_RESPONSE_HEADER = struct.Struct("<IBBBI")
_USER = struct.Struct("<I16s20sIIIB7I")
_CRC = struct.Struct("<H")
_STATUS_CONFIGURED = 0x32
_NAME_LENGTH = 20
_UINT32_MAX = 0xFFFFFFFF


class AriaError(ValueError):
    """An upload that is not a valid protocol-v3 envelope."""


@dataclass(frozen=True)
class Measurement:
    """One weigh-in, timestamped by the scale's own clock."""

    user_id: int
    weight_g: int
    timestamp: int


@dataclass(frozen=True)
class Upload:
    """A decoded upload.  The scale's auth code is deliberately not kept."""

    serial: str
    battery_percent: int
    firmware_version: int
    device_clock: int
    measurements: tuple[Measurement, ...]


@dataclass(frozen=True)
class User:
    """A profile sent to the scale so it can tell people apart by weight."""

    user_id: int
    name: str
    min_weight_g: int
    max_weight_g: int
    age: int
    height_mm: int
    last_weight_g: int = 0
    last_timestamp: int = 0

    def __post_init__(self) -> None:
        if not 0 < self.user_id <= _UINT32_MAX:
            raise ValueError("Aria user id must be between 1 and 4294967295")
        if not self.name.isascii() or not 0 < len(self.name) <= _NAME_LENGTH:
            raise ValueError("Aria user name must be 1-20 ASCII characters")
        if not 0 <= self.min_weight_g < self.max_weight_g <= _UINT32_MAX:
            raise ValueError("Aria minimum weight must be below the maximum")


def crc16(data: bytes) -> int:
    """CRC-16/XMODEM."""
    return binascii.crc_hqx(data, 0)


def parse_upload(body: bytes) -> Upload:
    """Validate and decode an upload body."""
    minimum = _REQUEST_HEADER.size + _CRC.size
    if len(body) < minimum:
        raise AriaError("upload is too short")
    version, battery, mac, _auth, firmware, _unknown, clock, count = _REQUEST_HEADER.unpack_from(
        body
    )
    if version != _PROTOCOL_VERSION:
        raise AriaError(f"unsupported protocol version {version}")
    if len(body) != minimum + _MEASUREMENT.size * count:
        raise AriaError("upload length does not match its measurement count")
    if _CRC.unpack(body[-_CRC.size :])[0] != crc16(body[: -_CRC.size]):
        raise AriaError("upload checksum mismatch")
    records = _MEASUREMENT.iter_unpack(body[_REQUEST_HEADER.size : -_CRC.size])
    return Upload(
        serial=mac.hex().upper(),
        battery_percent=battery,
        firmware_version=firmware,
        device_clock=clock,
        measurements=tuple(
            Measurement(user_id=user_id, weight_g=weight, timestamp=timestamp)
            for _id2, _impedance, weight, timestamp, user_id, *_ in records
        ),
    )


def build_response(server_time: int, units: str, users: list[User]) -> bytes:
    """Build the upload reply: current time, display units and user table."""
    body = _RESPONSE_HEADER.pack(server_time, UNITS[units], _STATUS_CONFIGURED, 1, len(users))
    for user in users:
        body += _USER.pack(
            user.user_id,
            bytes(16),
            user.name.encode("ascii").ljust(_NAME_LENGTH),
            user.min_weight_g,
            user.max_weight_g,
            user.age,
            0,  # gender code: the captured value has no confirmed meaning
            user.height_mm,
            0,  # weight1
            0,  # body fat
            0,  # covariance
            user.last_weight_g,
            user.last_timestamp,
            0,
        )
    body += bytes(8)
    trailer = 0x19 + 0x4D * len(users)
    return body + _CRC.pack(crc16(body)) + _CRC.pack(trailer & 0xFFFF)


def measured_at(measurement: Measurement, device_clock: int, server_time: int) -> int:
    """Return when a weigh-in happened, correcting for a wrong scale clock."""
    age = device_clock - measurement.timestamp
    return server_time - age if age >= 0 else server_time
