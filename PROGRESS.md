# PROGRESS — safechat

Last updated: 2026-12-12 (T1–T5 done)

## Status

| Task | Status | Notes |
|---|---|---|
| T1 Project scaffolding | **done** | venv (Py 3.13), all deps installed, editable install OK, 12 tests pass |
| T2 Config module | **done** | `config.py` + `tests/test_config.py`; env override & dirs verified |
| T3 Identity & keys | **done** | `identity.py` + `tests/test_identity.py`; stable peer ID, X25519 E2EE key, nickname, corrupt-file rejection; 18 tests pass |
| T4 Host factory | **done** | `node.py`: TCP+Noise+mplex host, deterministic loopback binding, Identify wait helper; 2 integration tests pass |
| T5 E2EE crypto primitives | **done** | `crypto/session.py` + `crypto/topic.py`: handshake payload, X25519 ECDH + HKDF-SHA256 direction keys, AES-256-GCM envelopes with counter-as-AAD, ReplayWindow(1024), topic key derivation; 20 unit tests; suite 40 passed |
| T6 DM protocol | next | |
| T7 Chat engine | not started | |
| T8 Group chat | not started | |
| T9 Discovery | not started | |
| T10 Encrypted history | not started | |
| T11 CLI TUI | not started | |
| T12 Tkinter demo frontend | not started | independent |
| T13 README & scenario | not started | independent |
| T14 Full verification | not started | |

## Notes / decisions

- 2026-12-12: Requirements agreed with user (see SPEC.md §2). Environment check:
  system Python is 3.14.5 (unsupported on Windows by py-libp2p); Python 3.13 available
  at `C:\Users\karna\AppData\Local\Programs\Python\Python313\python.exe` — use for venv.
- SPEC.md and PLAN.md written; development order fixed (critical path T1→…→T11).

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