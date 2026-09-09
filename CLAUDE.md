# tv-remote

Command-line control of the **YouTube app on a Samsung Frame TV** from
this machine. Pure stdlib Python 3 — no venv, no `pip install`, no dependencies.

```
python3 tv.py status
python3 tv.py play "https://youtu.be/dQw4w9WgXcQ"
python3 tv.py pause
```

## Deployment — this directory is NOT what is running

The live copy runs on a **Raspberry Pi 4**, not on the MacBook. Editing `tv.py`
here changes nothing until it is synced across. This is the single easiest thing
to get confused about.

| | |
|---|---|
| Host | `tv-pi.local` (192.168.1.60 at time of writing, DHCP) |
| User | your Pi user, key auth from the Mac (`~/.ssh/id_ed25519`) |
| Path | `/home/<user>/tv-remote/` |
| Service | `tv-remote.service`, enabled at boot |
| Serving | `tv serve --port 8765 --lan` |
| Hardware | Pi 4 Model B 2GB, Debian 13 (trixie), Python 3.13 |

```bash
# deploy a change made here
# code only -- never .tv-state.json, see below
rsync -az tv.py remote.html CLAUDE.md \
      <user>@tv-pi.local:~/tv-remote/
ssh <user>@tv-pi.local 'sudo systemctl restart tv-remote'

# watch it
ssh <user>@tv-pi.local 'journalctl -u tv-remote -f'
```

**`sudo` on the Pi needs a password and a TTY.** Anything with sudo must be run
by the user from a real terminal with `ssh -t`; a plain `ssh host 'sudo …'`
fails with "a terminal is required", and so does the Claude Code `!` prefix.
The same applies to `ssh-copy-id` and any password prompt.

### The two state files diverge on purpose

`.tv-state.json` exists on both machines and they are **not** copies of each
other. Each holds its own `tizen_token`, because the TV issues a token per
paired client — the Pi was paired separately and has its own. Do not rsync the
state file between them; sync only code.

The Pi's copy also carries `youtube_api_key`, seeded from 1Password on the Mac
and then copied once. **`op` is not installed on the Pi and is not needed** —
biometric unlock does not exist headless, which is why both secrets are cached
locally there.

### Pairing the Pi needed Art Mode off

The TV cannot display the "Allow this device?" prompt while in Art Mode: the
pairing request returns `ms.channel.timeOut` in ~0.3s instead of waiting the
usual 30s. Turn Art Mode off first (`tv art off` from an already-paired
machine), then pair. The fast-vs-slow timeout is the tell for which failure it
is.

### The Pi requires a shared secret; the Mac does not

Every HTTP request to the Pi needs the secret in `state["server_key"]`, passed
as `?key=…` or an `X-TV-Key` header. Without it: **401**, including for the UI
page itself. A bare `curl http://tv-pi.local:8765/api/status` returning 401 is
the check working, not a broken server.

**Why:** the Pi serves permanently on the LAN while holding a paired TV token,
so with no check it re-exports an *authenticated* capability — key presses the
TV would otherwise demand an on-screen prompt for — to anything on the Wi-Fi.
The TV's own DIAL interface is already open to the LAN, but it cannot send key
presses; this can.

It is plain HTTP, so the key travels in cleartext. This is a lock against
casual access and port scanners, **not** a security boundary.

`remote.html` reads the key from its own query string and forwards it on every
fetch (`withKey()` plus the `X-TV-Key` header), so the user pastes it once into
a bookmark. Any new fetch in that file must go through `withKey()`.

The Mac's `.tv-state.json` has **no** `server_key`, so a locally-bound
`tv serve` stays open — the check is skipped entirely when the key is absent.
Rotate by editing the value on the Pi and restarting the service; the CLI talks
to the agent over a Unix socket, not HTTP, so nothing else is affected.

### iOS Shortcut

One *Get Contents of URL* action, added to Control Center via the Controls
gallery:

```
http://tv-pi.local:8765/api/art?action=toggle&key=<server_key>
```

`GET /api/art` exists specifically for this — Shortcuts defaults to GET and
building a POST body by hand on a phone is miserable. `?action=` takes
`on`, `off`, `toggle`, or `status`. The `&key=` is **required** (see the shared
secret section); without it the Shortcut gets a 401 and looks silently dead.

**This button only half works** — `off` and `toggle`-out-of-Art-Mode do, `on`
does not. See the Art Mode warning below before spending time on it.

## How it works

Two protocols, stitched together:

**DIAL** (`http://<tv>:8080/ws/app/YouTube`, unauthenticated, LAN-only) is used
to discover the TV over SSDP, launch/stop the YouTube app, and — the important
part — read the app's current **`screenId`** out of the DIAL `additionalData`
block.

**Lounge** (`youtube.com/api/lounge/...`) is YouTube's own second-screen
protocol, the one behind "Link with TV code". Given a `screenId` we mint a
lounge token, open a *bind channel*, and send real commands: `setPlaylist`,
`play`, `pause`, `seekTo`, `setVolume`, `addVideo`.

The payoff of reading `screenId` from DIAL is that **there is no pairing step**.
No 12-digit code typed into the TV, ever. Anything on the LAN that can read the
DIAL response can drive the app.

## The bind channel is the tricky part

Worth knowing before editing `Lounge`:

- Responses are **length-prefixed JSON arrays** concatenated together
  (`1131\n[[0,["c","SID"...]]...`), not plain JSON. See `parse_chunks`.
- The event GET is a **hanging long-poll**. It flushes what's queued and then
  holds the socket open forever. A plain `read()` waits for an EOF that never
  arrives, so `poll()` reads incrementally and returns when the stream goes
  quiet.
- **Never call `read1()` unless `select()` says bytes are waiting.** A read that
  times out mid-chunk leaves the chunked HTTP parser unusable — every later read
  on that response dies with `OSError: cannot read from timed out object`.
- The TV **dribbles events out with multi-second gaps**. `poll(want=(...))`
  names the events worth waiting through a lull for; without it, a stray early
  `noop` makes the poll return empty and the caller sees "nothing playing".
- `nowPlaying` carries a `state` field but it **goes stale**. `onStateChange` is
  authoritative for play/pause and for the live playhead. `cmd_status` reads
  each from the right event.

## State and secrets

Cached in `.tv-state.json` (mode 600, gitignored): TV IP/MAC, `screenId`, lounge
token, and a stable `device_id` so repeated runs don't litter the TV's paired
device list.

**Deliberately not in 1Password**, against the usual convention in the global
`CLAUDE.md`: the lounge token is not a root credential. It is re-derivable from
the LAN in one unauthenticated request, carries no account access, expires in 14
days, and dies whenever the TV's YouTube app restarts. Vaulting it would add a
round trip per command to protect something anyone on the Wi-Fi can re-mint. It
is treated as a cache and re-minted automatically when stale.

A Tizen WebSocket token (port 8002) *would* be a real credential — it needs a
prompt on the TV and can't be re-derived. That path isn't implemented; see
below.

## Hard-won specifics

Each of these cost real debugging time. Don't undo them.

- **Never gate commands on DIAL's `<state>`.** It reports `stopped` for a
  running app and can go stale the other way too. The authoritative test is
  `Lounge.screen_attached()` — a `LOUNGE_SCREEN` entry in the bind response's
  device list. A command sent with no screen attached is accepted by Google's
  server and silently dropped, which looks exactly like a broken tool.
- **DIAL launch needs an `Origin` header.** Samsung answers plain
  `POST /ws/app/YouTube` with **403**. With `Origin` it's 200. Tizen's
  `POST :8001/api/v2/applications/111299001912` is the fallback.
- **`setPlaylist` needs `currentIndex=0`, not `-1`.** With `-1` the queue
  position is undefined: playback starts unreliably and `next` has no anchor.
- **`setPlaylist` does not replace the queue.** Leftovers stay lined up behind
  the new video and `next` jumps to them, so `play` sends `clearPlaylist`
  first.
- **Don't block `status` on `onVolumeChanged`.** The TV answers `nowPlaying` in
  ~0.3s but can sit on volume for 5+ seconds. Waiting for both made every
  status call take 6-12s. Wait on `nowPlaying`; take volume if it shows up.
- Restarting the app rotates the `screenId`, invalidating the token.
  `get_lounge` re-mints automatically.

## Known broken: `queue`

`queue` is **unreliable and it is the TV's fault**. Both `insertVideo` and
`addVideo` are accepted by the lounge server and then applied by the Samsung
app only sometimes — measured at roughly one success in three, with no error
either way, and identical behavior whether the commands come from one long
session or separate short ones.

`cmd_queue` therefore verifies against `hasNext` after sending and says plainly
when the TV ignored it, rather than printing a success it can't stand behind.

`next` / `prev` themselves work fine *when the queue actually has entries* —
they were never the bug. `play <url>` is the dependable way to change what's on
screen.

## Tizen remote (port 8002) and the session agent

`tv.py key`, `tv.py power` drive the TV itself rather than the YouTube app —
arrow keys, real TV volume, power. This is a **second protocol**: an
authenticated WebSocket on port 8002, spoken by a ~90-line stdlib RFC6455
client (`class WS`), so the no-dependencies rule still holds.

Its token is a **real credential** — issued by an on-screen prompt, not
re-derivable — so unlike the lounge token it lives in 1Password at
`op://Claude/Samsung Frame TV/credential`. The TV mints a fresh token on every
connect and keeps honouring the old one; the agent writes the newest back.

**Why an agent exists.** Connecting costs ~1.3s (TLS plus the TV's auth); a key
on an open connection costs ~5ms. So the first key command spawns a background
helper that holds the connection, and it exits after `TV_AGENT_IDLE` seconds
(default 300). Nothing is installed and nothing persists across the idle
timeout. Measured: cold ~2s, warm **40ms** end to end including Python startup.

Agent details worth keeping:

- It **binds the Unix socket before** reading 1Password or dialling the TV. Both
  are slow, and if the socket only appeared afterwards the caller would time out
  and spawn a *second* agent. Learned the hard way.
- `agent_alive()` distinguishes a live agent from a socket file left by one that
  was killed; a stale file is unlinked and replaced.
- The TV link is opened lazily on the first key and rebuilt once on failure, so
  the agent survives the TV sleeping.
- `tv.py agent` / `tv.py agent stop` to inspect or end it.

### The TV closes the remote channel every ~20 seconds

Measured, and **pings do not prevent it** — tested at 10s and 5s intervals, it
still dropped at ~20s. There is no keep-alive that works, so the agent
**replaces the link on a shorter clock than the TV's timeout**
(`LINK_REFRESH = 14s`, checked every `LINK_CHECK_EVERY = 5s`) rather than
waiting to discover the corpse.

Reacting instead of pre-empting was measurably worse: with a 20s ping the link
was dead for roughly half of every cycle, so about half of all commands issued
after a pause paid a failed ping plus a reconnect — reproduced at **1.08s**
against a normal 0.12s. After the change, the first command following 40s and
70s idles both measured **0.10s**.

This was behind "the first OK did nothing, the second lagged 2s, then it was
fine". Three separate faults stacked up:

1. **A dead TLS socket swallows the first write.** The kernel buffers it and
   only the *next* write raises, so press one vanished with no error and press
   two paid the rebuild. Liveness must be proven by a round-tripped `ws.ping()`,
   never by a successful `send()`.
2. **The agent rebuilt lazily**, so the cost landed on a user keypress. It now
   opens the link at startup and rebuilds from its idle loop, off the request
   path.
3. **`agent_call` treated slow as dead.** A busy agent (doing its first
   1Password unlock) could not accept connections, the client timed out, and the
   recovery path unlinked a *live* agent's socket and spawned a duplicate.
   Connect failure means dead; a slow reply just means busy. Never conflate them.

The agent also caches the Tizen token in memory for its lifetime — with a
reconnect every ~20s, re-reading 1Password each time would mean constant unlock
prompts.

Result: first press after a long idle is ~2.5ms, and the reconnect churn is
invisible. `.tv-agent.log` narrates it ("TV link died while idle; rebuilding").

**Cold start is dominated by 1Password, not the TV**: `op read` measured
anywhere from 0.6s (warm `op` session) to **12s** (biometric re-unlock), against
1.3s for the TV. If cold starts feel slow, that is what to blame. Raising
`TV_AGENT_IDLE` makes them rarer; caching the token next to the lounge token
would remove them entirely, at the cost of putting a real credential on disk —
deliberately not done without the user asking.

Keys accept short names (`up`, `ok`, `volup`, `back`) or raw `KEY_*` codes; see
`KEY_ALIASES`. `tizen_send_keys` spaces them 120ms apart because the TV drops
keys sent back to back.

## Web UI (`tv.py serve`)

`serve` runs a small stdlib HTTP server on this machine and hands out
`remote.html`: a D-pad, transport controls, volume, and a paste-a-link box,
polling `/api/status` every 5s.

**It has to run locally.** A published web artifact is served from another
origin and could not reach `192.168.1.50` or the agent socket, so the buttons
would be decorative. The page talks to `127.0.0.1`, which talks to the TV.

- `--lan` binds 0.0.0.0 and prints the address to open on a phone. Everyone on
  the Wi-Fi can drive the TV while it runs, which is the same exposure the TV
  already has.
- Routes: `GET /`, `GET /api/status`, `POST /api/key`, `POST /api/lounge`,
  `POST /api/play`. Errors come back as `{ok: false, error}` with HTTP 200 so
  the page can surface them as a toast.
- Keys go through the session agent, so the UI gets the same ~5ms presses.

**Three things make the UI feel responsive; none are optional.**

1. **`StatusCache` serves status from a background snapshot.** Building one
   costs 2-7s, and browsers pipeline over a single keep-alive connection, so
   serving it inline put every button press behind an in-flight status poll.
   That was the whole "laggy, presses don't work" report: `/api/key` measured
   0.6ms on its own while `/api/status` measured 2-7s on the same socket.
   Cached, status answers in 0.4ms and nothing queues behind it.
2. **`serve` keeps the key agent warm** with a ping thread. Otherwise the first
   press after the agent idles out pays the cold start -- measured at 20s, and
   it *timed out and returned an error*. In a UI a slow button is bad; a button
   that fails is worse.
3. **`tizen_send_keys` spaces keys against the last key this process sent**,
   not merely within one batch. Every UI tap is its own HTTP request, so
   per-batch spacing did nothing and rapid taps landed back to back, where the
   TV silently drops them.

`StatusCache` also infers play/pause by watching whether the playhead moved
between samples, because the TV frequently answers without `onStateChange`.

## read_playback() and the two-session rule

Two behaviours of this TV shape `lounge_action`:

1. `nowPlaying` and `onStateChange` arrive **in either order**, and each holds
   half the answer -- videoId from the first, live playhead and play/pause from
   the second. `read_playback()` waits for one then briefly for its partner.
   Reading only one is why `state` came back null in the UI.
2. **A session that has polled for events stops acting on commands.** So
   read-then-act flows (play/pause toggle, relative seek) deliberately use one
   session to read and a *fresh* one to send. Collapsing them back into a
   single session looks tidier and silently breaks the toggle.

## Search instead of typing (`tv.py search`)

Typing on a TV remote is miserable, so the tool mostly sidesteps it: search
runs *here* against the YouTube Data API (key at
`op://Claude/youtube-api/credential`, cached in memory per process), and the
chosen result is pushed to the TV over Lounge. No on-screen keyboard at all.

```
tv.py search "veritasium" --channel --play 1     # channel's latest uploads
tv.py search "black hole" --play 2               # a specific video
```

Picking a **channel** plays its uploads playlist. That id is just the channel
id with `UC` swapped for `UU` — no extra API call (`uploads_playlist`).

The web UI's one box does both: anything link-shaped goes straight to
`/api/play`, anything else searches and renders tappable results with
thumbnails. Videos / Channels / Playlists switch the search type.

## `tv.py type` -- real text input, unverifiable

`SendInputString` over the Tizen channel (`tizen_send_text`) types into
whatever field the TV has focused. The device advertises
`ImeSyncedSupport: true` and accepts the payload without complaint.

**It has never been confirmed to actually land text.** Like key presses, the
channel acknowledges nothing, and with no field focused there is no observable
effect — sending to an unfocused TV looks identical to success. Treat a
successful send as "delivered to the TV", not "the text appeared". Prefer
`search` wherever it applies; `type` is for text boxes outside YouTube.

## The agent outlives deploys — `serve` now recycles it

The agent is a separate long-lived process that survives both a file replace
and a `systemctl restart`, so it keeps running the **old code** and the **old
cached TV address**. `cmd_serve` therefore stops any existing agent on startup.

This is not hypothetical. A stale agent spent two days sending key presses to
the IP the TV had left when it moved from Wi-Fi to Ethernet, logging
`OSError: [Errno 113] No route to host` where nobody looked, while
`agent_call` still returned `{"ok": true}` — because a send that never reaches
the TV is indistinguishable from one that does. Earlier it caused a fresh
`/api/type` to fail with `KeyError: 'keys'` from a pre-patch agent.

When debugging anything that "sends fine but does nothing", check the agent's
age first:

```
python3 tv.py agent          # pid
tail ~/tv-remote/.tv-agent.log
python3 tv.py agent stop     # forces a fresh one on next use
```

## Command layout

Top level is **the TV**: `status`, `playpause`, the key shortcuts
(`up down left right ok back volup voldown`), `key`, `power`, `type`, plus
setup (`discover`, `wake`, `serve`, `agent`).

**YouTube lives under `yt`**: `tv.py yt play|pause|resume|next|prev|stop|seek|
queue|volume|mute|unmute|launch|kill|search`.

The old top-level YouTube names still work as **hidden aliases** —
`add_youtube_commands(sub, suppress=True)` registers them a second time — so
`tv.py pause` and anything scripted against it keep working. Note argparse
prints a literal `==SUPPRESS==` for a suppressed *subparser* help string, so an
alias is hidden by passing no `help` at all, not by `help=argparse.SUPPRESS`.

## `playpause` is two OK presses; `pause` is not

`cmd_playpause` sends `KEY_ENTER` twice over Tizen: in the YouTube TV app the
first OK raises the player controls and the second hits play/pause. The user
asked for this after finding `tv key ok ok` noticeably snappier than the Lounge
pause. `yt pause` stayed exactly as it was.

Wall-clock at the CLI is close (~0.19s vs ~0.24s, since the 120ms inter-key gap
dominates), but *the TV reacts sooner* because the path is LAN-local instead of
a round trip through Google's servers. Perceived latency is what changed.

Two consequences, both deliberate:

- **It toggles.** It resumes an already-paused video, where `yt pause` is
  idempotent. That is why both exist rather than one replacing the other.
- **It needs player focus.** Sitting in a menu, two OKs activate whatever is
  highlighted. Fine for the "pause what I'm watching" case it exists for.

## Frame TV: Art Mode and the two power presses

### Read this before touching Art Mode — 2026-09-06

**Art Mode can be turned OFF remotely, but not ON.** Both routes were tested
with the owner watching the screen, which is the only trustworthy oracle here.

| | |
|---|---|
| `set_artmode_status` = `off` | **Works.** Confirmed visually. |
| `set_artmode_status` = `on` | **No-op.** Returns `{}`, screen unchanged. |
| `KEY_POWER` | **Exit key, not a toggle.** Takes Art Mode → home, and TV Plus → home. Never *enters* Art Mode. |
| `get_artmode_status` | **Unreliable. Never read it.** Sticks on `"on"` while the screen shows normal mode. |

The stale status field is the trap that cost the most time. The original toggle
read it, then set the opposite — so it always concluded "on, therefore turn
off", meaning it could exit Art Mode but never enter it. That is exactly how it
looked broken. Both `cmd_art` and the HTTP route now toggle **statelessly**
(send, never read); the read is gone but the underlying `on` command still does
not work, so the button is only half functional.

The desync is **not caused by our writes** — it was observed after a run that
used only `KEY_POWER` and never touched the art API. It appears to happen
whenever the TV leaves Art Mode by any means.

The TV also **wedges** periodically: host present on the channel, reads stale,
writes ignored in both directions. The owner's recovery is physical and
non-obvious — spam the remote's power button ~20 times quickly, long-press to
power off, then a single short press brings Art Mode back after a loading
spinner. Nothing over the network reproduces this.

**Recommendation: do not ship an Art Mode button on this hardware.** SmartThings
exposes Frame art mode as a proper capability and is the only route likely to
give a working one — see the deferred-ideas memory note.

### The art channel

The Frame exposes a separate WebSocket channel, `com.samsung.art-app` on the
same port 8002, which takes `get_artmode_status` / `set_artmode_status` and
reports back `art_mode_changed`. Requests are wrapped oddly — a JSON string inside
`params.data` of a `ms.channel.emit` — and replies come back the same way, so
`art_request` double-decodes. It opens its own short-lived connection rather
than sharing the agent's remote-control socket; art commands are rare enough
that the ~1.3s handshake is cheaper than holding a second link alive.

### The art app unloads, and the channel does not tell you

The art channel accepts a connection whether or not the TV's art app is
running, so with the app unloaded every request simply **times out** — nothing
rejects it, nothing receives it. `art_request` therefore inspects the client
list on connect and raises `ArtHostMissing` when no member is flagged
`isHost`, failing in milliseconds instead of seconds.

That absence is also a reliable reading: **no art app loaded means Art Mode is
off**, since the app must run to display art. `art_status()` returns `"off"`
rather than `None` in that case.

The recovery is a short `KEY_POWER` over the remote channel, which toggles Art
Mode regardless of the art app's state (`art_toggle_via_power`). Switching *on*
this way is slow — the app has to load and register as host, which takes
several seconds — so it polls for up to 20s before reporting. An earlier
version read the state after 2s, saw the old value, and wrongly told the user
the TV was being finnicky.

**There is no way to keep the app loaded.** Tizen manages app lifecycle and
exposes no pin-in-memory API on any channel here. The only way to load it is to
enter Art Mode, which is the thing being requested anyway.

### Never decide from a status read

`cmd_art` and `/api/art` both toggle statelessly — they send and never read
current state first. See the Art Mode warning above for why: the one field that
would tell you goes stale and reports `"on"` indefinitely.

### CLI confirms, HTTP does not

`cmd_art` verifies after setting and says so when the TV disagrees, rather than
claiming success on a set the TV ignored.

`POST/GET /api/art` is deliberately **optimistic**: it applies the change on a
background thread and answers immediately with `"pending": true`, measured at
~0.15s against up to 20s for the confirming path. It backs an iOS Control
Center button that the user taps while standing in front of the TV, so the
screen is the confirmation. Do not "fix" this by making it wait. `art_status()` retries a few times:
the TV often answers nothing on the first ask, particularly right after a set,
and a null reading is indistinguishable from a failure to the caller.

Art Mode is also a button in the web UI (`/api/art`) and rides along in
`/api/status` as `art`, wrapped in a try/except so a flaky art read can never
break status.

### Remote power-off does not work on this model — tested exhaustively

`tv.py off` is kept because it verifies and reports honestly, not because it
works. With the user watching the TV, on 2026-09-04:

- **`KEY_POWEROFF` is ignored.** Sent cleanly, `PowerState` stayed `on`.
- **A held `KEY_POWER` behaves exactly like a click.** The press/release pair is
  delivered faithfully — measured 3.03s and 6.01s for 3s and 6s holds — and the
  TV stayed on. Long press is a behaviour of the *physical remote's firmware*;
  the TV does not re-derive it from a key held over the network. This is why
  `off --hold` "acts as a short press".
- **Power keys do reach the TV**, so this is not a delivery problem — but see
  the Art Mode section: `KEY_POWER` is an *exit* key, not a toggle. An earlier
  version of this file claimed it "reliably toggles Art Mode on↔off". That was
  wrong, and was verified only against `get_artmode_status`, which lies.
- **UPnP on 9197 has no power service** — only `RenderingControl`,
  `ConnectionManager`, `AVTransport`.

**`off` is disabled and exits 1** unless given `--force`; the refusal message
carries the evidence above. Two reasons: it never worked, and stray power keys
are a suspect in twice dropping the TV into Multi View. With `--force` it still
polls `PowerState` afterwards and reports honestly. Do not re-enable it by
default, and do not "fix" it by adding more key guesses.

### Wake-on-LAN does not work either — tested 2026-09-05, wired

Ethernet was added specifically to test this, which removed WoWLAN as an
excuse. It still fails.

- Correct **wired** MAC (`aa:bb:cc:dd:ee:ff`, distinct from the Wi-Fi
  `11:22:33:44:55:66` — they change together with the IP when the TV switches
  interface).
- *Power On with Mobile* enabled in Expert Settings.
- Sent from both the Mac and the Pi to six targets: `255.255.255.255`,
  `192.168.1.255` and unicast, on ports 7 and 9. No response in 60s.

**Why:** in standby this TV stays reachable for roughly a minute, then drops
its network interface entirely. With the NIC down nothing is listening, so no
packet can arrive. *Power On with Mobile* appears to mean SmartThings' own
protocol rather than WoL.

That also kills `tv on` (`KEY_POWERON`): same missing interface. Both commands
now refuse unless given `--force`, with the evidence in the refusal text.

`wake()` itself was improved during the test and is worth keeping: it sends to
the limited broadcast, the subnet-directed broadcast, and unicast, on both
ports. A limited broadcast from a wireless client is often not bridged onto the
wired segment, which was a real gap.

**So this TV does no remote power in either direction over local protocols.**
Do not spend more time on key codes or packet variants.

**The known working route is SmartThings** (cloud, needs a Samsung personal
access token). It is now the answer to *three* separate dead ends — power off,
power on, and possibly the Sonos audio routing — which makes it far more worth
the setup than any one alone. Deferred by the user; see the auto-memory notes.

## Other gotchas

- `wake` and `on` are **disabled behind `--force`** — see the power section.
- `kill` (stop the app) is implemented but never exercised.
- The first key or two after the agent connects used to vanish: the TV
  accepts the channel before it will act on keys. `connection()` settles for
  600ms after connecting.
- The Frame drops to Art Mode on its own, which closes YouTube and detaches the
  lounge screen. That's the usual cause of a sudden "isn't listening" error.

## Not implemented

Anything that isn't the YouTube app. Power-on, input switching, volume at the
*TV* level rather than the app level, and arrow-key navigation all need the
**Tizen WebSocket API** on port 8002 — this set reports `TokenAuthSupport:
true`, so it requires a one-time "allow this device" prompt on the TV, and the
resulting token *should* go in 1Password. `SmartThings` (cloud) is the other
route and would survive the TV being on a different network.

## Device

`the Frame TV`, QN55LS03DAFXZA, Tizen, currently `192.168.1.50`,
MAC `11:22:33:44:55:66`. IP is cached but re-discovered with `tv.py discover`
if it moves.

Driven from `tv-pi.local` (Raspberry Pi 4) — see **Deployment** at the top.
The Pi is on Wi-Fi; `eth0` is down. Wiring it up is worth doing, and is the
missing piece for ever testing Wake-on-LAN.

## Provenance

Built in a single session with Claude Code, 2026-09-03/06, from "can I control
the YouTube app on my TV?" through to a Raspberry Pi deployment. Nearly every
non-obvious thing in this file was measured against a real TV rather than
looked up.

Install-specific values (MAC addresses, IPs, the session transcript) live in
`LOCAL-NOTES.md`, which is not tracked.
