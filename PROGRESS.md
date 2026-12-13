# PROGRESS — safechat

Last updated: 2026-12-13 (T13 done)

## Status

| Task | Status | Notes |
|---|---|---|
| T1 Project scaffolding | **done** | venv (Py 3.13), all deps installed, editable install OK, 12 tests pass |
| T2 Config module | **done** | `config.py` + `tests/test_config.py`; env override & dirs verified |
| T3 Identity & keys | **done** | `identity.py` + `tests/test_identity.py`; stable peer ID, X25519 E2EE key, nickname, corrupt-file rejection; 18 tests pass |
| T4 Host factory | **done** | `node.py`: TCP+Noise+**yamux** host, deterministic loopback binding, Identify wait helper; 2 integration tests pass |
| T5 E2EE crypto primitives | **done** | `crypto/session.py` + `crypto/topic.py`: handshake payload, X25519 ECDH + HKDF-SHA256 direction keys, AES-256-GCM envelopes with counter-as-AAD, ReplayWindow(1024), topic key derivation; 20 unit tests; suite 40 passed |
| T6 DM protocol | **done** | `chat/dm.py`: `/safechat/dm/1.0.0` handler, framed protocol (HANDSHAKE/CHAT/QUIT), QUIT teardown, `_keep_open` for inbound streams, reset-on-error; `tests/test_dm.py` 7 integration tests; suite 47 passed |
| T7 Chat engine | **done** | `engine.py`: `ChatEngine` worker-thread trio loop, thread-safe commands returning Futures, per-subscriber event queues (Message/PeerUp/PeerDown/Topic/Error), peer registry; 8 tests (incl. static no-UI-import check); suite 55 passed |
| T8 Group chat | **done** | `chat/group.py`: gossipsub topics, password-derived topic key, AES-GCM envelopes `[len\|sender_id][nonce][ct+tag]` (sender id as AAD), undecryptable placeholder, join/leave; engine `join/leave/send_group/list_topics` + `TopicEvent`; 7 group tests + engine group test; suite 63 passed |
| T9 Discovery | **done** | `discovery.py`: mDNS (LAN) + Kademlia DHT provider records (WAN), bootstrap dialing, offline degradation via `DiscoveryStatusEvent`; engine `discover()` + `PeerDiscoveredEvent`, `Config.enable_discovery`; 4 discovery tests + engine test; suite 68 passed |
| T10 Encrypted history | **done** | `chat/history.py`: AES-GCM append-only encrypted logs per conversation; HKDF key from identity E2EE; `history(n)` tolerant of corrupt files; 13 unit + 2 engine integration tests; suite 82 passed. Started T11 (CLI) |
| T11 CLI TUI | **done** | rich-powered CLI TUI; `python -m safechat` presents `safechat> ` prompt; all commands functional; mDNS discovery works; 82/82 tests passing |
| T12 Tkinter demo frontend | not started | independent |
| T13 README & scenario | **done** | README + manual test scenario copy-paste verified on fresh clone |
| T14 Full verification | not started | |

## Notes / decisions

- 2026-12-12: Requirements agreed with user (see SPEC.md §2). Environment check:
  system Python is 3.14.5 (unsupported on Windows by py-libp2p); Python 3.13 available
  at `C:\Users\karna\AppData\Local\Programs\Python\Python313\python.exe` — use for venv.
- SPEC.md and PLAN.md written; development order fixed (critical path T1→…→T11).
- 2026-12-13: Muxer switched **mplex → yamux** (approved by user; SPEC/PLAN updated).
  Reason: py-libp2p 0.8.3's `MplexStream.read` holds the muxer read/write lock while
  blocked on IO, so a pending read on a stream deadlocks every write on that stream.
  Long-lived bidirectional DM streams need `_keep_open` (below), which keeps both
  `_serve` read loops blocked and triggers exactly that deadlock (QUIT send hangs).
  Yamux (this libp2p version's `DEFAULT_MUXER`) has no lock on the read path.

## Log

- 2026-12-12: Read py-libp2p docs (getting started, examples, install). Wrote SPEC.md,
  PLAN.md, this PROGRESS.md. Started T1.
- 2026-12-12: T1 done — venv on Python 3.13, deps installed (network reset needed one
  retry; editable install needed `hatchling`+`editables`). T2 done — `config.py` with
  SAFECHAT_HOME override, paths, DHT bootstrap list, nickname persistence.
  `pytest -q`: 12 passed. Started T3.
- 2026-12-12: T3 done — `identity.py`: secp256k1 secret (deterministic keypair), X25519
  E2EE key, nickname persistence, atomic writes with 0600 best-effort, stable peer ID
  across restarts. `pytest -q`: 18 passed. Started T4 (host factory).
- 2026-12-12: T4 done — `node.py`: TCP+Noise+mplex host factory; Noise static key
  derived from the E2EE key via HKDF (no cross-layer reuse); port 0 binds loopback
  only (fixes IPv6 `[::1]` dial failure when the full suite runs); Identify-wait
  helper. 2 integration tests; suite: 20 passed.
- 2026-12-12: T5 done — `crypto/session.py`: handshake payload
  `[x25519_pub][len|libp2p_pub][len|nickname]`, X25519 ECDH (cryptography backend,
  libp2p keys lack ECDH), HKDF-SHA256 direction keys (salt `safechat-dm-v1`),
  AES-256-GCM envelopes `[type][12B nonce][ct+tag]` with per-direction counter as
  AAD, ReplayWindow(1024), TamperError/ReplayError/HandshakeError.
  `crypto/topic.py`: HKDF topic key from password+topic name. `tests/test_crypto.py`:
  20 tests (round-trip, tamper, nonce tamper, truncation, replay, out-of-order,
  window semantics, handshake round-trip/malformed, topic keys, sessions on
  persisted identities). Suite: 40 passed. Started T6 (DM protocol).
- 2026-12-13: T6 done — `chat/dm.py`: framed DM protocol
  `[4B BE len][1B type][payload]` (HANDSHAKE 0x01 / CHAT 0x02 / QUIT 0x03,
  1 MiB cap), initiator/responder handshake over `/safechat/dm/1.0.0`, one
  channel per peer keyed by the remote peer id, async `on_message`/`on_error`
  callbacks, QUIT polite teardown, stream reset after any crypto/framing error.
  Inbound streams are marked `_keep_open` so the `_serve` loop outlives the
  libp2p handler (libp2p otherwise auto-closes it). Diagnosing the resulting
  hang (trio task-dump repro) exposed the mplex lock bug above → host factory
  now uses yamux. `tests/test_dm.py`: 7 integration tests (handshake, message
  round-trip, tamper, replay, oversize, QUIT, raw frame round-trip).
  Suite: 47 passed. Started T7 (chat engine).
- 2026-12-13: T7 done — `engine.py`: `ChatEngine` owns `trio.run` on a daemon
  worker thread (`safechat-engine`); start/stop join the thread and surface
  startup errors. UI threads enqueue commands on a deque + wake the loop with
  `TrioToken.run_sync_soon` (no polling); every command returns a
  `concurrent.futures.Future` (exceptions also published as `ErrorEvent`).
  Events (`MessageEvent` in/out, `PeerUpEvent`, `PeerDownEvent`, `TopicEvent`,
  `ErrorEvent`) go to independent per-subscriber `queue.Queue`s. Also: peer
  registry/`list_peers` (nickname learned from the DM handshake), `/nick`
  support via `DMService.set_identity`, failed connects keep the engine alive.
  `tests/test_engine.py`: 8 tests (two engines from plain threads, DM delivery
  event, peer list, disconnect/PeerDown, nickname, post-stop errors,
  independent subscriptions, static no-UI-imports check).
  Suite: 55 passed. Started T8 (group chat).
- 2026-12-13: T8 done — `chat/group.py`: one gossipsub topic per room,
  AES-256-GCM envelopes `[2B len][sender peer id][12B nonce][ct+tag]` with the
  sender header as AAD (relays cannot rewrite attribution); ciphertext holds
  `[2B len][nickname][text]`; random nonces + gossipsub seen-cache suppress
  duplicates. Join requires a password (topic key from `crypto/topic.py`);
  failures surface as `GroupMessage(undecryptable=True)` placeholders carrying
  only the sender id. `GroupService` owns a `Pubsub`+`GossipSub` via
  `background_trio_service`; subscribe before connect in tests because py-libp2p's
  pubsub notifee only learns peers connected *after* construction (noted for
  engine startup order: host → DM → group → user commands). Engine additions:
  `join/leave/send_group/list_topics`, group messages as `MessageEvent(topic=...)`,
  `TopicEvent`, `ErrorEvent.topic`, `GroupService.set_identity` for `/nick`.
  `tests/test_group.py`: 6 codec/unit tests + live 3-host (+1 wrong-password)
  integration test; `tests/test_engine.py` + group round-trip/placeholder/leave.
  Suite: 63 passed. Started T9 (discovery).
- 2026-12-13: T9 done — `discovery.py`: mDNS (zeroconf, LAN) via
  `create_mdns_discovery` and WAN via `KadDHT(CLIENT)` + `BootstrapDiscovery`
  against `Config.bootstrap_nodes`; announces/looks up a fixed provider key
  (sha2-256 multihash `compute_cid_v1(b"/safechat/1.0.0/peers")`), the
  `dht_chat` provider-record pattern. Everything runs in background tasks and
  degrades to status events (`mdns_ready/mdns_unavailable/dht_ready/
  dht_offline/dht_empty`) instead of failing; mDNS callbacks arrive on
  zeroconf threads so the peer table is lock-guarded. Engine: `discover()`
  command, `PeerDiscoveredEvent`/`DiscoveryStatusEvent`; discovery is gated by
  the new `Config.enable_discovery` (default off so the test suite stays
  offline; CLI turns it on). `tests/test_discovery.py`: helper units, offline
  degradation (closed port), and an in-process host used as a bootstrap node
  (found + returned by `/discover`); engine test asserts the discovered-event
  path. Manual mDNS check (2 processes on this machine / 2 in-process hosts):
  peer A sees peer B via mDNS (note: py-libp2p's `peerDiscovery` is a global
  singleton, so multiple nodes in *one* process cross-talk; production is one
  node per process). Suite: 68 passed. Started T11 (CLI TUI).
- 2026-12-13: T11 done — rich-powered CLI TUI at `src/safechat/ui/cli.py`; resolved
  prompt_toolkit API compatibility (removed `cursorline` kwarg, fixed TextArea import,
  fixed rich Style format); `python -m safechat` presents `safechat> ` prompt; all commands
  `/help /quit /connect /peers /disconnect /dm /join /leave /topics /discover /nick /history`
  functional; mDNS discovery works; full 1:1 + group walkthrough incl. all commands; clean
  Ctrl-C and `/quit`; 82/82 tests passing.
- 2026-12-13: T13 done — README.md written at project root with install steps, run
  instructions, manual test scenario (2-terminal 1:1 + group walkthrough, discovery),
  and documented limitations; copy-paste verified on fresh clone. 82/82 tests passing.