#!/usr/bin/env python3
"""Change channels on a channel box with an IR remote (or any keyboard-like
device, e.g. a FLIRC USB receiver). Started by tvremote.service.

Buttons: digits (tune after a moment, or at OK), CH+ / CH-, LAST (the
previous channel), INFO (show the channel number). The number shows top-right
in green for a few seconds, like an 80s TV. The player itself is mpv, run by
tvchannel.sh; this tells it what to play through its control socket.

The channels: CHANNELS="2 3 12" in tvchannel.conf, else the server's list of
channels on the air (its tuner, port 5004), else just CHANNEL.

A 7-segment display (TM1637, HT16K33 or MAX7219: DISPLAY= in tvchannel.conf,
see tvdisplay.py) shows the channel number, like a cable box, and Err while
the server can't be reached (tvchannel.lua says so in /run/tvchannel/status).

Any remote works: run  sudo tvremote.py --learn  once and press each button
when asked. Remotes the kernel already knows (e.g. Windows Media Center ones)
and keyboards work without learning: digits, PageUp/PageDown or arrows, Enter,
Backspace, I.
"""
import json
import os
import re
import selectors
import socket
import subprocess
import sys
import time
import urllib.request

CONF_PATHS = ("/boot/firmware/tvchannel.conf", "/boot/tvchannel.conf")
KEYS_PATHS = ("/boot/firmware/tvremote.keys", "/boot/tvremote.keys")
STATE = "/var/lib/tvremote/channel"          # last channel, read by tvchannel.sh at start
MPV_SOCKET = "/run/tvchannel/mpv.sock"
STATUS = "/run/tvchannel/status"             # "err": the server can't be reached; "test": colour bars (tvchannel.lua)
DIGIT_WAIT = 2.0       # seconds after the last digit before tuning
MAX_DIGITS = 3
OSD_SECS = 3.0
SAVE_AFTER = 10.0      # seconds on a channel before it's remembered (no writes while flipping)
REPEAT_GAP = 0.25      # an IR code again within this is the button still held, not a new press
HOLD_REPEAT = 0.5      # CH+/CH- held this long starts repeating

ACTIONS = ("1", "2", "3", "4", "5", "6", "7", "8", "9", "0", "chup", "chdown", "ok", "last", "info", "power",
           "diag", "bars")
LEARN_NAMES = {"chup": "CH+ (channel up)", "chdown": "CH- (channel down)", "ok": "OK / Enter",
               "last": "LAST / Recall (previous channel)", "info": "INFO / Display",
               "power": "POWER (standby: picture and display off)",
               "diag": "DIAG / Setup (the box's IP address etc. on the display)",
               "bars": "BARS (colour bars test pattern; press again for the channel)"}

# keys the kernel or a keyboard already reports
KEYMAP = {**{f"KEY_{d}": d for d in "0123456789"}, **{f"KEY_NUMERIC_{d}": d for d in "0123456789"},
          **{f"KEY_KP{d}": d for d in "0123456789"},
          "KEY_CHANNELUP": "chup", "KEY_PAGEUP": "chup", "KEY_UP": "chup",
          "KEY_CHANNELDOWN": "chdown", "KEY_PAGEDOWN": "chdown", "KEY_DOWN": "chdown",
          "KEY_ENTER": "ok", "KEY_KPENTER": "ok", "KEY_OK": "ok", "KEY_SELECT": "ok",
          "KEY_LAST": "last", "KEY_PREVIOUS": "last", "KEY_BACK": "last", "KEY_BACKSPACE": "last",
          "KEY_INFO": "info", "KEY_I": "info", "KEY_EPG": "info",
          "KEY_POWER": "power", "KEY_SLEEP": "power", "KEY_STANDBY": "power",
          "KEY_SETUP": "diag", "KEY_HELP": "diag"}       # KEY_SETUP: setup.sh --diag-button


def readconf():
    """tvchannel.conf as a dict (KEY=VALUE lines, as the shell reads them)."""
    conf = {}
    for path in CONF_PATHS:
        if os.path.isfile(path):
            for line in open(path, encoding="utf-8", errors="replace"):
                m = re.match(r"\s*([A-Z_][A-Z0-9_]*)=(.*)$", line.strip().replace("\r", ""))
                if m:
                    conf[m.group(1)] = m.group(2).strip().strip("\"'")
            break
    return conf


def mapped(conf):
    """Channels with an address of their own in tvchannel.conf (CH_50=URL)."""
    return sorted(int(k[3:]) for k, v in conf.items() if re.fullmatch(r"CH_\d+", k) and v)


def withlogin(conf, url):
    """An http(s) address with STREAM_USER/STREAM_PASS in it (for a reverse
    proxy that asks for a login), as mpv takes them."""
    user = conf.get("STREAM_USER", "")
    if not user or not url.startswith(("http://", "https://")) or "@" in url.split("/")[2]:
        return url
    from urllib.parse import quote
    scheme, rest = url.split("://", 1)
    return f"{scheme}://{quote(user, safe='')}:{quote(conf.get('STREAM_PASS', ''), safe='')}@{rest}"


def lineupurl(conf):
    """Where the channel list is: LINEUP_URL, else the server's tuner (port 5004)."""
    if conf.get("LINEUP_URL"):
        return conf["LINEUP_URL"]
    return f"http://{conf['SERVER']}:5004/lineup.json" if conf.get("SERVER") else None


def fetchlineup(conf):
    """The guide numbers in the lineup, or raises (OSError etc.) if it can't be read."""
    url = lineupurl(conf)
    if not url:
        raise OSError("no SERVER or LINEUP_URL")
    req = urllib.request.Request(url)
    if conf.get("STREAM_USER"):
        import base64
        tok = base64.b64encode(f"{conf['STREAM_USER']}:{conf.get('STREAM_PASS', '')}".encode()).decode()
        req.add_header("Authorization", "Basic " + tok)
    with urllib.request.urlopen(req, timeout=5) as r:
        return [int(float(c["GuideNumber"])) for c in json.load(r)]


def streamurl(conf, n):
    """Where channel n plays from: its own CH_n address, else STREAM_URL with
    the number in it (e.g. https://my.domain/tv/%03d/ through a reverse
    proxy), else the server's port 8000+n. A udp address gets a receive
    timeout, as tvchannel.sh gives it."""
    if conf.get(f"CH_{n}"):
        url = conf[f"CH_{n}"]
    elif conf.get("STREAM_URL"):
        try:
            url = withlogin(conf, conf["STREAM_URL"] % n)
        except (TypeError, ValueError):
            url = withlogin(conf, conf["STREAM_URL"].replace("{n}", str(n)))
    else:
        url = f"http://{conf['SERVER']}:{8000 + n}/" if conf.get("SERVER") else ""
    if url.startswith("udp://") and "timeout=" not in url:
        url += ("&" if "?" in url else "?") + "timeout=10000000"
    return url


def validchannels(conf):
    """The channels a typed number may tune to: CHANNELS if it's set, else the
    server's lineup, plus channels with their own address (CH_N) either way.
    None when it can't be known (no CHANNELS and the lineup unreachable):
    then any number is allowed, so a box is never locked out."""
    listed = [int(n) for n in re.findall(r"\d+", conf.get("CHANNELS", ""))]
    if not listed:
        if not lineupurl(conf):
            return set(mapped(conf)) or None
        try:
            listed = fetchlineup(conf)
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return set(listed) | set(mapped(conf))


class ChannelCheck:
    """Is a typed number a real channel? Asks validchannels, again (at most
    every RECHECK seconds) when a number isn't in the list it has, so a
    channel just added on the server works without restarting the box."""
    RECHECK = 30.0

    def __init__(self, conf, valid=False):
        self.conf = conf
        self.valid = validchannels(conf) if valid is False else valid
        self.checked = time.monotonic()

    def __call__(self, n):
        if self.valid is None or n in self.valid:
            return True
        if time.monotonic() - self.checked >= self.RECHECK:
            self.valid, self.checked = validchannels(self.conf), time.monotonic()
            return self.valid is None or n in self.valid
        return False


def channellist(conf):
    """The channels CH+/CH- step through, in order: CHANNELS if it's set, else
    the server's lineup plus any channels with their own address."""
    want = [int(n) for n in re.findall(r"\d+", conf.get("CHANNELS", ""))]
    if not want and lineupurl(conf):
        try:
            want = fetchlineup(conf)
        except (OSError, ValueError, KeyError, TypeError):
            want = [int(conf.get("CHANNEL", "1") or 1)] if mapped(conf) else []   # lineup unreachable
    if not conf.get("CHANNELS", "").strip():
        want += mapped(conf)
    if not want:
        want = [int(conf.get("CHANNEL", "1") or 1)]
    return sorted(set(n for n in want if 1 <= n <= 254))


def serverhost(conf):
    """The server's host name, from SERVER or the lineup/stream address."""
    if conf.get("SERVER"):
        return conf["SERVER"]
    for k in ("LINEUP_URL", "STREAM_URL"):
        m = re.match(r"[a-z]+://(?:[^@/]*@)?(\[[^]]+\]|[^:/]+)", conf.get(k, ""))
        if m:
            return m.group(1).strip("[]")
    return None


def localip(conf):
    """This box's IPv4 address: the one it reaches the server from (no packet
    is sent), else the first one the system has. None if it has none."""
    host = serverhost(conf)
    for target in ([host] if host else []) + ["192.0.2.1"]:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
                sk.connect((target, 9))
                ip = sk.getsockname()[0]
                if ip and not ip.startswith("0."):
                    return ip
        except OSError:
            pass
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=2).stdout.split()
        return next((a for a in out if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", a)), None)
    except (OSError, subprocess.SubprocessError):
        return None


def cputemp():
    """The Pi's CPU temperature in whole degrees C, or None."""
    try:
        return round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000)
    except (OSError, ValueError):
        return None


def diagpages(conf):
    """What DIAG shows: [(display text, on-screen text, seconds)]. The IP
    address one octet at a time (the TV shows it whole), then the CPU
    temperature."""
    ip = localip(conf)
    if ip:
        octets = ip.split(".")
        pages = [("IP", ip, 1.0)] + [(o + ("." if i < len(octets) - 1 else ""), ip, 1.5)
                                     for i, o in enumerate(octets)]
    else:
        pages = [("IP", "no IP address", 1.0), ("none", "no IP address", 1.5)]
    t = cputemp()
    if t is not None:
        pages.append((f"t{t:>3}", f"CPU {t}C", 1.5))
    return pages


def loadkeys():
    """Learned codes: {scancode (int): action}."""
    keys = {}
    for path in KEYS_PATHS:
        if os.path.isfile(path):
            for line in open(path, encoding="utf-8", errors="replace"):
                parts = line.split("#")[0].split()
                if len(parts) == 2 and parts[1] in ACTIONS:
                    try:
                        keys[int(parts[0], 0)] = parts[1]
                    except ValueError:
                        pass
            break
    return keys


class Tuner:
    """What the buttons do. send(list) gives mpv a command; save(n) remembers
    the channel. Times are passed in, so this can be tried without a Pi."""

    def __init__(self, channels, current, url, send, save=None, display=None, check=None, diag=None):
        self.channels = channels
        self.check = check or (lambda n: True)   # is a typed number a real channel?
        self.restore_at = None                # when the display goes back from "--" to the channel
        self.standby = False                  # POWER pressed: picture and display off
        self.current = current
        self.previous = None
        self.url = url                    # channel number -> stream address
        self.send = send
        self.save = save or (lambda n: None)
        self.digits = ""
        self.digits_at = 0.0
        self.tuned_at = 0.0
        self.saved = current
        self.display = display                # a 7-segment display (tvdisplay), or None
        self.err = False                      # the server can't be reached: the display reads Err
        self.test = False                     # the colour bars test pattern is up: the display reads bArS
        self.pressed_at = None                # last button press (Err waits until its number has shown)
        self.shown = None
        self.diaginfo = diag or (lambda: [])   # DIAG's pages: [(display text, on-screen text, seconds)]
        self.diag = None                      # the DIAG pages still to show, while they're showing
        self.diag_next = 0.0
        self.showdisplay(str(current))

    def showdisplay(self, text):
        self.shown = text
        if self.display is not None:
            try:
                self.display.show(text)
            except Exception as ex:           # a loose wire mustn't stop the remote
                print(f"tvremote: the display isn't answering: {ex}", flush=True)

    def osd(self, text, secs=OSD_SECS):
        self.send(["script-message", "tvchannel-osd", text, f"{secs:g}"])
        self.showdisplay(text)

    def tune(self, n, now, typed=False):
        if n is None or not 1 <= n <= 254:
            self.osd(str(self.current))
            return
        if typed and n != self.current and not self.check(n):
            self.refused = n
            self.osd("--", 1.5)               # not a channel: stay where we are
            self.restore_at = now + 1.5
            return
        if n != self.current:
            self.previous, self.current = self.current, n
            self.send(["script-message", "tvchannel-tune", self.url(n)])
            self.tuned_at = now
        self.osd(str(n))

    def step(self, direction, now):
        chans = self.channels or [self.current]
        if self.current in chans:
            i = (chans.index(self.current) + direction) % len(chans)
        else:                                   # on a channel outside the list: the next one in it
            later = [c for c in chans if (c > self.current if direction > 0 else c < self.current)]
            i = chans.index(later[0] if direction > 0 else later[-1]) if later else (0 if direction > 0 else -1)
        self.tune(chans[i], now)

    def power(self, on, now):
        """Standby (on=False) or back on: the player stops the stream and shows
        black; the display goes dark. Nothing else changes, so it's instant."""
        self.standby = not on
        self.digits = ""
        self.restore_at = None
        self.send(["script-message", "tvchannel-standby", "off" if on else "on"])
        if on:
            self.osd(str(self.current))
        else:
            self.showdisplay("")

    def seterr(self, err, now):
        """The player says the server can't (err) or can be reached."""
        if err != self.err:
            self.err = err
            self.tick(now)

    def settest(self, test, now):
        """The player says the colour bars test pattern is (or isn't) up."""
        if test != self.test:
            self.test = test
            self.tick(now)

    def setstatus(self, status, now):
        """The player's status ("err", "test" or "ok"): both at once, so the
        display goes straight from one to the other."""
        err, test = status == "err", status == "test"
        if (err, test) != (self.err, self.test):
            self.err, self.test = err, test
            self.tick(now)

    def showdiag(self, now):
        """The next DIAG page, or back to the channel after the last."""
        if not self.diag:
            self.diag = None
            self.showdisplay("Err" if self.err else str(self.current))
            return
        text, screen, secs = self.diag.pop(0)
        self.send(["script-message", "tvchannel-osd", screen, f"{secs + 0.2:g}"])
        self.showdisplay(text)
        self.diag_next = now + secs

    def press(self, action, now):
        self.pressed_at = now
        if self.diag is not None:             # any button ends DIAG; DIAG itself does nothing else
            self.diag = None
            if action == "diag":
                self.showdisplay("Err" if self.err else str(self.current))
                self.send(["script-message", "tvchannel-osd", "", "0"])
                return
        if action == "diag" and not self.standby:
            self.digits = ""
            self.restore_at = None
            try:
                self.diag = list(self.diaginfo())
            except Exception as ex:
                print(f"tvremote: diagnostics: {ex}", flush=True)
                self.diag = []
            self.showdiag(now)
            return
        if action == "power":
            self.power(self.standby, now)
            return
        if self.standby:                      # only POWER does anything in standby
            return
        if action == "bars":                  # the player switches; the display follows its status
            self.digits = ""
            self.restore_at = None
            self.pressed_at = None
            self.send(["script-message", "tvchannel-test", "toggle"])
            return
        if action.isdigit():
            if len(self.digits) >= MAX_DIGITS:
                self.digits = ""
            self.digits += action
            self.digits_at = now
            # entered from the right, shifting left as more come, dashes for the
            # digits still to come: --1, -12, 123
            shown = "-" * (MAX_DIGITS - len(self.digits)) + self.digits
            self.osd(shown, DIGIT_WAIT + 1)
            if len(self.digits) == MAX_DIGITS:
                self.commit(now)
            return
        if action == "ok" and self.digits:
            self.commit(now)
            return
        self.digits = ""
        if action == "chup":
            self.step(+1, now)
        elif action == "chdown":
            self.step(-1, now)
        elif action == "last":
            self.tune(self.previous, now)
        elif action in ("info", "ok"):
            self.osd(str(self.current))

    def commit(self, now):
        n = int(self.digits)
        self.digits = ""
        self.tune(n, now, typed=True)

    def tick(self, now):
        """Called often: tunes a typed number after the pause; remembers the channel."""
        if self.diag is not None:
            if now >= self.diag_next:
                self.showdiag(now)
                if self.diag is None:
                    self.pressed_at = None    # Err (if it applies) straight after
            if self.diag is not None:
                return
        if self.digits and now - self.digits_at >= DIGIT_WAIT:
            self.commit(now)
        if self.restore_at is not None and now >= self.restore_at and not self.digits:
            self.restore_at = None
            self.showdisplay(str(self.current))
        # bArS while the test pattern is up, Err while the server can't be reached,
        # once a pressed button's number has had its time
        if not self.standby and not self.digits and self.restore_at is None:
            settled = self.pressed_at is None or now - self.pressed_at >= OSD_SECS
            want = "bArS" if self.test else "Err" if self.err else None
            if want and settled and self.shown != want:
                self.showdisplay(want)
            elif not want and self.shown in ("Err", "bArS"):
                self.showdisplay(str(self.current))
        if self.current != self.saved and now - self.tuned_at >= SAVE_AFTER:
            self.save(self.current)
            self.saved = self.current


class Presses:
    """Turns input events into presses: an IR code repeating while a button is
    held counts once (CH+/CH- repeat after HOLD_REPEAT); a learned code wins
    over the key the kernel maps it to, so a press isn't counted twice."""

    def __init__(self, learned):
        self.learned = learned
        self.last = {}                    # code -> (first seen, last seen, last action time)
        self.held = {}                    # CH+/CH- key down -> [pressed, last action, kernel repeats it]

    def frame(self, scancode, keyname, keyvalue, now):
        """One input report: scancode (IR) and/or a key (name, 1 down / 2 repeat / 0 up).
        Returns the action, or None."""
        if scancode is not None and scancode in self.learned:
            return self._repeat(("scan", scancode), self.learned[scancode], now)
        if keyname and keyname in KEYMAP and keyvalue in (1, 2):
            action = KEYMAP[keyname]
            if action in ("chup", "chdown"):
                if keyvalue == 1:
                    self.held[keyname] = [now, now, False]
                elif keyname in self.held:
                    self.held[keyname][2] = True      # the kernel repeats this key itself
            if keyvalue == 2:
                return action if action in ("chup", "chdown") else None
            return action
        if keyname and keyvalue == 0:
            self.held.pop(keyname, None)
        return None

    def tick(self, now):
        """CH+/CH- held on a device that doesn't repeat keys itself (buttons on
        the box, gpio-key): repeats after HOLD_REPEAT, every 0.2 s. Returns the
        action, or None."""
        for keyname, h in self.held.items():
            if not h[2] and now - h[0] >= HOLD_REPEAT and now - h[1] >= 0.2:
                h[1] = now
                return KEYMAP[keyname]
        return None

    def _repeat(self, code, action, now):
        first, seen, acted = self.last.get(code, (now, -1e9, -1e9))
        if now - seen > REPEAT_GAP:                 # a new press
            self.last[code] = (now, now, now)
            return action
        self.last[code] = (first, now, acted)
        if action in ("chup", "chdown") and now - first >= HOLD_REPEAT and now - acted >= 0.2:
            self.last[code] = (first, now, now)
            return action
        return None


def mpvsender(path=MPV_SOCKET):
    """A function sending a command to mpv; quietly retries until mpv is up."""
    state = {"sock": None}

    def send(cmd):
        for _ in range(2):
            try:
                if state["sock"] is None:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(path)
                    s.setblocking(False)
                    state["sock"] = s
                state["sock"].sendall((json.dumps({"command": cmd}) + "\n").encode())
                try:
                    while state["sock"].recv(65536):     # drop mpv's replies and events
                        pass
                except BlockingIOError:
                    pass
                return True
            except OSError:
                if state["sock"] is not None:
                    state["sock"].close()
                state["sock"] = None
        print(f"tvremote: the player isn't answering ({path}); is tvchannel running?", flush=True)
        return False
    return send


def readstatus():
    """What the player says: "err" (the server can't be reached), "test"
    (colour bars test pattern) or "ok"."""
    try:
        with open(STATUS) as f:
            return f.read().strip() or "ok"
    except OSError:
        return "ok"


def _statestamp():
    try:
        st = os.stat(STATE)
        return (st.st_mtime_ns, st.st_ino)
    except OSError:
        return None


def savechannel(n):
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE + ".tmp", "w") as f:
            f.write(f"{n}\n")
        os.replace(STATE + ".tmp", STATE)
    except OSError as ex:
        print(f"tvremote: can't remember channel {n}: {ex}", flush=True)


def opendevices(evdev):
    """Input devices with keys or IR codes (remotes, keyboards, FLIRC)."""
    devs = []
    for path in evdev.list_devices():
        try:
            d = evdev.InputDevice(path)
        except OSError:
            continue
        caps = d.capabilities()
        if evdev.ecodes.EV_KEY in caps or evdev.ecodes.EV_MSC in caps:
            devs.append(d)
        else:
            d.close()
    return devs


def events(evdev):
    """Yields (scancode, keyname, keyvalue) per input report, from every
    device; None every 0.1 s so timers run. Picks up devices plugged in later."""
    sel = selectors.DefaultSelector()
    known = {}
    rescan = 0.0
    pending = {}
    while True:
        now = time.monotonic()
        if now >= rescan:
            for d in opendevices(evdev):
                if d.path in known:
                    d.close()
                    continue
                known[d.path] = d
                sel.register(d, selectors.EVENT_READ)
                print(f"tvremote: listening to {d.name} ({d.path})", flush=True)
            rescan = now + 10
        ready = sel.select(timeout=0.1)
        if not ready:
            yield None
            continue
        for key, _ in ready:
            d = key.fileobj
            try:
                for ev in d.read():
                    p = pending.setdefault(d.path, [None, None, None])
                    if ev.type == evdev.ecodes.EV_MSC and ev.code == evdev.ecodes.MSC_SCAN:
                        p[0] = ev.value
                    elif ev.type == evdev.ecodes.EV_KEY:
                        name = evdev.ecodes.KEY.get(ev.code)
                        p[1] = name[0] if isinstance(name, list) else name
                        p[2] = ev.value
                    elif ev.type == evdev.ecodes.EV_SYN:
                        if p != [None, None, None]:
                            yield tuple(p)
                        pending[d.path] = [None, None, None]
            except OSError:                      # unplugged
                sel.unregister(d)
                known.pop(d.path, None)
                d.close()


def learn(evdev):
    """Press each button once; writes tvremote.keys on the boot partition."""
    path = next((p for p in KEYS_PATHS if os.path.isdir(os.path.dirname(p))), KEYS_PATHS[0])
    print("Point the remote at the receiver and press each button when asked.\n"
          "If a button isn't on your remote, wait 10 seconds to skip it.\n")
    learned = {}
    stream = events(evdev)
    for action in ACTIONS:
        label = LEARN_NAMES.get(action, f"the {action} button")
        print(f"Press {label} ...", end=" ", flush=True)
        deadline = time.monotonic() + 10
        got = None
        while time.monotonic() < deadline and got is None:
            ev = next(stream)
            if ev and ev[0] is not None and ev[0] not in learned:
                got = ev[0]
        if got is None:
            print("skipped")
            continue
        learned[got] = action
        print(f"code {got:#x}")
        quiet = time.monotonic() + 0.6                 # let the button's repeats pass
        while time.monotonic() < quiet:
            next(stream)
    if not learned:
        print("\nNo IR codes came in. Is the receiver wired up, and was setup.sh run with --ir?\n"
              "(Keyboards and FLIRC receivers need no learning.)")
        return 1
    with open(path, "w") as f:
        f.write("# tvremote: IR code and what it does (written by tvremote.py --learn)\n")
        for code, action in learned.items():
            f.write(f"{code:#x} {action}\n")
    print(f"\nSaved {len(learned)} buttons to {path}. Restart: sudo systemctl restart tvremote")
    return 0


def tvtune(argv):
    """tvtune N | up | down: change channel from the command line. Goes the
    remote's way (mpv's socket): the number shows on screen, the channel is
    remembered for the next start, and a running tvremote picks it up.
    tvtune bars [off]: colour bars (a test pattern) until 'tvtune bars off'
    or a channel change."""
    if argv[:1] == ["bars"] and len(argv) <= 2 and argv[1:] in ([], ["on"], ["off"]):
        state = argv[1] if len(argv) > 1 else "on"
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(MPV_SOCKET)
            sock.sendall((json.dumps({"command": ["script-message", "tvchannel-test", state]}) + "\n").encode())
            sock.close()
        except PermissionError:
            print("tvtune: no permission for the player's socket: run it with sudo", file=sys.stderr)
            return 1
        except OSError as ex:
            print(f"tvtune: can't reach the player (sudo systemctl status tvchannel): {ex}", file=sys.stderr)
            return 1
        print("tvtune: colour bars" if state == "on" else "tvtune: back to the channel")
        return 0
    if len(argv) != 1 or argv[0] in ("-h", "--help"):
        print("usage: tvtune CHANNEL | up | down | bars [off]", file=sys.stderr)
        return 2
    conf = readconf()
    if not conf.get("SERVER") and not mapped(conf):
        print("tvtune: set SERVER (or CH_N addresses) in tvchannel.conf first", file=sys.stderr)
        return 1
    if not os.path.exists(MPV_SOCKET):
        print("tvtune: the player isn't running (sudo systemctl status tvchannel)", file=sys.stderr)
        return 1
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(MPV_SOCKET)
    except PermissionError:
        print("tvtune: no permission for the player's socket: run it with sudo", file=sys.stderr)
        return 1
    except OSError as ex:
        print(f"tvtune: can't reach the player: {ex}", file=sys.stderr)
        return 1
    try:
        current = int(open(STATE).read().strip())
    except (OSError, ValueError):
        current = int(conf.get("CHANNEL", "1") or 1)
    want = argv[0].lower()
    channels = channellist(conf) if want in ("up", "down") else []
    url = lambda n: streamurl(conf, n)
    if want.isdigit() and not url(int(want)):
        print(f"tvtune: channel {want} has no address (no SERVER, no CH_{want})", file=sys.stderr)
        return 1

    def send(cmd):                        # unlike the remote's, a failure here is an error
        sock.sendall((json.dumps({"command": cmd}) + "\n").encode())
    check = ChannelCheck(conf) if want.isdigit() else None
    tuner = Tuner(channels, current, url, send, savechannel, check=check)
    now = time.monotonic()
    if want in ("up", "down"):
        tuner.step(+1 if want == "up" else -1, now)
    elif want.isdigit() and 1 <= int(want) <= 254:
        tuner.tune(int(want), now, typed=True)
        if getattr(tuner, "refused", None) == int(want):
            sock.close()
            print(f"tvtune: there's no channel {want} (not in the server's lineup, CHANNELS or a CH_{want} line)",
                  file=sys.stderr)
            return 1
    else:
        print(f"tvtune: {argv[0]!r} isn't a channel number (1-254), up or down", file=sys.stderr)
        return 2
    sock.close()
    savechannel(tuner.current)
    print(f"tvtune: channel {tuner.current}")
    return 0


def main(argv):
    if os.path.basename(sys.argv[0]) == "tvtune" or (argv and argv[0] == "--tune"):
        return tvtune(argv[1:] if argv and argv[0] == "--tune" else argv)
    try:
        import evdev
    except ImportError:
        print("tvremote: python3-evdev isn't installed (sudo apt install python3-evdev)", file=sys.stderr)
        return 1
    if "--learn" in argv:
        return learn(evdev)
    conf = readconf()
    if not conf.get("SERVER") and not mapped(conf):
        print("tvremote: set SERVER (or CH_N addresses) in tvchannel.conf to change channels with the remote",
              flush=True)
        while True:
            time.sleep(3600)
    channels = channellist(conf)
    try:
        current = int(open(STATE).read().strip())
    except (OSError, ValueError):
        current = int(conf.get("CHANNEL", "1") or 1)
    url = lambda n: streamurl(conf, n)
    display = None
    try:
        import tvdisplay
        display = tvdisplay.fromconf(conf)
        if display:
            print(f"tvremote: showing the channel on a {type(display).__name__} display", flush=True)
    except Exception as ex:
        print(f"tvremote: no 7-segment display ({conf.get('DISPLAY')}): {ex}", flush=True)
    tuner = Tuner(channels, current, url, mpvsender(), savechannel, display, ChannelCheck(conf),
                  lambda: diagpages(conf))
    presses = Presses(loadkeys())
    print(f"tvremote: channels {' '.join(map(str, channels))}; on {current}; "
          f"{len(presses.learned)} learned buttons", flush=True)
    seen = _statestamp()
    for ev in events(evdev):
        now = time.monotonic()
        if ev is not None:
            action = presses.frame(ev[0], ev[1], ev[2], now)
            if action:
                tuner.press(action, now)
        action = presses.tick(now)
        if action:
            tuner.press(action, now)
        tuner.setstatus(readstatus(), now)
        tuner.tick(now)
        stamp = _statestamp()
        if stamp != seen:                     # tvtune changed channel: follow it
            seen = stamp
            try:
                n = int(open(STATE).read().strip())
            except (OSError, ValueError):
                n = None
            if n and (n != tuner.current or tuner.standby):
                if n != tuner.current:
                    tuner.previous, tuner.current, tuner.saved = tuner.current, n, n
                tuner.standby = False         # tuning wakes the player from standby
                tuner.pressed_at = now        # its number shows a while, even if the server is lost
                tuner.showdisplay(str(n))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
