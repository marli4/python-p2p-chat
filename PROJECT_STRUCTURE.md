# safechat — Project Structure Overview

This document explains every source file in the safechat project and its purpose.

## Top-Level Files

| File | Purpose |
|---|---|
| `pyproject.toml` | Project metadata: name `safechat` v0.1.0, deps (libp2p, trio, rich, cryptography), dev deps (pytest, pytest-trio), entry points `safechat = safechat.__main__:main` and `safechat-cli = safechat.ui.cli:main` |
| `SPEC.md` | Full requirements specification (F1–F9 features, E2EE, discovery, UI goals) |
| `PLAN.md` | Development task ordering (T1–T14), critical path, milestones, check-off status |
| `PROGRESS.md` | Status table per task, daily log of what was done, decisions, notes |
| `README.md` | User-facing: install steps, run instructions, 1:1 + group walkthrough, limitations |
| `PROJECT_STRUCTURE.md` | This file — overview of every source file's purpose |
| `AGENTS.md` | Harness configuration for the OpenCode agent |
| `.gitignore` | Ignores `.venv/`, `*.egg-info/`, `__pycache__/` |
| `.venv/` | Python 3.13 virtual environment (venv) — use `.venv\Scripts\python.exe` |

## Source Code Layout (`src/safechat/`)

### Core Package

| File | Purpose |
|---|---|
| `src/safechat/__init__.py` | Package init — currently minimal; exposes version `0.1.0` |
| `src/safechat/__main__.py` | Entry point for `python -m safechat` — creates `Config`, starts `ChatEngine`, runs the CLI TUI (`SAFECHATUI.run()`), ensures `engine.stop()` on exit |
| `src/safechat/config.py` | Config module: resolves data dir (`SAFECHAT_HOME` → `~/.safechat`), default port (0 = auto), DHT bootstrap nodes constant, file paths for keys/history, `enable_discovery` flag |
| `src/safechat/identity.py` | Identity management: generates/persists secp256k1 keypair (libp2p peer ID) and X25519 keypair (E2EE); persists nickname with file-permissions best-effort 0600; loads on startup for stable peer ID across restarts |
| `src/safechat/crypto/__init__.py` | Crypto package init |
| `src/safechat/crypto/session.py` | E2EE session crypto: X25519 ECDH key exchange + HKDF-SHA256 → AES-256-GCM session key; envelope format `[1B type][12B nonce][ciphertext+16B tag]`; per-direction counter as AAD; ReplayWindow(1024); salts `b"safechat-dm-v1"`, infos `b"safechat-dm-v1:init->resp"` / `b"safechat-dm-v1:resp->init"` |
| `src/safechat/crypto/topic.py` | Group topic key derivation: HKDF-SHA256(password, salt=topic name, info=`TOPIC_KDF_INFO`); no forward secrecy/key rotation (documented limitation) |
| `src/safechat/node.py` | Host factory: builds a libp2p host with TCP transport, Noise security, yamux muxer, Identify; start/stop helpers; deterministic loopback binding (port 0 = loopback 127.0.0.1 only) |
| `src/safechat/discovery.py` | DiscoveryService: mDNS on LAN + Kademlia DHT provider records (WAN) via bootstrap nodes; graceful offline fallback; `DiscoveryStatusEvent`/`PeerDiscoveredEvent`; gated by `Config.enable_discovery` |
| `src/safechat/engine.py` | ChatEngine: owns the trio worker thread (`safechat-engine`), start/stop via thread join; thread-safe commands returning `Future` per-subscriber event queues (Message/PeerUp/PeerDown/Topic/Error); per-subscriber `queue.Queue`; peer registry/`list_peers`; `/nick` support via `DMService.set_identity`; every command returns `concurrent.futures.Future`; static check: no `prompt_toolkit`/`tkinter` imports outside `ui/` |
| `src/safechat/chat/__init__.py` | Chat subpackage init |
| `src/safechat/chat/dm.py` | DM protocol: `/safechat/dm/1.0.0` handler; framed protocol (HANDSHAKE 0x01 / CHAT 0x02 / QUIT 0x03); handshake (exchange X25519 pubkeys + nickname, derive session key); send/receive chat messages as envelopes; QUIT polite teardown; `_keep_open` for inbound streams; 1 MiB cap; inbound streams marked `_keep_open` so `_serve` read loops outlive the libp2p handler |
| `src/safechat/chat/group.py` | Group chat: one gossipsub topic per room; password-derived topic key (from `crypto/topic.py`); AES-256-GCM envelopes `[2B len][sender peer id][12B nonce][ct+tag]` with sender header as AAD; ciphertext holds `[2B len][nickname][text]`; join requires password; failures surface as `GroupMessage(undecryptable=True)` placeholders; `GroupService` owns `Pubsub`+`GossipSub` via `background_trio_service` |
| `src/safechat/ui/__init__.py` | UI package init |
| `src/safechat/ui/cli.py` | **CLI TUI**: rich-powered terminal UI; presents `safechat> ` prompt; commands: `/help /quit /connect /peers /disconnect /dm /join /leave /topics /discover /nick /history /nicklist`; rich Panels for header/output; mode/status line; subscribes to engine events via queue-based subscription; resolved prompt_toolkit API compatibility (removed `cursorline` kwarg, fixed TextArea import, fixed rich Style format). Switched from prompt_toolkit to rich for better cross-environment robustness |

## Test Files (`tests/`)

| File | Purpose |
|---|---|
| `tests/test_scaffold.py` | Smoke tests: package importable, deps installed, entry point |
| `tests/test_config.py` | Config: env var override honored, default paths created on demand |
| `tests/test_identity.py` | Identity: save → load → identical keys/peer ID/nickname; first run creates files |
| `tests/test_crypto.py` | Crypto: round-trip encrypt/decrypt; tampered ciphertext rejected; replay/old-counter rejected; topic keys differ per topic & password; 20 unit tests |
| `tests/test_dm.py` | DM protocol: handshake, message round-trip, tamper rejection, replay rejection, oversize, QUIT, raw frame round-trip; 7 integration tests (2 hosts) |
| `tests/test_engine.py` | Engine: two engines from plain threads, DM delivery event, peer list, disconnect/PeerDown, nickname, post-stop errors, independent subscriptions, static no-UI-imports check; 11 tests |
| `tests/test_group.py` | Group chat: 6 codec/unit tests + live 3-host (+1 wrong-password) integration test; group round-trip, placeholder, leave |
| `tests/test_discovery.py` | Discovery: helper units, offline degradation (closed port), in-process host as bootstrap node (found by `/discover`), manual mDNS check (2 processes) |
| `tests/test_node.py` | Node factory integration: two hosts in-process connect, Identify exchange info, clean shutdown |

## Data Directory (`~/.safechat` by default)

| File | Purpose |
|---|---|
| `identity/libp2p.key` | libp2p private key — stable peer ID across restarts |
| `identity/e2ee.key` | X25519 E2EE key — used for HKDF-derived static key per message |
| `identity/nickname.json` | Nickname persistence |
| `history/` | Encrypted per-conversation message history (append-only AES-256-GCM records) |

## Key Design Decisions (from SPEC/PLAN)

- **Python 3.13 venv** — system is 3.14.5 (unsupported on Windows by py-libp2p)
- **Muxer: yamux** — switched from mplex (mplex holds read/write lock, causes deadlock on long-lived bidirectional DM streams)
- **Noise + X25519** — transport encryption + app-level E2EE; Noise static key derived via HKDF-SHA256 from E2EE key
- **Discovery: mDNS + DHT** — LAN auto-discovery + WAN bootstrap via py-libp2p docs nodes; graceful offline fallback via `DiscoveryStatusEvent`
- **Yamux over mplex** — no read-path lock, suitable for long-lived DM streams (with `_keep_open`)
- **Engine thread** — trio run on daemon worker thread; all UI-thread commands enqueue on deque + wake via `TrioToken.run_sync_soon`; no polling
- **Per-conversation encrypted history** — AES-256-GCM per-record, HKDF key from identity E2EE key, AAD binds conversation; `history(n)` tolerant of corrupt/tail files
- **Group topics require password** — topic key = HKDF-SHA256(password, salt=topic name, info=TOPIC_KDF_INFO); no forward secrecy documented limitation
- **Rich CLI over prompt_toolkit** — resolved API compatibility issues (cursorline, TextArea import, Style format); more robust across environments
- **mDNS singleton per process** — production uses one node per machine/process; in-development multiple nodes in one process cross-talk via `peerDiscovery` global singleton
- **No typing indicator, no file transfer** — v1 scope limitations

## Entry Points

| Command | Module/Function |
|---|---|
| `python -m safechat` | `safechat.__main__:main` |
| `safechat-cli` | `safechat.ui.cli:main` |
| `pytest` | Runs test suite in `tests/` |

## Dependencies

| Group | Packages |
|---|---|
| Runtime | `libp2p`, `trio`, `rich`, `cryptography`, `prompt_toolkit` |
| Dev | `pytest`, `pytest-trio` |

## Development Critical Path

`T1 → T2 → T3 → T4 → T5 → T6 → T7 → T8 → T9 → T10 → T11`

Independent (parallel): T12 (Tkinter demo), T13 (README & scenario), T14 (full verification)