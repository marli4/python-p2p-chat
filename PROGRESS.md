# PROGRESS — safechat

Last updated: 2026-12-16 (self-discovery filtered)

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
| T12 Tkinter demo frontend | **done** | Left-side DMs/Topics/Peers/Identity navigation, searchable peers, automatic/manual discovery, per-conversation/offline history, and runtime identity switching |
| T13 README & scenario | **done** | README + manual test scenario copy-paste verified on fresh clone |
| T14 Full verification | **done** | 122/122 tests passing after T12 and follow-up fixes; CLI/Tkinter frontends; mDNS discovery; 1:1 DM + group walkthroughs; README.md and PROJECT_STRUCTURE.md |
| Follow-up: persistent identity profiles | **done** | `--new` creates a reusable profile; `--identity NAME` selects it; `--list-identities` lists profile files |
| Follow-up: nickname propagation | **done** | `/safechat/nick/1.0.0` announces and refreshes nicknames without opening a DM |
| Follow-up: live CLI event display | **done** | prompt_toolkit input continues polling and rendering engine events while waiting for input |
| Follow-up: CLI status line | **done** | initializes the local nickname and omits the connected-peer list from the prompt status |
| Follow-up: group password feedback | **done** | `/join` requires a password and reminds members to use the same one; undecryptable messages are ignored |
| Follow-up: full peer IDs | **done** | `/peers --full` prints full IDs, including when several peers share the same prefix |
| Follow-up: Tkinter topic history | **done** | Topic-history results now use the same conversation key as the active chat view; History controls are available on Topics and DMs tabs |
| Follow-up: preserve Tkinter focus | **done** | Incoming DMs are cached in their own conversation without switching the selected tab or active chat |
| Follow-up: offline DM history | **done** | Saved DM conversations are listed and can be opened locally while the peer is offline |
| Follow-up: history nicknames | **done** | Encrypted history records and contact metadata preserve remote nicknames for offline transcripts |
| Follow-up: Tkinter visual theme | **done** | Dark-gray/white palette with canvas-drawn pill buttons and pill-shaped input fields |
| Follow-up: runtime identity switching | **done** | GUI Identity tab and CLI `/identity` command switch profiles without restarting the application |
| Follow-up: self-discovery filtering | **done** | Own provider records are removed from discovery and local IDs are excluded from peer listings |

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

- 2026-12-13: T14 done — final verification: all 82/82 tests passing; CLI TUI functional;
  mDNS discovery; 1:1 DM + group chat walkthroughs; README.md and PROJECT_STRUCTURE.md
  written and verified. CLI log cleanup: `__main__.py` now sets libp2p py-loggers
  (libp2p.transport.manager, libp2p.host.basic_host, libp2p.protocol_muxer.multiselect_client,
  libp2p.network.swarm, libp2p.network.auto_connector, libp2p.transport.tcp.tcp,
  libp2p.kad_dht.peer_routing, multiaddr, idna) to CRITICAL, eliminating the
  `TransportManager.transport_for_dialing: no transport found...` flood,
  `--- Logging error ---` (BinaryParseError from MultiAddr `*.libp2p.direct`
  IDNA), and `Failed to open stream to ...` / `MultiselectClient handshake: read
  failed...` / `failed to upgrade security for peer...` messages. CLI exit now
  calls `engine.stop(wait=False)` (engine thread is a daemon; blocking stop
  hung >15s because the DiscoveryService cleanup is slow). CLI output is clean.

- 2026-12-13: /discover now also initiates connections: the CLI's /discover
  command lists discovered peers (as before) and, for each peer with a
  dialable multiaddr, fires engine.connect() on it ("Connect initiated to
  <id>..."). This lets two instances on the same LAN discover each other
  via /discover and auto-connect (then /peers and DM via /dm <id>).
  Tests: 82/82 still passing.

- 2026-12-13: Fixed "two terminals have the same multiaddr". Root cause: both
  instances defaulted to ~/.safechat, sharing one persisted identity (same peer
  ID, same dial multiaddr). Fixes: (1) `__main__.py` `_make_config()` now parses
  CLI args `--data-dir DIR`, `--port N`, and `--new` (fresh random data dir
  under temp) so a second terminal gets its own personality; (2) `node.py`
  `peer_multiaddr()` strips any existing `/p2p/<id>` segment from the chosen
  listen addr before re-appending, fixing a doubled `/p2p/.../p2p/...` suffix
  (this py-libp2p's `host.get_addrs()` already includes it); (3) `engine.py`
  `multiaddrs` property now matches its docstring (bare listen addrs, /p2p
  stripped). Verified in-process: two engines with separate data dirs get
  different peer IDs/multiaddrs, and identity persists per data dir across
  restarts. README updated (2-terminal walkthrough uses `--new` for terminal B;
  Configuration section documents the flags). Suite: 82/82 passing.

- 2026-12-13: Fixed "`--new` does not make a fresh personality". Root cause:
  the `safechat-cli` console script (`ui/cli.py:main`) built its own Config and
  ignored all CLI args (always `~/.safechat`), and `__main__.py` silently
  ignored unknown flags, so an unsupported invocation reused the default
  identity invisibly. Fixes: (1) new shared parser
  `safechat.config.parse_cli_args(argv)` — handles `--new`, `--data-dir`,
  `--port`, `-h/--help`, and raises SystemExit(2) on unknown options instead
  of silently ignoring them; (2) `__main__.py:_make_config()` is now a thin
  wrapper over it, and `ui/cli.py:main()` uses it too, so both entry points
  behave identically; (3) both entry points print the active data dir and
  peer id at startup so the personality is verifiable at a glance; (4) reinstalled
  the venv (`pip install -e .`) — the `safechat-cli.exe` console script had
  never been generated before. Verified end-to-end: consecutive `--new` runs
  (via `python -m safechat`, `python -m safechat.ui.cli`, and
  `safechat-cli.exe`) each printed a distinct temp data dir and peer id;
  `--bogus` exits 2 with a usage error; `--help` exits 0. Also converted
  PROGRESS.md from mixed cp1252/UTF-8 to clean UTF-8. Suite: 82/82 passing.

- 2026-12-13: Fixed "/connect does not work" report (the connect actually
  succeeded — the UX hid it). Three bugs: (1) the CLI status bar seeded
  `state.peers` once at startup and never updated it, so it always showed
  `(no peers)` even after a successful connect; (2) `/peers` listed every
  connected libp2p peer, flooding the list with DHT infrastructure (public
  bootstrap nodes + anonymous Kademlia routing peers) and burying the real
  chat peer; (3) `/connect` discarded the future and printed "(future)",
  giving no success/failure feedback. Fixes: `PeerInfo` gained an
  `is_bootstrap` flag (engine marks configured bootstrap nodes and any
  anonymous inbound connection — never /connect'ed, no DM channel, no
  nickname — as infrastructure and sorts chat peers first); `/peers` and
  `/nicklist` hide infrastructure behind a "(+N DHT bootstrap node(s)
  hidden)" summary; `_process_event` now handles PeerUpEvent/PeerDownEvent
  (keeps the status-bar peer map live), TopicEvent and ErrorEvent;
  `/connect` awaits the handshake (30s timeout) and reports
  "Connected to <pid>..." or the failure. New test
  `test_anonymous_inbound_connection_is_marked_infrastructure` locks in the
  filtering. Suite: 83/83 passing.

- 2026-12-13: Fixed the "i don't see bob" report — Bob was discovered but
  unidentifiable and unreachable from the CLI. Root causes and fixes in
  `src/safechat/ui/cli.py`: (1) every peer rendering used `pid[:8]`, and all
  libp2p ids share the `16Uiu2HA...` prefix, so Bob and the second local
  instance looked identical — added `_short()` (head 10 + tail 4, e.g.
  `16Uiu2HAm...vPbZ`) and replaced every truncation; (2) `/discover`
  truncated multiaddrs at 60 chars (mid peer id) and auto-"connected" to Qm
  bootstrap nodes — now prints full id + addr per peer, skips bootstrap
  nodes, and awaits each connect with a "Connected to ..." result; (3) the
  CLI had no way to send messages at all: `/dm <pid>` sent an empty DM and
  plain lines fell through to "Unknown command" — `/dm` now calls
  `open_dm` (handshake + E2EE, resolves the nickname), `/join` awaits the
  subscription, and plain text lines are sent via `send_dm`/`send_group` to
  the current conversation (status bar shows `conv=dm:<short>` /
  `conv=topic:<name>`; an incoming DM auto-selects it for replies);
  (4) `/connect`, `/disconnect` and `/dm` accept unique peer-id prefixes
  resolved against the live peer map + addresses remembered from
  /discover; (5) the status bar no longer lists bootstrap peers
  (`bootstrap_ids` seeded from `Config.bootstrap_nodes`), and
  PeerDiscoveredEvent/DiscoveryStatusEvent render as readable lines instead
  of raw dataclass reprs. Smoke-tested the piped-stdin loop (plain line
  without conversation -> hint; /peers, /nicklist, /quit all clean). Suite:
  83/83 passing. Not committed (per project rules).

- 2026-12-16: T12 done — added `python -m safechat.ui.tkinter_demo`, a small
  Tkinter frontend with peer-ID/multiaddr DM connect, message send, and an
  event-subscription poller for incoming messages and engine status events.
  Incoming DMs become the reply target. Added a headless integration test
  that drives two ChatEngines and verifies the demo event bridge receives and
  displays the message; `tests/test_tkinter_demo.py`: 3 passed.

- 2026-12-16: Added persistent named identity profiles. `--new` now creates a
  unique profile descriptor in `<data-root>/identities/` and starts it;
  `--identity NAME` reopens it, while `--list-identities` lists available
  profiles. Key/history data for named profiles live under
  `<data-root>/profiles/<name>/`; the default profile retains the legacy
  `<data-root>` location. Both CLI entry points use the shared parser and print
  the active profile name. Added profile create/select/list/unknown-name tests.

- 2026-12-16: Fixed nickname propagation for connected peers without an active
  DM. Added the best-effort `/safechat/nick/1.0.0` request/response stream,
  announce-on-connect and broadcast-on-`/nick`, and refreshed `PeerUpEvent`
  when a known nickname changes. Infrastructure filtering now depends on an
  explicit connect/DM marker, not whether a peer has a nickname, preserving
  `test_anonymous_inbound_connection_is_marked_infrastructure`. Fixed the CLI
  `/history` call to pass the active DM/group conversation. Two-host nickname
  tests and engine propagation test added. Fixed and covered the CLI history
  route for active DM/group conversations. Full suite: 99 passed.

- 2026-12-16: Fixed delayed incoming CLI messages. Replaced the interactive
  blocking `input()` loop with prompt_toolkit's async prompt and continue
  draining engine events while the prompt is active; `patch_stdout` keeps
  Rich output above the prompt. Redirected/piped stdin uses the simple fallback
  loop because Windows prompt_toolkit output requires a console buffer. Peer
  ID abbreviations are accepted only when at least 10 characters and unique
  among known peers, then resolved to the full ID before `/dm`. Added tests for
  live event polling and short/ambiguous prefix handling. Full suite: 99 passed.

- 2026-12-16: Initialized the CLI status nickname from `ChatEngine.nickname`
  at startup and removed `peers=...` from the status line while keeping
  `/peers` and `/nicklist` unchanged. Added regression tests; full suite:
  101 passed.

- 2026-12-16: Clarified group-room password behavior: `/join` now requires a
  password in its usage, successful joins remind users that all participants
  need the same password. Group messages also show sender and direction.
  Updated README and added CLI rendering/usage tests. Full suite: 104 passed.

- 2026-12-16: Undecryptable group events are now silently ignored as requested.
  Added `/peers --full` to display complete peer IDs for disambiguation; normal
  `/peers` remains concise. Updated help/README and added tests including two
  IDs sharing the same first 10 characters. Full suite: 105 passed.

- 2026-12-16: Expanded the Tkinter demo to provide CLI parity. Added a command
  field supporting `/help`, `/quit`, `/connect`, `/peers [--full]`,
  `/disconnect`, `/dm`, `/join`, `/leave`, `/topics`, `/discover`, `/nick`,
  `/history`, `/nicklist`, and `/addr`. Plain-text sending now targets either
  the active DM or group room. Blocking engine operations run in background
  workers and report results back through the UI queue. Added tests for command
  availability, complete peer IDs with colliding prefixes, group sending, and
  ignored undecryptable events. Full suite: 109 passed.

- 2026-12-16: Replaced the Tkinter command field with graphical navigation as
  requested. The left sidebar now switches among DMs, Topics, and searchable
  Peers; each peer row has its own Start DM button. The header includes an
  editable nickname and full, copyable local peer ID. Discovery runs on startup
  and periodically, with a manual Discover now button. The right pane hosts
  conversation-specific DM/group messages, history, and send controls. README
  and headless GUI tests updated. Full suite: 111 passed.

- 2026-12-16: Fixed Tkinter group history display. The history callback used a
  `group:<topic>` cache key while the active view uses `topic:<topic>`, so
  loaded results were not rendered. Aligned the keys and added History buttons
  directly to the DMs and Topics tabs; selecting a topic now activates it for
  history viewing. Full suite: 112 passed.

- 2026-12-16: Incoming DMs no longer switch the selected tab or active
  conversation. Messages are still cached under the sender's DM and appear
  when the user chooses that conversation. Added a regression test for
  preserving a selected topic while an unrelated DM arrives. Full suite:
  113 passed.

- 2026-12-16: Added offline DM history browsing. The engine now exposes IDs with
  saved DM logs; the GUI loads these into the DMs and searchable Peers tabs,
  opens a local conversation without dialing an offline peer, and displays its
  saved history. Encrypted history records and an encrypted contact-name cache
  retain remote nicknames for offline transcripts. Full suite: 118 passed.

- 2026-12-16: Applied a modern dark visual theme to the Tkinter frontend using
  the built-in ttk `clam` theme: coordinated colors, improved typography and
  spacing, styled navigation/buttons/entries, and dark chat/list surfaces. No
  dependency added. Full suite: 118 passed.

- 2026-12-16: Fixed GUI startup on Windows by moving list spacing from
  unsupported `Listbox` `padx`/`pady` options to the geometry manager. Verified
  actual Tk widget construction in a short desktop smoke test; full suite:
  118 passed.

- 2026-12-16: Replaced square ttk buttons and entries with canvas-drawn
  pill-shaped controls and changed the palette to grayscale dark gray/white.
  Added hover/active states for buttons; kept the dark chat and peer surfaces
  coordinated. Verified Tk widget construction and all 118 tests.

- 2026-12-16: Added runtime identity switching. The GUI has a dedicated
  Identity tab with a profile picker; CLI `/identity` lists profiles and
  `/identity NAME` switches in-process. Switching stops the old host, starts
  the selected profile, refreshes the UI/subscription, and resets active chats;
  startup selection via `--identity` remains supported. Full suite: 121 passed.

- 2026-12-16: Filtered the local peer ID from automatic/manual discovery and
  connected-peer lists. This prevents a node's own DHT provider announcement
  from appearing in `/discover`, `/peers`, or `/nicklist`. Added a discovery
  regression test. Full suite: 122 passed.
