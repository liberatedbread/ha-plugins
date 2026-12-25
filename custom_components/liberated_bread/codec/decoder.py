"""Notification/read value decoder."""

from __future__ import annotations

import logging
import math
import struct
from typing import Any

from ..spec.models import FormatField, ValueType

_LOGGER = logging.getLogger(__name__)

_BTHOME_OBJECT_WIDTHS = {
    0x00: 1,
    0x01: 1,
    0x02: 2,
    0x03: 2,
    0x04: 3,
    0x05: 3,
    0x06: 2,
    0x07: 2,
    0x08: 2,
    0x09: 1,
    0x0A: 3,
    0x0B: 3,
    0x0C: 2,
    0x0D: 2,
    0x0E: 2,
    0x0F: 1,
    **{object_id: 1 for object_id in range(0x10, 0x12)},
    0x12: 2,
    0x13: 2,
    0x14: 2,
    **{object_id: 1 for object_id in range(0x15, 0x30)},
    0x3A: 1,
    0x3C: 2,
    0x3D: 2,
    0x3E: 4,
    0x3F: 2,
    0x40: 2,
    0x41: 2,
    0x42: 3,
    0x43: 2,
    0x44: 2,
    0x45: 2,
    0x46: 1,
    0x47: 2,
    0x48: 2,
    0x49: 2,
    0x4A: 2,
    0x4B: 3,
    0x4C: 4,
    0x4D: 4,
    0x4E: 4,
    0x4F: 4,
    0x50: 4,
    0x51: 2,
    0x52: 2,
    0x55: 4,
    0x56: 2,
    0x57: 1,
    0x58: 1,
    0x59: 1,
    0x5A: 2,
    0x5B: 4,
    0x5C: 4,
    0x5D: 2,
    0x5E: 2,
    0x5F: 2,
    0x60: 1,
    0x61: 2,
    0x62: 4,
    0x63: 4,
    0x64: 1,
    0x65: 1,
    0x66: 2,
    0x67: 1,
    0xF0: 2,
    0xF1: 4,
    0xF2: 3,
}


def decode_fields(raw: bytes | bytearray, fields: list[FormatField]) -> dict[str, Any]:
    """Decode raw bytes according to format fields."""
    data = bytes(raw)
    decoded: dict[str, Any] = {}
    for field in fields:
        end = field.offset + field.length
        if field.offset < 0 or field.length < 0 or end > len(data):
            _LOGGER.debug(
                "Skipping out-of-bounds field %s at offset %s length %s for payload length %s",
                field.name,
                field.offset,
                field.length,
                len(data),
            )
            continue
        chunk = data[field.offset:end]
        value = _decode_value(chunk, field.field_type, field.endianness)
        if isinstance(value, float) and not math.isfinite(value):
            continue
        if isinstance(value, int) and value & field.no_reading_bits:
            decoded[field.name] = None
            continue
        if isinstance(value, int | float) and not isinstance(value, bool):
            if field.mask is not None and isinstance(value, int):
                value &= field.mask
                if field.mask:
                    value >>= (field.mask & -field.mask).bit_length() - 1
            if value in field.no_reading_values:
                decoded[field.name] = None
                continue
            if field.scale is not None and field.scale != 1.0:
                value = round(value * field.scale, 10)
            if field.value_offset is not None:
                value += field.value_offset
        decoded[field.name] = value
    return decoded


def decode_payload_format(
    raw: bytes | bytearray,
    name: str,
    payload_format: dict[str, Any],
    *,
    company_id: int | None = None,
) -> dict[str, Any]:
    """Decode an advertisement payload using its declared format."""
    data = bytes(raw)
    normalized_name = name.lower()
    if normalized_name == "h5075_advertisement":
        if company_id != 0xEC88:
            return {}
        return _decode_h5075_advertisement(data)
    if normalized_name in {"atc_3byte", "pvvx_6byte"}:
        return {}
    if normalized_name == "atc_atc1441":
        return _decode_atc_1441(data)
    if normalized_name == "custom_unencrypted":
        return _decode_custom_unencrypted(data)
    if "bthome_v2" in normalized_name:
        return _decode_bthome_v2(data, payload_format)
    if normalized_name in _RUUVI_FORMATS:
        if company_id != _RUUVI_COMPANY_ID:
            return {}
        return _RUUVI_FORMATS[normalized_name](data)

    fields = _payload_format_fields(payload_format)
    return decode_fields(data, fields) if fields else {}


def can_decode_payload_format(name: str, payload_format: dict[str, Any]) -> bool:
    """Return whether decode_payload_format can ever produce values for a format."""
    normalized_name = name.lower()
    return (
        normalized_name in {"h5075_advertisement", "atc_atc1441", "custom_unencrypted"}
        or normalized_name in _RUUVI_FORMATS
        or "bthome_v2" in normalized_name
        or bool(_payload_format_fields(payload_format))
    )


def _payload_format_fields(payload_format: dict[str, Any]) -> list[FormatField]:
    raw_fields = payload_format.get("format") or payload_format.get("fields") or []
    fields: list[FormatField] = []
    for index, item in enumerate(raw_fields):
        if not isinstance(item, dict) or "type" not in item:
            continue
        offset = item.get("offset", item.get("index"))
        if offset is None:
            continue
        data = dict(item)
        data["offset"] = offset
        try:
            if "length" not in data:
                value_type = ValueType(data["type"])
                length = value_type.fixed_byte_size
                if length is None and index + 1 < len(raw_fields):
                    next_item = raw_fields[index + 1]
                    if isinstance(next_item, dict):
                        next_offset = next_item.get("offset", next_item.get("index"))
                        if next_offset is not None:
                            length = int(next_offset) - int(offset)
                if length is None:
                    continue
                data["length"] = length
            fields.append(FormatField.from_dict(data))
        except (TypeError, ValueError):
            _LOGGER.debug("Skipping unsupported payload field %s", item.get("name"))
    return fields


def _decode_h5075_advertisement(data: bytes) -> dict[str, Any]:
    if len(data) != 6:
        return {}
    packed = int.from_bytes(data[1:4], "big")
    value = packed & 0x7FFFFF
    temperature = (value // 1000) / 10.0
    if packed & 0x800000:
        temperature = -temperature
    return {
        "temperature": temperature,
        "humidity": (value % 1000) / 10.0,
        "battery": data[4],
    }


def _decode_ruuvi_5(data: bytes) -> dict[str, Any]:
    if len(data) != 24 or data[0] != 5:
        return {}
    temperature = int.from_bytes(data[1:3], "big", signed=True)
    humidity = int.from_bytes(data[3:5], "big")
    pressure = int.from_bytes(data[5:7], "big")
    battery = int.from_bytes(data[13:15], "big") >> 5
    return {
        "temperature": None if temperature == -0x8000 else round(temperature * 0.005, 3),
        "humidity": None if humidity == 0xFFFF else round(humidity * 0.0025, 4),
        "pressure": None if pressure == 0xFFFF else pressure + 50000,
        "battery_voltage": None if battery == 0x7FF else battery + 1600,
    }


def _decode_ruuvi_3(data: bytes) -> dict[str, Any]:
    if len(data) != 14 or data[0] != 3:
        return {}
    # Sign and magnitude, not two's complement.
    temperature = (data[2] & 0x7F) + data[3] / 100
    return {
        "temperature": round(-temperature if data[2] & 0x80 else temperature, 2),
        "humidity": data[1] * 0.5,
        "pressure": int.from_bytes(data[4:6], "big") + 50000,
        "battery_voltage": int.from_bytes(data[12:14], "big"),
    }


_RUUVI_COMPANY_ID = 0x0499
_RUUVI_FORMATS = {"data_format_5": _decode_ruuvi_5, "data_format_3": _decode_ruuvi_3}


def _decode_atc_1441(data: bytes) -> dict[str, Any]:
    if len(data) != 13:
        return {}
    return {
        "temperature": int.from_bytes(data[6:8], "big", signed=True) / 10.0,
        "humidity": data[8],
        "battery": data[9],
        "battery_mv": int.from_bytes(data[10:12], "big"),
    }


def _decode_custom_unencrypted(data: bytes) -> dict[str, Any]:
    if len(data) not in {14, 15}:
        return {}
    return {
        "temperature": int.from_bytes(data[6:8], "little", signed=True) / 100.0,
        "humidity": int.from_bytes(data[8:10], "little") / 100.0,
        "battery": data[12],
        "battery_mv": int.from_bytes(data[10:12], "little"),
    }


def _decode_bthome_v2(data: bytes, payload_format: dict[str, Any]) -> dict[str, Any]:
    if len(data) < 2 or data[0] & 0xE0 != 0x40 or data[0] & 0x01:
        return {}
    definitions = _bthome_definitions(payload_format)
    values: dict[str, Any] = {}
    offset = 1
    while offset < len(data):
        object_id = data[offset]
        definition = definitions.get(object_id)
        if object_id in {0x53, 0x54}:
            width = 1 + data[offset + 1] if offset + 1 < len(data) else None
        elif object_id == 0x3B:
            width = 2 + (data[offset + 1] & 0x1F) if offset + 1 < len(data) else None
        else:
            width = (
                definition[1]
                if definition is not None
                else _BTHOME_OBJECT_WIDTHS.get(object_id)
            )
        if width is None:
            _LOGGER.debug("Cannot skip BTHome object with unknown width: 0x%02x", object_id)
            break
        start = offset + 1
        end = start + width
        if end > len(data):
            _LOGGER.debug("Truncated BTHome object: 0x%02x", object_id)
            break
        if definition is not None:
            field_name, _, scale, signed = definition
            raw_value = int.from_bytes(data[start:end], "little", signed=signed)
            values[field_name] = raw_value * scale if scale != 1.0 else raw_value
        offset = end
    return values


def _bthome_definitions(
    payload_format: dict[str, Any],
) -> dict[int, tuple[str, int, float, bool]]:
    definitions = {
        0x00: ("packet_id", 1, 1.0, False),
        0x01: ("battery", 1, 1.0, False),
        0x02: ("temperature", 2, 0.01, True),
        0x03: ("humidity", 2, 0.01, False),
        0x05: ("illuminance", 3, 0.01, False),
        0x0C: ("voltage", 2, 0.001, False),
        0x14: ("soil_moisture", 2, 0.01, False),
        0x2E: ("humidity", 1, 1.0, False),
        0x2F: ("soil_moisture", 1, 1.0, False),
    }
    for item in payload_format.get("fields") or []:
        if not isinstance(item, dict) or item.get("object_id") is None:
            continue
        try:
            object_id = int(str(item["object_id"]), 0)
            width = int(item["length"])
            scale = float(item.get("scale", 1.0))
        except (TypeError, ValueError):
            continue
        description = str(item.get("description", "")).lower()
        definitions[object_id] = (
            str(item["name"]),
            width,
            scale,
            "s16" in description or "s24" in description,
        )
    return definitions


def _decode_value(chunk: bytes, value_type: ValueType, endianness: str = "little") -> Any:
    if value_type == ValueType.BOOL:
        return bool(chunk[0]) if chunk else False
    if value_type == ValueType.UINT8:
        return int.from_bytes(chunk[:1], endianness, signed=False)
    if value_type == ValueType.UINT16:
        return int.from_bytes(chunk[:2], endianness, signed=False)
    if value_type == ValueType.UINT24:
        return int.from_bytes(chunk[:3], endianness, signed=False)
    if value_type == ValueType.UINT64:
        return int.from_bytes(chunk[:8], endianness, signed=False)
    if value_type == ValueType.FLOAT32:
        return struct.unpack(">f" if endianness == "big" else "<f", chunk[:4])[0]
    if value_type == ValueType.UINT32:
        return int.from_bytes(chunk[:4], endianness, signed=False)
    if value_type == ValueType.INT8:
        return int.from_bytes(chunk[:1], endianness, signed=True)
    if value_type == ValueType.INT16:
        return int.from_bytes(chunk[:2], endianness, signed=True)
    if value_type == ValueType.INT32:
        return int.from_bytes(chunk[:4], endianness, signed=True)
    if value_type == ValueType.STRING:
        return chunk.rstrip(b"\x00").decode(errors="replace")
    if value_type == ValueType.BYTES:
        return chunk
    raise ValueError(f"unsupported value type: {value_type}")
