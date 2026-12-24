"""Tests for the Cloud Stand-In add-on: codecs, DNS policy and live sockets."""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import sys
import time
from pathlib import Path

import aiohttp
import pytest
import yaml
from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "cloud_standin"
sys.path.insert(0, str(ADDON))

from cloud_standin.__main__ import juicebox_handler  # noqa: E402
from cloud_standin.config import ConfigError, load_config  # noqa: E402
from cloud_standin.hass import Publisher  # noqa: E402
from cloud_standin.web import build_app  # noqa: E402

from cloud_standin import aria, dns, juicebox, ntp, sengled  # noqa: E402

LAN = "192.168.1.10"
SCALE = "192.168.1.77"

# Synthetic vectors from the fitbit-aria-fb201 protocol spec.
EMPTY_UPLOAD = bytes.fromhex(
    "03000000570000000000 5e005357 a0a1a2a3a4a5a6a7a8a9aaabacadaeaf"
    "25000000 21000000 00f15365 00000000 6f15"
)
WEIGHT_UPLOAD = bytes.fromhex(
    "03000000570000000000 5e005357 a0a1a2a3a4a5a6a7a8a9aaabacadaeaf"
    "25000000 21000000 00f15365 01000000"
    "02000000 d2040000 e8fd0000 32f15365 32790600 204e0000 00000000 bc4d0000 de0b"
)
ONE_USER_RESPONSE = bytes.fromhex(
    "64f15365 02 32 01 01000000 32790600" + "00" * 16 + "4578616d706c65205573657220202020"
    "20202020 60ea0000 f8240100 1e000000 00 d6060000 00000000 204e0000 00000000 70110100"
    "00f15365 00000000 0000000000000000 ff4b 6600"
)
JUICEBOX_LINE = (
    b"0910000000000000000000004242:v09u,s001,F31,u00412974,V2400,L00004262804,S02,T28,"
    b"M0024,C0040,m0040,t09,i23,e-0001,f5990,r99,b000,B0000000,P0,E0004501,A00161,p0996!ZYK:"
)


def query(name: str, qtype: int = 1, query_id: int = 0x1234) -> bytes:
    labels = b"".join(bytes([len(p)]) + p.encode() for p in name.split("."))
    return struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0) + labels + struct.pack(
        "!BHH", 0, qtype, 1
    )


def rcode(reply: bytes) -> int:
    return reply[3] & 0xF


def answers(reply: bytes) -> int:
    return struct.unpack_from("!H", reply, 6)[0]


def reseal(body: bytes) -> bytes:
    return body + struct.pack("<H", aria.crc16(body))


# --- DNS ---------------------------------------------------------------------


@pytest.fixture
def resolver() -> dns.Resolver:
    config = load_config(
        {"aria_enabled": True, "aria_clients": [SCALE], "juicebox_enabled": True}, LAN
    )
    return dns.Resolver(list(config.rules), own_addresses=frozenset({LAN}))


async def test_redirect_answers_scoped_client_only(resolver) -> None:
    reply = await resolver.resolve(query("WWW.fitbit.com"), SCALE)
    assert reply[:2] == b"\x12\x34" and answers(reply) == 1
    assert reply[-4:] == bytes([192, 168, 1, 10])
    # Everyone else must keep reaching the real website.
    other = await resolver.resolve(query("www.fitbit.com"), "192.168.1.5")
    assert rcode(other) == dns.RCODE_REFUSED and answers(other) == 0


async def test_redirected_name_has_no_ipv6_escape(resolver) -> None:
    reply = await resolver.resolve(query("www.fitbit.com", qtype=28), SCALE)
    assert rcode(reply) == dns.RCODE_NOERROR and answers(reply) == 0


async def test_blocked_name_is_nxdomain(resolver) -> None:
    reply = await resolver.resolve(query("directory-api.emotorwerks.com"), "192.168.1.5")
    assert rcode(reply) == dns.RCODE_NXDOMAIN


async def test_non_lan_client_gets_nothing(resolver) -> None:
    assert await resolver.resolve(query("jbv1.emotorwerks.com"), "8.8.8.8") is None


@pytest.mark.parametrize("own", [LAN, "127.0.0.1", "::ffff:192.168.1.10"])
def test_own_lookups_are_never_redirected(own) -> None:
    config = load_config({"ntp_enabled": True, "time_hosts": ["pool.ntp.org"]}, LAN)
    resolver = dns.Resolver(list(config.rules), own_addresses=frozenset({LAN}))
    assert resolver.find_rule("0.pool.ntp.org", own) is None
    assert resolver.find_rule("0.pool.ntp.org", SCALE).target == LAN


def test_rule_specificity_and_label_boundary() -> None:
    broad = dns.Rule("example.com", None, subdomains=True)
    exact = dns.Rule("api.example.com", LAN)
    resolver = dns.Resolver([broad, exact])
    assert resolver.find_rule("api.example.com", SCALE) is exact
    assert resolver.find_rule("x.example.com", SCALE) is broad
    assert resolver.find_rule("notexample.com", SCALE) is None


@pytest.mark.parametrize(
    "packet",
    [
        query("a.b")[:14],
        query("a.b")[:4] + b"\0\2" + query("a.b")[6:],
        struct.pack("!HHHHHH", 1, 0, 1, 0, 0, 0) + b"\xc0\x0c\0\1\0\1",
    ],
)
async def test_malformed_query_is_formerr(resolver, packet) -> None:
    assert rcode(await resolver.resolve(packet, SCALE)) == dns.RCODE_FORMERR


async def test_responses_are_never_answered(resolver) -> None:
    packet = bytearray(query("a.b"))
    packet[2] |= 0x80
    assert await resolver.resolve(bytes(packet), SCALE) is None
    assert await resolver.resolve(b"\0", SCALE) is None


class _Upstream(asyncio.DatagramProtocol):
    """Fake upstream that sends a spoofed reply before the real one."""

    def __init__(self) -> None:
        self.ids: list[bytes] = []

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data, addr) -> None:
        self.ids.append(data[:2])
        query_id, flags, question = dns.parse_query(data)
        self.transport.sendto(
            dns.build_response(query_id ^ 1, flags, question, address="6.6.6.6"), addr
        )
        self.transport.sendto(
            dns.build_response(query_id, flags, question, address="93.184.216.34"), addr
        )


async def test_server_relays_over_real_udp_and_fails_over(socket_enabled) -> None:
    loop = asyncio.get_running_loop()
    transport, upstream = await loop.create_datagram_endpoint(
        _Upstream, local_addr=("127.0.0.1", 0)
    )
    live = transport.get_extra_info("sockname")
    # Port 1 refuses, so the first upstream fails fast.
    resolver = dns.Resolver(upstreams=[("127.0.0.1", 1), live])
    server = dns.DnsServer(resolver, "127.0.0.1", 0)
    await server.start()
    try:
        _, _, question = dns.parse_query(query("example.com"))
        client, protocol = await loop.create_datagram_endpoint(
            lambda: dns._RelayProtocol(b"\x12\x34", question),
            remote_addr=("127.0.0.1", server.port),
        )
        client.sendto(query("example.com"))
        reply = await asyncio.wait_for(protocol.reply, 5)
        client.close()
        assert reply[-4:] == bytes([93, 184, 216, 34])
        assert upstream.ids != [b"\x12\x34"]  # The relay picked its own id.
    finally:
        await server.stop()
        transport.close()


async def test_server_answers_over_tcp(socket_enabled) -> None:
    resolver = dns.Resolver([])
    server = dns.DnsServer(resolver, "127.0.0.1", 0)
    await server.start()
    try:
        reply = await dns._exchange_tcp(query("a.b"), ("127.0.0.1", server.port))
        assert rcode(reply) == dns.RCODE_REFUSED
    finally:
        await server.stop()


async def test_dead_upstream_is_servfail(socket_enabled) -> None:
    resolver = dns.Resolver(upstreams=[("127.0.0.1", 1)])
    assert rcode(await resolver.resolve(query("a.b"), SCALE)) == dns.RCODE_SERVFAIL


# --- Configuration -----------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"aria_enabled": True}, "aria_clients"),
        ({"upstream_dns": [LAN]}, "upstream_dns"),
        ({"upstream_dns": ["dns.example"]}, "upstream_dns"),
        ({"redirects": [{"host": "a.b", "target": "nope"}]}, "redirects"),
        ({"redirects": [{"host": "a.b", "clients": "bad"}]}, "redirects"),
        ({"lan_address": "nope"}, "lan_address"),
    ],
)
def test_bad_options_name_the_option(options, message) -> None:
    with pytest.raises(ConfigError, match=message):
        load_config(options, LAN)


def test_default_options_load_and_match_schema() -> None:
    manifest = yaml.safe_load((ADDON / "config.yaml").read_text())
    config = load_config(manifest["options"], LAN)
    assert not config.http_enabled and config.rules == ()
    assert set(manifest["options"]) <= set(manifest["schema"])
    names = yaml.safe_load((ADDON / "translations/en.yaml").read_text())["configuration"]
    assert set(names) == set(manifest["schema"])


def test_custom_redirect_target_and_block() -> None:
    config = load_config(
        {
            "redirects": [
                {
                    "host": "picobrew.com",
                    "target": "192.168.1.20",
                    "clients": f"{SCALE}, 10.0.0.0/8",
                },
                {"host": "ads.example", "target": "block", "subdomains": True},
                {"host": "here.example"},
            ]
        },
        LAN,
    )
    assert [rule.target for rule in config.rules] == ["192.168.1.20", None, LAN]
    assert config.rules[0].matches("picobrew.com", "10.1.1.1")


# --- NTP ---------------------------------------------------------------------


def test_ntp_reply_round_trip() -> None:
    request = bytes([4 << 3 | 3, 0, 6, 0]) + bytes(36) + struct.pack("!Q", 0x1122334455667788)
    reply = ntp.build_reply(request, 1_700_000_000.25, 1_700_000_000.5)
    assert reply[0] == 4 << 3 | 4 and len(reply) == 48
    assert struct.unpack_from("!Q", reply, 24)[0] == 0x1122334455667788
    seconds, fraction = struct.unpack_from("!II", reply, 40)
    assert seconds - 2_208_988_800 == 1_700_000_000 and fraction == 1 << 31


def test_ntp_ignores_non_client_modes() -> None:
    # Answering a server-mode packet would let two servers ping-pong forever.
    assert ntp.build_reply(bytes([4 << 3 | 4]) + bytes(47), 0, 0) is None
    assert ntp.build_reply(b"\x23", 0, 0) is None


# --- JuiceBox ----------------------------------------------------------------


def test_juicebox_status_line() -> None:
    status = juicebox.parse_status(JUICEBOX_LINE)
    assert status.unit_id == "0910000000000000000000004242"
    assert status.values == {
        "status": "charging",
        "voltage": 240.0,
        "current": 16.1,
        "frequency": 59.9,
        "temperature": 28,
        "lifetime_energy": 4262804,
        "session_energy": 4501,
        "online_limit": 24,
        "offline_limit": 40,
        "rating": 40,
    }


@pytest.mark.parametrize(
    "frame",
    # Published captures of the real server's replies.
    [
        "CMD41325A0040M040C006S638!5N5",
        "CMD31353A0000M010C244S741!2B3",
        "CMD41301A29M40C242S075!TJ5",
    ],
)
def test_juicebox_crc_matches_captures(frame) -> None:
    payload, expected = frame.split("!")
    assert juicebox.crc(payload) == expected


def test_juicebox_rejects_tampering_and_never_replies() -> None:
    with pytest.raises(juicebox.JuiceBoxError):
        juicebox.parse_status(JUICEBOX_LINE.replace(b"V2400", b"V2401"))
    seen = []
    # No transport is attached, so any attempt to send would raise.
    protocol = juicebox.JuiceBoxProtocol(seen.append)
    protocol.datagram_received(JUICEBOX_LINE, (SCALE, 8042))
    protocol.datagram_received(JUICEBOX_LINE, ("8.8.8.8", 8042))
    protocol.datagram_received(b"\xff\x00", (SCALE, 8042))
    assert len(seen) == 1


def test_juicebox_encrypted_unit_warns_once(caplog) -> None:
    protocol = juicebox.JuiceBoxProtocol(lambda _: pytest.fail("decoded"))
    frame = b"0910000000000000000000004242:v09e,\x01\x02"
    with caplog.at_level(logging.WARNING):
        protocol.datagram_received(frame, (SCALE, 8047))
        protocol.datagram_received(frame, (SCALE, 8047))
    assert len(caplog.records) == 1


# --- Aria codec --------------------------------------------------------------


def test_aria_spec_vectors() -> None:
    assert aria.crc16(b"123456789") == 0x31C3
    assert aria.parse_upload(EMPTY_UPLOAD).measurements == ()
    upload = aria.parse_upload(WEIGHT_UPLOAD)
    assert upload.serial == "00005E005357" and upload.battery_percent == 87
    assert upload.measurements == (aria.Measurement(424242, 65000, 1700000050),)


def test_aria_response_matches_captured_layout() -> None:
    user = aria.User(424242, "Example User", 60000, 75000, 30, 1750, 70000, 1700000000)
    reply = aria.build_response(1700000100, "kg", [user])
    assert len(reply) == len(ONE_USER_RESPONSE) == 104
    # The spec vector also carries a 20% body-fat figure, which is not tracked here.
    expected = bytearray(ONE_USER_RESPONSE)
    expected[11 + 61 : 11 + 65] = bytes(4)
    expected[-4:-2] = struct.pack("<H", aria.crc16(bytes(expected[:-4])))
    assert reply == bytes(expected)
    assert aria.build_response(1700000100, "kg", []) == bytes.fromhex(
        "64f15365023201000000000000000000000000e9121900"
    )


@pytest.mark.parametrize(
    "body",
    [
        EMPTY_UPLOAD[:-1],
        EMPTY_UPLOAD + b"\0",
        EMPTY_UPLOAD[:-1] + b"\0",
        reseal(b"\4" + EMPTY_UPLOAD[1:-2]),
        reseal(EMPTY_UPLOAD[:42] + b"\xff\xff\xff\xff"),
    ],
)
def test_aria_rejects_bad_uploads(body) -> None:
    with pytest.raises(aria.AriaError):
        aria.parse_upload(body)


# --- HTTP and publishing, over real sockets ----------------------------------


class _FakeHass:
    """Just enough of the Home Assistant API to accept mqtt.publish."""

    def __init__(self) -> None:
        self.accept = True
        self.messages: dict[str, dict] = {}
        self.tokens: set[str] = set()

    async def handle(self, request: web.Request) -> web.Response:
        self.tokens.add(request.headers["Authorization"])
        if not self.accept:
            return web.Response(status=400)
        body = await request.json()
        assert body["retain"] is True
        self.messages[body["topic"]] = json.loads(body["payload"])
        return web.json_response([])


async def _listen(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"


@pytest.fixture
async def rig(tmp_path, socket_enabled):
    hass = _FakeHass()
    hass_app = web.Application()
    hass_app.router.add_post("/api/services/mqtt/publish", hass.handle)
    hass_runner, hass_url = await _listen(hass_app)
    config = load_config(
        {
            "aria_enabled": True,
            "aria_clients": ["127.0.0.1"],
            "aria_users": [
                {
                    "id": 424242,
                    "name": "Example User",
                    "min_weight_kg": 60,
                    "max_weight_kg": 75,
                    "age": 30,
                    "height_cm": 175,
                }
            ],
            "sengled_enabled": True,
        },
        LAN,
    )
    async with aiohttp.ClientSession() as session:
        publisher = Publisher(session, f"{hass_url}/api", "token", tmp_path)
        runner, url = await _listen(build_app(config, publisher, tmp_path))
        yield hass, publisher, session, url, config, f"{hass_url}/api"
        await runner.cleanup()
    await hass_runner.cleanup()


async def test_aria_exchange_end_to_end(rig, tmp_path) -> None:
    hass, publisher, session, url, _, _ = rig
    query_string = "serialNumber=00005E005357&token=ExampleToken00000001"
    async with session.get(f"{url}/scale/register?{query_string}&ssid=ExampleHome") as reply:
        assert (reply.status, await reply.read()) == (200, b"")
    async with session.get(f"{url}/scale/validate?{query_string}") as reply:
        assert await reply.read() == b"T"
        assert reply.headers["Transfer-Encoding"] == "chunked"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    async with session.post(f"{url}/scale/upload", data=WEIGHT_UPLOAD, headers=headers) as reply:
        body = await reply.read()
        assert reply.headers["Content-Length"] == "104" == str(len(body))
    # The reply is what sets the scale's clock.
    server_time = struct.unpack_from("<I", body)[0]
    assert abs(server_time - time.time()) < 5
    # The weigh-in just recorded becomes the user's previous weight.
    assert struct.unpack_from("<I", body, 11 + 69)[0] == 65000

    assert await publisher.flush()
    device = "aria_00005e005357"
    assert hass.messages[f"cloud_standin/{device}/state"]["battery"] == 87
    assert hass.messages[f"cloud_standin/{device}_424242/state"]["weight"] == 65.0
    config = hass.messages[f"homeassistant/sensor/{device}_424242/weight/config"]
    assert config["state_topic"] == f"cloud_standin/{device}_424242/state"
    assert config["device"]["name"] == "Aria Example User"
    assert hass.tokens == {"Bearer token"}
    # The scale's static credential is not kept anywhere.
    for file in tmp_path.iterdir():
        assert "a0a1a2a3" not in file.read_text()
        assert file.stat().st_mode & 0o077 == 0


async def test_weigh_in_survives_restart_while_hass_is_down(rig, tmp_path) -> None:
    hass, publisher, session, url, _, api = rig
    hass.accept = False
    async with session.post(f"{url}/scale/upload", data=WEIGHT_UPLOAD) as reply:
        assert reply.status == 200
    assert not await publisher.flush()
    hass.accept = True
    restarted = Publisher(session, api, "token", tmp_path)
    assert await restarted.flush()
    assert hass.messages["cloud_standin/aria_00005e005357_424242/state"]["weight"] == 65.0
    assert json.loads((tmp_path / "pending.json").read_text()) == {}


async def test_corrupt_upload_changes_nothing(rig, tmp_path) -> None:
    _, publisher, session, url, _, _ = rig
    async with session.post(f"{url}/scale/upload", data=WEIGHT_UPLOAD[:-1] + b"\0") as reply:
        assert reply.status == 400
    assert publisher._pending == {} and not (tmp_path / "aria.json").exists()


async def test_scale_routes_refuse_other_clients(rig, tmp_path) -> None:
    _, publisher, session, _, _, _ = rig
    config = load_config({"aria_enabled": True, "aria_clients": [SCALE]}, LAN)
    runner, url = await _listen(build_app(config, publisher, tmp_path))
    try:
        async with session.post(f"{url}/scale/upload", data=WEIGHT_UPLOAD) as reply:
            assert reply.status == 403
    finally:
        await runner.cleanup()


async def test_sengled_bootstrap(rig) -> None:
    _, _, session, url, _, _ = rig
    async with session.get(f"{url}/jbalancer/new/bimqtt") as reply:
        assert await reply.json() == {"protocal": "mqtt", "host": LAN, "port": 8883}
    async with session.post(f"{url}/life2/device/accessCloud.json", data=b"x") as reply:
        assert await reply.json() == sengled.ACCESS_CLOUD_REPLY
    async with session.get(f"{url}/other") as reply:
        assert reply.status == 404


async def test_telemetry_is_not_written_to_disk(rig, tmp_path) -> None:
    hass, publisher, _, _, _, _ = rig
    juicebox_handler(publisher)(juicebox.parse_status(JUICEBOX_LINE))
    assert not (tmp_path / "pending.json").exists()
    assert await publisher.flush()
    device = "juicebox_0910000000000000000000004242"
    assert hass.messages[f"cloud_standin/{device}/state"]["current"] == 16.1
    assert hass.messages[f"homeassistant/sensor/{device}/voltage/config"]["expire_after"] == 300


@pytest.mark.parametrize(
    ("clock", "expected"), [(1700000100, 1999999950), (1700000000, 2000000000)]
)
def test_measurement_time_ignores_wrong_scale_clock(clock, expected) -> None:
    item = aria.Measurement(1, 65000, 1700000050)
    assert aria.measured_at(item, clock, 2000000000) == expected
