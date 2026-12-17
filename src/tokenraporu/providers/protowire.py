"""Minimal protobuf wire-format reader (no schema, no dependency)."""

from __future__ import annotations


class WireError(ValueError):
    pass


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(buf) or shift > 63:
            raise WireError("bad varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def fields(buf: bytes) -> dict[int, list[int | bytes]]:
    """Top-level fields of one message: {field number: [values]}. Nested messages stay as bytes."""
    out: dict[int, list[int | bytes]] = {}
    pos, end = 0, len(buf)
    while pos < end:
        tag, pos = _varint(buf, pos)
        number, wire = tag >> 3, tag & 7
        if number == 0:
            raise WireError("field 0")
        value: int | bytes
        if wire == 0:
            value, pos = _varint(buf, pos)
        elif wire == 2:
            length, pos = _varint(buf, pos)
            if pos + length > end:
                raise WireError("short length-delimited field")
            value = buf[pos : pos + length]
            pos += length
        elif wire in (1, 5):
            width = 8 if wire == 1 else 4
            if pos + width > end:
                raise WireError("short fixed field")
            value = buf[pos : pos + width]
            pos += width
        else:
            raise WireError(f"wire type {wire}")
        out.setdefault(number, []).append(value)
    return out


def first_int(message: dict[int, list[int | bytes]], number: int) -> int | None:
    values = message.get(number)
    return values[0] if values and isinstance(values[0], int) else None


def first_bytes(message: dict[int, list[int | bytes]], number: int) -> bytes | None:
    values = message.get(number)
    return values[0] if values and isinstance(values[0], bytes) else None


def first_text(message: dict[int, list[int | bytes]], number: int) -> str:
    raw = first_bytes(message, number)
    return raw.decode("utf-8", "replace") if raw else ""
