"""Tests for binary state decoding."""

from __future__ import annotations

import pytest

from custom_components.liberated_bread.codec.decoder import decode_fields, decode_payload_format
from custom_components.liberated_bread.spec.models import FormatField, ValueType


def test_decode_fields_for_each_value_type() -> None:
    fields = [
        FormatField(0, 1, "bool", ValueType.BOOL),
        FormatField(1, 1, "u8", ValueType.UINT8),
        FormatField(2, 2, "u16", ValueType.UINT16),
        FormatField(4, 4, "u32", ValueType.UINT32),
        FormatField(8, 1, "i8", ValueType.INT8),
        FormatField(9, 2, "i16", ValueType.INT16),
        FormatField(11, 4, "i32", ValueType.INT32),
        FormatField(15, 4, "string", ValueType.STRING),
        FormatField(19, 2, "bytes", ValueType.BYTES),
    ]
    raw = b"\x01\xff\x01\x02\x01\x00\x00\x00\xff\xfe\xff\xfd\xff\xff\xffhi\x00x\xaa\xbb"
    assert decode_fields(raw, fields) == {
        "bool": True,
        "u8": 255,
        "u16": 513,
        "u32": 1,
        "i8": -1,
        "i16": -2,
        "i32": -3,
        "string": "hi\x00x",
        "bytes": b"\xaa\xbb",
    }


def test_out_of_bounds_field_is_skipped_without_warning(caplog) -> None:
    with caplog.at_level("WARNING"):
        assert decode_fields(b"\x01", [FormatField(1, 2, "missing", ValueType.UINT16)]) == {}
    assert not caplog.records


def test_string_null_termination_trims_trailing_nulls() -> None:
    fields = [FormatField(0, 5, "name", ValueType.STRING)]
    assert decode_fields(b"abc\x00\x00", fields)["name"] == "abc"


def test_bool_decoding_empty_and_nonzero() -> None:
    fields = [
        FormatField(0, 1, "a", ValueType.BOOL),
        FormatField(1, 1, "b", ValueType.BOOL),
    ]
    assert decode_fields(b"\x00\x02", fields) == {"a": False, "b": True}


def test_numeric_scale_is_applied() -> None:
    fields = [FormatField(0, 2, "temperature", ValueType.INT16, scale=0.1)]
    assert decode_fields(b"\xfd\x00", fields) == {"temperature": 25.3}


def test_value_offset_is_applied_after_scale() -> None:
    fields = [
        FormatField(0, 2, "temperature", ValueType.UINT16, scale=0.01, value_offset=-273.15)
    ]
    assert decode_fields(b"\x83\x72", fields)["temperature"] == pytest.approx(20.0)


def test_big_endian_and_shifted_mask_are_applied_before_scale() -> None:
    fields = [
        FormatField(
            0,
            2,
            "voltage",
            ValueType.UINT16,
            scale=0.01,
            endianness="big",
            mask=0xFFF0,
        )
    ]
    assert decode_fields(b"\x50\x80", fields)["voltage"] == pytest.approx(12.88)


def test_scale_one_preserves_integer_values() -> None:
    fields = [FormatField(0, 2, "raw", ValueType.UINT16, scale=1.0)]
    value = decode_fields(b"\x34\x12", fields)["raw"]
    assert value == 0x1234
    assert isinstance(value, int)


def test_bthome_advertisement_decode() -> None:
    raw = bytes.fromhex("40 00 42 01 5c 02 4d 09 03 69 17")
    assert decode_payload_format(raw, "BTHome_v2", {}) == {
        "packet_id": 0x42,
        "battery": 92,
        "temperature": 23.81,
        "humidity": 59.93,
    }


def test_bthome_walker_skips_unmapped_known_objects() -> None:
    raw = bytes.fromhex("40 05 13 8a 14 02 4d 09 01 5c")
    assert decode_payload_format(raw, "default_bthome_v2", {}) == {
        "illuminance": pytest.approx(13460.67),
        "temperature": 23.81,
        "battery": 92,
    }


def test_bthome_walker_skips_newer_and_variable_width_objects() -> None:
    raw = bytes.fromhex("40 51 87 56 53 03 61 62 63 02 4d 09")
    assert decode_payload_format(raw, "BTHome_v2", {}) == {"temperature": 23.81}


def test_never_on_air_plaintext_beacons_are_not_decoded() -> None:
    assert decode_payload_format(b"\x40\x80\x64", "ATC_3byte", {}) == {}
    assert decode_payload_format(b"\x00" * 6, "PVVX_6byte", {}) == {}


def test_h5075_requires_govee_company_id() -> None:
    raw = bytes.fromhex("00 04 18 87 61 00")
    assert decode_payload_format(raw, "H5075_Advertisement", {}, company_id=0xFFFF) == {}
    assert decode_payload_format(raw, "H5075_Advertisement", {}, company_id=0xEC88)
