#!/usr/bin/python3
"""Linear TV as an HDHomeRun tuner, for Plex, Jellyfin, Emby and the like.

    tuner.py [--port 5004] [--tuners 3] [--name "Linear TV"] [--encoder h264_nvenc]

Add it in Plex (Live TV & DVR -> set up -> "enter its network address")
or Jellyfin (Live TV -> tuner devices -> HDHomeRun) as SERVER:5004, and use
http://SERVER:5004/guide.xml as the XMLTV guide.

Each channel is served progressive: when someone tunes in, one ffmpeg reads
the channel's live stream from the playout service on this machine (already
59.94 full frames), scales it to 640x480 square pixels and encodes it
on the GPU. It follows the analog channel exactly, and stops a few seconds
after the last viewer leaves. Viewers of the same channel share one encode;
--tuners is how many channels can be watched or recorded at once.

Also:
  /lineup.m3u, /guide.xml      for M3U-style tuners (Jellyfin's "M3U tuner")
  /raw.m3u, /auto/vN?raw=1     the untouched 480i stream (no encode, no tuner used)
  /tuners.json                 what's being watched (the status page shows it)
"""
import argparse
import hashlib
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

from lineartv import enabledchannels, getchannel, allchannels, callsign
import guide

HTTP_BASE_PORT = 8000            # the playout service's channel ports (must match playout.py)
CHUNK = 188 * 64
CLIENT_QUEUE = 2000              # chunks (~24 MB) a slow client may fall behind before it's dropped
LINGER = 5                       # seconds an encode keeps running after its last viewer leaves
CFG = {}
DBLOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Device identity
# ---------------------------------------------------------------------------
_LOOKUP = [0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0]


def _idchecksum(dev):
    c = 0
    for shift in (28, 20, 12, 4):
        c ^= _LOOKUP[(dev >> shift) & 0xF]
    for shift in (24, 16, 8, 0):
        c ^= (dev >> shift) & 0xF
    return c


def deviceid(seed):
    """A stable 8-hex-digit HDHomeRun device ID with a valid checksum
    (some software checks it, as real devices' IDs always pass)."""
    dev = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) & 0xFFFFFFF0
    dev |= _idchecksum(dev)               # the last nibble enters the checksum as itself
    assert _idchecksum(dev) == 0
    return f"{dev:08X}"


# ---------------------------------------------------------------------------
# Shared per-channel encodes
# ---------------------------------------------------------------------------
class Transcode:
    """One ffmpeg turning a channel's 480i stream into 59.94p, copied to
    every viewer of that channel."""

    def __init__(self, channel):
        self.channel = channel
        self.clients = set()
        self.lock = threading.Lock()
        self.started = time.time()
        self.lastclient = time.time()
        self.proc = subprocess.Popen(ffmpegcmd(channel), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     stdin=subprocess.DEVNULL)
        threading.Thread(target=self._pump, daemon=True).start()
        threading.Thread(target=self._log, daemon=True).start()

    def _log(self):
        for line in self.proc.stderr:
            print(f"tuner ch{self.channel}: {line.decode(errors='replace').rstrip()}", flush=True)

    def _pump(self):
        while True:
            data = self.proc.stdout.read(CHUNK)
            if not data:
                break
            with self.lock:
                for q in list(self.clients):
                    try:
                        q.put_nowait(data)
                    except queue.Full:
                        self.clients.discard(q)      # too slow: drop it
                        q.put(None)
        with self.lock:
            for q in self.clients:
                q.put(None)
            self.clients.clear()

    def add(self):
        q = queue.Queue(CLIENT_QUEUE)
        with self.lock:
            self.clients.add(q)
        return q

    def remove(self, q):
        with self.lock:
            self.clients.discard(q)
            if not self.clients:
                self.lastclient = time.time()

    def alive(self):
        return self.proc.poll() is None

    def idle(self):
        with self.lock:
            return not self.clients and time.time() - self.lastclient > LINGER

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class Tuners:
    def __init__(self, count):
        self.count = count
        self.active = {}                    # channel -> Transcode
        self.lock = threading.Lock()
        threading.Thread(target=self._reaper, daemon=True).start()

    def get(self, channel):
        """The channel's running encode (shared), or a new one if a tuner is
        free; None if all tuners are busy."""
        with self.lock:
            t = self.active.get(channel)
            if t and t.alive():
                return t
            self.active.pop(channel, None)
            if len(self.active) >= self.count:
                # an encode with nobody watching can give up its tuner
                spare = next((c for c, x in self.active.items() if not x.clients), None)
                if spare is None:
                    return None
                self.active.pop(spare).stop()
            t = Transcode(channel)
            self.active[channel] = t
            print(f"tuner: channel {channel} tuned ({len(self.active)}/{self.count} tuners in use)", flush=True)
            return t

    def _reaper(self):
        while True:
            time.sleep(1)
            with self.lock:
                for ch, t in list(self.active.items()):
                    if t.idle() or not t.alive():
                        t.stop()
                        del self.active[ch]
                        print(f"tuner: channel {ch} released ({len(self.active)}/{self.count} tuners in use)",
                              flush=True)

    def status(self):
        with self.lock:
            return [{"channel": ch, "viewers": len(t.clients), "since": datetime.fromtimestamp(t.started).isoformat(timespec="seconds")}
                    for ch, t in sorted(self.active.items())]


def ffmpegcmd(channel):
    src = f"http://127.0.0.1:{HTTP_BASE_PORT + channel}/"
    # day files are 59.94 full frames already: just square pixels
    vf = "scale=640:480:flags=lanczos,setsar=1,format=yuv420p"
    enc = CFG.get("encoder", "h264_nvenc")
    if enc == "h264_nvenc":
        venc = ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "21", "-b:v", "4M",
                "-maxrate", "6M", "-bufsize", "8M", "-g", "60", "-bf", "0"]
    else:
        venc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-maxrate", "6M", "-bufsize", "8M",
                "-g", "60", "-bf", "0"]
    return (["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostats",
             "-fflags", "+genpts+discardcorrupt", "-reconnect", "1", "-reconnect_streamed", "1",
             "-reconnect_delay_max", "5", "-probesize", "2000000", "-analyzeduration", "1000000", "-i", src,
             "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf] + venc +
            ["-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
             "-f", "mpegts", "-mpegts_flags", "+resend_headers", "-muxdelay", "0", "pipe:1"])


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
_GUIDE = {"at": 0, "xml": b""}


def guidexml():
    if time.time() - _GUIDE["at"] > 600:
        with DBLOCK:
            doc = guide.buildxmltv(days=3)
        ET.indent(doc)
        _GUIDE["xml"] = b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(doc.getroot(), encoding="utf-8")
        _GUIDE["at"] = time.time()
    return _GUIDE["xml"]


def channels():
    with DBLOCK:
        return [c for c in allchannels() if c["enabled"]]


class Handler(BaseHTTPRequestHandler):
    server_version = "HDHomeRun/1.0"
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        if CFG.get("verbose"):
            super().log_message(fmt, *args)

    def base(self):
        host = self.headers.get("Host") or f"{socket.gethostname()}:{CFG['port']}"
        return f"http://{host}"

    def send(self, body, ctype="application/json", code=200, headers=()):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, indent=1)
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path == "/lineup.post":                # "scan for channels": nothing to scan
            return self.send("", "text/plain")
        self.send("not found", "text/plain", 404)

    def do_GET(self):
        u = urlsplit(self.path)
        path, qs = u.path.rstrip("/") or "/", parse_qs(u.query)
        base = self.base()
        try:
            if path in ("/discover.json", "/"):
                return self.send({
                    "FriendlyName": CFG["name"], "Manufacturer": "Silicondust", "ManufacturerURL": "https://www.silicondust.com/",
                    "ModelNumber": "HDTC-2US", "FirmwareName": "hdhomeruntc_atsc", "FirmwareVersion": "20200101",
                    "DeviceID": CFG["deviceid"], "DeviceAuth": "lineartv", "TunerCount": CFG["tuners"],
                    "BaseURL": base, "LineupURL": f"{base}/lineup.json"})
            if path == "/lineup_status.json":
                return self.send({"ScanInProgress": 0, "ScanPossible": 1, "Source": "Cable", "SourceList": ["Cable"]})
            if path == "/lineup.json":
                return self.send([{"GuideNumber": str(c["number"]), "GuideName": callsign(c) if CFG["callsigns"] else c["name"],
                                   "URL": f"{base}/auto/v{c['number']}"} for c in channels()])
            if path in ("/lineup.m3u", "/raw.m3u"):
                raw = path == "/raw.m3u"
                lines = ["#EXTM3U"]
                for c in channels():
                    lines.append(f'#EXTINF:-1 tvg-id="{c["number"]}.lineartv" tvg-chno="{c["number"]}" '
                                 f'tvg-name="{c["name"]}",{c["number"]} {c["name"]}')
                    lines.append(f"{base}/auto/v{c['number']}" + ("?raw=1" if raw else ""))
                return self.send("\n".join(lines) + "\n", "audio/x-mpegurl")
            if path in ("/guide.xml", "/xmltv.xml", "/epg.xml"):
                return self.send(guidexml(), "application/xml")
            if path == "/device.xml":
                return self.send(DEVICEXML.format(name=CFG["name"], id=CFG["deviceid"], base=base), "application/xml")
            if path == "/tuners.json":
                return self.send({"tuners": CFG["tuners"], "active": TUNERS.status()})
            if path.startswith("/auto/v") or path.startswith("/stream/"):
                num = path.rsplit("/", 1)[-1].lstrip("v").split(".")[0]
                if not num.isdigit():
                    return self.send("bad channel", "text/plain", 404)
                ch = int(num)
                with DBLOCK:
                    c = getchannel(ch)
                if not c or not c["enabled"]:
                    return self.send("no such channel", "text/plain", 404)
                if qs.get("raw", ["0"])[0] == "1":
                    return self.raw(ch)
                return self.stream(ch)
            self.send("not found", "text/plain", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def stream(self, ch):
        t = TUNERS.get(ch)
        if t is None:
            # what a real HDHomeRun says when every tuner is busy
            return self.send("All tuners in use", "text/plain", 503, [("X-HDHomeRun-Error", "805 All Tuners In Use")])
        q = t.add()
        print(f"tuner: {self.client_address[0]} watching channel {ch}", flush=True)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if self.command == "HEAD":
                return
            while True:
                try:
                    data = q.get(timeout=20)
                except queue.Empty:
                    print(f"tuner: channel {ch}: no data for 20s (is the playout service running?)", flush=True)
                    break
                if data is None:
                    break
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            t.remove(q)
            print(f"tuner: {self.client_address[0]} stopped channel {ch}", flush=True)

    def raw(self, ch):
        """Pass the playout stream straight through."""
        try:
            src = socket.create_connection(("127.0.0.1", HTTP_BASE_PORT + ch), timeout=10)
        except OSError:
            return self.send("channel isn't streaming", "text/plain", 503)
        try:
            src.sendall(b"GET / HTTP/1.0\r\n\r\n")
            buf = b""
            while b"\r\n\r\n" not in buf:
                more = src.recv(4096)
                if not more:
                    return self.send("channel isn't streaming", "text/plain", 503)
                buf += more
            body = buf.split(b"\r\n\r\n", 1)[1]
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()
            if self.command == "HEAD":
                return
            if body:
                self.wfile.write(body)
            src.settimeout(20)
            while True:
                data = src.recv(CHUNK)
                if not data:
                    break
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            src.close()


DEVICEXML = """<?xml version="1.0" encoding="UTF-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
  <URLBase>{base}</URLBase>
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <device>
    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
    <friendlyName>{name}</friendlyName>
    <manufacturer>Silicondust</manufacturer>
    <modelName>HDTC-2US</modelName>
    <modelNumber>HDTC-2US</modelNumber>
    <serialNumber>{id}</serialNumber>
    <UDN>uuid:{id}</UDN>
  </device>
</root>
"""

TUNERS = None


def main(argv=None):
    global TUNERS
    ap = argparse.ArgumentParser(prog="tuner.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=5004)
    ap.add_argument("--bind", default="0.0.0.0")
    ap.add_argument("--tuners", type=int, default=3, help="channels that can be watched/recorded at once (default 3)")
    ap.add_argument("--name", default="Linear TV", help="the name Plex/Jellyfin show for the tuner")
    ap.add_argument("--encoder", default="h264_nvenc", choices=["h264_nvenc", "libx264"],
                    help="h264_nvenc (GPU, default) or libx264 (CPU)")
    ap.add_argument("--callsigns", action="store_true", help="list channels by call sign instead of name")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args(argv)
    CFG.update(port=a.port, tuners=max(1, a.tuners), name=a.name, encoder=a.encoder, callsigns=a.callsigns,
               verbose=a.verbose, deviceid=deviceid("lineartv:" + socket.gethostname() + ":" + a.name))
    TUNERS = Tuners(CFG["tuners"])
    httpd = ThreadingHTTPServer((a.bind, a.port), Handler)
    httpd.daemon_threads = True
    print(f"tuner.py: HDHomeRun {CFG['deviceid']} \"{a.name}\" with {CFG['tuners']} tuners on port {a.port} "
          f"({a.encoder})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
