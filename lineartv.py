#!/usr/bin/python3
"""Shared pieces for the linear TV scripts: database connection (SQLite or
MariaDB), paths and time helpers. Imported by playout.py, schedule.py and addcontent.py."""
import os
import re
import subprocess
from pathlib import Path

import sqlite3
import threading


# ---------------------------------------------------------------------------
# Database: an SQLite file, or MariaDB
# ---------------------------------------------------------------------------
# Set these in /etc/lineartv.env:
#   LINEARTV_SQLITE=/var/lib/lineartv/lineartv.db   -> use that SQLite file
# or, for MariaDB (when LINEARTV_SQLITE isn't set):
#   LINEARTV_DB_PASS=...   (and LINEARTV_DB_HOST / _USER / _NAME if not the defaults)
# migrate-sqlite.py copies a MariaDB database into a new SQLite file.
SQLITE_PATH = os.environ.get("LINEARTV_SQLITE", "").strip()
DB_HOST = os.environ.get("LINEARTV_DB_HOST", "localhost")
DB_USER = os.environ.get("LINEARTV_DB_USER", "lineartv")
DB_NAME = os.environ.get("LINEARTV_DB_NAME", "lineartv")

_db = None
_local = threading.local()          # SQLite: one connection per thread
_upgraded = threading.Lock()
_upgrade_done = False


def usingsqlite():
    return bool(SQLITE_PATH)


def dbdescribe():
    """For status pages and messages: which database this is."""
    return f"SQLite {SQLITE_PATH}" if usingsqlite() else f"MariaDB {DB_NAME} on {DB_HOST}"


def mysqlconnect():
    """A MariaDB connection (also used by migrate-sqlite.py)."""
    import mysql.connector as mysql          # only needed for MariaDB
    passwd = os.environ.get("LINEARTV_DB_PASS")
    if passwd is None:
        raise RuntimeError("LINEARTV_DB_PASS is not set (or set LINEARTV_SQLITE to use an SQLite file)")
    return mysql.connect(host=DB_HOST, user=DB_USER, passwd=passwd, database=DB_NAME, autocommit=True)


def sqliteconnect(path, create=False):
    """An SQLite connection set up for several programs at once (the web
    interface, the nightly build, playout...): WAL, and waiting up to 30 s
    for a lock instead of failing. Autocommit, like the MariaDB connection."""
    if not create and not os.path.exists(path):
        raise SystemExit(f"no database at {path} (LINEARTV_SQLITE): make it with migrate-sqlite.py, "
                         "or fix the path in /etc/lineartv.env")
    conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def dbinit():
    """The connection for this thread (MariaDB: one shared one, reconnecting if it dropped)."""
    global _db, _upgrade_done
    if usingsqlite():
        conn = getattr(_local, "conn", None)
        if conn is None:
            conn = _local.conn = sqliteconnect(SQLITE_PATH)
            with _upgraded:
                if not _upgrade_done:
                    sqliteupgrade(conn)
                    _upgrade_done = True
        return conn
    if _db is None or not _db.is_connected():
        _db = mysqlconnect()
    return _db


_LEFT = re.compile(r"\bLEFT\(\s*([\w.]+)\s*,\s*(\d+)\s*\)", re.I)


def sqlitequery(query):
    """The suite's queries are written for MariaDB; the few differences:
    %s placeholders -> ?, LEFT(x, n) -> substr(x, 1, n)."""
    return _LEFT.sub(r"substr(\1, 1, \2)", query).replace("%s", "?")


def _execute(cursor, query, params):
    if usingsqlite():
        try:
            return cursor.execute(sqlitequery(query), tuple(params))
        except sqlite3.OperationalError as ex:
            if "no such column" in str(ex):
                raise SystemExit(f"{ex}: the database is missing a column this version needs "
                                 "(lineartv.py's sqliteupgrade should have added it: please report)")
            raise
    import mysql.connector as mysql
    try:
        cursor.execute(query, params)
    except mysql.errors.ProgrammingError as ex:
        if getattr(ex, "errno", None) == 1054:          # unknown column
            raise SystemExit(f"{ex.msg}: the database is missing a newer column. "
                             "Run schema-changes.sql (it's safe to run again).")
        raise


def dbquery(query, params=()):
    cursor = dbinit().cursor()
    _execute(cursor, query, params)
    return cursor.fetchall()


def dbexec(query, params=()):
    db = dbinit()
    cursor = db.cursor()
    _execute(cursor, query, params)
    if not usingsqlite():
        db.commit()


# What schema-changes.sql does on MariaDB, for SQLite: run automatically on
# first connection, so an SQLite database never needs a schema script.
SQLITE_TABLES = {
    "channels": """CREATE TABLE channels (number INTEGER PRIMARY KEY, name TEXT COLLATE NOCASE NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, rf TEXT COLLATE NOCASE, notes TEXT COLLATE NOCASE,
        bumperset TEXT COLLATE NOCASE, logo TEXT, regendone TEXT, callsign TEXT COLLATE NOCASE,
        logosecs INTEGER, logopos TEXT, logosize TEXT, logomargin INTEGER)""",
    "seasons": """CREATE TABLE seasons (id INTEGER PRIMARY KEY, channel INTEGER, name TEXT COLLATE NOCASE NOT NULL,
        startweek INTEGER NOT NULL, endweek INTEGER)""",
    "plan": """CREATE TABLE plan (id INTEGER PRIMARY KEY, channel INTEGER NOT NULL, days TEXT COLLATE NOCASE NOT NULL,
        starttime INTEGER NOT NULL, endtime INTEGER NOT NULL, category TEXT COLLATE NOCASE NOT NULL,
        season TEXT COLLATE NOCASE, adcats TEXT COLLATE NOCASE)""",
}
SQLITE_COLUMNS = {
    "schedule": [("day", "TEXT COLLATE NOCASE"), ("contentid", "INTEGER"), ("length", "INTEGER")],
    "content": [("cropy", "INTEGER"), ("fingerprint", "TEXT"), ("tmdbid", "INTEGER")],
    "channels": [("callsign", "TEXT COLLATE NOCASE"), ("logosecs", "INTEGER"), ("logopos", "TEXT"),
                 ("logosize", "TEXT"), ("logomargin", "INTEGER")],
    "shows": [("tvmazeid", "INTEGER"), ("tmdbid", "INTEGER"), ("metasource", "TEXT"),
              ("adcats", "TEXT COLLATE NOCASE"), ("cutwide", "INTEGER"), ("blacklevel", "INTEGER"), ("opid", "INTEGER"),
              ("edid", "INTEGER"), ("opplace", "TEXT"), ("edplace", "TEXT")],
    "plan": [("adcats", "TEXT COLLATE NOCASE"), ("opid", "INTEGER"),      # opid: the block's OP
             ("news", "INTEGER")],                                        # news slot at its end, seconds
}
SQLITE_COLUMNS["content"] += [("adcats", "TEXT COLLATE NOCASE"), ("opid", "INTEGER"), ("edid", "INTEGER"),
                              ("wide", "TEXT")]
SQLITE_COLUMNS["shows"].append(("wide", "TEXT"))
SQLITE_COLUMNS["shows"].append(("firstbreak", "INTEGER"))      # autogen: no break before this (seconds)
SQLITE_COLUMNS["shows"].append(("perslot", "INTEGER"))         # episodes aired together in each slot (NULL = 1)
for _t in ("channels", "shows", "content"):          # audio language / track choice
    SQLITE_COLUMNS[_t].append(("audiolang", "TEXT"))
# loudness: measured per file (JSON, see playout.loudnessof), a manual
# adjustment in dB per item, and a target per channel ('-24', 'off')
SQLITE_COLUMNS["content"] += [("loudness", "TEXT"), ("gainadj", "REAL")]
SQLITE_COLUMNS["channels"].append(("loudtarget", "TEXT"))
SQLITE_COLUMNS["channels"].append(("composite", "TEXT"))      # composite filter: light / strong
SQLITE_COLUMNS["channels"].append(("scramble", "TEXT"))       # scrambled like a premium channel: sync
SQLITE_COLUMNS["channels"] += [("kind", "TEXT"),               # playlist: plays its list over and over
                               ("playorder", "TEXT"),          # ... shuffle, else in order
                               ("onceaday", "INTEGER"),        # 1: a show airs once a day if others can fill
                               ("newsdir", "TEXT"),            # folder a bot writes newscasts to
                               ("newsmaxage", "INTEGER")]      # hours a newscast stays usable (default 24)
SQLITE_TABLES["playlist"] = ("CREATE TABLE playlist (id INTEGER PRIMARY KEY, channel INTEGER NOT NULL, "
                             "pos INTEGER NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL)")
SQLITE_COLUMNS["shows"].append(("composite", "TEXT"))         # a show's own: off / light / strong (NULL: channel's)


# when an ad category may air: category -> ISO weeks ("48-53"); none = all year
SQLITE_TABLES["adwindows"] = ("CREATE TABLE adwindows (category TEXT COLLATE NOCASE NOT NULL PRIMARY KEY, "
                              "weeks TEXT NOT NULL)")


# music videos: a plan block's commercial time per half hour (seconds; NULL =
# the channel's usual), and which videos aired when (see playout.musichalfhour)
SQLITE_COLUMNS["plan"].append(("adtime", "INTEGER"))
SQLITE_TABLES["musicplays"] = ("CREATE TABLE musicplays (channel INTEGER NOT NULL, contentid INTEGER NOT NULL, "
                               "airdate TEXT NOT NULL, start INTEGER NOT NULL)")

# dark blocks (category dark / dark:SCREEN): the sign-off clip played at the
# start and the sign-on clip at the end (content ids of type signoff/signon;
# NULL = the first one in the library, 0 = none)
SQLITE_COLUMNS["plan"].append(("signoffid", "INTEGER"))
SQLITE_COLUMNS["plan"].append(("signonid", "INTEGER"))


def sqliteupgrade(conn):
    """Add any table or column this version of the suite needs. Returns what it added."""
    added = []
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table, ddl in SQLITE_TABLES.items():
        if table not in have:
            conn.execute(ddl)
            added.append(table)
            have.add(table)
    for table, cols in SQLITE_COLUMNS.items():
        if table not in have:
            continue
        existing = {r[1].lower() for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols:
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                added.append(f"{table}.{col}")
    return added


def getmaxid(cname, tname):
    # cname/tname are only ever fixed names from this script, never user input
    result = dbquery("SELECT MAX(" + cname + ") FROM " + tname)
    if result[0][0] is None:
        return 1
    return result[0][0] + 1

# ---------------------------------------------------------------------------
# Paths and constants
# ---------------------------------------------------------------------------
MEDIA_ROOT = "/tank/media/temp/cable"
FRAME = 1001 / 60000            # one frame of a day file (59.94 full frames a second)

# Day-file names, Monday first (matches datetime.weekday()). They must match
# the `day` you pass to mkstream: mkstream(1, "mon") -> ch001/mon.ts
DAYNAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def chanstr(channel):
    """1 -> '001', '12' -> '012'."""
    return str(channel).zfill(3)

# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
def tstofloat(value):
    """Convert 'HH:MM:SS.fff', 'MM:SS.fff', 'SS.fff' or a number to seconds."""
    if isinstance(value, (int, float)):
        return round(float(value), 3)
    parts = str(value).strip().split(":")
    if len(parts) > 3:
        raise ValueError("bad timestamp: %r" % value)
    total = 0.0
    for p in parts:
        total = total * 60 + float(p)
    return round(total, 3)


def getlen(seg):
    segtime = seg.replace(" ", "").split("-")
    return round(tstofloat(segtime[1]) - tstofloat(segtime[0]), 3)


def getlenstr(seg):
    return str(getlen(seg))


def getsum(segmentin):
    segsum = 0.0
    for seg in segmentin:
        segsum += getlen(seg)
    return round(segsum, 3)


# ---------------------------------------------------------------------------
# Pictures wider than 4:3 (e.g. a 16:9 clip)
# ---------------------------------------------------------------------------
WIDE_MODES = {"letterbox": "letterbox (black bars above and below)",
              "centercut": "centre cut (crop the sides to 4:3)",
              "squeeze": "squeeze (fill 4:3, picture looks narrow)"}
WIDE_DEFAULT = "letterbox"
_GEOM = {}


# ffmpeg's fast seek (-ss before -i) in MPEG transport and program streams
# (.ts, .m2ts, .mpg, .vob: recordings) can land several frames off, on a
# nearby keyframe; in other containers it's exact. For those files the cut
# seeks a little early and trims to the exact frame by the file's own timestamps.
EXACTSEEK_PAD = 5.0      # seconds before the cut to seek to
EXACTSEEK_VERSION = 2    # in the clip cache key of such files (cut again when this changes)
_SEEKINFO = {}


def seekstart(path):
    """For an MPEG transport or program stream: its start time (seconds, the
    timestamp its first frame has). None for any other file."""
    path = str(path)
    if path not in _SEEKINFO:
        val = None
        try:
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=format_name,start_time",
                                  "-of", "default=nw=1", path], capture_output=True, text=True, timeout=60).stdout
            info = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
            names = set(info.get("format_name", "").split(","))
            if names & {"mpegts", "mpeg", "vob", "mpegvideo"}:
                try:
                    val = float(info.get("start_time"))
                except (TypeError, ValueError):
                    val = 0.0
        except (OSError, subprocess.SubprocessError, ValueError):
            val = None
        _SEEKINFO[path] = val
    return _SEEKINFO[path]


def seekargs(path, start, length=None):
    """How to start reading `path` at `start` seconds exactly: (input
    options to put before -i, video filter to put first, audio filter to put
    first). For most files that's just -ss (exact already) and no filters;
    for MPEG transport/program streams, an earlier seek, the file's own
    timestamps kept (-copyts), and trims to the exact start (and `length`)."""
    start = max(float(start), 0.0)
    st = seekstart(path)
    if st is None:
        opts = ["-ss", f"{start:.3f}"] + (["-t", f"{length:.3f}"] if length is not None else [])
        return opts, "", ""
    pre = max(start - EXACTSEEK_PAD, 0.0)
    at = st + start
    # the end is a time too (not a duration, which trim counts from the first
    # frame it keeps, up to a frame after the cut: the next piece's first frame
    # would get in), and time 0 is the cut itself, as with an ordinary exact seek
    end = f":end={at + length:.6f}" if length is not None else ""
    opts = ["-copyts", "-ss", f"{pre:.3f}"] + (["-t", f"{length + start - pre + 1:.3f}"] if length is not None else [])
    return (opts, f"trim=start={at:.6f}{end},setpts=PTS-{at:.6f}/TB",
            f"atrim=start={at:.6f}{end},asetpts=PTS-{at:.6f}/TB")


def videogeometry(path):
    """(width, height, sample aspect ratio) of a file's video, or None. Remembered per file."""
    if path in _GEOM:
        return _GEOM[path]
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height,sample_aspect_ratio", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True).stdout.strip().splitlines()
    geom = None
    try:
        parts = out[0].split(",")
        w, h = int(parts[0]), int(parts[1])
        sar = 1.0
        if len(parts) > 2 and ":" in parts[2]:
            num, den = parts[2].split(":")
            if num.isdigit() and den.isdigit() and int(num) and int(den):
                sar = int(num) / int(den)
        geom = (w, h, sar)
    except (IndexError, ValueError):
        pass
    _GEOM[path] = geom
    return geom


def widemode(contentid):
    """How a library item's picture is fitted to 4:3 when it's wider: its own
    setting, else (an episode) its show's, else letterbox."""
    rows = dbquery("SELECT type, showid, wide FROM content WHERE id = %s", (contentid,))
    if not rows:
        return WIDE_DEFAULT
    ctype, showid, wide = rows[0]
    if wide in WIDE_MODES:
        return wide
    if ctype == "show" and showid is not None:
        s = dbquery("SELECT wide FROM shows WHERE id = %s", (showid,))
        if s and s[0][0] in WIDE_MODES:
            return s[0][0]
    return WIDE_DEFAULT


def widefilters(geom, crop, mode, outw, outh):
    """ffmpeg filters that turn the picture area into a 4:3 outw x outh frame.
    geom: (width, height, sar) of the file; crop: (w, h, x, y) or None for the
    whole frame. A picture no wider than 4:3 (within 3%) is just scaled to fit,
    as before; a wider one is letterboxed, centre cut or squeezed (mode)."""
    if crop and crop[0] and crop[1]:
        w, h, x, y = (int(v or 0) for v in crop)
        pre = [f"crop={w}:{h}:{x}:{y}"]
    else:
        w, h, x, y = geom[0], geom[1], 0, 0
        pre = []
    sar = geom[2] or 1.0
    aspect = w * sar / h if h else 4 / 3
    if mode == "squeeze" or aspect <= 4 / 3 * 1.03:
        return pre + [f"scale=w={outw}:h={outh}"]
    if mode == "centercut":
        nw = int(round(h * 4 / 3 / sar))
        nw -= nw % 2
        nx = x + (w - nw) // 2
        nx -= nx % 2
        return [f"crop={nw}:{h}:{nx}:{y}", f"scale=w={outw}:h={outh}"]
    ph = int(round(outh * (4 / 3) / aspect))          # letterbox: the picture's height in the 4:3 frame
    ph -= ph % 2
    return pre + [f"scale=w={outw}:h={ph}", f"pad={outw}:{outh}:0:{(outh - ph) // 2}:black"]


def gettablelen(table):
    tablelen = 0.0
    for seg in table:
        tablelen += getlen(seg[2])
    return round(tablelen, 3)

# ---------------------------------------------------------------------------
# Files and media
# ---------------------------------------------------------------------------
def gettime(sourcepath):
    """Duration in seconds as a float, or None if ffprobe can't read the file."""
    cmd = ['ffprobe', '-i', str(sourcepath), "-show_entries", "format=duration",
           "-v", "quiet", "-of", 'csv=p=0']
    result = subprocess.run(cmd, capture_output=True, text=True)
    try:
        return round(float(result.stdout.strip()), 3)
    except ValueError:
        return None


def probeerror(sourcepath):
    """Why ffprobe can't read a file: its first error line (or a short reason)."""
    cmd = ['ffprobe', '-v', 'error', '-i', str(sourcepath), '-show_entries', 'format=duration', '-of', 'csv=p=0']
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        return "ffprobe isn't installed or isn't on this service's PATH"
    except subprocess.TimeoutExpired:
        return "ffprobe took over a minute and was stopped"
    lines = [ln.strip() for ln in (result.stderr or "").splitlines() if ln.strip()]
    if lines:
        return lines[0][:200]
    if result.returncode:
        return f"ffprobe exited with code {result.returncode} and no message"
    return "ffprobe gave no duration"


def get_files_pathlib(directory_path, pattern="*"):
    """Recursively list the files under directory_path."""
    p = Path(directory_path)
    return [file_path for file_path in p.rglob(pattern) if file_path.is_file()]


# ---------------------------------------------------------------------------
# What airs on a date
# ---------------------------------------------------------------------------
# The schedule is a yearly cycle keyed by ISO week + weekday; each season's
# weeks are regenerated once a year (see schedule.py).
ROWCOLS = ("id, hour, minute, COALESCE(length, 0), type, contentid, showtitle, "
           "episodetitle, seasonid, episodeid, category")


def dateinfo(date):
    """(ISO week, day name) for a date. The schedule repeats every year, so
    the year itself isn't used."""
    return date.isocalendar()[1], DAYNAMES[date.weekday()]


def _row(r):
    return {"id": r[0], "start": int(r[1]) * 3600 + int(r[2]) * 60, "length": int(r[3] or 0),
            "type": r[4], "contentid": r[5], "showtitle": r[6], "episodetitle": r[7],
            "seasonid": r[8], "episodeid": r[9], "category": r[10]}


def dayschedule(channel, date):
    """The schedule rows for the date's week and weekday, in time order. A
    playlist channel's are its clips for that date (see playlist.py)."""
    chan = getchannel(channel)
    if chan and (chan.get("kind") or "") == "playlist":
        import playlist
        return playlist.guiderows(channel, date, chan)
    week, day = dateinfo(date)
    rows = dbquery(f"SELECT {ROWCOLS} FROM schedule WHERE channel = %s AND week = %s "
                   "AND LOWER(LEFT(day, 3)) = %s ORDER BY hour, minute",
                   (int(channel), week, day))
    return [_row(r) for r in rows]


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------
CHANNELCOLS = ("number, name, enabled, rf, notes, bumperset, logo, callsign, "
               "logosecs, logopos, logosize, logomargin, audiolang, loudtarget, composite, scramble, "
               "kind, playorder, onceaday, newsdir, newsmaxage")


def _chan(r):
    return {"number": int(r[0]), "name": r[1], "enabled": bool(r[2]), "rf": r[3],
            "notes": r[4], "bumperset": r[5], "logo": r[6], "callsign": r[7],
            "logosecs": r[8], "logopos": r[9], "logosize": r[10], "logomargin": r[11],
            "audiolang": r[12] if len(r) > 12 else None, "loudtarget": r[13] if len(r) > 13 else None,
            "composite": r[14] if len(r) > 14 else None, "scramble": r[15] if len(r) > 15 else None,
            "kind": r[16] if len(r) > 16 else None, "playorder": r[17] if len(r) > 17 else None,
            "onceaday": r[18] if len(r) > 18 else None, "newsdir": r[19] if len(r) > 19 else None,
            "newsmaxage": r[20] if len(r) > 20 else None}


# Audio language: a channel's preferred language, and a show's or item's own
# choice: a language ("eng", "en", "English") or "#N" for its Nth audio track.
# Languages are kept as ISO 639-2 codes, the tags video files carry.
LANGUAGES = {
    "eng": ("en", "english"), "spa": ("es", "spanish", "espanol", "español", "castellano"),
    "fre": ("fr", "fra", "french", "francais", "français"), "ger": ("de", "deu", "german", "deutsch"),
    "ita": ("it", "italian", "italiano"), "por": ("pt", "portuguese", "portugues", "português"),
    "jpn": ("ja", "japanese"), "chi": ("zh", "zho", "chinese", "mandarin"), "kor": ("ko", "korean"),
    "rus": ("ru", "russian"), "dut": ("nl", "nld", "dutch"), "swe": ("sv", "swedish"),
    "nor": ("no", "nob", "nno", "norwegian"), "dan": ("da", "danish"), "fin": ("fi", "finnish"),
    "pol": ("pl", "polish"), "cze": ("cs", "ces", "czech"), "hun": ("hu", "hungarian"),
    "gre": ("el", "ell", "greek"), "tur": ("tr", "turkish"), "ara": ("ar", "arabic"),
    "heb": ("he", "hebrew"), "hin": ("hi", "hindi"), "tha": ("th", "thai"), "vie": ("vi", "vietnamese"),
    "ind": ("id", "indonesian"), "ukr": ("uk", "ukrainian"), "rum": ("ro", "ron", "romanian"),
    "cat": ("ca", "catalan"), "lat": ("la", "latin"),
}
_LANGALIAS = {a: code for code, names in LANGUAGES.items() for a in (code,) + names}


def langcode(text):
    """'English' / 'en' / 'ENG' -> 'eng'; a code it doesn't know is kept
    (lower case) if it looks like one; None for no language."""
    t = (text or "").strip().lower()
    if not t or t in ("und", "unknown", "zxx", "mis", "mul"):
        return None
    return _LANGALIAS.get(t, t if re.fullmatch(r"[a-z]{2,3}", t) else None)


def audiopref(value):
    """A stored audio choice from what someone typed: None (no choice), 'eng'
    (a language) or '#2' (the 2nd audio track). ValueError if it's neither."""
    v = (value or "").strip()
    if not v or v.lower() in ("default", "none", "-"):
        return None
    m = re.fullmatch(r"(?:#|track\s*)(\d{1,2})", v, re.I)
    if m:
        if int(m.group(1)) < 1:
            raise ValueError("audio tracks are numbered from 1 (#1 is the first)")
        return f"#{int(m.group(1))}"
    code = langcode(v)
    if not code:
        raise ValueError(f"audio: {v!r} isn't a language (e.g. eng, English, ja) or a track like #2")
    return code


def parseweeks(text):
    """ISO weeks from '48-53', '50-2' (across New Year), '1,14-16': a set of
    1-53. ValueError for anything else."""
    weeks = set()
    for part in re.split(r"[,\s]+", (text or "").strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,2})(?:-(\d{1,2}))?", part)
        if not m:
            raise ValueError(f"weeks: {part!r} isn't a week (1-53) or a range like 48-53")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if not (1 <= a <= 53 and 1 <= b <= 53):
            raise ValueError(f"weeks: {part!r}: weeks are 1 to 53")
        weeks |= set(range(a, b + 1)) if a <= b else set(range(a, 54)) | set(range(1, b + 1))
    if not weeks:
        raise ValueError("weeks: give at least one week, e.g. 48-53")
    return weeks


def tidyweeks(text):
    """'48-53, 1' as written, tidied: '48-53,1'."""
    return ",".join(p for p in re.split(r"[,\s]+", (text or "").strip()) if p)


def adwindows():
    """{category: set of ISO weeks} for the categories that only air part of the year."""
    out = {}
    for cat, weeks in dbquery("SELECT category, weeks FROM adwindows"):
        try:
            out[(cat or "").strip().lower()] = parseweeks(weeks)
        except ValueError:
            continue
    return out


def setadwindow(category, weeks):
    """Set (or with weeks None/'' clear) when an ad category may air."""
    cat = (category or "").strip().lower().lstrip("-!")
    if not cat:
        raise ValueError("give a category")
    keep = bool(weeks) and str(weeks).strip().lower() not in ("none", "all", "-")
    if keep:
        parseweeks(weeks)                  # check first: bad weeks leave the old ones alone
    dbexec("DELETE FROM adwindows WHERE category = %s", (cat,))
    if keep:
        dbexec("INSERT INTO adwindows (category, weeks) VALUES (%s, %s)", (cat, tidyweeks(weeks)))
    return cat


def inwindow(categories, week, windows):
    """May an ad with these categories air in this ISO week? (Every category
    of it that has a window must include the week.)"""
    for cat in catset(categories):
        w = windows.get(cat)
        if w is not None and week not in w:
            return False
    return True


# Composite filter: the picture softened very slightly before it's encoded,
# for channels watched over composite/RF on a CRT. Horizontally it calms dot
# crawl and rainbowing on sharp edges (hard cartoon outlines); vertically it
# stops thin horizontal lines twittering on an interlaced screen.
COMPOSITE_LEVELS = {"off": "off (as sharp as the source)",
                    "light": "light (a little softer: less dot crawl and flicker)",
                    "strong": "strong (broadcast-style: least dot crawl and flicker, softest)"}


def compositelevel(value):
    """A channel's composite filter from what's stored or typed: 'light',
    'strong', or None (off, the default). ValueError for anything else."""
    v = (str(value).strip().lower() if value is not None else "")
    if v in ("", "off", "none", "no", "default"):
        return None
    if v in COMPOSITE_LEVELS:
        return v
    raise ValueError(f"composite filter: {value!r} isn't off, light or strong")


SCRAMBLE_STYLES = {"off": "no", "sync": "yes: sync suppression (torn picture, sync buzz)"}


def scramblestyle(value):
    """A channel's scrambling: 'sync', or None (clear, the default)."""
    v = (str(value).strip().lower() if value is not None else "")
    if v in ("", "off", "no", "none", "0", "clear"):
        return None
    if v in ("sync", "on", "yes", "1"):
        return "sync"
    raise ValueError(f"scramble: {value!r} isn't on or off")


def showcomposite(value):
    """A show's composite filter: 'off', 'light' or 'strong' of its own, or
    None to follow the channel. ValueError for anything else."""
    v = (str(value).strip().lower() if value is not None else "")
    if v in ("", "default", "channel", "channel's"):
        return None
    if v in ("none", "no"):
        v = "off"
    if v in COMPOSITE_LEVELS:
        return v
    raise ValueError(f"composite filter: {value!r} isn't channel, off, light or strong")


# News inserts: a block can end with a news slot (plan.news, seconds); at air
# time the channel's newest newscast (from its newsdir) plays there, else the
# commercials built into the slot do (see playout's newsslots/latestnews).
NEWS_SECS = 90
NEWS_MAX_HOURS = 24


def newsmaxage(chan):
    try:
        return int((chan or {}).get("newsmaxage") or NEWS_MAX_HOURS)
    except (TypeError, ValueError):
        return NEWS_MAX_HOURS


LOUD_TARGET = -24.0          # LUFS: ATSC A/85, US broadcast loudness


def loudtarget(value):
    """A channel's loudness target from what's stored or typed: a number of
    LUFS (-24, '-23.5'), None for the default (LOUD_TARGET), or 'off' (no
    normalizing). ValueError for anything else."""
    v = (str(value).strip().lower() if value is not None else "")
    if v in ("", "default"):
        return None
    if v in ("off", "none", "no"):
        return "off"
    try:
        n = float(v.replace("lufs", "").strip())
    except ValueError:
        raise ValueError(f"loudness target: {value!r} isn't a number of LUFS (e.g. -24) or 'off'")
    if not -40 <= n <= -10:
        raise ValueError("loudness target is between -40 and -10 LUFS (broadcast is -24)")
    return f"{n:g}"


def describeaudio(pref):
    if not pref:
        return "no preference"
    return f"audio track {pref[1:]}" if pref.startswith("#") else pref


def callsign(chan):
    """The short name guides show (EPG Jr allows 5 characters): the channel's
    callsign if set, else made from its name ("Movie Max" -> "MOVIE")."""
    if chan.get("callsign"):
        return chan["callsign"]
    letters = "".join(ch for ch in (chan.get("name") or "") if ch.isalnum()).upper()
    return letters[:5] or f"CH{chan['number']}"


def getchannel(number):
    """The channel's definition, or None if there's no such channel."""
    rows = dbquery(f"SELECT {CHANNELCOLS} FROM channels WHERE number = %s", (int(number),))
    return _chan(rows[0]) if rows else None


def allchannels():
    return [_chan(r) for r in dbquery(f"SELECT {CHANNELCOLS} FROM channels ORDER BY number")]


def enabledchannels():
    return [c["number"] for c in allchannels() if c["enabled"]]


def requirechannel(number):
    c = getchannel(number)
    if c is None:
        raise SystemExit(f"there's no channel {number}; add it with: channels.py add {number} NAME")
    return c


# ---------------------------------------------------------------------------
# Channel logo (the "bug" shown briefly during shows)
# ---------------------------------------------------------------------------
LOGO_DIR = MEDIA_ROOT + "/logos"          # where a logo given without a folder is looked for
LOGO_SECS = 15
LOGO_POS = "br"
LOGO_SIZE = "small"
LOGO_MARGIN = 8                           # % of the picture: inside what old TVs' overscan hides
LOGO_SIZES = {"small": 10, "medium": 15, "large": 20}     # % of the picture height
LOGO_CORNERS = {"br": "lower right", "bl": "lower left", "tr": "upper right", "tl": "upper left"}
_CORNER_WORDS = {"bottomright": "br", "lowerright": "br", "rightbottom": "br", "bottomleft": "bl",
                 "lowerleft": "bl", "leftbottom": "bl", "topright": "tr", "upperright": "tr",
                 "righttop": "tr", "topleft": "tl", "upperleft": "tl", "lefttop": "tl"}


def parselogopos(text):
    """'br', 'lower right', 'bottom-right' ... -> 'br'."""
    t = "".join(ch for ch in (text or "").lower() if ch.isalpha())
    if t in LOGO_CORNERS:
        return t
    if t in _CORNER_WORDS:
        return _CORNER_WORDS[t]
    raise ValueError(f"logo position {text!r}: use br, bl, tr or tl (lower right, lower left, ...)")


def parselogosize(text):
    """'small' / 'medium' / 'large', or a % of the picture height (3-40) -> stored text."""
    t = (text or "").strip().lower().rstrip("%")
    if t in LOGO_SIZES:
        return t
    try:
        n = float(t)
    except ValueError:
        raise ValueError(f"logo size {text!r}: use small, medium, large or a % of the picture height (3-40)")
    if not 3 <= n <= 40:
        raise ValueError("logo size: a % of the picture height between 3 and 40")
    return f"{n:g}"


def logopath(chan):
    """The channel's logo file (absolute), or None if it has none."""
    p = (chan.get("logo") or "").strip()
    if not p:
        return None
    return p if os.path.isabs(p) else os.path.join(LOGO_DIR, p)


def logosettings(chan):
    """The channel's logo settings with defaults filled in."""
    size = chan.get("logosize") or LOGO_SIZE
    return {"path": logopath(chan),
            "secs": float(chan.get("logosecs") or LOGO_SECS),
            "pos": chan.get("logopos") or LOGO_POS,
            "size": size,
            "pct": float(LOGO_SIZES.get(size, size)),
            "margin": float(chan["logomargin"] if chan.get("logomargin") is not None else LOGO_MARGIN)}


def imagesize(path):
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
           "-of", "csv=p=0", str(path)]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout.strip().splitlines()
    try:
        w, h = (int(v) for v in out[0].split(",")[:2])
        return w, h
    except (IndexError, ValueError):
        return None


def _even(v):
    return max(2, int(round(v / 2)) * 2)


def logogeometry(chan, width=720, height=480, pixelaspect=8 / 9):
    """Where and how big the logo goes on a width x height picture: a dict
    (path, w, h, x, y, secs), or None if the channel has no usable logo.

    The day files are 720x480 shown at 4:3, so each pixel is 8/9 as wide as
    it is tall; the logo is stretched by 9/8 to look right on the TV."""
    st = logosettings(chan)
    if not st["path"]:
        return None
    if not os.path.isfile(st["path"]):
        print(f"logo: channel {chan['number']}: {st['path']} not found, no logo")
        return None
    size = imagesize(st["path"])
    if not size:
        print(f"logo: channel {chan['number']}: can't read {st['path']}, no logo")
        return None
    iw, ih = size
    h = height * st["pct"] / 100
    w = h * iw / ih / pixelaspect
    if w > width * 0.4:                  # a very wide logo: limit its width instead
        w = width * 0.4
        h = w * pixelaspect * ih / iw
    w, h = _even(w), _even(h)
    mx, my = width * st["margin"] / 100, height * st["margin"] / 100
    x = mx if st["pos"][1] == "l" else width - mx - w
    y = my if st["pos"][0] == "t" else height - my - h
    return {"path": st["path"], "w": w, "h": h, "x": _even(x) if x > 1 else 0, "y": _even(y) if y > 1 else 0,
            "secs": st["secs"]}


# ---------------------------------------------------------------------------
# Categories: a show, movie or commercial can have several, comma-separated
# ("kids, cartoon"). A plan block has one.
# ---------------------------------------------------------------------------
def catset(text):
    """{'kids', 'cartoon'} from 'Kids, cartoon' (lower case, trimmed)."""
    return {c.strip().lower() for c in re.split(r"[,;]", text or "") if c.strip()}


def catlist(text):
    """'Kids;  Toys,kids, !Beer, - wine' -> 'kids, toys, -beer, -wine' (lower case, no
    repeats, in order; a leading ! or - means "not"), '' for none."""
    out = []
    for c in re.split(r"[,;]", text or ""):
        c = c.strip().lower()
        if c[:1] in ("-", "!"):
            c = c[1:].strip()
            c = "-" + c if c else ""
        if c and c not in out:
            out.append(c)
    return ", ".join(out)


def dashvalues(argv, options):
    """Let an option's value start with '-' (e.g. --ads -beer, an excluded ad
    category), which argparse would otherwise take for another option:
    ['--ads', '-beer'] -> ['--ads=-beer']."""
    argv = list(argv)
    i = 0
    while i < len(argv) - 1:
        if argv[i] in options and argv[i + 1].startswith("-") and not argv[i + 1].startswith("--"):
            argv[i:i + 2] = [f"{argv[i]}={argv[i + 1]}"]
        i += 1
    return argv


def adtags(text):
    """Ad categories -> (wanted, excluded): 'kids, -cereal' -> ({'kids'}, {'cereal'})."""
    want, never = set(), set()
    for c in catlist(text).split(", "):
        if c.startswith("-"):
            never.add(c[1:])
        elif c:
            want.add(c)
    return want, never


def hascat(text, category):
    """True if the category list `text` includes `category`."""
    return (category or "").strip().lower() in catset(text)


