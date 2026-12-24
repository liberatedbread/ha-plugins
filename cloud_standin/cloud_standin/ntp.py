"""Minimal SNTP responder.

Gives devices that are cut off from the internet the time from this host's own
clock, which Home Assistant OS keeps synchronised.
"""

from __future__ import annotations

import asyncio
import struct
import time

from .dns import is_local_client

_UNIX_TO_NTP = 2_208_988_800
_PACKET = struct.Struct("!BBbbII4sQQQQ")
_MODE_CLIENT = 3
_MODE_SERVER = 4
# Deliberately high: any real time source a client also knows about should win.
_STRATUM = 10


def to_ntp(unix_time: float) -> int:
    """Convert Unix seconds to a 64-bit NTP timestamp."""
    seconds = int(unix_time)
    fraction = int((unix_time - seconds) * (1 << 32))
    return ((seconds + _UNIX_TO_NTP) & 0xFFFFFFFF) << 32 | fraction


def build_reply(request: bytes, received: float, now: float) -> bytes | None:
    """Answer a client request, or return None if it is not one."""
    if len(request) < _PACKET.size or request[0] & 0x7 != _MODE_CLIENT:
        return None
    version = (request[0] >> 3) & 0x7
    if not 1 <= version <= 4:
        return None
    client_transmit = struct.unpack_from("!Q", request, 40)[0]
    return _PACKET.pack(
        version << 3 | _MODE_SERVER,
        _STRATUM,
        request[2] if request[2] < 0x80 else 0,
        -20,
        0,
        0x00010000,  # one second of root dispersion
        b"\x7f\x7f\x01\x00",  # 127.127.1.0, the conventional local-clock refid
        to_ntp(now),
        client_transmit,
        to_ntp(received),
        to_ntp(now),
    )


class NtpProtocol(asyncio.DatagramProtocol):
    """UDP 123 listener."""

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        received = time.time()
        if is_local_client(addr[0]):
            reply = build_reply(data, received, time.time())
            if reply is not None:
                self._transport.sendto(reply, addr)
