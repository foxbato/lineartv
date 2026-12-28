#!/usr/bin/python3
"""Linear TV program guide: export the schedule as XMLTV, and feed it to an
emulated EPG Jr. (Prevue / Electronic Program Guide channel).

    guide.py xmltv [--days 2] [--out guide.xml] [--gap-title TEXT]
    guide.py epgjr --host HOST [--port 5541] [--prevuecli PATH] [--days 2]

xmltv writes the guide for every enabled channel in XMLTV, the standard
listings format (also usable by Jellyfin, Plex, Kodi, TVHeadend...).

epgjr turns that into EPG Jr. listings with PrevueCLI (AriX) and sends them,
with the current time, to the emulator: Atari800 patched to take the
guide's data feed over TCP, which listens on port 5541. Run it after the
nightly build and every so often to keep the guide's clock right (see
linear-guide.timer). EPG Jr. shows at most 5 characters per channel name
(set with channels.py --callsign) and about 100 channels.

Needs LINEARTV_SQLITE (or, for MariaDB, LINEARTV_DB_PASS) in the environment.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

from lineartv import dbquery, allchannels, dayschedule, callsign


# ---------------------------------------------------------------------------
# XMLTV
# ---------------------------------------------------------------------------
def _instant(local):
    """A wall-clock time (naive, local) as a real moment. Playout follows the
    wall clock, so on the morning clocks spring forward the missing hour
    never airs: a time inside it is moved to the moment the clocks jump. In
    the autumn the repeated hour is taken at its first occurrence."""
    moment = local.astimezone()
    if moment.replace(tzinfo=None) == local:
        return moment
    t = local
    for _ in range(180):                    # step to the first time that exists
        t += timedelta(minutes=1)
        if t.astimezone().replace(tzinfo=None) == t:
            return t.replace(second=0).astimezone()
    return moment


def _stamp(moment):
    return moment.strftime("%Y%m%d%H%M%S %z")


def _descriptions(ids):
    if not ids:
        return {}
    # the library's description when there is one (it may have been added
    # after the schedule was made), else the copy made with the schedule
    rows = dbquery("SELECT s.id, COALESCE(NULLIF(c.description, ''), s.episodedes) FROM schedule s "
                   "LEFT JOIN content c ON c.id = s.contentid WHERE s.id IN ("
                   + ", ".join(["%s"] * len(ids)) + ")", tuple(ids))
    return {r[0]: r[1] for r in rows}


def buildxmltv(days=2, start=None, gaptitle=None, channels=None):
    """An ElementTree <tv> document for `days` days from `start` (default
    today) for the given channels (default: every enabled channel)."""
    start = start or datetime.now().date()
    chans = [c for c in allchannels() if c["enabled"]] if channels is None else channels
    tv = ET.Element("tv", {"generator-info-name": "lineartv guide.py"})
    for c in chans:
        # same shape as zap2xml's output, which Prevue tools expect:
        # "NUM CALL", then NUM, then CALL, then the full name
        ch = ET.SubElement(tv, "channel", {"id": f"{c['number']}.lineartv"})
        call = callsign(c)
        for text in (f"{c['number']} {call}", str(c["number"]), call, c["name"] or call):
            ET.SubElement(ch, "display-name").text = text
    for c in chans:
        for d in range(days):
            date = start + timedelta(days=d)
            base = datetime.combine(date, datetime.min.time())
            rows = dayschedule(c["number"], date)
            descs = _descriptions([r["id"] for r in rows])
            pos = 0
            for r in rows + [None]:
                begin = r["start"] if r else 86400
                if gaptitle and begin > pos:
                    _programme(tv, c, base + timedelta(seconds=pos), base + timedelta(seconds=begin),
                               gaptitle)
                if r is None:
                    break
                end = r["start"] + max(r["length"], 60)
                _programme(tv, c, base + timedelta(seconds=r["start"]), base + timedelta(seconds=end),
                           r["showtitle"] or "Programming",
                           subtitle=r["episodetitle"], desc=descs.get(r["id"]),
                           movie=(r["type"] == "movie"), season=r["seasonid"], episode=r["episodeid"],
                           category="Shopping" if r["type"] == "infomercial" else
                           "Music" if r["type"] == "music" else None)
                pos = max(pos, end)
    return ET.ElementTree(tv)


def _programme(tv, chan, begin, end, title, subtitle=None, desc=None, movie=False,
               season=None, episode=None, category=None):
    begin, end = _instant(begin), _instant(end)
    if end <= begin:
        return                                # entirely inside the hour skipped by daylight saving
    p = ET.SubElement(tv, "programme", {"start": _stamp(begin), "stop": _stamp(end),
                                        "channel": f"{chan['number']}.lineartv"})
    ET.SubElement(p, "title", {"lang": "en"}).text = title
    if subtitle:
        ET.SubElement(p, "sub-title", {"lang": "en"}).text = subtitle
    if desc:
        ET.SubElement(p, "desc", {"lang": "en"}).text = desc
    if movie:
        ET.SubElement(p, "category", {"lang": "en"}).text = "Movie"
    if category:                                 # e.g. infomercials: Shopping (Plex/Jellyfin know it)
        ET.SubElement(p, "category", {"lang": "en"}).text = category
    if season is not None and episode is not None:
        ET.SubElement(p, "episode-num", {"system": "onscreen"}).text = f"S{season}E{episode}"


def writexmltv(out, days=2, gaptitle=None):
    doc = buildxmltv(days, gaptitle=gaptitle)
    ET.indent(doc)
    with open(out, "wb") as f:
        f.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n')
        doc.write(f, encoding="utf-8")
    root = doc.getroot()
    return len(root.findall("channel")), len(root.findall("programme"))


# ---------------------------------------------------------------------------
# EPG Jr. (via PrevueCLI)
# ---------------------------------------------------------------------------
def prevuecommand(host, port, listings, pathstyle="directory", foratari=True, plain=True):
    """The .prevuecommand file that sends the clock and listings to EPG Jr.
    pathstyle 'files' writes channelsFilePath/programsFilePath, which older
    PrevueCLI releases use instead of listingsDirectoryPath."""
    if pathstyle == "files":
        where = (f'channelsFilePath: "{os.path.join(listings, "channels.csv")}", '
                 f'programsFilePath: "{os.path.join(listings, "programs.csv")}"')
    else:
        where = f'listingsDirectoryPath: "{listings}"'
    return "\n".join([
        f'- TCPDataDestination: {{host: "{host}", port: {port}}}',
        '- BoxOnCommand: {selectCode: "*"}',
        '- CurrentClockCommand: {}',
        '- CurrentDSTCommand: {}',
        f'- ListingsCommand: {{{where}, forAtari: {"true" if foratari else "false"}, '
        f'omitSpecialCharacters: {"true" if plain else "false"}}}',
        '- BoxOffCommand: {}',
    ]) + "\n"


def _run(cmd, what):
    result = subprocess.run(cmd, capture_output=True, text=True)
    out = (result.stdout + result.stderr).strip()
    if result.returncode != 0:
        raise SystemExit(f"{what} failed ({' '.join(cmd)}):\n{out}")
    return out


def epgjr(host, port=5541, prevuecli="PrevueCLI", days=2, workdir=None, maxchannels=100,
          pathstyle="directory", plain=True, keep=False, gaptitle=None):
    """Export the guide, convert it with PrevueCLI and send it to EPG Jr."""
    exe = shutil.which(prevuecli) or (prevuecli if os.path.exists(prevuecli) else None)
    if not exe:
        raise SystemExit(f"can't find PrevueCLI at {prevuecli!r} (give --prevuecli /path/to/PrevueCLI)")
    tmp = None
    if workdir is None:
        tmp = tempfile.mkdtemp(prefix="lineartv-epgjr-")
        workdir = tmp
    os.makedirs(workdir, exist_ok=True)
    try:
        xml = os.path.join(workdir, "guide.xml")
        listings = os.path.join(workdir, "listings")
        os.makedirs(listings, exist_ok=True)
        nch, nprog = writexmltv(xml, days, gaptitle)
        if nch > maxchannels:
            print(f"note: {nch} channels, but EPG Jr. takes about {maxchannels}; the rest are left out")
        print(_run([exe, "convertXMLTVToListings", xml, listings, str(maxchannels)], "converting"))
        cmdfile = os.path.join(workdir, "epgjr.prevuecommand")
        with open(cmdfile, "w") as f:
            f.write(prevuecommand(host, port, listings, pathstyle, True, plain))
        print(_run([exe, "send", cmdfile], f"sending to {host}:{port}"))
        print(f"sent {nprog} listings for {nch} channels to EPG Jr. at {host}:{port}")
    finally:
        if tmp and not keep:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def main(argv):
    ap = argparse.ArgumentParser(prog="guide.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("xmltv", help="write the guide as XMLTV")
    p.add_argument("--days", type=int, default=2, help="how many days from today (default 2)")
    p.add_argument("--out", default="guide.xml")
    p.add_argument("--gap-title", help="title for unscheduled time (default: leave it empty)")

    p = sub.add_parser("epgjr", help="send the guide to an emulated EPG Jr.")
    p.add_argument("--host", required=True, help="machine running the EPG Jr. emulator")
    p.add_argument("--port", type=int, default=5541, help="its listings port (default 5541)")
    p.add_argument("--prevuecli", default=os.environ.get("PREVUECLI", "PrevueCLI"),
                   help="path to PrevueCLI (or set PREVUECLI)")
    p.add_argument("--days", type=int, default=2)
    p.add_argument("--max-channels", type=int, default=100)
    p.add_argument("--gap-title", help="title for unscheduled time (default: leave it empty)")
    p.add_argument("--file-paths", action="store_true",
                   help="older PrevueCLI: name channels.csv/programs.csv instead of the listings folder")
    p.add_argument("--keep-special-characters", action="store_true",
                   help="don't strip characters the Atari can't show")
    p.add_argument("--workdir", help="keep the XMLTV, CSVs and command file here (for checking)")

    a = ap.parse_args(argv)
    if a.cmd == "xmltv":
        nch, nprog = writexmltv(a.out, a.days, a.gap_title)
        print(f"wrote {a.out}: {nch} channels, {nprog} programmes")
    else:
        epgjr(a.host, a.port, a.prevuecli, a.days, a.workdir, a.max_channels,
              "files" if a.file_paths else "directory", not a.keep_special_characters,
              keep=bool(a.workdir), gaptitle=a.gap_title)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
