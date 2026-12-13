"""Encrypted 1:1 DM channels over libp2p streams (PLAN T6 / SPEC F3).

Wire protocol
-------------
Every DM runs on its own libp2p stream negotiated with
``/safechat/dm/1.0.0``. Frames are length-prefixed::

    [4-byte big-endian length][1-byte frame type][payload]

``length`` covers the frame-type byte plus the payload (1 .. 1 MiB).
Frame types:

==================  ====  ==========================================
Frame               Value Payload
==================  ====  ==========================================
HANDSHAKE           0x01  T5 handshake payload (see
                          :func:`safechat.crypto.session.encode_handshake_payload`)
CHAT                0x02  one E2EE wire envelope (type byte + nonce +
                          ciphertext + tag) produced by
                          :meth:`safechat.crypto.session.DMSession.encrypt`
QUIT                0x03  empty; sender is ending the conversation
==================  ====  ==========================================

Session setup: the initiator (:meth:`DMService.open_dm`) opens the stream
and sends its HANDSHAKE first; the responder (the registered stream
handler) reads it, replies with its own HANDSHAKE, and both sides derive
the same :class:`~safechat.crypto.session.DMSession` (directions chosen by
the ``initiator`` flag). After the handshake both sides may send CHAT
frames at any time.

Security notes
--------------
- Peer authentication comes from the Noise transport layer (the stream's
  ``muxed_conn.peer_id`` is the authenticated remote peer); the
  ``libp2p_public`` field inside the handshake is carried for future
  key-continuity checks but is not re-verified in T6.
- A failed decryption (tamper/replay) or a protocol violation tears the
  channel down: the frame counters are desynchronized after any error, so
  the session must not be reused.
- No forward secrecy / key rotation yet (v1 limitation, see SPEC).
"""

from __future__ import annotations

import inspect
import logging
import struct
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Union

import libp2p
import trio
from libp2p.abc import INetStream
from libp2p.crypto.x25519 import X25519PublicKey
from libp2p.network.stream.exceptions import StreamError, StreamEOF

from safechat.config import DM_PROTOCOL_ID
from safechat.crypto.session import (
    MSG_CHAT,
    CryptoError,
    DMSession,
    HandshakePayload,
    decode_handshake_payload,
    encode_handshake_payload,
)
from safechat.identity import Identity

log = logging.getLogger(__name__)

#: Length prefix in front of every frame (big-endian uint32).
LENGTH_PREFIX_LEN = 4

#: Maximum frame size (type byte + payload), 1 MiB.
FRAME_MAX_SIZE = 1024 * 1024

#: Frame type: E2EE handshake payload.
FRAME_HANDSHAKE = 0x01
#: Frame type: one encrypted chat envelope.
FRAME_CHAT = 0x02
#: Frame type: polite conversation end.
FRAME_QUIT = 0x03


class DMProtocolError(Exception):
    """Frame-level protocol violation (bad type, oversize/truncated frame)."""


#: Callback delivering one decrypted chat message. May be sync or async.
MessageCallback = Callable[["DMChannel", str], Union[None, Awaitable[None]]]
#: Callback reporting a channel error (peer_id, error). May be sync or async.
ErrorCallback = Callable[[libp2p.ID, Exception], Union[None, Awaitable[None]]]


def build_handshake_payload(identity: Identity) -> bytes:
    """Serialize this node's DM handshake payload from its identity."""
    return encode_handshake_payload(
        HandshakePayload(
            x25519_public=identity.e2ee_public_key.to_bytes(),
            libp2p_public=identity.libp2p_key_pair.public_key.to_bytes(),
            nickname=identity.nickname or "",
        )
    )


async def _read_exactly(stream: INetStream, n: int) -> bytes:
    """Read exactly ``n`` bytes; raises StreamEOF if the stream ends first."""
    buf = bytearray()
    while len(buf) < n:
        chunk = await stream.read(n - len(buf))
        if not chunk:
            raise StreamEOF("stream ended mid-frame")
        buf += chunk
    return bytes(buf)


async def write_frame(
    stream: INetStream, frame_type: int, payload: bytes = b""
) -> None:
    """Write one length-prefixed frame; raises DMProtocolError if too large."""
    if not 0 <= frame_type <= 0xFF:
        raise ValueError("frame_type must fit in one byte")
    body = bytes([frame_type]) + payload
    if len(body) > FRAME_MAX_SIZE:
        raise DMProtocolError(f"frame too large: {len(body)} > {FRAME_MAX_SIZE}")
    await stream.write(struct.pack(">I", len(body)) + body)


async def read_frame(stream: INetStream) -> tuple[int, bytes]:
    """Read one frame; returns (frame_type, payload).

    Raises DMProtocolError on framing violations and StreamError subclasses
    (StreamEOF/StreamReset/StreamClosed) when the peer closes or resets.
    """
    header = await _read_exactly(stream, LENGTH_PREFIX_LEN)
    (body_len,) = struct.unpack(">I", header)
    if body_len < 1:
        raise DMProtocolError("empty frame")
    if body_len > FRAME_MAX_SIZE:
        raise DMProtocolError(f"frame too large: {body_len} > {FRAME_MAX_SIZE}")
    body = await _read_exactly(stream, body_len)
    return body[0], body[1:]


async def _reset_quietly(stream: INetStream) -> None:
    try:
        await stream.reset()
    except Exception:  # teardown path: never let cleanup mask the real error
        log.debug("stream reset failed", exc_info=True)


async def _close_quietly(stream: INetStream) -> None:
    try:
        await stream.close()
    except Exception:
        log.debug("stream close failed", exc_info=True)


@dataclass
class DMChannel:
    """One established, encrypted 1:1 conversation with a remote peer."""

    stream: INetStream
    session: DMSession
    peer_id: libp2p.ID
    peer_nickname: str

    @property
    def peer_id_str(self) -> str:
        return self.peer_id.to_string()

    @property
    def peer_short_id(self) -> str:
        s = self.peer_id_str
        return s if len(s) <= 16 else f"{s[:8]}…{s[-4:]}"

    async def send_text(self, text: str) -> None:
        """Encrypt and send one chat message."""
        envelope = self.session.encrypt(text.encode("utf-8"), MSG_CHAT)
        await write_frame(self.stream, FRAME_CHAT, envelope)

    async def send_quit(self) -> None:
        """Announce the end of the conversation and half-close the stream."""
        await write_frame(self.stream, FRAME_QUIT, b"")
        await self.stream.close_write()


class DMService:
    """Manages all encrypted DM channels for one local node.

    Usage::

        async with DMService(host, identity, on_message=cb) as dm:
            channel = await dm.open_dm(peer_id)
            await channel.send_text("hi")

    ``on_message(channel, text)`` and ``on_error(peer_id, error)`` may be
    sync or async callables and run inside the service's nursery; they must
    not raise (an exception cancels the service nursery, surfacing at exit).

    There is at most one channel per remote peer: :meth:`open_dm` returns
    the existing channel, and an inbound stream from a peer with an open
    channel is rejected.
    """

    def __init__(
        self,
        host: libp2p.IHost,
        identity: Identity,
        on_message: MessageCallback | None = None,
        on_error: ErrorCallback | None = None,
    ) -> None:
        self._host = host
        self._identity = identity
        self._on_message = on_message
        self._on_error = on_error
        self._channels: dict[libp2p.ID, DMChannel] = {}
        self._stack: AsyncExitStack | None = None
        self._nursery: trio.Nursery | None = None
        self._registered = False

    # -- lifecycle ---------------------------------------------------------

    def register(self) -> None:
        """Register the inbound DM stream handler on the host."""
        if not self._registered:
            self._host.set_stream_handler(DM_PROTOCOL_ID, self._handle_incoming)
            self._registered = True

    def set_identity(self, identity: Identity) -> None:
        """Use `identity` for handshakes established from now on.

        Lets a running node pick up a nickname change without dropping the
        existing channels (only new handshakes carry the new nickname).
        """
        self._identity = identity

    async def __aenter__(self) -> "DMService":
        # Keep the nursery open across both aenter/aexit boundaries via an
        # AsyncExitStack (trio nurseries require 'async with', so enter_context
        # is not usable; enter_async_context is awaitable from here).
        self._stack = AsyncExitStack()
        self._nursery = await self._stack.enter_async_context(trio.open_nursery())
        self.register()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            await self.shutdown()
        finally:
            if self._registered:
                self._host.remove_stream_handler(DM_PROTOCOL_ID)
                self._registered = False
            if self._stack is not None:
                await self._stack.aclose()
                self._stack = None

    async def shutdown(self) -> None:
        """Politely close every open channel (QUIT + stream close)."""
        for peer_id in list(self._channels):
            await self.close_dm(peer_id)

    # -- channel management --------------------------------------------------

    @property
    def channels(self) -> dict[libp2p.ID, DMChannel]:
        """Snapshot of the open channels, keyed by remote peer id."""
        return dict(self._channels)

    async def open_dm(self, peer_id: libp2p.ID) -> DMChannel:
        """Open (or return) the encrypted DM channel to `peer_id`.

        Initiates the handshake: opens a ``DM_PROTOCOL_ID`` stream, sends
        our HANDSHAKE frame, reads the peer's, derives the session.
        """
        if self._nursery is None:
            raise RuntimeError("DMService is not running (use 'async with')")
        existing = self._channels.get(peer_id)
        if existing is not None:
            return existing

        stream = await self._host.new_stream(peer_id, [DM_PROTOCOL_ID])
        try:
            await write_frame(
                stream, FRAME_HANDSHAKE, build_handshake_payload(self._identity)
            )
            frame_type, payload = await read_frame(stream)
            if frame_type != FRAME_HANDSHAKE:
                raise DMProtocolError(
                    f"expected HANDSHAKE frame, got 0x{frame_type:02x}"
                )
            remote = decode_handshake_payload(payload)
            session = DMSession.establish(
                self._identity.e2ee_private_key,
                X25519PublicKey.from_bytes(remote.x25519_public),
                initiator=True,
            )
        except BaseException:
            await _reset_quietly(stream)
            raise

        channel = DMChannel(
            stream=stream,
            session=session,
            peer_id=peer_id,
            peer_nickname=remote.nickname,
        )
        self._channels[peer_id] = channel
        self._nursery.start_soon(self._serve, channel)
        return channel

    async def close_dm(self, peer_id: libp2p.ID) -> bool:
        """End the DM with `peer_id`; returns whether a channel was open."""
        channel = self._channels.pop(peer_id, None)
        if channel is None:
            return False
        try:
            await channel.send_quit()
        except (StreamError, OSError):
            await _reset_quietly(channel.stream)
        return True

    # -- inbound -------------------------------------------------------------

    async def _handle_incoming(self, stream: INetStream) -> None:
        """Stream handler: complete the handshake as the responder side."""
        peer_id = stream.muxed_conn.peer_id
        if peer_id in self._channels:
            log.info("rejecting DM stream from %s: channel already open", peer_id)
            await _reset_quietly(stream)
            return
        try:
            frame_type, payload = await read_frame(stream)
            if frame_type != FRAME_HANDSHAKE:
                raise DMProtocolError(
                    f"expected HANDSHAKE frame, got 0x{frame_type:02x}"
                )
            remote = decode_handshake_payload(payload)
            session = DMSession.establish(
                self._identity.e2ee_private_key,
                X25519PublicKey.from_bytes(remote.x25519_public),
                initiator=False,
            )
            await write_frame(
                stream, FRAME_HANDSHAKE, build_handshake_payload(self._identity)
            )
        except (CryptoError, DMProtocolError) as exc:
            log.warning("DM handshake failed with %s: %s", peer_id, exc)
            await self._notify_error(peer_id, exc)
            await _reset_quietly(stream)
            return
        except StreamError:
            log.debug("DM stream from %s closed before handshake", peer_id)
            return

        channel = DMChannel(
            stream=stream,
            session=session,
            peer_id=peer_id,
            peer_nickname=remote.nickname,
        )
        self._channels[peer_id] = channel
        # libp2p closes an inbound stream as soon as the registered handler
        # returns (go-libp2p semantics). Our _serve loop outlives this
        # handler, so mark the stream to survive the handler boundary --
        # the same mechanism libp2p's circuit_v2 relay uses.
        setattr(stream, "_keep_open", True)
        if self._nursery is not None:
            self._nursery.start_soon(self._serve, channel)
        else:  # registered without entering the context manager
            log.warning("DMService not running; dropping DM stream from %s", peer_id)
            await _reset_quietly(stream)

    # -- read loops -----------------------------------------------------------

    async def _serve(self, channel: DMChannel) -> None:
        """Read frames from one channel until it ends; dispatch to callbacks."""
        peer_id = channel.peer_id
        try:
            while True:
                frame_type, payload = await read_frame(channel.stream)
                if frame_type == FRAME_CHAT:
                    if not await self._handle_chat(channel, payload):
                        return
                elif frame_type == FRAME_QUIT:
                    log.info("DM with %s ended by peer (QUIT)", peer_id)
                    self._channels.pop(peer_id, None)
                    await _close_quietly(channel.stream)
                    return
                else:
                    await self._notify_error(
                        peer_id, DMProtocolError(f"unknown frame type 0x{frame_type:02x}")
                    )
                    self._channels.pop(peer_id, None)
                    await _reset_quietly(channel.stream)
                    return
        except DMProtocolError as exc:
            # Framing violation (oversize/empty/truncated frame): report and
            # tear the channel down; the stream is no longer usable.
            log.warning("DM protocol error with %s: %s", peer_id, exc)
            await self._notify_error(peer_id, exc)
            self._channels.pop(peer_id, None)
            await _reset_quietly(channel.stream)
        except StreamError:
            # Peer closed or reset the stream: normal channel teardown.
            log.debug("DM stream with %s closed", peer_id)
            self._channels.pop(peer_id, None)
            await _close_quietly(channel.stream)

    async def _handle_chat(self, channel: DMChannel, envelope: bytes) -> bool:
        """Decrypt and deliver one CHAT payload; False if the channel died."""
        peer_id = channel.peer_id
        try:
            _msg_type, plaintext = channel.session.decrypt(envelope)
        except CryptoError as exc:
            log.warning("DM from %s failed E2EE authentication: %s", peer_id, exc)
            await self._notify_error(peer_id, exc)
            self._channels.pop(peer_id, None)
            await _reset_quietly(channel.stream)
            return False
        try:
            text = plaintext.decode("utf-8")
        except UnicodeDecodeError:
            await self._notify_error(
                peer_id, DMProtocolError("chat payload is not valid UTF-8")
            )
            self._channels.pop(peer_id, None)
            await _reset_quietly(channel.stream)
            return False
        await self._notify_message(channel, text)
        return True

    # -- callbacks -------------------------------------------------------------

    async def _notify_message(self, channel: DMChannel, text: str) -> None:
        if self._on_message is not None:
            result: Any = self._on_message(channel, text)
            if inspect.isawaitable(result):
                await result

    async def _notify_error(self, peer_id: libp2p.ID, error: Exception) -> None:
        if self._on_error is not None:
            result: Any = self._on_error(peer_id, error)
            if inspect.isawaitable(result):
                await result
