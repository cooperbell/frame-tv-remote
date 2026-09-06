# tv-remote

Control a Samsung Frame TV — its YouTube app, its keys, and its Art Mode — from
a terminal, a web page, or an iOS Control Center button.

Pure standard-library Python 3. No venv, no `pip install`, no dependencies.

```bash
python3 tv.py status
python3 tv.py yt search "veritasium" --channel --play 1
python3 tv.py art toggle
python3 tv.py serve --lan          # web remote, phone-friendly
```

## What it speaks

Four protocols, none of them officially documented for this purpose:

| | |
|---|---|
| **DIAL** | LAN, unauthenticated. Discovery, launching the YouTube app, and reading its `screenId`. |
| **YouTube Lounge** | The protocol behind "Link with TV code". Queue videos, play/pause, seek, read what's playing. |
| **Tizen remote** | Authenticated WebSocket on port 8002. Key presses, text input. Includes a ~90-line RFC6455 client written against the standard library. |
| **Frame art channel** | Same port, separate channel. Art Mode on/off, deterministically. |

The payoff of reading `screenId` out of DIAL is that **there is no pairing code
to type** for YouTube control — the TV publishes what you need.

## Features

- **Search from your keyboard, not the TV's on-screen one.** `yt search` queries
  the YouTube Data API locally and pushes the result to the TV. Picking a
  channel plays its latest uploads.
- **Art Mode as a real API**, rather than the Frame's finnicky power-button
  toggle — with a fallback for when the TV's art app has unloaded.
- **A session agent** that holds the TV connection open, so key presses land in
  ~5ms instead of ~450ms.
- **A web UI** with a D-pad, transport controls, search, and a shared-secret
  gate, designed to work from a phone.
- **Runs on a Raspberry Pi** so none of it depends on a laptop being awake.

## Honest limitations

This TV is finnicky and the code says so where it matters:

- **No remote power, in either direction.** `KEY_POWEROFF` is ignored, a held
  `KEY_POWER` behaves as a click, Wake-on-LAN fails even wired, and there is no
  UPnP power service. Those commands refuse to run rather than fail silently.
- **`type` does not reach YouTube**, which draws its own keyboard rather than
  using the system IME. Use search instead.
- **Queueing is unreliable** — the TV accepts the command and applies it perhaps
  one time in three. The tool verifies and tells you when it was ignored.

## Documentation

`CLAUDE.md` is the real documentation: protocol details, the deployment layout,
and a long list of hard-won specifics with the measurements behind them. Read it
before changing anything — several of the odder-looking decisions are load
bearing.

## Setup

1. `python3 tv.py discover` — finds the TV on the LAN
2. `python3 tv.py art status` — pairs on first use; accept the prompt on the TV
3. Optionally put a YouTube Data API key in `.tv-state.json` for search

Secrets live in `.tv-state.json` (mode 600, gitignored), seeded from 1Password
where available.
