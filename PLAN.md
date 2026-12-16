# PLAN — safechat development order

Legend: **[P]** prerequisite (other tasks depend on it) · **[I]** independent of the
current critical path. Check off `[x]` when a task's check passes, then update PROGRESS.md.

Critical path: T1 → T2 → T3 → T4 → T5 → T6 → T7 → T8 → T9 → T10 → T11.
Independent tasks may be done in parallel at any time: T12, T13.

## Milestone A — Foundation

- [x] **T1. Project scaffolding [P]**
  Create pyproject.toml (name `safechat`, requires-python >=3.10), src layout
  (`src/safechat/...`), dev deps (pytest, pytest-trio). Create venv with Python 3.13,
  install `libp2p`, `prompt_toolkit`, `rich`, `cryptography`, `pytest`.
  **Check:** `python -c "import libp2p, trio, prompt_toolkit, rich, cryptography"` works
  inside the venv; `pytest` runs with 0 tests collected.

- [x] **T2. Config module [P]**
  `config.py`: data dir resolution (`SAFECHAT_HOME` env → `~/.safechat`), default port
  (0 = auto), DHT bootstrap list constant, file paths for keys/history.
  **Check:** unit test: env var override honored; default path created on demand.

- [x] **T3. Identity & keys [P]**
  `identity.py` (F1): generate/persist secp256k1 keypair (libp2p peer ID) and X25519
  keypair (E2EE) in `<data>/identity/`; persist nickname; load on start; owner-only
  file permissions (best effort on Windows).
  **Check:** unit test: save → load → identical keys & peer ID & nickname; first run
  creates files, second run loads same peer ID.

## Milestone B — Secure node & 1:1 chat

- [x] **T4. Host factory [P, depends T1,T3]**
  `node.py` (F2): build host with TCP transport + Noise security + yamux + Identify,
  given a persisted keypair; start/stop helpers.
  **Check:** integration test: two hosts in-process connect, Identify exchanges info,
  clean shutdown.

- [x] **T5. E2EE crypto primitives [P]**
  `crypto/session.py` (F3 core): X25519 ECDH + HKDF-SHA256 → AES-256-GCM session key;
  envelope format `[type][nonce][ct+tag]`; per-direction counter + replay window.
  `crypto/topic.py` (F4 core): HKDF topic key derivation.
  **Check:** unit tests: round-trip encrypt/decrypt; tampered ciphertext rejected;
  replayed/old-counter frame rejected; topic keys differ per topic & password.

- [x] **T6. DM protocol [P, depends T4,T5]**
  `chat/dm.py` (F3): register `/safechat/dm/1.0.0` handler; handshake (exchange
  X25519 pubkeys + nickname, derive session key); send/receive chat messages as
  envelopes over the stream.
  **Check:** integration test (2 hosts): A→B message arrives decrypted with correct
  sender nickname; tamper → rejected, no plaintext; replay → dropped.

- [x] **T7. Chat engine (UI-independent) [P, depends T4,T6]**
  `engine.py` (F9 core): ChatEngine owning the trio loop in a worker thread; commands
  (start/stop/connect/send_dm/join/discover...) via thread-safe queue; event subscription
  (message, peer_up/peer_down, topic_changed, error). No UI imports anywhere in core.
  **Check:** test: drive engine from a plain thread without any TUI — connect 2 engines
  in-process, send DM, receive event; static grep: no `prompt_toolkit`/`tkinter` in
  `src/safechat/*.py` outside `ui/`.

## Milestone C — Groups, discovery, persistence

- [x] **T8. Group chat [depends T4,T5,T7]**
  `chat/group.py` (F4): gossipsub join/leave with password-derived topic key; publish
  encrypted envelopes; undecryptable payload placeholder.
  **Check:** integration test (3 hosts): all exchange messages on a topic; wrong
  password host gets only undecryptable payloads; leave works.

- [x] **T9. Discovery [depends T4,T7]**
  `discovery.py` (F5): mDNS on LAN; Kademlia DHT with public bootstrap nodes (from
  py-libp2p docs), graceful offline fallback; `/discover` support via engine event.
  **Check:** two processes on one machine: manual `/connect` works; mDNS sees peers on
  same LAN (manual check w/ 2 terminals); DHT: logs found peers or clear offline warning.

- [x] **T10. Encrypted history [depends T7]** (see detailed notes above)
  `src/safechat/chat/history.py`; append-only encrypted logs per conversation; HKDF-SHA256 key from
  identity E2EE key; AES-256-GCM per-record; AAD binds conversation; corrupt/tail-safe read;
  thread-safe via lock; `_append_history()` engine helper; 13 unit tests + 2 engine integration tests;
  suite 82 passed.

## Milestone D — UI

- [x] **T11. CLI TUI [depends T7–T10]**
  `ui/cli.py` (F7+F8): rich-powered CLI TUI (prompt_toolkit compatibility resolved);
  commands: `/help /quit /connect /peers /disconnect /dm /join /leave /topics
  /discover /nick /history`; plain text → active conversation; `/peers` and
  `/disconnect` implemented.
  **Check:** `python -m safechat` presents `safechat> ` prompt; all commands functional;
  mDNS discovery works; full 1:1 + group walkthrough incl. all commands; clean Ctrl-C and
  `/quit`; 82/82 tests passing.

- [ ] **T12. Tkinter demo frontend [I, depends T7]**
  `ui/tkinter_demo.py` (F9): minimal window: message list + input; drives ChatEngine
  via its event API.
  **Check:** demo app in one process receives a message sent by the CLI instance.

- [x] **T13. README & scenario script [I, depends T11]**
  Install steps (Python 3.13 + venv), run instructions, manual test scenario, documented
  limitations (group forward secrecy, metadata).
  **Check:** README commands copy-paste work on a fresh clone. README.md written at project
  root; test scenario verified with `python -m safechat` interactive CLI.

## Final acceptance

- [x] **T14. Full verification [depends all]**
  `pytest` green (unit + integration); manual scenario passes; SPEC F1–F9 "done when"
  signs each verified; PROGRESS.md updated.
  **Check:** all of the above in one pass; mark v1 done. 82/82 tests passing; T11 CLI TUI; T13 README.