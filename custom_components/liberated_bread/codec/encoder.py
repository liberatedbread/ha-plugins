"""Command encoder for OpenGreenIoT templates."""

from __future__ import annotations

import json
import struct
from functools import reduce
from operator import xor
from typing import Any

from ..spec.models import Command, Parameter, ValueType

_INTEGER_TYPES = {
    ValueType.UINT8: (1, False),
    ValueType.UINT16: (2, False),
    ValueType.UINT24: (3, False),
    ValueType.UINT32: (4, False),
    ValueType.UINT64: (8, False),
    ValueType.INT8: (1, True),
    ValueType.INT16: (2, True),
    ValueType.INT32: (4, True),
}


def encode_command(
    command: Command, values: dict[str, Any] | None = None, sequence: int = 0
) -> bytes:
    """Encode a command and parameters into a BLE payload.

    ``sequence`` is the caller's per-device message counter, used only by
    commands that declare an ``auto: sequence`` parameter.
    """
    values = values or {}
    if command.value is not None:
        return bytes(command.value)
    if command.encoding == "json":
        return _encode_json_command(command, values)
    if not command.template:
        raise ValueError("command has no value or template")

    params = command.parameters.params if command.parameters else {}
    output = bytearray()
    auto_fields: list[tuple[int, int, Parameter]] = []
    for element in command.template:
        if not element.is_param:
            output.append(int(element.value))
            continue
        name = str(element.value)
        parameter = params.get(name)
        if parameter is not None and parameter.auto:
            width = parameter.value_type.fixed_byte_size
            if width is None:
                raise ValueError(f"auto parameter {name} has no fixed width")
            auto_fields.append((len(output), width, parameter))
            output.extend(bytes(width))
            continue
        value = values.get(name)
        if value is None and parameter is not None:
            value = parameter.default
        if value is None:
            raise KeyError(f"missing command parameter: {name}")
        if parameter is not None:
            _check_declared_range(name, value, parameter)
        output.extend(
            _encode_value(
                value,
                parameter.value_type if parameter else None,
                parameter.endianness if parameter else "little",
            )
        )

    # Checksums may cover the length and sequence fields, so they go last.
    for position, width, parameter in sorted(
        auto_fields, key=lambda item: item[2].auto not in {"sequence", "packet_length"}
    ):
        if parameter.auto == "sequence":
            number = sequence % (1 << (8 * width))
        elif parameter.auto == "packet_length":
            number = len(output)
        else:
            number = _checksum(parameter, bytes(output[parameter.checksum_start : position]))
        output[position : position + width] = _encode_value(
            number, parameter.value_type, parameter.endianness
        )
    return bytes(output)


def _checksum(parameter: Parameter, span: bytes) -> int:
    """Compute an ``auto`` checksum role, as defined by the upstream schema."""
    match parameter.auto:
        case "checksum":
            return (sum(span) & 0xFF) ^ parameter.checksum_xor
        case "subtract_checksum":
            return (parameter.checksum_xor - sum(span)) & 0xFF
        case "xor_checksum":
            return reduce(xor, span, 0)
        case "crc8":
            crc = 0
            for byte in span:
                crc ^= byte
                for _ in range(8):
                    crc = ((crc << 1) ^ 0x07 if crc & 0x80 else crc << 1) & 0xFF
            return crc
        case "crc16_modbus":
            crc = 0xFFFF
            for byte in span:
                crc ^= byte
                for _ in range(8):
                    crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
            return crc
    # Guessing would send a frame the device silently drops.
    raise ValueError(f"unsupported auto parameter role: {parameter.auto}")


def _check_declared_range(name: str, value: Any, parameter: Parameter) -> None:
    """Refuse values outside the limits the spec declares."""
    if parameter.value_type in {ValueType.BYTES, ValueType.STRING}:
        return
    number = float(value)
    if (parameter.min is not None and number < parameter.min) or (
        parameter.max is not None and number > parameter.max
    ):
        raise ValueError(
            f"{name} {value} outside range {parameter.min}..{parameter.max}"
        )


def _encode_value(
    value: Any, value_type: ValueType | None, endianness: str = "little"
) -> bytes:
    """Encode a scalar according to a spec value type."""
    if value_type is None:
        if isinstance(value, bytes):
            return value
        if isinstance(value, bytearray):
            return bytes(value)
        if isinstance(value, str):
            return value.encode()
        return int(value).to_bytes(1, "little", signed=False)

    if value_type == ValueType.BOOL:
        return (1 if bool(value) else 0).to_bytes(1, "little")
    if value_type in _INTEGER_TYPES:
        width, signed = _INTEGER_TYPES[value_type]
        minimum, maximum = value_type.integer_range
        return _bounded_int(value, minimum, maximum).to_bytes(width, endianness, signed=signed)
    if value_type == ValueType.FLOAT32:
        return struct.pack(">f" if endianness == "big" else "<f", float(value))
    if value_type == ValueType.VARINT:
        number = _bounded_int(value, 0, 0xFFFFFFFFFFFFFFFF)
        encoded = bytearray()
        while number > 0x7F:
            encoded.append(number & 0x7F | 0x80)
            number >>= 7
        encoded.append(number)
        return bytes(encoded)
    if value_type == ValueType.STRING:
        return str(value).encode()
    if value_type == ValueType.BYTES:
        if isinstance(value, str):
            return bytes.fromhex(value)
        return bytes(value)
    raise ValueError(f"unsupported value type: {value_type}")


def _bounded_int(value: Any, minimum: int, maximum: int) -> int:
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"value {value} is fractional")
    if isinstance(value, str) and "." in value:
        raise ValueError(f"value {value} is fractional")
    integer = int(value)
    if not minimum <= integer <= maximum:
        raise ValueError(f"value {integer} outside range {minimum}..{maximum}")
    return integer


def _encode_json_command(command: Command, values: dict[str, Any]) -> bytes:
    """Best-effort encoder for specs that declare JSON payloads."""
    payload = command.payload or {}
    key = payload.get("key")
    if not key:
        raise ValueError("json command payload is missing key")
    value = values.get("value")
    if value is None:
        value = values.get(key.rsplit(".", 1)[-1], payload.get("value"))
    document: dict[str, Any] = {"sno": int(values.get("sno", 1))}
    _set_dotted(document, key, value)
    return json.dumps(document, separators=(",", ":")).encode()


def _set_dotted(document: dict[str, Any], dotted_key: str, value: Any) -> None:
    target = document
    parts = dotted_key.split(".")
    for part in parts[:-1]:
        target = target.setdefault(part, {})
    target[parts[-1]] = value
