"""Chat layer: peer-to-peer messaging over libp2p streams (PLAN T6+).

- :mod:`safechat.chat.dm` — encrypted 1:1 DM channels (T6).
- Group rooms (pubsub/gossipsub) land in T8.
"""

from safechat.chat.dm import (
    FRAME_CHAT,
    FRAME_HANDSHAKE,
    FRAME_MAX_SIZE,
    FRAME_QUIT,
    DMChannel,
    DMProtocolError,
    DMService,
    build_handshake_payload,
    read_frame,
    write_frame,
)

__all__ = [
    "FRAME_CHAT",
    "FRAME_HANDSHAKE",
    "FRAME_MAX_SIZE",
    "FRAME_QUIT",
    "DMChannel",
    "DMProtocolError",
    "DMService",
    "build_handshake_payload",
    "read_frame",
    "write_frame",
]
