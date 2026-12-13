"""T6 tests: encrypted DM protocol over live libp2p streams.

These spin up two real hosts (loopback-bound, deterministic per T4) and
exercise the wire protocol end to end: handshake, message delivery,
tamper/replay rejection, and framing guards.
"""

from __future__ import annotations

import struct

import pytest
import trio
from libp2p.network.stream.exceptions import StreamError
from libp2p.peer.peerinfo import info_from_p2p_addr

from safechat.chat.dm import (
    FRAME_CHAT,
    FRAME_MAX_SIZE,
    DMProtocolError,
    DMService,
    read_frame,
    write_frame,
)
from safechat.config import Config
from safechat.crypto.session import CryptoError, MSG_CHAT
from safechat.identity import load_or_create_identity, set_nickname
from safechat.node import create_host, peer_multiaddr, run_host, wait_for_identify


def _identity_with_nick(tmp_path, name: str):
    cfg = Config(data_dir=tmp_path / name)
    ident = load_or_create_identity(cfg)
    ident = set_nickname(cfg, ident, name)
    return cfg, ident


def _connect_info(host):
    return info_from_p2p_addr(peer_multiaddr(host))


async def _settle(predicate, timeout: float = 5.0) -> bool:
    """Poll `predicate` until true or timeout; returns whether it became true."""
    deadline = trio.current_time() + timeout
    while trio.current_time() < deadline:
        if predicate():
            return True
        await trio.sleep(0.05)
    return predicate()


@pytest.mark.trio
async def test_open_dm_handshake(tmp_path):
    """open_dm + inbound handler establish the channel on both sides."""
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        async with DMService(host_a, ident_a) as dm_a, DMService(
            host_b, ident_b
        ) as dm_b:
            channel = await dm_a.open_dm(ident_b.peer_id)
            # B's channel is keyed by the initiator's peer id (A).
            assert await _settle(lambda: ident_a.peer_id in dm_b.channels)

            assert channel.peer_id == ident_b.peer_id
            assert channel.peer_nickname == "bob"
            assert channel.peer_short_id
            assert set(dm_a.channels) == {ident_b.peer_id}
            assert set(dm_b.channels) == {ident_a.peer_id}


@pytest.mark.trio
async def test_message_delivery_roundtrip(tmp_path):
    """A->B CHAT frame decrypts to the exact text with A's nickname."""
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        received: list[tuple[str, str]] = []

        def on_message(channel, text):
            received.append((channel.peer_nickname, text))

        async with DMService(host_a, ident_a) as dm_a, DMService(
            host_b, ident_b, on_message=on_message
        ) as dm_b:
            channel = await dm_a.open_dm(ident_b.peer_id)
            await channel.send_text("hello bob \U0001f44b")
            assert await _settle(lambda: len(received) == 1)
            # The channel stays open on both sides until a QUIT is sent.
            # (Channels are keyed by the *remote* peer id.)
            assert ident_a.peer_id in dm_b.channels
            assert ident_b.peer_id in dm_a.channels

        assert received == [("alice", "hello bob \U0001f44b")]


@pytest.mark.trio
async def test_tampered_frame_reports_error(tmp_path):
    """A flipped ciphertext byte -> on_error(CryptoError), no on_message."""
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        errors: list[BaseException] = []
        received: list[str] = []

        def on_message(channel, text):
            received.append(text)

        def on_error(peer_id, error):
            errors.append(error)

        async with DMService(host_a, ident_a) as dm_a, DMService(
            host_b, ident_b, on_message=on_message, on_error=on_error
        ):
            channel = await dm_a.open_dm(ident_b.peer_id)

            # Build a valid envelope from the channel's own session, then
            # flip a byte inside the ciphertext region (past type + nonce).
            envelope = bytearray(channel.session.encrypt(b"secret", MSG_CHAT))
            envelope[1 + 12] ^= 0xFF  # first ciphertext byte
            await write_frame(channel.stream, FRAME_CHAT, bytes(envelope))

            assert await _settle(lambda: len(errors) == 1)

        assert received == []
        assert len(errors) == 1
        assert isinstance(errors[0], CryptoError)


@pytest.mark.trio
async def test_replayed_frame_rejected(tmp_path):
    """Same CHAT envelope twice -> first delivered, second rejected."""
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        errors: list[BaseException] = []
        received: list[str] = []

        def on_message(channel, text):
            received.append(text)

        def on_error(peer_id, error):
            errors.append(error)

        async with DMService(host_a, ident_a) as dm_a, DMService(
            host_b, ident_b, on_message=on_message, on_error=on_error
        ):
            channel = await dm_a.open_dm(ident_b.peer_id)
            await _settle(lambda: len(dm_a.channels) == 1)

            envelope = channel.session.encrypt(b"once", MSG_CHAT)
            await write_frame(channel.stream, FRAME_CHAT, envelope)
            assert await _settle(lambda: received == ["once"])

            await write_frame(channel.stream, FRAME_CHAT, envelope)  # replay
            assert await _settle(lambda: len(errors) == 1)

        assert received == ["once"]
        assert len(errors) == 1
        assert isinstance(errors[0], CryptoError)


@pytest.mark.trio
async def test_oversize_frame_rejected(tmp_path):
    """Oversized frames are refused: write_frame guards, read_frame rejects."""
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        errors: list[BaseException] = []

        def on_error(peer_id, error):
            errors.append(error)

        async with DMService(host_a, ident_a) as dm_a, DMService(
            host_b, ident_b, on_error=on_error
        ) as dm_b:
            channel = await dm_a.open_dm(ident_b.peer_id)

            # Our own writer refuses to emit oversized frames.
            with pytest.raises(DMProtocolError):
                await write_frame(
                    channel.stream, FRAME_CHAT, b"x" * (FRAME_MAX_SIZE + 8)
                )

            # A malicious peer could still send one: write the raw frame.
            # The reader rejects the length prefix and resets the stream, so
            # the tail of this oversized write may be cut short -- that race
            # is part of the expected teardown.
            body = bytes([FRAME_CHAT]) + b"z" * (FRAME_MAX_SIZE + 7)
            try:
                await channel.stream.write(struct.pack(">I", len(body)) + body)
            except StreamError:
                pass
            assert await _settle(lambda: len(errors) == 1)
            # Both sides tear the channel down after the violation.
            await _settle(lambda: not dm_a.channels and not dm_b.channels)

        assert len(errors) == 1
        assert isinstance(errors[0], DMProtocolError)


@pytest.mark.trio
async def test_quit_closes_channel(tmp_path):
    """send_quit delivers QUIT; the peer pops the channel and stops serving."""
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        async with DMService(host_a, ident_a) as dm_a, DMService(
            host_b, ident_b
        ) as dm_b:
            channel = await dm_a.open_dm(ident_b.peer_id)
            await _settle(lambda: len(dm_b.channels) == 1)

            await channel.send_quit()
            assert await _settle(lambda: len(dm_b.channels) == 0)
            assert await _settle(lambda: len(dm_a.channels) == 0)


@pytest.mark.trio
async def test_frame_roundtrip_on_raw_stream(tmp_path):
    """write_frame/read_frame round-trip arbitrary frame types on a stream."""
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    test_protocol = "/safechat/test/1.0.0"
    received_frames: list[tuple[int, bytes]] = []

    async def _handler(stream):
        received_frames.append(await read_frame(stream))

    host_b.set_stream_handler(test_protocol, _handler)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        stream = await host_a.new_stream(ident_b.peer_id, [test_protocol])
        await write_frame(stream, 0x7F, b"ping")
        await stream.close_write()

        assert await _settle(lambda: len(received_frames) == 1)
        assert received_frames[0] == (0x7F, b"ping")
        await stream.close()
