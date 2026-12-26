"""Minimal Prometheus remote-write (prompb) protobuf codec.

Only the subset AMP ingestion needs:

    message WriteRequest { repeated TimeSeries timeseries = 1; }
    message TimeSeries   { repeated Label labels = 1; repeated Sample samples = 2; }
    message Label        { string name = 1; string value = 2; }
    message Sample       { double value = 1; int64 timestamp = 2; }  // timestamp = ms

Hand-rolled wire format so the Lambda needs no protobuf dependency or layer.
Verified against the real protobuf library in test_spike.py (when available).
"""
import struct

# A series is (labels: dict[str, str], value: float, timestamp_ms: int).
# "__name__" must be one of the labels.


def _varint(n: int) -> bytes:
    if n < 0:
        n += 1 << 64  # int64 two's complement
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field: int, wire_type: int) -> bytes:
    return _varint((field << 3) | wire_type)


def _len_delim(field: int, payload: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(payload)) + payload


def _encode_label(name: str, value: str) -> bytes:
    return _len_delim(1, name.encode()) + _len_delim(2, value.encode())


def _encode_sample(value: float, timestamp_ms: int) -> bytes:
    # field 1: double (wire type 1, little-endian fixed64); field 2: int64 varint
    return _tag(1, 1) + struct.pack("<d", value) + _tag(2, 0) + _varint(timestamp_ms)


def encode_write_request(series) -> bytes:
    """series: iterable of (labels dict, value float, timestamp_ms int)."""
    out = bytearray()
    for labels, value, ts_ms in series:
        ts = bytearray()
        # Remote-write spec: labels sorted by name ("__name__" sorts first).
        for name in sorted(labels):
            ts += _len_delim(1, _encode_label(name, str(labels[name])))
        ts += _len_delim(2, _encode_sample(float(value), int(ts_ms)))
        out += _len_delim(1, bytes(ts))
    return bytes(out)


# --- Decoder (for round-trip verification; tolerant of unknown fields) ---

def _read_varint(buf: bytes, pos: int):
    result = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def _fields(buf: bytes):
    """Yield (field_number, wire_type, value) where value is int/bytes/float."""
    pos = 0
    while pos < len(buf):
        tag, pos = _read_varint(buf, pos)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            value, pos = _read_varint(buf, pos)
        elif wire == 1:
            value = struct.unpack("<d", buf[pos:pos + 8])[0]
            pos += 8
        elif wire == 2:
            length, pos = _read_varint(buf, pos)
            value = buf[pos:pos + length]
            pos += length
        elif wire == 5:
            value = buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        yield field, wire, value


def decode_write_request(buf: bytes):
    """Return list of (labels dict, value, timestamp_ms); one entry per sample."""
    out = []
    for field, _wire, ts_bytes in _fields(buf):
        if field != 1:
            continue
        labels, samples = {}, []
        for f, _w, v in _fields(ts_bytes):
            if f == 1:
                pair = {lf: lv.decode() for lf, _lw, lv in _fields(v)}
                labels[pair[1]] = pair[2]
            elif f == 2:
                sample = {sf: sv for sf, _sw, sv in _fields(v)}
                samples.append((sample.get(1, 0.0), sample.get(2, 0)))
        for value, ts_ms in samples:
            out.append((labels, value, ts_ms))
    return out
