"""Minimal Snappy block-format codec (the raw format remote-write uses,
not the framed .sz format).

Compressor emits literal runs only — valid Snappy, no back-references.
That costs a few percent of payload size versus a real compressor and
buys ~30 lines of obviously-correct code with zero dependencies (the
Lambda Python runtime has no snappy library). Payloads here are a few
KB every 5 minutes, so compression ratio is irrelevant.

Decompressor implements the full format (literal + copy1/2/4) so it can
verify payloads from any Snappy encoder. Cross-checked against cramjam
in test_spike.py when available.
"""


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def compress(data: bytes) -> bytes:
    out = bytearray(_varint(len(data)))  # preamble: uncompressed length
    pos = 0
    while pos < len(data):
        chunk = data[pos:pos + 65536]
        pos += len(chunk)
        n = len(chunk)
        if n <= 60:
            out.append(((n - 1) << 2) | 0)  # literal tag, length in tag byte
        elif n <= 256:
            out.append((60 << 2) | 0)
            out.append(n - 1)
        else:
            out.append((61 << 2) | 0)
            out += (n - 1).to_bytes(2, "little")
        out += chunk
    return bytes(out)


def decompress(data: bytes) -> bytes:
    pos = 0
    # preamble varint
    shift = expected = 0
    while True:
        b = data[pos]
        pos += 1
        expected |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7

    out = bytearray()
    while pos < len(data):
        tag = data[pos]
        pos += 1
        kind = tag & 3
        if kind == 0:  # literal
            length = tag >> 2
            if length >= 60:
                nbytes = length - 59
                length = int.from_bytes(data[pos:pos + nbytes], "little")
                pos += nbytes
            length += 1
            out += data[pos:pos + length]
            pos += length
        elif kind == 1:  # copy, 1-byte offset
            length = ((tag >> 2) & 7) + 4
            offset = ((tag >> 5) << 8) | data[pos]
            pos += 1
            _copy(out, offset, length)
        elif kind == 2:  # copy, 2-byte offset
            length = (tag >> 2) + 1
            offset = int.from_bytes(data[pos:pos + 2], "little")
            pos += 2
            _copy(out, offset, length)
        else:  # copy, 4-byte offset
            length = (tag >> 2) + 1
            offset = int.from_bytes(data[pos:pos + 4], "little")
            pos += 4
            _copy(out, offset, length)
    if len(out) != expected:
        raise ValueError(f"snappy length mismatch: got {len(out)}, expected {expected}")
    return bytes(out)


def _copy(out: bytearray, offset: int, length: int) -> None:
    if offset <= 0 or offset > len(out):
        raise ValueError(f"bad snappy copy offset {offset}")
    start = len(out) - offset
    for i in range(length):  # byte-wise: copies may overlap
        out.append(out[start + i])
