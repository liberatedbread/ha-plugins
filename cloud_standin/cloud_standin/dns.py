"""Redirecting DNS server.

Answers a short list of vendor names with a LAN address (or NXDOMAIN) and relays
everything else, untouched, to the configured upstreams.  With no upstream it
answers only its own names and refuses the rest.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
import struct
from collections.abc import Iterable
from dataclasses import dataclass, field

_LOGGER = logging.getLogger(__name__)

TYPE_A = 1
CLASS_IN = 1
RCODE_NOERROR = 0
RCODE_FORMERR = 1
RCODE_SERVFAIL = 2
RCODE_NXDOMAIN = 3
RCODE_NOTIMP = 4
RCODE_REFUSED = 5

_TTL = 60
_UPSTREAM_TIMEOUT = 3.0
_TCP_IDLE_TIMEOUT = 10.0
_MAX_IN_FLIGHT = 256
_HEADER = struct.Struct("!HHHHHH")

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class DnsFormatError(ValueError):
    """A query this server cannot parse."""


@dataclass(frozen=True)
class Question:
    """The single question of a query, plus its undecoded wire form."""

    name: str
    qtype: int
    qclass: int
    wire: bytes


@dataclass(frozen=True)
class Rule:
    """One redirected or blocked name.

    ``target`` is the IPv4 address to answer with; ``None`` means NXDOMAIN.
    ``clients`` limits the rule to those networks; empty means every client.
    """

    host: str
    target: str | None
    subdomains: bool = False
    clients: tuple[IPNetwork, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", self.host.strip().rstrip(".").lower())
        if not self.host:
            raise ValueError("a DNS rule needs a host name")
        if self.target is not None:
            ipaddress.IPv4Address(self.target)

    def matches(self, name: str, client: str) -> bool:
        """Return True when this rule answers *name* for *client*."""
        if name != self.host and not (self.subdomains and name.endswith(f".{self.host}")):
            return False
        return not self.clients or client_in(client, self.clients)


def normalize_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse an address, unwrapping IPv4-mapped IPv6 and dropping a zone id."""
    address = ipaddress.ip_address(value.split("%", 1)[0])
    return getattr(address, "ipv4_mapped", None) or address


def client_in(client: str, networks: Iterable[IPNetwork]) -> bool:
    """Return True when *client* falls in any of *networks*."""
    address = normalize_ip(client)
    return any(address in network for network in networks)


def is_local_client(client: str) -> bool:
    """Return True for LAN, link-local and loopback sources.

    Anything else is dropped, so a forwarded port cannot turn this into an open
    resolver.
    """
    address = normalize_ip(client)
    return address.is_private or address.is_loopback or address.is_link_local


def parse_query(packet: bytes) -> tuple[int, int, Question]:
    """Return ``(id, flags, question)`` for a standard one-question query."""
    if len(packet) < _HEADER.size:
        raise DnsFormatError("short header")
    query_id, flags, qdcount, _, _, _ = _HEADER.unpack_from(packet)
    if flags & 0x8000:
        raise DnsFormatError("not a query")
    if qdcount != 1:
        raise DnsFormatError("expected exactly one question")
    offset = _HEADER.size
    labels: list[str] = []
    while True:
        if offset >= len(packet):
            raise DnsFormatError("truncated name")
        length = packet[offset]
        offset += 1
        if length == 0:
            break
        if length > 63 or offset + length > len(packet):
            raise DnsFormatError("bad label")
        labels.append(packet[offset : offset + length].decode("latin-1").lower())
        offset += length
    if offset + 4 > len(packet) or offset - _HEADER.size > 255:
        raise DnsFormatError("bad question")
    qtype, qclass = struct.unpack_from("!HH", packet, offset)
    wire = packet[_HEADER.size : offset + 4]
    return query_id, flags, Question(".".join(labels), qtype, qclass, wire)


def build_response(
    query_id: int,
    flags: int,
    question: Question | None,
    rcode: int = RCODE_NOERROR,
    address: str | None = None,
) -> bytes:
    """Build a response, with one A record when *address* is given."""
    # QR + the client's opcode and RD bit + RA.
    out_flags = 0x8080 | (flags & 0x7900) | rcode
    answer = b""
    if address is not None:
        answer = struct.pack("!HHHIH", 0xC00C, TYPE_A, CLASS_IN, _TTL, 4)
        answer += ipaddress.IPv4Address(address).packed
    header = _HEADER.pack(query_id, out_flags, int(question is not None), int(bool(answer)), 0, 0)
    return header + (question.wire if question else b"") + answer


@dataclass
class Resolver:
    """Rule lookup plus upstream relay, independent of the transport."""

    rules: list[Rule] = field(default_factory=list)
    upstreams: list[tuple[str, int]] = field(default_factory=list)
    own_addresses: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        self._slots = asyncio.Semaphore(_MAX_IN_FLIGHT)

    def find_rule(self, name: str, client: str) -> Rule | None:
        """Return the most specific rule for *name*, or None to relay it.

        This host's own lookups are never rewritten: pointing it at itself would,
        for NTP names, have its clock follow itself.
        """
        address = normalize_ip(client)
        if address.is_loopback or str(address) in self.own_addresses:
            return None
        matches = [rule for rule in self.rules if rule.matches(name, client)]
        return max(matches, key=lambda r: (len(r.host), bool(r.clients)), default=None)

    async def resolve(self, packet: bytes, client: str, tcp: bool = False) -> bytes | None:
        """Answer one query; ``None`` means send nothing."""
        if not is_local_client(client):
            return None
        try:
            query_id, flags, question = parse_query(packet)
        except DnsFormatError as err:
            _LOGGER.debug("Malformed query from %s: %s", client, err)
            if len(packet) < _HEADER.size or packet[2] & 0x80:
                return None
            query_id, flags = struct.unpack_from("!HH", packet)
            return build_response(query_id, flags, None, RCODE_FORMERR)
        if (flags >> 11) & 0xF:
            return build_response(query_id, flags, question, RCODE_NOTIMP)

        rule = self.find_rule(question.name, client) if question.qclass == CLASS_IN else None
        if rule is not None:
            _LOGGER.info("%s asked for %s -> %s", client, question.name, rule.target or "blocked")
            if rule.target is None:
                return build_response(query_id, flags, question, RCODE_NXDOMAIN)
            # Any other type (AAAA, HTTPS) gets an empty answer, so a dual-stack
            # client falls back to the A record instead of the real vendor host.
            address = rule.target if question.qtype == TYPE_A else None
            return build_response(query_id, flags, question, address=address)

        if not self.upstreams:
            return build_response(query_id, flags, question, RCODE_REFUSED)
        async with self._slots:
            for upstream in self.upstreams:
                try:
                    async with asyncio.timeout(_UPSTREAM_TIMEOUT):
                        return await self._relay(packet, question, upstream, tcp)
                except (OSError, TimeoutError, asyncio.IncompleteReadError) as err:
                    _LOGGER.debug("Upstream %s failed: %r", upstream[0], err)
        return build_response(query_id, flags, question, RCODE_SERVFAIL)

    async def _relay(
        self, packet: bytes, question: Question, upstream: tuple[str, int], tcp: bool
    ) -> bytes:
        # A fresh id and source port per query keep off-path spoofing hard.
        relay_id = secrets.token_bytes(2)
        relayed = relay_id + packet[2:]
        if tcp:
            reply = await _exchange_tcp(relayed, upstream)
            if not _answers(reply, relay_id, question):
                raise OSError("mismatched upstream reply")
        else:
            reply = await _exchange_udp(relayed, upstream, relay_id, question)
        return packet[:2] + reply[2:]


def _answers(reply: bytes, relay_id: bytes, question: Question) -> bool:
    """Return True when *reply* is a response to exactly this relayed query."""
    if len(reply) < _HEADER.size or reply[:2] != relay_id or not reply[2] & 0x80:
        return False
    if reply[4:6] == b"\0\0":  # Some servers omit the question in error replies.
        return bool(reply[3] & 0x0F)
    echoed = reply[_HEADER.size : _HEADER.size + len(question.wire)]
    return echoed.lower() == question.wire.lower()


class _RelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, relay_id: bytes, question: Question) -> None:
        self._relay_id = relay_id
        self._question = question
        self.reply: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if not self.reply.done() and _answers(data, self._relay_id, self._question):
            self.reply.set_result(data)

    def error_received(self, exc: Exception) -> None:
        if not self.reply.done():
            self.reply.set_exception(exc)


async def _exchange_udp(
    packet: bytes, upstream: tuple[str, int], relay_id: bytes, question: Question
) -> bytes:
    transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: _RelayProtocol(relay_id, question), remote_addr=upstream
    )
    try:
        transport.sendto(packet)
        return await protocol.reply
    finally:
        transport.close()


async def _exchange_tcp(packet: bytes, upstream: tuple[str, int]) -> bytes:
    reader, writer = await asyncio.open_connection(*upstream)
    try:
        writer.write(struct.pack("!H", len(packet)) + packet)
        await writer.drain()
        (length,) = struct.unpack("!H", await reader.readexactly(2))
        return await reader.readexactly(length)
    finally:
        writer.close()


class _ServerProtocol(asyncio.DatagramProtocol):
    def __init__(self, resolver: Resolver) -> None:
        self._resolver = resolver
        self._tasks: set[asyncio.Task[None]] = set()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        if len(self._tasks) >= _MAX_IN_FLIGHT * 2:
            return
        task = asyncio.create_task(self._answer(data, addr))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, data: bytes, addr: tuple) -> None:
        reply = await self._resolver.resolve(data, addr[0])
        if reply is not None and not self._transport.is_closing():
            self._transport.sendto(reply, addr)


class DnsServer:
    """UDP and TCP listeners in front of a :class:`Resolver`."""

    def __init__(self, resolver: Resolver, host: str = "0.0.0.0", port: int = 53) -> None:
        self._resolver = resolver
        self._host = host
        self._port = port
        self._udp: asyncio.BaseTransport | None = None
        self._tcp: asyncio.Server | None = None

    async def start(self) -> None:
        """Bind both listeners."""
        self._tcp = await asyncio.start_server(self._handle_tcp, self._host, self._port)
        self._port = self._tcp.sockets[0].getsockname()[1]
        try:
            self._udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: _ServerProtocol(self._resolver), local_addr=(self._host, self._port)
            )
        except OSError:
            self._tcp.close()
            raise

    @property
    def port(self) -> int:
        """Return the bound port."""
        return self._port

    async def stop(self) -> None:
        """Close both listeners."""
        if self._udp:
            self._udp.close()
        if self._tcp:
            self._tcp.close()

    async def _handle_tcp(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        client = writer.get_extra_info("peername")[0]
        try:
            while True:
                async with asyncio.timeout(_TCP_IDLE_TIMEOUT):
                    (length,) = struct.unpack("!H", await reader.readexactly(2))
                    packet = await reader.readexactly(length)
                reply = await self._resolver.resolve(packet, client, tcp=True)
                if reply is None:
                    return
                writer.write(struct.pack("!H", len(reply)) + reply)
                await writer.drain()
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
