#!/usr/bin/python3
"""Linear TV playout: build the day files from the schedule and put the channels on air.

    python3 playout.py serve                         serve every enabled channel (the service)
    python3 playout.py serve CHANNEL [PORT]          serve one channel over HTTP (Pis pull it)
    python3 playout.py build CHANNEL YYYY-MM-DD      build one day file
    python3 playout.py repair CHANNEL YYYY-MM-DD     mend one: recut only the clips with no picture
    python3 playout.py nightly [CHANNEL...]          build tomorrow, delete yesterday
                                                     (every enabled channel if none given)

Channels are set up with channels.py, content added with addcontent.py, the
schedule made with schedule.py; shared pieces are in lineartv.py.
"""
import contextlib
import io
import tempfile
from collections import Counter
import json
import math
import os
import re
import glob
import random
import subprocess
import sys
import playlist
import time
import queue
import shutil
import select
import socket
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pymediainfo import MediaInfo

from lineartv import (dbquery, dbexec, hascat, seekargs, seekstart, EXACTSEEK_VERSION, LOUD_TARGET, loudtarget, compositelevel, showcomposite, scramblestyle, newsmaxage, MEDIA_ROOT, FRAME, DAYNAMES, chanstr, dayschedule, enabledchannels,
                      tstofloat, getlen, gettablelen, gettime, getchannel, logogeometry, catset, adtags,
                      WIDE_DEFAULT, videogeometry, widemode, widefilters, langcode, adwindows, inwindow)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
ar = "4:3"


DAYSECONDS = 86400

# ---------------------------------------------------------------------------
# Content lookups
# ---------------------------------------------------------------------------
def getseg(id):
    return dbquery('SELECT segments FROM content WHERE id = %s', (id,))


def gettimeslotlen(id):
    result = dbquery("SELECT timeslotlen FROM content WHERE id = %s", (id,))
    return float(result[0][0])


def loadshow(id):
    """An item's parts as segtable rows. One whose breaks haven't been found
    yet (segments 'autogen': autogen found none, or hasn't run) airs whole, as
    one part; a part that isn't start-end is left out with an ERROR line."""
    rows = getseg(id)
    raw = (rows[0][0] or "").strip() if rows else ""
    if raw.lower() == "autogen":
        info = getclipinfo(id)
        path = info[1] if info else None
        if not path or not os.path.isfile(path):
            return [["show", id, "0-0"]]           # buildday reports the missing file
        length = gettime(path)
        if not length:
            print(f"buildday: ERROR: content {id}: can't read the length of {path}")
            return []
        print(f"buildday: WARNING: content {id}: its breaks haven't been found (segments 'autogen'), "
              f"so it airs whole with no breaks inside it")
        return [["show", id, f"0.000-{float(length):.3f}"]]
    out = []
    for seg in raw.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        try:
            a, b = seg.replace(" ", "").split("-")
            ok = tstofloat(b) > tstofloat(a)
        except ValueError:
            ok = False
        if not ok:
            print(f"buildday: ERROR: content {id}: part '{seg}' isn't start-end; left out")
            continue
        out.append(["show", id, seg])
    return out


OP_PLACES = ("before", "break", "cold")     # OP: before part 1 / before part 1 with a break / after part 1
ED_PLACES = ("after", "final")              # ED: right after the last part / after the final break


def themes(contentid):
    """The OP and ED for an airing: ((op id, segment) or None, (ed id, segment)
    or None, op place, ed place). An episode's own choice (a clip id, or 0 for
    none) wins over its show's; NULL means the show's. Clips that are missing
    or have no segments are skipped."""
    rows = dbquery("SELECT type, showid, opid, edid FROM content WHERE id = %s", (contentid,))
    if not rows:
        return None, None, "before", "after"
    ctype, showid, opid, edid = rows[0]
    show = (dbquery("SELECT opid, edid, opplace, edplace FROM shows WHERE id = %s", (showid,))
            if ctype == "show" and showid is not None else [])
    sop, sed, oplace, eplace = show[0] if show else (None, None, None, None)
    opid = sop if opid is None else opid
    edid = sed if edid is None else edid

    def clip(cid, want):
        if not cid:
            return None
        row = dbquery("SELECT type, segments FROM content WHERE id = %s", (cid,))
        if not row or row[0][0] != want or not row[0][1] or not row[0][1].strip() or row[0][1].strip() == "autogen":
            print(f"buildday: WARNING: {want.upper()} clip #{cid} is missing or has no segments; left out")
            return None
        return cid, row[0][1].strip()
    return (clip(opid, "op"), clip(edid, "ed"),
            oplace if oplace in OP_PLACES else "before", eplace if eplace in ED_PLACES else "after")


def addthemes(segtable, contentid, slotlen, title=""):
    """Put the OP and ED into an airing's segtable (see themes). A part marked
    "join" runs straight into the next one with no commercial break between.
    If the episode with its OP and ED is longer than the slot, they're left out
    and an error is logged. Returns what was added, for the log."""
    op, ed, oplace, eplace = themes(contentid)
    if not op and not ed:
        return ""
    extra = (sum(getlen(part) for part in op[1].split(";")) if op else 0) + \
            (sum(getlen(part) for part in ed[1].split(";")) if ed else 0)
    if gettablelen(segtable) + extra > slotlen + FRAME:
        print(f"buildday: ERROR: {title or contentid} with its {'OP and ED' if op and ed else 'OP' if op else 'ED'} "
              f"is {gettablelen(segtable) + extra:.1f}s, longer than its {slotlen:.0f}s slot: "
              f"aired without them")
        return ""
    if op:
        clip = [["op", op[0], part.strip(), "join"] for part in op[1].split(";") if part.strip()]
        if oplace == "break":
            clip[-1] = clip[-1][:3]                      # a break after the OP
        if oplace == "cold" and len(segtable) > 1:
            segtable[0] = segtable[0][:3] + ["join"]     # part 1 runs into the OP, the OP into part 2
            segtable[1:1] = clip
        else:
            segtable[0:0] = clip
    if ed:
        clip = [["ed", ed[0], part.strip(), "join"] for part in ed[1].split(";") if part.strip()]
        if eplace == "after":
            last = max(i for i, s in enumerate(segtable) if s[0] == "show")
            segtable[last] = segtable[last][:3] + ["join"]   # the last part runs into the ED
            clip[-1] = clip[-1][:3]                          # the final break after the ED
        segtable.extend(clip)                                # "final": ED last, nothing after it
    return (" with " + " and ".join(x for x in (f"OP ({oplace})" if op else "", f"ED ({eplace})" if ed else "") if x))


def addblockop(segtable, opid, slotlen, title=""):
    """Put a program block's OP at the very start of the airing that opens the
    block (before the show's own OP), running straight into it. Like a show's
    OP it takes its time from the slot's commercials; if the slot has no room
    it's left out with an error. Returns what was added, for the log."""
    row = dbquery("SELECT type, segments FROM content WHERE id = %s", (opid,))
    if row and row[0][0] != "op":
        print(f"buildday: WARNING: the block's OP #{opid} is a {row[0][0]}, not an OP clip; left out")
        return ""
    if not row or not (row[0][1] or "").strip() or row[0][1].strip() == "autogen":
        print(f"buildday: WARNING: the block's OP clip #{opid} is missing or has no segments; left out")
        return ""
    parts = [part.strip() for part in row[0][1].split(";") if part.strip()]
    length = sum(getlen(part) for part in parts)
    if gettablelen(segtable) + length > slotlen + FRAME:
        print(f"buildday: ERROR: {title or 'the first show'} with the block's OP is "
              f"{gettablelen(segtable) + length:.1f}s, longer than its {slotlen:.0f}s slot: aired without it")
        return ""
    segtable[0:0] = [["op", opid, part, "join"] for part in parts]
    return f" with the block's OP (#{opid})"


_MISSING = set()


def present(rows, ctype):
    """Rows (id, segments, category, sourcepath) whose file exists, without the
    path; a missing one is warned about once per build and never picked."""
    out = []
    for cid, segs, cat, path in rows:
        if path and os.path.isfile(path):
            out.append((cid, segs, cat))
        elif cid not in _MISSING:
            _MISSING.add(cid)
            print(f"buildday: ERROR: {ctype} #{cid}: file missing ({path}); not used")
    return out


_ADSEASON = {"week": None, "windows": {}, "held": None}   # set by buildday for the day it builds


def getcoms():
    """(id, segments, categories) for every commercial whose file is there
    and that may air in the week being built (seasonal categories, e.g. xmas
    only in weeks 48-53: see lineartv.adwindows)."""
    rows = present(dbquery("SELECT id, segments, category, sourcepath FROM content WHERE type = %s",
                           ("commercial",)), "commercial")
    week = _ADSEASON["week"]
    if week is None or not _ADSEASON["windows"]:
        return rows
    keep = [r for r in rows if inwindow(r[2], week, _ADSEASON["windows"])]
    if _ADSEASON["held"] is None:
        _ADSEASON["held"] = len(rows) - len(keep)
        if _ADSEASON["held"]:
            cats = ", ".join(f"{c} (weeks {_weeks(w)})" for c, w in sorted(_ADSEASON["windows"].items())
                             if week not in w)
            print(f"buildday: {_ADSEASON['held']} commercial{'s' if _ADSEASON['held'] != 1 else ''} "
                  f"out of season in week {week}, not used: {cats}")
    return keep


def _weeks(weeks):
    """{48, 49, ..., 53} -> '48-53' (for messages)."""
    ws, out, i = sorted(weeks), [], 0
    while i < len(ws):
        j = i
        while j + 1 < len(ws) and ws[j + 1] == ws[j] + 1:
            j += 1
        out.append(str(ws[i]) if i == j else f"{ws[i]}-{ws[j]}")
        i = j + 1
    return ",".join(out)


def contentadcats(contentid):
    """The ad categories of what's airing as (wanted, excluded): an episode's
    are its show's, a movie's its own (see lineartv.adtags)."""
    rows = dbquery("SELECT type, showid, adcats FROM content WHERE id = %s", (contentid,))
    if not rows:
        return set(), set()
    ctype, showid, cats = rows[0]
    if ctype == "show" and showid is not None:
        show = dbquery("SELECT adcats FROM shows WHERE id = %s", (showid,))
        return adtags(show[0][0]) if show else (set(), set())
    return adtags(cats)


def combinetags(show, block):
    """The show's wanted categories win over the block's; both sets of
    exclusions apply (a block's -beer keeps beer out of every show in it)."""
    return (show[0] or block[0]), (show[1] | block[1])


def describetags(tags):
    want, never = tags
    text = ", ".join(sorted(want)) if want else "all commercials"
    return text + (f" except {', '.join(sorted(never))}" if never else "")


_NOMATCH = set()


def adpool(commercials, tags):
    """The commercials a show or block plays, and whether they may repeat.
    commercials: (id, segment, length, categories); tags: (wanted, excluded).
    Commercials in an excluded category are left out. No wanted categories:
    every other commercial, no repeats. Wanted ones: only commercials sharing
    one of them, repeating when the unused ones run out or don't fit; if no
    commercial has any of them, every (not excluded) commercial instead, with
    a warning once per build."""
    want, never = tags if isinstance(tags, tuple) else (set(tags or ()), set())
    allowed = [c for c in commercials if not catset(c[3]) & never]
    if never and not allowed:
        key = "all-excluded:" + ", ".join(sorted(never))
        if key not in _NOMATCH:
            _NOMATCH.add(key)
            print(f"buildday: WARNING: every commercial is in {', '.join(sorted(never))}, which is excluded: no ads there")
    if not want:
        return allowed, False
    matched = [c for c in allowed if catset(c[3]) & want]
    if not matched:
        key = ", ".join(sorted(want))
        if key not in _NOMATCH:
            _NOMATCH.add(key)
            print(f"buildday: WARNING: no commercials are in {key}"
                  + (f" (that aren't in {', '.join(sorted(never))})" if never else "")
                  + ": playing any commercial there instead")
        return allowed, False
    return matched, True


class AdPicker:
    """Hands out commercials from a pool: each unused one first, at random;
    then, if repeats are allowed, the least-used ones again (never the same
    one twice in a row when there's a choice)."""

    def __init__(self, pool, repeats):
        self.pool, self.repeats = pool, repeats
        self.unused = list(pool)
        self.used = {}

    def pick(self, room, last=None, strict=True):
        ok = (lambda c: c[2] < room) if strict else (lambda c: c[2] <= room)
        fits = [c for c in self.unused if ok(c)]
        if fits:
            c = random.choice(fits)
            self.unused.remove(c)
            self.used[c[0]] = 1
            return c, False
        if not self.repeats:
            return None, False
        fits = [c for c in self.pool if ok(c)]
        fits = [c for c in fits if c[0] != last] or fits
        if not fits:
            return None, False
        least = min(self.used.get(c[0], 0) for c in fits)
        c = random.choice([c for c in fits if self.used.get(c[0], 0) == least])
        self.used[c[0]] = self.used.get(c[0], 0) + 1
        return c, True


# Playlist channels' folder files aren't in the library: each gets a temporary
# negative id for the build, and the lookups below give it plain defaults
# (no crop, the channel's audio language, loudness measured once and kept in
# playlist.CACHE's folder).
_VIRTUAL = {}                 # id -> path
_VIRTUALID = {}               # path -> id


def virtualid(path):
    if path not in _VIRTUALID:
        _VIRTUALID[path] = -(len(_VIRTUALID) + 1)
        _VIRTUAL[_VIRTUALID[path]] = path
    return _VIRTUALID[path]


def getclipinfo(id):
    if id is not None and id < 0:
        return (id, _VIRTUAL.get(id), 0, 0, 0, 0, 0, 0)
    result = dbquery("SELECT id, sourcepath, oset, nr, cropw, croph, cropx, cropy FROM content WHERE id = %s", (id,))
    return result[0]

# ---------------------------------------------------------------------------
# Commercial breaks
# ---------------------------------------------------------------------------
def insertrem(totalsum, bumpid, segtable):
    remainder = round((totalsum - gettablelen(segtable)), 3)
    segtable.append(['bumper', bumpid, '0.000-' + str(remainder)])


def insertcom(segtable, tags=None, tally=None, slotid=None, reserve=0, slotlen=None):
    """Fill the gap between the show and its time slot with commercials.

    There is one break after each show segment; commercials go into the
    breaks in turn until nothing more fits. tags: (wanted, excluded) ad
    categories (see adpool and combinetags): none wanted = any commercial,
    no repeats; otherwise only those, repeating once they run out. tally, if
    given, gets 'ads' and 'repeats' counts. No break follows a part marked
    "join" (an OP or ED running straight into the next part). slotid: the
    content id whose slot length to fill (default: the first part's).
    reserve: seconds at the end of the slot left for something else (a news slot).
    slotlen: the slot's length, when it isn't a content item's (a music half hour).
    segtable is changed in place and also returned.
    """
    if slotlen is None:
        slotlen = gettimeslotlen(slotid if slotid is not None else segtable[0][1])
    remainsum = round(slotlen - reserve - gettablelen(segtable), 3)
    commercials = [(c[0], c[1], getlen(c[1]), c[2] if len(c) > 2 else None) for c in getcoms() if c[1]]
    picker = AdPicker(*adpool(commercials, tags or (set(), set())))
    breaks = [[] for _ in segtable]
    open_ = [brk for seg, brk in zip(segtable, breaks) if not (len(seg) > 3 and seg[3] == "join")]

    added = True
    while added:
        added = False
        for brk in open_:
            pick, repeat = picker.pick(remainsum, brk[-1][1] if brk else None)
            if pick is None:
                break
            brk.append(['com', pick[0], pick[1]])
            remainsum = round(remainsum - pick[2], 3)
            if tally is not None:
                tally["ads"] = tally.get("ads", 0) + 1
                tally["repeats"] = tally.get("repeats", 0) + repeat
            added = True

    newtable = []
    for seg, brk in zip(segtable, breaks):
        newtable.append(seg[:3])
        newtable.extend(brk)
    segtable[:] = newtable
    return segtable

# ---------------------------------------------------------------------------
# Media probing
# ---------------------------------------------------------------------------
_SCAN = {}


# Inverse telecine, for film and animation put on interlaced video by 3:2
# pulldown (most NTSC DVDs of film-based shows): the DVD's pulldown flags are
# applied (repeatfields), the original film frames are put back together from
# the fields (fieldmatch; the odd leftover combed frame deinterlaced), the
# repeated ones dropped (decimate): 23.976 clean frames, spread over 59.94 by
# fps like broadcast film. Deinterlacing such material leaves combing.
# After repeatfields every frame is one 1/29.97 s frame, but its timestamps
# can't be trusted: the frames it builds from the pulldown flags get poor
# ones, and remuxes with a variable frame rate (DuckTales) or labelled 59.94
# (Happy Days) make it worse. So the frames are simply numbered
# (setpts=N*...), then fps=30000/1001 sets the rate decimate is told:
# decimate times its output from the frame rate it's told, not the
# timestamps (told 59.94, the picture ran at double speed). On numbered
# frames fps drops nothing; going by the old timestamps it dropped some
# (about 1 in 10 of Zelda's film frames; most of DuckTales': a few fps).
IVTC = ['repeatfields', 'setpts=N*1001/30000/TB', 'fps=30000/1001', 'fieldmatch=order=auto:combmatch=full',
        'yadif=deint=interlaced', 'decimate']
IVTC_VERSION = 2        # in film clips' keys: when the film filters change, only film clips are cut again
FILM_REPEATS = 0.15     # share of frames with a repeated field that means 3:2 pulldown (it's about 0.4)


def getscan(sourcepath):
    """'i' interlaced video, 'film' film/animation on video by 3:2 pulldown
    (inverse telecine), or 'p' progressive. A file flagged interlaced (VHS
    captures, DVDs) is interlaced unless it turns out to be pulldown; one
    without the flag goes by ffmpeg's idet. Both look at 600 frames from 20%
    of the way in (the opening is often black or a still title card); with
    the pulldown flags applied, pulldown repeats a field in about 2 frames of
    5, true interlaced video doesn't. A progressive file at 50/60 frames a
    second is never pulldown: film in it is whole frames held 2 and 3 times,
    already right for 59.94, which inverse telecine would break (stutter);
    nor is anything that isn't 29.97 (25, 24, 23.976 fps), or a progressive
    file that isn't MPEG-2: only those two can carry pulldown.
    Remembered per file."""
    if sourcepath in _SCAN:
        return _SCAN[sourcepath]
    probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                            'stream=codec_name,field_order,avg_frame_rate,r_frame_rate', '-of', 'default=nw=1',
                            str(sourcepath)], capture_output=True, text=True).stdout
    info = {}
    for line in probe.splitlines():           # TS can list a stream twice: the first wins
        k, _, v = line.partition("=")
        info.setdefault(k.strip(), v.strip())
    flagged = info.get("field_order", "") in ("tt", "bb", "tb", "bt")
    fps = _rate(info.get("avg_frame_rate")) or _rate(info.get("r_frame_rate"))
    at = 0.2 * (gettime(sourcepath) or 0)

    def idet(filters):
        sw = swdecoder(sourcepath)
        result = subprocess.run(['ffmpeg', '-nostdin', *(['-c:v', sw] if sw else []), '-ss', f"{at:.1f}",
                                 '-i', sourcepath, "-filter:v", filters,
                                 "-frames:v", "600", "-an", '-f', "null", "-"], capture_output=True, text=True)
        # ffmpeg can print the summary more than once (a first, empty one when the
        # filters are set up again): the one that counted the most frames is it
        counts = [tuple(int(x) for x in g) for g in re.findall(
            r'Multi frame detection:\s*TFF:\s*(\d+)\s+BFF:\s*(\d+)\s+Progressive:\s*(\d+)\s+'
            r'Undetermined:\s*(\d+)', result.stderr)]
        repeated = [tuple(int(x) for x in g) for g in re.findall(
            r'Repeated Fields:\s*Neither:\s*(\d+)\s+Top:\s*(\d+)\s+Bottom:\s*(\d+)', result.stderr)]
        return (max(counts, key=sum) if counts and max(map(sum, counts)) > 0 else None,
                max(repeated, key=sum) if repeated and max(map(sum, repeated)) > 0 else None)

    # interlaced or progressive: the frames as they are. Repeated fields: with
    # the DVD's pulldown flags applied (repeatfields), which is what shows soft
    # pulldown, but which also weaves progressive frames into combed-looking ones.
    mpeg2 = info.get("codec_name") == "mpeg2video"
    ntsc = not fps or 29.0 <= fps <= 30.1 or (flagged and 59.0 <= fps <= 60.1)   # a remux may label it 59.94
    if not ntsc or not (flagged or mpeg2) or (not flagged and fps >= 40):
        # Pulldown can only be there in 29.97 video that carries it: an MPEG-2
        # file (DVD soft pulldown, its repeat-field flags, which repeatfields
        # applies) or one flagged interlaced (hard pulldown). A progressive
        # H.264/HEVC/AV1/VP9 file (WEB-DL, YouTube, x264 DVD rip), or anything
        # at 25, 24, 23.976 or 50/60 fps, is never pulldown. Checking those
        # anyway took them for film: animation holding a drawing for 2-3 frames
        # reads as repeated fields; and the film filters (since fps=30000/1001
        # was added for Happy Days) drop frames without field flags, so such
        # clips came out with frames missing or no picture at all. (Some MPEG-2
        # remuxes are labelled 59.94 with 29.97 pulldown in them: Happy Days.)
        repeats = 0.0
    else:
        _, rep = idet("repeatfields,idet")
        repeats = (rep[1] + rep[2]) / max(1, sum(rep)) if rep else 0.0
    if repeats >= FILM_REPEATS:
        scan = "film"
    elif flagged:
        scan = "i"
    else:
        m, _ = idet("idet")
        if not m:
            print(f"getscan: no idet result for {sourcepath}; taking it as progressive")
            scan = "p"
        else:
            tff, bff, prog, und = m
            scan = "i" if tff + bff > prog else "p"
    _SCAN[sourcepath] = scan
    return scan


def _rate(text):
    """ffprobe's '60000/1001' as a number, or 0.0."""
    try:
        num, _, den = (text or "").partition("/")
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


_DECODER = {}
GPU_MIN_SECS = 20.0      # shorter clips decode in software: starting the GPU decoder costs more than it saves


def pickdecoder(inputfile):
    """Pick a CUVID decoder for the file's video track, or None for software
    decode. Remembered per file (MediaInfo reads the file, which can be slow)."""
    if inputfile not in _DECODER:
        try:
            _DECODER[inputfile] = _pickdecoder(inputfile)
        except Exception as ex:                       # unreadable: let ffmpeg decode it (or fail) in software
            print(f"pickdecoder: can't read {inputfile} ({ex}); software decoding")
            _DECODER[inputfile] = None
    return _DECODER[inputfile]


def _pickdecoder(inputfile):
    minfo = MediaInfo.parse(inputfile)
    video = next((t for t in minfo.tracks if t.track_type == "Video"), None)
    # NVDEC handles 4:2:0 only (for these codecs on most cards): a 4:4:4 or 4:2:2
    # file sent to it can hang ffmpeg at full CPU instead of failing
    if video is None or (video.chroma_subsampling and str(video.chroma_subsampling) != '4:2:0'):
        return None
    eightbit = str(video.bit_depth) == '8'
    if video.codec_id == 'V_MPEG2' and eightbit:
        return 'mpeg2_cuvid'
    if video.codec_id == 'V_MPEG4/ISO/AVC' and eightbit:
        return 'h264_cuvid'
    if video.codec_id == 'V_MPEGH/ISO/HEVC':
        return 'hevc_cuvid'
    if video.codec_id == 'V_VP9':
        return 'vp9_cuvid'
    return None


def getfps(path):
    """Frame rate of the first video stream as a float (0.0 if unknown)."""
    cmd = ['ffprobe', '-v', 'quiet', '-select_streams', 'v:0',
           '-show_entries', 'stream=r_frame_rate', '-of', 'csv=p=0', str(path)]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout.strip()
    num, _, den = out.partition('/')
    try:
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0

# ---------------------------------------------------------------------------
# Cutting clips and joining day files
# ---------------------------------------------------------------------------
# Every segment comes out as 720x480 at 59.94 full (progressive) frames/s: one
# picture for every field the Pi's composite output sends. The Pi scans each
# field's lines out of whatever frame is showing at the time, so each field
# shows its own moment whichever field comes first. (Woven 29.97 frames need the
# Pi to start each frame on the right field, and it doesn't reliably: the same
# file shudders or not from one run to the next.)
#   interlaced sources: deinterlaced to 59.94, one frame per field, as aired
#   29.97 video: each frame shown for two fields
#   24 fps film: frames held for 3 fields, then 2 (3:2 pulldown, as aired)


# HDR sources (HDR10 / PQ, HLG) are tone mapped to SDR, after scaling down so
# it's cheap: linear light with HDR's reference ("paper") white, 203 nits, as
# SDR white; BT.2020 -> BT.709 colours; the Mobius curve, which leaves
# everything up to white as it is and only rolls off brighter highlights.
TONEMAP = ['zscale=t=linear:npl=203', 'format=gbrpf32le', 'zscale=p=bt709',
           'tonemap=tonemap=mobius:desat=0', 'zscale=t=bt709:m=bt709:r=tv', 'format=yuv420p']
_HDR = {}
_TONEMAP_OK = []


def hdrkind(inputfile):
    """'pq' (HDR10, Dolby Vision base), 'hlg', or None, from the video's tags."""
    if inputfile not in _HDR:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries',
                              'stream=color_transfer:stream_disposition=attached_pic', '-of', 'json',
                              str(inputfile)], capture_output=True, text=True).stdout
        try:
            streams = [s for s in json.loads(out).get("streams", [])
                       if not (s.get("disposition") or {}).get("attached_pic")]
        except ValueError:
            streams = []
        trc = (streams[0].get("color_transfer") or "") if streams else ""
        _HDR[inputfile] = {"smpte2084": "pq", "arib-std-b67": "hlg"}.get(trc)
    return _HDR[inputfile]


def tonemapping():
    """Does this ffmpeg have the filters tone mapping needs (zscale: libzimg)?"""
    if not _TONEMAP_OK:
        out = subprocess.run(['ffmpeg', '-hide_banner', '-filters'], capture_output=True, text=True).stdout
        ok = bool(re.search(r"\szscale\s", out) and re.search(r"\stonemap\s", out))
        if not ok:
            print("buildday: WARNING: this ffmpeg has no zscale/tonemap filters, so HDR sources "
                  "are not tone mapped and will look washed out", flush=True)
        _TONEMAP_OK.append(ok)
    return _TONEMAP_OK[0]


# Composite filter (channels.composite): a small blur of the brightness only,
# on the finished 720x480 frame. Horizontal 1-4-1 / 1-2-1 tames the detail near
# the 3.58 MHz colour carrier that composite TVs see as dot crawl; vertical
# 1-6-1 / 1-2-1 is the usual anti-twitter filter for interlaced screens.
COMPOSITE = {"light": "convolution=0m='1 4 1 6 24 6 1 4 1':0rdiv=1/48",
             "strong": "convolution=0m='1 2 1 2 4 2 1 2 1':0rdiv=1/16"}
_COMPOSITE = {"filter": None, "channel": None, "shows": {}}   # set by buildday; "filter" per clip


def compositefor(contentid):
    """The composite level for one clip: its show's own setting (episodes),
    else the channel's. None = off."""
    chan = _COMPOSITE["channel"]
    if contentid is None:
        return chan
    if contentid not in _COMPOSITE["shows"]:
        own = None
        try:
            row = dbquery("SELECT s.composite FROM content c JOIN shows s ON s.id = c.showid "
                          "WHERE c.id = %s AND c.type = 'show'", (contentid,))
            own = showcomposite(row[0][0]) if row else None
        except (Exception, SystemExit):      # e.g. MariaDB without the column yet
            own = None
        _COMPOSITE["shows"][contentid] = own
    own = _COMPOSITE["shows"][contentid]
    if own is None:
        return chan
    return None if own == "off" else own


def buildfilters(inputfile, cropw, croph, cropx, cropy=0, wide=WIDE_DEFAULT):
    # crop: the picture area cropw x croph, starting cropx from the left and
    # cropy from the top (see addcontent.py autocrop). No crop if cropw is 0.
    # A picture wider than 4:3 is letterboxed, centre cut or squeezed (wide).
    scan = getscan(inputfile)
    deint = IVTC if scan == "film" else ['bwdif=mode=1'] if scan == "i" else []
    geom = videogeometry(inputfile)
    crop = (cropw, croph, cropx, cropy) if cropw and cropw > 0 else None
    if geom:
        fit = widefilters(geom, crop, wide, 720, 480)
    else:
        fit = ([f"crop={cropw}:{croph}:{cropx}:{cropy}"] if crop else []) + ['scale=w=720:h=480']
    # HDR: tone mapped to SDR (BT.709) first, at 720x480
    tm = TONEMAP if hdrkind(inputfile) and tonemapping() else []
    # SD colour: BT.709 (HD) and full-range sources converted to BT.601 studio range
    sd = ['scale=in_color_matrix=auto:out_color_matrix=bt601:in_range=auto:out_range=tv',
          'format=yuv420p', SD_COLOR]
    comp = [_compfilter()] if _compfilter() else []
    # setpts: video starts at exactly 0, like the audio, so clips join frame-exact
    return deint + fit + tm + sd + comp + ['fps=60000/1001', 'setpts=PTS-STARTPTS']


def logofilter(filters, logo, vtrack=0):
    """filter_complex: the clip's filters, then the logo laid over the finished
    720x480 frames from logo['at'] for logo['secs'] seconds, fading in and out."""
    at, secs = logo["at"], logo["secs"]
    fade = min(0.5, secs / 4)
    comp = _compfilter()
    if comp:                              # softened after the logo goes on, so the logo is too
        filters = [f for f in filters if f != comp]
    return (f"[0:v:{vtrack}]{','.join(filters)}[base];"
            f"[1:v]scale={logo['w']}:{logo['h']},format=yuva420p,"
            f"fade=t=in:st={at:.3f}:d={fade:.3f}:alpha=1,"
            f"fade=t=out:st={at + secs - fade:.3f}:d={fade:.3f}:alpha=1[lg];"
            f"[base][lg]overlay=x={logo['x']}:y={logo['y']}:eof_action=pass:"
            f"enable='between(t,{at:.3f},{at + secs:.3f})',format=yuv420p,{SD_COLOR}"
            + (f",{comp}" if comp else "") + "[v]")


_STREAMS = {}


def _streams(inputfile, kind):
    """[(channels or 0, default flag, cover-art flag, language code or None,
    title, commentary/description flag)] for the file's audio ('a') or video
    ('v') streams, in order."""
    key = (inputfile, kind)
    if key not in _STREAMS:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', kind, '-show_entries',
                              'stream=channels:stream_disposition=default,attached_pic,comment,visual_impaired'
                              ':stream_tags=language,title',
                              '-of', 'json', str(inputfile)], capture_output=True, text=True).stdout
        try:
            streams = json.loads(out).get("streams", [])
        except ValueError:
            streams = []
        rows = []
        for st in streams:
            disp, tags = st.get("disposition", {}), {k.lower(): v for k, v in (st.get("tags") or {}).items()}
            title = tags.get("title") or ""
            extra = (int(disp.get("comment", 0)) or int(disp.get("visual_impaired", 0))
                     or bool(re.search(r"comment|descri", title, re.I)))
            rows.append((int(st.get("channels") or 0), int(disp.get("default", 0)), int(disp.get("attached_pic", 0)),
                         langcode(tags.get("language")), title, int(bool(extra))))
        _STREAMS[key] = rows
    return _STREAMS[key]


_AUDIONOTES = set()


def audiopick(inputfile, want=None):
    """(audio stream number, channel count) of the track to air.
    want: '#N' = the Nth audio track; a language ('eng') = that language's
    main track (not commentary or audio description if there's another);
    else, or if the file has no such track, the one flagged default (the
    main track), else the first. (None, 0) if the file has no audio."""
    tracks = _streams(inputfile, "a")
    if not tracks:
        return None, 0
    pick = None
    if want and want.startswith("#"):
        n = int(want[1:]) - 1
        if 0 <= n < len(tracks):
            pick = n
        elif (inputfile, want) not in _AUDIONOTES:
            _AUDIONOTES.add((inputfile, want))
            print(f"mkpart: note: {os.path.basename(inputfile)} has {len(tracks)} audio track(s), no {want}; "
                  f"using its main one")
    elif want:
        same = [i for i, t in enumerate(tracks) if t[3] and langcode(t[3]) == want]
        if same:
            main = [i for i in same if not tracks[i][5]] or same
            pick = next((i for i in main if tracks[i][1]), main[0])
        elif (inputfile, want) not in _AUDIONOTES and len(tracks) > 1:
            _AUDIONOTES.add((inputfile, want))
            have = ", ".join(t[3] or "untagged" for t in tracks)
            print(f"mkpart: note: {os.path.basename(inputfile)} has no {want} audio ({have}); using its main track")
    if pick is None:
        pick = next((i for i, t in enumerate(tracks) if t[1]), 0)
    return pick, tracks[pick][0]


# ---------------------------------------------------------------------------
# Loudness: each file is measured once (EBU R128, as it airs: the chosen track,
# stereo 48 kHz) and gets one steady gain to the channel's target, so shows,
# commercials and bumpers play at the same loudness without pumping.

LOUD_MAX_BOOST = 12.0      # dB: quiet files are raised at most this much (more just raises hiss)
LOUD_MAX_CUT = 30.0        # dB
LOUD_SILENT = -60.0        # LUFS: quieter than this counts as silent (no gain)
LOUD_CEILING = -1.0        # dBTP: a boosted file's peaks are limited to this
LOUD_MEASURE_SECS = 3600   # longest a measurement may take

_LOUD = {}


def loudparts(segments):
    """[(start, end)] of the parts an item plays, from its segments; [] for
    the whole file (no segments, 'autogen', or ones that can't be read)."""
    s = (segments or "").strip()
    if not s or s.lower() == "autogen":
        return []
    parts = []
    for seg in s.split(";"):
        seg = seg.strip().replace(" ", "")
        if not seg:
            continue
        try:
            a, b = seg.split("-")
            a, b = tstofloat(a), tstofloat(b)
        except ValueError:
            return []
        if b > a:
            parts.append((a, b))
    return parts


def loudfileid(path, segments=None):
    """What a stored loudness belongs to: the file's size and date, and the
    parts of it that play (a commercial cut from a long tape is just its own
    30 seconds; new segments mean measuring again)."""
    st = os.stat(path)
    parts = loudparts(segments)
    return f"{st.st_size}:{int(st.st_mtime)}" + (f"|{';'.join(f'{a:.3f}-{b:.3f}' for a, b in parts)}" if parts else "")


def measureloudness(path, track, channels, parts=None):
    """(integrated loudness in LUFS, true peak in dBTP) of one audio track as
    it airs, or (None, None) if it can't be measured. parts: [(start, end)]
    to measure just those, joined as they play; none: the whole file."""
    upmix = "pan=stereo|c0=c0|c1=c0," if channels == 1 else ""
    prep = f"{upmix}aresample=48000,aformat=channel_layouts=stereo"
    meter = "ebur128=peak=true:framelog=verbose"
    if parts:
        cmd = ["ffmpeg", "-hide_banner", "-nostdin"]
        for a, b in parts:
            cmd += ["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", path]
        graph = "".join(f"[{i}:a:{track}]{prep}[p{i}];" for i in range(len(parts)))
        graph += "".join(f"[p{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1,{meter}[out]"
        cmd += ["-filter_complex", graph, "-map", "[out]", "-f", "null", "-"]
    else:
        cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-i", path, "-map", f"0:a:{track}", "-vn", "-sn", "-dn",
               "-af", f"{prep},{meter}", "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=LOUD_MEASURE_SECS)
    except subprocess.TimeoutExpired:
        return None, None
    tail = r.stderr[r.stderr.rfind("Summary:"):] if "Summary:" in r.stderr else ""
    i = re.search(r"\bI:\s*(-?[\d.]+|-inf)\s*LUFS", tail)
    pk = re.search(r"Peak:\s*(-?[\d.]+|-inf)\s*dBFS", tail)
    num = lambda m: None if not m or m.group(1) == "-inf" else float(m.group(1))
    return num(i), num(pk)


def loudnessof(contentid, path, track, channels, redo=False):
    """(LUFS, peak) for an item's file and track: measured once and stored in
    content.loudness (again if the file changes, or with redo)."""
    if contentid is None or track is None:
        return None, None
    if contentid < 0:
        return fileloudness(path, track, channels, redo)
    row = dbquery("SELECT loudness, segments FROM content WHERE id = %s", (contentid,))
    segments = row[0][1] if row else None
    fid = loudfileid(path, segments)
    key = (contentid, fid, track)
    if key in _LOUD and not redo:
        return _LOUD[key]
    stored = {}
    try:
        stored = json.loads(row[0][0]) if row and row[0][0] else {}
    except ValueError:
        stored = {}
    if stored.get("file") != fid:
        stored = {"file": fid, "tracks": {}}
    got = stored.setdefault("tracks", {}).get(str(track))
    if got is None or redo:
        began = time.time()
        got = list(measureloudness(path, track, channels, loudparts(segments)))
        if got[0] is not None or got[1] is not None:
            stored["tracks"][str(track)] = got
            dbexec("UPDATE content SET loudness = %s WHERE id = %s", (json.dumps(stored), contentid))
        took = time.time() - began
        if took > 30:
            print(f"loudness: measuring {os.path.basename(path)} took {took:.0f}s (once per item)")
    _LOUD[key] = (got[0], got[1])
    return _LOUD[key]


_FILELOUD = os.path.join(os.path.dirname(playlist.CACHE), "playlist-loudness.json")


def fileloudness(path, track, channels, redo=False):
    """(LUFS, peak) of a file that isn't in the library (a playlist folder's),
    measured once and kept in a small file next to playlist.CACHE."""
    fid = loudfileid(path, None)
    key = (path, fid, track)
    if key in _LOUD and not redo:
        return _LOUD[key]
    try:
        with open(_FILELOUD) as f:
            stored = json.load(f)
    except (OSError, ValueError):
        stored = {}
    rec = stored.get(path) or {}
    if rec.get("file") != fid:
        rec = {"file": fid, "tracks": {}}
    got = rec["tracks"].get(str(track))
    if got is None or redo:
        got = list(measureloudness(path, track, channels, None))
        if got[0] is not None or got[1] is not None:
            rec["tracks"][str(track)] = got
            stored[path] = rec
            try:
                os.makedirs(os.path.dirname(_FILELOUD), exist_ok=True)
                tmp = f"{_FILELOUD}.{os.getpid()}"
                with open(tmp, "w") as f:
                    json.dump(stored, f)
                os.replace(tmp, _FILELOUD)
            except OSError:
                pass
    _LOUD[key] = (got[0], got[1])
    return _LOUD[key]


def gainfor(channel, contentid, path, track, channels):
    """(gain in dB, limit peaks?) for an item on a channel: to the channel's
    loudness target (default LOUD_TARGET, or 'off'), plus the item's own
    adjustment (content.gainadj)."""
    ch = getchannel(channel) if channel is not None else None
    try:
        target = loudtarget((ch or {}).get("loudtarget"))
    except ValueError:
        target = None
    adj = 0.0
    row = dbquery("SELECT gainadj FROM content WHERE id = %s", (contentid,)) if contentid is not None else []
    if row and row[0][0]:
        adj = float(row[0][0])
    gain, peak = 0.0, None
    if target != "off" and track is not None:
        lufs, peak = loudnessof(contentid, path, track, channels)
        if lufs is not None and lufs > LOUD_SILENT:
            gain = max(-LOUD_MAX_CUT, min(LOUD_MAX_BOOST, (float(target) if target else LOUD_TARGET) - lufs))
    gain += adj
    limit = gain > 0 and (peak is None or peak + gain > LOUD_CEILING)
    return round(gain, 1), limit


def gainfilter(gain):
    """The audio filters for (gain, limit): '' when there's nothing to do."""
    if not gain or (not gain[0] and not gain[1]):
        return ""
    db, limit = gain
    f = f"volume={db:.1f}dB," if db else ""
    if limit:
        f += f"alimiter=limit={10 ** (LOUD_CEILING / 20):.4f}:level=0:attack=5:release=50,"
    return f


_ALANG = {}


def audiochoice(channel, contentid):
    """The audio choice for an item on a channel: the item's own, else its
    show's, else the channel's preferred language; None for no preference."""
    key = (channel, contentid)
    if key not in _ALANG:
        pref = None
        row = dbquery("SELECT type, showid, audiolang FROM content WHERE id = %s", (contentid,))
        if row:
            ctype, showid, own = row[0]
            pref = own or None
            if not pref and ctype == "show" and showid is not None:
                sh = dbquery("SELECT audiolang FROM shows WHERE id = %s", (showid,))
                pref = (sh[0][0] if sh else None) or None
        if not pref and channel is not None:
            ch = getchannel(channel)
            pref = (ch or {}).get("audiolang") or None
        _ALANG[key] = pref
    return _ALANG[key]


def videopick(inputfile):
    """Video stream number of the picture: the default-flagged one, else the
    first, never embedded cover art."""
    vids = _streams(inputfile, "v")
    real_ = [i for i, t in enumerate(vids) if not t[2]] or list(range(len(vids))) or [0]
    return next((i for i in real_ if vids[i][1]), real_[0]) if vids else 0


# Each clip's video is encoded once, to what airs: mkstream copies it into the
# day file untouched. Every clip uses the same settings, starts on a key frame
# and has no B-frames, so the copies join cleanly. "h264_nvenc" (GPU) or
# "libx264" (CPU: a little smaller for the same quality, much slower).
VIDEO_ENCODER = os.environ.get("LINEARTV_VIDEO_ENCODER", "h264_nvenc")
CPU_ENCODER = "libx264"       # used for a clip when the GPU encoder can't start
VIDEO_ENC = {
    "h264_nvenc": ['-c:v', 'h264_nvenc', '-preset', 'slow', '-profile:v', 'high', '-rc', 'vbr', '-cq', '19',
                   '-b:v', '0', '-g', '20', '-bf', '0', '-pix_fmt', 'yuv420p'],
    "libx264": ['-c:v', 'libx264', '-preset', 'medium', '-profile:v', 'high', '-crf', '18',
                '-g', '20', '-bf', '0', '-pix_fmt', 'yuv420p'],
}

# Every clip is SD NTSC colour (SMPTE 170M, as BT.601), whatever its source: HD
# sources are converted from BT.709, and every clip carries the same tags, so
# the clips in a day file match and players don't set the picture up again at
# each join (mpv: "VO: [gpu] 720x480 => 720x540" mid-stream).
SD_COLOR = "setparams=colorspace=smpte170m:color_primaries=smpte170m:color_trc=smpte170m:range=tv"
SD_COLOR_TAGS = ['-colorspace', 'smpte170m', '-color_primaries', 'smpte170m', '-color_trc', 'smpte170m',
                 '-color_range', 'tv']

# A clip's ffmpeg is stopped only when it stops making progress (no new
# frame for MKPART_STALL seconds: stuck, e.g. in the GPU decoder), not for
# being slow: a 4K source can take several times its length and still be
# working. MKPART_RATIO x its length (at least MKPART_MIN_SECS) is a last
# safety limit.
MKPART_STALL = 180
MKPART_MIN_SECS = 600
MKPART_RATIO = 20

# Clips cut side by side in a build, and of those how many decode on the GPU
# at once (its memory is shared with the desktop).
def _envint(name, default):
    try:
        return max(1, int(os.environ.get(name) or default))
    except ValueError:
        return default


BUILD_WORKERS = _envint("LINEARTV_BUILD_WORKERS", 3)
GPU_JOBS = _envint("LINEARTV_GPU_JOBS", 1)


class _Slots:
    """GPU decoding slots: how many clips decode on the GPU at once."""
    def __init__(self, n):
        self.n, self.held, self.cond = n, 0, threading.Condition()

    def acquire(self, blocking=True):
        with self.cond:
            while self.held >= self.n:
                if not blocking:
                    return False
                self.cond.wait()
            self.held += 1
            return True

    def release(self):
        with self.cond:
            self.held -= 1
            self.cond.notify_all()

    def busy(self):
        return self.held >= self.n


_GPUSEM = _Slots(GPU_JOBS)
_TL = threading.local()       # per clip being cut: its composite filter


_BIG = {}


def _bigframes(inputfile):
    """Is the file's video bigger than HD (e.g. 4K)? Remembered per file."""
    if inputfile not in _BIG:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                              'stream=width,height', '-of', 'csv=p=0', str(inputfile)],
                             capture_output=True, text=True).stdout.strip().split("\n")[0]
        try:
            w, h = (int(x) for x in out.split(",")[:2])
            _BIG[inputfile] = w * h > 1920 * 1088
        except ValueError:
            _BIG[inputfile] = False
    return _BIG[inputfile]


def _compfilter():
    return _TL.__dict__["comp"] if "comp" in _TL.__dict__ else _COMPOSITE["filter"]


def _runffmpeg(cmd, stall=MKPART_STALL, cap=None):
    """Run ffmpeg, watching its progress. Returns (returncode, stderr, why
    stopped: None, 'stalled' or 'cap')."""
    cmd = cmd[:1] + ['-progress', 'pipe:1', '-nostats'] + cmd[1:]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            text=True, errors="replace")
    state = {"at": time.monotonic(), "mark": None}
    err = []

    def readout():
        for line in proc.stdout:
            if line.startswith(("frame=", "out_time_us=")):
                if line != state["mark"] and not line.startswith("frame=0\n"):
                    state["mark"], state["at"] = line, time.monotonic()

    def readerr():
        for line in proc.stderr:
            err.append(line)
            if len(err) > 400:
                del err[:200]
    threads = [threading.Thread(target=readout, daemon=True), threading.Thread(target=readerr, daemon=True)]
    for t in threads:
        t.start()
    started, why = time.monotonic(), None
    while proc.poll() is None:
        time.sleep(0.5)
        now = time.monotonic()
        if now - state["at"] > stall:
            why = "stalled"
        elif cap and now - started > cap:
            why = "cap"
        if why:
            proc.kill()
            proc.wait()
            break
    for t in threads:
        t.join(timeout=5)
    return proc.returncode, "".join(err), why


def mkpart(inputfile, outputfile, starttime, endtime, offset, nr, cropw, croph, cropx, cropy=0, logo=None,
           wide=WIDE_DEFAULT, audio=None, gain=None):
    offset = tstofloat(offset or 0)
    start = max(tstofloat(starttime) + offset, 0.0)
    end = tstofloat(endtime) + offset
    # Every clip is an exact whole number of 59.94 frames, with the audio
    # padded/trimmed to exactly the same length. Otherwise each clip would be
    # off by part of a frame, and over hundreds of clips a day the schedule
    # would drift by tens of seconds.
    frames = max(1, round((end - start) / FRAME))
    samples = round(frames * FRAME * 48000)

    filters = buildfilters(inputfile, cropw, croph, cropx, cropy, wide)
    # A source that runs out a little before the segment's end: its last frame
    # is held (up to PAD_SECS), as the audio is padded with silence, so the
    # clip still comes out exactly `frames` long and its length is known
    # before it's cut (see _predictlen).
    filters = filters + [f"tpad=stop_mode=clone:stop_duration={PAD_SECS}"]
    track, channels = audiopick(inputfile, audio)
    vtrack = videopick(inputfile)
    # Mono: copy it to both sides at full level. (-ac 2 would make the same
    # stereo but 3 dB quieter, so mono material would play quieter than
    # stereo once the Pi mixes back to mono.)
    upmix = "pan=stereo|c0=c0|c1=c0," if channels == 1 else ""
    upmix += gainfilter(gain)            # loudness: one steady gain for the whole file

    # Film (inverse telecine) decodes on the CPU: the GPU decoders drop the
    # DVD's soft-pulldown flags, so repeatfields can't restore those fields,
    # decimate's frame count runs short and the picture plays up to ~9% fast,
    # drifting seconds ahead of the sound. SD MPEG-2 is cheap on the CPU.
    decoder = (pickdecoder(inputfile)
               if end - start >= GPU_MIN_SECS and getscan(inputfile) != "film" else None)
    began = time.time()
    attempts = [(decoder, VIDEO_ENCODER)] if decoder else []
    attempts.append((None, VIDEO_ENCODER))
    i = 0
    while i < len(attempts):
        dec, enc = attempts[i]
        if dec:
            # GPU decoding GPU_JOBS at a time. A clip that finds the GPU busy
            # decodes on the CPU instead of waiting (same picture), unless its
            # frames are bigger than HD: those are too slow on the CPU, so it waits.
            if not _GPUSEM.acquire(blocking=False):
                if not _bigframes(inputfile):
                    i += 1                    # straight to the software attempt
                    continue
                _GPUSEM.acquire()
            try:
                ok = _mkpart(inputfile, outputfile, start, end, frames, samples, filters, track, vtrack, upmix,
                             logo, dec, enc)
            finally:
                _GPUSEM.release()
        else:
            ok = _mkpart(inputfile, outputfile, start, end, frames, samples, filters, track, vtrack, upmix, logo,
                         dec, enc)
        if ok is True:
            took = time.time() - began
            if took > max(15.0, 2.0 * (end - start)):        # unusually slow: say so, to find out why
                print(f"mkpart: note: {end - start:.1f}s clip of {os.path.basename(inputfile)} took {took:.0f}s")
            return True
        if ok == "encoder" and enc != CPU_ENCODER:
            # the GPU's encoder couldn't start (its memory full, say): software
            # decoding wouldn't help, so this clip is encoded on the CPU instead
            print(f"mkpart: WARNING: the GPU encoder ({enc}) couldn't start for {os.path.basename(inputfile)}; "
                  f"encoding this clip on the CPU ({CPU_ENCODER})", flush=True)
            attempts = attempts[:i + 1] + [(None, CPU_ENCODER)]
        elif dec:
            print(f"mkpart: WARNING: GPU decoding ({dec}) failed for {inputfile}; trying again with software decoding")
        i += 1
    return False


# --- scrambling (channels.scramble) ------------------------------------------
# A scrambled channel looks like an old premium cable channel on a TV without
# its box: with the sync suppressed the set can't find where each line starts,
# so the picture tears into sliding diagonal bands with the blanking interval
# showing as a bright bar, rolls, and loses colour (the colour burst is missed),
# which flashes back at wrong hues. The sound is a muffled murmur under the
# buzz of the scrambling signal. The tearing is a precomputed map (x and y
# source coordinates per pixel, a 40 s loop, made once) applied with remap.
SCRAMBLE_SECS = 40
SCRAMBLE_STRIPW = 38           # the blanking interval, past the right edge of each line:
# its brightness across the strip (luma): up from the picture into a soft
# bright bar, a slow sag, then down into the dark sync strip and back up a
# little, as a set showing the blanking it should have hidden draws it
SCRAMBLE_PROFILE = ([90, 120, 150, 172, 186, 194] + [198 - k for k in range(18)]
                    + [160, 120, 80, 50, 34, 28, 26, 28, 34, 44, 56, 70, 80, 88])
SCRAMBLE_SMEAR = "convolution=0m='0 0 0 0 0 0 0 0 0 0 1 2 3 2 1 0 0 0 0 0 0 0 0 0 0':0rdiv=1/9"
SCRAMBLE_VERSION = 1
_SCRAMBLE = {"style": None}     # set by buildday for the channel it builds
# colour mostly off; brief locks at a drifting wrong hue (pseudo-random in t)
SCRAMBLE_HUE = ("hue=h='t*37+120*sin(t*0.31)':"
                "s='if(gt(sin(t*1.7)*sin(t*2.9+1)*sin(t*0.61+2),0.4),0.35+0.55*abs(sin(t*23)),0.03)'")
SCRAMBLE_AUDIO_BUZZ = "0.04*sgn(sin(2*PI*59.94*t))*(0.6+0.4*sin(2*PI*0.3*t))"
SCRAMBLE_AUDIO = ("aformat=channel_layouts=stereo,pan=stereo|c0=0.5*c0+0.5*c1|c1=0.5*c0+0.5*c1,"
                  "lowpass=f=600,lowpass=f=600,lowpass=f=600,volume=2.5,"
                  f"aeval='val(0)+{SCRAMBLE_AUDIO_BUZZ}|val(1)+{SCRAMBLE_AUDIO_BUZZ}',"
                  "lowpass=f=900,highpass=f=40")


def scramblemaps():
    """The tear maps (x, y) and the blanking strip, made the first time a
    scrambled channel is built."""
    d = os.path.join(MEDIA_ROOT, "scramble")
    xmap, ymap = (os.path.join(d, f"{k}map-v{SCRAMBLE_VERSION}.mkv") for k in "xy")
    strip = os.path.join(d, f"blanking-{len(SCRAMBLE_PROFILE)}-{sum(SCRAMBLE_PROFILE)}.png")
    if not os.path.exists(strip):
        os.makedirs(d, exist_ok=True)
        tmp = f"{strip}.{os.getpid()}.png"
        with open(tmp + ".raw", "wb") as f:
            f.write(bytes(SCRAMBLE_PROFILE) * 480)
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'gray', '-s',
                        f"{len(SCRAMBLE_PROFILE)}x480", '-i', tmp + ".raw", tmp], check=True)
        os.remove(tmp + ".raw")
        os.replace(tmp, strip)
    if os.path.exists(xmap) and os.path.exists(ymap):
        return xmap, ymap, strip
    os.makedirs(d, exist_ok=True)
    print("buildday: making the scrambling maps (once)", flush=True)
    W, H = 720, 480
    SW = W + SCRAMBLE_STRIPW
    fps = 60000 / 1001
    frames = int(SCRAMBLE_SECS * fps)
    rows = [b"".join(((x + k) % SW).to_bytes(2, "little") for x in range(W)) for k in range(SW)]
    yrows = [v.to_bytes(2, "little") * W for v in range(H)]
    rnd = random.Random(1984)
    tmp = {k: v + f".{os.getpid()}.mkv" for k, v in (("x", xmap), ("y", ymap))}
    enc = {k: subprocess.Popen(['ffmpeg', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'gray16le',
                                '-s', f"{W}x{H}", '-r', '60000/1001', '-i', '-', '-c:v', 'ffv1', tmp[k]],
                               stdin=subprocess.PIPE) for k in "xy"}
    for n in range(frames):
        t = n / fps
        slope = 1.6 + 0.5 * math.sin(t * 0.9)            # each line starts a little later: diagonal tear
        roll = int(H * ((t * 0.12) % 1.0))               # the picture slowly rolling
        enc["x"].stdin.write(b"".join(
            rows[int(slope * y + 160 * t + 22 * math.sin(2 * math.pi * (y / 140 + t * 0.8))
                     + rnd.gauss(0, 2.5)) % SW] for y in range(H)))
        enc["y"].stdin.write(b"".join(yrows[(y + roll) % H] for y in range(H)))
    for k in "xy":
        enc[k].stdin.close()
        if enc[k].wait() != 0:
            raise RuntimeError("scramblemaps: ffmpeg failed making the maps")
    os.replace(tmp["x"], xmap)
    os.replace(tmp["y"], ymap)
    return xmap, ymap, strip


def scramblevideo(frames):
    """The filtergraph tail that scrambles the finished 720x480 picture; its
    input is the chain before it, its output the scrambled picture, ended
    after `frames` (in the graph: with -frames:v ffmpeg stopped the clip
    while the sound was still ~45 ms behind, so it came out short)."""
    xmap, ymap, strip = scramblemaps()
    at = random.uniform(0, SCRAMBLE_SECS - 1)            # each clip starts somewhere new in the loop
    sw = 720 + SCRAMBLE_STRIPW

    def movie(path):
        return (f"movie=filename='{path}':loop=0:seek_point={at:.2f},"
                "setpts=N/(60000/1001)/TB")
    return (f"{SCRAMBLE_HUE},eq=contrast=0.85:brightness=0.08,"
            f"pad={sw}:480:0:0:color=black[scrp];"
            f"movie=filename='{strip}',format=yuv420p[scrb];"
            f"[scrp][scrb]overlay=x=720:y=0:eof_action=repeat[scr];"   # the blanking strip, held
            f"{movie(xmap)}[scrx];{movie(ymap)}[scry];"
            f"[scr][scrx][scry]remap=fill=black,format=yuv420p,"
            f"{SCRAMBLE_SMEAR},{SD_COLOR},trim=end_frame={frames}")   # edges smeared a little sideways


_DEEP = {}


def deepcolor(inputfile):
    """Is the file's video more than 8 bits (10-bit HEVC, HDR...)? Remembered per file."""
    if inputfile not in _DEEP:
        fmt = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                              'stream=pix_fmt', '-of', 'csv=p=0', str(inputfile)],
                             capture_output=True, text=True).stdout.strip()
        _DEEP[inputfile] = bool(re.search(r"(p010|p016|1[0246](le|be))", fmt))
    return _DEEP[inputfile]


# ffmpeg's words when the GPU encoder couldn't be opened at all (out of GPU
# memory, no free encoder session, no GPU): the clip itself is fine
NVENC_FAILED = ("CreateInputBuffer failed", "OpenEncodeSessionEx failed", "No capable devices found",
                "Cannot load libnvidia-encode", "Cannot load libcuda", "Cannot init CUDA", "nvEncodeAPI")


def _encoderfailed(enc, stderr):
    return enc.endswith("_nvenc") and any(w in stderr for w in NVENC_FAILED)


def _mkpart(inputfile, outputfile, start, end, frames, samples, filters, track, vtrack, upmix, logo, decoder,
            encoder=None):
    """Returns True, False, or "encoder" when the (GPU) encoder couldn't start."""
    encoder = encoder or VIDEO_ENCODER
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y']
    if not decoder:
        sw = swdecoder(inputfile)
        if sw is False:
            print(f"mkpart FAILED for {inputfile}: its video is AV1, and this ffmpeg has no software AV1 decoder "
                  f"(libdav1d or libaom-av1), so no picture would come out")
            return False
        if sw:
            cmd += ['-c:v', sw]
    if decoder:
        cmd += ['-hwaccel', 'cuda', '-c:v', decoder]
        if deepcolor(inputfile):
            # 10-bit frames come from the GPU decoder as p010, which jellyfin-ffmpeg's
            # colour conversion (scale with in_color_matrix/in_range) reads ~64x too
            # dark: the picture almost black. As the CPU decoder's format, they're fine.
            filters = ['format=yuv420p10le'] + filters
    # exact seek: output starts at `start` (for .ts/.mpg sources by a trim, as
    # their fast seek alone can land a few frames off)
    seek, vtrim, atrim = seekargs(inputfile, start)
    if vtrim:
        filters = [vtrim] + filters
    cmd += seek + ['-i', inputfile]
    scramble = _SCRAMBLE["style"] == "sync"
    if logo:
        # the logo image as a second input, repeated as video at the same rate
        graph = logofilter(filters, logo, vtrack)
        if scramble:                       # after the logo goes on, so it's scrambled too
            graph = graph[:-len("[v]")] + "," + scramblevideo(frames) + "[v]"
        cmd += ['-loop', '1', '-framerate', '60000/1001', '-i', logo["path"],
                '-filter_complex', graph, '-map', '[v]']
    else:
        vf = ','.join(filters) + ("," + scramblevideo(frames) if scramble else "")
        cmd += ['-map', f'0:v:{vtrack}', '-vf', vf]
    if track is not None:
        cmd += ['-map', f'0:a:{track}']
    cmd += [] if scramble else ['-frames:v', str(frames)]     # scrambled: ended by trim in the graph
    cmd += [
        '-af', (atrim + "," if atrim else "") + f"{upmix}aresample=48000," + (SCRAMBLE_AUDIO + "," if scramble else "")
               + f"apad,atrim=end_sample={samples},asetpts=PTS-STARTPTS",
        *VIDEO_ENC[encoder], *SD_COLOR_TAGS,
        '-c:a', 's302m', '-ac', '2', '-strict', '-2',     # PCM: see mkstream
        '-aspect', ar, '-muxdelay', '0', '-muxpreload', '0',
        outputfile,
    ]
    os.makedirs(os.path.dirname(outputfile), exist_ok=True)
    print(" ".join(cmd), flush=True)
    # Stuck (no new frame for MKPART_STALL s, e.g. in the GPU decoder) is
    # stopped so the day's build carries on; merely slow is left to finish.
    limit = max(MKPART_MIN_SECS, MKPART_RATIO * (end - start))
    code, stderr, why = _runffmpeg(cmd, MKPART_STALL, limit)
    if why == "stalled":
        print(f"mkpart: ffmpeg made no progress for {MKPART_STALL}s on a {end - start:.1f}s clip of {inputfile}; "
              f"stopped it")
        return False
    if why == "cap":
        print(f"mkpart: ffmpeg took over {limit:.0f}s for a {end - start:.1f}s clip of {inputfile}; stopped it")
        return False
    if code != 0:
        print("mkpart FAILED for", inputfile)
        print("\n".join(stderr.splitlines()[-20:]))
        return "encoder" if _encoderfailed(encoder, stderr) else False
    # ffmpeg can finish "successfully" with no picture (a video decoder that
    # can't decode it, the audio going through): the frames are counted
    got = countframes(outputfile)
    if not got:
        print(f"mkpart FAILED for {inputfile}: the clip came out with no video frames")
        print("\n".join(l for l in stderr.splitlines()[-12:] if l.strip()))
        return False
    try:
        short = end - start > float(gettime(inputfile)) - start + PAD_SECS / 2   # the source itself ends early
    except (TypeError, ValueError):
        short = True
    if got != frames and not short:
        print(f"mkpart FAILED for {inputfile}: the clip came out {got} frames, not {frames}")
        return False
    return True


# Clips made from nothing (segtable rows with no content id): black with
# silence, snow with hiss (a channel off the air), colour bars with 1 kHz tone.
GEN_KINDS = ("black", "snow", "bars")
# snow doesn't compress: capped so the stream stays well within a box's network
SNOW_MAXRATE = "6M"
GEN_VERSION = 1          # bump when the snow or bars recipe changes (cached clips are made again)


def _gensources(kind, secs):
    """The lavfi video and audio sources and the video filter for a made clip."""
    if kind == "snow":
        # black-and-white noise on grey, made at a third of the width and half
        # the height and stretched: coarse enough grain to survive the bitrate
        # cap, smeared sideways as on a set with no station tuned in
        return (f"color=c=0x787878:s=240x240:r=60000/1001:d={secs:.3f}",
                "anoisesrc=color=white:amplitude=0.12:sample_rate=48000",
                "noise=c0s=100:c0f=t+u,eq=contrast=1.4,scale=720:480:flags=bilinear,")
    if kind == "bars":
        return (f"smptebars=s=720x480:r=60000/1001:d={secs:.3f}",
                "sine=frequency=1000:sample_rate=48000", "")      # 1 kHz at -18 dBFS
    return (f"color=c=black:s=720x480:r=60000/1001:d={secs:.3f}",
            "anullsrc=channel_layout=stereo:sample_rate=48000", "")


def mkblack(outputfile, length, encoder=None, kind="black"):
    """A clip of black with silence (or snow with hiss, or colour bars and
    tone: kind, see GEN_KINDS), `length` seconds (whole frames), in the same
    format as every other clip (720x480 59.94, PCM stereo 48 kHz)."""
    encoder = encoder or VIDEO_ENCODER
    frames = max(1, round(length / FRAME))
    samples = round(frames * FRAME * 48000)
    vsrc, asrc, vpre = _gensources(kind, frames * FRAME + 1)
    cap = ['-maxrate', SNOW_MAXRATE, '-bufsize', SNOW_MAXRATE] if kind == "snow" else []
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y',
           '-f', 'lavfi', '-i', vsrc,
           '-f', 'lavfi', '-i', asrc,
           '-map', '0:v', '-map', '1:a',
           '-vf', f'{vpre}format=yuv420p,{SD_COLOR},setpts=PTS-STARTPTS', '-frames:v', str(frames),
           '-af', f"aformat=channel_layouts=stereo,atrim=end_sample={samples},asetpts=PTS-STARTPTS",
           *VIDEO_ENC[encoder], *cap, *SD_COLOR_TAGS,
           '-c:a', 's302m', '-ac', '2', '-strict', '-2',
           '-aspect', ar, '-muxdelay', '0', '-muxpreload', '0', outputfile]
    os.makedirs(os.path.dirname(outputfile), exist_ok=True)
    print(" ".join(cmd), flush=True)
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                timeout=MKPART_MIN_SECS)
    except subprocess.TimeoutExpired:
        print(f"mkblack: ffmpeg took too long for {length:.2f}s of {kind}; stopped it")
        return False
    if result.returncode != 0:
        print("mkblack FAILED")
        print("\n".join(result.stderr.splitlines()[-20:]))
        if encoder != CPU_ENCODER and _encoderfailed(encoder, result.stderr):
            print(f"mkblack: the GPU encoder couldn't start; making it on the CPU ({CPU_ENCODER})", flush=True)
            return mkblack(outputfile, length, CPU_ENCODER, kind)
        return False
    return True


_WIDE = {}            # content id -> how its pictures wider than 4:3 are fitted (per build)


# Playlist channels keep their encoded clips between builds (chNNN/cache):
# the same clips air every day, so a build hard-links the ones it has instead
# of encoding them again. A clip's name there is a hash of everything that
# shapes its encode, so a change to any of it makes a new one; ones unused
# for CLIPCACHE_DAYS are deleted at the end of each build.
CLIPCACHE_DAYS = 7
# Bumped whenever a change alters how clips come out: clips kept from before
# (clip caches, a resumed build's leftovers) are then cut again.
#   2: a source ending early has its last frame held (tpad), so every clip is exactly its length
#   3: progressive non-MPEG-2 sources are no longer taken for film (they lost frames or their picture)
CLIPCACHE_VERSION = 3
_CLIPCACHE = {"dir": None, "hits": 0, "made": 0, "used": set()}
_LOOPINFO = {}        # channel -> (loop.json's identity, its length): the streamer's


def clipcachekey(seg, key, clipinfo, wide):
    import hashlib
    path = clipinfo[1]
    try:
        st = os.stat(path)
        ident = (path, st.st_size, int(st.st_mtime))
    except OSError:
        return None
    what = (CLIPCACHE_VERSION, VIDEO_ENCODER, ident, key[1:], tuple(clipinfo[2:8]), wide, _SCRAMBLE["style"],
            SD_COLOR, tuple(SD_COLOR_TAGS))
    return hashlib.sha1(repr(what).encode()).hexdigest()


def pruneclipcache(cachedir, days=CLIPCACHE_DAYS, keep=None):
    """Delete cached clips not used for `days` (and stale temporary names);
    with keep (the cached files a playlist loop uses), every other one."""
    cutoff = time.time() - days * 86400
    gone = 0
    for f in glob.glob(os.path.join(cachedir, "*")):
        try:
            if f.endswith(".part") or (f not in keep if keep is not None else os.stat(f).st_mtime < cutoff):
                os.remove(f)
                gone += 1
        except OSError:
            pass
    return gone


# Commercials, bumpers, the test card, OPs/EDs and black air over and over,
# on every day and channel: once cut, a clip of one is kept in the shared
# clip cache (MEDIA_ROOT/cache) under a hash of everything that shapes it
# (source, segment, audio, gain, composite filter, encoder...), and later
# builds hard-link it instead of encoding it again. Clips with the channel
# logo aren't kept (it's placed per airing). Unused for SHARED_CACHE_DAYS,
# a clip is deleted.
SHARED_TYPES = ("commercial", "bumper", "testcard", "op", "ed", "black", "music", "snow", "bars", "signoff",
                "signon")
SHARED_CACHE_DAYS = 14
_SHARED = {"hits": 0, "made": 0}


def sharedcachedir():
    return MEDIA_ROOT + "/cache"


def _blackcachekey(key):
    import hashlib
    return hashlib.sha1(repr((CLIPCACHE_VERSION, VIDEO_ENCODER, key, SD_COLOR, tuple(SD_COLOR_TAGS))).encode()).hexdigest()


def _linkclip(src, dst):
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)        # another filesystem, or no hard links


def mkclips(channel, day, timeslot, segtable, reuse=None, logos=None):
    """Cut every entry of segtable into chNNN/temp/DAY-TIMESLOT-segment-NNNN.ts.

    timeslot should be zero-padded (e.g. '0600') so the segments sort in
    time order when mkstream joins them. Returns the files it made, in
    segtable order; measure them with madelen.

    reuse (a dict, kept for one day's build) remembers each clip cut so far
    by (content id, segment). A clip needed again is hard-linked to the first
    cut instead of being decoded and encoded again: instant, and no extra space.
    A clip left by an earlier build of the day (resume), or in a clip cache
    (the playlist's own, or the shared one), is linked the same way.

    What's left is cut BUILD_WORKERS at a time. During a day's build (see
    _DayPipe) the clips go to the day's queue and this returns at once, with
    each clip's length predicted (every clip is a whole number of frames,
    known beforehand), so the build plans on while earlier clips are cut;
    a clip whose length can't be known (its segment reaching the end of its
    file) is waited for.

    logos: {index in segtable: logo dict (see logogeometry, plus 'at')} for
    the clips that get the channel logo.
    """
    import contextlib
    logos = logos or {}
    pipe = _PIPE if _PIPE.active else None
    lock = pipe.cond if pipe else contextlib.nullcontext()
    queued = pipe.queued if pipe else {}
    done = [None] * len(segtable)        # each entry's file, once it's there (or queued)
    jobs = []

    for clipnum, seg in enumerate(segtable):
        outputfile = (MEDIA_ROOT + "/ch" + chanstr(channel) + "/temp/" + day + "-"
                      + str(timeslot) + "-segment-" + str(clipnum).zfill(4) + ".ts")
        black = seg[0] in GEN_KINDS                # made from nothing: no source file
        logo = None if black else logos.get(clipnum)
        if black:
            key = (seg[0], seg[2].replace(" ", ""))
            if seg[0] != "black":
                key += (("gen", GEN_VERSION),)      # made again when the snow or bars change
            recipe = resumekey(key)
            clipinfo = sourcepath = None
            present = True
            ck = _blackcachekey(key)
        else:
            audio = audiochoice(channel, seg[1])
            gain = None
            src = getclipinfo(seg[1])
            if src and src[1] and os.path.isfile(src[1]):
                track, nch = audiopick(src[1], audio)
                try:
                    gain = gainfor(channel, seg[1], src[1], track, nch)
                except Exception as ex:          # never lose a clip over loudness
                    print(f"loudness: WARNING: {seg[0]} #{seg[1]}: {ex}; no gain")
            comp = compositefor(seg[1])
            key = (seg[1], seg[2].replace(" ", ""),
                   (logo["path"], logo["at"], logo["w"], logo["x"], logo["y"], logo["secs"]) if logo else None,
                   audio, gain, comp)
            if src and src[1] and os.path.isfile(src[1]) and getscan(src[1]) == "film":
                key = key + (("film", IVTC_VERSION),)          # film clips are cut again when IVTC changes
            if src and src[1] and os.path.isfile(src[1]) and seekstart(src[1]) is not None:
                key = key + (("exactseek", EXACTSEEK_VERSION),)   # .ts/.mpg: cut again with the exact seek
            clipinfo = getclipinfo(seg[1])
            sourcepath = clipinfo[1] if clipinfo else None
            present = bool(sourcepath) and os.path.isfile(sourcepath)
            if present and seg[1] not in _WIDE:
                _WIDE[seg[1]] = widemode(seg[1])
            ck = clipcachekey(seg, key, clipinfo, _WIDE[seg[1]]) if present else None
            recipe = resumekey(("clip", ck)) if present else None
        job = None
        if present:
            job = {"clipnum": clipnum, "seg": seg, "outputfile": outputfile, "key": key, "recipe": recipe,
                   "black": black, "dups": []}
            if not black:
                job.update(sourcepath=sourcepath, clipinfo=clipinfo, logo=logo, wide=_WIDE[seg[1]], audio=audio,
                           gain=gain, compfilter=COMPOSITE.get(comp))
            if pipe or _PLAN["active"]:
                job["predicted"] = _predictlen(job)
        if _PLAN["active"]:
            # planning only (see planday): note what this clip would be, cut nothing
            # (unless its length can't be known without cutting it)
            if job is None:
                continue
            length = job["predicted"]
            if length is None:
                length = cliplen(outputfile) if _cutjob(job) else 0.0
            _PLAN["jobs"][os.path.basename(outputfile)] = job
            _PLAN["len"][outputfile] = length
            done[clipnum] = outputfile
            continue
        with lock:
            if resumed(outputfile, recipe):          # left by an earlier build of this day
                done[clipnum] = outputfile
                if reuse is not None:
                    reuse.setdefault(key, outputfile)
                continue
            if reuse is not None and key in reuse and os.path.exists(reuse[key]):
                _linkclip(reuse[key], outputfile)    # already cut in this build
                done[clipnum] = outputfile
                keepkey(outputfile, recipe)
                reuse["_count"] = reuse.get("_count", 0) + 1
                continue
            if key in queued:                        # the same clip, waiting to be cut
                first = queued[key]
                first["dups"].append((clipnum, outputfile, recipe))
                if pipe:
                    done[clipnum] = outputfile
                    if first.get("predicted") is not None:
                        pipe.predicted[outputfile] = first["predicted"]
                else:
                    first.setdefault("dupdone", done)
                continue
            if not present:
                print(f"mkclips: ERROR: {seg[0]} #{seg[1]}: file missing ({sourcepath}); left out")
                continue
            cdir = _CLIPCACHE["dir"] or (sharedcachedir() if seg[0] in SHARED_TYPES and not logo else None)
            cached = os.path.join(cdir, ck + ".ts") if cdir and ck else None
            job["cached"] = cached
            if cached and os.path.exists(cached) and not cliplen(cached) > 0:
                print(f"mkclips: a cached clip for {os.path.basename(outputfile)} has no video frames; "
                      f"cutting it again")
                try:
                    os.remove(cached)
                except OSError:
                    pass
            if cached and os.path.exists(cached):
                _linkclip(cached, outputfile)
                try:
                    os.utime(cached)                     # used: kept a while longer
                except OSError:
                    pass
                if _CLIPCACHE["dir"]:
                    _CLIPCACHE["hits"] += 1
                    _CLIPCACHE["used"].add(cached)
                else:
                    _SHARED["hits"] += 1
                done[clipnum] = outputfile
                keepkey(outputfile, recipe)
                if reuse is not None:
                    reuse.setdefault(key, outputfile)
                continue
            jobs.append(job)
            queued[key] = job
            if pipe:
                done[clipnum] = outputfile
                if job["predicted"] is not None:
                    pipe.predicted[outputfile] = job["predicted"]

    if not pipe:
        results = _runjobs(jobs)
        for job, ok in zip(jobs, results):           # in order, in this thread
            _finishjob(job, ok, reuse, done, queued)
        return [f for f in done if f]

    # the day's queue: clips whose length isn't known go first, and are waited for
    unknown = [j for j in jobs if j["predicted"] is None]
    for job in jobs:
        job["waits"] = _waitsforgpu(job)
        pipe.submit(job, lambda j, ok, real: _finishjob(j, ok, reuse, None, pipe.queued, pipe, real),
                    front=job["predicted"] is None)
    for job in unknown:
        job["event"].wait()
        if not os.path.exists(job["outputfile"]):
            done[job["clipnum"]] = None              # failed
    return [f for f in done if f]


PAD_SECS = 2          # how far a clip's last frame may be held when its source ends early


def _predictlen(job):
    """The length a queued clip will come out at (whole frames, as mkpart and
    mkblack cut them; a source ending a little early is padded, see mkpart),
    or None when it can't be known beforehand (the segment runs well past
    the end of its file)."""
    seg = job["seg"]
    if job["black"]:
        return max(1, round(getlen(seg[2].replace(" ", "")) / FRAME)) * FRAME
    try:
        a, b = seg[2].replace(" ", "").split("-")
        offset = tstofloat(job["clipinfo"][2] or 0)
        start = max(tstofloat(a) + offset, 0.0)
        end = tstofloat(b) + offset
        have = float(gettime(job["sourcepath"]))
    except (TypeError, ValueError, OSError):
        return None
    if end > have + PAD_SECS / 2:
        return None
    return max(1, round((end - start) / FRAME)) * FRAME


def madelen(files):
    """The length of clips mkclips returned: measured, or as predicted for
    ones still waiting in the day's queue (or only planned, see planday)."""
    total = 0.0
    for f in files:
        if _PLAN["active"] and f in _PLAN["len"]:
            total += _PLAN["len"][f]
        elif _PIPE.active and f in _PIPE.predicted:
            total += _PIPE.predicted[f]
        else:
            total += cliplen(f)
    return total


def _finishjob(job, ok, reuse, done, queued, pipe=None, real=None):
    """After a queued clip is cut: record it (resume key, reuse, cache), link
    its repeats; or drop it. During a day's queue, runs under its lock and
    notes clips that failed or came out another length than predicted."""
    seg, outputfile, cached = job["seg"], job["outputfile"], job.get("cached")
    if queued.get(job["key"]) is job:
        del queued[job["key"]]
    dupdone = job.get("dupdone", done)
    if not ok:
        what = (f"{seg[2]} of {seg[0]}" if job["black"] else
                f"{seg[0]} #{seg[1]} {seg[2]} ({os.path.basename(job['sourcepath'])})")
        _dropfailed(outputfile, what)
        for clipnum, dup, recipe in job["dups"]:
            print(f"mkclips: ERROR: its repeat at {os.path.basename(dup)} is left out too")
        if pipe:
            pipe.problems.append(f"{os.path.basename(outputfile)} couldn't be cut")
        return
    if pipe and job.get("predicted") is not None and real is not None and abs(real - job["predicted"]) > 1e-6:
        pipe.problems.append(f"{os.path.basename(outputfile)} came out {real:.3f}s, not {job['predicted']:.3f}s")
    if done is not None:
        done[job["clipnum"]] = outputfile
    keepkey(outputfile, job["recipe"])
    if reuse is not None:
        reuse.setdefault(job["key"], outputfile)
    if cached:                                   # kept for later builds
        try:
            os.makedirs(os.path.dirname(cached), exist_ok=True)
            os.link(outputfile, cached + ".part")
            os.replace(cached + ".part", cached)
            if _CLIPCACHE["dir"]:
                _CLIPCACHE["made"] += 1
                _CLIPCACHE["used"].add(cached)
            else:
                _SHARED["made"] += 1
        except OSError as ex:
            print(f"mkclips: note: couldn't keep {os.path.basename(outputfile)} in the clip cache: {ex}")
    for clipnum, dup, recipe in job["dups"]:
        _linkclip(outputfile, dup)
        if dupdone is not None:
            dupdone[clipnum] = dup
        keepkey(dup, recipe)
        if reuse is not None:
            reuse["_count"] = reuse.get("_count", 0) + 1


CHECK_EXTS = (".mkv", ".mp4", ".m4v", ".avi", ".mpg", ".mpeg", ".ts", ".m2ts", ".mov", ".webm", ".wmv", ".vob")


def _changes(cmd):
    """How many times the picture changes in ffmpeg's framemd5 output (and
    how many frames it gave): repeated frames count once."""
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    last, changes, frames = None, 0, 0
    for line in out.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        f = line.split(",")
        if f[0].strip() != "0":                  # stream 0 only (video)
            continue
        frames += 1
        if f[-1].strip() != last:
            changes += 1
            last = f[-1].strip()
    return changes, frames


def checkfile(path, samples=3, secs=20.0, audio=None):
    """Try a file the way a build would cut it. Prints a report; returns
    'ok', 'warn' or 'fail'."""
    path = str(path)
    print(f"== {path}")
    probs, warns = [], []
    if not os.path.isfile(path):
        print("   FAIL: no such file")
        return "fail"
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                          'stream=codec_name,width,height,r_frame_rate,avg_frame_rate,field_order,pix_fmt',
                          '-show_entries', 'format=duration', '-of', 'json', path], capture_output=True, text=True).stdout
    try:
        info = json.loads(out)
        v = (info.get("streams") or [{}])[0]
        duration = float(info.get("format", {}).get("duration") or 0)
    except ValueError:
        v, duration = {}, 0.0
    if not v or not duration:
        print("   FAIL: ffprobe can't read its video or its length")
        return "fail"
    rate = _rate(v.get("avg_frame_rate")) or _rate(v.get("r_frame_rate"))
    tracks = _streams(path, "a")
    pick, nch = audiopick(path, audio)
    print(f"   video: {v.get('codec_name')} {v.get('width')}x{v.get('height')}, {rate:.3f} fps, "
          f"{v.get('pix_fmt')}, field order {v.get('field_order') or 'not set'}; {fmtsecs(duration)} long")
    if tracks:
        langs = ", ".join(f"#{i + 1} {t[3] or 'untagged'}{' (default)' if t[1] else ''}" for i, t in enumerate(tracks))
        print(f"   audio: {langs}; airs #{pick + 1}" + (f" (asked for {audio})" if audio else ""))
        if audio and not audio.startswith("#") and not any(t[3] == audio for t in tracks):
            warns.append(f"no {audio} audio track; its default track would air")
    else:
        probs.append("no audio track")
    scan = getscan(path)
    dec = pickdecoder(path)
    sw = swdecoder(path)
    how = {"film": "film: pulldown undone (inverse telecine)", "i": "interlaced: deinterlaced to 59.94",
           "p": "progressive"}.get(scan, scan)
    print(f"   playout: {how}; decoded on " + (f"the GPU ({dec})" if dec else "the CPU" + (f" ({sw})" if sw else ""))
          + ("; HDR, tone-mapped" if hdrkind(path) else "") + ("; bigger than HD" if _bigframes(path) else ""))
    if sw is False:
        probs.append("AV1 video, and this ffmpeg has no software AV1 decoder (libdav1d): no picture would come out")
    if samples < 1:
        samples = 1
    length = min(secs, max(duration - 1.0, 1.0))
    starts = ([max(0.0, duration * (i + 1) / (samples + 1) - length / 2) for i in range(samples)]
              if duration > length * 1.5 else [0.0])
    filters = buildfilters(path, 0, 0, 0, 0)
    tmpdir = tempfile.mkdtemp(prefix="lineartv-check-")
    try:
        for n, a in enumerate(starts, 1):
            b = min(a + length, duration)
            tag = f"   sample {n} at {fmtsecs(a)}:"
            outfile = os.path.join(tmpdir, f"s{n}.ts")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ok = mkpart(path, outfile, f"{a:.3f}", f"{b:.3f}", 0, 0, 0, 0, 0, 0, None, WIDE_DEFAULT, audio, None)
            if not ok:
                probs.append(f"sample {n}: the cut failed")
                print(f"{tag} the cut FAILED:")
                for line in [l for l in buf.getvalue().splitlines() if l.strip()][-8:]:
                    print("      " + line[:300])
                continue
            got = countframes(outfile)
            # how often the picture changes: in the source as decoded, and after
            # playout's own filters (before encoding, which blurs repeats)
            src_ch, _ = _changes(['ffmpeg', '-v', 'error', '-nostdin', *(['-c:v', sw] if sw else []), '-ss', f"{a:.3f}",
                                  '-i', path, '-t', f"{b - a:.3f}", '-map', f'0:v:{videopick(path)}', '-f', 'framemd5', '-'])
            out_ch, _ = _changes(['ffmpeg', '-v', 'error', '-nostdin', *(['-c:v', sw] if sw else []), '-ss', f"{a:.3f}",
                                  '-i', path, '-t', f"{b - a:.3f}", '-map', f'0:v:{videopick(path)}',
                                  '-vf', ",".join(filters), '-f', 'framemd5', '-'])
            span = max(b - a, 0.001)
            sr, orr = src_ch / span, out_ch / span
            expect = min(sr, 24.2) if scan == "film" else sr
            line = f"{tag} cut OK ({got} frames); picture changes {sr:.1f}/s in the source, {orr:.1f}/s on air"
            if expect > 2 and orr < 0.5 * expect:
                probs.append(f"sample {n}: the picture changes only {orr:.1f} times a second on air "
                             f"({sr:.1f} in the source): frames are being lost")
                line += "  <- FRAMES LOST"
            elif expect > 2 and orr < 0.93 * expect:
                warns.append(f"sample {n}: the picture changes {orr:.1f} times a second on air, "
                             f"{sr:.1f} in the source: some frames lost")
                line += "  <- some frames lost"
            # holes in the source's own frames (the film filters assume none)
            pts = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', f'v:{videopick(path)}', '-read_intervals',
                                  f"{a:.3f}%{b:.3f}", '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', path],
                                 capture_output=True, text=True).stdout.split()
            try:
                t = sorted(float(x.strip(",")) for x in pts if x.strip(",") not in ("", "N/A"))
            except ValueError:
                t = []
            holes = [(x, y) for x, y in zip(t, t[1:]) if y - x > 0.15]
            if holes:
                warns.append(f"sample {n}: the source skips {len(holes)} time(s) (longest {max(y - x for x, y in holes):.2f}s): "
                             + ("film clips may drift from the sound" if scan == "film" else "a jump in the picture"))
                line += f"  <- source skips {len(holes)}x"
            if pick is not None:
                vol = subprocess.run(['ffmpeg', '-v', 'info', '-nostdin', '-i', outfile, '-map', '0:a:0', '-af', 'volumedetect',
                                      '-f', 'null', '-'], capture_output=True, text=True).stderr
                m = re.search(r"mean_volume:\s*(-?[\d.]+|-inf)", vol)
                if m and (m.group(1) == "-inf" or float(m.group(1)) < -60):
                    warns.append(f"sample {n}: the sound is silent")
                    line += "  <- silent"
            print(line)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if probs:
        print("   FAIL: " + "; ".join(probs))
        return "fail"
    if warns:
        print("   WARNING: " + "; ".join(warns))
        return "warn"
    print("   OK: playout can air it")
    return "ok"


def checkpaths(paths, samples=3, secs=20.0, audio=None):
    """checkfile for files, and for every video file in folders (recursively)."""
    files = []
    for p in paths:
        if os.path.isdir(p):
            for root, _, names in os.walk(p):
                files += [os.path.join(root, n) for n in sorted(names) if n.lower().endswith(CHECK_EXTS)]
        else:
            files.append(p)
    tally = Counter(checkfile(f, samples, secs, audio) for f in files)
    if len(files) > 1:
        print(f"{len(files)} files: {tally['ok']} OK, {tally['warn']} with warnings, {tally['fail']} failed")
    return tally


class _Replan(Exception):
    pass


class _PlanDone(Exception):
    pass


_PLAN = {"active": False, "jobs": {}, "len": {}}


def planday(channel, date):
    """The clips a build of this day would cut, without cutting them:
    {clip file name: job}. Builds plan the same day the same way every time
    (seeded choices, every length known beforehand), so this is exactly what
    the last build made, as long as the schedule and library haven't changed."""
    _PLAN.update(active=True, jobs={}, len={})
    try:
        _buildday1(channel, date)
    except _PlanDone:
        pass
    finally:
        _PLAN["active"] = False
    return dict(_PLAN["jobs"])


def _videopackets(path):
    """[(pts, keyframe)] of a file's video packets, in order."""
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                          'packet=pts_time,flags', '-of', 'csv=p=0', path], capture_output=True, text=True).stdout
    pk = []
    for line in out.splitlines():
        f = line.strip().strip(",").split(",")
        try:
            pk.append((float(f[0]), "K" in (f[1] if len(f) > 1 else "")))
        except (ValueError, IndexError):
            pass
    pk.sort()
    return pk


def _clock(t):
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def repairday(channel, date, spans=None):
    """Mend a built day file in place: the clips in stretches with no picture
    (or in `spans`, [(from, to)] in seconds, whatever they hold) are cut again
    and swapped in at their exact places; the rest of the file is copied as
    it is. The day is planned again without cutting (planday) to know what
    each clip was; DAY.txt, the last build's list, says where each one is."""
    chan = getchannel(channel)
    if playlist.isplaylist(chan):
        print("repair: a playlist channel's loop is built again instead (playout.py build)")
        return False
    day = _dayname(channel, date, chan)
    chdir = MEDIA_ROOT + "/ch" + chanstr(channel)
    dayfile, listfile, tempdir = f"{chdir}/{day}.ts", f"{chdir}/{day}.txt", chdir + "/temp"
    if not (os.path.exists(dayfile) and os.path.exists(listfile)):
        print(f"repair: no {day}.ts and {day}.txt for channel {channel} to mend; build the day instead")
        return False
    entries, pos = [], 0.0
    with open(listfile) as f:
        name = None
        for line in f:
            if line.startswith("file "):
                name = os.path.basename(line[5:].strip().strip("'"))
            elif line.startswith("duration ") and name:
                d = float(line.split()[1])
                entries.append([name, pos, d])
                pos += d
                name = None
    print(f"repair: {day}.ts, {len(entries)} clips, {pos:.3f}s; reading its picture")
    pk = _videopackets(dayfile)
    if not pk:
        print("repair: ERROR: no video in the day file at all; build the day instead")
        return False
    t0 = pk[0][0]
    if spans:
        bad = [i for i, (n, s, d) in enumerate(entries) if any(s < b and s + d > a for a, b in spans)]
    else:
        gaps = [(pk[i][0] - t0, pk[i + 1][0] - t0) for i in range(len(pk) - 1) if pk[i + 1][0] - pk[i][0] > 0.5]
        if pk[-1][0] - t0 < pos - 0.5:
            gaps.append((pk[-1][0] - t0, pos))
        for a, b in gaps:
            print(f"repair: no picture from {_clock(a)} to {_clock(b)}")
        bad = [i for i, (n, s, d) in enumerate(entries) if any(s < b - FRAME and s + d > a + FRAME for a, b in gaps)]
    if not bad:
        print("repair: nothing to mend")
        return True
    print(f"repair: {len(bad)} clips to cut again; planning the day (nothing is cut)")
    import fcntl
    lockfile = open(f"{tempdir}/.build-{day}.lock", "w") if os.path.isdir(tempdir) else None
    if lockfile:
        try:
            fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print(f"repair: a build of {day} is running; wait for it")
            return False
    os.makedirs(tempdir, exist_ok=True)
    jobs = planday(channel, date)
    todo = []
    for i in bad:
        name, s, d = entries[i]
        job = jobs.get(name)
        if not job or abs((job.get("predicted") or d) - d) > 0.002:
            print(f"repair: ERROR: {name} ({_clock(s)}) isn't planned the way it was built (the schedule or the "
                  f"library changed since?): build the day again instead")
            return False
        job["dups"] = []
        todo.append((i, job))
    print("repair: cutting " + ", ".join(f"{entries[i][0]} ({_clock(entries[i][1])})" for i, _ in todo), flush=True)
    results = _runjobs([j for _, j in todo])
    made = []
    for (i, job), ok in zip(todo, results):
        want = round(entries[i][2] / FRAME)
        if not ok or countframes(job["outputfile"]) != want:
            print(f"repair: ERROR: {entries[i][0]} couldn't be cut again as it was ({countframes(job['outputfile'])} "
                  f"of {want} frames); the day file is left as it was")
            return False
        made.append(job["outputfile"])
    # each clip starts on a keyframe: the day file's cut points are the keyframes
    # nearest where its list puts them (the join moves them a frame or so)
    keys = [t for t, k in pk if k]

    def boundary(i):
        if i == 0:
            return pk[0][0]
        want = t0 + entries[i][1]
        k = min(keys, key=lambda t: abs(t - want))
        if abs(k - want) > 4 * FRAME:
            raise RuntimeError(f"no keyframe at {entries[i][0]}'s start ({_clock(entries[i][1])})")
        return k
    runs = []
    for i in bad:
        if runs and runs[-1][1] == i - 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    pieces, cursor = [], 0
    try:
        st = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time', '-of', 'csv=p=0',
                                   dayfile], capture_output=True, text=True).stdout.strip() or 0)
        for r, (a, b) in enumerate(runs):
            mid = f"{tempdir}/repair-{day}-{r}.ts"
            lst = mid + ".txt"
            with open(lst, "w") as f:
                for i in range(a, b + 1):
                    f.write(f"file '{tempdir}/{entries[i][0]}'\nduration {entries[i][2]:.6f}\n")
            cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-fflags', '+genpts+igndts', '-f', 'concat',
                   '-safe', '0', '-i', lst, '-map', '0:v:0', '-c:v', 'copy', '-f', 'mpegts', mid + ".v.ts",
                   '-map', '0:a:0', '-c:a', 'aac', '-b:a', '192k', '-f', 'mpegts', mid + ".a.ts"]
            if subprocess.run(cmd, capture_output=True).returncode != 0:
                raise RuntimeError(f"couldn't join the new clips for {_clock(entries[a][1])}")
            if cursor < a:
                # up to the end of the last good clip before the stretch (no picture
                # at the stretch's start, so no keyframe to go by there)
                pieces.append(("keep", boundary(cursor), boundary(a - 1) + entries[a - 1][2]))
            pieces.append(("new", mid, None))
            cursor = b + 1
        if cursor < len(entries):
            pieces.append(("keep", boundary(cursor), None))
        # The kept parts are copied out of the day file picture and sound apart:
        # joined as one, ffmpeg's concat leaves a part as soon as any packet
        # passes its end, and in a TS the sound runs ahead of the picture, so
        # the last frames before each cut would be lost.
        vlist, alist = f"{tempdir}/repair-{day}.v.txt", f"{tempdir}/repair-{day}.a.txt"
        with open(vlist, "w") as fv, open(alist, "w") as fa:
            for k, (kind, a, b) in enumerate(pieces):
                if kind == "new":
                    fv.write(f"file '{a}.v.ts'\n")
                    fa.write(f"file '{a}.a.ts'\n")
                    continue
                out = f"{tempdir}/repair-{day}-keep{k}"
                length = ['-t', f"{b - a:.6f}"] if b is not None else []
                cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-ss', f"{a - st + 0.001:.6f}", '-i', dayfile,
                       '-map', '0:v:0', '-c', 'copy', *length, '-f', 'mpegts', out + ".v.ts",
                       '-map', '0:a:0', '-c', 'copy', *length, '-f', 'mpegts', out + ".a.ts"]
                print(f"repair: copying {_clock(a - t0)}" + (f" to {_clock(b - t0)}" if b else " to the end"), flush=True)
                if subprocess.run(cmd, capture_output=True).returncode != 0:
                    raise RuntimeError("couldn't copy out the day file's good parts")
                fv.write(f"file '{out}.v.ts'\n")
                fa.write(f"file '{out}.a.ts'\n")
        tmp = dayfile + ".repair.tmp"
        cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-f', 'concat', '-safe', '0', '-i', vlist,
               '-f', 'concat', '-safe', '0', '-i', alist, '-map', '0:v:0', '-map', '1:a:0', '-c', 'copy',
               '-avoid_negative_ts', 'make_zero', '-f', 'mpegts', tmp]
        print("repair: putting the day file back together (copied, not encoded)", flush=True)
        if subprocess.run(cmd, capture_output=True).returncode != 0:
            raise RuntimeError("couldn't put the day file back together")
        old, new = float(gettime(dayfile)), float(gettime(tmp))
        newpk = _videopackets(tmp)
        holes = [(newpk[i][0], newpk[i + 1][0]) for i in range(len(newpk) - 1) if newpk[i + 1][0] - newpk[i][0] > 0.5]
        if abs(new - old) > 0.5 or (not spans and holes):
            raise RuntimeError(f"the mended file came out wrong ({new:.3f}s, was {old:.3f}s; "
                               f"{len(holes)} stretches still without picture)")
        os.replace(tmp, dayfile)
        print(f"repair: done: {day}.ts mended ({new:.3f}s); channels playing it switch to it at once")
        return True
    except RuntimeError as ex:
        print(f"repair: ERROR: {ex}; the day file is left as it was")
        return False
    finally:
        for f in made + glob.glob(f"{tempdir}/repair-{day}*") + [dayfile + ".repair.tmp"]:
            for g in (f, f + ".key"):
                try:
                    os.remove(g)
                except OSError:
                    pass


class _DayPipe:
    """A day's build queue: clips from every slot, cut BUILD_WORKERS at a
    time while the build plans on. A worker takes the first clip that can
    start now (a 4K clip waiting for the GPU is passed over meanwhile)."""

    def __init__(self):
        self.active = False

    def begin(self):
        self.cond = threading.Condition()
        self.pending, self.running, self.stopping = [], 0, False
        self.queued, self.predicted, self.problems = {}, {}, []
        self.threads = [threading.Thread(target=self._work, daemon=True) for _ in range(BUILD_WORKERS)]
        self.active = True
        for t in self.threads:
            t.start()

    def submit(self, job, finish, front=False):
        job["event"], job["finish"] = threading.Event(), finish
        with self.cond:
            if front:
                self.pending.insert(0, job)
            else:
                self.pending.append(job)
            self.cond.notify_all()

    def _work(self):
        while True:
            with self.cond:
                while True:
                    if self.stopping and not self.pending:
                        return
                    job = next((j for j in self.pending if not (j.get("waits") and _GPUSEM.busy())), None)
                    if job is not None:
                        self.pending.remove(job)
                        self.running += 1
                        break
                    self.cond.wait(1.0)
            real = None
            try:
                ok = _cutjob(job)
                if ok:
                    real = cliplen(job["outputfile"])     # checked against the prediction
            except Exception as ex:
                print(f"mkclips: ERROR: {ex}", flush=True)
                ok = False
            with self.cond:
                try:
                    job["finish"](job, ok, real)
                except Exception as ex:
                    print(f"mkclips: ERROR: after cutting {os.path.basename(job['outputfile'])}: {ex}", flush=True)
                    self.problems.append(str(ex))
                self.running -= 1
                job["event"].set()
                self.cond.notify_all()

    def finish(self):
        """Wait for every clip; then raise _Replan if any failed or came out
        another length than the plan used (or a repeat of one is missing)."""
        if not self.active:
            return
        with self.cond:
            while self.pending or self.running:
                self.cond.wait(1.0)
        self.end()
        problems = list(self.problems)
        for f in self.predicted:
            if not os.path.exists(f) and not any(os.path.basename(f) in p for p in problems):
                problems.append(f"{os.path.basename(f)} is missing")
        if problems:
            raise _Replan(problems)

    def end(self):
        """Stop the workers (clips not started are dropped)."""
        if not self.active:
            return
        with self.cond:
            for job in self.pending:
                job["event"].set()
            self.pending = []
            self.stopping = True
            self.cond.notify_all()
        for t in self.threads:
            t.join()
        self.active = False


_PIPE = _DayPipe()


def _waitsforgpu(job):
    """Will this clip wait for a GPU slot when the GPU is busy (a source
    bigger than HD, decoded on the GPU)? See mkpart."""
    if job["black"]:
        return False
    src, seg = job["sourcepath"], job["seg"]
    try:
        a, b = (tstofloat(x) for x in seg[2].replace(" ", "").split("-"))
    except ValueError:
        return False
    return (b - a >= GPU_MIN_SECS and pickdecoder(src) is not None and getscan(src) != "film"
            and _bigframes(src))


def _runjobs(jobs):
    """Cut the queued clips BUILD_WORKERS at a time; results in job order.
    A worker takes the first clip that can start now: one that would wait
    for the GPU (4K) is passed over while the GPU is busy, so the others
    aren't held up behind it."""
    if len(jobs) <= 1 or BUILD_WORKERS <= 1:
        return [_cutjob(j) for j in jobs]
    waits = [_waitsforgpu(j) for j in jobs]
    results = [False] * len(jobs)
    pending = list(range(len(jobs)))
    cond = threading.Condition()

    def worker():
        while True:
            with cond:
                while True:
                    if not pending:
                        return
                    pick = next((i for i in pending if not (waits[i] and _GPUSEM.busy())), None)
                    if pick is not None:
                        pending.remove(pick)
                        break
                    cond.wait(1.0)            # only GPU-bound clips left, the GPU busy: check again soon
            try:
                results[pick] = _cutjob(jobs[pick])
            except Exception as ex:
                print(f"mkclips: ERROR: {ex}", flush=True)
                results[pick] = False
            finally:
                with cond:
                    cond.notify_all()
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(BUILD_WORKERS, len(jobs)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _cutjob(job):
    """Cut one queued clip (in a worker thread). True when it's made."""
    seg, outputfile = job["seg"], job["outputfile"]
    if job["black"]:
        return mkblack(outputfile, getlen(seg[2].replace(" ", "")), kind=seg[0])
    _TL.comp = job["compfilter"]                 # this clip's composite filter, for buildfilters
    try:
        sourcepath, clipinfo = job["sourcepath"], job["clipinfo"]
        starttime, endtime = seg[2].replace(" ", "").split("-")
        try:
            have = float(gettime(sourcepath))
            if tstofloat(endtime) > have + 1.0:
                print(f"mkclips: WARNING: {seg[0]} #{seg[1]} {seg[2]} runs past the end of its file "
                      f"({have:.1f}s), so the clip comes out short")
        except (TypeError, ValueError, OSError):
            pass
        return bool(mkpart(sourcepath, outputfile, starttime, endtime, clipinfo[2] or 0, clipinfo[3] or 0,
                           clipinfo[4] or 0, clipinfo[5] or 0, clipinfo[6] or 0, clipinfo[7] or 0, job["logo"],
                           job["wide"], job["audio"], job["gain"]))
    finally:
        del _TL.comp


def _dropfailed(outputfile, what):
    """A cut that failed may leave a half-written file; the join picks up every
    clip in the temp folder, and ffmpeg's concat stops at a broken one, so it
    goes. The slot's time is filled with filler instead."""
    try:
        os.remove(outputfile)
    except FileNotFoundError:
        pass
    except OSError as ex:
        print(f"mkclips: WARNING: couldn't remove the failed {os.path.basename(outputfile)}: {ex}")
    print(f"mkclips: ERROR: {what} couldn't be cut; left out (filler takes its time)", flush=True)


# Resuming a build: every clip cut gets DAY-...ts.key beside it, the recipe it
# was cut from. A later build of the same day reuses a clip whose name and
# recipe both match. The recipe includes CLIPCACHE_VERSION, so clips cut
# before a change to how clips come out are cut again; any other update
# to this program keeps them.
_RESUME = {"made": set(), "kept": 0, "keyed": 0}


def resumekey(what):
    import hashlib
    if what is None or (isinstance(what, tuple) and what[-1] is None):
        return None
    return hashlib.sha1(repr((CLIPCACHE_VERSION, VIDEO_ENCODER, what)).encode()).hexdigest()


def resumed(outputfile, recipe):
    """A clip left by an earlier build of this day with the same recipe: kept.
    Anything else at this name is removed, so it's cut fresh."""
    if os.path.lexists(outputfile):
        try:
            with open(outputfile + ".key") as f:
                same = recipe is not None and f.read().strip() == recipe
        except OSError:
            same = False
        if same and cliplen(outputfile) > 0:
            _RESUME["made"].add(outputfile)
            _RESUME["kept"] += 1
            return True
        for f in (outputfile, outputfile + ".key"):
            try:
                os.remove(f)
            except OSError:
                pass
    return False


def keepkey(outputfile, recipe):
    _RESUME["made"].add(outputfile)
    if recipe is None:
        return
    try:
        with open(outputfile + ".key.tmp", "w") as f:
            f.write(recipe + "\n")
        os.replace(outputfile + ".key.tmp", outputfile + ".key")
        _RESUME["keyed"] += 1
    except OSError:
        pass


def dropstale(tempdir, day):
    """Before the join: clips in the temp folder this build didn't make or keep
    (left by an earlier build) would be joined too, so they go."""
    gone = 0
    for f in glob.glob(os.path.join(tempdir, day + "-*-segment-*.ts")):
        if f not in _RESUME["made"]:
            for g in (f, f + ".key"):
                try:
                    os.remove(g)
                except OSError:
                    pass
            gone += 1
    for f in glob.glob(os.path.join(tempdir, day + "-*-segment-*.ts.key")):
        if not os.path.exists(f[:-4]):
            try:
                os.remove(f)
            except OSError:
                pass
    if gone:
        print(f"buildday: removed {gone} unused clips left from an earlier build")


_CLIPLEN = {}


def countframes(path):
    """Video frames in a cut clip (0 if it has none or can't be read)."""
    n = cliplen(path)
    return round(n / FRAME) if n else 0


_SWDEC = {}
_DECODERS = []


def swdecoder(inputfile):
    """The software decoder to name for a file's video, when ffmpeg's own
    default can't decode it: AV1 needs libdav1d (or libaom-av1); ffmpeg's
    built-in av1 decoder only works through hardware, and gives no picture
    otherwise. None: ffmpeg's default; False: AV1 with no software decoder."""
    if inputfile not in _SWDEC:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                              'stream=codec_name', '-of', 'csv=p=0', str(inputfile)],
                             capture_output=True, text=True).stdout.strip().split("\n")[0].strip(",")
        if out != "av1":
            _SWDEC[inputfile] = None
        else:
            if not _DECODERS:
                d = subprocess.run(['ffmpeg', '-hide_banner', '-decoders'], capture_output=True, text=True).stdout
                _DECODERS.append({l.split()[1] for l in d.splitlines() if len(l.split()) > 1})
            _SWDEC[inputfile] = next((x for x in ("libdav1d", "libaom-av1") if x in _DECODERS[0]), False)
    return _SWDEC[inputfile]


def cliplen(path):
    """Exact length of a cut clip in seconds, from its video frame count
    (every clip is 59.94 constant frame rate). Remembered per file, so a
    hard-linked repeat isn't counted again."""
    try:
        st = os.stat(path)
        ident = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        ident = None
    if ident in _CLIPLEN:
        return _CLIPLEN[ident]
    length = _cliplen(path)
    if ident:
        _CLIPLEN[ident] = length
    return length


def _cliplen(path):
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_packets',
           '-show_entries', 'stream=nb_read_packets', '-of', 'csv=p=0', path]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    # MPEG-TS lists the stream twice (under its program and on its own)
    for line in out.splitlines():
        line = line.strip().rstrip(',')
        if line.isdigit():
            return int(line) * FRAME
    print(f"cliplen: couldn't count frames in {path} (no video in it?): treated as broken")
    return 0.0


def create_ffmpeg_list(directory, output_filename, pattern, durations=False):
    """Write an ffmpeg concat list of the files matching pattern. Returns the count.
    With durations=True each file's exact length (from its frame count) is
    written too, so the join places every clip exactly end to end."""
    files = sorted(glob.glob(os.path.join(directory, pattern)))
    count = 0
    with open(output_filename, 'w') as f:
        for file_path in files:
            if durations:
                length = cliplen(file_path)
                if not length:                     # broken or empty: concat would stop here
                    print(f"mkstream: WARNING: {os.path.basename(file_path)} has no frames; left out of the join")
                    continue
            # concat format: single quotes, and a ' inside the path becomes '\''
            absolute_path = os.path.abspath(file_path).replace("'", "'\\''")
            f.write(f"file '{absolute_path}'\n")
            if durations:
                f.write(f"duration {length:.6f}\n")
            count += 1
    return count


def mkstream(channel, day, cleanup=False):
    """Join all of a day's segments (from mkclips) into one .ts file."""
    chdir = MEDIA_ROOT + "/ch" + chanstr(channel)
    tempdir = chdir + "/temp"
    listfile = chdir + "/" + day + ".txt"
    outfile = chdir + "/" + day + ".ts"
    count = create_ffmpeg_list(tempdir, listfile, day + "-*-segment-*.ts", durations=True)
    if count == 0:
        print("mkstream: no segments found in", tempdir, "for", day)
        return False
    # Write to a temporary name and swap it in when complete, so a file that
    # is airing (or about to) is never half-written.
    tmpfile = outfile + ".tmp"
    # The clips' video is already what airs (see VIDEO_ENC), so it's copied.
    # Their audio is PCM and is encoded to AAC here in one continuous run:
    # AAC encoded per clip would add ~1024 samples of priming and padding at
    # every join, hundreds of times a day (drift and clicks). The list gives
    # each clip's exact length, so the timestamps run on without gaps.
    cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-fflags', '+genpts+igndts',
           '-f', 'concat', '-safe', '0', '-i', listfile,
           '-map', '0:v:0', '-map', '0:a:0', '-c:v', 'copy',
           '-c:a', 'aac', '-b:a', '192k', '-avoid_negative_ts', 'make_zero', '-f', 'mpegts', tmpfile]
    print(" ".join(cmd))
    result = subprocess.run(cmd)
    if result.returncode != 0:
        print("mkstream FAILED for", day)
        if os.path.exists(tmpfile):
            os.remove(tmpfile)
        return False
    # ffmpeg's concat can stop at a clip it can't read and still exit 0; a
    # short day file would then go on the air and the channel fall silent
    # when it ran out. The joined file must be as long as its clips.
    want = 0.0
    with open(listfile) as f:
        for line in f:
            if line.startswith("duration "):
                want += float(line.split()[1])
    try:
        got = float(gettime(tmpfile))
    except (TypeError, ValueError, OSError):
        got = None
    if got is None or abs(got - want) > 2.0:
        print(f"mkstream FAILED for {day}: the joined file is {got if got is None else round(got, 3)}s "
              f"but its {count} clips add up to {want:.3f}s; kept the old {os.path.basename(outfile)}")
        os.remove(tmpfile)
        return False
    os.replace(tmpfile, outfile)
    if cleanup:
        for f in glob.glob(os.path.join(tempdir, day + "-*-segment-*.ts")) + \
                glob.glob(os.path.join(tempdir, day + "-*-segment-*.ts.key")):
            os.remove(f)
    return True

# ---------------------------------------------------------------------------
# Building day files from the schedule
# ---------------------------------------------------------------------------
def getfillers(ctype):
    """(id, segment, length, categories) for every content row of a filler
    type: 'commercial', 'bumper' or 'testcard'."""
    rows = present(dbquery("SELECT id, segments, category, sourcepath FROM content WHERE type = %s", (ctype,)), ctype)
    return [(r[0], r[1].strip(), getlen(r[1]), r[2]) for r in rows if r[1] and r[1].strip()]


def planfill(length, tags=None):
    """Whole commercials, then whole bumpers, that fit in `length` seconds.
    Commercials follow the block's ad categories (tags, see adpool: none =
    any, no repeats within one gap). Returns a segtable; the rest of the gap
    is left for a bumper or the test card cut to fit (planrest)."""
    table = []
    remain = length
    picker = AdPicker(*adpool(getfillers("commercial"), tags or (set(), set())))
    last = None
    while True:
        pick, _ = picker.pick(remain, last, strict=False)
        if pick is None:
            break
        table.append(["commercial", pick[0], pick[1]])
        remain -= pick[2]
        last = pick[0]
    bumpers = getfillers("bumper")
    while True:
        fits = [f for f in bumpers if f[2] <= remain]
        if not fits:
            break
        pick = random.choice(fits)
        bumpers.remove(pick)
        table.append(["bumper", pick[0], pick[1]])
        remain -= pick[2]
    return table


def blockat(blocks, dayname, seasonname, t):
    """The plan block airing t seconds into the day (None if unplanned). A
    block for this season wins over an all-year one."""
    hits = [b for b in blocks if dayname in b["days"] and b["start"] <= t < b["end"]
            and (b["season"] is None or b["season"] == seasonname)]
    hits.sort(key=lambda b: b["season"] is None)
    return hits[0] if hits else None


def blockadcats(blocks, dayname, seasonname, t):
    """The block's ad categories as (wanted, excluded)."""
    b = blockat(blocks, dayname, seasonname, t)
    return adtags(b.get("adcats")) if b else (set(), set())


BLACK_MAX = 2.0      # seconds: a shorter rest gets black (and silence) instead of the test card


def planblack(length):
    """A rest of `length` seconds as black with silence (made by mkclips)."""
    return [["black", None, f"0.000-{length:.3f}"]]


def planrest(length):
    """The last few seconds of a gap, cut to the exact length: a bumper cut to
    size (as the original insertrem did) when one is long enough; otherwise,
    for under BLACK_MAX seconds, black, and for longer the test card (long
    gaps, e.g. overnight dead air). With no test card, bumpers repeat whole
    and the last one is cut."""
    bumpers = [b for b in getfillers("bumper") if b[2] > 0]
    cards = [c for c in getfillers("testcard") if c[2] > 0]
    longer = [b for b in bumpers if b[2] >= length]
    if longer:
        bid, seg, blen = random.choice(longer)[:3]
        start = tstofloat(seg.split(";")[0].split("-")[0])
        return [["bumper", bid, f"{start:.3f}-{start + length:.3f}"]]
    if length < BLACK_MAX:
        return planblack(length)
    if not bumpers and not cards:
        return []
    if cards:
        return plantestcard(length)
    table = []
    rnd = sorted(bumpers, key=lambda b: -b[2])
    k = 0
    while length > FRAME / 2:
        bid, seg, blen = rnd[k % len(rnd)][:3]
        start = tstofloat(seg.split(";")[0].split("-")[0])
        piece = min(blen, length)
        table.append(["bumper", bid, f"{start:.3f}-{start + piece:.3f}"])
        length -= piece
        k += 1
    return table


# A dark block's screen is made in chunks of this (whole frames), repeated by
# linking as the test card is, so hours off the air encode one minute of it.
DARK_CHUNK = 3600 * FRAME


def plandark(screen, length):
    """`length` seconds of a channel off the air: 'snow', 'black', 'bars' or
    'testcard' (the library's test card; colour bars when there's none)."""
    if screen == "testcard":
        table = plantestcard(length)
        if table:
            return table
        screen = "bars"
    if screen not in GEN_KINDS:
        screen = "snow"
    n = int(length // DARK_CHUNK)
    rest = length - n * DARK_CHUNK
    table = [[screen, None, f"0.000-{DARK_CHUNK:.3f}"] for _ in range(n)]
    if rest > FRAME / 2:
        table.append([screen, None, f"0.000-{rest:.3f}"])
    return table


def signclip(block, kind):
    """A dark block's sign-off or sign-on clip (kind 'signoff' / 'signon') as
    (id, segment, length): the block's own, or when it has none set the first
    one in the library; None for none (set to 0, or the library has none)."""
    want = (block or {}).get(kind + "id")
    if want == 0:
        return None
    clips = sorted(getfillers(kind))
    if want:
        pick = next((c for c in clips if c[0] == want), None)
        if pick is None:
            print(f"buildday: WARNING: the block's {kind} clip #{want} is missing; "
                  f"{'using #' + str(clips[0][0]) if clips else 'none'} instead")
        else:
            return pick[:3]
    return clips[0][:3] if clips else None


def darkneighbour(channel, date, atstart):
    """Does the channel stay dark across midnight? atstart: is the day before
    dark up to midnight (so a dark slot at 00:00 is a carry-on: no sign-off);
    else is the day after dark from 00:00 (no sign-on before midnight)."""
    try:
        other = date - timedelta(days=1) if atstart else date + timedelta(days=1)
        rows = dayschedule(channel, other)
    except Exception:
        return False
    if atstart:
        return any(r["type"] == "dark" and r["start"] + (r["length"] or 0) >= DAYSECONDS for r in rows)
    return any(r["type"] == "dark" and r["start"] == 0 for r in rows)


TESTCARD_CHUNK = 120.0   # seconds: the test card is cut once to this, then repeated by linking


def plantestcard(length):
    """Test card pieces adding up to `length` seconds: one chunk of the test
    card (at most TESTCARD_CHUNK seconds) repeated as often as needed, then
    cut to size for the last piece. Repeats of the same chunk are hard links
    (see mkclips), so only the chunk and the last piece are encoded, however
    long the gap or the test card file is."""
    cards = getfillers("testcard")
    if not cards:
        return []
    cardid, seg, cardlen = cards[0][:3]
    start = tstofloat(seg.split("-")[0])
    chunk = min(cardlen, TESTCARD_CHUNK)
    table = []
    while length > FRAME / 2 and chunk > 0:
        piece = min(chunk, length)
        table.append(["testcard", cardid, f"{start:.3f}-{start + piece:.3f}"])
        length -= piece
    return table


def picklogo(segtable, secs, rnd):
    """Where the logo appears in one airing: {segtable index: seconds into that
    clip}, or {} if no part of the show is long enough. Only show/movie
    segments are candidates (never commercials, bumpers or the test card),
    and not right at the start or end of a segment."""
    spans = []
    for k, seg in enumerate(segtable):
        if seg[0] != "show":
            continue
        try:
            length = getlen(seg[2].replace(" ", ""))
        except (ValueError, IndexError):
            continue
        edge = min(60.0, length * 0.1)           # stay clear of the edges of each segment
        room = length - 2 * edge - secs
        if room > 0:
            spans.append((k, edge, room))
    if not spans:
        return {}
    total = sum(room for _, _, room in spans)
    x = rnd.uniform(0, total)
    for k, edge, room in spans:
        if x <= room:
            # whole frames, so the logo starts on a frame boundary
            return {k: round((edge + x) / FRAME) * FRAME}
        x -= room
    k, edge, room = spans[-1]
    return {k: round((edge + room) / FRAME) * FRAME}


_ROWINFO = {}          # this build's schedule rows by start: {"id", "length"} (music slots have no content)


# Shows with several episodes per slot (shows.perslot): the episodes listed
# in one of their slots are built as one slot, back to back with a break
# between them (and the show's OP before the first, its ED after the last).
# start -> {"slot": seconds, "members": [(start, contentid, title)], "showid"}
_PAIRS = {}
_PAIRMEMBERS = set()          # starts of the 2nd, 3rd... episodes (built with the first)


def findpairs(items):
    """Fill _PAIRS/_PAIRMEMBERS from a day's items (see getdayschedule)."""
    _PAIRS.clear()
    _PAIRMEMBERS.clear()
    cids = {x[2] for x in items if x[1] == "show" and x[2]}
    if not cids:
        return
    info = {r[0]: (r[1], r[2], r[3]) for r in dbquery(
        "SELECT c.id, s.id, s.perslot, s.timeslotlen FROM content c JOIN shows s ON s.id = c.showid "
        "WHERE c.type = 'show' AND c.id IN (" + ", ".join(["%s"] * len(cids)) + ")", tuple(cids))}
    for k, (start, stype, cid, title, _) in enumerate(items):
        if stype != "show" or start in _PAIRMEMBERS or cid not in info:
            continue
        sid, n, slot = info[cid]
        if not n or n < 2 or not slot:
            continue
        members = []
        for s2, t2, c2, title2, _ in items[k + 1:]:
            if s2 >= start + int(slot) or len(members) >= n - 1:
                break
            if t2 != "show" or info.get(c2, (None,))[0] != sid:
                break
            members.append((s2, c2, title2))
        _PAIRS[start] = {"slot": int(slot), "members": members, "showid": sid}
        _PAIRMEMBERS.update(m[0] for m in members)


def getdayschedule(channel, date):
    """What airs on a date, in time order: (start seconds, type, contentid,
    title, plan block category)."""
    items = []
    _ROWINFO.clear()
    for r in dayschedule(channel, date):
        _ROWINFO[r["start"]] = {"id": r.get("id"), "length": r.get("length")}
        title = r["showtitle"] if not r["episodetitle"] else f"{r['showtitle']} - {r['episodetitle']}"
        items.append((r["start"], r["type"], r["contentid"], title, r.get("category")))
    return items


def buildday(channel, date):
    """One build at a time per channel and weekday: a second build of the same
    day would start by deleting the first one's clips (they share the temp
    folder), and the first would then join only part of a day."""
    import fcntl
    chdir = MEDIA_ROOT + "/ch" + chanstr(channel)
    os.makedirs(chdir + "/temp", exist_ok=True)
    day = _dayname(channel, date)
    lock = open(f"{chdir}/temp/.build-{day}.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        print(f"buildday: ERROR: channel {channel}'s {day} file is already being built (another build is "
              f"running); not starting a second one")
        return False
    try:
        return _buildday(channel, date)
    finally:
        lock.close()


def _buildday(channel, date):
    """Build a day (see _buildday1) with the day's clips cut BUILD_WORKERS at
    a time from one queue while the day is planned. If any clip fails or
    comes out another length than planned, the day is planned again the
    one-slot-at-a-time way, around what's really there: the clips already
    cut are reused (resume), so only what changed is cut."""
    if BUILD_WORKERS > 1:
        _PIPE.begin()
        try:
            return _buildday1(channel, date)
        except _Replan as ex:
            probs = ex.args[0]
            print(f"buildday: {len(probs)} clip{'s' if len(probs) > 1 else ''} didn't come out as planned ("
                  + "; ".join(probs[:5]) + ("; ..." if len(probs) > 5 else "")
                  + "); planning the day again around them", flush=True)
        finally:
            _PIPE.end()
    return _buildday1(channel, date)


def _buildday1(channel, date):
    """Build the day file for `date` (a datetime.date) from the schedule.

    Week = ISO week of the date (the schedule repeats yearly), day = its weekday.
    Each scheduled item is cut with commercials in its breaks. Every gap up to
    the next item's start time (and to midnight at the end) is filled with
    commercials, then bumpers, then a bumper (or the test card) cut to the exact remainder.
    Gaps are measured from what was actually cut, so the day stays on time
    to within a frame. Writes chNNN/<day>.ts. Returns True on success.
    """
    _CLIPCACHE["dir"] = None                     # only a playlist build turns it on
    _ALANG.clear()                       # audio choices are read fresh for each build
    try:
        windows = adwindows()
    except (Exception, SystemExit) as ex:  # e.g. MariaDB without the adwindows table yet
        print(f"buildday: WARNING: seasonal ad categories not read ({ex}); every commercial can air")
        windows = {}
    _ADSEASON.update(week=date.isocalendar()[1], windows=windows, held=None)
    try:
        level = compositelevel((getchannel(channel) or {}).get("composite"))
    except ValueError:
        level = None
    _COMPOSITE.update(filter=COMPOSITE.get(level), channel=level, shows={})
    try:
        _SCRAMBLE["style"] = scramblestyle((getchannel(channel) or {}).get("scramble"))
    except ValueError:
        _SCRAMBLE["style"] = None
    if _SCRAMBLE["style"]:
        print("buildday: channel is scrambled")
        scramblemaps()
    if level:
        print(f"buildday: composite filter {level}")
    _LOUD.clear()
    _STREAMS.clear()
    week = date.isocalendar()[1]
    day = _dayname(channel, date)
    chdir = MEDIA_ROOT + "/ch" + chanstr(channel)
    tempdir = chdir + "/temp"
    os.makedirs(tempdir, exist_ok=True)
    # Clips left by an earlier build of this day that stopped or failed are
    # kept: each one whose recorded recipe (DAY-...ts.key) matches what this
    # build needs is used as it is, so a rebuild only cuts what's missing.
    # The random choices (commercials, filler) are seeded by channel and date,
    # so a rebuild of the same day plans the same clips. Whatever isn't used
    # is deleted before the join.
    random.seed(f"lineartv/{channel}/{date.isoformat()}")
    _RESUME.update(made=set(), kept=0, keyed=0)
    _SHARED.update(hits=0, made=0)
    left = glob.glob(os.path.join(tempdir, day + "-*-segment-*.ts"))
    if left:
        print(f"buildday: {len(left)} clips left from an earlier build of {day}; matching ones are reused")

    chan = getchannel(channel)
    logo = logogeometry(chan) if chan else None
    if logo:
        print(f"buildday: logo {os.path.basename(logo['path'])} for {logo['secs']:g}s once per programme")
    if playlist.isplaylist(chan):
        return buildplaylistloop(channel, chan, day, logo)
    items = getdayschedule(channel, date)
    print(f"buildday: channel {channel}, {date} (week {week}, {day}): {len(items)} scheduled items")

    # the plan, for the blocks' ad categories and OPs
    try:
        import schedule
        blocks = schedule.planrows(channel)
        try:
            seasonname = (schedule.seasonof(channel, week) or (None, None))[1]
        except SystemExit:
            seasonname = None
    except Exception:
        blocks, seasonname = [], None

    pos = 0.0                                          # actual length cut so far
    reuse = {}                                         # clips already cut in this build

    def fillto(target, tag, what):
        """Commercials and filler from where the cutting has got to up to
        `target` seconds; returns the new position."""
        nonlocal pos
        gap = target - pos
        if gap > FRAME / 2:
            made = mkclips(channel, day, f"{tag}a", planfill(gap, blockadcats(blocks, day, seasonname, pos)), reuse)
            pos += madelen(made)
            # A bumper (or the test card) cut to the rest. Cuts land on whole
            # frames, so measure and top up (a few frames at most) until within
            # half a frame.
            for attempt in range(3):
                rest = target - pos
                if rest < FRAME / 2:
                    break
                made = mkclips(channel, day, f"{tag}b{attempt}", planrest(rest), reuse)
                if not made:
                    break
                pos += madelen(made)
            if target - pos > 1:
                print(f"buildday: WARNING: {target - pos:.1f}s unfilled before {what} (no bumpers or test card in the library?)")
        return pos

    # News slots: the last seconds of each block that has one. The airing that
    # ends the block leaves them out of its commercials; the slot itself is
    # built as commercials (played when there's no newscast) and listed in
    # DAY.news.json for the streamer, which plays the newest newscast there.
    musicstart(channel, date)
    findpairs(items)
    news, reserve = newsslots_for(blocks, day, seasonname, items)
    items = sorted(items + [(t, "news", None, f"news ({n}s)", None) for t, n in news], key=lambda x: x[0])
    nonews = set()                                     # slots dropped: the show before had no room

    END = (DAYSECONDS, None, None, "end of day", None)
    for i, (start, stype, contentid, title, slotcat) in enumerate(items + [END]):
        if start > DAYSECONDS:
            print(f"buildday: skipping {title}: starts after midnight")
            continue
        if stype == "news" and start in nonews:
            continue                                   # dropped: the next item's filler covers its time
        if start in _PAIRMEMBERS:
            continue                                   # built with its slot's first episode
        gap = start - pos
        if gap < -FRAME:
            print(f"buildday: WARNING: running {-gap:.1f}s late before {title}")
        fillto(start, f"{i:03d}", title)
        if stype is None:
            break
        if stype == "news":
            length = dict(news)[start]
            fillto(start + length, f"{i:03d}n", "the end of the news slot")
            print(f"buildday: {start // 3600:02d}:{(start % 3600) // 60:02d}:{start % 60:02d} news slot, {length}s "
                  f"(the newest newscast plays here; these commercials if there's none)")
            continue
        if stype == "dark":
            info = _ROWINFO.get(start) or {}
            nxt = next((x[0] for x in items[i + 1:] if x[0] > start), DAYSECONDS)
            end = min(start + int(info.get("length") or 0) or nxt, nxt, DAYSECONDS)
            block = blockat(blocks, day, seasonname, start)
            try:
                import schedule as _sched
                screen = _sched.darkcat(slotcat or (block or {}).get("category"))
            except Exception:
                screen = None
            screen = screen or "snow"
            carryon = start == 0 and darkneighbour(channel, date, True)
            carriedon = end >= DAYSECONDS and darkneighbour(channel, date, False)
            off = None if carryon else signclip(block, "signoff")
            on = None if carriedon else signclip(block, "signon")
            if on and (off[2] if off else 0) + on[2] > end - start:
                print(f"buildday: WARNING: {title}: the sign-on clip doesn't fit in the block too; left out")
                on = None
            if off and off[2] > end - start:
                print(f"buildday: WARNING: {title}: the sign-off clip is longer than the block; left out")
                off = None
            if off:
                pos += madelen(mkclips(channel, day, f"{i:03d}d", [["signoff", off[0], off[1]]], reuse))
            target = end - (on[2] if on else 0)
            for attempt in range(3):                   # whole frames: measure and top up
                rest = target - pos
                if rest < FRAME / 2:
                    break
                made = mkclips(channel, day, f"{i:03d}k{attempt}", plandark(screen, rest), reuse)
                if not made:
                    break
                pos += madelen(made)
            if on:
                pos += madelen(mkclips(channel, day, f"{i:03d}s", [["signon", on[0], on[1]]], reuse))
            hm = lambda t: f"{int(t) // 3600:02d}:{(int(t) % 3600) // 60:02d}"
            print(f"buildday: {hm(start)}-{hm(end)} off the air ({screen}): "
                  + ("carries on from yesterday" if carryon else f"sign-off #{off[0]}" if off else "no sign-off")
                  + ", " + ("carries on into tomorrow" if carriedon else f"sign-on #{on[0]}" if on else "no sign-on"))
            continue
        if stype == "music":
            info = _ROWINFO.get(start) or {}
            slotlen = int(info.get("length") or 1800)
            block = blockat(blocks, day, seasonname, start)
            try:
                import schedule as _sched
                only = _sched.musiccat(slotcat or (block or {}).get("category"))
            except Exception:
                only = None
            only = only or None
            if block and block.get("adtime") is not None:
                adtime, adwhy = int(block["adtime"]), "the block's"
            else:
                adtime = usualadtime(channel)
                adwhy = (f"the channel's usual, from {_MUSIC['usualfrom']} programmes" if _MUSIC.get("usualfrom")
                         else "the default")
            adtime = adtime * slotlen / 1800
            room = reserve.get(start, 0)
            segtable, picked = musichalfhour(channel, date, start, slotlen - adtime - room, only)
            if not segtable:
                print(f"buildday: WARNING: {title}: no music videos{f' in category {only!r}' if only else ''} "
                      f"to play; the slot airs filler")
                continue
            themed = ""
            if block and block.get("opid") and block["start"] == start:
                try:
                    themed = addblockop(segtable, block["opid"], slotlen - room, title)
                except Exception as e:
                    print(f"buildday: ERROR: the block's OP before {title}: {e}")
            tally = {}
            tags = blockadcats(blocks, day, seasonname, start)
            try:
                insertcom(segtable, tags, tally, reserve=room, slotlen=slotlen)
            except (TypeError, IndexError) as e:
                print(f"buildday: no commercial break for {title}: {e}")
            logos = {}
            if logo:
                spot = picklogo([["show"] + sg[1:] if sg[0] == "music" else sg for sg in segtable], logo["secs"],
                                random.Random(f"{channel}/{date}/{start}"))
                logos = {k: dict(logo, at=at) for k, at in spot.items()}
            made = mkclips(channel, day, f"{i:03d}c", segtable, reuse, logos)
            pos += madelen(made)
            musicaired(channel, date, start, picked, info.get("id"))
            vlen = sum(v[3] for v in musicpool(only) if v[0] in {c for c, _ in picked})
            print(f"buildday: {start // 3600:02d}:{(start % 3600) // 60:02d} {title}{themed}: {len(picked)} videos "
                  f"({fmtsecs(vlen)}; commercials {fmtsecs(adtime)}, {adwhy})"
                  + (f"; {tally['ads']} ads from {describetags(tags)}" if tally.get("ads") else ""))
            continue
        if contentid is None:
            print(f"buildday: WARNING: {title} has no contentid, skipped")
            continue
        pair = _PAIRS.get(start)
        slotsec = pair["slot"] if pair else gettimeslotlen(contentid)
        segtable = []
        eps = [(contentid, title)] + [(c, t) for _, c, t in (pair["members"] if pair else [])]
        for cid, etitle in eps:
            part = loadshow(cid)
            if not part:
                print(f"buildday: WARNING: {etitle} (content {cid}) has no segments, skipped")
                continue
            src = getclipinfo(cid)
            if not src or not src[1] or not os.path.isfile(src[1]):
                print(f"buildday: ERROR: {etitle} (content {cid}): its file is missing "
                      f"({src[1] if src else '?'}); skipped, its slot gets filler")
                continue
            segtable.extend(part)
        if not segtable:
            continue
        if pair:
            title = title + "".join(f" + {t.split(' - ', 1)[-1]}" for _, t in eps[1:])
            if len(eps) < 2:
                print(f"buildday: WARNING: {title}: its show airs {len(pair['members']) + 1} episode(s) in its "
                      f"{slotsec // 60}-minute slot, the schedule has only this one here")
            if gettablelen(segtable) > slotsec + FRAME:
                print(f"buildday: WARNING: {title}: the episodes are {fmtsecs(gettablelen(segtable))} together, "
                      f"longer than their {slotsec // 60}-minute slot (the day runs late)")
        tally = {}
        if stype == "infomercial":
            # one piece: no breaks between its parts, only at the end of its slot
            segtable[:-1] = [s[:3] + ["join"] for s in segtable[:-1]]
        tags = combinetags(contentadcats(contentid), blockadcats(blocks, day, seasonname, start))
        try:
            themed = addthemes(segtable, contentid, slotsec, title)
        except Exception as e:
            themed = ""
            print(f"buildday: ERROR: OP/ED for {title}: {e}")
        block = blockat(blocks, day, seasonname, start)
        if block and block.get("opid") and block["start"] == start:   # this airing opens its block
            try:
                themed += addblockop(segtable, block["opid"], slotsec, title)
            except Exception as e:
                print(f"buildday: ERROR: the block's OP before {title}: {e}")
        room = reserve.get(start, 0)
        if room:
            slotlen = slotsec
            if gettablelen(segtable) > slotlen - room + FRAME:
                print(f"buildday: WARNING: no news after {title}: the programme leaves "
                      f"{max(0, slotlen - gettablelen(segtable)):.0f}s of commercials, the news needs {room}s")
                nonews.add(start + int(slotlen) - room)
                room = 0
        try:
            insertcom(segtable, tags, tally, slotid=contentid, reserve=room, slotlen=slotsec)
        except (TypeError, IndexError) as e:
            print(f"buildday: no commercial breaks for {title}: {e}")
        logos = {}
        if logo:
            # same spot every time this day is rebuilt
            spot = picklogo(segtable, logo["secs"], random.Random(f"{channel}/{date}/{start}"))
            logos = {k: dict(logo, at=at) for k, at in spot.items()}
        made = mkclips(channel, day, f"{i:03d}c", segtable, reuse, logos)
        pos += madelen(made)
        ads = (f"; {tally['ads']} ads from {describetags(tags)}"
               + (f" ({tally['repeats']} repeats)" if tally.get("repeats") else "")) if tally else ""
        print(f"buildday: {start // 3600:02d}:{(start % 3600) // 60:02d} {title}{themed}"
              + (f" (logo in part {list(logos)[0] + 1} at {list(logos.values())[0]['at']:.0f}s)" if logos else "")
              + ads)

    if _PLAN["active"]:
        raise _PlanDone()
    _PIPE.finish()                                     # every clip cut, as planned (else: _Replan)
    gone = pruneclipcache(sharedcachedir(), days=SHARED_CACHE_DAYS) if os.path.isdir(sharedcachedir()) else 0
    print(f"buildday: cut {pos:.3f}s (target {DAYSECONDS}s); reused {reuse.get('_count', 0)} "
          f"repeated clips instead of cutting them again; {_SHARED['hits']} from the shared clip cache, "
          f"{_SHARED['made']} cut and kept there"
          + (f" ({gone} unused for {SHARED_CACHE_DAYS} days deleted)" if gone else "")
          + (f"; {_RESUME['kept']} clips kept from the earlier build" if _RESUME["kept"] else "") + "; joining")
    dropstale(tempdir, day)
    ok = mkstream(channel, day, cleanup=True)
    if ok:
        writenewsslots(channel, day, [sl for sl in news if sl[0] not in nonews])
    return ok


# ---------------------------------------------------------------------------
# Music videos: a 'music' plan block is scheduled as half-hour slots
# (schedule.schedmusic); each build fills each slot with videos, then the
# commercials at the end
# ---------------------------------------------------------------------------
MUSIC_ADS_DEFAULT = 480      # commercial seconds per half hour when the channel has no shows to go by
MUSIC_SLACK = 20             # seconds a half hour's videos may run past their share (out of the commercials)
MUSICPLAYS_DAYS = 400        # airings older than this are forgotten
_MUSIC = {}                  # per build: pools, last airings, the usual commercial time


def usualadtime(channel):
    """The commercial time (seconds per half hour) the channel's shows and
    movies usually get: the median over the episodes and movies in its
    schedule of what their slot leaves after the programme. MUSIC_ADS_DEFAULT
    if it has none."""
    if "usual" in _MUSIC:
        return _MUSIC["usual"]
    ids = [r[0] for r in dbquery("SELECT DISTINCT contentid FROM schedule WHERE channel = %s AND contentid IS NOT NULL "
                                 "AND type IN ('show', 'movie')", (int(channel),))]
    per = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for slot, segs in dbquery("SELECT timeslotlen, segments FROM content WHERE id IN ("
                                  + ", ".join(["%s"] * len(chunk)) + ")", tuple(chunk)):
            segs = (segs or "").strip()
            if not slot or not segs or segs.lower() == "autogen":
                continue
            try:
                prog = sum(getlen(part.strip()) for part in segs.split(";") if part.strip())
            except (ValueError, IndexError):
                continue
            if 0 < prog <= slot:
                per.append((slot - prog) * 1800 / slot)
    if per:
        per.sort()
        mid = per[len(per) // 2] if len(per) % 2 else (per[len(per) // 2 - 1] + per[len(per) // 2]) / 2
        _MUSIC["usual"] = int(round(mid / 15) * 15)
        _MUSIC["usualfrom"] = len(per)
    else:
        _MUSIC["usual"], _MUSIC["usualfrom"] = MUSIC_ADS_DEFAULT, 0
    return _MUSIC["usual"]


def musicpool(only):
    """The music videos a block can play: [(id, title, segments, length)],
    those in category `only` if given; files that are missing are left out."""
    key = ("pool", only)
    if key not in _MUSIC:
        rows = [r for r in dbquery("SELECT id, segments, category, sourcepath, title FROM content "
                                   "WHERE type = 'musicvideo' ORDER BY id") if not only or hascat(r[2], only)]
        titles = {r[0]: r[4] for r in rows}
        pool = []
        for cid, segs, _ in present([r[:4] for r in rows], "music video"):
            segs = (segs or "").strip()
            try:
                parts = [p.strip() for p in segs.split(";") if p.strip()] if segs.lower() != "autogen" else []
                length = sum(getlen(p) for p in parts)
            except (ValueError, IndexError):
                parts, length = [], 0
            if not parts or length <= 0:
                print(f"buildday: WARNING: music video #{cid} has no segments to play; not used")
                continue
            pool.append((cid, titles[cid] or f"#{cid}", parts, length))
        _MUSIC[key] = pool
    return _MUSIC[key]


def _artist(title):
    return (title or "").split(" - ")[0].strip().lower()


def musichalfhour(channel, date, start, room, only):
    """The music videos for one slot: up to `room` seconds of them (plus
    MUSIC_SLACK), the ones that have gone longest without airing on this
    channel first (never-aired ones first, at random), so every one airs
    before any repeats; never the same artist twice in a row if another fits.
    Returns (segtable rows, [(id, title)]): the videos run straight into each
    other, so the only break is after the last."""
    pool = musicpool(only)
    if not pool:
        return [], []
    last = _MUSIC.setdefault("last", {})
    rnd = random.Random(f"music/{channel}/{date}/{start}")
    order = sorted(pool, key=lambda v: (last.get(v[0], ("", -1)), rnd.random()))
    picked, total, prev = [], 0.0, _MUSIC.get("prevartist")
    for strict in (True, False):
        for v in order:
            if v in picked or total + v[3] > room + MUSIC_SLACK:
                continue
            if strict and _artist(v[1]) == prev and len(pool) > 1:
                continue
            picked.append(v)
            total += v[3]
            prev = _artist(v[1])
        if total >= room * 0.8 or not picked and not strict:
            break
    for v in picked:
        last[v[0]] = (date.isoformat(), start)
    _MUSIC["prevartist"] = prev
    rows = [["music", v[0], part, "join"] for v in picked for part in v[2]]
    if rows:
        rows[-1] = rows[-1][:3]          # the break comes after the last video
    return rows, [(v[0], v[1]) for v in picked]


def musicstart(channel, date):
    """At the start of a build: forget this day's earlier picks (a rebuild picks
    again, the same way) and very old airings, and read when each video last aired."""
    _MUSIC.clear()
    if _PLAN["active"]:
        rows = dbquery("SELECT contentid, airdate, start FROM musicplays WHERE channel = %s AND airdate <> %s",
                       (int(channel), date.isoformat()))
    else:
        dbexec("DELETE FROM musicplays WHERE channel = %s AND (airdate = %s OR airdate < %s)",
               (int(channel), date.isoformat(), (date - timedelta(days=MUSICPLAYS_DAYS)).isoformat()))
        rows = dbquery("SELECT contentid, airdate, start FROM musicplays WHERE channel = %s", (int(channel),))
    last = {}
    for cid, airdate, start in rows:
        k = (str(airdate)[:10], int(start))
        if k > last.get(cid, ("", -1)):
            last[cid] = k
    _MUSIC["last"] = last


def musicaired(channel, date, start, picked, rowid):
    """Note a slot's videos: when each aired (for the next picks), and their
    titles in the schedule row's description (the guide lists them)."""
    if _PLAN["active"] or not picked:
        return
    for cid, _ in picked:
        dbexec("INSERT INTO musicplays (channel, contentid, airdate, start) VALUES (%s, %s, %s, %s)",
               (int(channel), int(cid), date.isoformat(), int(start)))
    if rowid is not None:
        dbexec("UPDATE schedule SET episodedes = %s WHERE id = %s", ("; ".join(t for _, t in picked), rowid))


NEWS_FILE_EXTS = (".mp4", ".mkv", ".mov", ".ts", ".m4v", ".avi", ".mpg", ".webm")


def newsslots_for(blocks, day, seasonname, items):
    """This day's news slots [(start, seconds)] (the end of each block with
    plan.news) and {airing start: seconds to reserve} for the airings that
    end those blocks. A slot an airing would run into is left out."""
    news, reserve = [], {}
    mine = [b for b in blocks if b.get("news") and day in b["days"]
            and (b["season"] is None or b["season"] == seasonname)]
    for b in mine:
        if blockat(blocks, day, seasonname, b["end"] - 1) is not b:      # another block wins that time
            continue
        n = int(b["news"])
        t = int(b["end"]) - n
        if t <= int(b["start"]):
            continue
        clash = None
        for start, stype, contentid, title, _ in items:
            if start in _PAIRMEMBERS:
                continue                               # built with the slot's first episode
            try:
                end = start + int(_PAIRS[start]["slot"] if start in _PAIRS else
                                  gettimeslotlen(contentid) if contentid else
                                  (_ROWINFO.get(start) or {}).get("length") or 0)
            except Exception:
                end = start
            if end == b["end"] and start < t:
                reserve[start] = n                     # ends the block: its commercials make room
            elif start < b["end"] and end > t:
                clash = title
        if clash:
            print(f"buildday: WARNING: no news at {fmtsecs(t)}: {clash} runs into the slot")
            continue
        news.append((t, n))
    return sorted(news), reserve


def writenewsslots(channel, day, news):
    """DAY.news.json next to the day file: where its news slots are."""
    path = f"{MEDIA_ROOT}/ch{chanstr(channel)}/{day}.news.json"
    try:
        if news:
            with open(path + ".tmp", "w") as f:
                json.dump([{"start": t, "length": n} for t, n in news], f)
            os.replace(path + ".tmp", path)
        elif os.path.exists(path):
            os.remove(path)
    except OSError as ex:
        print(f"buildday: WARNING: couldn't record the news slots: {ex}")


def fmtsecs(t):
    t = int(t)
    return f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}"


def buildplaylistloop(channel, chan, day, logo):
    """A playlist channel's loop: every clip of its list once, back to back
    (no commercials or filler), joined into chNNN/loop.ts, which the stream
    plays round and round. chNNN/loop.json records where each clip sits, from
    what was actually cut, and the list's signature, so the nightly build
    knows when the list has changed. The clips stay in the channel's clip
    cache, so a change to the list only encodes what's new."""
    cl = playlist.clips(channel, fresh=True)
    seq = playlist.looporder(channel, chan, len(cl))
    sig = playlist.signature(channel, chan)
    print(f"buildday: channel {channel}: playlist loop, {playlist.ORDERS[playlist.playorder(chan)]}, "
          f"{playlist.describe(channel)}")
    if not cl:
        print("buildday: ERROR: the playlist has nothing playable (empty list, or its files are missing)")
        return False
    pos, reuse, index = 0.0, {}, []
    cachedir = MEDIA_ROOT + "/ch" + chanstr(channel) + "/cache"
    os.makedirs(cachedir, exist_ok=True)
    _CLIPCACHE.update(dir=cachedir, hits=0, made=0, used=set())
    for i, k in enumerate(seq):
        c = cl[k]
        cid = c["id"] if c["kind"] == "content" else virtualid(c["path"])
        segtable = [["show" if c["kind"] == "content" else "clip", cid, f"{lo:.3f}-{hi:.3f}"] for lo, hi in c["parts"]]
        logos = {}
        if logo and c["length"] >= logo["secs"] + 10:
            # the same spot every time, so its cached copy stays good
            spot = picklogo([["show"] + seg[1:] for seg in segtable], logo["secs"],   # folder clips too
                            random.Random(f"{channel}/{c['key']}/{segtable[0][2]}"))
            logos = {n: dict(logo, at=at) for n, at in spot.items()}
        made = mkclips(channel, day, f"p{i:05d}", segtable, reuse, logos)
        got = madelen(made)
        title = c["showtitle"] + (f" - {c['episodetitle']}" if c["episodetitle"] else "")
        if got <= 0:
            print(f"buildday: WARNING: {title} couldn't be cut; left out of the loop")
            continue
        index.append({"key": c["key"], "start": round(pos, 6), "length": round(got, 6)})
        print(f"buildday: {fmtsecs(pos)} {title}", flush=True)
        pos += got
    if _PLAN["active"]:
        raise _PlanDone()
    _PIPE.finish()                                     # every clip cut, as planned (else: _Replan)
    if not index:
        print("buildday: ERROR: none of the playlist's clips could be cut")
        _CLIPCACHE["dir"] = None
        return False
    # kept: every cached clip this loop uses, including ones whose copy came from an earlier build
    inodes = set()
    for f in glob.glob(os.path.join(MEDIA_ROOT + "/ch" + chanstr(channel) + "/temp", day + "-*-segment-*.ts")):
        try:
            inodes.add(os.stat(f).st_ino)
        except OSError:
            pass
    keep = set(_CLIPCACHE["used"])
    for f in glob.glob(os.path.join(cachedir, "*.ts")):
        try:
            if os.stat(f).st_ino in inodes:
                keep.add(f)
        except OSError:
            pass
    gone = pruneclipcache(cachedir, keep=keep)
    print(f"buildday: loop {fmtsecs(pos)} long, {len(index)} clips; {_CLIPCACHE['hits']} from the clip cache, "
          f"{_CLIPCACHE['made']} encoded and kept, {reuse.get('_count', 0)} repeats linked"
          + (f"; {gone} cached clips no longer in the list deleted" if gone else "") + "; joining")
    _CLIPCACHE["dir"] = None
    dropstale(MEDIA_ROOT + "/ch" + chanstr(channel) + "/temp", day)
    if not mkstream(channel, day, cleanup=True):
        return False
    _, jsonpath = playlist.loopfiles(channel, MEDIA_ROOT)
    with open(jsonpath + ".tmp", "w") as f:
        json.dump({"version": 1, "length": round(pos, 6), "signature": sig,
                   "order": playlist.playorder(chan), "built": datetime.now().isoformat(timespec="seconds"),
                   "clips": index}, f)
    os.replace(jsonpath + ".tmp", jsonpath)
    _LOOPINFO.pop(int(channel), None)
    return True


def loopuptodate(channel, chan=None):
    """Is the channel's loop built, and built from its list as it is now?"""
    chan = chan or getchannel(channel)
    idx = playlist.loopindex(channel, MEDIA_ROOT)
    return bool(idx) and os.path.exists(playlist.loopfiles(channel, MEDIA_ROOT)[0]) \
        and idx.get("signature") == playlist.signature(channel, chan)


def _dayname(channel, date, chan=False):
    """The temp/output name of a build: the weekday, or 'loop' for a playlist channel."""
    if chan is False:
        try:
            chan = getchannel(channel)
        except Exception:
            chan = None
    return "loop" if playlist.isplaylist(chan) else DAYNAMES[date.weekday()]


def _buildjobs():
    try:
        return max(1, int(os.environ.get("LINEARTV_BUILD_JOBS") or 2))
    except ValueError:
        return 2


def nightly(channels=None, today=None, jobs=None):
    """Run once a day, shortly after midnight, for each channel:
    regenerate the next season's schedule if it starts within a week (see
    schedule.py), build today's file first if it's missing (e.g. a new
    channel), build tomorrow's file, and delete yesterday's.
    jobs: how many channels are built at the same time, each in its own
    process (LINEARTV_BUILD_JOBS, default 2). Returns the failed channels."""
    today = today or datetime.now().date()
    if not channels:
        channels = enabledchannels()
    jobs = _buildjobs() if jobs is None else max(1, jobs)
    if jobs == 1 or len(channels) <= 1:
        return _nightlychannels(channels, today)
    return _nightlyparallel(channels, today, jobs)


def _nightlycmd(channel, today):
    """The command that builds one channel's nightly files (a process of its own)."""
    return [sys.executable, "-u", os.path.abspath(__file__), "nightly", "--jobs", "1",
            "--date", today.isoformat(), str(channel)]


def _nightlyparallel(channels, today, jobs):
    """Up to `jobs` channels at once, one process each; their output is passed
    on line by line, each line marked with its channel."""
    print(f"nightly: building {len(channels)} channels, {jobs} at a time", flush=True)
    pending, running, failed = list(channels), {}, []
    lock = threading.Lock()

    def relay(channel, proc):
        for line in proc.stdout:
            with lock:
                print(f"[ch {channel}] {line.rstrip()}", flush=True)

    while pending or running:
        while pending and len(running) < jobs:
            channel = pending.pop(0)
            proc = subprocess.Popen(_nightlycmd(channel, today), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, bufsize=1)
            t = threading.Thread(target=relay, args=(channel, proc), daemon=True)
            t.start()
            running[channel] = (proc, t)
        time.sleep(0.5)
        for channel, (proc, t) in list(running.items()):
            if proc.poll() is not None:
                t.join()
                del running[channel]
                if proc.returncode != 0:
                    failed.append(channel)
    if failed:
        print(f"nightly: failed for channel{'s' if len(failed) > 1 else ''} {', '.join(map(str, sorted(failed)))}",
              flush=True)
    return failed


def _nightlychannels(channels, today):
    """One channel after another, in this process."""
    import schedule
    failed = []
    for channel in channels:
        # one channel's failure mustn't stop the others getting tomorrow's file
        try:
            chdir = MEDIA_ROOT + "/ch" + chanstr(channel)
            chan = getchannel(channel)
            if playlist.isplaylist(chan):
                # one loop file, played round and round: built again only when the list changed
                if loopuptodate(channel, chan):
                    print(f"nightly: channel {channel}: playlist loop up to date, nothing to build", flush=True)
                elif not buildday(channel, today):
                    raise RuntimeError("the playlist loop wasn't built")
                for d in DAYNAMES:                         # day files from before it played a loop
                    old = f"{chdir}/{d}.ts"
                    if os.path.exists(old) and os.path.exists(playlist.loopfiles(channel, MEDIA_ROOT)[0]):
                        os.remove(old)
                        print(f"nightly: deleted {old} (the channel plays its loop)")
                print(f"nightly: channel {channel} done", flush=True)
                continue
            schedule.regenerate_if_due(channel, today)
            if not os.path.exists(f"{chdir}/{DAYNAMES[today.weekday()]}.ts"):
                if not buildday(channel, today):
                    raise RuntimeError(f"today's file ({today}) wasn't built")
            if not buildday(channel, today + timedelta(days=1)):
                raise RuntimeError(f"tomorrow's file ({today + timedelta(days=1)}) wasn't built")
            old = f"{chdir}/{DAYNAMES[(today - timedelta(days=1)).weekday()]}.ts"
            if os.path.exists(old):
                os.remove(old)
                print(f"nightly: deleted {old}")
            print(f"nightly: channel {channel} done", flush=True)
        except (Exception, SystemExit) as ex:
            import traceback
            traceback.print_exc()
            print(f"nightly: channel {channel} FAILED: {ex}", flush=True)
            failed.append(channel)
    if failed:
        print(f"nightly: failed for channel{'s' if len(failed) > 1 else ''} {', '.join(map(str, failed))}", flush=True)
    return failed

# ---------------------------------------------------------------------------
# Serving channels
# ---------------------------------------------------------------------------
# servechannel ports: channel N is served at http://<server>:HTTP_BASE_PORT+N/
# (channel 1 -> 8001). Internally ffmpeg feeds the relay on loopback UDP
# RELAY_BASE_PORT+N.
HTTP_BASE_PORT = 8000
RELAY_BASE_PORT = 15000

# How much a slow client may fall behind before it is dropped
# (in UDP datagrams of 1316 bytes; 3000 is ~4 MB, several seconds of video).
CLIENT_QUEUE = 3000


class _Relay:
    """Receives the channel's MPEG-TS on loopback UDP and copies it to every
    connected HTTP client. It outlives each ffmpeg run, so clients stay
    connected through midnight changeovers and restarts."""

    def __init__(self, udpport):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        self.sock.bind(("127.0.0.1", udpport))
        self.sock.settimeout(1.0)          # so run() notices close() within a second
        self.clients = set()
        self.lock = threading.Lock()
        self.closed = threading.Event()

    def add(self):
        q = queue.Queue(maxsize=CLIENT_QUEUE)
        q.dead = False
        with self.lock:
            self.clients.add(q)
        return q

    def remove(self, q):
        with self.lock:
            self.clients.discard(q)

    def count(self):
        with self.lock:
            return len(self.clients)

    def close(self):
        """Stop relaying and disconnect every client. run() releases the UDP
        port within a second (closing a socket another thread is blocked
        reading from wouldn't free it on Linux)."""
        self.closed.set()
        with self.lock:
            for q in self.clients:
                q.dead = True
            self.clients.clear()

    def run(self):
        try:
            while not self.closed.is_set():
                try:
                    data = self.sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    return
                self._send(data)
        finally:
            self.sock.close()

    def _send(self, data):
        with self.lock:
            clients = list(self.clients)
        for q in clients:
            try:
                q.put_nowait(data)
            except queue.Full:
                q.dead = True            # too far behind: its handler closes it
                self.remove(q)


GUIDE_PATHS = ("/epg.xml", "/guide.xml", "/xmltv.xml")
GUIDE_DAYS = 3


def channelguide(channel, days=GUIDE_DAYS):
    """This channel's XMLTV guide (bytes), today and the next days; the same
    as guide.py's and the tuner's, channel id 'N.lineartv'."""
    import guide
    import xml.etree.ElementTree as ET
    chan = getchannel(channel)
    doc = guide.buildxmltv(days=days, channels=[chan])
    ET.indent(doc)
    out = io.BytesIO()
    out.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n')
    doc.write(out, encoding="utf-8")
    return out.getvalue()


def _hungup(conn):
    """Has the client closed its end? (Readable with nothing to read.)"""
    try:
        readable, _, _ = select.select([conn], [], [], 0)
        if not readable:
            return False
        return conn.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def _client(handler):
    """Who is asking: the address, or for a request through a reverse proxy on
    this machine (Apache), the address the proxy says it came from; and
    their player, as it names itself."""
    who = handler.client_address[0]
    fwd = handler.headers.get("X-Forwarded-For", "")
    if fwd and (who.startswith("127.") or who == "::1"):
        who = fwd.split(",")[0].strip() + " (via proxy)"
    agent = " ".join(handler.headers.get("User-Agent", "").split())[:80]
    return who, agent


RECONNECT_AT = (23, 59, 59)   # server time every connection is closed at, for the daily reconnect
MIDNIGHT_MIN_AGE = 300     # a connection this new (seconds) isn't closed then


def _makehandler(relay, channel):
    class Handler(BaseHTTPRequestHandler):
        def _guide(self, body=True):
            try:
                data = channelguide(channel)
            except (Exception, SystemExit) as ex:
                print(f"servechannel {channel}: guide failed: {ex}", flush=True)
                self.send_error(500, "guide not available")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if body:
                self.wfile.write(data)

        def do_HEAD(self):
            if self.path.split("?")[0].lower() in GUIDE_PATHS:
                return self._guide(body=False)
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.end_headers()

        def do_GET(self):
            if self.path.split("?")[0].lower() in GUIDE_PATHS:
                return self._guide()
            q = relay.add()
            who, agent = _client(self)
            began = time.monotonic()
            midnight = False
            print(f"servechannel {channel}: {who} connected" + (f" [{agent}]" if agent else "")
                  + f" ({relay.count()} watching)", flush=True)
            try:
                # a client that stops reading gets dropped: keep the kernel's
                # buffer per client small, and give up on a write after 15s
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
                self.connection.settimeout(15)
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                while not q.dead:
                    # MPEG-TS timestamps wrap every 26.5 hours and FFmpeg only
                    # keeps correcting a wrap until the clock gets back to just
                    # before where the connection started, so a player
                    # connected longer than that freezes for a moment. Every
                    # connection is closed a second before midnight (this
                    # server's clock) and the boxes reconnect at once: a second
                    # of black then, never a freeze at a random time.
                    lt = time.localtime()
                    if (lt.tm_hour, lt.tm_min, lt.tm_sec) >= RECONNECT_AT \
                            and time.monotonic() - began > MIDNIGHT_MIN_AGE:
                        midnight = True
                        break
                    try:
                        data = q.get(timeout=1)
                    except queue.Empty:
                        # silence (between ffmpeg runs, or the channel isn't airing):
                        # nothing is written, so a client that hung up would never
                        # be noticed by a failed write and would pile up; look
                        if _hungup(self.connection):
                            break
                        continue
                    self.wfile.write(data)
            except OSError:
                pass                             # client went away
            finally:
                relay.remove(q)
                why = ("disconnected (channel stopped)" if relay.closed.is_set() else
                       "too slow, dropped" if q.dead else
                       "closed for the daily reconnect" if midnight else "disconnected")
                print(f"servechannel {channel}: {who} {why} after {fmtsecs(time.monotonic() - began)} "
                      f"({relay.count()} watching)", flush=True)

        def log_message(self, *args):
            pass                                 # connects/disconnects are logged above

    return Handler


def servechannel(channel, port=None, stop=None):
    """Run a channel as a live stream that clients pull over HTTP.

    Channel N is at http://<server>:8000+N/ (any path), and its XMLTV guide
    at http://<server>:8000+N/epg.xml (or guide.xml, xmltv.xml). Any number of Pis or
    other players (mpv, VLC) can tune in at any time; they get the channel as
    it is airing right now. Runs streamchannel underneath, so the stream
    follows the clock, changes day files at midnight and restarts ffmpeg if
    it fails, without disconnecting anyone.

    Normally run for every enabled channel by servechannels (python3
    playout.py serve). By hand: python3 playout.py serve CHANNEL [PORT].
    Stops when `stop` (a threading.Event) is set, or with Ctrl+C.
    """
    channel = int(channel)
    port = int(port) if port else HTTP_BASE_PORT + channel
    relayport = RELAY_BASE_PORT + channel

    relay = _Relay(relayport)
    relaythread = threading.Thread(target=relay.run, daemon=True)
    relaythread.start()
    httpd = ThreadingHTTPServer(("", port), _makehandler(relay, channel))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    newsstop = threading.Event()
    threading.Thread(target=watchnews, args=(channel, newsstop), daemon=True).start()
    print(f"servechannel {channel}: serving on http://<this server>:{port}/", flush=True)
    try:
        streamchannel(channel, f"udp://127.0.0.1:{relayport}", stop)
    finally:
        newsstop.set()
        relay.close()                     # disconnects every client
        httpd.shutdown()
        httpd.server_close()
        relaythread.join(timeout=5)       # port released before anyone restarts the channel
        print(f"servechannel {channel}: stopped", flush=True)


def servechannels(poll=60):
    """Run every enabled channel (channels table), each on its own port.
    Every `poll` seconds it rereads the table: newly enabled channels start,
    disabled or removed ones stop, and any channel whose thread died (e.g.
    its port was busy) is started again. This is what linear-playout.service
    runs. Stop with Ctrl+C (or SIGTERM)."""
    import signal

    def _term(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)

    running = {}                                 # channel -> (thread, stop event)

    def start(ch):
        stop = threading.Event()

        def run():
            try:
                servechannel(ch, None, stop)
            except Exception as e:               # e.g. port already in use
                print(f"playout: channel {ch} failed: {e}; retrying at the next check", flush=True)
        t = threading.Thread(target=run, name=f"channel-{ch}", daemon=True)
        running[ch] = (t, stop)
        t.start()

    def halt(ch):
        t, stop = running.pop(ch)
        stop.set()
        t.join(timeout=15)

    print(f"playout: serving every enabled channel, rechecking every {poll}s", flush=True)
    try:
        while True:
            for ch, (t, _) in list(running.items()):
                if not t.is_alive():
                    running.pop(ch)
            try:
                wanted = set(enabledchannels())
            except Exception as e:
                print(f"playout: can't read the channels table ({e}); keeping the current ones", flush=True)
                wanted = set(running)
            for ch in sorted(set(running) - wanted):
                print(f"playout: channel {ch} disabled or removed, stopping", flush=True)
                halt(ch)
            for ch in sorted(wanted - set(running)):
                print(f"playout: starting channel {ch}", flush=True)
                start(ch)
            time.sleep(poll)
    except KeyboardInterrupt:
        print("playout: stopping all channels", flush=True)
        for ch in list(running):
            halt(ch)


LOOP_EPOCH = datetime(playlist.EPOCH.year, playlist.EPOCH.month, playlist.EPOCH.day)   # local midnight


def _loopplan(channel):
    """(loop.ts, its length) when the channel plays a playlist loop, else None.
    A playlist channel whose loop isn't built yet plays its day files."""
    loopts, loopjson = playlist.loopfiles(channel, MEDIA_ROOT)
    if not os.path.exists(loopts):
        return None
    try:
        if not playlist.isplaylist(getchannel(channel)):
            return None
    except Exception:
        pass                                  # the database unreachable: the loop file decides
    try:
        st = os.stat(loopjson)
        ident = (st.st_ino, st.st_mtime_ns)
    except OSError:
        return None
    got = _LOOPINFO.get(int(channel))
    if not got or got[0] != ident:
        idx = playlist.loopindex(channel, MEDIA_ROOT)
        if not idx:
            return None
        got = (ident, float(idx["length"]))
        _LOOPINFO[int(channel)] = got
    return loopts, got[1]


TS_START = 3600.0     # seconds: where each stream's timestamps start (see streamchannel)


def streamchannel(channel, dest=None, stop=None):
    """Play a channel's day files live, in step with the system clock.

    On start it picks today's file (by day of week) and seeks to the current
    time of day, so tuning in at 14:37 Wednesday starts wed.ts 14:37 in
    (first packet goes out ~0.1s after start, even on a 24h file). Each day
    is cut exactly at midnight and the next day's file starts at 0.

    If ffmpeg exits early (crash) or hangs (no progress for 10s), it is
    restarted at the right spot for the current time.

    Normally run through servechannel, which points dest at its HTTP relay.
    On its own it pushes UDP to dest (default multicast udp://239.255.0.N:5000).

    From the command line:  python3 playout.py stream CHANNEL [DEST]
    Stops when `stop` (a threading.Event) is set, or with Ctrl+C.
    """
    stop = stop or threading.Event()
    tag = f"streamchannel {channel}"
    chdir = MEDIA_ROOT + "/ch" + chanstr(channel)
    if dest is None:
        dest = f"udp://239.255.0.{int(channel)}:5000"
    sep = "&" if "?" in dest else "?"
    dest += sep + "pkt_size=1316"            # 7 TS packets per UDP datagram
    if "239." in dest and "ttl=" not in dest:
        dest += "&ttl=1"                     # keep multicast on the local network

    # Stream timeline: every ffmpeg run continues the timestamps from where
    # real time has got to since streamchannel started. Without this each
    # restart (midnight, crash) would jump the timestamps back to ~0 and the
    # Pi would see a broken stream instead of a simple cut.
    epoch = time.monotonic()
    # A run that is killed or crashes has already sent up to ~0.4s ahead of
    # real time, so after an abnormal end the next run's timeline starts a
    # little later to avoid overlapping (going backwards) on the clients.
    # The timeline starts at TS_START, not 0: a player's demuxer (ffmpeg's, in
    # mpv) follows the 33-bit wrap of MPEG-TS timestamps (every 26.5 hours)
    # only if the first timestamp it saw was more than 60 s in; a box that
    # reconnected in the first minute after a restart would otherwise stall
    # when the wrap came.
    tsmargin = TS_START
    donenews = set()                         # (day file, slot start)s already dealt with

    while not stop.is_set():
        loop = _loopplan(channel)
        if loop:
            # a playlist channel: its loop file round and round, positioned by the clock
            dayfile, length = loop
            now = datetime.now()
            offset = (now - LOOP_EPOCH).total_seconds() % length
            runfor = length - offset
            if runfor < 0.5:                  # the last instant of the loop: start it again
                stop.wait(runfor + 0.05)
                continue
            source, seek = dayfile, offset
            print(f"{tag}: {os.path.basename(dayfile)} from {fmtsecs(offset)} of {fmtsecs(length)} -> {dest}",
                  flush=True)
        else:
            now = datetime.now()
            daystart = now.replace(hour=0, minute=0, second=0, microsecond=0)
            midnight = daystart + timedelta(days=1)
            dayfile = f"{chdir}/{DAYNAMES[now.weekday()]}.ts"

            duration = gettime(dayfile) if os.path.exists(dayfile) else None
            if duration is None:
                print(f"{tag}: {dayfile} missing or unreadable, retrying in 30s", flush=True)
                stop.wait(30)
                continue

            # Take the clock again right before launching, so the ~0.2s ffprobe
            # above isn't counted. The seek itself takes ~50ms on a 24h file.
            now = datetime.now()
            offset = (now - daystart).total_seconds()
            untilmidnight = (midnight - now).total_seconds()
            if offset >= duration - 1 or untilmidnight < 0.5:
                # file is shorter than 24h, or it's the last instant of the day
                print(f"{tag}: nothing left in {dayfile}, waiting {untilmidnight:.1f}s for midnight", flush=True)
                stop.wait(max(untilmidnight, 0) + 0.05)
                continue

            # News slots: at a slot's start play the newest newscast instead of the
            # day file (whose commercials there stay as the stand-in); otherwise
            # run the day file only up to the next slot.
            slots = newsslots(dayfile)
            source, runfor, seek = dayfile, untilmidnight, offset
            for sl in slots:
                key = (dayfile, sl["start"])
                if key in donenews or not (sl["start"] - 0.5 <= offset < sl["start"] + sl["length"] - 1):
                    continue
                donenews.add(key)
                if offset - sl["start"] > 2.0:
                    break                         # came in partway: let the stand-in play
                item = latestnews(channel)
                if item:
                    source, seek = item, 0.0
                    runfor = min(sl["start"] + sl["length"] - offset, untilmidnight)
                    print(f"{tag}: news slot at {fmtsecs(sl['start'])}: {os.path.basename(item)}", flush=True)
                else:
                    print(f"{tag}: news slot at {fmtsecs(sl['start'])}: no newscast new enough, the commercials play",
                          flush=True)
                break
            if source == dayfile:
                upcoming = [sl for sl in slots if offset + 0.5 < sl["start"] < offset + runfor - 1
                            and (dayfile, sl["start"]) not in donenews]
                if upcoming:
                    # one run straight through the slots: day file, slot file, day
                    # file... (no restart, so no pause); each slot file holds its
                    # stand-in until a newscast is put in just before the slot
                    listfile = None
                    try:
                        listfile = _newsrun(channel, dayfile, offset, upcoming, stop, tag)
                    except Exception as ex:
                        print(f"{tag}: news: couldn't set up the slots ({ex}); stopping at the next one instead",
                              flush=True)
                    if listfile:
                        source = listfile
                        for sl in upcoming:
                            donenews.add((dayfile, sl["start"]))
                    else:
                        runfor = min(runfor, upcoming[0]["start"] - offset)   # stop on the slot's first frame

        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'warning', '-nostats',
               '-progress', 'pipe:1', '-stats_period', '1',
               '-re'] + _noburst() + (
               ['-f', 'concat', '-safe', '0', '-i', source] if source.endswith(".txt") else
               ['-ss', f"{seek:.3f}", '-i', source]) + [
               '-map', '0', '-c', 'copy'] + (
               # a news run joins files: the sound is made into one unbroken
               # track (gaps at the joins filled, overlaps dropped), so a player
               # never sees its timestamps jump; the picture is still copied
               ['-c:a', 'aac', '-b:a', '192k', '-af', 'aresample=async=1:min_hard_comp=0.01']
               if source.endswith(".txt") else []) + [
               # insurance: repeat the decoder setup (SPS/PPS) at every keyframe
               # so a player tuning in mid-stream can start at the next one
               '-bsf:v', 'dump_extra=freq=keyframe',
               '-t', f"{runfor:.3f}",          # stop exactly at midnight (or the next news slot, or the loop's end)
               '-output_ts_offset', f"{time.monotonic() - epoch + tsmargin:.3f}",
               '-f', 'mpegts', dest]
        if source == dayfile and not loop:
            print(f"{tag}: {dayfile} from {now:%H:%M:%S.%f}"[:-3] + f" -> {dest}", flush=True)
        started = time.monotonic()
        playing = _fileid(dayfile)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
        state = {"out": None, "seen": None}
        threading.Thread(target=_readprogress, args=(proc, state), daemon=True).start()

        def replaced():
            # today's file rebuilt (playout.py build writes a new file and
            # renames it over the old one): switch to it at the current time
            new = _fileid(dayfile)
            return new is not None and new != playing

        try:
            stalled = _watchstall(proc, state, started, stop, replaced)
        except KeyboardInterrupt:
            stalled = "stop"
            stop.set()
        if stalled == "stop":
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            return
        if stalled:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            tsmargin += 0.5
            continue
        if proc.returncode != 0:
            tsmargin += 0.5
        if proc.returncode != 0 and time.monotonic() - started < 5:
            # failed straight away: don't spin
            print(f"{tag}: ffmpeg failed, retrying in 10s", flush=True)
            stop.wait(10)


_NOBURST = None


def _noburst():
    """ffmpeg 6.1+ sends the first 0.5s in a burst under -re, which puts each
    run slightly ahead of real time; after a restart the new run's
    timestamps would then overlap the old one's. Turn it off where supported."""
    global _NOBURST
    if _NOBURST is None:
        out = subprocess.run(['ffmpeg', '-hide_banner', '-h', 'full'],
                             capture_output=True, text=True).stdout
        _NOBURST = ['-readrate_initial_burst', '0'] if 'readrate_initial_burst' in out else []
    return _NOBURST


_STARTS = {}


def _starttime(path):
    """A TS file's first timestamp (ffmpeg's concat in/outpoints count from 0, not from it)."""
    ident = _fileid(path)
    if _STARTS.get(path, (None,))[0] != ident:
        out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=start_time', '-of', 'csv=p=0', path],
                             capture_output=True, text=True).stdout.strip()
        _STARTS[path] = (ident, float(out or 0))
    return _STARTS[path][1]


def _keyat(path, t, start):
    """The keyframe that opens the clip at t seconds into a day file (its
    timestamp; the join puts it a frame or so from where the list says)."""
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-read_intervals',
                          f"{max(0, t - 1):.3f}%{t + 1:.3f}", '-show_entries', 'packet=pts_time,flags', '-of',
                          'csv=p=0', path], capture_output=True, text=True).stdout
    keys = []
    for line in out.splitlines():
        f = line.strip().strip(",").split(",")
        if len(f) > 1 and "K" in f[1]:
            try:
                keys.append(float(f[0]))
            except ValueError:
                pass
    want = start + t
    k = min(keys, key=lambda x: abs(x - want)) if keys else None
    return k if k is not None and abs(k - want) < 4 * FRAME else want


def _keybefore(path, t):
    """The last keyframe timestamp at or before t (a timestamp) in a file, or None."""
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-read_intervals',
                          f"{max(0, t - 2):.3f}%{t + 0.1:.3f}", '-show_entries', 'packet=pts_time,flags', '-of',
                          'csv=p=0', path], capture_output=True, text=True).stdout
    keys = []
    for line in out.splitlines():
        f = line.strip().strip(",").split(",")
        if len(f) > 1 and "K" in f[1]:
            try:
                keys.append(float(f[0]))
            except ValueError:
                pass
    keys = [k for k in keys if k <= t + FRAME / 4]
    return max(keys) if keys else None


def _newsrun(channel, dayfile, offset, slots, stop, tag):
    """Set up one stream run through the coming news slots: a stand-in file per
    slot (that slot's commercials, copied out of the day file), a concat list
    (day file, slot, day file...) and a helper that puts the newest newscast
    in each slot file shortly before it airs. Returns the list's path."""
    st = _starttime(dayfile)
    d = newsdir(channel)
    os.makedirs(d, exist_ok=True)
    base = os.path.basename(dayfile)[:-3]
    keep = set()
    lines, pos = [], st + offset
    plan = []
    for sl in slots:
        a = _keyat(dayfile, sl["start"], st)
        b = _keyat(dayfile, sl["start"] + sl["length"], st)
        slotfile = f"{d}/.slot-{base}-{int(sl['start'])}.ts"
        keep.add(slotfile)
        tmp = slotfile + ".tmp"
        cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-ss', f"{a - st + 0.001:.6f}", '-i', dayfile,
               '-map', '0', '-c', 'copy', '-t', f"{b - a:.6f}", '-muxdelay', '0', '-muxpreload', '0',
               '-f', 'mpegts', tmp]
        if subprocess.run(cmd, capture_output=True).returncode != 0:
            raise RuntimeError(f"couldn't copy out the stand-in at {fmtsecs(sl['start'])}")
        os.replace(tmp, slotfile)
        lines += [f"file '{dayfile}'", f"inpoint {pos:.6f}", f"outpoint {a:.6f}",
                  f"file '{slotfile}'", f"outpoint {b - a:.6f}"]
        plan.append((sl, a, b, slotfile))
        pos = b
    lines += [f"file '{dayfile}'", f"inpoint {pos:.6f}"]
    for f in glob.glob(f"{d}/.slot-*.ts"):             # slots of earlier runs
        if f not in keep:
            try:
                os.remove(f)
            except OSError:
                pass
    listfile = f"{d}/.run-{base}.txt"
    with open(listfile, "w") as f:
        f.write("ffconcat version 1.0\n" + "\n".join(lines) + "\n")
    threading.Thread(target=_newsfill, args=(channel, dayfile, st, plan, stop, tag), daemon=True).start()
    return listfile


NEWS_FILL_AHEAD = 20     # seconds before a slot its newscast is put in


def _newsfill(channel, dayfile, st, plan, stop, tag):
    """Shortly before each slot: the newest newscast (up to the slot's length,
    then the rest of the stand-in) replaces the slot file's stand-in."""
    daystart = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    for sl, a, b, slotfile in plan:
        at = daystart + timedelta(seconds=sl["start"] - NEWS_FILL_AHEAD)
        wait = (at - datetime.now()).total_seconds()
        if wait > 0 and stop.wait(wait):
            return
        item = latestnews(channel)
        if not item:
            print(f"{tag}: news slot at {fmtsecs(sl['start'])}: no newscast new enough, the commercials play",
                  flush=True)
            continue
        length = b - a
        try:
            have = float(gettime(item) or 0)
        except (TypeError, ValueError):
            have = 0
        if have <= 0:
            continue
        lst, tmp = slotfile + ".txt", slotfile + ".fill.ts"
        upto = min(have, length)
        rest = None
        if have < length - 0.5:
            # then the rest of the stand-in, from one of its keyframes (a copy
            # can only start on one): the newscast is cut a fraction short to meet it
            k = _keybefore(dayfile, a + have)
            if k is not None and k > a:
                upto, rest = k - a, k
        lines = [f"file '{item}'", f"outpoint {upto + _starttime(item):.6f}"]
        if rest is not None:
            lines += [f"file '{dayfile}'", f"inpoint {rest:.6f}", f"outpoint {b:.6f}"]
        with open(lst, "w") as f:
            f.write("ffconcat version 1.0\n" + "\n".join(lines) + "\n")
        cmd = ['ffmpeg', '-hide_banner', '-nostdin', '-y', '-f', 'concat', '-safe', '0', '-i', lst, '-map', '0',
               '-c', 'copy', '-muxdelay', '0', '-muxpreload', '0', '-f', 'mpegts', tmp]
        if subprocess.run(cmd, capture_output=True).returncode == 0:
            os.replace(tmp, slotfile)
            print(f"{tag}: news slot at {fmtsecs(sl['start'])}: {os.path.basename(item)}", flush=True)
        else:
            print(f"{tag}: news slot at {fmtsecs(sl['start'])}: couldn't put {os.path.basename(item)} in; "
                  f"the commercials play", flush=True)
        for f in (lst, tmp):
            try:
                os.remove(f)
            except OSError:
                pass


def newsslots(dayfile):
    """The day file's news slots [{'start', 'length'}] from DAY.news.json."""
    path = dayfile[:-3] + ".news.json"
    try:
        with open(path) as f:
            return sorted((s for s in json.load(f) if s.get("length")), key=lambda s: s["start"])
    except (OSError, ValueError):
        return []


def newsdir(channel):
    return MEDIA_ROOT + "/ch" + chanstr(channel) + "/news"


def _newstime(path):
    """When a newscast was made: from a YYYYMMDD-HHMMSS in its name, else its file time."""
    m = re.search(r"(\d{8})[-_T]?(\d{6})", os.path.basename(path))
    if m:
        try:
            return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S").timestamp()
        except ValueError:
            pass
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def latestnews(channel):
    """The newest prepared newscast for the channel (path), or None when
    there's none within its news max age."""
    chan = getchannel(channel) or {}
    oldest = time.time() - newsmaxage(chan) * 3600
    best = None
    for f in glob.glob(newsdir(channel) + "/*.ts"):
        if ".part" in os.path.basename(f):
            continue
        t = _newstime(f)
        if t >= oldest and (best is None or t > best[0]):
            best = (t, f)
    return best[1] if best else None


def watchnews(channel, stop):
    """Get the channel's newscasts ready as the bot writes them: each new file
    in its news folder is prepared (playout.py newsprep) once it has stopped
    growing, newest first. Old ones are tidied away."""
    tag = f"news {channel}"
    sizes = {}
    while not stop.wait(15):
        try:
            chan = getchannel(channel) or {}
        except Exception:
            continue
        src = (chan.get("newsdir") or "").strip()
        if not src or not os.path.isdir(src):
            continue
        oldest = time.time() - newsmaxage(chan) * 3600
        out = newsdir(channel)
        os.makedirs(out, exist_ok=True)
        files = [f for f in glob.glob(os.path.join(src, "*")) if f.lower().endswith(NEWS_FILE_EXTS)]
        files = sorted((f for f in files if _newstime(f) >= oldest), key=_newstime, reverse=True)[:3]
        for f in files:
            target = os.path.join(out, os.path.splitext(os.path.basename(f))[0] + ".ts")
            if os.path.exists(target):
                continue
            try:
                st = os.stat(f)
            except OSError:
                continue
            if sizes.get(f) != st.st_size or time.time() - st.st_mtime < 10:
                sizes[f] = st.st_size                  # still being written: look again next time
                continue
            print(f"{tag}: preparing {os.path.basename(f)}", flush=True)
            try:
                r = subprocess.run([sys.executable, os.path.abspath(__file__), "newsprep", str(channel), f, target],
                                   capture_output=True, text=True, timeout=900)
                print(f"{tag}: " + (f"ready: {os.path.basename(target)}" if r.returncode == 0 and os.path.exists(target)
                                    else f"couldn't prepare {os.path.basename(f)}: {(r.stdout + r.stderr).strip()[-300:]}"),
                      flush=True)
            except subprocess.TimeoutExpired:
                print(f"{tag}: preparing {os.path.basename(f)} took too long; skipped", flush=True)
        for f in glob.glob(out + "/*.ts"):                # tidy: a week past usable
            if _newstime(f) < oldest - 7 * 86400 or (".part" in f and time.time() - os.path.getmtime(f) > 3600):
                try:
                    os.remove(f)
                except OSError:
                    pass


NEWS_LONGEST = 600            # seconds of a newscast prepared at most


def newsprep(channel, source, target):
    """Encode a newscast for the channel, as a clip of the day file would be:
    its loudness, audio language, composite filter and scrambling. The whole
    newscast (up to NEWS_LONGEST); the streamer plays as much as a slot holds."""
    chan = getchannel(channel)
    if not chan:
        raise SystemExit(f"no channel {channel}")
    try:
        level = compositelevel(chan.get("composite"))
    except ValueError:
        level = None
    _COMPOSITE.update(filter=COMPOSITE.get(level), channel=level, shows={})
    try:
        _SCRAMBLE["style"] = scramblestyle(chan.get("scramble"))
    except ValueError:
        _SCRAMBLE["style"] = None
    length = min(float(gettime(source) or 0), NEWS_LONGEST)
    if length < 1:
        raise SystemExit(f"newsprep: {source} has no length")
    vid = virtualid(source)
    audio = audiochoice(channel, vid)
    track, nch = audiopick(source, audio)
    gain = None
    try:
        gain = gainfor(channel, vid, source, track, nch)
    except Exception as ex:
        print(f"newsprep: loudness: {ex}; no gain")
    tmp = target[:-3] + ".part.ts"
    ok = mkpart(source, tmp, "0:00:00.000", f"{length:.3f}", 0, 0, 0, 0, 0, 0, None, WIDE_DEFAULT, audio, gain)
    if not ok or not os.path.exists(tmp):
        raise SystemExit(f"newsprep: encoding {source} failed")
    # finished like a day file (mkstream): AAC sound, so the stream doesn't
    # change audio format when the newscast comes on
    tmp2 = target[:-3] + ".part2.ts"
    r = subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-y', '-v', 'error', '-i', tmp, '-map', '0',
                        '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-avoid_negative_ts', 'make_zero',
                        '-f', 'mpegts', tmp2])
    os.remove(tmp)
    if r.returncode != 0 or not os.path.exists(tmp2):
        raise SystemExit(f"newsprep: finishing {source} failed")
    os.replace(tmp2, target)
    return 0


def _readprogress(proc, state):
    """Collect ffmpeg's -progress output; note when the stream last moved."""
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        if key == "out_time_us" and value.lstrip("-").isdigit():
            out = int(value) / 1e6
            if out != state["out"]:
                state["out"] = out
                state["seen"] = time.monotonic()


def _fileid(path):
    try:
        st = os.stat(path)
        return st.st_ino, st.st_mtime_ns
    except OSError:
        return None


def _watchstall(proc, state, started, stop, replaced=None):
    """Wait for ffmpeg to finish. Returns True if it hung (no output for
    15s at start, or no progress for 10s) or the day file was replaced, and
    it should be restarted; "stop" if the channel is being stopped."""
    ticks = 0
    while proc.poll() is None:
        if stop.wait(1):
            return "stop"
        ticks += 1
        if replaced and ticks % 5 == 0 and replaced():
            print("streamchannel: today's file was rebuilt, switching to it", flush=True)
            return True
        if state["seen"] is None:
            if time.monotonic() - started > 15:
                print("streamchannel: no output after 15s, restarting", flush=True)
                return True
            continue
        if time.monotonic() - state["seen"] > 10:
            print("streamchannel: stream stalled, restarting")
            return True
    return False

# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def main(argv):
    usage = ("usage: playout.py serve                       serve every enabled channel (the service)\n"
             "       playout.py serve CHANNEL [PORT]        serve one channel\n"
             "       playout.py stream CHANNEL [DEST]       push one channel as UDP to DEST\n"
             "       playout.py build CHANNEL YYYY-MM-DD    build the day file for that date\n"
             "       playout.py check [--samples N] [--secs S] [--audio LANG] FILE|FOLDER ...\n"
             "                                              try files the way a build cuts them, before\n"
             "                                              adding them: OK, WARNING or FAIL for each\n"
             "       playout.py repair CHANNEL YYYY-MM-DD [HH:MM-HH:MM ...]\n"
             "                                              mend a built day file: cut again the clips\n"
             "                                              with no picture (or in those times) only\n"
             "       playout.py nightly [--jobs N] [CHANNEL...]\n"
             "                                              build tomorrow, delete yesterday (every enabled\n"
             "                                              channel if none given; N channels at a time,\n"
             "                                              default LINEARTV_BUILD_JOBS or 2)")
    cmd = argv[0] if argv else ""
    args = argv[1:]
    if cmd == "serve" and not args:
        servechannels()
        return 0
    if cmd in ("serve", "stream") and args and args[0].isdigit():
        extra = args[1] if len(args) > 1 else None
        if cmd == "serve":
            servechannel(int(args[0]), extra)
        else:
            streamchannel(int(args[0]), extra)
        return 0
    if cmd == "newsprep" and len(args) == 3 and args[0].isdigit():
        return newsprep(int(args[0]), args[1], args[2])
    if cmd == "check" and args:
        samples, secs, audio, paths = 3, 20.0, None, []
        it = iter(args)
        try:
            for x in it:
                if x == "--samples":
                    samples = int(next(it))
                elif x == "--secs":
                    secs = float(next(it))
                elif x == "--audio":
                    from lineartv import audiopref
                    audio = audiopref(next(it))
                else:
                    paths.append(x)
        except (StopIteration, ValueError) as ex:
            print(f"check: {ex or 'a value is missing'}")
            return 2
        tally = checkpaths(paths, samples, secs, audio)
        return 1 if tally["fail"] else 0
    if cmd == "repair" and len(args) >= 2 and args[0].isdigit():
        try:
            date = datetime.strptime(args[1], "%Y-%m-%d").date()
            spans = []
            for a in args[2:]:                  # HH:MM-HH:MM
                x, y = a.split("-")
                spans.append((tstofloat(x if x.count(":") == 2 else x + ":00"),
                              tstofloat(y if y.count(":") == 2 else y + ":00") or DAYSECONDS))
        except ValueError:
            print(usage)
            return 2
        return 0 if repairday(int(args[0]), date, spans or None) else 1
    if cmd == "build" and len(args) == 2 and args[0].isdigit():
        try:
            date = datetime.strptime(args[1], "%Y-%m-%d").date()
        except ValueError:
            print(usage)
            return 2
        return 0 if buildday(int(args[0]), date) else 1
    if cmd == "nightly":
        jobs, today, chans = None, None, []
        it = iter(args)
        try:
            for a in it:
                if a == "--jobs":
                    jobs = int(next(it))
                elif a == "--date":
                    today = datetime.strptime(next(it), "%Y-%m-%d").date()
                elif a.isdigit():
                    chans.append(int(a))
                else:
                    raise ValueError(a)
        except (ValueError, StopIteration):
            print(usage)
            return 2
        return 1 if nightly(chans or None, today, jobs) else 0
    print(usage)
    return 2


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))
