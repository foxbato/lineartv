#!/usr/bin/env python3
"""Playlist channels: a channel that just plays a list of clips over and
over, in order or shuffled. No time slots, no commercials, no filler.

A channel's list (the playlist table) is made of entries, each one of:
  item    one library item (an episode, a music video, a commercial...)
  show    every episode of a show, in season and episode order
  folder  every video file in a folder (and the folders inside it), by name;
          files added later join the list by themselves

Library items play their programme parts back to back (any breaks marked
in them are skipped); folder files play whole.

The whole list is built once into one file, chNNN/loop.ts, which plays
round and round on one continuous timeline counted from EPOCH: where the
channel is at any moment is (time since EPOCH) mod (the loop's length), so
it runs straight through midnight and nothing is built again until the
list changes. chNNN/loop.json says where each clip sits in the file (from
what was actually cut) and which version of the list it was built from.
Shuffled, the list is shuffled once, the same way every time, and that
order is what the loop holds. Changing the list moves the timeline: the
channel carries on from wherever that lands in the new loop.
"""
import json
import os
import random
import re
import subprocess
import time
from datetime import date as _date

import lineartv
from lineartv import dbquery, dbexec, getchannel, tstofloat

EPOCH = _date(2000, 1, 3)            # a Monday; day 0 of every playlist's timeline
KINDS = ("item", "show", "folder")
ORDERS = {"order": "in order", "shuffle": "shuffled"}
VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".mpg", ".mpeg", ".vob",
              ".wmv", ".webm", ".flv", ".3gp"}
DAY = 86400                          # seconds in a day (tests shrink it)
MEDIA_ROOT = None                    # where chNNN/loop.json is; None: lineartv's
GUIDE_MIN = 60                       # guide entries: clips shorter than this join the one before
CACHE = os.path.join(os.path.expanduser("~"), ".cache", "lineartv", "playlist-files.json")
_MEMO = {}                           # channel -> (time, clips): the list expanded, for a minute
_LENGTHS = None


# --- the list ------------------------------------------------------------------
def isplaylist(chan):
    """Is this channel (a getchannel dict) a playlist channel?"""
    return bool(chan) and (chan.get("kind") or "") == "playlist"


def playorder(chan):
    return "shuffle" if (chan or {}).get("playorder") == "shuffle" else "order"


def entries(channel):
    """The channel's list: [{'id', 'pos', 'kind', 'ref'}] in order."""
    rows = dbquery("SELECT id, pos, kind, ref FROM playlist WHERE channel = %s ORDER BY pos, id", (int(channel),))
    return [{"id": r[0], "pos": r[1], "kind": r[2], "ref": r[3]} for r in rows]


def add(channel, kind, ref):
    """Add an entry at the end of the list; returns a line saying what was added."""
    kind = (kind or "").strip().lower()
    ref = str(ref).strip()
    if kind not in KINDS:
        raise SystemExit(f"playlist: {kind!r} isn't item, show or folder")
    if kind == "item":
        row = dbquery("SELECT id, title FROM content WHERE id = %s", (_int(ref, "item"),))
        if not row:
            raise SystemExit(f"playlist: no library item #{ref}")
        what = f"item #{row[0][0]} {row[0][1] or ''}".strip()
    elif kind == "show":
        row = dbquery("SELECT id, title FROM shows WHERE id = %s", (_int(ref, "show"),))
        if not row:
            raise SystemExit(f"playlist: no show #{ref}")
        n = dbquery("SELECT COUNT(*) FROM content WHERE showid = %s AND type = 'show'", (row[0][0],))[0][0]
        what = f"show #{row[0][0]} {row[0][1]} ({n} episodes)"
    else:
        ref = os.path.abspath(os.path.expanduser(ref))
        if not os.path.isdir(ref):
            raise SystemExit(f"playlist: {ref} isn't a folder")
        what = f"folder {ref} ({len(folderfiles(ref))} video files now)"
    last = dbquery("SELECT MAX(pos) FROM playlist WHERE channel = %s", (int(channel),))[0][0]
    dbexec("INSERT INTO playlist (channel, pos, kind, ref) VALUES (%s, %s, %s, %s)",
           (int(channel), (last or 0) + 1, kind, ref))
    _MEMO.pop(int(channel), None)
    return f"channel {channel}: added {what}"


def remove(channel, entryid):
    if not dbquery("SELECT id FROM playlist WHERE id = %s AND channel = %s", (int(entryid), int(channel))):
        raise SystemExit(f"playlist: channel {channel} has no entry #{entryid}")
    dbexec("DELETE FROM playlist WHERE id = %s", (int(entryid),))
    _MEMO.pop(int(channel), None)


def move(channel, entryid, step):
    """Move an entry up (step -1) or down (+1) the list."""
    es = entries(channel)
    i = next((k for k, x in enumerate(es) if x["id"] == int(entryid)), None)
    if i is None:
        raise SystemExit(f"playlist: channel {channel} has no entry #{entryid}")
    j = i + (1 if step > 0 else -1)
    if 0 <= j < len(es):
        es[i], es[j] = es[j], es[i]
    for pos, x in enumerate(es, 1):
        dbexec("UPDATE playlist SET pos = %s WHERE id = %s", (pos, x["id"]))
    _MEMO.pop(int(channel), None)


def _int(v, what):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise SystemExit(f"playlist: {'an' if what == 'item' else 'a'} {what} is given by its number, not {v!r}")


# --- clips -----------------------------------------------------------------------
def _natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def folderfiles(folder):
    out = []
    for root, dirs, files in os.walk(folder):
        dirs.sort(key=_natural)
        for f in sorted(files, key=_natural):
            if os.path.splitext(f)[1].lower() in VIDEO_EXTS and not f.startswith("."):
                out.append(os.path.join(root, f))
    return out


def _cache():
    global _LENGTHS
    if _LENGTHS is None:
        try:
            with open(CACHE) as f:
                _LENGTHS = json.load(f)
        except (OSError, ValueError):
            _LENGTHS = {}
    return _LENGTHS


def _savecache():
    try:
        os.makedirs(os.path.dirname(CACHE), exist_ok=True)
        tmp = f"{CACHE}.{os.getpid()}"
        with open(tmp, "w") as f:
            json.dump(_cache(), f)
        os.replace(tmp, CACHE)
    except OSError:
        pass                              # no cache: lengths are read again next time


def filelength(path):
    """A video file's length in seconds (remembered while the file is unchanged), or 0."""
    try:
        st = os.stat(path)
    except OSError:
        return 0.0
    key = f"{st.st_size}:{int(st.st_mtime)}"
    got = _cache().get(path)
    if got and got[0] == key:
        return got[1]
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                         capture_output=True, text=True).stdout.strip()
    try:
        length = float(out)
    except ValueError:
        length = 0.0
    _cache()[path] = [key, length]
    _CHANGED[0] = True
    return length


_CHANGED = [False]


def _parts(segments, path):
    """An item's programme parts [(start, end)], from its segments; the whole
    file when they're 'autogen' or empty."""
    raw = (segments or "").strip()
    if raw and raw.lower() != "autogen":
        out = []
        for seg in raw.split(";"):
            try:
                a, b = (tstofloat(x) for x in seg.replace(" ", "").split("-"))
            except ValueError:
                continue
            if b > a:
                out.append((a, b))
        if out:
            return out
    length = filelength(path) if path else 0.0
    return [(0.0, length)] if length > 0 else []


def _contentclips(rows):
    clips = []
    for cid, ctype, stitle, title, season, episode, path, segments in rows:
        if not path or not os.path.isfile(path):
            continue
        parts = _parts(segments, path)
        if not parts:
            continue
        isep = ctype == "show" and stitle
        clips.append({"key": f"c{cid}", "kind": "content", "id": cid, "path": path, "parts": parts,
                      "length": sum(b - a for a, b in parts),
                      "showtitle": stitle if isep else (title or os.path.basename(path)),
                      "episodetitle": (title or None) if isep else None,
                      "seasonid": season if isep else None, "episodeid": episode if isep else None})
    return clips


_COLS = ("SELECT c.id, c.type, s.title, c.title, c.seasonid, c.episodeid, c.sourcepath, c.segments "
         "FROM content c LEFT JOIN shows s ON s.id = c.showid ")


def clips(channel, fresh=False):
    """The channel's list expanded into clips, in list order:
    [{'key', 'kind': content|file, 'id' (content), 'path', 'parts': [(a, b)],
      'length', 'showtitle', 'episodetitle', 'seasonid', 'episodeid'}].
    Missing files are left out."""
    channel = int(channel)
    memo = _MEMO.get(channel)
    if memo and not fresh and time.time() - memo[0] < 60:
        return memo[1]
    out = []
    for e in entries(channel):
        if e["kind"] == "item":
            out += _contentclips(dbquery(_COLS + "WHERE c.id = %s", (int(e["ref"]),)))
        elif e["kind"] == "show":
            out += _contentclips(dbquery(_COLS + "WHERE c.showid = %s AND c.type = 'show' "
                                         "ORDER BY c.seasonid, c.episodeid, c.title", (int(e["ref"]),)))
        elif e["kind"] == "folder":
            for path in folderfiles(e["ref"]):
                length = filelength(path)
                if length <= 0:
                    continue
                name = re.sub(r"[._]+", " ", os.path.splitext(os.path.basename(path))[0]).strip()
                out.append({"key": "f" + path, "kind": "file", "id": None, "path": path,
                            "parts": [(0.0, length)], "length": length, "showtitle": name,
                            "episodetitle": None, "seasonid": None, "episodeid": None})
    if _CHANGED[0]:
        _savecache()
        _CHANGED[0] = False
    _MEMO[channel] = (time.time(), out)
    return out


# --- the loop and its timeline --------------------------------------------------
def looporder(channel, chan, count):
    """The order the clips go into the loop: the list's, or one fixed shuffle."""
    idx = list(range(count))
    if playorder(chan) == "shuffle":
        random.Random(f"playlist/{channel}/0").shuffle(idx)
    return idx


# channel settings that don't change what's in the loop
_NOT_IN_LOOP = {"name", "number", "enabled", "rf", "notes", "callsign", "bumperset", "newsdir", "newsmaxage",
                "onceaday"}


def signature(channel, chan=None):
    """A fingerprint of everything the loop is built from: the clips in order
    (their files, sizes and dates, and parts) and the channel's settings. A
    loop.json with another one is out of date."""
    import hashlib
    chan = chan or getchannel(channel) or {}
    cl = clips(channel, fresh=True)
    files = []
    for k in looporder(channel, chan, len(cl)):
        c = cl[k]
        try:
            st = os.stat(c["path"])
            stamp = (st.st_size, int(st.st_mtime))
        except OSError:
            stamp = None
        files.append((c["key"], [(round(a, 3), round(b, 3)) for a, b in c["parts"]], stamp))
    settings = sorted((k, repr(v)) for k, v in chan.items() if k not in _NOT_IN_LOOP)
    return hashlib.sha1(repr((files, settings)).encode()).hexdigest()


def loopfiles(channel, root=None):
    d = f"{root or MEDIA_ROOT or lineartv.MEDIA_ROOT}/ch{int(channel):03d}"
    return d + "/loop.ts", d + "/loop.json"


def loopindex(channel, root=None):
    """loop.json: {'length', 'signature', 'clips': [{'key', 'start', 'length'}]}, or None."""
    try:
        with open(loopfiles(channel, root)[1]) as f:
            idx = json.load(f)
        return idx if idx.get("length", 0) > 0 and idx.get("clips") else None
    except (OSError, ValueError, AttributeError):
        return None


def _looptable(channel, chan):
    """[(start, length, clip)] round the loop, and its length: from loop.json
    when there is one (what was actually cut), else from the clips' own
    lengths (the loop it would be)."""
    cl = clips(channel)
    idx = loopindex(channel)
    if idx:
        bykey = {c["key"]: c for c in cl}
        table = [(x["start"], x["length"], bykey.get(x["key"])) for x in idx["clips"]]
        table = [t for t in table if t[2] is not None] if any(t[2] for t in table) else []
        if table:
            return table, float(idx["length"])
    table, pos = [], 0.0
    for k in looporder(channel, chan, len(cl)):
        table.append((pos, cl[k]["length"], cl[k]))
        pos += cl[k]["length"]
    return table, pos


def airings(channel, date, chan=None):
    """What plays on a date: [{'start', 'length', 'clip', 'offset'}], start in
    seconds from midnight, offset into the clip's programme time. Fills the
    whole day (empty if the list has nothing playable)."""
    import bisect
    chan = chan or getchannel(channel)
    table, total = _looptable(channel, chan)
    if total < 1 or not table:
        return []
    starts = [t[0] for t in table]
    t0 = (date - EPOCH).days * float(DAY)
    pos = t0 % total                        # where today starts in the loop
    k = max(0, bisect.bisect_right(starts, pos) - 1)
    offset = pos - table[k][0]
    out, t = [], 0.0
    while t < DAY - 1e-6:
        start, cliplength, c = table[k]
        length = min(cliplength - offset, DAY - t)
        if length > 1e-3:
            out.append({"start": t, "length": length, "clip": c, "offset": offset})
        t += max(length, 0.0)
        offset = 0.0
        k = (k + 1) % len(table)
    return out


def slice_parts(parts, offset, length):
    """The pieces of a clip's parts covering programme time [offset, offset+length)."""
    out, t, end = [], 0.0, offset + length
    for a, b in parts:
        lo, hi = max(offset, t), min(end, t + (b - a))
        if hi - lo > 1e-6:
            out.append((a + lo - t, a + hi - t))
        t += b - a
        if t >= end:
            break
    return out


GUIDE_BLOCK = 1800                   # ... up to this long; such a block is titled with the channel's name


def guiderows(channel, date, chan=None):
    """The day as schedule rows (lineartv.dayschedule's shape) for the guide:
    one per clip; clips under a minute join the entry before them (keeping
    its title), and an entry made only of short clips is called by the
    channel's name."""
    chan = chan or getchannel(channel)
    name = (chan or {}).get("name") or f"Channel {channel}"
    rows = []
    for a in airings(channel, date, chan):
        c = a["clip"]
        start, length = int(round(a["start"])), int(round(a["length"]))
        if rows and length < GUIDE_MIN and start + length - rows[-1]["start"] <= GUIDE_BLOCK:
            last = rows[-1]
            last["length"] = start + length - last["start"]
            if last["_short"]:                 # a block of short clips: the channel's name
                last.update(showtitle=name, episodetitle=None, contentid=None, seasonid=None, episodeid=None)
            continue
        rows.append({"id": None, "start": start, "length": length, "type": "playlist",
                     "contentid": c["id"], "showtitle": c["showtitle"], "episodetitle": c["episodetitle"],
                     "seasonid": c["seasonid"], "episodeid": c["episodeid"], "category": None,
                     "_short": length < GUIDE_MIN})
    for r in rows:
        del r["_short"]
    return rows


def describe(channel):
    """A line about the list: how many clips and how long round."""
    cl = clips(channel)
    total = sum(c["length"] for c in cl)
    h, m = int(total // 3600), int(total % 3600 // 60)
    return f"{len(cl)} clips, {h}h {m:02d}m round" if cl else "nothing playable yet"
