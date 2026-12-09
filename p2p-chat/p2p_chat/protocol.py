from __future__ import annotations

import hashlib
import json
import struct
from typing import Any

from libp2p.custom_types import TProtocol
from libp2p.network.stream.exceptions import StreamEOF
from libp2p.network.stream.net_stream import INetStream

DM_PROTOCOL_ID = TProtocol("/p2pchat/dm/1.0.0")
PROFILE_PROTOCOL_ID = TProtocol("/p2pchat/profile/1.0.0")

# 32-byte hex digest so KadDHT._encode_key() converts it cleanly to 32 bytes
# (within ADD_PROVIDER's 80-byte key limit and GET_PROVIDERS' 128-byte limit).
CHAT_DISCOVERY_KEY = hashlib.sha256(b"p2p-chat-network-v1").hexdigest()

MAX_FRAME_BYTES = 1024 * 1024  # 1 MiB
_LEN_STRUCT = struct.Struct("!I")


async def read_exact(stream: INetStream, n: int) -> bytes:
    """Read exactly n bytes from a libp2p stream or raise EOFError."""
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = await stream.read(n - len(buf))
        except StreamEOF as exc:
            raise EOFError("Stream reached EOF") from exc
        if not chunk:
            raise EOFError("Stream closed before reading expected bytes")
        buf.extend(chunk)
    return bytes(buf)


async def read_frame(stream: INetStream) -> dict[str, Any]:
    """Read a 4-byte length-prefixed JSON object from a libp2p stream."""
    header = await read_exact(stream, _LEN_STRUCT.size)
    (length,) = _LEN_STRUCT.unpack(header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"Invalid frame length: {length}")
    payload = await read_exact(stream, length)
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object frame")
    return data


async def write_frame(stream: INetStream, payload: dict[str, Any]) -> None:
    """Write a 4-byte length-prefixed JSON object to a libp2p stream."""
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_FRAME_BYTES:
        raise ValueError(f"Frame exceeds MAX_FRAME_BYTES ({len(raw)} > {MAX_FRAME_BYTES})")
    await stream.write(_LEN_STRUCT.pack(len(raw)) + raw)