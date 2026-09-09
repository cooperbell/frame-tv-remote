#!/usr/bin/env python3
"""Remote control for the YouTube app on a Samsung TV.

Two protocols, no external dependencies:

  DIAL   (LAN, unauthenticated)  -- discover the TV, launch/stop the YouTube
                                    app, and read the app's `screenId`.
  Lounge (youtube.com, token)    -- drive the running app: queue videos,
                                    play/pause/seek/volume, read now-playing.

The screenId published over DIAL is what lets us mint a lounge token without
ever typing a "Link with TV code" pairing code by hand.
"""

import argparse
import base64
import html
import json
import os
import random
import re
import secrets
import select
import socket
import ssl
import stat
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid

STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tv-state.json")

SSDP_ADDR = ("239.255.255.250", 1900)
SSDP_ST = "urn:dial-multiscreen-org:service:dial:1"
YOUTUBE_DIAL_APP = "YouTube"
YOUTUBE_TIZEN_APP = "111299001912"

LOUNGE_TOKEN_URL = "https://www.youtube.com/api/lounge/pairing/get_lounge_token_batch"
BIND_URL = "https://www.youtube.com/api/lounge/bc/bind"

# The lounge server rejects requests without a browser-ish UA.
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    """Write state back, merging with whatever else is on disk.

    Several processes share this file -- the CLI, the web server and the key
    agent -- and each holds a dict loaded at startup. Writing that dict
    wholesale silently deletes any key another process added in the meantime.
    Set a value to None to remove it.
    """
    merged = load_state()
    merged.update(state)
    for key in [k for k, v in merged.items() if v is None]:
        del merged[key]
    state.clear()
    state.update(merged)

    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(merged, f, indent=2)
    # The lounge token controls the TV's YouTube session; keep it owner-only.
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, STATE_PATH)


# --------------------------------------------------------------------------
# DIAL / LAN
# --------------------------------------------------------------------------

def http(url, data=None, method=None, headers=None, timeout=10):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def discover(timeout=5):
    """SSDP M-SEARCH for DIAL receivers. Returns a list of dicts."""
    msg = "\r\n".join([
        "M-SEARCH * HTTP/1.1",
        "HOST: 239.255.255.250:1900",
        'MAN: "ssdp:discover"',
        "MX: 3",
        f"ST: {SSDP_ST}",
        "", "",
    ]).encode()

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.settimeout(1.0)
    for _ in range(3):
        s.sendto(msg, SSDP_ADDR)

    found, deadline = {}, time.time() + timeout
    while time.time() < deadline:
        try:
            data, addr = s.recvfrom(8192)
        except socket.timeout:
            continue
        text = data.decode("utf-8", "replace")
        if "samsung" not in text.lower():
            continue
        mac = None
        m = re.search(r"WAKEUP:\s*MAC=([0-9a-fA-F:]+)", text)
        if m:
            mac = m.group(1)
        found[addr[0]] = {"ip": addr[0], "mac": mac}
    s.close()

    for ip, dev in found.items():
        try:
            _, body = http(f"http://{ip}:8001/api/v2/", timeout=5)
            info = json.loads(body).get("device", {})
            dev["name"] = info.get("name")
            dev["model"] = info.get("modelName")
            dev["power"] = info.get("PowerState")
        except Exception:
            pass
    return list(found.values())


def dial_app_url(ip):
    """DIAL's Application-URL lives in a response header, not the body."""
    req = urllib.request.Request(f"http://{ip}:7678/nservice/")
    with urllib.request.urlopen(req, timeout=8) as r:
        url = r.headers.get("Application-URL")
    return (url or f"http://{ip}:8080/ws/app/").rstrip("/")


def dial_youtube_state(ip):
    """Returns (state, screen_id). state is 'running' | 'stopped' | None."""
    try:
        _, body = http(f"{dial_app_url(ip)}/{YOUTUBE_DIAL_APP}", timeout=8)
    except Exception:
        return None, None
    if not body:
        return None, None
    state = None
    m = re.search(r"<state>([^<]+)</state>", body)
    if m:
        state = m.group(1)
    screen = None
    m = re.search(r"<screenId>([^<]+)</screenId>", body)
    if m:
        screen = m.group(1)
    return state, screen


def dial_launch(ip):
    """Start the YouTube app. Returns the HTTP status that worked.

    Samsung's DIAL server enforces an Origin check and answers 403 without
    one, so the header is required rather than optional. If DIAL still
    refuses, the Tizen application endpoint launches the same app by id.
    """
    url = f"{dial_app_url(ip)}/{YOUTUBE_DIAL_APP}"
    try:
        status, _ = http(url, data=b"", method="POST", headers={
            "Content-Type": "text/plain;charset=utf-8",
            "Origin": "package:com.google.android.youtube",
        }, timeout=10)
        return status
    except urllib.error.HTTPError as e:
        if e.code != 403:
            raise
    status, _ = http(f"http://{ip}:8001/api/v2/applications/{YOUTUBE_TIZEN_APP}",
                     data=b"", method="POST", timeout=10)
    return status


def dial_stop(ip):
    url = f"{dial_app_url(ip)}/{YOUTUBE_DIAL_APP}/run"
    status, _ = http(url, method="DELETE", timeout=10)
    return status


def local_broadcast():
    """The subnet-directed broadcast address for this host, e.g. x.y.z.255.

    Assumes a /24, which is what this network is. Worth sending to as well as
    255.255.255.255: routers treat the two differently, and a limited
    broadcast from a wireless client is often not bridged onto the wired
    segment -- which is precisely the path from this Pi to the TV.
    """
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 1))  # TEST-NET; sends nothing
        own = probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()
    return own.rsplit(".", 1)[0] + ".255"


def wake(mac, extra_targets=()):
    """Wake-on-LAN magic packet, sent every way that might land."""
    clean = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(clean) != 12:
        raise ValueError(f"bad MAC: {mac}")
    packet = b"\xff" * 6 + bytes.fromhex(clean) * 16

    targets = ["255.255.255.255"]
    subnet = local_broadcast()
    if subnet:
        targets.append(subnet)
    targets.extend(t for t in extra_targets if t)

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sent = []
    for target in targets:
        for port in (9, 7):
            try:
                s.sendto(packet, (target, port))
                sent.append(f"{target}:{port}")
            except OSError:
                pass
    s.close()
    return sent


# --------------------------------------------------------------------------
# Lounge
# --------------------------------------------------------------------------

def mint_lounge_token(screen_id):
    data = urllib.parse.urlencode({"screen_ids": screen_id}).encode()
    _, body = http(LOUNGE_TOKEN_URL, data=data, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": UA,
    }, timeout=15)
    screens = json.loads(body).get("screens", [])
    if not screens or "loungeToken" not in screens[0]:
        raise RuntimeError(f"no lounge token returned: {body[:200]}")
    return screens[0]["loungeToken"], screens[0].get("expiration")


def parse_chunks(raw):
    """The bind channel returns length-prefixed JSON arrays back to back."""
    events, i = [], 0
    while i < len(raw):
        nl = raw.find("\n", i)
        if nl == -1:
            break
        try:
            n = int(raw[i:nl].strip())
        except ValueError:
            break
        chunk = raw[nl + 1:nl + 1 + n]
        i = nl + 1 + n
        try:
            events.extend(json.loads(chunk))
        except json.JSONDecodeError:
            pass
    return events


class Lounge:
    """One bind session. Short-lived: we connect, act, and drop."""

    def __init__(self, token, device_id, name="Jarvis"):
        self.token = token
        self.device_id = device_id
        self.name = name
        self.sid = None
        self.gsession = None
        self.rid = random.randint(10000, 99999)
        self.ofs = 0
        self.aid = 0
        self.events = []

    def _params(self, **extra):
        p = {
            "device": "REMOTE_CONTROL",
            "id": self.device_id,
            "name": self.name,
            "app": "youtube-desktop",
            "mdx-version": "3",
            "loungeIdToken": self.token,
            "VER": "8",
            "v": "2",
            "t": "1",
            "CVER": "1",
            "zx": "%030x" % random.getrandbits(120),
        }
        if self.sid:
            p["SID"] = self.sid
        if self.gsession:
            p["gsessionid"] = self.gsession
        p.update(extra)
        return p

    def _post(self, params, body, timeout=15):
        url = BIND_URL + "?" + urllib.parse.urlencode(params)
        data = urllib.parse.urlencode(body).encode()
        _, text = http(url, data=data, method="POST", headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": UA,
            "Origin": "https://www.youtube.com",
        }, timeout=timeout)
        return text

    def _absorb(self, raw):
        evs = parse_chunks(raw)
        for ev in evs:
            if isinstance(ev, list) and len(ev) >= 2:
                self.aid = max(self.aid, ev[0] if isinstance(ev[0], int) else 0)
                payload = ev[1]
                if isinstance(payload, list) and payload:
                    if payload[0] == "c":
                        self.sid = payload[1]
                    elif payload[0] == "S":
                        self.gsession = payload[1]
        self.events.extend(evs)
        return evs

    def connect(self):
        self.rid += 1
        raw = self._post(self._params(RID=str(self.rid)), {"count": "0"})
        self._absorb(raw)
        if not self.sid:
            raise RuntimeError("lounge bind failed (no SID) - token may be stale")
        return self

    def send(self, command, **kwargs):
        self.rid += 1
        body = {"count": "1", "ofs": str(self.ofs), "req0__sc": command}
        for k, v in kwargs.items():
            body[f"req0_{k}"] = str(v)
        self.ofs += 1
        raw = self._post(self._params(RID=str(self.rid), AID=str(self.aid)), body)
        return self._absorb(raw)

    def has(self, *names):
        return any(isinstance(ev, list) and len(ev) >= 2
                   and isinstance(ev[1], list) and ev[1]
                   and ev[1][0] in names
                   for ev in self.events)

    def poll(self, timeout=6, idle=0.5, want=(), grace=3):
        """Drain pending events off the channel.

        This GET is a hanging long-poll: the server flushes whatever it has
        queued and then holds the connection open indefinitely waiting for
        more. So we read incrementally and return once the stream goes quiet,
        rather than waiting for an EOF that never comes.

        The TV often dribbles events out with gaps between them, so `want`
        names the events worth waiting through a lull for; without it we
        return as soon as the stream goes quiet.
        """
        params = self._params(RID="rpc", SID=self.sid, CI="0",
                              AID=str(self.aid), TYPE="xmlhttp")
        url = BIND_URL + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Origin": "https://www.youtube.com"})

        raw = ""
        deadline = time.time() + timeout
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                full, lulls = False, 0
                while time.time() < deadline:
                    # Never call read1() unless bytes are actually waiting: a
                    # read that times out mid-chunk poisons the HTTP parser and
                    # the response can't be read from again.
                    if not full and not select.select([r], [], [], idle)[0]:
                        lulls += 1
                        if want and not self._pending_has(raw, want):
                            # Still missing something. Hold through a short run
                            # of silence, but don't burn the whole deadline --
                            # the event may simply never come (e.g. asking what
                            # is playing when nothing is).
                            if raw and lulls >= grace:
                                break
                            continue
                        if raw:
                            break  # drained
                        continue
                    lulls = 0
                    block = r.read1(4096)
                    if not block:
                        break
                    # A full block may mean more is already buffered in the TLS
                    # layer, where select() can't see it.
                    full = len(block) == 4096
                    raw += block.decode("utf-8", "replace")
                    # Return the moment we have what we came for, rather than
                    # sitting through another idle window first.
                    if want and not full and self._pending_has(raw, want):
                        break
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError):
            pass
        return self._absorb(raw) if raw else []

    def _pending_has(self, raw, want):
        """Have the wanted events shown up, in this read or an earlier one?"""
        if self.has(*want):
            return True
        return any(isinstance(ev, list) and len(ev) >= 2
                   and isinstance(ev[1], list) and ev[1]
                   and ev[1][0] in want
                   for ev in parse_chunks(raw))

    def screen_attached(self):
        """Is the TV actually listening on this session?

        The authoritative test. DIAL's <state> is unreliable in both
        directions, and a command sent with no LOUNGE_SCREEN attached is
        accepted by the server and then silently dropped.
        """
        status = self.latest("loungeStatus") or {}
        try:
            devices = json.loads(status.get("devices", "[]"))
        except (json.JSONDecodeError, TypeError):
            return False
        return any(d.get("type") == "LOUNGE_SCREEN" for d in devices)

    def latest(self, *names):
        """Most recent payload for any of the named events."""
        for ev in reversed(self.events):
            if (isinstance(ev, list) and len(ev) >= 2
                    and isinstance(ev[1], list) and ev[1]
                    and ev[1][0] in names):
                return ev[1][1] if len(ev[1]) > 1 else {}
        return None


# --------------------------------------------------------------------------
# Tizen remote (port 8002) -- LAN-local key presses
# --------------------------------------------------------------------------

TIZEN_PORT = 8002
TIZEN_OP_REF = "op://Claude/Samsung Frame TV/credential"
AGENT_SOCKET = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            ".tv-agent.sock")
AGENT_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         ".tv-agent.log")
AGENT_IDLE = int(os.environ.get("TV_AGENT_IDLE", "300"))

# This TV closes the remote channel after roughly 20s idle, and no ping
# interval prevents it (tested at 10s and 5s). So rebuild on a shorter clock
# than its timeout rather than waiting to discover the corpse.
LINK_REFRESH = 14        # replace a link this old
LINK_CHECK_EVERY = 5     # how often the idle loop looks
LINK_PING_AFTER = 6      # prove the link before using it if older than this


class WS:
    """Just enough RFC6455 for small JSON text frames, on the stdlib."""

    def __init__(self, host, port, path, timeout=15):
        ctx = ssl.create_default_context()
        # The TV presents a self-signed cert for its own LAN address.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((host, port), timeout=timeout)
        self.sock = ctx.wrap_socket(raw, server_hostname=host)
        self.sock.settimeout(timeout)
        self.buf = b""
        self._handshake(host, port, path)

    def _handshake(self, host, port, path):
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n".encode())
        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n")[0].decode()
        if "101" not in status:
            raise ConnectionError(f"upgrade refused: {status}")

    def _frame(self, opcode, payload=b""):
        mask = os.urandom(4)
        n = len(payload)
        frame = bytearray([0x80 | opcode])  # FIN + opcode
        if n < 126:
            frame.append(0x80 | n)
        elif n < 65536:
            frame.append(0x80 | 126)
            frame += struct.pack(">H", n)
        else:
            frame.append(0x80 | 127)
            frame += struct.pack(">Q", n)
        frame += mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return bytes(frame)

    def send(self, text):
        self.sock.sendall(self._frame(0x1, text.encode()))

    def ping(self, timeout=1.5):
        """Round-trip a ping frame. False means the link is gone.

        Needed because a dead TLS socket swallows the first write without
        error -- the kernel buffers it and only the *next* write raises. That
        cost the user a silently-lost first key press every time the TV had
        dropped us, so liveness has to be proven by a reply, not by a
        successful send.
        """
        original = self.sock.gettimeout()
        try:
            self.sock.sendall(self._frame(0x9))
            self.sock.settimeout(timeout)
            deadline = time.time() + timeout
            while time.time() < deadline:
                opcode, _ = self._recv_frame()
                if opcode == 0xA:       # pong
                    return True
                if opcode == 0x8:       # close
                    return False
            return False
        except (OSError, ConnectionError, ssl.SSLError):
            return False
        finally:
            try:
                self.sock.settimeout(original)
            except OSError:
                pass

    def _fill(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk

    def _recv_frame(self):
        """One frame, as (opcode, payload bytes)."""
        self._fill(2)
        opcode = self.buf[0] & 0x0F
        length = self.buf[1] & 0x7F
        offset = 2
        if length == 126:
            self._fill(4)
            length = struct.unpack(">H", self.buf[2:4])[0]
            offset = 4
        elif length == 127:
            self._fill(10)
            length = struct.unpack(">Q", self.buf[2:10])[0]
            offset = 10
        self._fill(offset + length)
        payload = self.buf[offset:offset + length]
        self.buf = self.buf[offset + length:]
        return opcode, payload

    def recv(self):
        while True:
            opcode, payload = self._recv_frame()
            if opcode == 0x8:
                raise ConnectionError("server closed")
            if opcode in (0x9, 0xA):
                continue  # control frame; not what a caller asked for
            return payload.decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# Short names so you can type `tv key up up ok` instead of shouting KEY_ENTER.
KEY_ALIASES = {
    "up": "KEY_UP", "down": "KEY_DOWN", "left": "KEY_LEFT",
    "right": "KEY_RIGHT", "ok": "KEY_ENTER", "enter": "KEY_ENTER",
    "back": "KEY_RETURN", "home": "KEY_HOME", "menu": "KEY_MENU",
    "power": "KEY_POWER", "play": "KEY_PLAY", "pause": "KEY_PAUSE",
    "stop": "KEY_STOP", "rewind": "KEY_REWIND", "ff": "KEY_FF",
    "next": "KEY_NEXT", "prev": "KEY_PRECH", "mute": "KEY_MUTE",
    "volup": "KEY_VOLUP", "voldown": "KEY_VOLDOWN",
    "chup": "KEY_CHUP", "chdown": "KEY_CHDOWN",
    "source": "KEY_SOURCE", "info": "KEY_INFO", "exit": "KEY_EXIT",
}


def normalize_key(name):
    lowered = name.strip().lower()
    if lowered in KEY_ALIASES:
        return KEY_ALIASES[lowered]
    upper = name.strip().upper()
    return upper if upper.startswith("KEY_") else "KEY_" + upper


_tizen_token = None
_tizen_token_failed_at = 0.0
TOKEN_RETRY_AFTER = 300  # seconds to wait after a failed `op read`


def tizen_token(refresh=False):
    """The pairing token from 1Password, cached for the life of the process.

    Unlike the lounge token this is a real credential: it comes from an
    on-screen prompt and can't be re-derived without another one.

    The cache is not an optimisation, it is the difference between one
    1Password prompt and a flood of them: `op read` can trigger a biometric
    unlock, and callers like the status poller run on a timer.
    """
    global _tizen_token, _tizen_token_failed_at
    if _tizen_token and not refresh:
        return _tizen_token

    # The local cache comes first. 1Password holds the durable copy, but `op`
    # needs an interactive session that a background agent cannot satisfy --
    # when that session lapses every read becomes a sign-in prompt at the user.
    if not refresh:
        cached = load_state().get("tizen_token")
        if cached:
            _tizen_token = cached
            return _tizen_token
    # A failed read must not be retried on the caller's clock. `op` can need an
    # interactive unlock, which a detached process cannot satisfy, so each retry
    # is another prompt at the user. Fail quietly until the backoff expires.
    if time.time() - _tizen_token_failed_at < TOKEN_RETRY_AFTER:
        return None
    try:
        out = subprocess.run(["op", "read", TIZEN_OP_REF],
                             capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        _tizen_token_failed_at = time.time()
        return None
    _tizen_token = out.stdout.strip() or None
    if not _tizen_token:
        _tizen_token_failed_at = time.time()
    else:
        remember_tizen_token(_tizen_token)
    return _tizen_token


def remember_tizen_token(token):
    """Persist a token to the local cache, in memory and on disk.

    The TV mints a fresh token on every connect, and the agent reconnects
    every ~14s, so writing rotations back to 1Password would mean an `op`
    invocation on that same clock. 1Password keeps the seed copy; rotations
    live here.
    """
    global _tizen_token
    if not token:
        return
    _tizen_token = token
    # Compare against what is on disk, not the in-memory copy: callers often
    # set the in-memory value first, which made an early return here skip the
    # write and silently keep a stale token cached.
    state = load_state()
    if state.get("tizen_token") != token:
        state["tizen_token"] = token
        save_state(state)


def tizen_connect(ip, token, name="Jarvis"):
    """Open an authenticated remote-control channel. Returns (ws, token)."""
    encoded = base64.b64encode(name.encode()).decode()
    path = f"/api/v2/channels/samsung.remote.control?name={encoded}"
    if token:
        path += f"&token={token}"
    ws = WS(ip, TIZEN_PORT, path)
    reply = json.loads(ws.recv())
    event = reply.get("event")
    if event != "ms.channel.connect":
        ws.close()
        raise ConnectionError(f"TV refused the connection ({event})")
    return ws, (reply.get("data") or {}).get("token") or token


KEY_GAP = 0.12          # the TV drops keys sent closer together than this
_last_key_at = 0.0


def tizen_send_keys(ws, keys, gap=KEY_GAP):
    """Send keys, never faster than the TV will accept them.

    The spacing is enforced against the last key sent by this process, not
    just within one batch: taps arriving as separate requests (every press in
    the web UI) would otherwise land back to back and be silently dropped.
    """
    global _last_key_at
    for key in keys:
        wait = gap - (time.time() - _last_key_at)
        if wait > 0:
            time.sleep(wait)
        ws.send(json.dumps({"method": "ms.remote.control", "params": {
            "Cmd": "Click", "DataOfCmd": key,
            "Option": "false", "TypeOfRemote": "SendRemoteKey"}}))
        _last_key_at = time.time()


def tizen_hold_key(ws, key, seconds=3.0):
    """Press and hold a key, then release it.

    The remote channel takes Press/Release as well as Click, which is how a
    long press is expressed. On the Frame this is the difference between the
    power button toggling Art Mode and actually powering the set down.
    """
    global _last_key_at
    wait = KEY_GAP - (time.time() - _last_key_at)
    if wait > 0:
        time.sleep(wait)
    for command in ("Press", "Release"):
        ws.send(json.dumps({"method": "ms.remote.control", "params": {
            "Cmd": command, "DataOfCmd": key,
            "Option": "false", "TypeOfRemote": "SendRemoteKey"}}))
        if command == "Press":
            time.sleep(seconds)
    _last_key_at = time.time()


# --------------------------------------------------------------------------
# Frame art mode -- its own channel, and far more reliable than the button
# --------------------------------------------------------------------------

ART_CHANNEL = "com.samsung.art-app"


class ArtHostMissing(RuntimeError):
    """The art channel is up but the TV's art app is not running.

    Reliable signal that Art Mode is currently OFF: the app has to be loaded
    to display art. Callers can fall back to a KEY_POWER press, which toggles
    Art Mode over the remote channel and works regardless.
    """


def art_request(request, want=None, timeout=8, **extra):
    """Send one request to the Frame's art-mode channel, return its reply.

    A short-lived connection of its own: this is a different channel from the
    remote control one the agent holds, and art commands are rare enough that
    paying the ~1.3s handshake beats keeping a second socket alive.
    """
    ip, _ = resolve_tv(load_state())
    token = tizen_token()
    if not token:
        raise RuntimeError(f"no Tizen token at {TIZEN_OP_REF}")

    name = base64.b64encode(b"Jarvis").decode()
    ws = WS(ip, TIZEN_PORT,
            f"/api/v2/channels/{ART_CHANNEL}?name={name}&token={token}",
            timeout=timeout)
    try:
        hello = json.loads(ws.recv())  # ms.channel.connect
        if not isinstance(hello, dict):
            # The TV occasionally emits a frame that is not a JSON object;
            # calling .get() on it raised a bare AttributeError.
            hello = {}
        # The channel accepts us whether or not the TV's art app is loaded.
        # With no host there is nobody to answer, and every request simply
        # times out -- so detect it here and fail fast with something true.
        clients = (hello.get("data") or {}).get("clients", [])
        if not any(c.get("isHost") for c in clients):
            raise ArtHostMissing("the TV's art app is not running")
        body = {"request": request, "id": str(uuid.uuid4())}
        body.update(extra)
        ws.send(json.dumps({"method": "ms.channel.emit", "params": {
            "event": "art_app_request", "to": "host",
            "data": json.dumps(body)}}))

        deadline = time.time() + timeout
        ws.sock.settimeout(2)
        while time.time() < deadline:
            try:
                message = ws.recv()
            except (socket.timeout, TimeoutError):
                continue
            try:
                outer = json.loads(message)
                if not isinstance(outer, dict):
                    continue
                payload = json.loads(outer.get("data", "{}"))
                if not isinstance(payload, dict):
                    continue
            except (json.JSONDecodeError, TypeError, AttributeError):
                continue
            if payload.get("event") == (want or request):
                return payload
        return {}
    finally:
        ws.close()


def art_toggle_via_power(settle=20):
    """Toggle Art Mode with a short KEY_POWER, the way the physical remote does.

    Waits for the change to show up: the art app needs several seconds to load
    and register itself as the channel host, and reading before then reports
    the old state and looks like a failure.
    """
    reply = agent_call({"keys": ["KEY_POWER"]})
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error", "key press failed"))

    deadline = time.time() + settle
    while time.time() < deadline:
        time.sleep(2)
        try:
            if art_status(attempts=1) == "on":
                return "on"
        except Exception:
            pass
    return None


def art_status(attempts=3):
    """Current Art Mode value, or None.

    Retries: the TV sometimes answers nothing on the first ask, especially
    just after a set, and a null reading looks like a failure to the caller.
    """
    for attempt in range(attempts):
        try:
            value = (art_request("get_artmode_status") or {}).get("value")
        except ArtHostMissing:
            return "off"      # no art app loaded means art is not showing
        if value:
            return value
        if attempt + 1 < attempts:
            time.sleep(1.0)
    return None


def cmd_art(args, state):
    if args.action == "status":
        current = art_status()
        print(f"Art Mode is {current or 'unknown'}.")
        return

    target = args.action
    if target == "toggle":
        # Same reasoning as the HTTP route: never decide from a reading that
        # can be stale. KEY_POWER toggles whatever the TV is actually doing.
        art_toggle_via_power(settle=0)
        print("Sent the power toggle. Art Mode status cannot be read back "
              "reliably on this set, so check the screen.")
        return

    try:
        art_request("set_artmode_status", want="art_mode_changed", value=target)
    except ArtHostMissing:
        # Art is off and the app is unloaded, so the only lever is the power
        # press. It toggles, which is exactly right when we know the state.
        if target == "off":
            print("Art Mode is already off.")
            return
        art_toggle_via_power()
    else:
        time.sleep(2)
    now = art_status()
    if now == target:
        print(f"Art Mode {now}.")
    else:
        print(f"Asked for Art Mode {target}, but the TV reports "
              f"{now or 'nothing'}. This set is finnicky -- try again.")


def cmd_off(args, state):
    """Power the TV off.

    Holding KEY_POWER does not work: the press/release pair is delivered
    faithfully (a 3s hold takes 3s), but long-press is a behaviour of the
    physical remote's firmware, not something the TV re-derives from a held
    key over the network. Samsung's dedicated KEY_POWEROFF is the real lever.
    """
    if not args.force:
        sys.exit(
            "Disabled: this TV cannot be powered off over the local APIs.\n\n"
            "Measured on this set, with the TV watched: KEY_POWEROFF is\n"
            "ignored; a held KEY_POWER behaves exactly like a click (long\n"
            "press lives in the physical remote's firmware); and the TV's\n"
            "UPnP services expose no power control. Power keys do reach the\n"
            "TV -- a short KEY_POWER toggles Art Mode -- so this is not a\n"
            "delivery problem.\n\n"
            "Sending stray power keys is also a suspect in twice putting the\n"
            "TV into Multi View, so it no longer fires by accident.\n\n"
            "The real route is SmartThings' `switch` capability (cloud, needs\n"
            "a Samsung personal access token).\n\n"
            "  tv off --force        send it anyway\n"
            "  tv art off            what you probably want on a Frame")

    if args.hold:
        reply = agent_call({"hold": {"key": "KEY_POWER",
                                     "seconds": args.seconds}},
                           timeout=args.seconds + 30)
        how = f"a {args.seconds}s POWER hold"
    else:
        reply = agent_call({"keys": ["KEY_POWEROFF"]})
        how = "KEY_POWEROFF"

    if not reply.get("ok"):
        sys.exit(f"TV rejected the key: {reply.get('error')}")

    time.sleep(5)
    ip, _ = resolve_tv(state)
    try:
        _, body = http(f"http://{ip}:8001/api/v2/", timeout=6)
        still_on = json.loads(body)["device"].get("PowerState") == "on"
    except Exception:
        still_on = False  # unreachable is the shape a real power-off takes

    if not still_on:
        print(f"Power off: {how}. The TV is no longer reporting itself as on.")
        return

    print(f"Sent {how}, but the TV is still on.\n\n"
          "This model does not appear to support remote power-off over the\n"
          "local APIs. Measured on this set: KEY_POWEROFF is ignored, a held\n"
          "KEY_POWER behaves identically to a click (the long press lives in\n"
          "the physical remote's firmware), and the TV's UPnP services expose\n"
          "only rendering and transport, no power.\n\n"
          "The known working route is the SmartThings cloud API's `switch`\n"
          "capability, which needs a Samsung personal access token.")


def cmd_on(args, state):
    """Wake the TV. Disabled for the same reason as `wake`.

    This TV drops its network interface about a minute into standby, so
    nothing over the network -- magic packet or WebSocket key -- can reach it.
    """
    if not args.force:
        sys.exit(
            "Disabled: this TV cannot be woken over the network.\n\n"
            "About a minute into standby it drops its network interface, so\n"
            "there is nothing to receive a KEY_POWERON -- the same reason\n"
            "Wake-on-LAN fails (`tv wake`). Verified 2026-09-05 on Ethernet.\n\n"
            "Use the physical remote, or the SmartThings cloud API.\n\n"
            "  tv on --force         try it anyway")
    try:
        reply = agent_call({"keys": ["KEY_POWERON"]}, timeout=25)
    except (ConnectionError, OSError) as e:
        sys.exit(f"Could not reach the TV ({e}). In standby it may not accept "
                 "connections at all -- try:  tv.py wake")
    if not reply.get("ok"):
        sys.exit(f"TV rejected the key: {reply.get('error')}")
    print("Sent KEY_POWERON. If nothing happens, the TV isn't listening in "
          "standby; try:  tv.py wake")


def tizen_send_text(ws, text):
    """Type into whatever text field the TV currently has focused.

    Fire-and-forget like key presses: the TV acknowledges nothing, so a
    successful send does not prove the text landed.
    """
    global _last_key_at
    wait = KEY_GAP - (time.time() - _last_key_at)
    if wait > 0:
        time.sleep(wait)
    ws.send(json.dumps({"method": "ms.remote.control", "params": {
        "Cmd": base64.b64encode(text.encode()).decode(),
        "DataOfCmd": "base64", "TypeOfRemote": "SendInputString"}}))
    _last_key_at = time.time()


# --------------------------------------------------------------------------
# session agent -- holds the TV connection so repeat commands stay fast
# --------------------------------------------------------------------------
#
# Connecting costs ~450ms (TLS plus the TV's auth), while a key on an open
# connection costs ~5ms. So the first command starts this helper, it keeps the
# socket warm, and it exits on its own once you stop using it. Nothing to
# install and nothing left running.

def agent_alive():
    """Is a working agent already holding the socket?"""
    if not os.path.exists(AGENT_SOCKET):
        return False
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(3)
        probe.connect(AGENT_SOCKET)
        probe.close()
        return True
    except OSError:
        return False  # socket file left behind by an agent that died


def agent_serve():
    """Run the session agent. Exits after AGENT_IDLE seconds of quiet."""
    if agent_alive():
        return  # lost a startup race; the other agent has it
    if os.path.exists(AGENT_SOCKET):
        os.unlink(AGENT_SOCKET)

    # Bind before touching 1Password or the TV. Reading the token can take
    # seconds (biometric unlock) and connecting takes ~450ms more; if the
    # socket only appeared afterwards the caller would time out waiting and
    # spawn a second agent.
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(AGENT_SOCKET)
    os.chmod(AGENT_SOCKET, stat.S_IRUSR | stat.S_IWUSR)
    server.listen(4)
    print(f"agent up (pid {os.getpid()}), idle timeout {AGENT_IDLE}s",
          flush=True)

    ws = None
    verified_at = 0.0
    connected_at = 0.0
    cached_token = None
    link_lock = threading.Lock()

    def connection():
        """The TV link: opened on first use, proven live, rebuilt if not."""
        nonlocal ws, verified_at
        with link_lock:
            return _connection()

    def _connection():
        nonlocal ws, verified_at, connected_at
        if ws is not None and time.time() - verified_at > LINK_PING_AFTER:
            # Idle long enough that the TV may have dropped us without our
            # noticing. Prove it with a ping rather than discovering it by
            # losing the user's key press.
            if ws.ping(timeout=0.6):
                verified_at = time.time()
            else:
                ws.close()
                ws = None
        if ws is None:
            nonlocal cached_token
            agent_state = load_state()
            ip = refresh_tv_address(agent_state) or resolve_tv(agent_state)[0]
            # Read 1Password once per agent, not once per reconnect -- an
            # unlock prompt can cost 12s and the link is rebuilt routinely.
            token = cached_token or tizen_token()
            if not token:
                raise RuntimeError(
                    f"no Tizen token at {TIZEN_OP_REF} (is `op` signed in?)")
            try:
                ws, issued = tizen_connect(ip, token)
            except ConnectionError:
                # The cached token may have been revoked; re-seed from
                # 1Password once before giving up.
                token = tizen_token(refresh=True)
                if not token:
                    raise
                ws, issued = tizen_connect(ip, token)
            cached_token = issued or token
            # The TV accepts the channel before it's ready to act on keys, so
            # the first press or two after connecting get silently dropped.
            # Settle before returning rather than losing the user's input.
            time.sleep(0.6)
            verified_at = connected_at = time.time()
            # Rotations are persisted locally; see remember_tizen_token.
            remember_tizen_token(issued or token)
        return ws

    def warm():
        # Open the TV link now, off the request path. Done lazily it landed on
        # the user's first key press -- a 1Password unlock plus a handshake --
        # which is exactly the press that appeared to do nothing.
        try:
            connection()
            print("TV link ready", flush=True)
        except Exception as e:
            print(f"warm-up failed ({type(e).__name__}: {e}); "
                  "will retry on first key", flush=True)

    threading.Thread(target=warm, daemon=True).start()

    last_request = time.time()
    try:
        while True:
            # Wake regularly to keep the TV link warm; expire on real idleness.
            server.settimeout(min(LINK_CHECK_EVERY, AGENT_IDLE))
            try:
                conn, _ = server.accept()
            except (socket.timeout, TimeoutError):
                if time.time() - last_request > AGENT_IDLE:
                    print("idle timeout, exiting", flush=True)
                    return
                if ws is not None:
                    aged = time.time() - connected_at > LINK_REFRESH
                    if aged or not ws.ping(timeout=0.6):
                        # Replace the link *before* the TV's own ~20s idle
                        # timeout kills it. Waiting for it to die meant roughly
                        # half of all commands after a pause landed on a dead
                        # socket and paid a failed ping plus a reconnect.
                        ws.close()
                        ws = None
                        try:
                            connection()
                        except Exception as e:
                            print(f"refresh failed: {type(e).__name__}: {e}",
                                  flush=True)
                continue
            last_request = time.time()
            with conn:
                try:
                    request = json.loads(conn.recv(65536).decode() or "{}")
                    if request.get("cmd") == "ping":
                        reply = {"ok": True, "pid": os.getpid(),
                                 "connected": ws is not None}
                    elif request.get("cmd") == "stop":
                        conn.sendall(json.dumps({"ok": True}).encode())
                        print("stop requested, exiting", flush=True)
                        return
                    elif "hold" in request:
                        held = request["hold"]
                        tizen_hold_key(connection(), held["key"],
                                       held.get("seconds", 3.0))
                        reply = {"ok": True}
                    elif "text" in request:
                        tizen_send_text(connection(), request["text"])
                        reply = {"ok": True}
                    else:
                        try:
                            tizen_send_keys(connection(), request["keys"])
                        except (ConnectionError, OSError, ssl.SSLError):
                            # TV slept or dropped us; rebuild once.
                            if ws is not None:
                                ws.close()
                            ws = None
                            tizen_send_keys(connection(), request["keys"])
                        reply = {"ok": True}
                except Exception as e:                  # keep the agent alive
                    reply = {"ok": False, "error": f"{type(e).__name__}: {e}"}
                    print(f"error: {reply['error']}", flush=True)
                try:
                    conn.sendall(json.dumps(reply).encode())
                except OSError:
                    pass
    finally:
        if ws is not None:
            ws.close()
        if os.path.exists(AGENT_SOCKET):
            os.unlink(AGENT_SOCKET)


def agent_call(request, autostart=True, timeout=45):
    """Send a request to the agent, starting one if needed.

    Connecting and waiting for the reply are treated differently on purpose.
    A failed *connect* means no agent is there, so we clear the socket and
    start one. A slow *reply* just means the agent is busy -- its first key
    press waits on a 1Password unlock and a TLS handshake -- and tearing its
    socket down for that spawns a duplicate agent and loses the press.
    """
    for attempt in range(2):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(5)
            client.connect(AGENT_SOCKET)
        except (FileNotFoundError, ConnectionRefusedError, OSError):
            client.close()
            if os.path.exists(AGENT_SOCKET):
                try:
                    os.unlink(AGENT_SOCKET)  # left behind by an agent that died
                except OSError:
                    pass
            if not autostart or attempt:
                raise
            agent_spawn()
            continue

        # Connected: this agent is alive. Wait for it.
        try:
            client.settimeout(timeout)
            client.sendall(json.dumps(request).encode())
            return json.loads(client.recv(65536).decode() or "{}")
        finally:
            client.close()
    raise ConnectionError("could not reach the session agent")


def agent_spawn(wait=35.0):
    """Start the agent detached and wait for its socket to appear."""
    with open(AGENT_LOG, "a") as log:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_agent"],
                         stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    deadline = time.time() + wait
    while time.time() < deadline:
        if os.path.exists(AGENT_SOCKET):
            return True
        time.sleep(0.05)
    raise ConnectionError(
        f"the session agent did not start within {wait:.0f}s -- see {AGENT_LOG}")


# --------------------------------------------------------------------------
# YouTube search -- so you never have to type on the TV
# --------------------------------------------------------------------------

YOUTUBE_API_OP_REF = "op://Claude/youtube-api/credential"
_api_key = None


def youtube_api_key(attempts=2):
    """The API key, cached per process. Retries a transient `op` hiccup."""
    global _api_key
    if _api_key:
        return _api_key
    # Local cache first, same reasoning as the Tizen token: `op` needs an
    # interactive unlock that a headless box cannot provide.
    cached = load_state().get("youtube_api_key")
    if cached:
        _api_key = cached
        return _api_key
    for attempt in range(attempts):
        try:
            out = subprocess.run(["op", "read", YOUTUBE_API_OP_REF],
                                 capture_output=True, text=True, timeout=30)
            _api_key = out.stdout.strip()
            if _api_key:
                state = load_state()
                if state.get("youtube_api_key") != _api_key:
                    state["youtube_api_key"] = _api_key
                    save_state(state)
                return _api_key
        except FileNotFoundError:
            return None          # no `op` at all; retrying won't help
        except subprocess.TimeoutExpired:
            pass
        if attempt + 1 < attempts:
            time.sleep(1.0)
    return None


def youtube_search(query, kind="video", limit=8):
    """Search YouTube. kind is 'video', 'channel', or 'playlist'."""
    key = youtube_api_key()
    if not key:
        raise RuntimeError(
            f"No YouTube API key at {YOUTUBE_API_OP_REF} (is `op` signed in?)")
    params = urllib.parse.urlencode({
        "part": "snippet", "q": query, "type": kind,
        "maxResults": max(1, min(25, limit)), "key": key})
    _, body = http(f"https://www.googleapis.com/youtube/v3/search?{params}",
                   timeout=20)
    data = json.loads(body)
    if "error" in data:
        raise RuntimeError(data["error"].get("message", "search failed"))

    results = []
    for item in data.get("items", []):
        snippet = item.get("snippet", {})
        ident = item.get("id", {})
        thumbs = snippet.get("thumbnails", {})
        results.append({
            "kind": ident.get("kind", "").replace("youtube#", ""),
            "videoId": ident.get("videoId"),
            "channelId": ident.get("channelId"),
            "playlistId": ident.get("playlistId"),
            "title": html.unescape(snippet.get("title", "")),
            "channel": html.unescape(snippet.get("channelTitle", "")),
            "thumb": (thumbs.get("medium") or thumbs.get("default") or
                      {}).get("url"),
        })
    return results


def uploads_playlist(channel_id):
    """A channel's uploads playlist -- what you'd want when you pick a channel.

    Always the channel id with its "UC" prefix swapped for "UU"; no extra API
    call needed.
    """
    return "UU" + channel_id[2:] if channel_id.startswith("UC") else None


def play_result(state, result, at=0):
    """Put a search result on the TV. Returns a label for what was started."""
    lounge = get_lounge(state)
    kwargs = {"currentIndex": 0, "currentTime": at}
    if result.get("videoId"):
        kwargs["videoId"] = result["videoId"]
        label = result.get("title") or result["videoId"]
    elif result.get("playlistId"):
        kwargs["listId"] = result["playlistId"]
        label = result.get("title") or result["playlistId"]
    elif result.get("channelId"):
        listing = uploads_playlist(result["channelId"])
        if not listing:
            raise RuntimeError("that channel has no playable uploads list")
        kwargs["listId"] = listing
        label = f"{result.get('title') or 'channel'} (latest uploads)"
    else:
        raise RuntimeError("nothing playable in that result")

    lounge.send("clearPlaylist")
    time.sleep(0.6)
    lounge.send("setPlaylist", **kwargs)
    return label


# --------------------------------------------------------------------------
# glue
# --------------------------------------------------------------------------

def tv_alive(ip, timeout=2.0):
    try:
        http(f"http://{ip}:8001/api/v2/", timeout=timeout)
        return True
    except Exception:
        return False


def refresh_tv_address(state):
    """Re-run discovery when the cached address stops answering.

    The TV's IP and MAC both change when it moves between Wi-Fi and Ethernet
    -- the wired NIC has its own -- and everything here caches the old one.
    Without this the whole tool silently fails until someone reruns discover
    by hand, which is exactly what happened when the user wired the TV up.
    """
    old_ip = state.get("ip")
    if old_ip and tv_alive(old_ip):
        return old_ip
    try:
        found = resolve_tv(state, rediscover=True)
    except SystemExit:
        return old_ip
    if found[0] != old_ip:
        print(f"TV moved: {old_ip} -> {found[0]}", flush=True)
    return found[0]


def resolve_tv(state, rediscover=False):
    """Returns (ip, mac). Discovers and caches on first use."""
    if not rediscover and state.get("ip"):
        return state["ip"], state.get("mac")
    devices = discover()
    if not devices:
        sys.exit("No Samsung DIAL device found on the LAN. Is the TV on the "
                 "same network and awake? Try: tv.py wake --mac <MAC>")
    dev = devices[0]
    state["ip"] = dev["ip"]
    state["mac"] = dev.get("mac") or state.get("mac")
    state["name"] = dev.get("name")
    state["model"] = dev.get("model")
    save_state(state)
    return state["ip"], state.get("mac")


NOT_RUNNING = ("The YouTube app isn't listening on the TV -- it's closed, or "
               "the TV has dropped to Art Mode / standby.\n"
               "Open it with:  tv yt launch")


def get_lounge(state):
    """A connected Lounge session with the TV verified as attached.

    Fast path is the cached token: one request, no LAN round trips. We only
    fall back to DIAL (for a fresh screenId) when that fails, since the
    screenId rotates whenever the TV's YouTube app restarts.
    """
    if not state.get("device_id"):
        # Stable id keeps us from littering the TV's device list each run.
        state["device_id"] = str(uuid.uuid4())
        save_state(state)

    expiry = state.get("lounge_expiry") or 0
    fresh = expiry and (expiry / 1000.0) > time.time() + 3600
    if state.get("lounge_token") and fresh:
        try:
            lounge = Lounge(state["lounge_token"], state["device_id"]).connect()
            if lounge.screen_attached():
                return lounge
        except Exception:
            pass  # stale token or dead session; re-derive below

    ip, _ = resolve_tv(state)
    _, screen_id = dial_youtube_state(ip)
    if not screen_id:
        # DIAL only publishes screenId while the app is up, so its absence is
        # a reliable "not running" -- unlike its <state> field.
        sys.exit(NOT_RUNNING)

    state["screen_id"] = screen_id
    token, exp = mint_lounge_token(screen_id)
    state["lounge_token"], state["lounge_expiry"] = token, exp
    save_state(state)

    lounge = Lounge(token, state["device_id"]).connect()
    if not lounge.screen_attached():
        sys.exit(NOT_RUNNING)
    return lounge


VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def parse_video(s):
    """Accepts a bare id, a youtu.be link, or any youtube.com watch URL."""
    s = s.strip()
    if VIDEO_ID_RE.match(s):
        return s, None
    u = urllib.parse.urlparse(s)
    qs = urllib.parse.parse_qs(u.query)
    list_id = qs.get("list", [None])[0]
    if "youtu.be" in u.netloc:
        vid = u.path.lstrip("/").split("/")[0]
        return (vid or None), list_id
    if "youtube.com" in u.netloc:
        if qs.get("v"):
            return qs["v"][0], list_id
        m = re.search(r"/(?:embed|shorts|live)/([A-Za-z0-9_-]{11})", u.path)
        if m:
            return m.group(1), list_id
        if list_id:
            return None, list_id
    sys.exit(f"Could not parse a video or playlist id from: {s}")


def fmt_time(sec):
    try:
        sec = int(float(sec))
    except (TypeError, ValueError):
        return "?"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

def cmd_discover(args, state):
    devices = discover()
    if not devices:
        print("No Samsung DIAL devices found.")
        return
    for d in devices:
        print(f"{d['ip']}  {d.get('name') or '?'}  ({d.get('model') or '?'})  "
              f"mac={d.get('mac') or '?'}  power={d.get('power') or '?'}")
        app_state, screen = dial_youtube_state(d["ip"])
        print(f"    YouTube app: {app_state or 'unknown'}"
              + (f"  screenId={screen[:16]}..." if screen else ""))
    resolve_tv(state, rediscover=True)
    print(f"\nSaved {state['ip']} as the default TV.")


def cmd_status(args, state):
    ip, _ = resolve_tv(state)
    app_state, _ = dial_youtube_state(ip)
    print(f"TV:      {state.get('name') or ip} ({state.get('model') or '?'}) "
          f"at {ip}")
    print(f"YouTube: {app_state or 'unknown'}")
    if app_state != "running":
        return

    lounge = get_lounge(state)
    video, position, duration, player = read_playback(lounge)
    vol = lounge.latest("onVolumeChanged") or {}

    if video:
        print(f"Video:   https://youtu.be/{video}")
        print(f"Time:    {fmt_time(position)} / {fmt_time(duration)}")
        print(f"State:   {player or '?'}")
    else:
        print("Video:   nothing playing")
    if vol.get("volume") is not None:
        muted = " (muted)" if str(vol.get("muted")).lower() == "true" else ""
        print(f"Volume:  {vol.get('volume')}{muted}")


def cmd_play(args, state):
    lounge = get_lounge(state)
    if args.target:
        vid, list_id = parse_video(args.target)
        # currentIndex must be 0, not -1. With -1 the TV leaves the queue
        # position undefined: playback starts unreliably and `next` has no
        # anchor to advance from, so anything queued afterwards is unreachable.
        kwargs = {"currentIndex": 0, "currentTime": args.at or 0}
        if vid:
            kwargs["videoId"] = vid
        if list_id:
            kwargs["listId"] = list_id
        # setPlaylist does NOT replace the TV's existing queue -- it leaves
        # whatever was already lined up sitting behind the new video, so
        # `next` would jump to a leftover. Clear first so `play X` means
        # "play exactly X".
        lounge.send("clearPlaylist")
        time.sleep(0.6)
        lounge.send("setPlaylist", **kwargs)
        print(f"Playing {vid or list_id} on {state.get('name') or state['ip']}")
    else:
        lounge.send("play")
        print("Resumed.")


def cmd_queue(args, state):
    lounge = get_lounge(state)
    vid, _ = parse_video(args.target)
    if not vid:
        sys.exit("queue needs a video, not a playlist")
    # insertVideo puts it immediately after the current video, which is what
    # "queue this" means in practice. addVideo appends to the very end, behind
    # whatever the TV is still holding from earlier -- so `next` would skip to
    # some leftover instead of the thing just queued.
    lounge.send("insertVideo", videoId=vid)

    # This TV accepts queue insertions only intermittently and never reports a
    # failure, so confirm against hasNext rather than claiming success.
    lounge.send("getNowPlaying")
    lounge.poll(want=("onHasPreviousNextChanged",))
    accepted = (lounge.latest("onHasPreviousNextChanged") or {}).get("hasNext")

    if str(accepted).lower() == "true":
        print(f"Playing next: https://youtu.be/{vid}")
    else:
        print(f"The TV did not accept https://youtu.be/{vid} into its queue.\n"
              "Its YouTube app takes queue insertions only sometimes. Retry, "
              "or play it directly with:  tv yt play <url>")


def cmd_playpause(args, state):
    """Toggle playback with two OK presses instead of a Lounge command.

    In the YouTube TV app the first OK raises the player controls and the
    second hits play/pause. That is ~125ms over the LAN against ~250ms for a
    Lounge `pause` routed through Google's servers, and it feels immediate.

    The trade-off is that this *toggles*: it resumes an already-paused video,
    where the Lounge command is idempotent. It also only does the right thing
    while the player has focus -- in a menu, two OKs select whatever is
    highlighted. `yt play` / `yt resume` remain unambiguous.
    """
    reply = agent_call({"keys": ["KEY_ENTER", "KEY_ENTER"]})
    if not reply.get("ok"):
        sys.exit(f"TV rejected the keys: {reply.get('error')}")
    print("Toggled play/pause.")


def cmd_simple(args, state):
    mapping = {"pause": "pause", "resume": "play", "next": "next",
               "prev": "previous", "stop": "stopVideo"}
    action = getattr(args, "subcommand", None) or args.command
    lounge = get_lounge(state)
    lounge.send(mapping[action])
    print(f"Sent {mapping[action]}.")


def cmd_seek(args, state):
    lounge = get_lounge(state)
    lounge.send("seekTo", newTime=args.seconds)
    print(f"Seeked to {fmt_time(args.seconds)}.")


def cmd_volume(args, state):
    lounge = get_lounge(state)
    lounge.send("setVolume", volume=max(0, min(100, args.level)))
    print(f"Volume set to {args.level}.")


def cmd_mute(args, state):
    lounge = get_lounge(state)
    lounge.send("getVolume")
    lounge.poll(timeout=8, want=("onVolumeChanged",))
    current = (lounge.latest("onVolumeChanged") or {}).get("volume")
    try:
        current = int(current)
    except (TypeError, ValueError):
        current = None
    # Remember the level so `unmute` has something to go back to.
    if current:
        state["volume_before_mute"] = current
        save_state(state)
    lounge.send("setVolume", volume=0)
    print(f"Muted (was {current if current is not None else '?'}).")


def cmd_unmute(args, state):
    level = state.get("volume_before_mute") or 30
    lounge = get_lounge(state)
    lounge.send("setVolume", volume=level)
    print(f"Volume restored to {level}.")


def cmd_launch(args, state):
    ip, _ = resolve_tv(state)
    app_state, _ = dial_youtube_state(ip)
    if app_state == "running":
        print("YouTube is already running.")
        return
    status = dial_launch(ip)
    print(f"Launch requested (HTTP {status}). "
          "Give the app a few seconds, then: tv.py status")


def cmd_kill(args, state):
    ip, _ = resolve_tv(state)
    status = dial_stop(ip)
    state["lounge_token"] = None
    state["screen_id"] = None
    save_state(state)
    print(f"Stop requested (HTTP {status}).")


def cmd_key(args, state):
    keys = [normalize_key(k) for k in args.keys]
    if args.repeat > 1:
        keys = keys * args.repeat
    started = not os.path.exists(AGENT_SOCKET)
    reply = agent_call({"keys": keys})
    if not reply.get("ok"):
        sys.exit(f"TV rejected the keys: {reply.get('error')}")
    note = "  (session started; the next ones are ~5ms)" if started else ""
    print(f"Sent {' '.join(keys)}{note}")


def cmd_search(args, state):
    kind = "channel" if args.channel else ("playlist" if args.playlist
                                           else "video")
    results = youtube_search(args.query, kind=kind, limit=args.limit)
    if not results:
        print("Nothing found.")
        return

    if args.play:
        index = args.play - 1
        if not 0 <= index < len(results):
            sys.exit(f"--play must be between 1 and {len(results)}")
        print(f"Playing: {play_result(state, results[index])}")
        return

    def cells(text):
        # CJK and fullwidth glyphs occupy two terminal columns; counting
        # characters instead of columns is what skews the layout.
        return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1
                   for c in text)

    def clip(text, width):
        text = " ".join(text.split())  # titles arrive with stray newlines
        if cells(text) <= width:
            return text + " " * (width - cells(text))
        out = ""
        for char in text:
            if cells(out) + cells(char) > width - 1:
                break
            out += char
        return out + "…" + " " * (width - cells(out) - 1)

    kinds = {r["kind"] for r in results}
    label = kinds.pop() if len(kinds) == 1 else "result"
    print(f"{len(results)} {label}{'s' if len(results) != 1 else ''} "
          f"for {args.query!r}:\n")

    for i, r in enumerate(results, 1):
        second = "" if r["kind"] == "channel" else r["channel"]
        print(f"  {i:2}  {clip(r['title'], 52)}  {second}".rstrip())

    print(f'\nPlay one:   tv yt search "{args.query}" --play <n>')
    ident = results[0].get("videoId")
    if ident:
        print(f"Or direct:  tv yt play {ident}      (ids: "
              + ", ".join(str(r.get('videoId')) for r in results[:3]) + ", …)")


def cmd_type(args, state):
    """Type into a focused TV text field.

    Only reaches fields driven by Tizen's *system* IME. Apps that draw their
    own on-screen keyboard -- YouTube among them -- never see it.
    """
    text = " ".join(args.text)
    reply = agent_call({"text": text})
    if not reply.get("ok"):
        sys.exit(f"TV rejected the text: {reply.get('error')}")

    print(f"Sent {text!r} to the TV's system IME.")

    ip, _ = resolve_tv(state)
    app_state, _ = dial_youtube_state(ip)
    if app_state == "running":
        print("\nNote: YouTube is open, and it draws its own keyboard rather\n"
              "than using the system IME -- this will not appear there.\n"
              f'For YouTube use:  tv.py yt search "{text}"')


def cmd_power(args, state):
    reply = agent_call({"keys": ["KEY_POWER"]})
    if not reply.get("ok"):
        sys.exit(f"TV rejected the key: {reply.get('error')}")
    print("Sent KEY_POWER (it toggles, so this turns the TV off if it was on).")


def cmd_agent(args, state):
    if args.action == "stop":
        try:
            agent_call({"cmd": "stop"}, autostart=False)
        except (ConnectionError, OSError):
            pass
        if os.path.exists(AGENT_SOCKET):
            os.unlink(AGENT_SOCKET)
        print("Session agent stopped.")
        return
    try:
        reply = agent_call({"cmd": "ping"}, autostart=False)
        print(f"Session agent running (pid {reply.get('pid')}), "
              f"idle timeout {AGENT_IDLE}s.")
    except (ConnectionError, OSError):
        print("No session agent running. "
              "The next key command starts one automatically.")


PLAYER_STATES = {"-1": "unstarted", "0": "ended", "1": "playing",
                 "2": "paused", "3": "buffering", "5": "cued"}


def read_playback(lounge):
    """Ask what's playing and return (video, position, duration, state).

    nowPlaying and onStateChange arrive in either order and each holds half
    the answer -- videoId from one, the live playhead and play/pause from the
    other -- so wait for the first and then briefly for its partner.
    """
    lounge.send("getNowPlaying")
    lounge.send("getVolume")
    lounge.poll(want=("nowPlaying",))
    if not lounge.latest("onStateChange"):
        lounge.poll(timeout=2, grace=2)

    now = lounge.latest("nowPlaying") or {}
    change = lounge.latest("onStateChange") or {}

    def num(key):
        try:
            return float(change.get(key, now.get(key)) or 0)
        except (TypeError, ValueError):
            return 0.0

    raw_state = change.get("state", now.get("state"))
    return (now.get("videoId"), num("currentTime"), num("duration"),
            PLAYER_STATES.get(str(raw_state)))


def status_payload(state):
    """The status JSON the web UI polls for."""
    ip = refresh_tv_address(state) or resolve_tv(state)[0]
    _, screen_id = dial_youtube_state(ip)
    out = {"tv": state.get("name") or ip, "running": bool(screen_id),
           "title": None, "state": None, "position": 0, "duration": 0,
           "art": None}
    if not screen_id:
        return out
    try:
        lounge = get_lounge(state)
    except SystemExit:
        out["running"] = False
        return out
    video, position, duration, player = read_playback(lounge)
    if not video:
        # The TV intermittently answers with nothing while it is genuinely
        # mid-playback; one retry turns most of those blips into real data.
        video, position, duration, player = read_playback(get_lounge(state))
    if video:
        out.update(title=f"youtu.be/{video}", state=player,
                   position=position, duration=duration)
    return out


def lounge_action(state, cmd):
    """Map a UI button to a lounge command."""
    # Commands that need to read first get two sessions on purpose: this TV
    # stops acting on a session that has already polled for events, so the
    # send goes out on a fresh one.
    if cmd == "toggle":
        _, _, _, player = read_playback(get_lounge(state))
        get_lounge(state).send("pause" if player == "playing" else "play")
        return
    if cmd in ("back10", "fwd30"):
        _, at, _, _ = read_playback(get_lounge(state))
        target = max(0, at + (30 if cmd == "fwd30" else -10))
        get_lounge(state).send("seekTo", newTime=target)
        return
    get_lounge(state).send({"next": "next", "prev": "previous",
                            "play": "play", "pause": "pause"}.get(cmd, cmd))


class StatusCache:
    """Keeps the latest status in memory, refreshed off the request path.

    Building a status costs 2-7s (a lounge bind plus waiting on the TV's
    events). Browsers pipeline over one keep-alive connection, so serving that
    inline meant a key press could sit behind an in-flight status poll -- the
    UI felt laggy and presses looked dropped. Requests now read a snapshot.
    """

    def __init__(self, state, interval=3.0):
        self.state = state
        self.interval = interval
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.art = None
        self.art_checked = 0.0
        self.snapshot = {"tv": state.get("name"), "running": False,
                         "title": None, "state": None, "position": 0,
                         "duration": 0, "stale": True}

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def get(self):
        with self.lock:
            snap = dict(self.snapshot)
        taken = snap.pop("_taken", None)
        if snap.get("state") == "playing" and taken and snap.get("duration"):
            # Advance the playhead between refreshes so the bar runs smoothly
            # instead of ticking once every few seconds.
            snap["position"] = min(snap["duration"],
                                   snap["position"] + time.time() - taken)
        return snap

    def poke(self):
        """Refresh now -- called after anything that changes playback."""
        self.wake.set()

    def _loop(self):
        while True:
            try:
                snap = status_payload(self.state)
                snap["_taken"] = time.time()
                snap["stale"] = False
                # Art mode is deliberately NOT polled. Each read opens a
                # WebSocket and needs the 1Password-backed Tizen token, so on
                # any timer it becomes a stream of unlock prompts. It is
                # refreshed only when something actually asks -- see /api/art.
                snap["art"] = self.art
                # The TV often answers without onStateChange, leaving state
                # unknown. Sampling repeatedly, we can just watch the playhead:
                # if it moved since the last reading, it's playing.
                with self.lock:
                    prev = self.snapshot
                if snap["state"] is None and prev.get("title") == snap["title"]:
                    moved = snap["position"] - (prev.get("position") or 0)
                    snap["state"] = ("playing" if moved > 0.4
                                     else prev.get("state"))
            except Exception as e:
                snap = {"tv": self.state.get("name"), "running": False,
                        "title": None, "state": None, "position": 0,
                        "duration": 0, "stale": True, "error": str(e)}
            with self.lock:
                self.snapshot = snap
            self.wake.wait(self.interval)
            self.wake.clear()


def make_handler(state, cache):
    import http.server

    here = os.path.dirname(os.path.abspath(__file__))
    server_key = state.get("server_key")

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass  # the default logger spams a line per poll

        def _authorized(self):
            """Shared secret, from ?key= or the X-TV-Key header.

            The Pi serves this permanently on the LAN while holding a paired
            TV token, so without a check it re-exports an authenticated
            capability -- key presses the TV would otherwise demand an
            on-screen prompt for -- to anything on the Wi-Fi. Plain HTTP means
            this is a lock, not a security boundary.
            """
            if not server_key:
                return True
            query = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            given = (query.get("key") or [None])[0] \
                or self.headers.get("X-TV-Key") or ""
            return secrets.compare_digest(given, server_key)

        def _send(self, code, body, ctype="application/json"):
            payload = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if not self._authorized():
                return self._send(401, b"unauthorized: add ?key=", "text/plain")
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                try:
                    with open(os.path.join(here, "remote.html"), "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                except FileNotFoundError:
                    return self._send(500, b"remote.html is missing", "text/plain")
            if path == "/api/status":
                return self._send(200, json.dumps(cache.get()))
            if path == "/api/art":
                # GET as well as POST: iOS Shortcuts and any bookmark can hit
                # a plain URL, where building a POST body by hand cannot.
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                action = (q.get("action") or ["toggle"])[0]
                try:
                    if action == "status":
                        return self._send(200, json.dumps({"ok": True,
                                                           "value": art_status()}))
                    # Toggle NEVER reads the current state first.
                    # get_artmode_status on this TV goes stale and can sit on
                    # "on" indefinitely while the screen is in TV mode. Deciding
                    # the target from that reading meant the toggle always sent
                    # "off", so it could turn Art Mode off but never on -- which
                    # is exactly how it looked broken. KEY_POWER is the TV's own
                    # toggle and needs no idea of the current state.
                    def apply(target):
                        try:
                            if target == "toggle":
                                art_toggle_via_power(settle=0)
                            else:
                                art_request("set_artmode_status",
                                            want="art_mode_changed",
                                            value=target)
                        except ArtHostMissing:
                            art_toggle_via_power(settle=0)
                        except Exception as exc:
                            print(f"art {target} failed: "
                                  f"{type(exc).__name__}: {exc}", flush=True)
                        # Deliberately not caching a value here: we cannot read
                        # back a trustworthy one.
                        cache.poke()

                    threading.Thread(target=apply, args=(action,),
                                     daemon=True).start()
                    return self._send(200, json.dumps(
                        {"ok": True, "action": action, "pending": True}))
                except Exception as e:
                    return self._send(200, json.dumps({"ok": False,
                                                       "error": str(e)}))
            if path == "/api/search":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                query = (q.get("q") or [""])[0].strip()
                kind = (q.get("kind") or ["video"])[0]
                if not query:
                    return self._send(200, json.dumps({"ok": True, "results": []}))
                try:
                    results = youtube_search(query, kind=kind, limit=12)
                    return self._send(200, json.dumps({"ok": True,
                                                       "results": results}))
                except Exception as e:
                    return self._send(200, json.dumps({"ok": False,
                                                       "error": str(e)}))
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):
            if not self._authorized():
                return self._send(401, json.dumps(
                    {"ok": False, "error": "unauthorized"}))
            path = urllib.parse.urlparse(self.path).path
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or "{}")
            except (ValueError, json.JSONDecodeError):
                return self._send(400, json.dumps({"ok": False,
                                                   "error": "bad request"}))
            try:
                if path == "/api/key":
                    keys = [normalize_key(k) for k in body.get("keys", [])]
                    reply = agent_call({"keys": keys})
                    return self._send(200, json.dumps(reply))
                if path == "/api/lounge":
                    lounge_action(state, body.get("cmd", ""))
                    cache.poke()
                    return self._send(200, json.dumps({"ok": True}))
                if path == "/api/playResult":
                    label = play_result(state, body.get("result", {}))
                    cache.poke()
                    return self._send(200, json.dumps({"ok": True,
                                                       "label": label}))
                if path == "/api/art":
                    action = body.get("action", "toggle")
                    if action == "toggle":
                        current = art_status()
                        action = "off" if current == "on" else "on"
                    art_request("set_artmode_status", want="art_mode_changed",
                                value=action)
                    time.sleep(1.5)
                    value = art_status()
                    cache.art = value
                    cache.art_checked = time.time()
                    cache.poke()
                    return self._send(200, json.dumps({"ok": True,
                                                       "value": value}))
                if path == "/api/type":
                    return self._send(200, json.dumps(
                        agent_call({"text": body.get("text", "")})))
                if path == "/api/play":
                    vid, list_id = parse_video(body.get("url", ""))
                    lounge = get_lounge(state)
                    kwargs = {"currentIndex": 0, "currentTime": 0}
                    if vid:
                        kwargs["videoId"] = vid
                    if list_id:
                        kwargs["listId"] = list_id
                    lounge.send("clearPlaylist")
                    time.sleep(0.6)
                    lounge.send("setPlaylist", **kwargs)
                    cache.poke()
                    return self._send(200, json.dumps({"ok": True}))
            except SystemExit as e:
                return self._send(200, json.dumps({"ok": False, "error": str(e)}))
            except Exception as e:
                return self._send(200, json.dumps(
                    {"ok": False, "error": f"{type(e).__name__}: {e}"}))
            return self._send(404, json.dumps({"ok": False, "error": "no route"}))

    return Handler


def cmd_serve(args, state):
    import http.server

    host = "0.0.0.0" if args.lan else "127.0.0.1"
    cache = StatusCache(state)
    cache.start()

    # A deploy replaces tv.py and restarts the service, but the agent is a
    # separate long-lived process that survives both -- so it keeps running the
    # old code, and its cached TV address. That is how a stale agent spent two
    # days sending key presses to an IP the TV had left.
    try:
        agent_call({"cmd": "stop"}, autostart=False)
        print("stopped the previous session agent", flush=True)
        time.sleep(1)
    except (ConnectionError, OSError):
        pass

    def keep_agent_warm():
        """Start the key agent now and stop it idling out while we serve.

        Otherwise the first button press after a quiet spell pays the cold
        start -- 1Password unlock plus a TLS handshake, up to ~20s -- and in a
        UI that reads as a dead button rather than a slow one.
        """
        while True:
            try:
                agent_call({"cmd": "ping"})
            except Exception:
                pass
            time.sleep(max(30, AGENT_IDLE // 3))

    threading.Thread(target=keep_agent_warm, daemon=True).start()
    server = http.server.ThreadingHTTPServer((host, args.port),
                                             make_handler(state, cache))
    server.daemon_threads = True

    key = state.get("server_key")
    suffix = f"/?key={key}" if key else "/"
    print(f"Remote UI:  http://localhost:{args.port}{suffix}")
    if args.lan:
        # Best-effort: the address the phone should actually use.
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 1))  # TEST-NET, never sends a packet
            print(f"On your LAN: http://{probe.getsockname()[0]}:"
                  f"{args.port}{suffix}   <- open this on your phone")
        except OSError:
            pass
        finally:
            probe.close()
        if key:
            print(f"\nShared secret required. Art Mode URL for a Shortcut:\n"
                  f"  http://<host>:{args.port}/api/art?action=toggle&key={key}")
        else:
            print("\nNo shared secret set: anyone on your Wi-Fi can reach "
                  "this while it runs.")
    print("\nCtrl-C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()


def cmd_wake(args, state):
    """Wake-on-LAN. Disabled: this TV does not implement it.

    Tested 2026-09-05 with the TV wired, its correct Ethernet MAC, and
    "Power On with Mobile" enabled. See the refusal text for the detail.
    """
    if not args.force:
        sys.exit(
            "Disabled: this TV does not wake from a magic packet.\n\n"
            "Tested with the TV on Ethernet (not Wi-Fi, so WoWLAN is not the\n"
            "excuse), its correct wired MAC, and 'Power On with Mobile' on.\n"
            "Sent from two hosts to six targets -- 255.255.255.255,\n"
            "the subnet broadcast and unicast, on ports 7 and 9. No response in 60s.\n\n"
            "Why: in standby this TV stays reachable for about a minute and\n"
            "then drops its network interface entirely. Once the NIC is down\n"
            "nothing is listening, so no packet can reach it. 'Power On with\n"
            "Mobile' appears to mean SmartThings' own protocol, not WoL.\n\n"
            "Consistent with the rest of this set: KEY_POWEROFF ignored, a\n"
            "held KEY_POWER acting as a click, no UPnP power service. It does\n"
            "no remote power in either direction over local protocols.\n\n"
            "The route that would work is the SmartThings cloud API.\n\n"
            "  tv wake --force       send the packets anyway")

    mac = args.mac or state.get("mac")
    if not mac:
        sys.exit("No MAC known. Run `tv discover` while the TV is on, "
                 "or pass --mac.")
    # Unicast to the last known IP too: some devices keep an ARP entry alive
    # in standby, and it costs nothing to try.
    sent = wake(mac, extra_targets=[state.get("ip")])
    print(f"Magic packet for {mac} sent to:")
    for target in sent:
        print(f"  {target}")


# Top-level shortcuts for the keys worth typing often, so `tv.py back` works
# instead of `tv.py key back`.
KEY_SHORTCUTS = ["up", "down", "left", "right", "ok", "back",
                 "volup", "voldown"]


def cmd_key_shortcut(args, state):
    args.keys = [args.command]
    args.repeat = getattr(args, "repeat", 1)
    cmd_key(args, state)


def add_youtube_commands(sub, suppress=False):
    """Register the YouTube/Lounge commands on a subparser group.

    Called twice: once for the canonical `yt` group and once at top level,
    where the same names stay as hidden aliases so older muscle memory and
    anything scripted against `tv.py pause` keeps working.
    """
    def opts(text):
        # argparse prints "==SUPPRESS==" for a suppressed subparser help
        # string, so hide an alias by giving it no help at all.
        return {} if suppress else {"help": text}

    sp = sub.add_parser("play", **opts("play a video/playlist, or resume"))
    sp.add_argument("target", nargs="?", help="video id, youtu.be or watch URL")
    sp.add_argument("--at", type=int, default=0, help="start at N seconds")

    sq = sub.add_parser("queue", **opts("queue a video to play next"))
    sq.add_argument("target")

    for name, text in [("pause", "pause playback (exact, via YouTube)"),
                       ("resume", "resume playback"),
                       ("next", "next video in queue"),
                       ("prev", "previous video"),
                       ("stop", "stop the current video")]:
        sub.add_parser(name, **opts(text))

    ss = sub.add_parser("seek", **opts("jump to a position in seconds"))
    ss.add_argument("seconds", type=int)

    sv = sub.add_parser("volume", **opts("set app volume 0-100"))
    sv.add_argument("level", type=int)

    sub.add_parser("mute", **opts("app volume to 0, remembering it"))
    sub.add_parser("unmute", **opts("restore the pre-mute app volume"))
    sub.add_parser("launch", **opts("open the YouTube app on the TV"))
    sub.add_parser("kill", **opts("close the YouTube app on the TV"))

    ss2 = sub.add_parser("search", **opts("search YouTube from here"))
    ss2.add_argument("query")
    ss2.add_argument("--play", type=int, metavar="N",
                     help="play result N straight away")
    ss2.add_argument("--channel", action="store_true",
                     help="search channels (plays their latest uploads)")
    ss2.add_argument("--playlist", action="store_true", help="search playlists")
    ss2.add_argument("--limit", type=int, default=8)


def main():
    p = argparse.ArgumentParser(
        prog="tv.py", description="Control a Samsung TV and its YouTube app.")
    sub = p.add_subparsers(dest="command", required=True,
                           metavar="<command>")

    # ---- the TV itself -------------------------------------------------
    sub.add_parser("status", help="what is on, where, and how loud")
    sub.add_parser("playpause",
                   help="toggle play/pause fast (OK OK, needs player focus)")

    for name in KEY_SHORTCUTS:
        sub.add_parser(name, help=f"press {normalize_key(name)}")

    sk = sub.add_parser("key", help="press any TV key (mute, home, info, ...)")
    sk.add_argument("keys", nargs="+",
                    help="short names or full KEY_ codes, in order")
    sk.add_argument("--repeat", type=int, default=1,
                    help="repeat the whole sequence N times")

    sub.add_parser("power", help="short power press (Frame: toggles Art Mode)")

    so = sub.add_parser("off",
                        help="disabled -- this TV can't be powered off remotely")
    so.add_argument("--force", action="store_true",
                    help="send the key anyway, knowing it does nothing")
    so.add_argument("--hold", action="store_true",
                    help="with --force, hold KEY_POWER instead")
    so.add_argument("--seconds", type=float, default=3.0,
                    help="hold duration when using --hold (default 3)")

    son = sub.add_parser("on",
                         help="disabled -- this TV can't be woken remotely")
    son.add_argument("--force", action="store_true",
                     help="send KEY_POWERON anyway")

    sar = sub.add_parser("art", help="Frame Art Mode on/off/toggle/status")
    sar.add_argument("action", nargs="?", default="status",
                     choices=["status", "on", "off", "toggle"])

    st = sub.add_parser("type", help="type text into a focused TV text field")
    st.add_argument("text", nargs="+")

    # ---- YouTube -------------------------------------------------------
    yt = sub.add_parser("yt", help="YouTube: play, search, seek, queue, ...")
    add_youtube_commands(yt.add_subparsers(dest="subcommand", required=True))

    # ---- setup and plumbing --------------------------------------------
    sub.add_parser("discover", help="find the TV on the LAN and cache it")

    sw = sub.add_parser("wake",
                        help="disabled -- this TV does not wake from WoL")
    sw.add_argument("--force", action="store_true",
                    help="send the packets anyway, knowing they do nothing")
    sw.add_argument("--mac")

    sv2 = sub.add_parser("serve", help="run the web remote UI on this machine")
    sv2.add_argument("--port", type=int, default=8765)
    sv2.add_argument("--lan", action="store_true",
                     help="also listen on the LAN so a phone can use it")

    sa = sub.add_parser("agent", help="inspect or stop the session agent")
    sa.add_argument("action", nargs="?", default="status",
                    choices=["status", "stop"])

    # Hidden: the old top-level YouTube names, still working.
    add_youtube_commands(sub, suppress=True)
    # Hidden: how the agent re-executes itself in the background.
    sub.add_parser("_agent")

    args = p.parse_args()
    if args.command == "_agent":
        agent_serve()
        return
    state = load_state()

    # `tv.py yt seek 90` dispatches on the subcommand, `tv.py seek 90` on the
    # command; both land on the same handler.
    action = getattr(args, "subcommand", None) or args.command

    handlers = {
        "discover": cmd_discover, "status": cmd_status, "play": cmd_play,
        "queue": cmd_queue, "seek": cmd_seek, "volume": cmd_volume,
        "mute": cmd_mute, "unmute": cmd_unmute,
        "key": cmd_key, "power": cmd_power, "agent": cmd_agent,
        "art": cmd_art, "off": cmd_off, "on": cmd_on,
        "playpause": cmd_playpause,
        "search": cmd_search, "type": cmd_type,
        "serve": cmd_serve,
        "launch": cmd_launch, "kill": cmd_kill,
        "wake": cmd_wake,
    }
    handlers.update({name: cmd_key_shortcut for name in KEY_SHORTCUTS})
    handler = handlers.get(action, cmd_simple)
    try:
        handler(args, state)
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code} from {e.url}: {e.read()[:200].decode(errors='replace')}")
    except (urllib.error.URLError, socket.timeout, TimeoutError) as e:
        sys.exit(f"Network error reaching the TV or YouTube: {e}")
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
