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

When the CLI starts, you'll see a rich header with available commands, then a
`safechat> ` prompt. Incoming messages are displayed while the prompt is idle;
you do not need to press Enter to refresh them. `/dm` accepts a full peer ID or
a unique prefix of at least 10 characters (the CLI resolves prefixes to the
full peer ID before opening the DM).

### Tkinter demo

The Tkinter frontend provides graphical controls over the same thread-safe
`ChatEngine` API:

```bash
python -m safechat.ui.tkinter_demo
```

The header shows your nickname and full peer ID. The left-side DMs, Topics, and
Peers tabs list your conversations; the Identity tab lets you switch among
saved profiles without restarting. The right pane displays the active chat.
Search known peers by nickname or full peer ID, then use a peer's **Start DM**
button to open a direct chat. Discovery starts automatically and can also be
triggered with **Discover now**. Topics have graphical Join/Leave controls,
and the message field sends to the active DM or group. A multiaddr field allows
manual connections. Saved DM conversations remain in the DMs and Peers tabs
when the other peer is offline, so their local history can still be opened.
The interface uses a dark-gray/white palette with pill-shaped buttons and
inputs. It accepts the same startup flags as the CLI.

### Commands

| Command | Description |
|---|---|
| `/help` | Show this help text |
| `/quit` | Exit the UI |
| `/connect <multiaddr>` | Connect to a peer by multiaddr |
| `/peers [--full]` | Show connected peers; `--full` includes full peer IDs |
| `/disconnect <pid>` | Disconnect from a peer |
| `/dm <pid>` | Open a 1:1 DM with peer |
| `/join <topic> <password>` | Join a group topic; all members must use the same password |
| `/leave <topic>` | Leave a group topic |
| `/topics` | List joined group topics |
| `/discover` | Trigger DHT/mDNS provider lookup |
| `/nick <name>` | Set your nickname |
| `/identity [name]` | List saved identities or switch identity without restarting |
| `/history [n]` | Show last n messages of current conversation |
| `/nicklist` | Show known peers with nicknames |

### mDNS LAN Discovery

Run two instances on the same LAN. Each will see the other's peer ID via mDNS.
Each instance needs its **own identity**, otherwise both default to the same
profile and share one peer ID / multiaddr. Create one for Terminal B with
`--new`; the app prints its generated profile name:

1. Terminal A: `python -m safechat`
2. Terminal B: `python -m safechat --new`
3. In Terminal B, type `/discover` — you should see Terminal A's peer ID
4. To reuse Terminal B's identity later, start with
   `python -m safechat --identity <printed-name>`.

### 1:1 DM Walkthrough

1. In Terminal A: `/nick Alice`
2. In Terminal B: `/nick Bob`
3. In Terminal A: `/dm <Bob's unique 10+ character peer ID prefix>` — opens a DM session
4. Messages typed in either terminal appear in the other

### Group Chat Walkthrough

1. In Terminal A: `/join party secret` — joins topic `party` with password `secret`
2. In Terminal B: `/join party secret` — same topic
3. Messages typed in either terminal appear in both

## Configuration

Data directory: `~/.safechat` (override with `SAFECHAT_HOME` env var).

CLI flags:
- `--new` — create and start a new persistent identity profile
- `--identity NAME` — select an existing profile (use `--list-identities` to list them)
- `--list-identities` — show profile names and exit
- `--data-dir DIR` — use a specific profile root (overrides `SAFECHAT_HOME`)
- `--port N` — fixed TCP listen port (default `0` = pick a free port automatically)

Profile descriptor files live in `~/.safechat/identities/`; key and history data
live under `~/.safechat/profiles/<name>/`. The default profile keeps using the
legacy `~/.safechat` data directory, preserving existing identities. `--new`
creates a persistent profile (not a temporary one), whose name can be selected
again with `--identity`.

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
