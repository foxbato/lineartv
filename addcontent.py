#!/usr/bin/python3
"""Add content to the linear TV database: shows, episodes, movies,
commercials, bumpers and the test card, and find break points ("autogen").

Run it from the command line (python3 addcontent.py --help) or import it.
"addcontent.py list" shows what's already in the library, and
"addcontent.py autocrop" finds black borders and sets the crop values, and
"addcontent.py splitcoms" finds the ads in a commercial compilation.
Needs LINEARTV_SQLITE (or, for MariaDB, LINEARTV_DB_PASS) in the environment.
"""
import argparse
from pathlib import Path
import json
import math
import os
import re
from collections import Counter
import subprocess
import sys
import unicodedata

from guessit import guessit

from lineartv import (dbquery, dbexec, getmaxid, gettime, get_files_pathlib, getlen, tstofloat, hascat,
                      catset, catlist, adtags, dashvalues, audiopref, describeaudio,
                      setadwindow, tidyweeks, showcomposite, WIDE_MODES, WIDE_DEFAULT, seekargs)
import adsplit


# ---------------------------------------------------------------------------
# Shows, episodes and movies
# ---------------------------------------------------------------------------
def addshow(title, timeslotlen, category):
    query = "INSERT INTO shows (id, title, timeslotlen, category) VALUES (%s, %s, %s, %s)"
    newmaxid = getmaxid('id', 'shows')
    dbexec(query, (newmaxid, title, timeslotlen, category))
    return newmaxid


def addep(showid, seasonid, episodeid, timeslotlen, title, sourcepath, segments, oset, nr, cropw, croph, cropx,
          cropy=0):
    sourcepath = sourcepath.replace("\\", "")
    query = ("INSERT INTO content (id, type, showid, seasonid, episodeid, timeslotlen, title, sourcepath, "
             "segments, oset, nr, cropw, croph, cropx, cropy) "
             "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)")
    newmaxid = getmaxid('id', 'content')
    dbexec(query, (newmaxid, "show", showid, seasonid, episodeid, timeslotlen, title, sourcepath,
                   segments, oset, nr, cropw, croph, cropx, cropy))
    return newmaxid


SXE = re.compile(r"(?<![A-Za-z0-9])S(\d{1,2})\s*E(\d{1,3})(?!\d)", re.I)
PARTOF = re.compile(r"\s*[-_(\[]?\s*\b(?:part\s*)?(\d{1,2})\s+of\s+(\d{1,2})\b\s*[)\]]?", re.I)


def _onenum(v):
    """guessit gives a list when it sees more than one number (S1E20 ... 1 of 2 -> [20, 1])."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    return v if isinstance(v, int) else None


DATEPREFIX = re.compile(r"^(?:19|20)\d{6}\s+")          # 20200327 (an upload date)
SEASONPART = re.compile(r"(?:S|Season)\s*(\d{1,2})", re.I)
EPPART = re.compile(r"(?:E|Ep|Episode)\.?\s*(\d{1,3})", re.I)


def _plain(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _barparts(stem, showtitle):
    """A name made of parts between bars, like YouTube titles:
    'A Stake in the Serpent's Heart | G.I. Joe: A Real American Hero | Mini Series | S01 | E05'.
    Returns (season, episode, title): the title is the first part that isn't
    the season, the episode or the show's own name."""
    season = episode = None
    rest = []
    for p in (x.strip(" -_") for x in stem.split("|")):
        if not p:
            continue
        m = SXE.fullmatch(p)
        if m:
            season, episode = int(m.group(1)), int(m.group(2))
        elif SEASONPART.fullmatch(p):
            season = int(SEASONPART.fullmatch(p).group(1))
        elif EPPART.fullmatch(p):
            episode = int(EPPART.fullmatch(p).group(1))
        else:
            rest.append(DATEPREFIX.sub("", p).strip())
    show = _plain(showtitle)
    titles = [p for p in rest if p and not (show and (_plain(p) == show or _plain(p).startswith(show)
                                                       or show.startswith(_plain(p))))]
    return season, episode, (titles or rest or [""])[0]


def epguess(f, showtitle=None):
    """(season, episode, title) for an episode file. SxxEyy in the name wins over
    guessit; a YouTube id is dropped; 'N of M' becomes '(Part N)' in the title;
    a name in parts between bars ('Title | Show | S01 | E05') is split on them."""
    f = Path(f)
    # full-width characters (｜ ：) as plain ones, so they split and match like the usual ones
    stem = stripytid(unicodedata.normalize("NFKC", f.stem))
    part = PARTOF.search(stem)
    if part:
        stem = (stem[:part.start()] + stem[part.end():]).strip(" -_")
    fileinfo = guessit(str(f.parent / (stem + f.suffix)))
    season, episode = _onenum(fileinfo.get("season")), _onenum(fileinfo.get("episode"))
    m = SXE.search(stem)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
    title = fileinfo.get("episode_title") or fileinfo.get("title")
    if isinstance(title, (list, tuple)):
        title = " - ".join(str(t) for t in title)
    if "|" in stem:
        bs, be, bt = _barparts(stem, showtitle)
        season = bs if bs is not None else season
        episode = be if be is not None else episode
        title = bt or title
    if title and not re.search(r"\w", str(title)):
        title = None                         # only punctuation left: no title
    if title and part:
        title = f"{title} (Part {int(part.group(1))})"
    return fileinfo, season, episode, title


def bulkgeteps(showid, timeslotlen, sourcepath, oset, nr, cropw, croph, cropx, cropy=0):
    """Episode files under sourcepath (subfolders too). Every file left out
    is listed with the reason, so an empty result can be explained."""
    eplist, skipped = [], []
    if not os.path.isdir(sourcepath):
        print(f"no such folder (or not readable by this user): {sourcepath}")
        return eplist
    files = sorted(get_files_pathlib(sourcepath))
    st = dbquery("SELECT title FROM shows WHERE id = %s", (showid,))
    showtitle = st[0][0] if st else None
    for f in files:
        rel = os.path.relpath(f, sourcepath)
        fileinfo, season, episode, title = epguess(f, showtitle)
        if "video" not in fileinfo.get('mimetype', ''):
            if f.suffix.lower() not in (".nfo", ".txt", ".jpg", ".jpeg", ".png", ".srt", ".sub", ".idx", ".db"):
                skipped.append((rel, f"not recognised as a video file ({f.suffix or 'no extension'})"))
            continue
        if not title:
            skipped.append((rel, "no title found in the file or folder names"))
            continue
        duration = gettime(f)
        if duration is None:
            skipped.append((rel, "can't read its length (damaged, incomplete or unreadable file?)"))
            continue
        if duration >= float(timeslotlen):
            skipped.append((rel, f"{duration / 60:.1f} min is longer than the {float(timeslotlen) / 60:g}-minute slot"))
            continue
        if episode is None:
            print(f"note: {rel}: no episode number found; it will be added as episode None")
        eplist.append([showid, season, episode, timeslotlen, title,
                       f, "autogen", oset, nr, cropw, croph, cropx, cropy])
    print(f"{len(files)} files under {sourcepath}: {len(eplist)} episodes, {len(skipped)} skipped")
    for rel, why in skipped:
        print(f"  skipped {rel}: {why}")
    return eplist


def bulkaddeps(eplist):
    for ep in eplist:
        addep(ep[0], ep[1], ep[2], ep[3], ep[4], str(ep[5]), ep[6], ep[7], ep[8], ep[9], ep[10], ep[11],
              ep[12] if len(ep) > 12 else 0)


def addmovie(title, year, description, timeslotlen, sourcepath, segments):
    query = ("INSERT INTO content (id, type, title, year, description, timeslotlen, sourcepath, category, segments) "
             "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)")
    newmaxid = getmaxid('id', 'content')
    dbexec(query, (newmaxid, "movie", title, year, description, timeslotlen, sourcepath, "movie", segments))
    return newmaxid

INFO_EXT = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mpg", ".mpeg", ".vob", ".mov", ".wmv", ".m4v", ".webm", ".flv"}


def stripytid(name):
    """'Old Mill Stream - QmbIDOP_zZ0' -> 'Old Mill Stream' (a YouTube id at the end)."""
    if re.search(r"[-_ ]\[?[A-Za-z0-9_-]{11}\]?$", name) and re.search(r"[A-Z]", name[-11:]) \
            and re.search(r"[a-z0-9]", name[-11:]):
        return re.sub(r"\s*[-_ ]\s*\[?[A-Za-z0-9_-]{11}\]?$", "", name)
    return name


def infotitle(path):
    """A title from a file name: 'Amazing_Knife.1994 - dQw4w9WgXcQ.mkv' -> 'Amazing Knife 1994'."""
    name = stripytid(os.path.splitext(os.path.basename(path))[0])
    name = re.sub(r"[._]+", " ", name)
    return re.sub(r"\s+", " ", name).strip() or os.path.basename(path)


def checkfiles(files, audio=None):
    """Try files the way a build cuts them (playout.py check) and list the
    ones that would fail or have warnings."""
    import playout as P
    print()
    print(f"checking that playout can air {len(files)} file{'s' if len(files) != 1 else ''} "
          "(a few samples of each are cut the way a build would cut them)")
    results = []
    for f in files:
        results.append((f, P.checkfile(f, audio=audio)))
        sys.stdout.flush()
    bad = [f for f, how in results if how == "fail"]
    warn = [f for f, how in results if how == "warn"]
    print()
    print(f"check: {len(results) - len(bad) - len(warn)} OK, {len(warn)} with warnings, {len(bad)} would fail")
    for label, group in (("would FAIL", bad), ("WARNING", warn)):
        for f in group:
            print(f"  {label}: {f}")
    return results


def addinfomercials(paths, recursive=False, dryrun=False, check=False):
    """Add every video file in the given folders (and files) as an infomercial,
    titled from its file name, its slot its length rounded up to the half
    hour. Files already in the library are skipped. Returns the new ids."""
    files = []
    for p in paths:
        p = p.replace("\\", "")
        if os.path.isdir(p):
            found = get_files_pathlib(p) if recursive else [Path(p) / f for f in sorted(os.listdir(p))]
            files += sorted(str(f) for f in found if os.path.isfile(f) and os.path.splitext(str(f))[1].lower() in INFO_EXT)
        elif os.path.isfile(p):
            files.append(p)
        else:
            print(f"skipped {p}: no such file or folder")
    have = {r[0] for r in dbquery("SELECT sourcepath FROM content WHERE type = 'infomercial'")}
    added, skipped = [], 0
    if dryrun and check:
        tocheck = [f for f in files if f not in have]
    for f in files:
        if f in have:
            skipped += 1
            continue
        if dryrun:
            length = gettime(f)
            print(f"would add: {infotitle(f)}  ({(length or 0) / 60:.1f} min)  {f}")
            continue
        try:
            added.append(addinfomercial(infotitle(f), f))
        except RuntimeError as ex:
            print(f"skipped {f}: {ex}")
    print(f"{'found' if dryrun else 'added'} {len(files) - skipped if dryrun else len(added)} infomercial"
          f"{'s' if (len(files) - skipped if dryrun else len(added)) != 1 else ''}"
          + (f"; {skipped} already in the library" if skipped else ""))
    if dryrun and check and tocheck:
        checkfiles(tocheck)
    return added


# ---------------------------------------------------------------------------
# Music videos: plan blocks with the category 'music' (or 'music:NAME', only
# those in category NAME) pack them into half hours, commercials at the end of each
# ---------------------------------------------------------------------------
def musictags(path):
    """(artist, title, year) from a file's own tags; each None if it has none."""
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format_tags:stream_tags', '-of', 'json',
                              str(path)], capture_output=True, text=True, timeout=30).stdout
        info = json.loads(out or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, None, None
    tags = {}
    for d in [info.get("format", {}).get("tags", {})] + [st.get("tags", {}) for st in info.get("streams", [])]:
        for k, v in (d or {}).items():
            tags.setdefault(k.lower(), str(v).strip())
    artist = tags.get("artist") or tags.get("album_artist") or None
    title = tags.get("title") or None
    m = re.match(r"(\d{4})", tags.get("date") or tags.get("year") or "")
    return artist, title, int(m.group(1)) if m else None


def musictitle(path):
    """'Artist - Title' and the year for a music video: from its tags if it
    has an artist and a title, else from its file name ('a-ha - Take On Me
    (1985) [djV11Xbc914].mkv' -> 'a-ha - Take On Me', 1985)."""
    artist, title, year = musictags(path)
    if artist and title:
        return f"{artist} - {title}", year
    name = stripytid(os.path.splitext(os.path.basename(str(path)))[0])
    name = re.sub(r"\s*\[[^]]*\]\s*", " ", name)                  # [Official Video], [id]
    m = re.search(r"\s*\(((?:19|20)\d\d)\)", name)
    if m:
        year = year or int(m.group(1))
        name = name[:m.start()] + name[m.end():]
    name = re.sub(r"\s*\((?:official|music|hd|hq|remaster)[^)]*\)", "", name, flags=re.I)
    name = re.sub(r"_+", " ", name)
    name = re.sub(r"\s*-\s*", " - ", name, count=1) if " - " not in name and "-" in name else name
    return re.sub(r"\s+", " ", name).strip(" -") or os.path.basename(str(path)), year


def addmusicvideo(sourcepath, category=None, title=None, year=None, segments=None):
    """Add a music video: titled 'Artist - Title' (from its tags or file name
    unless given), its categories as given (e.g. '80s, rock'). It plays whole,
    or just `segments` ('start-end;...') if given."""
    sourcepath = str(sourcepath).replace("\\", "")
    if segments:
        length = sum(getlen(p.strip()) for p in segments.split(";") if p.strip())
    else:
        length = gettime(sourcepath)
    if not length:
        raise RuntimeError("can't read the length of " + sourcepath)
    segments = segments or f"0.000-{length:.3f}"
    if not title:
        title, found = musictitle(sourcepath)
        year = year or found
    newmaxid = getmaxid('id', 'content')
    dbexec("INSERT INTO content (id, type, title, year, timeslotlen, sourcepath, segments, category) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
           (newmaxid, "musicvideo", title, year, int(math.ceil(length)), sourcepath, segments,
            catlist(category) or None))
    return newmaxid


def addmusicvideos(paths, recursive=False, dryrun=False, check=False, category=None):
    """Add every video file in the given folders (and files) as a music video.
    Files already in the library as music videos are skipped. Returns the new ids."""
    files = []
    for p in paths:
        p = p.replace("\\", "")
        if os.path.isdir(p):
            found = get_files_pathlib(p) if recursive else [Path(p) / f for f in sorted(os.listdir(p))]
            files += sorted(str(f) for f in found if os.path.isfile(f) and os.path.splitext(str(f))[1].lower() in INFO_EXT)
        elif os.path.isfile(p):
            files.append(p)
        else:
            print(f"skipped {p}: no such file or folder")
    have = {r[0] for r in dbquery("SELECT sourcepath FROM content WHERE type = 'musicvideo'")}
    added, skipped, total = [], 0, 0.0
    tocheck = [f for f in files if f not in have]
    cats = catlist(category)
    for f in files:
        if f in have:
            skipped += 1
            continue
        if dryrun:
            length = gettime(f) or 0
            total += length
            title, year = musictitle(f)
            print(f"would add: {title}{f' ({year})' if year else ''}  {_mmss(length)}  {f}")
            continue
        try:
            added.append(addmusicvideo(f, cats))
        except RuntimeError as ex:
            print(f"skipped {f}: {ex}")
    n = len(tocheck) if dryrun else len(added)
    print(f"{'found' if dryrun else 'added'} {n} music video{'s' if n != 1 else ''}"
          + (f" ({total / 3600:.1f} hours)" if dryrun and total else "")
          + (f" in category {cats}" if cats else "")
          + (f"; {skipped} already in the library" if skipped else ""))
    if dryrun and check and tocheck:
        checkfiles(tocheck)
    return added


def setwidemany(mode, ctype=None, category=None, ids=None, dryrun=False):
    """How pictures wider than 4:3 are fitted, for many items at once: mode
    letterbox / centercut / squeeze, or 'default' (back to the default, or
    for episodes their show's). Picks items by type, category and/or ids.
    Returns how many were set."""
    mode = (mode or "").strip().lower().replace("-", "").replace(" ", "")
    mode = {"centrecut": "centercut", "center": "centercut", "centre": "centercut", "none": "default"}.get(mode, mode)
    if mode != "default" and mode not in WIDE_MODES:
        raise SystemExit(f"wide: {mode!r}? use one of {', '.join(WIDE_MODES)} or default")
    if not (ctype or category or ids):
        raise SystemExit("wide: say which items (--type, --category and/or --id)")
    where, params = [], []
    if ctype:
        where.append("type = %s")
        params.append(ctype)
    if ids:
        where.append("id IN (" + ", ".join(["%s"] * len(ids)) + ")")
        params += [int(i) for i in ids]
    rows = dbquery("SELECT id, category FROM content WHERE " + " AND ".join(where), tuple(params)) if where else \
        dbquery("SELECT id, category FROM content")
    chosen = [cid for cid, cats in rows if not category or hascat(cats, category)]
    what = f"{len(chosen)} item{'s' if len(chosen) != 1 else ''}"
    if dryrun:
        print(f"would set {what} to {mode}")
        return len(chosen)
    for i in range(0, len(chosen), 500):
        chunk = chosen[i:i + 500]
        dbexec("UPDATE content SET wide = %s WHERE id IN (" + ", ".join(["%s"] * len(chunk)) + ")",
               (None if mode == "default" else mode, *chunk))
    print(f"set {what}: wider than 4:3 -> {mode if mode != 'default' else 'the default (' + WIDE_DEFAULT + ')'}")
    return len(chosen)


def addinfomercial(title, sourcepath, slot=None, segments=None, description=""):
    """Add an infomercial: scheduled by 'infomercials' plan blocks, like a
    movie. segments default to the whole file; the slot to the length rounded
    up to the next half hour. slot under 300 is taken as minutes."""
    sourcepath = sourcepath.replace("\\", "")
    if segments is None or segments == "":
        length = gettime(sourcepath)
        if length is None:
            raise RuntimeError("can't read the length of " + sourcepath)
        segments = f"0.000-{length:.3f}"
    else:
        length = sum(getlen(p.strip()) for p in segments.split(";") if p.strip())
    if slot:
        slot = int(slot) * 60 if int(slot) < 300 else int(slot)
    else:
        slot = max(1800, -(-int(round(length)) // 1800) * 1800)
    if length > slot:
        print(f"note: it's {length:.0f}s, longer than its {slot}s slot; it'll run over")
    newmaxid = getmaxid('id', 'content')
    dbexec("INSERT INTO content (id, type, title, description, timeslotlen, sourcepath, segments, category) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
           (newmaxid, "infomercial", title, description or None, slot, sourcepath, segments, None))
    print(f"infomercial #{newmaxid}: {title}, {length / 60:.1f} min in a {slot // 60}-minute slot. "
          "Plan blocks with the category 'infomercials' schedule it.")
    return newmaxid


# ---------------------------------------------------------------------------
# Commercials, bumpers and the test card
# ---------------------------------------------------------------------------
def addfiller(ctype, sourcepath, segments=None, category=None, oset=0, nr=0, cropw=0, croph=0, cropx=0,
              cropy=0, title=None, fingerprint=None):
    """Add a filler clip: ctype is 'commercial', 'bumper' or 'testcard'.
    segments defaults to the whole file ('0.000-<length>'). A test card can
    be any length; buildday repeats it and cuts the last piece to size."""
    sourcepath = sourcepath.replace("\\", "")
    if segments is None:
        length = gettime(sourcepath)
        if length is None:
            raise RuntimeError("can't read the length of " + sourcepath)
        segments = f"0.000-{length:.3f}"
    # fingerprint=None: work it out (commercials only); "" means don't
    if ctype == "commercial" and fingerprint is None:
        fingerprint = _fpfor(sourcepath, segments)
        if fingerprint:
            key, ber = _libraryindex()[0].match(adsplit.fpdecode(fingerprint), getlen(segments))
            if key:
                print(f"note: this looks like commercial #{key}, which is already in the library")
    query = ("INSERT INTO content (id, type, sourcepath, segments, category, oset, nr, cropw, croph, cropx, cropy, "
             "title, fingerprint) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)")
    newmaxid = getmaxid('id', 'content')
    dbexec(query, (newmaxid, ctype, sourcepath, segments, category, oset, nr, cropw, croph, cropx, cropy,
                   title, fingerprint or None))
    return newmaxid


def addcom(sourcepath, segments, category, oset, nr, cropw, croph, cropx, cropy=0):
    return addfiller("commercial", sourcepath, segments, category, oset, nr, cropw, croph, cropx, cropy)


def addbumper(sourcepath, segments=None, oset=0, nr=0, cropw=0, croph=0, cropx=0, cropy=0):
    return addfiller("bumper", sourcepath, segments, None, oset, nr, cropw, croph, cropx, cropy)


def addtestcard(sourcepath, segments=None, oset=0, nr=0, cropw=0, croph=0, cropx=0, cropy=0):
    return addfiller("testcard", sourcepath, segments, None, oset, nr, cropw, croph, cropx, cropy)

# ---------------------------------------------------------------------------
# Full-frame (16:9) parts: an uploader's intro, outro or plug around a framed
# 4:3 picture. Inside the episode the area around the picture (the frame
# graphic, or black bars) looks the same all the way through; during those
# parts the whole frame changes.
# ---------------------------------------------------------------------------
WIDE_GRID = (64, 36)       # each frame is shrunk to this many cells to compare
WIDE_DIFF = 24             # grey levels a border cell must differ from its usual look by...
WIDE_DIFF_DARK = 8         # ...less on a dark border, down to this: a cell that's usually 24 can't get 24 darker
WIDE_SHARE = 0.25          # share of border cells that must differ for a frame to be "full frame" (the show itself: ~0)
WIDE_MIN = 1.5             # seconds: shorter full-frame stretches are ignored (flashes, fades)
WIDE_FPS = 2               # frames a second looked at in the first pass


def _bordercells(crop, fw, fh):
    """Indexes of the WIDE_GRID cells wholly outside the picture area (w, h, x, y)."""
    gw, gh = WIDE_GRID
    w, h, x, y = crop
    cells = []
    for j in range(gh):
        for i in range(gw):
            x0, x1 = i * fw / gw, (i + 1) * fw / gw
            y0, y1 = j * fh / gh, (j + 1) * fh / gh
            if x1 <= x or x0 >= x + w or y1 <= y or y0 >= y + h:
                cells.append(j * gw + i)
    return cells


def _frames(raw):
    n = WIDE_GRID[0] * WIDE_GRID[1]
    return [raw[k:k + n] for k in range(0, len(raw) - n + 1, n)]


def _widediff(refval):
    """How far (grey levels) a border cell that usually looks refval must be
    off to count as different: WIDE_DIFF, but on a dark border (where there
    isn't that much room below) 40% of its brightness, at least WIDE_DIFF_DARK."""
    return max(WIDE_DIFF_DARK, min(WIDE_DIFF, 0.4 * refval))


def _wideshare(f, cells, ref, limits):
    """Share of the border cells of frame f that are off their usual look."""
    return sum(1 for c, lim in zip(cells, limits) if abs(f[c] - ref[c]) > lim) / len(cells)


def _wideflags(frames, cells, ref):
    limits = [_widediff(ref[c]) for c in cells]
    return [_wideshare(f, cells, ref, limits) > WIDE_SHARE for f in frames]


def _refine(path, t, cells, ref, rising):
    """The exact frame where full frame starts (rising) or ends, near t."""
    gw, gh = WIDE_GRID
    lo = max(t - 1.0, 0.0)
    seek, vtrim, _ = seekargs(path, lo, 2.0)          # exact also in .ts/.mpg recordings
    raw = subprocess.run(['ffmpeg', '-v', 'error', *seek, '-i', str(path), '-an',
                          '-vf', (vtrim + "," if vtrim else "") + f"scale={gw}:{gh}:flags=area,format=gray,showinfo",
                          '-f', 'rawvideo', '-'], capture_output=True)
    times = [float(m) for m in re.findall(r"pts_time:\s*([\d.]+)", raw.stderr.decode(errors="replace"))]
    flags = _wideflags(_frames(raw.stdout), cells, ref)
    for k in range(1, min(len(flags), len(times))):
        if flags[k] != flags[k - 1] and flags[k] == rising:
            return round(lo + times[k], 3)
    return round(t, 3)


def widespans(path, crop, fw, fh, raw):
    """Stretches of the file that fill the whole frame, [(start, end)], from
    `raw`: the file at WIDE_FPS frames a second, each shrunk to WIDE_GRID grey.
    crop: the picture area (w, h, x, y); with no border around it there's
    nothing to compare, so nothing is found."""
    cells = _bordercells(crop, fw, fh)
    if len(cells) < 0.05 * WIDE_GRID[0] * WIDE_GRID[1]:
        return []
    frames = _frames(raw)
    if len(frames) < 10:
        return []
    # the usual look of each border cell: its median over the whole file
    ref = bytes(sorted(f[c] for f in frames)[len(frames) // 2] if c in set(cells) else 0
                for c in range(WIDE_GRID[0] * WIDE_GRID[1]))
    flags = _wideflags(frames, cells, ref)
    step = 1 / WIDE_FPS
    runs, start = [], None
    for k, on in enumerate(flags + [False]):
        if on and start is None:
            start = k
        elif not on and start is not None:
            runs.append([start * step, k * step])
            start = None
    merged = []
    for r in runs:                               # bridge 1-sample dips (a dark frame in an intro)
        if merged and r[0] - merged[-1][1] <= step * 1.01:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    spans = []
    end = len(frames) * step
    for s, e in merged:
        if e - s < WIDE_MIN:
            continue
        s2 = 0.0 if s <= step else _refine(path, s, cells, ref, True)
        e2 = None if e >= end - step else _refine(path, e, cells, ref, False)
        spans.append((s2, e2))
    return spans


# ---------------------------------------------------------------------------
# Automatic segment (break point) detection
# ---------------------------------------------------------------------------
WIDE_MARGIN = 0.07         # seconds (2 frames) also cut on the programme's side of each full-frame part


def _programmes(spans, vlength):
    """The parts of a file outside the full-frame spans, [(start, end)], kept
    WIDE_MARGIN clear of them so not even one frame of an intro shows."""
    out, pos = [], 0.0
    for s, e in sorted(spans):
        e = vlength if e is None else e
        end = s - WIDE_MARGIN if s > 0 else 0.0
        if end - pos >= 1.0:
            out.append((pos, end))
        pos = max(pos, e + WIDE_MARGIN)
    if vlength - pos >= 1.0:
        out.append((pos, vlength))
    return out


# How easily autogen counts a frame as black, as one setting per show (1-5):
# (name, pix_th: how dark a pixel must be, pic_th: share of the picture that must be
#  that dark, d: shortest black in seconds, blackframe amount %, blackframe threshold)
BLACK_LEVELS = {
    1: ("strictest", 0.06, 1.00, 0.5, 99, 26),
    2: ("strict",    0.08, 1.00, 0.5, 98, 29),
    3: ("normal",    0.10, 1.00, 0.5, 98, 32),
    4: ("loose",     0.15, 0.98, 0.3, 95, 50),
    5: ("loosest",   0.22, 0.95, 0.2, 90, 65),
}
# (blackframe's threshold is a raw brightness where black is 16 and white 235, so
#  it's set to match pix_th: 16 + pix_th * 219; normal keeps its old, tighter 32)
BLACK_DEFAULT = 3
# When the whole picture gives too few breaks, autogen looks again at its
# middle only: this share of its width and height (the edges, where logos
# sit, left out)
CENTRE_SHARE = 0.7


_CLIPLEN = {}


def cliplength(path):
    """The file's length in seconds (None if unreadable), remembered while the
    file is unchanged."""
    try:
        st = os.stat(path)
    except (OSError, TypeError):
        return None
    key = (path, st.st_mtime, st.st_size)
    if key not in _CLIPLEN:
        try:
            _CLIPLEN[key] = float(gettime(path))
        except (TypeError, ValueError):
            _CLIPLEN[key] = None
    return _CLIPLEN[key]


WHOLE_TOLERANCE = 1.0      # seconds: a segment within this of both ends covers the clip


def maybewhole(segments, timeslotlen):
    """Cheap first check: one segment, from (about) the start, in a slot long
    enough to get a break."""
    s = (segments or "").strip()
    if not s or s == "autogen" or ";" in s or (timeslotlen or 0) < 1800:
        return False
    m = re.fullmatch(r"([\d.]+)\s*-\s*([\d.]+)", s)
    return bool(m) and float(m.group(1)) <= WHOLE_TOLERANCE


def nobreaks(segments, sourcepath, timeslotlen):
    """True if an item's segments are one part covering its whole file in a
    slot that should have a break: an earlier run found no breaks, so autogen
    tries again."""
    if not maybewhole(segments, timeslotlen):
        return False
    end = float(segments.strip().split("-")[-1])
    length = cliplength(sourcepath)
    return length is not None and end >= length - WHOLE_TOLERANCE


def blacklevel(value):
    """1-5 or a level's name -> 1-5; None/'' /'default' -> None."""
    if value is None or str(value).strip().lower() in ("", "default"):
        return None
    v = str(value).strip().lower()
    for n, lv in BLACK_LEVELS.items():
        if v in (str(n), lv[0]):
            return n
    raise SystemExit(f"black sensitivity is 1-5 or one of: {', '.join(lv[0] for lv in BLACK_LEVELS.values())}")


FIRST_BREAK = 300          # seconds: no break sooner than this into the programme (cold open, titles)
FIRST_BREAK_MAX = 1800


def firstbreakval(value):
    """'7.5' (minutes) -> 450 seconds; '', 'default' or 5 minutes -> None."""
    v = str(value if value is not None else "").strip().lower()
    if v in ("", "default", "none"):
        return None
    try:
        secs = round(float(v.rstrip("m")) * 60)
    except ValueError:
        raise SystemExit(f"first break: {value!r} isn't a number of minutes (e.g. 7 or 7.5)")
    if not 0 <= secs <= FIRST_BREAK_MAX:
        raise SystemExit(f"first break: between 0 and {FIRST_BREAK_MAX // 60} minutes")
    return None if secs == FIRST_BREAK else secs


def segmentgen(sourcepath, timeslotlen, cutwide=False, crop=None, black=None, info=None, firstbreak=None):
    """Break points for one file, as 'start-end;start-end...'. cutwide: also
    leave out full-frame (16:9) stretches around a framed picture (see
    widespans); crop is the picture area (w, h, x, y), found if not given.
    firstbreak: seconds into the programme before which no break is taken
    (default FIRST_BREAK). Later breaks keep their usual places (1400 s
    apart, counted from the default first break), whatever firstbreak is."""
    sourcepath = sourcepath.replace("\\", "")
    vlength = gettime(sourcepath)
    if vlength is None:
        raise RuntimeError("segmentgen: can't read duration of " + sourcepath)

    spans = []
    name = os.path.basename(sourcepath)
    size = framesize(sourcepath)
    if not (crop and crop[0] and crop[1]):
        # no crop stored yet: look for borders now, so a frame graphic or bars
        # around the picture don't hide the black frames of the breaks
        res, found, note = detectcrop(sourcepath)
        crop = found if res == "crop" else None
        if crop:
            print(f"  {name}: looking for breaks inside the picture, {crop[0]}x{crop[1]} at {crop[2]},{crop[3]} "
                  "(found now; Autocrop stores it)")
        elif cutwide:
            print(f"  {name}: no frame around the picture found ({note}), so no full-frame parts to cut")
    if size and crop and (crop[0], crop[1]) == (size[0], size[1]):
        crop = None
    if not size or not crop:
        cutwide = False
    # breaks are black frames: look only inside the picture, not at the border
    inpic = f"crop={crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}," if crop else ""
    lvname, pix, pic, mind, amount, thresh = BLACK_LEVELS[black or BLACK_DEFAULT]
    detect = f"blackdetect=d={mind}:pix_th={pix}:pic_th={pic}"
    if black and black != BLACK_DEFAULT:
        print(f"  {name}: black sensitivity {black} ({lvname})")
    gw, gh = WIDE_GRID
    if cutwide:
        # one pass for both: black frames for the breaks, and a tiny grey copy
        # at WIDE_FPS for spotting the full-frame parts
        cmd = ["ffmpeg", "-hwaccel", "cuda", "-i", sourcepath, "-an", "-filter_complex",
               f"[0:v]split=2[a][b];[a]{inpic}{detect}[ao];"
               f"[b]fps={WIDE_FPS},scale={gw}:{gh}:flags=area,format=gray[bo]",
               "-map", "[ao]", "-f", "null", os.devnull, "-map", "[bo]", "-f", "rawvideo", "-"]
        result = subprocess.run(cmd, capture_output=True)
        err = result.stderr.decode(errors="replace")
        spans = widespans(sourcepath, crop, size[0], size[1], result.stdout)
        if spans:
            print(f"  {os.path.basename(sourcepath)}: cutting full-frame parts "
                  + ", ".join(f"{s:.1f}s-{'end' if e is None else f'{e:.1f}s'}" for s, e in spans))
    else:
        cmd = ["ffmpeg", "-hwaccel", "cuda", "-i", sourcepath,
               "-vf", f"{inpic}{detect}", "-an", "-f", "null", "-"]
        err = subprocess.run(cmd, capture_output=True, text=True).stderr
    blacks = re.findall(r'black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)', err)

    progs = _programmes(spans, vlength)
    if not progs:
        raise RuntimeError(f"segmentgen: {sourcepath} seems to be all full-frame: nothing left")
    inside = lambda t: any(s <= t <= e for s, e in progs)

    cuts = int(float(timeslotlen) // 1800)   # one break per half hour of slot
    if info is not None:
        info["wanted"] = cuts
    first = FIRST_BREAK if firstbreak is None else firstbreak
    if first != FIRST_BREAK:
        print(f"  {name}: first break no sooner than {first / 60:g} min in")
    def findcuts(blacks, area):
        """Break points from the black stretches (each checked frame by frame
        within `area`, the crop filters in front of the check)."""
        want, cutafter = cuts, progs[0][0] + first       # counted from where the programme starts
        later = progs[0][0] + FIRST_BREAK                # later breaks: as if the first were the default
        found = []
        for bstart, bend in blacks:
            if want < 1:
                break
            if float(bstart) <= cutafter or not (inside(float(bstart)) and inside(float(bend))):
                continue
            # times counted from bstart exactly (a .ts/.mpg recording's fast seek alone is off)
            seek, vtrim, _ = seekargs(sourcepath, float(bstart), float(bend) - float(bstart))
            cmd = ["ffmpeg", "-hwaccel", "cuda", *seek, "-i", sourcepath,
                   "-vf", (vtrim + "," if vtrim else "") + f"{area}blackframe=amount={amount}:threshold={thresh}",
                   "-an", "-f", "null", "-"]
            result = subprocess.run(cmd, capture_output=True, text=True)
            times = re.findall(r'Parsed_blackframe[^\n]*?\st:([\d.]+)', result.stderr)
            if times:
                middle = times[(len(times) - 1) // 2]
                found.append(round(float(bstart) + float(middle), 3))
                want -= 1
                later += 1400
                cutafter = later
        return found

    cutpoints = findcuts(blacks, inpic)
    if len(cutpoints) < cuts:
        # A channel logo (often reaching into the black border) or other
        # graphic near the edge keeps break frames from being all black. A
        # break is black everywhere, so look again at the middle of the
        # picture only, leaving the edges out; the darkness needed stays the same.
        centre = inpic + f"crop=trunc(iw*{CENTRE_SHARE}/2)*2:trunc(ih*{CENTRE_SHARE}/2)*2,"
        cmd = ["ffmpeg", "-hwaccel", "cuda", "-i", sourcepath, "-vf", f"{centre}{detect}", "-an", "-f", "null", "-"]
        err2 = subprocess.run(cmd, capture_output=True, text=True).stderr
        again = findcuts(re.findall(r'black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)', err2), centre)
        if len(again) > len(cutpoints):
            print(f"  {name}: {len(again)} break{'s' if len(again) != 1 else ''} found by looking at the middle "
                  f"of the picture only (a logo or graphic near its edge?); {len(cutpoints)} over the whole picture")
            cutpoints = again

    if info is not None:
        info["breaks"] = len(cutpoints)
    segs = []
    for s, e in progs:
        points = [s] + [c for c in cutpoints if s < c < e] + [e]
        segs += [(a, b) for a, b in zip(points, points[1:]) if b - a >= 0.5]
    return ";".join(f"{a:.3f}-{b:.3f}" for a, b in segs)


def _pending(rows):
    """The rows autogen works on: segments 'autogen', or one segment over the
    whole clip (no breaks found before). rows as autogen selects them."""
    return [r for r in rows if r[9] == "autogen" or nobreaks(r[9], r[2], r[1])]


def _pendingnote(rows, what):
    redo = sum(1 for r in rows if r[9] != "autogen")
    n = len(rows) - redo
    return (f"{n} {what}{'s' if n != 1 else ''} with breaks pending"
            + (f", {redo} more with no breaks yet (one segment over the whole clip), trying again" if redo else ""))


def autogen(showid=None, cutwide=False, redo=False, contentid=None, black=None):
    """Find break points for every content row whose segments are 'autogen'
    (only that show's episodes if showid is given). Full-frame (16:9) parts
    are left out for shows set to (shows.cutwide), or for everything when
    cutwide is True. redo (with showid): find them again for all its episodes,
    replacing their current segments. black: black sensitivity 1-5 for this
    run, instead of each show's (shows.blacklevel, else normal)."""
    cols = ("c.id, c.timeslotlen, c.sourcepath, s.cutwide, c.cropw, c.croph, c.cropx, c.cropy, s.blacklevel, "
            "c.segments, c.title, s.firstbreak")
    join = "FROM content c LEFT JOIN shows s ON s.id = c.showid AND c.type = 'show' "
    # nothing is reset up front: an item keeps its segments unless new ones are found
    if contentid is not None:
        rows = dbquery(f"SELECT {cols} {join} WHERE c.id = %s AND c.type IN ('show', 'movie', 'infomercial')",
                       (contentid,))
        if not rows:
            raise SystemExit(f"no episode, movie or infomercial #{contentid}")
        old = rows[0][9]
        if old and old != "autogen":
            print(f"#{contentid}: finding breaks again (now {old})")
    elif showid is not None:
        show = dbquery("SELECT title FROM shows WHERE id = %s", (showid,))
        if not show:
            raise SystemExit(f"no show #{showid} (see: addcontent.py list shows)")
        if redo:
            rows = dbquery(f"SELECT {cols} {join} WHERE c.showid = %s AND c.type = 'show' "
                           "ORDER BY c.seasonid, c.episodeid, c.id", (showid,))
            print(f"{show[0][0]}: finding breaks again for all {len(rows)} episodes")
        else:
            rows = dbquery(f"SELECT {cols} {join} WHERE c.showid = %s AND c.type = 'show' "
                           "ORDER BY c.seasonid, c.episodeid, c.id", (showid,))
            rows = _pending(rows)
            print(f"{show[0][0]}: {_pendingnote(rows, 'episode')}")
    else:
        if redo:
            raise SystemExit("--redo needs --show")
        rows = dbquery(f"SELECT {cols} {join} WHERE c.type IN ('show', 'movie', 'infomercial') OR c.segments = 'autogen'")
        rows = _pending(rows)
        print(_pendingnote(rows, "item"))
    saved, nobreaks = 0, []
    for epid, timeslotlen, sourcepath, showwide, cw, ch, cx, cy, showblack, old, etitle, first in rows:
        lv = black or (showblack if showblack in BLACK_LEVELS else None)
        info = {}
        try:
            segments = segmentgen(sourcepath, timeslotlen, bool(cutwide or showwide),
                                  (cw, ch, cx or 0, cy or 0) if cw and ch else None, lv, info, first)
        except RuntimeError as e:
            print(e)
            continue
        if info.get("wanted", 0) >= 1 and not info.get("breaks"):
            name = etitle or os.path.basename(sourcepath or "")
            keep = "left as 'autogen'" if (old or "autogen") == "autogen" else f"kept as {old}"
            print(f"WARNING: #{epid} {name}: no breaks found, so nothing saved ({keep}). "
                  f"Try a looser black sensitivity, or set its segments by hand.")
            nobreaks.append(epid)
            continue
        print(epid, segments)
        dbexec("UPDATE content SET segments = %s WHERE id = %s", (segments, epid))
        saved += 1
    if len(rows) > 1 or nobreaks:
        print(f"{saved} saved" + (f"; WARNING: no breaks found for {len(nobreaks)}: "
                                 + ", ".join(f"#{n}" for n in nobreaks) if nobreaks else ""))


OP_PLACES_CLI = ("before", "break", "cold")
ED_PLACES_CLI = ("after", "final")


def _clipid(value, kind, allow_show):
    """'none' -> 0, 'show' -> None (episode: use the show's), else a content id of that kind."""
    v = (value or "").strip().lower()
    if v == "none":
        return 0
    if v == "show":
        if not allow_show:
            raise SystemExit("'show' only makes sense with --episode")
        return None
    if not v.isdigit():
        raise SystemExit(f"--{kind}: give a clip's content id, none" + (", or show" if allow_show else ""))
    row = dbquery("SELECT type FROM content WHERE id = %s", (int(v),))
    if not row or row[0][0] != kind:
        raise SystemExit(f"#{v} isn't an {kind.upper()} clip (add one with: addcontent.py {kind} FILE)")
    return int(v)


def _seglen(segs):
    """Total length of 'start-end;start-end...'."""
    return sum(getlen(p.strip()) for p in (segs or "").split(";") if p.strip())


def themecheck(showid=None, contentid=None):
    """Warn about episodes too long for their slot with their OP and ED (they air without them)."""
    if contentid is not None:
        rows = dbquery("SELECT c.id, c.title, c.segments, c.timeslotlen, c.opid, c.edid, s.opid, s.edid "
                       "FROM content c LEFT JOIN shows s ON s.id = c.showid WHERE c.id = %s", (contentid,))
    else:
        rows = dbquery("SELECT c.id, c.title, c.segments, c.timeslotlen, c.opid, c.edid, s.opid, s.edid "
                       "FROM content c JOIN shows s ON s.id = c.showid WHERE c.showid = %s AND c.type = 'show'",
                       (showid,))
    lens = {}

    def cliplen(cid):
        if not cid:
            return 0.0
        if cid not in lens:
            r = dbquery("SELECT segments FROM content WHERE id = %s", (cid,))
            lens[cid] = _seglen(r[0][0]) if r and r[0][0] and r[0][0] != "autogen" else 0.0
        return lens[cid]
    long = []
    for cid, title, segs, slot, eop, eed, sop, sed in rows:
        if not segs or segs == "autogen" or not slot:
            continue
        op = sop if eop is None else eop
        ed = sed if eed is None else eed
        total = _seglen(segs) + cliplen(op) + cliplen(ed)
        if total > slot:
            long.append(f"#{cid} {title or ''} ({total:.0f}s for a {slot}s slot)")
    if long:
        print(f"note: {len(long)} episode{'s are' if len(long) != 1 else ' is'} too long for the slot with the OP/ED, "
              "so they'll air without them: " + "; ".join(long[:8]) + (" ..." if len(long) > 8 else ""))


def setthemes(a):
    if a.op is None and a.ed is None and a.op_place is None and a.ed_place is None:
        raise SystemExit("nothing to set: give --op, --ed, --op-place and/or --ed-place")
    if a.show is not None:
        if not dbquery("SELECT id FROM shows WHERE id = %s", (a.show,)):
            raise SystemExit(f"no show #{a.show}")
        sets = {}
        if a.op is not None:
            sets["opid"] = _clipid(a.op, "op", False) or None
        if a.ed is not None:
            sets["edid"] = _clipid(a.ed, "ed", False) or None
        if a.op_place:
            sets["opplace"] = a.op_place
        if a.ed_place:
            sets["edplace"] = a.ed_place
        dbexec("UPDATE shows SET " + ", ".join(f"{k} = %s" for k in sets) + " WHERE id = %s",
               (*sets.values(), a.show))
        r = dbquery("SELECT opid, edid, opplace, edplace FROM shows WHERE id = %s", (a.show,))[0]
        print(f"show #{a.show}: OP {('#' + str(r[0]) + ' (' + (r[2] or 'before') + ')') if r[0] else 'none'}, "
              f"ED {('#' + str(r[1]) + ' (' + (r[3] or 'after') + ')') if r[1] else 'none'}")
        themecheck(showid=a.show)
    else:
        row = dbquery("SELECT type FROM content WHERE id = %s", (a.episode,))
        if not row or row[0][0] not in ("show", "movie"):
            raise SystemExit(f"#{a.episode} isn't an episode or movie")
        if a.op_place or a.ed_place:
            raise SystemExit("where the OP and ED go is set per show (--show)")
        sets = {}
        if a.op is not None:
            sets["opid"] = _clipid(a.op, "op", row[0][0] == "show")
        if a.ed is not None:
            sets["edid"] = _clipid(a.ed, "ed", row[0][0] == "show")
        dbexec("UPDATE content SET " + ", ".join(f"{k} = %s" for k in sets) + " WHERE id = %s",
               (*sets.values(), a.episode))
        r = dbquery("SELECT opid, edid FROM content WHERE id = %s", (a.episode,))[0]
        say = lambda v: "the show's" if v is None else "none" if v == 0 else f"#{v}"
        print(f"#{a.episode}: OP {say(r[0])}, ED {say(r[1])}")
        themecheck(contentid=a.episode)


def setwide(showid, contentid, mode):
    value = None if mode == "default" else mode
    name = {"letterbox": "letterboxed", "centercut": "centre cut", "squeeze": "squeezed"}
    if showid is not None:
        if not dbquery("SELECT id FROM shows WHERE id = %s", (showid,)):
            raise SystemExit(f"no show #{showid}")
        dbexec("UPDATE shows SET wide = %s WHERE id = %s", (value, showid))
        print(f"show #{showid}: episodes wider than 4:3 are {name[value or 'letterbox']}"
              + (" (the default)" if value is None else ""))
    else:
        if not dbquery("SELECT id FROM content WHERE id = %s", (contentid,)):
            raise SystemExit(f"no item #{contentid}")
        dbexec("UPDATE content SET wide = %s WHERE id = %s", (value, contentid))
        print(f"#{contentid}: if wider than 4:3, " + (name[value] if value else "as its show (or letterboxed)"))
    print("Rebuild the day files it airs on to see the change.")


def setblacklevel(showid, value):
    if not dbquery("SELECT id FROM shows WHERE id = %s", (showid,)):
        raise SystemExit(f"no show #{showid}")
    lv = blacklevel(value)
    dbexec("UPDATE shows SET blacklevel = %s WHERE id = %s", (lv, showid))
    n = lv or BLACK_DEFAULT
    print(f"show #{showid}: black sensitivity {n} ({BLACK_LEVELS[n][0]}) when its breaks are found"
          f" (for episodes already done: addcontent.py autogen --show {showid} --redo)")


def setfirstbreak(showid, value):
    if not dbquery("SELECT id FROM shows WHERE id = %s", (showid,)):
        raise SystemExit(f"no show #{showid}")
    secs = firstbreakval(value)
    dbexec("UPDATE shows SET firstbreak = %s WHERE id = %s", (secs, showid))
    n = FIRST_BREAK if secs is None else secs
    print(f"show #{showid}: autogen takes no break sooner than {n / 60:g} min into an episode"
          f" (for episodes already done: addcontent.py autogen --show {showid} --redo)")


def setcomposite(showid, value):
    if not dbquery("SELECT id FROM shows WHERE id = %s", (showid,)):
        raise SystemExit(f"no show #{showid}")
    try:
        v = showcomposite(value)
    except ValueError as ex:
        raise SystemExit(str(ex))
    dbexec("UPDATE shows SET composite = %s WHERE id = %s", (v, showid))
    print(f"show #{showid}: composite filter " + (f"{v} for its episodes" if v else "as its channel's")
          + ". Rebuild the day files it airs on to see the change.")


def setaudio(showid=None, contentid=None, value=None):
    """A show's or an item's audio choice: a language, '#N' (its Nth audio
    track) or None (back to the show's / channel's)."""
    try:
        pref = audiopref(value)
    except ValueError as ex:
        raise SystemExit(str(ex))
    if showid is not None:
        if not dbquery("SELECT id FROM shows WHERE id = %s", (showid,)):
            raise SystemExit(f"no show #{showid}")
        dbexec("UPDATE shows SET audiolang = %s WHERE id = %s", (pref, showid))
        what, fallback = f"show #{showid}", "the channel's preferred language"
    else:
        if not dbquery("SELECT id FROM content WHERE id = %s", (contentid,)):
            raise SystemExit(f"no content #{contentid}")
        dbexec("UPDATE content SET audiolang = %s WHERE id = %s", (pref, contentid))
        what, fallback = f"#{contentid}", "its show's, else the channel's"
    print(f"{what}: {describeaudio(pref) if pref and pref.startswith('#') else ('audio ' + pref) if pref else 'audio as ' + fallback} (from the next build)")


def measureloudness(showid=None, contentid=None, ctype=None, redo=False):
    """Measure the loudness of library files ahead of the builds (each file
    once; again if it changed, or with redo), so the first build after adding
    a lot of files isn't slowed down by it."""
    import json
    import playout as P
    q = "SELECT id, sourcepath, title, type, loudness, segments FROM content WHERE sourcepath IS NOT NULL"
    args = []
    if contentid is not None:
        q += " AND id = %s"
        args.append(contentid)
    if showid is not None:
        q += " AND showid = %s AND type = 'show'"
        args.append(showid)
    if ctype:
        q += " AND type = %s"
        args.append(ctype)
    rows = dbquery(q + " ORDER BY type, showid, seasonid, episodeid, id", tuple(args))
    done = skipped = failed = 0
    for cid, path, title, t, stored, segments in rows:
        name = title or os.path.basename(path or "")
        if not path or not os.path.isfile(path):
            print(f"#{cid} {name}: file missing, skipped")
            failed += 1
            continue
        track, ch = P.audiopick(path, P.audiochoice(None, cid))
        if track is None:
            skipped += 1
            continue
        try:
            have = json.loads(stored) if stored else {}
        except ValueError:
            have = {}
        if not redo and have.get("file") == P.loudfileid(path, segments) and str(track) in have.get("tracks", {}):
            skipped += 1
            continue
        lufs, peak = P.loudnessof(cid, path, track, ch, redo=True)
        if lufs is None:
            print(f"#{cid} {name}: couldn't measure")
            failed += 1
        else:
            print(f"#{cid} {t} {name}: {lufs:.1f} LUFS, peak {peak:.1f} dBTP" if peak is not None
                  else f"#{cid} {t} {name}: {lufs:.1f} LUFS")
            done += 1
    print(f"{done} measured, {skipped} already measured (or no audio), {failed} not measured")


def setgainadj(contentid, value):
    if not dbquery("SELECT id FROM content WHERE id = %s", (contentid,)):
        raise SystemExit(f"no content #{contentid}")
    v = str(value).strip().lower().replace("db", "")
    try:
        g = None if v in ("", "0", "default", "none") else round(float(v), 1)
    except ValueError:
        raise SystemExit("an adjustment is a number of dB, e.g. -3 or 2.5 (0 for none)")
    if g is not None and not -20 <= g <= 20:
        raise SystemExit("an adjustment is between -20 and 20 dB")
    dbexec("UPDATE content SET gainadj = %s WHERE id = %s", (g, contentid))
    print(f"#{contentid}: {'no adjustment' if g is None else f'{g:+.1f} dB on top of the normalizing'} (from the next build)")


def adwindow(category=None, weeks=None):
    """Seasonal ad categories: list them, or set / clear one's weeks."""
    if category is None:
        wins = dbquery("SELECT category, weeks FROM adwindows ORDER BY category")
        if not wins:
            print("No seasonal ad categories: every commercial can air all year.\n"
                  "Set one with e.g.: addcontent.py adwindow xmas 48-53")
        for cat, w in wins:
            n = sum(1 for (c,) in dbquery("SELECT category FROM content WHERE type = 'commercial'")
                    if cat in catset(c))
            print(f"{cat:16} weeks {w:12} ({n} commercial{'s' if n != 1 else ''})")
        return
    try:
        cat = setadwindow(category, weeks)
    except ValueError as ex:
        raise SystemExit(str(ex))
    if weeks and str(weeks).strip().lower() not in ("none", "all", "-"):
        print(f"{cat}: its commercials only air in weeks {tidyweeks(weeks)} (from the next build)")
    else:
        print(f"{cat}: its commercials air all year again (from the next build)")


def setcutwide(showid, on):
    if not dbquery("SELECT id FROM shows WHERE id = %s", (showid,)):
        raise SystemExit(f"no show #{showid}")
    dbexec("UPDATE shows SET cutwide = %s WHERE id = %s", (1 if on else 0, showid))
    print(f"show #{showid}: full-frame (16:9) parts are {'cut' if on else 'kept'} when its breaks are found"
          + (" (for episodes already done: addcontent.py autogen --show %d --redo)" % showid if on else ""))


# ---------------------------------------------------------------------------
# Automatic crop detection (black borders)
# ---------------------------------------------------------------------------
AUTOCROP_SAMPLES = 10     # places in the file to look at
AUTOCROP_SLACK = 16       # borders thinner than this (pixels) count as no border


def framesize(path):
    """(width, height, sample aspect ratio) of the video. The SAR is the
    pixel shape: 1.0 for square pixels; DVD video (720x480) uses non-square
    pixels to display at 4:3 or 16:9."""
    cmd = ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
           'stream=width,height,sample_aspect_ratio', '-of', 'csv=p=0', str(path)]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout.strip().splitlines()
    try:
        parts = out[0].split(",")
        w, h = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return None
    sar = 1.0
    if len(parts) > 2 and ":" in parts[2]:
        num, den = parts[2].split(":")
        if num.isdigit() and den.isdigit() and int(num) and int(den):
            sar = int(num) / int(den)
    return w, h, sar


def fit43(w, h, x, y, fw, fh, sar):
    """The smallest 4:3 area (as displayed) containing the w x h picture at
    x,y, kept inside the fw x fh frame and centred on the picture. A 4:3
    picture comes back as it is; a widescreen picture keeps its letterbox
    bars (cropping them would stretch it when scaled to 4:3)."""
    aspect = w * sar / h                       # displayed shape of the picture
    if aspect > 4 / 3 * 1.03:                  # wider than 4:3: add height back
        nh = min(fh, int(round(w * sar * 3 / 4)))
        y = min(max(y - (nh - h) // 2, 0), fh - nh)
        h = nh
    elif aspect < 4 / 3 / 1.03:                # narrower than 4:3: add width back
        nw = min(fw, int(round(h * 4 / 3 / sar)))
        x = min(max(x - (nw - w) // 2, 0), fw - nw)
        w = nw
    w, h, x, y = w - w % 2, h - h % 2, x - x % 2, y - y % 2   # encoders want even numbers
    return w, h, x, y


STATIC_SAMPLES = 24        # frames compared to find a still frame graphic around the picture
STATIC_BANDS = 12          # each column (row) is split into this many bands; one moving band = moving
STATIC_MOVE = 4.0          # grey levels a band must vary by (std. dev. across samples) to count as moving
STATIC_DARK = 40           # a still border this dark (90% of it, 0-255) is just black bars: left to cropdetect


def _grabprofiles(path, t, cw, rh):
    """One frame at t as (columns, rows): the frame shrunk to cw x STATIC_BANDS
    grey, and to STATIC_BANDS x rh, both from one ffmpeg run (the second
    transposed so they sit side by side). None if it fails."""
    b = STATIC_BANDS
    vf = (f"format=gray,split[a][b];[a]scale={cw}:{b}:flags=area[c];"
          f"[b]scale={b}:{rh}:flags=area,transpose=clock_flip[r];[c][r]hstack")
    out = subprocess.run(['ffmpeg', '-v', 'error', '-ss', f"{t:.2f}", '-i', str(path), '-frames:v', '1',
                          '-filter_complex', vf, '-f', 'rawvideo', '-pix_fmt', 'gray', '-'],
                         capture_output=True).stdout
    width = cw + rh
    if len(out) != width * b:
        return None
    cols = [[out[band * width + x] for band in range(b)] for x in range(cw)]
    rows = [[out[band * width + cw + y] for band in range(b)] for y in range(rh)]
    return cols, rows


def _moving(profiles, n):
    """For n lines (columns or rows), each with STATIC_BANDS bands sampled over
    time, how much each one changes: the largest standard deviation of any of
    its bands across the samples."""
    k = len(profiles)
    out = []
    for i in range(n):
        best = 0.0
        for b in range(STATIC_BANDS):
            vals = [p[i][b] for p in profiles]
            m = sum(vals) / k
            best = max(best, (sum((v - m) ** 2 for v in vals) / k) ** 0.5)
        out.append(best)
    return out


def _fullframe_samples(cols, rows):
    """Samples where the whole outer edge of the frame looks different from
    usual at once: an uploader's full-frame intro, outro or plug. Left out
    when looking for a still border, but only if they're a minority (a
    picture that really fills the frame changes its edges all the time)."""
    k = len(cols)
    cw, rh = len(cols[0]), len(rows[0])
    ex, ey = max(1, cw // 25), max(1, rh // 25)
    cells = [("c", x, b) for x in list(range(ex)) + list(range(cw - ex, cw)) for b in range(STATIC_BANDS)]
    cells += [("r", y, b) for y in list(range(ey)) + list(range(rh - ey, rh)) for b in range(STATIC_BANDS)]
    val = lambda s, c: (cols if c[0] == "c" else rows)[s][c[1]][c[2]]
    med = {c: sorted(val(s, c) for s in range(k))[k // 2] for c in cells}
    odd = [s for s in range(k)
           if sum(1 for c in cells if abs(val(s, c) - med[c]) > WIDE_DIFF) > 0.5 * len(cells)]
    return odd if len(odd) <= 0.35 * k else []


def _edges(spread, minrun=3):
    """First and last+1 index of the moving lines: the first run of `minrun`
    moving lines from each side, so a stray noisy line doesn't count."""
    if not spread:
        return None
    centre = sorted(spread[len(spread) // 4: 3 * len(spread) // 4])
    level = max(STATIC_MOVE, 0.15 * centre[len(centre) // 2])
    moving = [s > level for s in spread]
    first = next((i for i in range(len(moving) - minrun + 1) if all(moving[i:i + minrun])), None)
    last = next((i for i in range(len(moving) - 1, minrun - 2, -1) if all(moving[i - minrun + 1:i + 1])), None)
    if first is None or last is None or last < first:
        return None
    return first, last + 1


def staticarea(path, fw, fh, length):
    """The part of the frame that changes over the file, (w, h, x, y), or None
    if it's (nearly) the whole frame or what's around it is black (plain black
    borders are left to cropdetect, as before). Finds a still frame graphic
    around the picture (artwork, a logo, coloured bars), which cropdetect
    can't: those pixels stay the same from scene to scene while the picture
    changes."""
    from concurrent.futures import ThreadPoolExecutor
    cw, rh = fw // 2, fh // 2                  # half resolution: positions accurate to 2 pixels
    times = [length * (0.05 + 0.9 * i / max(STATIC_SAMPLES - 1, 1)) for i in range(STATIC_SAMPLES)]
    with ThreadPoolExecutor(4) as pool:
        got = [g for g in pool.map(lambda t: _grabprofiles(path, t, cw, rh), times) if g]
    if len(got) < STATIC_SAMPLES // 2:
        return None
    cols, rows = [g[0] for g in got], [g[1] for g in got]
    odd = set(_fullframe_samples(cols, rows))
    if odd:
        cols = [c for s, c in enumerate(cols) if s not in odd]
        rows = [r for s, r in enumerate(rows) if s not in odd]
    xs, ys = _edges(_moving(cols, cw)), _edges(_moving(rows, rh))
    if not xs or not ys:
        return None
    x0, x1 = xs[0] * 2, min(xs[1] * 2, fw)
    y0, y1 = ys[0] * 2, min(ys[1] * 2, fh)
    if x0 <= AUTOCROP_SLACK and fw - x1 <= AUTOCROP_SLACK and y0 <= AUTOCROP_SLACK and fh - y1 <= AUTOCROP_SLACK:
        return None
    # how bright is the still part? black bars are cropdetect's job
    outside = [v for p in cols for i in list(range(xs[0])) + list(range(xs[1], cw)) for v in p[i]]
    outside += [v for p in rows for i in list(range(ys[0])) + list(range(ys[1], rh)) for v in p[i]]
    if outside and sorted(outside)[int(len(outside) * 0.9)] < STATIC_DARK:
        return None
    return x1 - x0, y1 - y0, x0, y0


def detectcrop(path, samples=AUTOCROP_SAMPLES):
    """Find the picture area inside a still frame graphic (see staticarea)
    and/or black borders. Looks at `samples` places spread over the middle 80%
    of the file (2 s each) with ffmpeg's cropdetect, and takes the crop most
    of them agree on.

    Returns (result, (w, h, x, y) or None, note):
      'crop'    - borders found: crop to w x h at x, y
      'none'    - no borders: (full width, full height, 0, 0)
      'unsure'  - samples disagree, or the picture would be tiny (e.g. a
                  mostly black file): nothing is suggested
      'error'   - the file couldn't be read
    """
    size = framesize(path)
    length = gettime(path)
    if not size or not length:
        return "error", None, "can't read the file"
    fw, fh, sar = size
    # a still frame graphic first; the black-border check then runs inside it
    # (trimming e.g. a dark tape edge on the picture itself)
    area = staticarea(path, fw, fh, length)
    ax, ay = (area[2], area[3]) if area else (0, 0)
    pre = f"crop={area[0]}:{area[1]}:{ax}:{ay}," if area else ""
    found = Counter()
    for i in range(samples):
        t = length * (0.1 + 0.8 * i / max(samples - 1, 1))
        cmd = ['ffmpeg', '-hide_banner', '-ss', f"{t:.2f}", '-i', str(path), '-t', '2',
               '-vf', pre + 'cropdetect=limit=24:round=2:reset=0', '-an', '-f', 'null', '-']
        err = subprocess.run(cmd, capture_output=True, text=True).stderr
        crops = re.findall(r'crop=(-?\d+):(-?\d+):(-?\d+):(-?\d+)', err)
        if crops:
            w, h, x, y = (int(v) for v in crops[-1])
            if w > 0 and h > 0 and x >= 0 and y >= 0:
                found[(w, h, x + ax, y + ay)] += 1
    if not found:
        return "unsure", None, "no usable samples (all black?)"
    # most common answer; on a tie, the larger picture (dark scenes shrink it)
    (w, h, x, y), votes = max(found.items(), key=lambda kv: (kv[1], kv[0][0] * kv[0][1]))
    total = sum(found.values())
    if fw - w <= AUTOCROP_SLACK and fh - h <= AUTOCROP_SLACK:
        return "none", (fw, fh, 0, 0), f"{fw}x{fh}, no borders"
    if votes * 2 < total:
        return "unsure", None, f"samples disagree ({votes} of {total} agree on {w}x{h})"
    if w * h < 0.25 * fw * fh:
        return "unsure", None, f"picture would be only {w}x{h} of {fw}x{fh}"
    # thin "borders" are detection noise: keep the full width/height
    if fw - w <= AUTOCROP_SLACK:
        w, x = fw, 0
    if fh - h <= AUTOCROP_SLACK:
        h, y = fh, 0
    kind = ("windowbox" if x and y else "pillarbox" if x else "letterbox" if y else "border")
    if area:
        kind = "still frame graphic" + ("" if (w, h, x, y) == area else ", then black borders")
    pic = f"{w * sar / h:.2f}:1 picture"
    w, h, x, y = fit43(w, h, x, y, fw, fh, sar)
    if fw - w <= AUTOCROP_SLACK and fh - h <= AUTOCROP_SLACK:
        return "none", (fw, fh, 0, 0), f"{fw}x{fh}, {kind} around a {pic}: kept as it is (already fits 4:3)"
    return "crop", (w, h, x, y), f"{fw}x{fh} -> {w}x{h} at {x},{y} ({kind}, {pic})"


SHOWCROP_MIN = 3        # episodes that must agree before their crop is lent to an unsure one
SHOWCROP_SLACK = 8      # pixels: crops whose edges are all this close count as agreeing
                        # (each episode is measured on its own, so soft picture edges vary a little)


def showcrop(showid, fsize, exclude, pending=None, _sizes={}):
    """The crop most of a show's episodes have, among those whose files are
    the same frame size as fsize: (w, h, x, y, votes, out_of), or None if
    fewer than SHOWCROP_MIN agree or they don't agree by a clear majority.
    pending: {content id: crop} found this run but not written yet (dry run)."""
    rows = dbquery("SELECT id, sourcepath, cropw, croph, cropx, cropy FROM content "
                   "WHERE showid = %s AND type = 'show' AND id <> %s", (showid, exclude))
    votes = Counter()
    for cid, path, w, h, x, y in rows:
        crop = (pending or {}).get(cid) or ((w, h, x, y or 0) if w else None)
        if not crop or not path:
            continue
        if path not in _sizes:
            _sizes[path] = framesize(path) if os.path.exists(path) else None
        size = _sizes[path]
        if not size or size[:2] != fsize[:2]:
            continue
        votes[tuple(crop)] += 1
    if not votes:
        return None
    total = sum(votes.values())

    def near(a, b):
        return all(abs(p - q) <= SHOWCROP_SLACK for p, q in
                   zip((a[2], a[3], a[2] + a[0], a[3] + a[1]), (b[2], b[3], b[2] + b[0], b[3] + b[1])))
    # the crop with the most episodes within a few pixels of it (ties: more exact matches)
    crop = max(votes, key=lambda c: (sum(v for d, v in votes.items() if near(c, d)), votes[c]))
    group = {d: v for d, v in votes.items() if near(crop, d)}
    n = sum(group.values())
    crop = max(group, key=lambda d: group[d])            # lend the group's most common exact crop
    if n < SHOWCROP_MIN or n * 2 <= total:
        return None
    w, h, x, y = crop
    if x + w > fsize[0] or y + h > fsize[1]:
        return None
    return (w, h, x, y, n, total)


def showcropvotes(showid, fsize, exclude):
    """The crops a show's other episodes (same frame size) have, most
    common first, for a message: '1456x1080 at 232,0 x23, ...'."""
    votes = Counter()
    for cid, path, w, h, x, y in dbquery("SELECT id, sourcepath, cropw, croph, cropx, cropy FROM content "
                                         "WHERE showid = %s AND type = 'show' AND id <> %s", (showid, exclude)):
        if w and path and os.path.exists(path) and (framesize(path) or (0, 0))[:2] == fsize[:2]:
            votes[(w, h, x, y or 0)] += 1
    return ", ".join(f"{w}x{h} at {x},{y} x{n}" for (w, h, x, y), n in votes.most_common(5)) or "none"


def autocrop(ids=None, showid=None, ctype=None, force=False, dryrun=False):
    """Detect and store crop values. Only items with no crop set are looked
    at, unless force. When an episode comes out unsure, it gets the crop
    most of its show's other episodes (same frame size) have, if they agree
    clearly; anything else unsure is reported, never written."""
    where, params = [], []
    if ids:
        where.append("id IN (" + ", ".join(["%s"] * len(ids)) + ")")
        params += ids
    if showid is not None:
        where.append("showid = %s AND type = 'show'")
        params.append(showid)
    if ctype:
        where.append("type = %s")
        params.append(ctype)
    if not force:
        where.append("(cropw IS NULL OR cropw = 0)")
    rows = dbquery("SELECT id, type, title, sourcepath, showid FROM content"
                   + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id", tuple(params))
    if not rows:
        print("nothing to check" + ("" if force else " (items that already have crop values are skipped; "
                                    "add --force to redo them)"))
        return
    tally = Counter()
    found = {}              # crops found this run (so a dry run can still lend them)
    unsure = []
    for cid, ctype_, title, path, sid in rows:
        label = f"#{cid} {ctype_}" + (f" {title}" if title else f" {os.path.basename(path or '')}")
        if not path or not os.path.exists(path):
            print(f"  {label}: FILE MISSING")
            tally["missing"] += 1
            continue
        result, crop, note = detectcrop(path)
        if result in ("crop", "none"):
            tally[result] += 1
            found[cid] = crop
            w, h, x, y = crop
            if not dryrun:
                dbexec("UPDATE content SET cropw = %s, croph = %s, cropx = %s, cropy = %s WHERE id = %s",
                       (w, h, x, y, cid))
            print(f"  {label}: {note}")
        elif result == "unsure" and ctype_ == "show" and sid is not None:
            unsure.append((cid, label, path, sid, note))      # settled after the rest of the show
        else:
            tally[result] += 1
            print(f"  {label}: {result.upper()} - {note}; set it by hand if needed")
    # unsure episodes: borrow the crop the show's other episodes agree on
    for cid, label, path, sid, note in unsure:
        fsize = framesize(path)
        lend = showcrop(sid, fsize, cid, found) if fsize else None
        if lend:
            w, h, x, y, n, total = lend
            tally["fromshow"] += 1
            found[cid] = (w, h, x, y)
            if not dryrun:
                dbexec("UPDATE content SET cropw = %s, croph = %s, cropx = %s, cropy = %s WHERE id = %s",
                       (w, h, x, y, cid))
            print(f"  {label}: unsure ({note}); used the show's usual crop {w}x{h} at {x},{y} "
                  f"({n} of {total} episodes within {SHOWCROP_SLACK} pixels of it)")
        else:
            tally["unsure"] += 1
            print(f"  {label}: UNSURE - {note}; not enough of the show's other episodes (same frame "
                  f"size, at least {SHOWCROP_MIN}, a clear majority within {SHOWCROP_SLACK} pixels) agree on a "
                  f"crop to use theirs (they have: {showcropvotes(sid, fsize, cid) if fsize else '?'}): "
                  "set it by hand if needed")
    print(("would set" if dryrun else "set") +
          f": {tally['crop']} cropped, {tally['none']} without borders"
          + (f", {tally['fromshow']} from the show's usual crop" if tally["fromshow"] else "")
          + (f"; {tally['unsure']} unsure" if tally["unsure"] else "")
          + (f"; {tally['error'] + tally['missing']} unreadable/missing"
             if tally["error"] + tally["missing"] else "")
          + (" (dry run, nothing changed)" if dryrun else ""))


# ---------------------------------------------------------------------------
# Splitting commercial compilations (see adsplit.py for how it works)
# ---------------------------------------------------------------------------
def _fpfor(path, segments):
    """Encoded fingerprint for a single-segment clip, or None."""
    if not adsplit.fptool() or not segments or ";" in segments or segments.strip() == "autogen":
        return None
    try:
        a, b = (tstofloat(v) for v in segments.split("-"))
    except ValueError:
        return None
    return adsplit.fpencode(adsplit.fingerprint(path, a, b - a))


def _libraryindex():
    """(index of every fingerprinted commercial, number without a fingerprint)."""
    idx = adsplit.FPIndex()
    missing = 0
    for cid, segs, fp in dbquery("SELECT id, segments, fingerprint FROM content WHERE type = 'commercial'"):
        if not fp:
            missing += 1
            continue
        try:
            idx.add(cid, adsplit.fpdecode(fp), getlen(segs))
        except (ValueError, IndexError):
            pass
    return idx, missing


def parsecats(items, path=None):
    """--cat N=CATEGORIES (and the web interface's JSON file) -> {N: 'categories'}, or None."""
    out = {}
    if path:
        with open(path) as f:
            out.update({int(k): v or "" for k, v in json.load(f).items()})
    for item in items or []:
        n, sep, cats = item.partition("=")
        if not sep or not n.strip().isdigit():
            raise SystemExit(f"--cat: can't read {item!r} (use N=CATEGORIES, e.g. 3=kids)")
        out[int(n)] = cats
    return out or None


def parsepick(text):
    """'3,5,17-20' -> {3, 5, 17, 18, 19, 20}"""
    out = set()
    for part in (text or "").replace(" ", "").split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise SystemExit(f"--pick: can't read {part!r} (use numbers and ranges, e.g. 3,5,17-20)")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        out.update(range(min(a, b), max(a, b) + 1))
    return out


def _scanid(path, black_th, silence_db, tape, black_min=None):
    st = os.stat(path)
    return {"path": os.path.realpath(path), "size": st.st_size, "mtime": int(st.st_mtime),
            "black": black_th, "silence": silence_db, "tape": bool(tape), "cuts": adsplit.CUTS_VERSION,
            "blackmin": adsplit.MIN_BLACK if black_min is None else float(black_min)}


def _savepieces(out, path, black_th, silence_db, tape, pieces, strong, breaks, default, black_min=None):
    keep = ("start", "end", "length", "flag", "dupe", "cut_in", "cut_out")
    data = {"scan": _scanid(path, black_th, silence_db, tape, black_min), "strong": strong, "breaks": breaks,
            "pieces": [dict({k: p.get(k) for k in keep}, n=k, fp=p.get("fpenc") or adsplit.fpencode(p.get("fp")),
                            add=p in default) for k, p in enumerate(pieces, 1)]}
    with open(out, "w") as f:
        json.dump(data, f)


def _loadpieces(src, path, black_th, silence_db, tape, black_min=None):
    """The pieces saved by the look-through run, if they're for this same file and settings."""
    try:
        with open(src) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if data.get("scan") != _scanid(path, black_th, silence_db, tape, black_min):
        print("the saved scan is for another file or other settings (or the file changed): scanning again")
        return None
    pieces = []
    for p in data["pieces"]:
        p["fpenc"] = p.pop("fp", None)
        pieces.append(p)
    return pieces, data.get("strong", 0), data.get("breaks")


def splitcoms(path, category=None, dryrun=False, include_flagged=False, sheet="auto", dupes=True,
              crop=True, black_th=0.10, silence_db=-45, tape=False, pick=None, savepieces=None, reuse=None,
              piececats=None, black_min=None):
    """Find the ads in a compilation and add each new one as a commercial
    (a time range in the compilation file, no new files). Flagged pieces
    (odd lengths) and duplicates are left out unless include_flagged.
    tape: the file is a whole recorded tape with programmes; only ads in
    breaks (runs of two or more between programme stretches) are taken."""
    path = str(path).replace("\\", "")
    if not os.path.exists(path):
        raise SystemExit(f"no such file: {path}")
    loaded = _loadpieces(reuse, path, black_th, silence_db, tape, black_min) if reuse else None
    if loaded:
        pieces, strong, breaks = loaded
        dupes = False                     # already checked by the look-through run
        print(f"using the scan from the look-through run ({len(pieces)} pieces)")
    else:
        print(f"scanning {os.path.basename(path)} for black + silence ...", flush=True)
        duration, cands = adsplit.boundaries(path, black_th, silence_db, black_min)
        if not duration:
            raise SystemExit("couldn't read the file")
        strong = sum(1 for c in cands if c[1] == adsplit.STRONG)
        pieces = adsplit.planads(duration, cands, tape)
        breaks = adsplit.tapefilter(pieces) if tape else None
    if strong == 0 and not loaded:
        print("no black-and-silent gaps found: this compilation may be edited without gaps between ads, "
              "or need looser thresholds (--black-th 0.15, --silence-db -40)")

    if dupes and not adsplit.fptool():
        print("duplicate check off: needs ffmpeg built with chromaprint, or the fpcalc tool "
              "(apt install libchromaprint-tools)")
        dupes = False
    if dupes:
        library, missing = _libraryindex()
        if missing:
            print(f"note: {missing} commercials in the library have no fingerprint yet and can't be "
                  "matched (run: addcontent.py fingerprint)")
        here = adsplit.FPIndex()
        rescued = 0
        for k, p in enumerate(pieces, 1):
            if p["flag"] in ("too short", "programme"):
                continue                  # never added, so no need to fingerprint
            fp = adsplit.fingerprint(path, p["start"], p["length"])
            p["fp"] = fp
            # a "lone" piece that turns out to be a known ad was in a break after all
            lone = p["flag"] == adsplit.LONE
            key, ber = library.match(fp, p["length"])
            if key:
                p["dupe"] = f"already in library (#{key})"
                if tape:
                    rescued += adsplit.rescue(pieces, k - 1)
                continue
            key, ber = here.match(fp, p["length"])
            if key:
                p["dupe"] = f"repeat of #{key}"
                if tape and (lone or pieces[key - 1]["flag"] == adsplit.LONE):
                    rescued += adsplit.rescue(pieces, k - 1) + adsplit.rescue(pieces, key - 1)
                continue
            here.add(k, fp, p["length"])
        if rescued:
            breaks = adsplit.countbreaks(pieces)
            print(f"{rescued} piece{'s' if rescued != 1 else ''} that looked like scenes inside a programme "
                  "matched known ads: their breaks are counted after all")

    print(f"\n{'#':>4}  {'start':>10}  {'length':>6}  notes")
    for k, p in enumerate(pieces, 1):
        notes = p["flag"] or p.get("dupe")
        if not notes:
            weak = {p["cut_in"], p["cut_out"]} & {"black", "silence"}
            notes = "new" + (" (a boundary was black-only or silence-only: check it)" if weak else "")
        print(f"{k:>4}  {adsplit.fmt(p['start']):>10}  {adsplit.mmss(p['length']):>6}  {notes}")
    never = ("too short", "programme", adsplit.LONE)      # not ads: --include-flagged doesn't add these
    new = [p for p in pieces if not p.get("dupe") and (not p["flag"] or (include_flagged and p["flag"] not in never))]
    flagged = sum(1 for p in pieces if p["flag"] and p["flag"] not in never)
    dup = sum(1 for p in pieces if p.get("dupe"))
    if tape:
        prog = sum(1 for p in pieces if p["flag"] == "programme")
        lone = sum(1 for p in pieces if p["flag"] == adsplit.LONE)
        print(f"\nwhole tape: {breaks} commercial break{'s' if breaks != 1 else ''}, {prog} programme "
              f"stretch{'es' if prog != 1 else ''}" + (f", {lone} lone piece{'s' if lone != 1 else ''} "
              "inside programmes left out" if lone else ""))
    default = new
    if pick is not None:
        bad = sorted(k for k in pick if not 1 <= k <= len(pieces))
        if bad:
            raise SystemExit(f"--pick: no piece {', '.join(map(str, bad))} (there are {len(pieces)})")
        new = [pieces[k - 1] for k in sorted(pick)]
        odd = [f"#{k} ({pieces[k - 1]['flag'] or pieces[k - 1].get('dupe')})" for k in sorted(pick)
               if pieces[k - 1]["flag"] or pieces[k - 1].get("dupe")]
        print(f"\npicked {len(new)} of {len(pieces)} pieces: {', '.join(str(k) for k in sorted(pick)) or 'none'}")
        if odd:
            print("adding these even though they're flagged: " + "; ".join(odd))
    else:
        print(f"\n{len(pieces)} pieces: {len(new)} to add, {flagged} flagged, {dup} duplicates"
              + ("" if include_flagged or not flagged else " (flagged ones are added with --include-flagged)")
              + " (or choose them yourself with --pick)")
    if savepieces:
        _savepieces(savepieces, path, black_th, silence_db, tape, pieces, strong, breaks, default, black_min)

    if sheet:
        out = sheet if sheet != "auto" else os.path.splitext(os.path.basename(path))[0] + ".contact.jpg"
        made = adsplit.contactsheet(path, pieces, out)
        print(f"contact sheet: {made}" if made else "contact sheet: couldn't be made")

    if dryrun:
        print("dry run: nothing added")
        return pieces
    if strong == 0 and pick is None:
        print("nothing added: with no clear gaps the pieces above are guesses. "
              "Try --black-th 0.15 --silence-db -40 (with --dry-run first).")
        return pieces
    cw = ch = cx = cy = 0
    if crop and new:
        result, box, note = detectcrop(path)
        if result in ("crop", "none"):
            cw, ch, cx, cy = box
            print(f"crop for all of them: {note}")
        else:
            print(f"crop not set ({note}); run autocrop or set it by hand")
    base = os.path.splitext(os.path.basename(path))[0]
    for k, p in enumerate(pieces, 1):
        if p in new:
            if not (p.get("fpenc") or p.get("fp") is not None) and adsplit.fptool():
                p["fp"] = adsplit.fingerprint(path, p["start"], p["length"])   # a picked lone piece, say
            cats = catlist(piececats[k]) if piececats and k in piececats else category
            cid = addfiller("commercial", path, f"{p['start']:.3f}-{p['end']:.3f}", cats or None, 0, 0,
                            cw, ch, cx, cy, title=f"{base} #{k}",
                            fingerprint=p.get("fpenc") or adsplit.fpencode(p.get("fp")) or "")
            p["id"] = cid
            if piececats and k in piececats:
                print(f"  #{k} -> commercial #{cid}" + (f" ({cats})" if cats else " (no category)"))
    own = len([k for k in (piececats or {}) if any(p is pieces[k - 1] for p in new) and 0 < k <= len(pieces)])
    print(f"added {len(new)} commercials" + (f" (category {category})" if category else "")
          + (f", {own} with their own categories" if own else ""))
    return pieces


def fingerprintall(force=False):
    """Fingerprint commercials that don't have one yet (all of them with force)."""
    if not adsplit.fptool():
        raise SystemExit("needs ffmpeg built with chromaprint, or the fpcalc tool (apt install libchromaprint-tools)")
    rows = dbquery("SELECT id, sourcepath, segments FROM content WHERE type = 'commercial'"
                   + ("" if force else " AND (fingerprint IS NULL OR fingerprint = '')"))
    done = failed = 0
    for cid, path, segs in rows:
        fp = _fpfor(path, segs) if path and os.path.exists(path) else None
        if fp:
            dbexec("UPDATE content SET fingerprint = %s WHERE id = %s", (fp, cid))
            done += 1
        else:
            failed += 1
    print(f"fingerprinted {done} commercials" + (f"; {failed} couldn't be (missing file or no audio)" if failed else ""))


# ---------------------------------------------------------------------------
# Listing the library
# ---------------------------------------------------------------------------
def _mmss(secs):
    secs = int(round(secs))
    return f"{secs // 3600}:{(secs % 3600) // 60:02d}:{secs % 60:02d}" if secs >= 3600 \
        else f"{secs // 60}:{secs % 60:02d}"


def _status(sourcepath, segments):
    """Short notes for a content row: missing file, breaks still to find."""
    notes = []
    if sourcepath and not os.path.exists(sourcepath):
        notes.append("FILE MISSING")
    if not segments:
        notes.append("no segments")
    elif segments.strip() == "autogen":
        notes.append("breaks pending (run autogen)")
    return notes


def _seginfo(segments):
    """(running time, number of breaks) from a segments string."""
    if not segments or segments.strip() == "autogen":
        return None, None
    parts = [p.strip() for p in segments.split(";") if p.strip()]
    try:
        return sum(getlen(p) for p in parts), len(parts) - 1
    except (ValueError, IndexError):
        return None, None


def setadcats(showid=None, contentid=None, cats=""):
    """Set a show's or a movie's ad categories ('' = any commercial)."""
    value = catlist(cats) or None
    if showid is not None:
        if not dbquery("SELECT id FROM shows WHERE id = %s", (showid,)):
            raise SystemExit(f"no show #{showid}")
        dbexec("UPDATE shows SET adcats = %s WHERE id = %s", (value, showid))
        what = f"show #{showid}"
    else:
        row = dbquery("SELECT type FROM content WHERE id = %s", (contentid,))
        if not row or row[0][0] != "movie":
            raise SystemExit(f"#{contentid} isn't a movie (for a show's episodes, use --show)")
        dbexec("UPDATE content SET adcats = %s WHERE id = %s", (value, contentid))
        what = f"movie #{contentid}"
    want, never = adtags(value)
    print(f"{what}: plays {'commercials in ' + ', '.join(sorted(want)) if want else 'any commercial'}"
          + (f" except {', '.join(sorted(never))}" if never else ""))


def listadcats():
    """Commercial categories, how many commercials each has, and which shows,
    movies and plan blocks play them."""
    counts = {}
    for (text,) in dbquery("SELECT category FROM content WHERE type = 'commercial'"):
        for c in catset(text):
            counts[c] = counts.get(c, 0) + 1
    users, kept = {}, {}

    def note(text, who):
        want, never = adtags(text)
        for c in want:
            users.setdefault(c, []).append(who)
        for c in never:
            kept.setdefault(c, []).append(who)
    for sid, title, ads in dbquery("SELECT id, title, adcats FROM shows WHERE adcats IS NOT NULL AND adcats <> ''"):
        note(ads, f"show #{sid} {title}")
    for cid, title, ads in dbquery("SELECT id, title, adcats FROM content WHERE type = 'movie' "
                                   "AND adcats IS NOT NULL AND adcats <> ''"):
        note(ads, f"movie #{cid} {title}")
    for bid, ch, ads in dbquery("SELECT id, channel, adcats FROM plan WHERE adcats IS NOT NULL AND adcats <> ''"):
        note(ads, f"ch {ch} block #{bid}")
    names = sorted(set(counts) | set(users) | set(kept))
    if not names:
        print("no commercial categories yet")
        return
    print(f"{'category':20} {'ads':>5}  played by / kept out of")
    for c in names:
        n = counts.get(c, 0)
        line = ", ".join(users.get(c, [])) or "-"
        if kept.get(c):
            line += "   NOT in: " + ", ".join(kept[c])
        print(f"{c[:20]:20} {n:>5}  {line}" + ("   <- no commercials: plays any commercial" if not n and users.get(c) else ""))
    print("\nA show, movie or plan block with ad categories plays only commercials in them (repeating them\n"
          "when needed; a show's win over its block's). -name leaves a category out (a block's exclusions\n"
          "apply to every show in it). Without ad categories: any commercial.\n"
          "Set them with: addcontent.py adcats --show ID CATS | --movie ID CATS;  "
          "schedule.py plan add/edit ... --ads CATS")


def listsummary():
    print("Library:")
    shows = dbquery("SELECT COUNT(*) FROM shows")[0][0]
    print(f"  {shows:6} show{'' if shows == 1 else 's'}")
    for ctype, label in (("show", "episodes"), ("movie", "movies"), ("commercial", "commercials"),
                         ("bumper", "bumpers"), ("testcard", "test cards"), ("op", "openings"), ("ed", "endings"),
                         ("infomercial", "infomercials"), ("musicvideo", "music videos"),
                         ("signoff", "sign-offs"), ("signon", "sign-ons")):
        n = dbquery("SELECT COUNT(*) FROM content WHERE type = %s", (ctype,))[0][0]
        pending = dbquery("SELECT COUNT(*) FROM content WHERE type = %s AND segments = 'autogen'",
                          (ctype,))[0][0]
        if n == 1:
            label = {"episodes": "episode", "movies": "movie", "commercials": "commercial",
                     "bumpers": "bumper", "test cards": "test card", "openings": "opening",
                     "endings": "ending", "infomercials": "infomercial", "music videos": "music video",
                     "sign-offs": "sign-off", "sign-ons": "sign-on"}[label]
        print(f"  {n:6} {label}" + (f"  ({pending} with breaks pending)" if pending else ""))
    print("\nMore detail: addcontent.py list shows|episodes SHOWID|movies|commercials|bumpers|testcard|op|ed|signoff|signon")


def listshows(category=None):
    q = ("SELECT s.id, s.title, s.category, s.timeslotlen, s.serial, s.seasonlock, "
         "COUNT(c.id), SUM(CASE WHEN c.segments = 'autogen' THEN 1 ELSE 0 END) "
         "FROM shows s LEFT JOIN content c ON c.showid = s.id AND c.type = 'show' ")
    if category:
        rows = [r for r in dbquery(q + "GROUP BY s.id, s.title, s.category, s.timeslotlen, s.serial, "
                                   "s.seasonlock ORDER BY s.category, s.title") if hascat(r[2], category)]
    else:
        rows = dbquery(q + "GROUP BY s.id, s.title, s.category, s.timeslotlen, s.serial, s.seasonlock "
                       "ORDER BY s.category, s.title")
    if not rows:
        print("no shows" + (f" in category {category!r}" if category else ""))
        return
    print(f"{'id':>5}  {'title':32} {'category':14} {'slot':>5} {'eps':>4}  notes")
    for sid, title, cat, slot, serial, lock, eps, pending in rows:
        notes = []
        if serial == 1:
            notes.append("in order")
        if lock == 1:
            notes.append("season lock")
        if not eps:
            notes.append("NO EPISODES")
        if pending:
            notes.append(f"{pending} breaks pending")
        print(f"{sid:>5}  {(title or '')[:32]:32} {(cat or '')[:14]:14} "
              f"{(int(slot) // 60 if slot else 0):>4}m {eps:>4}  {', '.join(notes)}")


def listepisodes(showid):
    show = dbquery("SELECT title, category, timeslotlen FROM shows WHERE id = %s", (showid,))
    if not show:
        raise SystemExit(f"no show with id {showid} (see: addcontent.py list shows)")
    title, cat, slot = show[0]
    rows = dbquery("SELECT id, seasonid, episodeid, title, timeslotlen, segments, sourcepath "
                   "FROM content WHERE showid = %s AND type = 'show' "
                   "ORDER BY seasonid, episodeid", (showid,))
    print(f"{title} ({cat}, {int(slot) // 60 if slot else '?'} min slot): {len(rows)} episodes")
    print(f"{'id':>6}  {'ep':8} {'title':34} {'length':>7} {'breaks':>6}  notes")
    for cid, season, ep, etitle, eslot, segs, path in rows:
        length, breaks = _seginfo(segs)
        print(f"{cid:>6}  S{season}E{ep:<5} {(etitle or '')[:34]:34} "
              f"{_mmss(length) if length else '-':>7} {breaks if breaks is not None else '-':>6}  "
              f"{', '.join(_status(path, segs))}")


def listmovies():
    rows = dbquery("SELECT id, title, year, timeslotlen, segments, sourcepath FROM content "
                   "WHERE type = 'movie' ORDER BY title")
    if not rows:
        print("no movies")
        return
    print(f"{'id':>6}  {'title':36} {'year':>4} {'slot':>5} {'length':>7}  notes")
    for cid, title, year, slot, segs, path in rows:
        length, _ = _seginfo(segs)
        print(f"{cid:>6}  {(title or '')[:36]:36} {year or '':>4} "
              f"{(int(slot) // 60 if slot else 0):>4}m {_mmss(length) if length else '-':>7}  "
              f"{', '.join(_status(path, segs))}")


def listfillers(ctype, category=None):
    if category:
        rows = [r for r in dbquery("SELECT id, segments, category, sourcepath FROM content "
                                   "WHERE type = %s ORDER BY sourcepath, id", (ctype,)) if hascat(r[2], category)]
    else:
        rows = dbquery("SELECT id, segments, category, sourcepath FROM content "
                       "WHERE type = %s ORDER BY sourcepath, id", (ctype,))
    if not rows:
        print(f"no {({'testcard': 'test card', 'musicvideo': 'music video', 'signoff': 'sign-off', 'signon': 'sign-on'}.get(ctype, ctype))}s" + (f" in category {category!r}" if category else ""))
        return
    total = 0
    print(f"{'id':>6}  {'length':>7}  {'category':12} file")
    for cid, segs, cat, path in rows:
        length, _ = _seginfo(segs)
        total += length or 0
        notes = _status(path, segs)
        at = ""
        if segs and segs.strip() != "autogen":
            try:
                start = getlen("0-" + segs.split(";")[0].split("-")[0])
                at = f" @ {_mmss(start)}" if start > 0 else ""
            except (ValueError, IndexError):
                pass
        print(f"{cid:>6}  {_mmss(length) if length else '-':>7}  {(cat or '')[:12]:12} "
              f"{os.path.basename(path or '')}{at}" + (f"  [{', '.join(notes)}]" if notes else ""))
    label = {"testcard": "test card", "signoff": "sign-off", "signon": "sign-on"}.get(ctype, ctype)
    print(f"{len(rows)} {label}{'' if len(rows) == 1 else 's'}, {_mmss(total)} in total")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def _cropargs(p):
    p.add_argument("--oset", type=float, default=0, help="time offset applied to every segment (s)")
    p.add_argument("--nr", type=int, default=0, help="noise reduction (not used yet)")
    p.add_argument("--cropw", type=int, default=0, help="crop width (0 = no crop)")
    p.add_argument("--croph", type=int, default=0, help="crop height")
    p.add_argument("--cropx", type=int, default=0, help="crop x offset (from the left)")
    p.add_argument("--cropy", type=int, default=0, help="crop y offset (from the top)")


def main(argv):
    ap = argparse.ArgumentParser(
        prog="addcontent.py",
        description="Add content to the linear TV database. Times are in seconds "
                    "(a half-hour slot is 1800). Segments are 'start-end;start-end...'; "
                    "'autogen' means find the breaks later with the autogen command.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("show", help="add a show (episodes are added to it separately)")
    p.add_argument("title")
    p.add_argument("timeslotlen", type=int, help="slot length in seconds, e.g. 1800")
    p.add_argument("category", help="schedule category it airs in, e.g. prime, kids (several: \"kids, cartoon\")")
    p.add_argument("--ads", metavar="CATEGORIES", help="ad categories: which commercials it plays (default any)")
    p.add_argument("--per-slot", type=int, metavar="N", help="short shows: episodes aired back to back in each "
                                                             "slot, e.g. 2 for 11-minute episodes in a 1800 slot")

    p = sub.add_parser("episodes", help="add every episode file in a folder and its subfolders "
                                        "(names parsed by guessit)")
    p.add_argument("showid", type=int)
    p.add_argument("timeslotlen", type=int, help="slot length in seconds, e.g. 1800 (30, 60 ... are taken as minutes)")
    p.add_argument("folder")
    p.add_argument("--dry-run", action="store_true", help="list what would be added, add nothing")
    p.add_argument("--check", action="store_true", help="with --dry-run: also try each file the way a build "
                                                         "cuts it (playout.py check)")
    _cropargs(p)

    p = sub.add_parser("episode", help="add one episode")
    p.add_argument("showid", type=int)
    p.add_argument("season", type=int)
    p.add_argument("episode", type=int)
    p.add_argument("timeslotlen", type=int)
    p.add_argument("title")
    p.add_argument("file")
    p.add_argument("--segments", default="autogen")
    _cropargs(p)

    p = sub.add_parser("movie", help="add a movie")
    p.add_argument("title")
    p.add_argument("year", type=int)
    p.add_argument("timeslotlen", type=int, help="slot length in seconds, e.g. 7200")
    p.add_argument("file")
    p.add_argument("--description", default="")
    p.add_argument("--segments", default="autogen")

    p = sub.add_parser("infomercials", help="add every video in folders (or files) as infomercials, titled from "
                                            "their file names")
    p.add_argument("paths", nargs="+", metavar="FOLDER_OR_FILE")
    p.add_argument("--recursive", action="store_true", help="look in subfolders too")
    p.add_argument("--dry-run", action="store_true", help="list what would be added")
    p.add_argument("--check", action="store_true", help="with --dry-run: also try each file the way a build "
                                                         "cuts it (playout.py check)")

    p = sub.add_parser("musicvideos", help="add every video in folders (or files) as music videos, titled "
                                           "'Artist - Title' from their tags or file names")
    p.add_argument("paths", nargs="+", metavar="FOLDER_OR_FILE")
    p.add_argument("--category", help="their categories, e.g. '80s, rock' (a 'music:80s' plan block plays "
                                      "only those in 80s)")
    p.add_argument("--recursive", action="store_true", help="look in subfolders too")
    p.add_argument("--dry-run", action="store_true", help="list what would be added")
    p.add_argument("--check", action="store_true", help="with --dry-run: also try each file the way a build "
                                                         "cuts it (playout.py check)")

    p = sub.add_parser("musicvideo", help="add one music video (aired by 'music' plan blocks)")
    p.add_argument("file")
    p.add_argument("--title", help="'Artist - Title' (default: from its tags or file name)")
    p.add_argument("--year", type=int)
    p.add_argument("--category", help="e.g. '80s, rock'")

    p = sub.add_parser("infomercial", help="add an infomercial (aired by 'infomercials' plan blocks)")
    p.add_argument("file")
    p.add_argument("--title", required=True)
    p.add_argument("--slot", type=int, help="slot length in minutes (or seconds if 300+); default: rounded up to "
                                            "the next half hour")
    p.add_argument("--segments", default=None, help="the part(s) to play (default: the whole file)")
    p.add_argument("--description", default="")

    for kind, helptext in (("commercial", "add a commercial"),
                           ("bumper", "add a bumper (fills gaps after commercials)"),
                           ("testcard", "add the test card (fills what's left, cut to size)"),
                           ("op", "add an OP (opening theme) clip; give it to shows with 'themes'"),
                           ("ed", "add an ED (ending theme) clip; give it to shows with 'themes'"),
                           ("signoff", "add a station sign-off clip (played before a dark plan block)"),
                           ("signon", "add a station sign-on clip (played at the end of a dark plan block)")):
        p = sub.add_parser(kind, help=helptext)
        p.add_argument("file")
        p.add_argument("--segments", default=None, help="default: the whole file")
        if kind in ("op", "ed", "signoff", "signon"):
            p.add_argument("--title", default=None)
        if kind == "commercial":
            p.add_argument("--category", default=None)
        _cropargs(p)

    p = sub.add_parser("themes", help="set a show's (or one episode's / movie's) OP and ED clips and where they go")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", type=int, metavar="ID")
    g.add_argument("--episode", type=int, metavar="CONTENTID", help="one episode or movie (overrides its show)")
    p.add_argument("--op", metavar="CLIPID|none|show",
                   help="the OP clip's content id; none = no OP; show = (episode only) use the show's")
    p.add_argument("--ed", metavar="CLIPID|none|show", help="the ED clip, the same way")
    p.add_argument("--op-place", choices=OP_PLACES_CLI,
                   help="before = OP then part 1 (default); break = OP, a break, part 1; cold = part 1, OP, part 2")
    p.add_argument("--ed-place", choices=ED_PLACES_CLI,
                   help="after = last part, ED, final break (default); final = last part, final break, ED")

    p = sub.add_parser("wide", help="how a show's or items' picture wider than 4:3 (e.g. 16:9) is fitted")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--show", type=int, metavar="ID")
    g.add_argument("--id", type=int, metavar="CONTENTID", help="one episode, movie or clip (overrides its show)")
    p.add_argument("--type", choices=["show", "movie", "commercial", "bumper", "testcard", "op", "ed", "signoff", "signon", "infomercial",
                                       "musicvideo"], help="every item of this kind (e.g. --type musicvideo)")
    p.add_argument("--category", help="with --type: only those in this category (e.g. --category 80s)")
    p.add_argument("--dry-run", action="store_true", help="with --type: say how many it would set")
    p.add_argument("mode", choices=["letterbox", "centercut", "squeeze", "default"],
                   help="letterbox = bars above and below; centercut = crop the sides; squeeze = fill (looks narrow); "
                        "default = the show's (episodes) or letterbox")

    p = sub.add_parser("autogen", help="find break points for everything marked 'autogen'")
    p.add_argument("--show", type=int, metavar="SHOWID", help="only this show's episodes")
    p.add_argument("--id", type=int, metavar="CONTENTID",
                   help="just this episode or movie (finds its breaks again even if it has segments)")
    p.add_argument("--cut-wide", action="store_true",
                   help="leave out full-frame (16:9) parts around a framed picture, e.g. an uploader's intro "
                        "(shows set with 'cutwide' always do)")
    p.add_argument("--redo", action="store_true",
                   help="with --show: find the breaks again for all its episodes, replacing their segments")
    p.add_argument("--black", metavar="LEVEL",
                   help="black sensitivity for this run, 1-5 (strictest, strict, normal, loose, loosest), "
                        "instead of each show's; higher finds greyer or shorter blacks")

    p = sub.add_parser("audio", help="choose the audio track for a show or one item (files with several)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--show", type=int, metavar="SHOWID")
    g.add_argument("--id", type=int, metavar="CONTENTID")
    p.add_argument("choice", help="a language (eng, English, ja...), #N for the Nth audio track, "
                                  "or default (the show's / channel's choice)")

    p = sub.add_parser("loudness", help="measure the loudness of library files ahead of the builds")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--show", type=int, metavar="SHOWID")
    g.add_argument("--id", type=int, metavar="CONTENTID")
    g.add_argument("--type", choices=("show", "movie", "commercial", "bumper", "testcard", "op", "ed", "infomercial"))
    p.add_argument("--redo", action="store_true", help="measure again even if already measured")

    p = sub.add_parser("gain", help="adjust one item's loudness by hand, on top of the normalizing")
    p.add_argument("id", type=int, metavar="CONTENTID")
    p.add_argument("db", help="dB, e.g. -3 or 2.5; 0 for none")

    p = sub.add_parser("adwindow", help="seasonal ad categories: when a category's commercials may air")
    p.add_argument("category", nargs="?", help="an ad category (no category: list them)")
    p.add_argument("weeks", nargs="?", help="ISO weeks, e.g. 48-53, 50-2 (across New Year) or 1,14-16; "
                                            "none: all year again")

    p = sub.add_parser("blacklevel", help="set how easily autogen counts a frame as black, for one show")
    p.add_argument("showid", type=int)
    p.add_argument("level", help="1-5 or strictest/strict/normal/loose/loosest, or default (normal); "
                                 "try loose for tapes whose black is grey or noisy")

    p = sub.add_parser("firstbreak", help="set how far into a show's episodes autogen starts looking for breaks")
    p.add_argument("showid", type=int)
    p.add_argument("minutes", help="e.g. 8 or 7.5 (cold open and titles before the first break), or default (5)")

    p = sub.add_parser("composite", help="soften a show's episodes for composite/RF TVs (its own setting, not the channel's)")
    p.add_argument("showid", type=int)
    p.add_argument("level", choices=["channel", "off", "light", "strong"],
                   help="channel = follow the channel's setting (default); off, light or strong for this show")

    p = sub.add_parser("cutwide", help="set whether a show's full-frame (16:9) parts are cut by autogen")
    p.add_argument("showid", type=int)
    p.add_argument("state", choices=["on", "off"])

    p = sub.add_parser("splitcoms", help="find the ads in a compilation and add them as commercials")
    p.add_argument("file")
    p.add_argument("--category", help="category for the commercials, e.g. 80s")
    p.add_argument("--cat", action="append", default=[], metavar="N=CATEGORIES",
                   help="a category for piece N instead, e.g. --cat 3=kids --cat '5=beer, cars' "
                        "(--cat 7= for none); repeatable")
    p.add_argument("--cat-file", help=argparse.SUPPRESS)       # the web interface: {"N": "categories"} as JSON
    p.add_argument("--dry-run", action="store_true", help="show what it found, add nothing")
    p.add_argument("--include-flagged", action="store_true", help="also add pieces of non-standard length")
    p.add_argument("--sheet", default="auto", help="contact sheet file (default: NAME.contact.jpg here)")
    p.add_argument("--no-sheet", action="store_true", help="don't make a contact sheet")
    p.add_argument("--no-dupes", action="store_true", help="don't check for duplicates")
    p.add_argument("--no-crop", action="store_true", help="don't detect borders")
    p.add_argument("--black-th", type=float, default=0.10,
                   help="how dark counts as black, 0-1 (default 0.10; try 0.15 for VHS)")
    p.add_argument("--silence-db", type=float, default=-45,
                   help="how quiet counts as silence (default -45; try -40 for hissy tape)")
    p.add_argument("--black-min", type=float, default=None, metavar="SECONDS",
                   help="shortest black that counts as a gap on its own (default 0.08; 0 = even one frame). "
                        "Shorter black still places a cut when it's inside a silence")
    p.add_argument("--pick", metavar="LIST",
                   help="add exactly these pieces from the table, e.g. 3,5,17-20 (flagged ones too)")
    p.add_argument("--save-pieces", metavar="FILE", help=argparse.SUPPRESS)   # for the web interface
    p.add_argument("--reuse", metavar="FILE", help=argparse.SUPPRESS)         # skip the scan: use --save-pieces output
    p.add_argument("--tape", action="store_true",
                   help="the file is a whole recorded tape (programmes with commercial breaks): "
                        "only take ads that sit in breaks")

    p = sub.add_parser("adcats", help="commercial categories and who plays them; set a show's or movie's ad categories")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--show", type=int, metavar="ID", help="set this show's ad categories")
    g.add_argument("--movie", type=int, metavar="ID", help="set this movie's ad categories")
    p.add_argument("cats", nargs="?", help="with --show/--movie: e.g. kids, \"kids, -cereal\" or -beer ('' = any commercial)")

    p = sub.add_parser("fingerprint", help="fingerprint commercials so duplicates can be found")
    p.add_argument("--force", action="store_true", help="redo ones that already have a fingerprint")

    p = sub.add_parser("autocrop", help="detect black borders and set crop values")
    p.add_argument("--id", type=int, action="append", help="only this content id (repeatable)")
    p.add_argument("--show", type=int, help="only this show's episodes")
    p.add_argument("--type", choices=["show", "movie", "commercial", "bumper", "testcard", "op", "ed", "signoff", "signon", "infomercial",
                                       "musicvideo"],
                   help="only this kind of content")
    p.add_argument("--force", action="store_true", help="also redo items that already have crop values")
    p.add_argument("--dry-run", action="store_true", help="show what it would set, change nothing")

    p = sub.add_parser("list", help="show what's in the library")
    p.add_argument("what", nargs="?", default="summary",
                   choices=["summary", "shows", "episodes", "movies", "commercials", "bumpers", "testcard", "op", "ed",
                            "signoff", "signon", "infomercials", "musicvideos"])
    p.add_argument("showid", nargs="?", type=int, help="for 'episodes': the show's id")
    p.add_argument("--category", help="for shows, commercials and music videos: only this category")

    argv = dashvalues(argv, {"--ads"})
    if argv[:1] == ["adcats"]:
        # the categories after --show/--movie ID may start with '-' (adcats --show 3 -beer)
        for k in range(1, len(argv) - 2):
            if argv[k] in ("--show", "--movie") and argv[k + 2].startswith("-") and not argv[k + 2].startswith("--"):
                argv = argv[:k + 2] + ["--"] + argv[k + 2:]
                break
    a = ap.parse_args(argv)
    crop = lambda: (a.oset, a.nr, a.cropw, a.croph, a.cropx, a.cropy)

    if a.cmd == "splitcoms":
        splitcoms(a.file, a.category, a.dry_run, a.include_flagged,
                  None if a.no_sheet else a.sheet, not a.no_dupes, not a.no_crop, a.black_th, a.silence_db,
                  a.tape, parsepick(a.pick) if a.pick is not None else None, a.save_pieces, a.reuse,
                  parsecats(a.cat, a.cat_file), a.black_min)
        return 0
    if a.cmd == "fingerprint":
        fingerprintall(a.force)
        return 0
    if a.cmd == "adcats":
        if a.show is not None or a.movie is not None:
            if a.cats is None:
                raise SystemExit("give the ad categories, e.g. kids (or '' for any commercial)")
            setadcats(a.show, a.movie, a.cats)
        else:
            listadcats()
        return 0
    if a.cmd == "autocrop":
        autocrop(a.id, a.show, a.type, a.force, a.dry_run)
        return 0
    if a.cmd == "list":
        if a.what == "summary":
            listsummary()
        elif a.what == "shows":
            listshows(a.category)
        elif a.what == "episodes":
            if a.showid is None:
                raise SystemExit("which show? addcontent.py list episodes SHOWID (ids: addcontent.py list shows)")
            listepisodes(a.showid)
        elif a.what == "movies":
            listmovies()
        elif a.what == "commercials":
            listfillers("commercial", a.category)
        elif a.what == "musicvideos":
            listfillers("musicvideo", a.category)
        else:
            listfillers({"bumpers": "bumper", "testcard": "testcard", "op": "op", "ed": "ed",
                         "signoff": "signoff", "signon": "signon",
                         "infomercials": "infomercial"}[a.what])
        return 0

    if a.cmd == "show":
        sid = addshow(a.title, a.timeslotlen, a.category)
        if a.ads:
            dbexec("UPDATE shows SET adcats = %s WHERE id = %s", (catlist(a.ads) or None, sid))
        if a.per_slot:
            import schedule
            dbexec("UPDATE shows SET perslot = %s WHERE id = %s", (schedule.perslotval(a.per_slot), sid))
        print("show id", sid)
    elif a.cmd == "episodes":
        if a.timeslotlen < 300:
            # 30, 60 ... are surely minutes: the slot is in seconds
            print(f"note: taking the slot {a.timeslotlen} as minutes ({a.timeslotlen * 60} seconds)")
            a.timeslotlen *= 60
        eps = bulkgeteps(a.showid, a.timeslotlen, a.folder, *crop())
        for ep in eps:
            print(f"S{ep[1]}E{ep[2]}  {ep[4]}  {ep[5]}")
        if a.dry_run:
            print(f"{len(eps)} episodes found (dry run, nothing added)")
            if a.check and eps:
                row = dbquery("SELECT audiolang FROM shows WHERE id = %s", (a.showid,))
                checkfiles([ep[5] for ep in eps], (row[0][0] if row else None) or None)
        else:
            bulkaddeps(eps)
            print(f"{len(eps)} episodes added; run 'addcontent.py autogen' to find their breaks")
    elif a.cmd == "episode":
        print("content id", addep(a.showid, a.season, a.episode, a.timeslotlen, a.title,
                                  a.file, a.segments, *crop()))
    elif a.cmd == "movie":
        print("content id", addmovie(a.title, a.year, a.description, a.timeslotlen, a.file, a.segments))
    elif a.cmd == "infomercial":
        addinfomercial(a.title, a.file, a.slot, a.segments, a.description)
    elif a.cmd == "infomercials":
        addinfomercials(a.paths, a.recursive, a.dry_run, a.check)
    elif a.cmd == "musicvideos":
        addmusicvideos(a.paths, a.recursive, a.dry_run, a.check, a.category)
    elif a.cmd == "musicvideo":
        cid = addmusicvideo(a.file, a.category, a.title, a.year)
        print(f"music video #{cid}: {dbquery('SELECT title FROM content WHERE id = %s', (cid,))[0][0]}")
    elif a.cmd in ("commercial", "bumper", "testcard", "op", "ed", "signoff", "signon"):
        category = getattr(a, "category", None)
        print("content id", addfiller(a.cmd, a.file, a.segments, category, *crop(), title=getattr(a, "title", None)))
    elif a.cmd == "themes":
        setthemes(a)
    elif a.cmd == "wide":
        if a.type or a.category:
            if a.show is not None:
                raise SystemExit("wide: --show works on its own (not with --type or --category)")
            setwidemany(a.mode, a.type, a.category, [a.id] if a.id is not None else None, a.dry_run)
        elif a.show is not None or a.id is not None:
            setwide(a.show, a.id, a.mode)
        else:
            raise SystemExit("wide: say which: --show ID, --id CONTENTID, or --type KIND [--category NAME]")
    elif a.cmd == "autogen":
        if a.id is not None and (a.show is not None or a.redo):
            raise SystemExit("--id works on its own (not with --show or --redo)")
        autogen(a.show, a.cut_wide, a.redo, a.id, blacklevel(a.black))
    elif a.cmd == "cutwide":
        setcutwide(a.showid, a.state == "on")
    elif a.cmd == "blacklevel":
        setblacklevel(a.showid, a.level)
    elif a.cmd == "firstbreak":
        setfirstbreak(a.showid, a.minutes)
    elif a.cmd == "composite":
        setcomposite(a.showid, a.level)
    elif a.cmd == "audio":
        setaudio(a.show, a.id, a.choice)
    elif a.cmd == "adwindow":
        if a.category and not a.weeks:
            raise SystemExit("give the weeks too, e.g. adwindow xmas 48-53 (or none to clear it)")
        adwindow(a.category, a.weeks)
    elif a.cmd == "loudness":
        measureloudness(a.show, a.id, a.type, a.redo)
    elif a.cmd == "gain":
        setgainadj(a.id, a.db)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
