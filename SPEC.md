# SPEC — safechat: Decentralized Safe P2P Chat

Status: agreed 2026-12-12. Do not modify without user permission (see AGENTS.md).

## 1. Goal

A **decentralized, serverless, peer-to-peer chat application** written in **Python 3.13**
on top of **py-libp2p** (https://py-libp2p.readthedocs.io).

- Ships with a **CLI interface** (rich TUI via `prompt_toolkit`).
- The core is built **UI-independent** so a **Tkinter desktop GUI** can be added later
  without touching the chat/network core.
- All traffic is encrypted at the transport level (Noise) **and** messages are
  end-to-end encrypted at the application level.

## 2. Agreed requirements (user Q&A, 2026-12-12)

| Topic | Decision |
|---|---|
| Chat model | **Both**: direct 1:1 conversations **and** group rooms (libp2p pubsub/gossipsub topics) |
| Peer discovery | Manual multiaddr connect **plus** public Kademlia DHT bootstrap nodes for WAN discovery; mDNS for LAN auto-discovery |
| Encryption | **Noise transport encryption + application-level E2EE**: X25519 key exchange + AES-256-GCM per message, persistent identity keys |
| Persistence | **Identity keys persist between runs** (stable peer ID) **and local encrypted message history** |
| CLI style | **Rich TUI with prompt_toolkit** (non-blocking input, live message area, colors) |
| Identity | User-set **nickname**; peers shown by nickname + short peer-ID hash |
| v1 extra features | Peer list / connect-disconnect commands; timestamps on messages. **Out:** typing indicator, file transfer |
| Future GUI | **Tkinter** desktop app; core engine must expose an async, thread-safe service API |

## 3. Features and completion signs

A feature is "done" only when **every** sign below is true and the listed check passes.

### F1. Identity & keys
- On first run the app generates and persists a libp2p secp256k1 keypair (peer identity)
  and an X25519 keypair (E2EE identity) under the data directory (`~/.safechat`,
  overridable with `SAFECHAT_HOME`).
- Nickname is persisted and configurable at runtime.
- Private key files are written with owner-only permissions where the OS supports it.
- **Done when:** restarting the app shows the *same* peer ID and nickname;
  unit test: create → save → load yields identical keys; files exist after first run.

### F2. Secure node
- A libp2p host with TCP transport, **Noise** security transport, **yamux** stream
  multiplexer, and Identify protocol; listens on a configurable port (default auto/4001 range).
- Host starts, prints its multiaddrs, and shuts down cleanly on exit.
- **Done when:** integration test: two hosts in one process connect to each other and
  complete Identify; clean shutdown leaves no hanging trio tasks.

### F3. Direct 1:1 chat with E2EE
- Peer A connects to Peer B by multiaddr (`/connect <multiaddr>`) or via discovery.
- Over the stream (protocol ID `/safechat/dm/1.0.0`) peers perform an E2EE handshake:
  exchange X25519 public keys → ECDH → HKDF-SHA256 → per-session AES-256-GCM key.
- Every chat message is an authenticated envelope: `[type byte][12-byte nonce][ciphertext+tag]`;
  a per-direction monotonically increasing counter with a replay window rejects replays
  and out-of-order old messages.
- Nickname is exchanged in the handshake and shown with each message.
- **Done when:** integration test with two hosts: message sent by A appears decrypted at B;
  a flipped ciphertext byte causes rejection (no plaintext leak); a replayed frame is
  dropped; test suite covers tamper + replay cases.

### F4. Group chat (topics)
- Users join a named topic with a **topic password**; the topic key is derived via
  HKDF-SHA256(password, salt=topic name). Joining **requires** a password in v1.
- Messages are published over gossipsub as E2EE envelopes (payload encrypted with the
  topic key; plaintext header carries only sender peer ID for attribution).
- Peers that do not know the password cannot decrypt (shown as undecryptable placeholder).
- **Done when:** integration test with 3 hosts on one topic: all receive each other's
  messages; a host that joined with the wrong password receives only undecryptable
  payloads; leave/stop works cleanly.

### F5. Discovery
- **Manual:** `/connect <multiaddr>` connects to any peer.
- **DHT (WAN):** node joins the Kademlia DHT using configurable public bootstrap nodes
  (default: the libp2p bootstrap list from the py-libp2p docs); a `/discover` command
  lists reachable peers found via the DHT (pattern follows py-libp2p's `dht_chat` example).
- **mDNS (LAN):** peers on the same local network see each other automatically.
- DHT/mDNS failures must degrade gracefully (warning, app keeps working for manual connects).
- **Done when:** manual test on one machine: two processes connect via `/connect`;
  two processes on the same LAN see each other via mDNS; with internet access, a third
  process finds peers via DHT (or logs a clear warning when offline).

### F6. Persistent encrypted history
- Every 1:1 and group conversation is appended to a local log, **encrypted at rest**
  with AES-256-GCM; key = HKDF-SHA256(identity private key, info="safechat-history-v1").
- One file per conversation under `<data>/history/`; records: `{timestamp, peer/topic,
  direction, text}`.
- `/history [n]` shows the last n entries of the active conversation.
- **Done when:** test: send messages, restart engine, `/history` shows them; raw file
  contents are not readable plaintext; corrupt/truncated file does not crash the app.

### F7. CLI (TUI)
- prompt_toolkit interface: live message pane above a prompt; incoming messages render
  without interrupting typing; colors per conversation/participant; timestamps on all messages.
- Commands: `/help`, `/quit`, `/connect <multiaddr>`, `/peers`, `/disconnect <peer>`,
  `/dm <peer>`, `/join <topic>`, `/leave <topic>`, `/topics`, `/discover`,
  `/nick <name>`, `/history [n]`. Plain text = send to the active conversation.
- **Done when:** manual scenario script passes: two terminals exchange 1:1 messages with
  timestamps and nicknames; group join/post works; every command in the list responds;
  Ctrl-C / `/quit` exits cleanly.

### F8. Peer management
- `/peers` lists connected peers (nickname, short peer-ID, DM/group status).
- `/disconnect <peer>` closes a DM connection; `/dm <peer>` opens/switches a conversation.
- **Done when:** test/script: connect two peers, list shows both, disconnect drops the
  connection and updates the list.

### F9. GUI-readiness (Tkinter path)
- The chat core (`ChatEngine`) runs the trio event loop in a **worker thread** and exposes
  only: async/thread-safe command methods + an event subscription API (message received,
  peer connected/disconnected, topic joined/left, error). No prompt_toolkit imports in core.
- A minimal Tkinter demo app (separate process/thread) proves a second frontend can drive
  the engine (show messages, send one).
- **Done when:** the demo app receives a message sent from the CLI instance (or an
  in-process test drives the engine without any CLI); static check: core modules contain
  no UI imports.

## 4. Bounds / non-goals (v1)

- **No file transfer**, no typing indicator, no read receipts.
- **No server, no accounts, no central registry.** Decentralized by design; public DHT
  bootstrap nodes are used only for peer discovery, never for message content.
- Group E2EE uses a shared topic key: **no forward secrecy and no key rotation** in v1
  (documented limitation; out-of-band password sharing assumed).
- Metadata (who talks to whom when) is not hidden; this is not a Signal-class threat model.
- No NAT traversal beyond what py-libp2p provides by default (relays/DCUtst out of scope).
- Targets Python 3.10–3.13 (py-libp2p does not support Windows 3.14 yet); developed on
  Python 3.13 / Windows, must not be Windows-specific in code.
- Single user per process, one nickname.

## 5. Architecture (for implementation reference)

```
src/safechat/
  __main__.py        # entry point: python -m safechat
  config.py          # data dir, ports, bootstrap list, defaults
  identity.py        # F1: keypairs + nickname persistence
  crypto/
    session.py       # F3: ECDH handshake, HKDF, AES-GCM envelopes, replay window
    topic.py         # F4: topic key derivation
  node.py            # F2: libp2p host factory (TCP+Noise+yamux+identify)
  chat/
    dm.py            # F3: /safechat/dm/1.0.0 stream protocol
    group.py         # F4: gossipsub topics
    history.py       # F6: encrypted at-rest logs
  discovery.py       # F5: DHT bootstrap + mDNS
  engine.py          # F9: UI-agnostic ChatEngine (worker thread + events)
  ui/
    cli.py           # F7/F8: prompt_toolkit TUI
    tkinter_demo.py  # F9: minimal demo frontend (optional/stretch)
tests/               # pytest: unit (crypto, identity, history) + integration (2–3 hosts)
```

Threading model: trio event loop lives in one worker thread owned by `ChatEngine`;
UI threads talk to it via a thread-safe command queue and receive events via a
per-subscriber queue. This is the same contract a Tkinter GUI will use.

## 6. Verification strategy

1. **Unit tests** (pytest): crypto envelopes (round-trip, tamper, replay), identity
   round-trip, topic key derivation, history encryption/decryption.
2. **Integration tests**: spin up 2–3 libp2p hosts in one process; assert encrypted
   1:1 delivery, group delivery, wrong-password isolation, replay rejection.
3. **Manual scenario script** (documented in README): two terminals, full F3–F8 walkthrough.
4. All green ⇒ every feature's "done when" signs hold ⇒ v1 release.