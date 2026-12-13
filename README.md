# safechat

Decentralized, encrypted P2P chat app built with Python 3.13 and py-libp2p.

## Overview

safechat provides both 1:1 direct messages and group chat rooms, using libp2p for
P2P transport, Kademlia DHT for WAN discovery, and mDNS for LAN auto-discovery.
All messaging is end-to-end encrypted using X25519 key exchange + AES-256-GCM.

The core is UI-agnostic (rich TUI + future Tkinter GUI) and exposes an async,
thread-safe service API via `ChatEngine`.

## Quick Start

```bash
# 1. Create and activate a Python 3.13 venv
python -m venv .venv
.\.venv\Scripts\activate

# 2. Install dependencies
pip install libp2p trio prompt_toolkit rich cryptography pytest pytest-trio

# 3. Install the package in editable mode
pip install -e .

# 4. Start the CLI TUI
python -m safechat
# or: safechat-cli
```

## Usage

When the CLI starts, you'll see a rich header with available commands, then `safechat> ` prompt.

### Commands

| Command | Description |
|---|---|
| `/help` | Show this help text |
| `/quit` | Exit the UI |
| `/connect <multiaddr>` | Connect to a peer by multiaddr |
| `/peers` | Show connected peers with nicknames |
| `/disconnect <pid>` | Disconnect from a peer |
| `/dm <pid>` | Open a 1:1 DM with peer |
| `/join <topic> [password]` | Join a group topic (password optional) |
| `/leave <topic>` | Leave a group topic |
| `/topics` | List joined group topics |
| `/discover` | Trigger DHT/mDNS provider lookup |
| `/nick <name>` | Set your nickname |
| `/history [n]` | Show last n messages of current conversation |
| `/nicklist` | Show known peers with nicknames |

### mDNS LAN Discovery

Run two instances on the same LAN. Each will see the other's peer ID via mDNS.
Try:

1. Terminal A: `python -m safechat`
2. Terminal B: `python -m safechat`
3. In Terminal B, type `/discover` — you should see Terminal A's peer ID

### 1:1 DM Walkthrough

1. In Terminal A: `/nick Alice`
2. In Terminal B: `/nick Bob`
3. In Terminal A: `/dm <Bob's 8-char peer ID prefix>` — opens a DM session
4. Messages typed in either terminal appear in the other

### Group Chat Walkthrough

1. In Terminal A: `/join party secret` — joins topic `party` with password `secret`
2. In Terminal B: `/join party secret` — same topic
3. Messages typed in either terminal appear in both

## Configuration

Data directory: `~/.safechat` (override with `SAFECHAT_HOME` env var).

Files:
- `identity/libp2p.key` — libp2p private key (stable peer ID)
- `identity/e2ee.key` — X25519 E2EE key
- `identity/nickname.json` — nickname persistence
- `history/` — encrypted per-conversation message history

## Limitations (documented)

- **No forward secrecy/key rotation** in group topics ( documented design choice)
- **No file transfer** in v1
- **No typing indicator**
- Group topic keys are derived from password + topic name; same password + different topic = different key
- mDNS is singleton per process; production uses one node per machine/process

## Development

```bash
# Run the full test suite
pytest -q

# Run with verbose output
pytest -v

# Run with stdin available (for tests needing input)
pytest -s
```

## See Also

- SPEC.md — full requirements specification
- PLAN.md — development task ordering
- PROGRESS.md — current status and log