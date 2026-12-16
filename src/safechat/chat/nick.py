"""Best-effort plaintext nickname exchange over short-lived libp2p streams."""

from __future__ import annotations

import inspect
import logging
import struct
from contextlib import AsyncExitStack
from typing import Any, Awaitable, Callable, Union

import libp2p
import trio
from libp2p.abc import INetStream
from libp2p.network.stream.exceptions import StreamError, StreamEOF

from safechat.chat.group import MAX_NICKNAME_LEN
from safechat.config import NICK_PROTOCOL_ID
from safechat.identity import Identity

log = logging.getLogger(__name__)

_HEADER_SIZE = 4
_ANNOUNCE_TIMEOUT = 3.0
NickCallback = Callable[[libp2p.ID, str], Union[None, Awaitable[None]]]


class NickProtocolError(Exception):
    """Malformed nickname stream frame."""


async def _read_exactly(stream: INetStream, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = await stream.read(size - len(data))
        if not chunk:
            raise StreamEOF("stream ended before nickname frame was complete")
        data.extend(chunk)
    return bytes(data)


async def _write_nickname(stream: INetStream, nickname: str) -> None:
    payload = nickname.encode("utf-8")
    if len(payload) > MAX_NICKNAME_LEN:
        raise NickProtocolError(
            f"nickname too long: {len(payload)} > {MAX_NICKNAME_LEN} bytes"
        )
    await stream.write(struct.pack(">I", len(payload)) + payload)


async def _read_nickname(stream: INetStream) -> str:
    (size,) = struct.unpack(">I", await _read_exactly(stream, _HEADER_SIZE))
    if size > MAX_NICKNAME_LEN:
        raise NickProtocolError(
            f"nickname too long: {size} > {MAX_NICKNAME_LEN} bytes"
        )
    payload = await _read_exactly(stream, size)
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise NickProtocolError("nickname is not valid UTF-8") from exc


async def _quietly_close(stream: INetStream, *, reset: bool = False) -> None:
    try:
        if reset:
            await stream.reset()
        else:
            await stream.close()
    except Exception:
        log.debug("nickname stream cleanup failed", exc_info=True)


class NickService:
    """Exchange and announce nicknames to connected peers.

    The initiator writes its nickname and reads the responder's nickname.
    The responder does the inverse. Empty nicknames mean "not set". Streams
    are deliberately short lived; failure is always best-effort so older
    peers without this protocol remain connectable.
    """

    def __init__(
        self,
        host: libp2p.IHost,
        identity: Identity,
        on_nick: NickCallback | None = None,
    ) -> None:
        self._host = host
        self._identity = identity
        self._on_nick = on_nick
        self._stack: AsyncExitStack | None = None
        self._registered = False

    def register(self) -> None:
        if not self._registered:
            self._host.set_stream_handler(NICK_PROTOCOL_ID, self._handle_incoming)
            self._registered = True

    def set_identity(self, identity: Identity) -> None:
        """Use the updated nickname for future responses and announcements."""
        self._identity = identity

    async def __aenter__(self) -> "NickService":
        self._stack = AsyncExitStack()
        await self._stack.enter_async_context(trio.open_nursery())
        self.register()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            if self._registered:
                self._host.remove_stream_handler(NICK_PROTOCOL_ID)
                self._registered = False
        finally:
            if self._stack is not None:
                await self._stack.aclose()
                self._stack = None

    async def announce(self, peer_id: libp2p.ID) -> None:
        """Exchange nicknames with one peer; ignore timeout/protocol failures."""
        stream: INetStream | None = None
        try:
            with trio.move_on_after(_ANNOUNCE_TIMEOUT) as scope:
                stream = await self._host.new_stream(peer_id, [NICK_PROTOCOL_ID])
                await _write_nickname(stream, self._identity.nickname or "")
                remote_nickname = await _read_nickname(stream)
                if remote_nickname:
                    await self._notify_nick(peer_id, remote_nickname)
            if scope.cancelled_caught:
                log.debug("nickname announcement to %s timed out", peer_id)
        except Exception:
            # Peers on older versions do not have this handler. Nicknames are
            # an enhancement, so protocol negotiation must never fail connect.
            log.debug("nickname announcement to %s failed", peer_id, exc_info=True)
        finally:
            if stream is not None:
                await _quietly_close(stream)

    async def broadcast(self) -> None:
        """Announce our current nickname to every currently connected peer."""
        peers = list(self._host.get_connected_peers())
        if not peers:
            return
        async with trio.open_nursery() as nursery:
            for peer_id in peers:
                nursery.start_soon(self.announce, peer_id)

    async def _handle_incoming(self, stream: INetStream) -> None:
        peer_id = stream.muxed_conn.peer_id
        try:
            remote_nickname = await _read_nickname(stream)
            if remote_nickname:
                await self._notify_nick(peer_id, remote_nickname)
            await _write_nickname(stream, self._identity.nickname or "")
        except (NickProtocolError, StreamError, OSError) as exc:
            log.debug("nickname exchange with %s failed: %s", peer_id, exc)
            await _quietly_close(stream, reset=True)
            return
        except Exception:
            log.debug("nickname callback/exchange with %s failed", peer_id, exc_info=True)
            await _quietly_close(stream, reset=True)
            return
        # libp2p owns the inbound stream after the handler returns and closes
        # it automatically; no long-lived stream task is needed.

    async def _notify_nick(self, peer_id: libp2p.ID, nickname: str) -> None:
        if self._on_nick is None:
            return
        result: Any = self._on_nick(peer_id, nickname)
        if inspect.isawaitable(result):
            await result
