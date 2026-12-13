"""Encrypted group chat over gossipsub topics (SPEC F4 / PLAN T8).

Each room is a gossipsub topic; messages are AES-256-GCM envelopes encrypted
with a key derived from the room password:

    topic_key = HKDF-SHA256(password, salt=topic, info=TOPIC_KDF_INFO)

Wire payload published on the topic::

    [2-byte BE sender-id length][sender peer id UTF-8][12-byte nonce][ct+tag]

The sender id is the only plaintext metadata (attribution); it is also used
as the AEAD associated data, so a relay cannot swap the attribution without
invalidating the tag. The ciphertext decrypts to::

    [2-byte BE nickname length][nickname UTF-8][message text UTF-8]

Anyone may receive the envelopes (gossipsub is public); only holders of the
password can decrypt them. Peers that joined with a different password get
:class:`GroupMessage` instances with ``undecryptable=True`` and ``text=None``,
which UIs render as a placeholder.

Known v1 limits (SPEC §4): one shared key per topic -- no forward secrecy and
no rotation. Gossipsub's seen-message cache plus per-message random nonces
provide duplicate/replay suppression.
"""

from __future__ import annotations

import inspect
import logging
import os
import struct
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import libp2p
import trio
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from libp2p.abc import IHost, ISubscriptionAPI
from libp2p.pubsub.gossipsub import (
    PROTOCOL_ID,
    PROTOCOL_ID_V11,
    PROTOCOL_ID_V12,
    PROTOCOL_ID_V20,
    GossipSub,
)
from libp2p.pubsub.pb import rpc_pb2
from libp2p.pubsub.pubsub import Pubsub
from libp2p.tools.anyio_service import background_trio_service

from safechat.crypto.topic import derive_topic_key
from safechat.identity import Identity

log = logging.getLogger(__name__)

#: Nonce length for AES-256-GCM (96 bits, the recommended size).
NONCE_LEN = 12
#: Upper bound for the plaintext sender-id header.
MAX_SENDER_ID_LEN = 512
#: Upper bound for the encrypted nickname.
MAX_NICKNAME_LEN = 512


class GroupError(Exception):
    """Group-level misuse (not joined, duplicate join, bad payload size)."""


class GroupCryptoError(GroupError):
    """The envelope could not be decrypted or decoded (wrong password/tamper)."""


@dataclass(frozen=True, kw_only=True)
class GroupMessage:
    """One message received on a topic."""

    topic: str
    sender_id: str
    sender_nickname: str | None = None
    text: str | None = None
    #: True when the password we joined with cannot decrypt this envelope.
    undecryptable: bool = False
    timestamp: float = field(default_factory=time.time)


#: Callback delivering one group message. May be sync or async.
GroupMessageCallback = Callable[[GroupMessage], Any | Awaitable[Any]]
#: Callback reporting a group error (topic, error). May be sync or async.
GroupErrorCallback = Callable[[str, Exception], Any | Awaitable[Any]]


# --------------------------------------------------------------------------
# Envelope codec (pure functions, unit-testable without networking)
# --------------------------------------------------------------------------


def _pack_sender(sender_id: str) -> bytes:
    raw = sender_id.encode("utf-8")
    if not raw or len(raw) > MAX_SENDER_ID_LEN:
        raise GroupError("invalid sender id length")
    return struct.pack(">H", len(raw)) + raw


def parse_sender_id(payload: bytes) -> str | None:
    """Best-effort plaintext sender id extraction (None when malformed)."""
    if len(payload) < 2:
        return None
    (length,) = struct.unpack(">H", payload[:2])
    if length == 0 or length > MAX_SENDER_ID_LEN or len(payload) < 2 + length:
        return None
    try:
        return payload[2 : 2 + length].decode("utf-8")
    except UnicodeDecodeError:
        return None


def encode_group_payload(
    identity: Identity,
    topic_key: bytes,
    text: str,
    *,
    nonce: bytes | None = None,
) -> bytes:
    """Encrypt one chat message for a topic.

    ``nonce`` is only injectable for tests (determinism); production calls
    leave it None and get a fresh random 96-bit nonce.
    """
    nickname = (identity.nickname or "").encode("utf-8")
    if len(nickname) > MAX_NICKNAME_LEN:
        raise GroupError("nickname too long for a group payload")
    header = _pack_sender(identity.peer_id_str)
    plaintext = struct.pack(">H", len(nickname)) + nickname + text.encode("utf-8")
    nonce = os.urandom(NONCE_LEN) if nonce is None else nonce
    if len(nonce) != NONCE_LEN:
        raise ValueError(f"nonce must be {NONCE_LEN} bytes")
    ciphertext = AESGCM(topic_key).encrypt(nonce, plaintext, header)
    return header + nonce + ciphertext


def decode_group_payload(topic_key: bytes, payload: bytes) -> tuple[str, str, str]:
    """Decrypt one topic payload -> (sender_id, nickname, text).

    Raises :class:`GroupCryptoError` on wrong password, tampering, or a
    malformed frame.
    """
    sender_id = parse_sender_id(payload)
    if sender_id is None:
        raise GroupCryptoError("malformed group envelope header")
    header_len = 2 + len(sender_id.encode("utf-8"))
    if len(payload) < header_len + NONCE_LEN + 16:
        raise GroupCryptoError("group envelope is truncated")
    header = payload[:header_len]
    nonce = payload[header_len : header_len + NONCE_LEN]
    ciphertext = payload[header_len + NONCE_LEN :]
    try:
        plaintext = AESGCM(topic_key).decrypt(nonce, ciphertext, header)
    except Exception as exc:  # InvalidTag and backend errors
        raise GroupCryptoError("group message could not be decrypted") from exc
    if len(plaintext) < 2:
        raise GroupCryptoError("malformed group plaintext")
    (nick_len,) = struct.unpack(">H", plaintext[:2])
    if nick_len > MAX_NICKNAME_LEN or len(plaintext) < 2 + nick_len:
        raise GroupCryptoError("malformed nickname field")
    try:
        nickname = plaintext[2 : 2 + nick_len].decode("utf-8")
        text = plaintext[2 + nick_len :].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GroupCryptoError("group plaintext is not valid UTF-8") from exc
    return sender_id, nickname, text


# --------------------------------------------------------------------------
# Group service
# --------------------------------------------------------------------------


@dataclass
class _TopicState:
    key: bytes
    subscription: ISubscriptionAPI


class GroupService:
    """Joins gossipsub topics and publishes/decrypts encrypted messages.

    Usage::

        async with GroupService(host, identity, on_message=cb) as group:
            await group.join("lobby", "secret")
            await group.publish("lobby", "hello")
    """

    def __init__(
        self,
        host: IHost,
        identity: Identity,
        on_message: GroupMessageCallback | None = None,
        on_error: GroupErrorCallback | None = None,
        *,
        heartbeat_interval: int = 1,
    ) -> None:
        self._host = host
        self._identity = identity
        self._on_message = on_message
        self._on_error = on_error
        self._heartbeat_interval = heartbeat_interval
        self._topics: dict[str, _TopicState] = {}
        self._pubsub: Pubsub | None = None
        self._stack: AsyncExitStack | None = None
        self._nursery: trio.Nursery | None = None

    # -- lifecycle -----------------------------------------------------------

    async def __aenter__(self) -> "GroupService":
        self._stack = AsyncExitStack()
        router = GossipSub(
            protocols=[
                PROTOCOL_ID_V20,
                PROTOCOL_ID_V12,
                PROTOCOL_ID_V11,
                PROTOCOL_ID,
            ],
            degree=8,
            degree_low=6,
            degree_high=12,
            heartbeat_initial_delay=0.1,
            heartbeat_interval=self._heartbeat_interval,
        )
        self._pubsub = Pubsub(self._host, router)
        await self._stack.enter_async_context(
            background_trio_service(self._pubsub)
        )
        self._nursery = await self._stack.enter_async_context(trio.open_nursery())
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            for topic in list(self._topics):
                await self.leave(topic)
        finally:
            if self._stack is not None:
                await self._stack.aclose()
                self._stack = None
                self._nursery = None
                self._pubsub = None

    # -- topic management ------------------------------------------------------

    def set_identity(self, identity: Identity) -> None:
        """Use `identity` for messages published from now on (nickname change)."""
        self._identity = identity

    @property
    def topics(self) -> list[str]:
        """Currently joined topics (sorted)."""
        return sorted(self._topics)

    def joined(self, topic: str) -> bool:
        return topic in self._topics

    async def join(self, topic: str, password: str) -> None:
        """Join `topic` with `password` and start delivering its messages."""
        if self._pubsub is None or self._nursery is None:
            raise RuntimeError("GroupService is not running (use 'async with')")
        if not topic:
            raise GroupError("topic must not be empty")
        if topic in self._topics:
            raise GroupError(f"already joined to topic {topic!r}")
        key = derive_topic_key(topic, password)  # raises on empty password
        subscription = await self._pubsub.subscribe(topic)
        self._topics[topic] = _TopicState(key=key, subscription=subscription)
        self._nursery.start_soon(self._read_topic, topic, subscription)
        log.info("joined group topic %r", topic)

    async def leave(self, topic: str) -> bool:
        """Leave `topic`; returns whether we were joined."""
        state = self._topics.pop(topic, None)
        if state is None:
            return False
        if self._pubsub is not None:
            await self._pubsub.unsubscribe(topic)
            # The reader loop ends when the subscription channel closes; make
            # sure it cannot outlive the leave even if it is mid-callback.
            await trio.lowlevel.checkpoint()
        log.info("left group topic %r", topic)
        return True

    async def publish(self, topic: str, text: str) -> None:
        """Encrypt `text` with the topic key and publish it on gossipsub."""
        state = self._topics.get(topic)
        if state is None:
            raise GroupError(f"not joined to topic {topic!r}")
        if self._pubsub is None:
            raise RuntimeError("GroupService is not running")
        payload = encode_group_payload(self._identity, state.key, text)
        await self._pubsub.publish(topic, payload)

    async def wait_for_topic_peers(
        self, topic: str, peer_ids: list[libp2p.ID | str], timeout: float = 10.0
    ) -> None:
        """Wait until each peer is grafted into this topic's mesh.

        Useful right after :meth:`join` (and in tests) to know that published
        messages will reach the given peers instead of racing mesh formation.
        """
        if topic not in self._topics or self._pubsub is None:
            raise GroupError(f"not joined to topic {topic!r}")
        router = self._pubsub.router
        with trio.fail_after(timeout):
            for peer in peer_ids:
                peer_id = peer if isinstance(peer, libp2p.ID) else libp2p.ID.from_base58(str(peer))
                await router.wait_for_mesh(peer_id, topic, timeout=timeout)

    # -- receive loop ----------------------------------------------------------

    async def _read_topic(
        self, topic: str, subscription: ISubscriptionAPI
    ) -> None:
        try:
            async for message in subscription:
                try:
                    await self._handle_message(topic, message)
                except Exception as exc:  # noqa: BLE001 - reported, not fatal
                    log.warning("group topic %r message failed: %s", topic, exc)
                    await self._notify_error(topic, exc)
        except trio.Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - subscription-level failure
            log.warning("group subscription %r ended: %s", topic, exc)
            await self._notify_error(topic, exc)

    async def _handle_message(self, topic: str, message: rpc_pb2.Message) -> None:
        state = self._topics.get(topic)
        if state is None:
            return
        # gossipsub also delivers our own publishes back to us; the engine
        # already emitted the outgoing event, so do not echo it.
        if message.from_id and libp2p.ID(message.from_id) == self._host.get_id():
            return
        payload = bytes(message.data)
        sender = parse_sender_id(payload)
        try:
            sender_id, nickname, text = decode_group_payload(state.key, payload)
        except GroupCryptoError as exc:
            log.debug("undecryptable message on %r: %s", topic, exc)
            fallback = sender
            if fallback is None and message.from_id:
                fallback = libp2p.ID(message.from_id).to_base58()
            await self._notify_message(
                GroupMessage(
                    topic=topic,
                    sender_id=fallback or "unknown",
                    undecryptable=True,
                )
            )
            return
        await self._notify_message(
            GroupMessage(
                topic=topic,
                sender_id=sender_id,
                sender_nickname=nickname,
                text=text,
            )
        )

    # -- callbacks ---------------------------------------------------------------

    async def _notify_message(self, message: GroupMessage) -> None:
        if self._on_message is not None:
            result: Any = self._on_message(message)
            if inspect.isawaitable(result):
                await result

    async def _notify_error(self, topic: str, error: Exception) -> None:
        if self._on_error is not None:
            result: Any = self._on_error(topic, error)
            if inspect.isawaitable(result):
                await result
