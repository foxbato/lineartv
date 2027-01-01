#!/usr/bin/python3
"""Linear TV web interface: what's on, day lineups and hand edits, channels, plan,
seasons and the content library.

    web.py [--port 7070] [--bind 0.0.0.0] [--datadir DIR] [--browse-root DIR ...]

Open http://SERVER:7070/ and log in with the password in LINEARTV_WEB_PASS
(put it in /etc/lineartv.env next to the database setting). It uses the same
functions as the command-line tools, so the same checks apply (overlapping
plan blocks, seasons sharing a week, ...). Long jobs (schedule generation,
autocrop, splitting commercial compilations) run as the command-line tools in
the background, with their output on the Jobs page.

Plain HTTP: meant for your own network. Only the Python standard library is
used, plus ffmpeg for preview frames.
"""
import argparse
import contextlib
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import lineartv as L
import schedule as S
import channels as C
import addcontent as A
import playlist as PL

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 7070            # channel streams use 8001-8999
COOKIE = "lineartv_web"
SESSION_DAYS = 30
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mpg", ".mpeg", ".vob", ".mov", ".wmv", ".m4v",
             ".webm", ".flv", ".divx", ".ogm"}
SEASONHUES = [205, 130, 45, 15, 280, 330, 170, 90]
KINDS = {"commercial": "Commercials", "bumper": "Bumpers", "testcard": "Test card",
         "op": "Openings (OP)", "ed": "Endings (ED)", "infomercial": "Infomercials", "musicvideo": "Music videos",
         "signoff": "Sign-offs", "signon": "Sign-ons"}
OP_PLACES = {"before": "before part 1", "break": "before part 1, then a break", "cold": "after part 1 (cold open)"}
ED_PLACES = {"after": "right after the last part", "final": "after the final break"}


def wideselect(current, inherit=None):
    """A select for how a picture wider than 4:3 is fitted. inherit: label for
    'as the show' (stored as NULL); without it NULL means the default."""
    opts = [("", inherit or f"default: {L.WIDE_DEFAULT}", current not in L.WIDE_MODES)]
    opts += [(k, v, current == k) for k, v in L.WIDE_MODES.items()]
    return ('<select name="wide">' + "".join(f'<option value="{k}"{" selected" if s else ""}>{e(v)}</option>'
                                            for k, v, s in opts) + "</select>")


def formwide(r):
    v = r.f("wide")
    return v if v in L.WIDE_MODES else None


def themeclips(kind):
    """[(id, label)] of the OP or ED clips in the library."""
    return [(cid, f"#{cid} {title or os.path.basename(path or '')}")
            for cid, title, path in db("SELECT id, title, sourcepath FROM content WHERE type = %s ORDER BY title, id",
                                       (kind,))]


def themeselect(name, kind, current, inherit=None):
    """A select for an OP/ED clip. inherit: label for 'use the show's' (episodes),
    stored as NULL; 'none' is 0 (or NULL where there's nothing to inherit)."""
    opts = []
    if inherit is not None:
        opts.append(("", inherit, current is None))
        opts.append(("0", "none", current == 0))
    else:
        opts.append(("", "none", not current))
    opts += [(str(cid), label, current == cid) for cid, label in themeclips(kind)]
    return (f'<select name="{name}">' + "".join(f'<option value="{v}"{" selected" if sel else ""}>{e(lab)}</option>'
                                                  for v, lab, sel in opts) + "</select>")


def formclip(r, name, kind, inherit):
    """A themeselect's value for the database: None (show's / none), 0 (none) or a clip id."""
    v = r.f(name).strip()
    if v == "":
        return None
    if v == "0":
        return 0 if inherit else None
    if not v.isdigit() or not db("SELECT id FROM content WHERE id = %s AND type = %s", (int(v), kind)):
        raise SystemExit(f"no such {kind.upper()} clip")
    return int(v)


def themewarn(showid=None, contentid=None):
    """Note about episodes too long for their slot with the OP/ED, or ''."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        A.themecheck(showid=showid, contentid=contentid)
    return out.getvalue().strip()

LOCK = threading.RLock()       # one database connection and one stdout: one action at a time
CFG = {}                       # filled in by main()
FLASH = {}
JOBS = {}
THUMBSEM = threading.Semaphore(3)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def e(v):
    return html.escape("" if v is None else str(v), quote=True)


def q(v):
    return urllib.parse.quote(str(v), safe="")


def hm(secs):
    secs = int(secs)
    return f"{secs // 3600:02d}:{(secs % 3600) // 60:02d}"


def mins(secs):
    return f"{int(secs) // 60}m" if secs else "-"


def hue(text):
    return int(hashlib.md5((text or "").encode()).hexdigest()[:4], 16) % 360


def chip(cat):
    """One chip per category: 'kids, cartoon' shows two."""
    if not cat:
        return ""
    parts = [c.strip() for c in re.split(r"[,;]", str(cat)) if c.strip()]
    return " ".join(f'<span class="chip" style="--h:{hue(c.lower())}">{e(c)}</span>' for c in parts)


def call(fn, *args, **kw):
    """Call a command-line function: (ok, what it printed, its result).
    Its SystemExit / ValueError messages are the errors."""
    out = io.StringIO()
    with LOCK, contextlib.redirect_stdout(out):
        try:
            res = fn(*args, **kw)
        except (SystemExit, ValueError) as ex:
            return False, (out.getvalue() + "\n" + str(ex)).strip(), None
    return True, out.getvalue().strip(), res


def db(query, params=()):
    with LOCK:
        return L.dbquery(query, params)


def dbx(query, params=()):
    with LOCK:
        L.dbexec(query, params)


def _cats(query):
    out = set()
    for (text,) in db(query):
        out |= L.catset(text)
    return sorted(out)


def categories():
    """Every category any show is in (a show can have several)."""
    return _cats("SELECT DISTINCT category FROM shows WHERE category IS NOT NULL AND category <> ''")


def moviecats():
    """Every category any movie is in."""
    return _cats("SELECT DISTINCT category FROM content WHERE type = 'movie' "
                 "AND category IS NOT NULL AND category <> ''")


def seasonpanel():
    """Seasonal ad categories: when each category's commercials may air."""
    try:
        wins = {c.lower(): wk for c, wk in db("SELECT category, weeks FROM adwindows")}
    except (Exception, SystemExit):
        return ('<h2>Seasonal categories</h2><div class="panel"><p class="warn">Not available: the database has no '
                'adwindows table yet (MariaDB: run the new lines of schema-changes.sql).</p></div>')
    counts = {}
    for (c,) in db("SELECT category FROM content WHERE type = 'commercial'"):
        for cat in L.catset(c):
            counts[cat] = counts.get(cat, 0) + 1
    week = datetime.now().isocalendar()[1]
    rows = ""
    for i, cat in enumerate(sorted(set(counts) | set(wins))):
        wk = wins.get(cat, "")
        state = ""
        if wk:
            try:
                on = week in L.parseweeks(wk)
                state = '<span class="tag good">airing this week</span>' if on else '<span class="tag">off this week</span>'
            except ValueError:
                state = '<span class="tag bad">weeks not understood</span>'
        rows += (f'<tr><td>{e(cat)}<input type="hidden" name="cat{i}" value="{e(cat)}"></td>'
                 f'<td class="num dim">{counts.get(cat, 0)}</td>'
                 f'<td><input name="weeks{i}" class="s" value="{e(wk)}" placeholder="all year"></td><td>{state}</td></tr>')
    return f"""<h2>Seasonal categories</h2><div class="panel"><form method="post" action="/fillers/commercial/seasons">
<p class="dim small">Commercials in a category with weeks set only air in those weeks of the year, e.g. <b>48-53</b> for
Christmas ads, <b>50-2</b> across New Year, <b>1,14-16</b> for several. A commercial in several categories airs only
when all of its seasonal ones are in season. It&#39;s week {week} now. Takes effect from the next day file built.</p>
<table><tr><th>category</th><th class="num">commercials</th><th>weeks</th><th></th></tr>{rows}
<tr><td><input name="newcat" class="s" placeholder="another category"></td><td></td>
<td><input name="newweeks" class="s" placeholder="e.g. 48-53"></td><td></td></tr></table>
<button class="go">Save</button></form></div>"""


def musiccats():
    """Every category any music video is in."""
    return _cats("SELECT DISTINCT category FROM content WHERE type = 'musicvideo' "
                 "AND category IS NOT NULL AND category <> ''")


def fillercats():
    """Every category any commercial is in."""
    return _cats("SELECT DISTINCT category FROM content WHERE type = 'commercial' "
                 "AND category IS NOT NULL AND category <> ''")


def normcats(text):
    """'Kids,cartoon ;toys' -> 'kids, cartoon, toys' (stored form), or None."""
    seen = []
    for c in re.split(r"[,;]", text or ""):
        c = c.strip().lower()
        if c and c not in seen:
            seen.append(c)
    return ", ".join(seen) or None


def datalist(name, values):
    return f'<datalist id="{name}">' + "".join(f'<option value="{e(v)}">' for v in values) + "</datalist>"


def flash(kind, text):
    if len(FLASH) > 300:
        for k in list(FLASH)[:100]:
            FLASH.pop(k, None)
    key = secrets.token_urlsafe(6)
    FLASH[key] = (kind, text)
    return key


class Redirect(Exception):
    def __init__(self, url, kind=None, text=None):
        if text:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}m={flash(kind, text)}"
        self.url = url


class NotFound(Exception):
    pass


def back(url, ok, text, okdefault="Saved."):
    """Redirect with the outcome of run()/call()."""
    raise Redirect(url, "ok" if ok else "err", text or (okdefault if ok else "Failed."))


_REQUIRED = object()


def intarg(v, name, lo=None, hi=None, blank=_REQUIRED):
    v = (v or "").strip()
    if v == "" and blank is not _REQUIRED:
        return blank
    try:
        n = int(v)
    except ValueError:
        raise SystemExit(f"{name}: {v!r} isn't a whole number")
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        raise SystemExit(f"{name} must be between {lo} and {hi}")
    return n


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
def _key():
    return hashlib.sha256(("lineartv-web\0" + CFG["password"] + "\0" + CFG["secret"]).encode()).digest()


def maketoken():
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    return exp + "." + hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()


def goodtoken(tok):
    try:
        exp, sig = tok.split(".", 1)
        good = hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except (ValueError, AttributeError):
        return False


def _secret(datadir):
    path = os.path.join(datadir, "secret")
    try:
        with open(path) as f:
            s = f.read().strip()
            if s:
                return s
    except OSError:
        pass
    s = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(s)
    except OSError:
        pass                                  # sessions then last until a restart
    return s


# ---------------------------------------------------------------------------
# Page layout
# ---------------------------------------------------------------------------
CSS = """
:root{--bg:#14161a;--panel:#1d2026;--line:#2e333b;--text:#e6e3da;--dim:#9a978e;--acc:#e9b44c;--ok:#7bbf6a;--err:#e0675c;
 font-family:system-ui,-apple-system,"Segoe UI",sans-serif;font-size:15px;color-scheme:dark}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text)}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
header{display:flex;align-items:center;gap:22px;padding:10px 22px;background:#0d0e11;border-bottom:3px solid var(--acc)}
header .logo{font-weight:800;letter-spacing:.12em;color:var(--acc);font-size:17px}
header nav{display:flex;gap:16px;flex:1}header nav a{color:var(--text)}header nav a.on{color:var(--acc)}
main{padding:18px 22px 60px;max-width:1280px}
h1{font-size:22px;margin:4px 0 14px}h2{font-size:17px;margin:26px 0 10px;color:var(--acc)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin:12px 0}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--dim);font-weight:600;font-size:13px}tr:hover td{background:#22262d}
tr.playing td{background:#2b2a20}tr.playing td:first-child{box-shadow:inset 3px 0 0 var(--acc)}
.bad{color:var(--err)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}
input,select,textarea{background:#0f1114;color:var(--text);border:1px solid var(--line);border-radius:5px;padding:5px 7px;font:inherit}
input:focus,select:focus,textarea:focus{outline:1px solid var(--acc)}
input.s{width:5.5em}input.xs{width:4em}input.m{width:11em}input.l{width:26em}input.xl{width:100%}
button,.btn{background:#2c3038;color:var(--text);border:1px solid #3d434d;border-radius:5px;padding:5px 12px;font:inherit;cursor:pointer;display:inline-block}
button:hover,.btn:hover{border-color:var(--acc);text-decoration:none}
button.go{background:var(--acc);color:#1b1b1b;border-color:var(--acc);font-weight:600}
button.danger{border-color:#6b3430;color:#f0a49c}button.danger:hover{background:#4a2421}
form.inline{display:inline}.row{display:flex;flex-wrap:wrap;gap:10px;align-items:end}
.row label{display:flex;flex-direction:column;font-size:12px;color:var(--dim);gap:3px}
.row label.cb{flex-direction:row;align-items:center;gap:5px;font-size:14px;color:var(--text)}
.msg{padding:10px 14px;border-radius:6px;margin:0 0 14px;white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:13px}
.msg.ok{background:#1d2e1b;border:1px solid #3c5f35}.msg.err{background:#3a1e1c;border:1px solid #7a3a34}
.warn{color:#f3c26b}.dim{color:var(--dim)}.small{font-size:12px}
.chip{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:hsl(var(--h) 40% 26%);color:hsl(var(--h) 70% 85%)}
.tag{display:inline-block;padding:0 6px;border-radius:4px;font-size:11px;background:#33373f;color:var(--dim);margin-left:4px}
.tag.bad{background:#5a2420;color:#f6b0a8}.tag.good{background:#24401f;color:#b2e0a3}
pre.log{background:#0c0d10;border:1px solid var(--line);border-radius:6px;padding:10px;max-height:60vh;overflow:auto;font-size:12.5px;white-space:pre-wrap}
.week{display:grid;grid-template-columns:44px repeat(7,1fr);gap:3px;margin-top:8px}
.week .hd{text-align:center;color:var(--dim);font-size:12px;padding-bottom:3px}
.week .col{position:relative;height:720px;background:repeating-linear-gradient(#0f1114 0 29px,#22262d 29px 30px);border-radius:4px}
.week .hours{position:relative;height:720px}.week .hours div{position:absolute;right:4px;font-size:10px;color:var(--dim);transform:translateY(-50%)}
.blk{position:absolute;left:2px;right:2px;border-radius:3px;padding:1px 4px;font-size:11px;overflow:hidden;line-height:1.2;
 background:hsl(var(--h) 40% 30%);border-left:3px solid hsl(var(--h) 65% 60%);color:hsl(var(--h) 60% 90%)}
.blk.seasonal{background:repeating-linear-gradient(135deg,hsl(var(--h) 40% 28%) 0 6px,hsl(var(--h) 40% 22%) 6px 12px)}
.blk.clash{outline:2px solid var(--err)}
.strip{display:grid;grid-template-columns:repeat(53,1fr);gap:1px;margin:10px 0 4px}
.strip div{height:30px;font-size:9px;text-align:center;line-height:30px;color:#000a;border-radius:2px;background:#2a2e35}
.strip div.now{outline:2px solid #fff}
.thumb{width:128px;height:96px;object-fit:cover;border-radius:4px;background:#000;display:block}
.preview{max-width:100%;border-radius:6px;background:#000}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:10px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px}.card b{font-size:24px;display:block}
.login{max-width:340px;margin:12vh auto;background:var(--panel);padding:26px;border-radius:10px;border:1px solid var(--line)}
.crumbs{color:var(--dim);font-size:13px;margin-bottom:4px}
label.pick{display:flex;gap:6px;align-items:flex-start;cursor:pointer}label.pick input{margin-top:3px}
label.pick input:checked+span{color:var(--text)}label.pick span{color:var(--dim)}button.small,.btn.small{padding:2px 8px;font-size:12px}
.oncards{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}.oncard{margin:0}
.ontitle{font-size:17px;font-weight:600;margin-top:8px}
.bar{height:5px;background:#2a2e35;border-radius:3px;margin-top:6px}.bar div{height:100%;background:var(--acc);border-radius:3px}
tr.gap td{background:#17191d;font-size:13px}details summary{cursor:pointer;margin-top:4px}
"""


def layout(title, body, nav="", msg=None, refresh=None):
    links = [("now", "/now", "On now"), ("channels", "/", "Channels"), ("seasons", "/seasons/default", "Default seasons"),
             ("library", "/library", "Library"), ("jobs", "/jobs", "Jobs"), ("status", "/status", "Status")]
    navhtml = "".join(f'<a href="{u}" class="{"on" if k == nav else ""}">{t}</a>' for k, u, t in links)
    m = ""
    if msg and msg in FLASH:
        kind, text = FLASH.pop(msg)
        body = re.sub(r"\b(commercial|bumper|movie|item) #(\d+)", r'\1 <a href="/item/\2">#\2</a>', e(text))
        m = f'<div class="msg {kind}">{body}</div>'
    head = ""
    if refresh:
        # Reload every `refresh` seconds, but never while a confirm() box is open
        # (it pauses timers), while typing in a field or using a menu, with a
        # <details> open or text selected, or with the tab hidden. Keeps the
        # scroll position across the reload.
        head = ("<script>(function(){var every=" + str(int(refresh)) + ",left=every,key='y:'+location.pathname;"
                "try{var y=sessionStorage.getItem(key);if(y!==null){sessionStorage.removeItem(key);"
                "addEventListener('load',function(){scrollTo(0,+y)});}}catch(e){}"
                "setInterval(function(){if(document.hidden)return;var a=document.activeElement;"
                "if(a&&/^(INPUT|SELECT|TEXTAREA|BUTTON)$/.test(a.tagName)&&a.type!=='hidden'){left=every;return;}"
                "if(document.querySelector('details[open]')||String(getSelection()))return;"
                "if(--left<=0){try{sessionStorage.setItem(key,scrollY)}catch(e){}"
                "location.replace(location.pathname+location.search.replace(/([?&])m=[^&]*&?/,'$1').replace(/[?&]$/,''))}"
                "},1000)})()</script>")
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{head}
<title>{e(title)} - Linear TV</title><style>{CSS}</style></head><body>
<header><span class="logo">LINEAR TV</span><nav>{navhtml}</nav>
<form method="post" action="/logout" class="inline"><button>Log out</button></form></header>
<main>{m}{body}</main></body></html>"""


def confirm(text):
    return f' onclick="return confirm({e(repr(text))})"'


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------
def page_channels(r):
    chans = _locked(L.allchannels)
    rows = ""
    for c in chans:
        n = _locked(C.counts, c["number"])
        own = n["seasons"] > 0
        rows += f"""<tr><td class="num"><b>{c['number']}</b></td><td><a href="/channel/{c['number']}">{e(c['name'])}</a></td>
<td>{e(L.callsign(c))}{'' if c['callsign'] else ' <span class="tag">auto</span>'}</td>
<td>{'<span class="tag good">on</span>' if c['enabled'] else '<span class="tag bad">off</span>'}</td>
<td class="num">{C.HTTP_BASE_PORT + c['number']}</td><td>{e(c['rf'] or '')}</td>
<td><a href="/plan/{c['number']}">{n['plan blocks']} block{'s' if n['plan blocks'] != 1 else ''}</a></td>
<td><a href="/seasons/{c['number']}">{'own' if own else 'default'}</a></td><td><a href="/day/{c['number']}">lineup</a></td><td class="dim small">{e(c['notes'] or '')}</td></tr>"""
    if not rows:
        rows = '<tr><td colspan="9" class="dim">No channels yet: add one below.</td></tr>'
    body = f"""<h1>Channels</h1>
<div class="panel"><table><tr><th class="num">ch</th><th>name</th><th>call sign</th><th>on air</th><th class="num">port</th>
<th>RF</th><th>plan</th><th>seasons</th><th>schedule</th><th>notes</th></tr>{rows}</table></div>
<h2>Add a channel</h2><div class="panel"><form method="post" action="/channels/add" class="row">
<label>Number<input name="number" class="xs" required></label>
<label>Name<input name="name" class="m" required></label>
<label>Call sign (5 max)<input name="callsign" class="s" maxlength="8"></label>
<label>RF channel<input name="rf" class="xs"></label>
<label>Notes<input name="notes" class="m"></label>
<label class="cb"><input type="checkbox" name="disabled"> start switched off</label>
<button class="go">Add</button></form></div>"""
    return layout("Channels", body, "channels", r.msg)


def _locked(fn, *a, **k):
    with LOCK:
        return fn(*a, **k)


def post_channel_add(r):
    try:
        number = intarg(r.f("number"), "Number", 1, 999)
    except SystemExit as ex:
        back("/", False, str(ex))
    ok, out, _ = call(C.chanadd, number, r.f("name"), not r.has("disabled"),
                      callsign=r.f("callsign"), rf=r.f("rf"), notes=r.f("notes"))
    back(f"/channel/{number}" if ok else "/", ok, out)


def page_channel(r, n):
    c = _locked(L.getchannel, int(n))
    if not c:
        raise NotFound()
    cnt = _locked(C.counts, c["number"])
    have = ", ".join(f"{v} {k}" for k, v in cnt.items() if v) or "nothing else"
    body = f"""<div class="crumbs"><a href="/">Channels</a></div>
<h1>Channel {c['number']}: {e(c['name'])}</h1>
<p><a class="btn" href="/day/{c['number']}">Today's lineup</a> <a class="btn" href="/plan/{c['number']}">Plan</a> <a class="btn" href="/seasons/{c['number']}">Seasons</a>
<span class="dim"> &nbsp; streams on port {C.HTTP_BASE_PORT + c['number']}</span></p>
<div class="panel"><form method="post" action="/channel/{c['number']}/edit" class="row">
<label>Name<input name="name" class="m" value="{e(c['name'])}" required></label>
<label>Call sign (5 max)<input name="callsign" class="s" maxlength="8" value="{e(c['callsign'] or '')}" placeholder="{e(L.callsign(dict(c, callsign=None)))}"></label>
<label>RF channel<input name="rf" class="xs" value="{e(c['rf'] or '')}"></label>
<label>Notes<input name="notes" class="l" value="{e(c['notes'] or '')}"></label>
<label>Bumper set<input name="bumperset" class="m" value="{e(c['bumperset'] or '')}"></label>
<label title="For files with several audio tracks: air this language's (else the file's default track). Shows and items can choose their own.">Audio language<input name="audiolang" class="s" list="langs" value="{e(c.get('audiolang') or '')}" placeholder="{LANG_HINT}"></label>
<label title="Every file is brought to this loudness, in LUFS, so shows and commercials play at the same level. -24 is the US broadcast standard; 'off' leaves files as they are.">Loudness<input name="loudtarget" class="xs" value="{e(c.get('loudtarget') or '')}" placeholder="{L.LOUD_TARGET:g}"></label>
<label title="Softens the picture very slightly before it is encoded, for TVs fed by composite or RF: less dot crawl and rainbowing on sharp edges (hard cartoon outlines) and less flicker on thin lines. Takes effect on the next day built.">Composite filter<select name="composite">{"".join(f'<option value="{k}"{" selected" if (c.get("composite") or "off") == k else ""}>{e(v)}</option>' for k, v in L.COMPOSITE_LEVELS.items())}</select></label>
<label title="Scrambles the whole channel like an old premium cable channel without its box: torn, rolling picture with colour mostly gone, muffled sound under a sync buzz. Takes effect on the next day built.">Scrambled<select name="scramble">{"".join(f'<option value="{k}"{" selected" if (c.get("scramble") or "off") == k else ""}>{e(v)}</option>' for k, v in L.SCRAMBLE_STYLES.items())}</select></label>
<label title="Scheduled: the plan and schedule, with commercials in the breaks. Playlist: just plays its list of clips (below) over and over, no time slots or commercials.">Channel type<select name="kind">{"".join(f'<option value="{k}"{" selected" if (c.get("kind") or "") == k else ""}>{v}</option>' for k, v in (("", "scheduled"), ("playlist", "playlist")))}</select></label>
<label title="A playlist channel's order: as listed, or shuffled (reshuffled every time the list comes round).">Playlist order<select name="playorder">{"".join(f'<option value="{k}"{" selected" if PL.playorder(c) == k else ""}>{v}</option>' for k, v in PL.ORDERS.items())}</select></label>
<label title="The folder a bot writes newscasts to. The newest plays in the news slots at the end of blocks that have one (set on the Plan page). Empty: none.">News folder<span class="row" style="gap:6px"><input name="newsdir" class="l" value="{e(r.q("pick") if r.q("picknews") else (c.get("newsdir") or ""))}" placeholder="none"><a class="btn" href="/browse?dirs=1&back={q(f'/channel/{c["number"]}?picknews=1')}">Browse…</a></span></label>
<label title="A newscast older than this isn't used: the slot's commercials play instead.">News max age (hours)<input name="newsmaxage" class="xs" value="{c.get('newsmaxage') or ''}" placeholder="{L.NEWS_MAX_HOURS}"></label>
<label class="cb" title="When the schedule is generated, a show airs at most once a day across all of this channel's blocks, unless no other show can fill the slot. Takes effect from the next schedule generated."><input type="checkbox" name="onceaday" {'checked' if c.get('onceaday') else ''}> one airing a day per show</label>
<label class="cb"><input type="checkbox" name="enabled" {'checked' if c['enabled'] else ''}> on the air</label>
<button class="go">Save</button></form>
<p class="dim small">Switching a channel off or on takes effect within a minute; the nightly build and the guide skip channels that are off.</p></div>{langdatalist()}
{playlistpanel(c, r.q("pick") if r.q("pickfolder") else "")}
{logopanel(c, "" if (r.q("pickfolder") or r.q("picknews")) else r.q("pick"))}
<h2>Remove</h2><div class="panel"><form method="post" action="/channel/{c['number']}/remove" class="row">
<span>This channel has {e(have)}.</span>
<label class="cb"><input type="checkbox" name="purge"> also delete its plan, schedule and own seasons</label>
<button class="danger"{confirm(f"Remove channel {c['number']}? This can't be undone.")}>Remove channel</button></form>
<p class="dim small">Its media folder is left alone. To take it off the air for now, untick "on the air" instead.</p></div>"""
    return layout(f"Channel {n}", body, "channels", r.msg)


def playlistpanel(c, pickfolder=""):
    n = c["number"]
    es = _locked(PL.entries, n)
    if not PL.isplaylist(c) and not es:
        return ""
    names = {}
    for x in es:
        if x["kind"] == "item":
            row = db("SELECT c.title, c.type, s.title FROM content c LEFT JOIN shows s ON s.id = c.showid "
                     "WHERE c.id = %s", (int(x["ref"]),))
            names[x["id"]] = (f'<a href="/item/{e(x["ref"])}">{e(((row[0][2] + " - ") if row and row[0][2] else "") + (row[0][0] or "") if row else "(gone)")}</a>'
                              f' <span class="dim">{e(row[0][1]) if row else ""}</span>')
        elif x["kind"] == "show":
            row = db("SELECT title FROM shows WHERE id = %s", (int(x["ref"]),))
            cnt = db("SELECT COUNT(*) FROM content WHERE showid = %s AND type = 'show'", (int(x["ref"]),))[0][0]
            names[x["id"]] = (f'<a href="/show/{e(x["ref"])}">{e(row[0][0]) if row else "(gone)"}</a>'
                              f' <span class="dim">every episode ({cnt})</span>')
        else:
            ok = os.path.isdir(x["ref"])
            names[x["id"]] = (f'{e(x["ref"])} <span class="dim">'
                              + (f'every video file ({len(PL.folderfiles(x["ref"]))} now)' if ok else
                                 '<span class="warn">folder missing</span>') + "</span>")

    def btn(entry, action, label):
        return (f'<form method="post" action="/channel/{n}/playlist" style="display:inline">'
                f'<input type="hidden" name="action" value="{action}"><input type="hidden" name="entry" value="{entry}">'
                f'<button class="small">{label}</button></form>')
    rows = "".join(f'<tr><td class="dim num">{k}</td><td>{x["kind"]}</td><td>{names[x["id"]]}</td>'
                   f'<td>{btn(x["id"], "up", "▲")} {btn(x["id"], "down", "▼")} {btn(x["id"], "remove", "Remove")}</td></tr>'
                   for k, x in enumerate(es, 1))
    table = (f'<table><tr><th></th><th>Kind</th><th>What</th><th></th></tr>{rows}</table>' if es else
             '<p class="dim">The list is empty: add library items, shows or folders below.</p>')
    shows = "".join(f'<option value="{sid}">{e(t)}</option>'
                    for sid, t in db("SELECT id, title FROM shows ORDER BY title"))
    state = (f'<p><b>{e(_locked(PL.describe, n))}</b>, {PL.ORDERS[PL.playorder(c)]}.</p>' if PL.isplaylist(c) else
             '<p class="warn">This channel is scheduled, so it isn\'t playing this list: set Channel type to playlist above.</p>')
    if PL.isplaylist(c):
        idx = PL.loopindex(n)
        built = os.path.exists(PL.loopfiles(n)[0]) and idx
        try:
            current = bool(built) and idx.get("signature") == _locked(PL.signature, n, c)
        except Exception:
            current = None
        if not built:
            loop = ('<span class="warn">The loop isn\'t built yet</span> (the nightly build makes it; until then the '
                    'channel plays any day files it has).')
        else:
            h, m = int(idx["length"] // 3600), int(idx["length"] % 3600 // 60)
            loop = (f'Loop: {len(idx["clips"])} clips, {h}h {m:02d}m, built {e(idx.get("built", "?").replace("T", " "))}; '
                    + ('up to date.' if current else
                       '<span class="warn">the list has changed since</span>: the nightly build makes it again, or build it now.'
                       if current is False else 'couldn\'t check whether the list has changed.'))
        state += (f'<form method="post" action="/channel/{n}/playlist" class="row"><input type="hidden" name="action" '
                  f'value="build"><span>{loop}</span><button class="small">Build the loop now</button></form>')
    return f"""<h2>Playlist</h2><div class="panel">{state}{table}
<form method="post" action="/channel/{n}/playlist" class="row"><input type="hidden" name="action" value="add"><input type="hidden" name="kind" value="item">
<label>Library item #<input name="ref" class="xs" required></label><button class="go">Add item</button>
<span class="dim small">the number in its page's address (/item/…)</span></form>
<form method="post" action="/channel/{n}/playlist" class="row"><input type="hidden" name="action" value="add"><input type="hidden" name="kind" value="show">
<label>Show<select name="ref">{shows}</select></label><button class="go">Add every episode</button></form>
<form method="post" action="/channel/{n}/playlist" class="row"><input type="hidden" name="action" value="add"><input type="hidden" name="kind" value="folder">
<label>Folder<span class="row" style="gap:6px"><input name="ref" class="l" value="{e(pickfolder)}" required>
<a class="btn" href="/browse?dirs=1&back={q(f'/channel/{n}?pickfolder=1')}">Browse…</a></span></label><button class="go">Add folder</button></form>
<p class="dim small">The clips play back to back, over and over: no time slots, commercials or filler. Items and episodes
play their programme parts (any breaks marked in them are skipped); folder files play whole, and files added
to a folder later join in by themselves. The whole list is built once into one loop file that plays round and
round, through midnight, positioned by the clock; nothing is built again until the list (or the channel's logo,
audio or picture settings) changes. The nightly build notices a change and builds the loop again; only clips
it hasn't got are encoded. After a change to an item itself (its parts or crop), build the loop now.</p></div>"""


def post_channel_playlist(r, n):
    action = r.f("action")
    if action == "add":
        ok, out, _ = call(lambda *a: print(PL.add(*a)), int(n), r.f("kind"), r.f("ref").strip())
    elif action in ("remove", "up", "down"):
        fn = PL.remove if action == "remove" else (lambda ch, x: PL.move(ch, x, -1 if action == "up" else 1))
        ok, out, _ = call(fn, int(n), r.f("entry"))
    elif action == "build":
        jid = startjob(f"Build channel {n}'s playlist loop",
                       ["playout.py", "build", str(int(n)), datetime.now().date().isoformat()],
                       backurl=f"/channel/{n}")
        raise Redirect(f"/job/{jid}")
    else:
        ok, out = False, "unknown action"
    back(f"/channel/{n}", ok, out, "Playlist saved.")


def logopanel(c, pick=""):
    st = L.logosettings(c)
    n = c["number"]
    logo = pick or (c["logo"] or "")
    sizes = "".join(f'<option value="{k}" {"selected" if st["size"] == k else ""}>{k} ({v}% of the height)</option>'
                    for k, v in L.LOGO_SIZES.items())
    custom = "" if st["size"] in L.LOGO_SIZES else st["size"]
    corners = "".join(f'<option value="{k}" {"selected" if st["pos"] == k else ""}>{v}</option>'
                      for k, v in L.LOGO_CORNERS.items())
    missing = (st["path"] and not os.path.isfile(st["path"]))
    stamp = int(time.time())
    preview = (f'<img class="preview" width="400" src="/channel/{n}/logo.jpg?v={stamp}" alt="logo preview">'
               f'<div class="dim small">On a frame of what\'s airing now (or bars), at 4:3 like the TV shows it.</div>'
               if st["path"] and not missing else "")
    return f"""<h2>Logo</h2><div class="panel"><div style="display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start">
<form method="post" action="/channel/{n}/logo" class="row" style="flex:1;min-width:380px">
<label style="flex:1 1 100%">Logo image (PNG with transparency is best; a bare name is looked for in {e(L.LOGO_DIR)})
<span class="row" style="gap:6px"><input name="logo" class="l" value="{e(logo)}" placeholder="none">
<a class="btn" href="/browse?images=1&back={q(f'/channel/{n}')}&dir={q(os.path.dirname(st['path']) if st['path'] else L.LOGO_DIR)}">Browse…</a></span></label>
<label>Seconds on screen<input name="logosecs" class="xs" value="{st['secs']:g}"></label>
<label>Corner<select name="logopos">{corners}</select></label>
<label>Size<select name="logosize">{sizes}</select></label>
<label>or % of height<input name="logopct" class="xs" value="{e(custom)}" placeholder="-"></label>
<label>Margin %<input name="logomargin" class="xs" value="{st['margin']:g}"></label>
<button class="go">Save</button></form><div>{preview}</div></div>
{'<p class="warn">The logo file is missing, so the channel airs without it.</p>' if missing else ''}
<p class="dim small">Shown once per programme at a random point, never in commercials, bumpers or the test card.
It's drawn into the day files, so a change shows from the next build (tomorrow's file is built tonight),
or rebuild today's from the <a href="/day/{n}">lineup</a> page.</p></div>"""


def post_channel_logo(r, n):
    pct = r.f("logopct").strip()
    ok, out, _ = call(C.chanedit, int(n), None, logo=r.f("logo").strip(), logosecs=r.f("logosecs").strip(),
                      logopos=r.f("logopos"), logosize=pct or r.f("logosize"),
                      logomargin=r.f("logomargin").strip())
    back(f"/channel/{n}", ok, out, "Logo settings saved.")


def logopreview(n):
    """A frame of what's airing now on the channel (or colour bars) with the
    logo where it would go, shown at 4:3."""
    c = _locked(L.getchannel, int(n))
    if not c:
        return None
    geo = L.logogeometry(c)
    if not geo:
        return None
    now = datetime.now()
    f = dayfile(c["number"], now.date())
    base = (["-ss", str((now - now.replace(hour=0, minute=0, second=0, microsecond=0)).seconds), "-i", f]
            if os.path.exists(f) else ["-f", "lavfi", "-i", "smptebars=size=720x480:rate=30000/1001"])
    key = hashlib.md5(f"{geo}|{os.path.getmtime(geo['path'])}|{base}|{now:%Y%m%d%H%M}".encode()).hexdigest()
    out = os.path.join(CFG["datadir"], "thumbs", "logo-" + key + ".jpg")
    if os.path.exists(out):
        return out
    fc = (f"[0:v]scale=720:480,setsar=1,format=yuv420p[b];[1:v]scale={geo['w']}:{geo['h']},format=yuva420p[l];"
          f"[b][l]overlay=x={geo['x']}:y={geo['y']},scale=640:480[v]")
    tmp = out + ".tmp.jpg"
    with THUMBSEM:
        subprocess.run(["ffmpeg", "-v", "error", "-y", *base, "-i", geo["path"], "-filter_complex", fc,
                        "-map", "[v]", "-frames:v", "1", "-q:v", "3", tmp], capture_output=True, timeout=60)
    if os.path.exists(tmp):
        os.replace(tmp, out)
        return out
    return None


def post_channel_edit(r, n):
    ok, out, _ = call(C.chanedit, int(n), r.has("enabled"), name=r.f("name"), callsign=r.f("callsign"),
                      rf=r.f("rf"), notes=r.f("notes"), bumperset=r.f("bumperset"),
                      audiolang=r.f("audiolang").strip(), loudtarget=r.f("loudtarget").strip(),
                      composite=r.f("composite").strip() or "off", scramble=r.f("scramble").strip() or "off",
                      kind=r.f("kind").strip(), playorder=r.f("playorder").strip() or "order",
                      onceaday="on" if r.has("onceaday") else "off",
                      newsdir=r.f("newsdir").strip(), newsmaxage=r.f("newsmaxage").strip())
    back(f"/channel/{n}", ok, out)


def post_channel_remove(r, n):
    ok, out, _ = call(C.chanremove, int(n), r.has("purge"))
    back("/" if ok else f"/channel/{n}", ok, out)


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------
def dayboxes(prefix, chosen, form=None):
    f = f' form="{form}"' if form else ""
    return "".join(f'<label class="cb"><input type="checkbox" name="d_{d}"{f} {"checked" if d in chosen else ""}>{d.title()}</label>'
                   for d in L.DAYNAMES)


def formdays(r):
    days = [d for d in L.DAYNAMES if r.has("d_" + d)]
    if not days:
        raise SystemExit("tick at least one day")
    return ",".join(days)


def seasonselect(names, current, form=None):
    f = f' form="{form}"' if form else ""
    opts = '<option value="">all year</option>' + "".join(
        f'<option value="{e(n)}" {"selected" if n == current else ""}>{e(n)} only</option>' for n in names)
    if current and current not in names:
        opts += f'<option value="{e(current)}" selected>{e(current)} (missing!)</option>'
    return f'<select name="season"{f}>{opts}</select>'


def weekgrid(blocks, clashids):
    hours = "".join(f'<div style="top:{h / 24 * 100}%">{h:02d}:00</div>' for h in range(0, 24, 2))
    cols = ""
    for d in L.DAYNAMES:
        inner = ""
        for b in blocks:
            if d not in b["days"]:
                continue
            top, height = b["start"] / 86400 * 100, (b["end"] - b["start"]) / 86400 * 100
            cls = "blk" + (" seasonal" if b["season"] else "") + (" clash" if b["id"] in clashids else "")
            label = f"{e(b['category'])}<br><span style='opacity:.75'>{hm(b['start'])}-{hm(b['end'])}" \
                    + (f" · {e(b['season'])}" if b["season"] else "") + "</span>"
            inner += (f'<a href="#b{b["id"]}" class="{cls}" style="top:{top}%;height:{height}%;--h:{hue(b["category"])}" '
                      f'title="#{b["id"]} {e(b["category"])} {hm(b["start"])}-{hm(b["end"])}">{label}</a>')
        cols += f'<div class="col">{inner}</div>'
    heads = "<div></div>" + "".join(f'<div class="hd">{d.title()}</div>' for d in L.DAYNAMES)
    return f'<div class="week">{heads}<div class="hours">{hours}</div>{cols}</div>'


def page_plan(r, n):
    ch = int(n)
    c = _locked(L.getchannel, ch)
    if not c:
        raise NotFound()
    with LOCK:
        blocks = S.planrows(ch)
        try:
            sl = S.seasons(ch)
        except SystemExit:
            sl = []                           # shown as an error on the seasons page
        snames = [nm for _, nm, _ in sl]
        cats = categories()
        adcats = fillercats()
    clashes = S.planoverlaps(blocks)
    clashids = {x["id"] for a, b, _ in clashes for x in (a, b)}
    usualnote = ""
    if any(S.musiccat(b["category"]) is not False for b in blocks):
        try:
            import playout as P
            with LOCK:
                P._MUSIC.clear()
                secs = P.usualadtime(ch)
                n_ = P._MUSIC.get("usualfrom")
            usualnote = (f": here {secs // 60}:{secs % 60:02d}, from {n_} programmes" if n_ else
                         f": this channel has none, so {secs // 60}:{secs % 60:02d}")
        except Exception:
            usualnote = ""
    rows = ""
    for b in blocks:
        fid = f"f{b['id']}"
        rows += f"""<tr id="b{b['id']}"><td class="num dim">#{b['id']}</td>
<td><div class="row" style="gap:6px">{dayboxes('', b['days'], fid)}</div></td>
<td><input name="start" class="xs" form="{fid}" value="{hm(b['start'])}"> - <input name="end" class="xs" form="{fid}" value="{hm(b['end'])}"></td>
<td><input name="category" class="m" list="cats" form="{fid}" value="{e(b['category'])}">{musicadtime(b, fid)}{darkclips(b, fid)}</td>
<td><input name="adcats" class="s" list="fcats" form="{fid}" value="{e(b['adcats'])}" placeholder="any"></td>
<td>{themeselect("opid", "op", b.get("opid")).replace('<select name="opid">', f'<select name="opid" form="{fid}">')}</td>
<td><input name="news" class="xs" form="{fid}" value="{b.get('news') or ''}" placeholder="none" title="Seconds of news at the end of the block (90 is usual); empty for none"></td>
<td>{seasonselect(snames, b['season'], fid)}</td>
<td style="white-space:nowrap"><form id="{fid}" method="post" action="/plan/{ch}/edit/{b['id']}" class="inline"><button>Save</button></form>
<form method="post" action="/plan/{ch}/remove/{b['id']}" class="inline"><button class="danger"{confirm(f"Remove block #{b['id']} ({b['category']})?")}>Remove</button></form></td></tr>"""
    if not rows:
        rows = '<tr><td colspan="9" class="dim">No blocks yet: everything airs filler. Add one below.</td></tr>'
    warn = ""
    for a, b, days in clashes:
        warn += (f'<li>#{a["id"]} and #{b["id"]} overlap on {e(S.fmtdays(days))} '
                 f'({hm(max(a["start"], b["start"]))}-{hm(min(a["end"], b["end"]))})</li>')
    if warn:
        warn = f'<div class="msg err">Overlapping blocks: generating is refused until they\'re fixed.<ul>{warn}</ul></div>'
    gaps = S.plangaps(blocks)
    gaptext = "".join(f"<li>{e(S.fmtdays(days))} {hm(a)}-{hm(b)}</li>"
                      for (a, b), days in sorted(gaps.items(), key=lambda g: (g[0][0], L.DAYNAMES.index(g[1][0]))))
    gapnote = ("<h2>Unplanned time</h2><div class='panel'><p class='dim small'>Airs filler (commercials, bumpers, "
               "then the test card)" + (", not counting season-only blocks" if any(b["season"] for b in blocks) else "")
               + f".</p><ul>{gaptext}</ul></div>") if gaptext else ""
    seasonopts = "".join(f'<option value="{s}">{e(nm)} (weeks {e(S.weekranges(w))})</option>' for s, nm, w in sl)
    gen = f"""<h2>Generate the schedule</h2><div class="panel">
<p class="dim small">Plan changes only affect schedules generated afterwards. Generating replaces those weeks'
schedule, including hand edits. The nightly job regenerates each season {S.REGEN_DAYS} days before it starts anyway.</p>
<form method="post" action="/plan/{ch}/generate" class="row">
{'<label>Season<select name="season">' + seasonopts + '</select></label><button name="how" value="season"' + confirm("Regenerate this season's schedule? Hand edits in those weeks are lost.") + '>Generate season</button><span class="dim">or</span>' if seasonopts else ''}
<label>Weeks from<input name="wfrom" class="xs"></label><label>to<input name="wto" class="xs"></label>
<button name="how" value="weeks"{confirm("Regenerate these weeks? Hand edits in them are lost.")}>Generate weeks</button>
<label class="cb" title="Leave today's schedule exactly as it is: its day file is already on the air, and the guide stays in step with it."><input type="checkbox" name="keeptoday"> keep today's schedule</label></form></div>"""
    body = f"""<div class="crumbs"><a href="/">Channels</a> / <a href="/channel/{ch}">{ch} {e(c['name'])}</a></div>
<h1>Plan: channel {ch}</h1>{warn}
<p class="dim">Which category airs when. Blocks for one season only are striped. Category "infomercials" schedules infomercials. Category "movie" schedules movies; "movie:<i>name</i>" only movies in that category
(tag one movie <i>loop</i> and a <i>movie:loop</i> block plays it over and over). Category "music" plays music videos in half hours;
"music:<i>name</i>" only those in that category. Category "mix:<i>name</i>" picks every slot at random from the episodes of all
the shows in category <i>name</i> together (each equally likely, each once before any repeats, a different line-up each day):
for documentaries kept as shows by slot length, say.</p>
{weekgrid(blocks, clashids)}
<h2>Blocks</h2><div class="panel"><table><tr><th class="num">id</th><th>days</th><th>time</th><th>category</th><th>ads</th><th>OP</th><th>news</th><th>season</th><th></th></tr>{rows}</table>
<p class="dim small">Ads: which commercials play in the block (matched against commercials' categories); empty = any.
-name leaves a category out: <i>kids, -cereal</i>, or <i>-beer</i> for anything but beer. A show's own ad categories
win over the block's, but the block's exclusions apply to every show in it.<br>
OP: an opening run at the start of the block, in front of its first show (and before that show's own OP); it takes
its time from that slot's commercials, and is left out with a warning in the build log if the slot has no room.<br>
News: seconds of news at the end of the block (90 is usual). The channel's newest newscast from its news folder
(set on the channel page) plays there when it airs; when there's none new enough, the commercials built into
the slot play instead. The block's last show gives up that time from its commercials.<br>
Music: category <i>music</i> plays music videos (<i>music:80s</i>: only those in category 80s), packed into half
hours with the commercials at the end of each. Their commercial time is the channel's usual (what its shows'
slots leave after the programme{usualnote}) unless set on the block, in minutes per half hour.<br>
Dark: category <i>dark</i> takes the channel off the air: the block's sign-off clip, then snow and hiss, then its
sign-on clip ending at the block's end (both optional; add them under Library &rarr; Sign-offs / Sign-ons).
<i>dark:black</i>, <i>dark:bars</i> (colour bars and tone) or <i>dark:testcard</i> (the library's test card) show
something else. A dark block to 24:00 that carries on at 00:00 the next day plays neither clip at midnight.
No commercials air in it, and the stream keeps running, so boxes stay tuned.</p></div>
<h2>Add a block</h2><div class="panel"><form method="post" action="/plan/{ch}/add" class="row">
<div class="row" style="gap:6px">{dayboxes('', [])}</div>
<label>From<input name="start" class="xs" placeholder="06:00" required></label>
<label>To<input name="end" class="xs" placeholder="09:00" required></label>
<label>Category<input name="category" class="m" list="cats" required></label>
<label>Ads<input name="adcats" class="s" list="fcats" placeholder="any"></label>
<label>OP {themeselect("opid", "op", None)}</label>
<label title="Seconds of news at the end of the block (90 is usual); empty for none">News (s)<input name="news" class="xs" placeholder="none"></label>
<label title="Music blocks only: minutes of commercials in each half hour (e.g. 4 or 4:30); empty for the channel's usual">Music: ad min/½h<input name="adtime" class="xs" placeholder="usual"></label>
<label title="Dark blocks only: played at the start of the block">Dark: sign-off {signselect("signoff", None)}</label>
<label title="Dark blocks only: ends the block, just before the next programme">sign-on {signselect("signon", None)}</label>
<label>Season{seasonselect(snames, None)}</label><button class="go">Add</button></form>
<p class="dim small">Times are HH:MM, 24-hour; use 24:00 for midnight at the end of the day.</p></div>
{gapnote}{gen}{datalist("cats", cats + ["movie", "infomercials", "music", "dark", "dark:black", "dark:bars", "dark:testcard"] + ["movie:" + c for c in moviecats()]
                         + ["music:" + c for c in musiccats()] + ["mix:" + c for c in cats])}{datalist("fcats", adcats)}"""
    return layout(f"Plan {ch}", body, "channels", r.msg)


def signselect(kind, current, fid=None):
    """A select for a dark block's sign-off or sign-on clip: the first in the
    library (NULL), none (0) or a clip."""
    sel = themeselect(kind, kind, current, inherit="first in library")
    return sel.replace(f'<select name="{kind}">', f'<select name="{kind}" form="{fid}">') if fid else sel


def darkclips(b, fid):
    """A dark block's sign-off and sign-on, for its row on the plan page."""
    if S.darkcat(b["category"]) is False:
        return ""
    return (f'<div class="small dim" style="margin-top:4px">sign-off {signselect("signoff", b.get("signoffid"), fid)}'
            f'</div><div class="small dim" style="margin-top:4px">sign-on {signselect("signon", b.get("signonid"), fid)}'
            f'</div>')


def musicadtime(b, fid):
    """A music block's commercial time field, for its row on the plan page."""
    if S.musiccat(b["category"]) is False:
        return ""
    v = b.get("adtime")
    val = f"{v // 60}:{v % 60:02d}" if v is not None else ""
    return (f'<div class="small dim" style="margin-top:4px" title="Minutes of commercials in each half hour (e.g. 4 or '
            f'4:30); empty for the channel&#39;s usual">ads <input name="adtime" class="xs" form="{fid}" '
            f'value="{val}" placeholder="usual"> min per ½ hour</div>')


def post_plan_add(r, n):
    try:
        days = formdays(r)
    except SystemExit as ex:
        back(f"/plan/{n}", False, str(ex))
    ok, out, _ = call(S.planadd, int(n), days, f"{r.f('start')}-{r.f('end')}", r.f("category"),
                      r.f("season") or None, r.f("adcats"), r.f("opid"), r.f("news"), r.f("adtime"),
                      r.f("signoff"), r.f("signon"))
    back(f"/plan/{n}", ok, out, "Block added.")


def post_plan_edit(r, n, bid):
    try:
        days = formdays(r)
    except SystemExit as ex:
        back(f"/plan/{n}#b{bid}", False, str(ex))
    season = r.f("season")
    ok, out, _ = call(S.planedit, int(n), int(bid), days, f"{r.f('start')}-{r.f('end')}",
                      r.f("category") or None, season or None, not season, r.f("adcats"), r.f("opid"),
                      r.f("news"), r.f("adtime"), r.f("signoff") if "signoff" in r.form else None,
                      r.f("signon") if "signon" in r.form else None)
    back(f"/plan/{n}", ok, out, f"Block #{bid} saved.")


def _planremove(ch, bid):
    if not any(b["id"] == bid for b in S.planrows(ch)):
        raise SystemExit(f"channel {ch} has no plan block #{bid}")
    L.dbexec("DELETE FROM plan WHERE id = %s", (bid,))


def post_plan_remove(r, n, bid):
    ok, out, _ = call(_planremove, int(n), int(bid))
    back(f"/plan/{n}", ok, out, f"Block #{bid} removed.")


def post_plan_generate(r, n):
    if r.f("how") == "season":
        args = [n, "--season", r.f("season")]
    else:
        try:
            a, b = intarg(r.f("wfrom"), "Weeks from", 1, 53), intarg(r.f("wto"), "Weeks to", 1, 53)
        except SystemExit as ex:
            back(f"/plan/{n}", False, str(ex))
        args = [n, str(a), str(b)]
    if r.has("keeptoday"):
        args.append("--keep-today")
    jid = startjob(f"Generate channel {n} " + " ".join(args[1:]), ["schedule.py", "generate", *args],
                   backurl=f"/plan/{n}")
    raise Redirect(f"/job/{jid}")


# ---------------------------------------------------------------------------
# Seasons
# ---------------------------------------------------------------------------
def page_seasons(r, target):
    tgt = None if target == "default" else int(target)
    if tgt is not None and not _locked(L.getchannel, tgt):
        raise NotFound()
    today = datetime.now().date()
    with LOCK:
        own = S.hasownseasons(tgt) if tgt is not None else True
        raw = {nm: (a, b) for a, b, nm in S._seasonraw(tgt if own else None)}
        try:
            ss = S.seasons(tgt) if tgt is not None else S._resolve(S._seasonraw(None))
            problem = None
        except SystemExit as ex:
            ss, problem = [], str(ex)
        nxt = {w: d for d, w, _ in S.nextstarts(tgt, today)} if not problem else {}
        users = []
        if tgt is not None:
            users = S.planrows(tgt)
        affected = S._affected(tgt) if tgt is None else [tgt]
    curweek = today.isocalendar()[1]
    shue = {nm: SEASONHUES[i % len(SEASONHUES)] for i, (_, nm, _) in enumerate(ss)}
    owner = {}
    for start, nm, weeks in ss:
        for w in weeks:
            owner[w] = nm
    strip = "".join(f'<div class="{"now" if w == curweek else ""}" style="background:{"hsl(%d 50%% 55%%)" % shue[owner[w]] if w in owner else "#2a2e35"}" '
                    f'title="week {w}{": " + e(owner[w]) if w in owner else ": no season"}">{w}</div>' for w in range(1, 54))
    editable = tgt is None or own
    rows = ""
    for start, nm, weeks in ss:
        a, b = raw.get(nm, (start, None))
        d = nxt.get(start)
        regen = (d - timedelta(days=S.REGEN_DAYS)) if d else None
        now = '<span class="tag good">now</span>' if curweek in weeks else ""
        fid = "s" + hashlib.md5(nm.encode()).hexdigest()[:8]
        used = sum(1 for u in users if u["season"] == nm)
        edit = (f'<td><input name="weeks" class="s" form="{fid}" value="{a}{"-" + str(b) if b else ""}"></td>'
                f'<td><input name="newname" class="s" form="{fid}" value="{e(nm)}"></td>'
                f'<td style="white-space:nowrap"><form id="{fid}" method="post" action="/seasons/{target}/edit" class="inline">'
                f'<input type="hidden" name="name" value="{e(nm)}"><button>Save</button></form> '
                f'<form method="post" action="/seasons/{target}/remove" class="inline"><input type="hidden" name="name" value="{e(nm)}">'
                f'<button class="danger"{confirm(f"Remove season {nm}?")}>Remove</button></form>') if editable else \
               '<td>'
        if tgt is not None:
            edit += (f' <form method="post" action="/plan/{tgt}/generate" class="inline"><input type="hidden" name="how" value="season">'
                     f'<input type="hidden" name="season" value="{start}"><button{confirm(f"Regenerate {nm} now? Hand edits in its weeks are lost.")}>Regenerate now</button>'
                     f' <label class="cb small" title="Leave today\'s schedule as it is (its day file is already on the air)">'
                     f'<input type="checkbox" name="keeptoday"> keep today</label></form>')
        edit += "</td>"
        rows += (f'<tr><td><span class="chip" style="--h:{shue[nm]}">{e(nm)}</span> {now}</td><td>{e(S.weekranges(weeks))}</td>'
                 f'<td>{d or "-"}</td><td>{regen or "-"}</td>'
                 + (f'<td class="num">{used}</td>' if tgt is not None else "") + edit + "</tr>")
    if not rows:
        rows = f'<tr><td colspan="8" class="dim">No seasons{": weeks just loop as they are" if not problem else ""}.</td></tr>'
    loose = [w for w in range(1, 54) if w not in owner]
    if tgt is None:
        title = "Default seasons"
        crumbs = ""
        intro = (f"Used by every channel without its own seasons"
                 + (f" (now: {', '.join(str(x) for x in affected)})" if affected else " (none at the moment)") + ".")
    else:
        title = f"Seasons: channel {tgt}"
        crumbs = f'<div class="crumbs"><a href="/">Channels</a> / <a href="/channel/{tgt}">{tgt}</a></div>'
        intro = ("This channel has its own seasons." if own else
                 'This channel uses the <a href="/seasons/default">default seasons</a>. To change them for this channel only, give it its own copy first.')
    switch = ""
    if tgt is not None:
        ask = confirm("Delete this channel's own seasons and use the defaults again?")
        switch = (f'<form method="post" action="/seasons/{tgt}/revert" class="inline"><button class="danger"'
                  f'{ask}>Go back to the default seasons</button></form>'
                  if own else
                  f'<form method="post" action="/seasons/{tgt}/copy" class="inline"><button class="go">Give this channel its own seasons (copy the defaults)</button></form>')
    addform = (f"""<h2>Add a season</h2><div class="panel"><form method="post" action="/seasons/{target}/add" class="row">
<label>Name<input name="name" class="s" required></label>
<label>Weeks<input name="weeks" class="s" placeholder="40-8" required></label><button class="go">Add</button></form>
<p class="dim small">START-END in ISO weeks (1-53); 40-8 wraps into the next year. Just START runs until the next season starts.</p></div>""") if editable else ""
    body = f"""{crumbs}<h1>{title}</h1>
{'<div class="msg err">' + e(problem) + '</div>' if problem else ''}
<p class="dim">{intro} Each season is regenerated {S.REGEN_DAYS} days before it starts. It's week {curweek} now.</p>
<div class="strip">{strip}</div>
{('<p class="dim small">Weeks ' + e(S.weekranges(loose)) + ' are in no season: they loop as they are.</p>') if loose and ss else ''}
<div class="panel"><table><tr><th>season</th><th>weeks</th><th>next starts</th><th>regenerates</th>
{'<th class="num">plan blocks</th>' if tgt is not None else ''}{"<th>weeks</th><th>name</th>" if editable else ""}<th></th></tr>{rows}</table></div>
<p>{switch}</p>{addform}"""
    return layout(title, body, "seasons" if tgt is None else "channels", r.msg)


def post_season(r, target, action):
    tgt = None if target == "default" else int(target)
    url = f"/seasons/{target}"
    if action == "add":
        ok, out, _ = call(S.seasonadd, tgt, r.f("weeks"), r.f("name").strip())
    elif action == "edit":
        name, newname, weeks = r.f("name"), r.f("newname").strip(), r.f("weeks").strip()
        cur = {nm: (a, b) for a, b, nm in _locked(S._seasonraw, tgt)}.get(name)
        oldweeks = f"{cur[0]}-{cur[1]}" if cur and cur[1] else (str(cur[0]) if cur else "")
        ok, out, _ = call(S.seasonedit, tgt, name, weeks if weeks != oldweeks else None,
                          newname if newname and newname != name else None)
    elif action == "remove":
        ok, out, _ = call(S.seasonremove, tgt, r.f("name"))
    elif action == "copy":
        ok, out, _ = call(S.seasoncopy, None, tgt)
    elif action == "revert":
        def revert():
            L.dbexec("DELETE FROM seasons WHERE channel = %s", (tgt,))
            S._checkplanseasons(tgt)
        ok, out, _ = call(revert)
    else:
        raise NotFound()
    back(url, ok, out)


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------
def segsinfo(segs):
    length, breaks = A._seginfo(segs)
    return length, breaks


def notes(path, segs):
    out = ""
    for n in A._status(path, segs):
        out += f'<span class="tag bad">{e(n)}</span>'
    return out


def page_library(r):
    with LOCK:
        shows = L.dbquery("SELECT COUNT(*) FROM shows")[0][0]
        counts = {t: L.dbquery("SELECT COUNT(*), SUM(CASE WHEN segments = 'autogen' THEN 1 ELSE 0 END) "
                               "FROM content WHERE type = %s", (t,))[0]
                  for t in ("show", "movie", "commercial", "bumper", "testcard", "op", "ed", "infomercial",
                            "musicvideo", "signoff", "signon")}
        nocrop = L.dbquery("SELECT COUNT(*) FROM content WHERE cropw IS NULL OR cropw = 0")[0][0]
        nofp = L.dbquery("SELECT COUNT(*) FROM content WHERE type = 'commercial' AND "
                         "(fingerprint IS NULL OR fingerprint = '')")[0][0]
        noloud = L.dbquery("SELECT COUNT(*) FROM content WHERE sourcepath IS NOT NULL AND "
                           "(loudness IS NULL OR loudness = '')")[0][0]
    cards = [("/shows", shows, "shows", None), ("/shows", counts["show"][0], "episodes", counts["show"][1]),
             ("/movies", counts["movie"][0], "movies", counts["movie"][1]),
             ("/fillers/commercial", counts["commercial"][0], "commercials", counts["commercial"][1]),
             ("/fillers/bumper", counts["bumper"][0], "bumpers", None),
             ("/fillers/testcard", counts["testcard"][0], "test cards", None),
             ("/fillers/op", counts["op"][0], "openings (OP)", None), ("/fillers/ed", counts["ed"][0], "endings (ED)", None),
             ("/fillers/infomercial", counts["infomercial"][0], "infomercials", None),
             ("/fillers/musicvideo", counts["musicvideo"][0], "music videos", None),
             ("/fillers/signoff", counts["signoff"][0], "sign-offs", None),
             ("/fillers/signon", counts["signon"][0], "sign-ons", None)]
    cardhtml = "".join(f'<a class="card" href="{u}"><b>{n or 0}</b>{t}'
                       + (f'<div class="warn small">{p} breaks pending</div>' if p else "") + "</a>"
                       for u, n, t, p in cards)
    body = f"""<h1>Library</h1><div class="cards">{cardhtml}</div>
<h2>Tools</h2><div class="panel">
<p><a class="btn go" href="/splitcoms">Split a commercial compilation…</a></p>
<form method="post" action="/tools" class="row">
<button name="tool" value="autogen">Find pending breaks (autogen)</button>
<button name="tool" value="autocrop">Autocrop everything without crop ({nocrop})</button>
<button name="tool" value="fingerprint">Fingerprint commercials ({nofp} without)</button>
<button name="tool" value="loudness" title="Each file is measured once, so playout can bring everything to the channel's loudness. New files are also measured at their first build; this does it ahead of time.">Measure loudness ({noloud} not measured)</button>
</form><p class="dim small">These run in the background; follow them on the Jobs page.</p></div>"""
    return layout("Library", body, "library", r.msg)


def post_tools(r):
    tool = r.f("tool")
    argv = {"autogen": ["addcontent.py", "autogen"], "autocrop": ["addcontent.py", "autocrop"],
            "fingerprint": ["addcontent.py", "fingerprint"], "loudness": ["addcontent.py", "loudness"],
            "autocrop-music": ["addcontent.py", "autocrop", "--type", "musicvideo"],
            "autocrop-music-all": ["addcontent.py", "autocrop", "--type", "musicvideo", "--force"]}.get(tool)
    if not argv:
        raise NotFound()
    title = {"autocrop-music": "Autocrop music videos", "autocrop-music-all": "Autocrop all music videos again"}
    raise Redirect(f"/job/{startjob(title.get(tool, tool), argv, backurl='/fillers/musicvideo' if 'music' in tool else '/library')}")


def page_shows(r):
    cat = r.q("category")
    qy = ("SELECT s.id, s.title, s.category, s.timeslotlen, s.serial, s.seasonlock, s.adcats, s.cutwide, s.opid, s.edid, "
          "COUNT(c.id), "
          "SUM(CASE WHEN c.segments = 'autogen' THEN 1 ELSE 0 END), "
          "SUM(CASE WHEN c.cropw IS NULL OR c.cropw = 0 THEN 1 ELSE 0 END) "
          "FROM shows s LEFT JOIN content c ON c.showid = s.id AND c.type = 'show' ")
    grp = ("GROUP BY s.id, s.title, s.category, s.timeslotlen, s.serial, s.seasonlock, s.adcats, s.cutwide, s.opid, s.edid "
           "ORDER BY s.category, s.title")
    rows = db(qy + grp)
    if cat:
        rows = [row for row in rows if L.hascat(row[2], cat)]
    cats = categories()
    t = ""
    for sid, title, c, slot, serial, lock, ads, cutwide, opid, edid, eps, pend, nocrop in rows:
        tags = ("<span class='tag'>in order</span>" if serial == 1 else "") + \
               ("<span class='tag'>season lock</span>" if lock == 1 else "") + \
               ("<span class='tag'>cuts 16:9</span>" if cutwide == 1 else "") + \
               ("<span class='tag'>OP</span>" if opid else "") + ("<span class='tag'>ED</span>" if edid else "") + \
               ("<span class='tag bad'>no episodes</span>" if not eps else "") + \
               (f"<span class='tag bad'>{pend} breaks pending</span>" if pend else "") + \
               (f"<span class='tag'>{nocrop} uncropped</span>" if nocrop and eps else "")
        t += (f'<tr><td class="num dim">{sid}</td><td><a href="/show/{sid}">{e(title)}</a></td><td>{chip(c)}</td>'
              f'<td>{chip(ads) if ads else "<span class=dim>any</span>"}</td>'
              f'<td class="num">{mins(slot)}</td><td class="num">{eps}</td><td>{tags}</td></tr>')
    filt = "".join(f'<a class="btn" href="/shows?category={q(c)}"{" style=border-color:var(--acc)" if c == cat else ""}>{e(c)}</a> '
                   for c in cats)
    body = f"""<div class="crumbs"><a href="/library">Library</a></div><h1>Shows</h1>
<p><a class="btn" href="/shows">all</a> {filt}</p>
<div class="panel"><table><tr><th class="num">id</th><th>title</th><th>category</th><th>ads</th><th class="num">slot</th>
<th class="num">episodes</th><th>notes</th></tr>{t or '<tr><td colspan=7 class=dim>none</td></tr>'}</table></div>
<h2>Add a show</h2><div class="panel"><form method="post" action="/shows/add" class="row">
<label>Title<input name="title" class="l" required></label>
<label>Slot (minutes)<input name="slot" class="xs" value="30" required></label>
<label>Categories<input name="category" class="m" list="cats" required placeholder="e.g. kids, cartoon"></label>
<label>Ad categories<input name="adcats" class="m" list="fcats" placeholder="any, or e.g. kids, -beer"></label><button class="go">Add</button></form>
<p class="dim small">Categories decide which plan blocks the show can fill (several: separate them with commas).
Ad categories: which commercials its breaks play (matched against commercials' categories); -name leaves a
category out (kids, -cereal or just -beer). Empty = any commercial. Then add its episodes from the show's page.</p></div>{datalist("cats", cats)}{datalist("fcats", fillercats())}"""
    return layout("Shows", body, "library", r.msg)


def post_show_add(r):
    try:
        slot = intarg(r.f("slot"), "Slot", 1, 1440) * 60
        if not r.f("title").strip() or not r.f("category").strip():
            raise SystemExit("give a title and a category")
    except SystemExit as ex:
        back("/shows", False, str(ex))
    ok, out, sid = call(A.addshow, r.f("title").strip(), slot, normcats(r.f("category")))
    if ok and adcatsval(r.f("adcats")):
        dbx("UPDATE shows SET adcats = %s WHERE id = %s", (adcatsval(r.f("adcats")), sid))
    if ok:
        raise Redirect(f"/show/{sid}", "ok", f"Show #{sid} added. Now add its episodes.")
    back("/shows", ok, out)


MISSING_GUESS = 60     # name guesses (guessit) per page load; files past this get empty boxes


def _epguess(path, showtitle=None):
    """(season, episode, title) from a file name, never raising."""
    try:
        _, se, ep, title = A.epguess(path, showtitle)
        return se, ep, title or ""
    except Exception:
        return None, None, A.infotitle(path)


def _missingeps(eps):
    """Video files in the folders this show's episodes are in that aren't in the library."""
    dirs = sorted({os.path.dirname(row[5]) for row in eps if row[5]})
    if not dirs:
        return []
    have = {os.path.normpath(p) for (p,) in db("SELECT sourcepath FROM content WHERE sourcepath IS NOT NULL")}
    out = []
    for d in dirs:
        try:
            names = sorted(os.listdir(d), key=str.lower)
        except OSError:
            continue
        for nm in names:
            p = os.path.join(d, nm)
            if (not nm.startswith(".") and os.path.splitext(nm)[1].lower() in VIDEO_EXT
                    and os.path.normpath(p) not in have and os.path.isfile(p)):
                out.append(p)
    return out


def _epform(sid, path, se, ep, title, button, filefield=False, pick=""):
    num = lambda v: "" if v is None else str(v)
    filebit = (f'<label>File<input name="file" class="l" value="{e(path)}" required></label>'
               f'<a class="btn" href="/browse?back={q(f"/show/{sid}?epfile=1")}&dir={q(os.path.dirname(path) if path else pick)}">Browse…</a>'
               if filefield else f'<input type="hidden" name="file" value="{e(path)}">')
    return (f'<form method="post" action="/show/{sid}/addep" class="row" style="margin:0">{filebit}'
            f'<label>Season<input name="season" class="xs" value="{num(se)}" inputmode="numeric"></label>'
            f'<label>Episode<input name="episode" class="xs" value="{num(ep)}" inputmode="numeric"></label>'
            f'<label>Title<input name="title" class="m" value="{e(title)}" required></label>'
            f'<button class="go">{button}</button></form>')


LANG_HINT = "e.g. eng, English, ja, spa"


def langdatalist():
    opts = "".join(f'<option value="{code}">{e(names[-1] if len(names) > 1 else names[0]).title()}</option>'
                   for code, names in L.LANGUAGES.items())
    return f'<datalist id="langs">{opts}<option value="#1"><option value="#2"><option value="#3"></datalist>'


def formaudio(r, allowtrack=True):
    """The audio choice typed in a form, checked; SystemExit if it isn't one."""
    try:
        pref = L.audiopref(r.f("audiolang"))
    except ValueError as ex:
        raise SystemExit(str(ex))
    if pref and pref.startswith("#") and not allowtrack:
        raise SystemExit("a channel's audio choice is a language (e.g. eng); track numbers go on a show or item")
    return pref


def audiotracks(path, pref):
    """The file's audio tracks as a small table, marking the one that airs
    for this choice (pref; the channel's language is added at build time)."""
    try:
        import playout as P
        tracks = P._streams(path, "a")
        pick, _ = P.audiopick(path, pref)
    except Exception:
        return ""
    if len(tracks) < 2:
        return ""
    extra = ' <span class="tag">commentary/description</span>'
    rows = "".join(
        f'<tr><td class="num">#{i + 1}</td><td>{e(t[3] or "untagged")}</td><td class="num">{t[0] or "?"}</td>'
        f'<td>{e(t[4])}{extra if t[5] else ""}</td>'
        f'<td>{"default" if t[1] else ""}</td><td>{"<b>airs</b>" if i == pick else ""}</td></tr>'
        for i, t in enumerate(tracks))
    return (f'<h2>Audio tracks</h2><div class="panel"><table><tr><th>track</th><th>language</th><th class="num">channels</th>'
            f'<th>title</th><th>flag</th><th></th></tr>{rows}</table>'
            f'<p class="dim small">“airs” follows this item&#39;s or its show&#39;s audio choice; with neither, the '
            f'channel&#39;s preferred language picks when the day file is built (else the default track).</p></div>')


def loudpanel(it):
    """The item's measured loudness and what playout does with it."""
    try:
        stored = json.loads(it.get("loudness") or "{}")
    except ValueError:
        stored = {}
    tracks = stored.get("tracks") or {}
    adj = it.get("gainadj") or 0
    if not tracks:
        what = ("Not measured yet: it&#39;s measured at its first build, or with Library → Measure loudness.")
    else:
        track, (lufs, peak) = sorted(tracks.items())[0]
        if lufs is None:
            what = "Couldn&#39;t be measured (no usable audio?)."
        else:
            gain = max(-30.0, min(12.0, L.LOUD_TARGET - lufs)) if lufs > -60 else 0.0
            what = (f"{lufs:.1f} LUFS" + (f", peaks {peak:.1f} dBTP" if peak is not None else "")
                    + (f" (audio track #{int(track) + 1})" if len(tracks) > 1 or track != "0" else "")
                    + f". On a channel at the standard {L.LOUD_TARGET:g} LUFS it plays {gain + adj:+.1f} dB"
                    + (f" (including your {adj:+g} dB)" if adj else "") + ".")
    return f'<h2>Loudness</h2><div class="panel"><p>{what}</p><p class="dim small">Playout brings every file to its channel&#39;s loudness (set on the channel page) with one steady gain, so shows and commercials match. If this one still sounds off, set Loudness ±dB above.</p></div>'


def blackselect(name, current, default_label=None):
    """A select of the black sensitivity levels; '' = the default (show's or normal)."""
    opts = (f'<option value="">{e(default_label)}</option>' if default_label else "")
    for n, lv in A.BLACK_LEVELS.items():
        sel = " selected" if current == n or (not default_label and current is None and n == A.BLACK_DEFAULT) else ""
        opts += f'<option value="{n}"{sel}>{n} {lv[0]}</option>'
    return f'<select name="{name}">{opts}</select>'


def formblack(r, name="blacklevel"):
    v = r.f(name).strip()
    return int(v) if v.isdigit() and int(v) in A.BLACK_LEVELS else None


def removecontent(ids, what):
    """Remove library items, scheduled or not: their airings get another
    episode (or filler), then the rows go. The files stay. Returns the message."""
    ids = [int(i) for i in ids]
    with LOCK:
        replaced, dropped, built = S.replaceairings(ids)
        ph = ", ".join(["%s"] * len(ids))
        dbx(f"DELETE FROM content WHERE id IN ({ph})", tuple(ids))
    msg = f"{what} removed from the library (the files were left alone)."
    if replaced:
        msg += f" {replaced} scheduled airing{'s' if replaced != 1 else ''} got another episode."
    if dropped:
        msg += f" {dropped} airing{'s' if dropped != 1 else ''} had nothing to replace {'them' if dropped != 1 else 'it'} with; that time gets filler."
    if built:
        days = ", ".join(f"channel {ch} {d}" for ch, d in built)
        msg += (f"\nAlready built: {days}. Those day files still have the old episode(s) until rebuilt "
                f"(Rebuild day file on the day's page), which is fine as long as the files are still on disk.")
    return msg


def page_show(r, sid):
    s = db("SELECT id, title, category, timeslotlen, serial, seasonlock, adcats, cutwide, opid, edid, opplace, edplace, "
           "wide, blacklevel, audiolang, firstbreak, composite, perslot FROM shows WHERE id = %s", (int(sid),))
    if not s:
        raise NotFound()
    sid, title, cat, slot, serial, lock, ads, cutwide, opid, edid, opplace, edplace, wide, black, alang, first, comp, \
        perslot = s[0]
    compopts = [("", "the channel's")] + [(k, v.split(" (")[0]) for k, v in L.COMPOSITE_LEVELS.items()]
    compsel = ('<select name="composite">' + "".join(
        f'<option value="{k}"{" selected" if (comp or "") == k else ""}>{e(v)}</option>' for k, v in compopts)
        + "</select>")
    firstval = "" if first is None else f"{first / 60:g}"
    eps = db("SELECT id, seasonid, episodeid, title, segments, sourcepath, cropw, croph FROM content "
             "WHERE showid = %s AND type = 'show' ORDER BY seasonid, episodeid, id", (sid,))
    t = ""
    for cid, se, ep, et, segs, path, cw, chh in eps:
        length, breaks = segsinfo(segs)
        crop = f"{cw}×{chh}" if cw else '<span class="dim">-</span>'
        t += (f'<tr><td><input type="checkbox" name="rm" value="{cid}" form="rmeps" aria-label="select"></td>'
              f'<td class="num dim">{cid}</td><td>S{(se or 0):02d}E{(ep or 0):02d}</td>'
              f'<td><a href="/item/{cid}">{e(et)}</a></td><td class="num">{A._mmss(length) if length else "-"}</td>'
              f'<td class="num">{breaks if breaks is not None else "-"}</td><td>{crop}</td><td>{notes(path, segs)}</td></tr>')
    pending = sum(1 for row in eps if row[4] == "autogen")
    slots = dict(db("SELECT id, timeslotlen FROM content WHERE showid = %s AND type = 'show'", (sid,)))
    whole = sum(1 for row in eps if A.nobreaks(row[4], row[5], slots.get(row[0])))
    descs = {row[0] for row in db("SELECT id FROM content WHERE showid = %s AND type = 'show' AND "
                                 "description IS NOT NULL AND description <> ''", (sid,))}
    epfile = r.q("pick") if r.q("epfile") else ""
    pick = "" if r.q("epfile") else r.q("pick")
    missing = _missingeps(eps)
    mrows = ""
    for i, p in enumerate(missing[:200]):
        se, ep, mt = _epguess(p, title) if i < MISSING_GUESS else (None, None, A.infotitle(p))
        mrows += (f'<tr><td class="small">{e(os.path.basename(p))}</td>'
                  f'<td>{_epform(sid, p, se, ep, mt, "Add")}</td></tr>')
    more = f'<p class="dim small">…and {len(missing) - 200} more.</p>' if len(missing) > 200 else ""
    misspanel = (f'<h2>Not added yet ({len(missing)})</h2><div class="panel"><p class="dim small">Video files in this '
                 f'show&#39;s folders that aren&#39;t in the library. Season, episode and title are read from the '
                 f'file name; check them, then Add.</p><table>{mrows}</table>{more}</div>') if missing else ""
    oneguess = _epguess(epfile, title) if epfile else (None, None, "")
    body = f"""<div class="crumbs"><a href="/library">Library</a> / <a href="/shows">Shows</a></div>
<h1>{e(title)}</h1>
<div class="panel"><form method="post" action="/show/{sid}/edit" class="row">
<label>Title<input name="title" class="l" value="{e(title)}" required></label>
<label>Slot (minutes)<input name="slot" class="xs" value="{(slot or 0) // 60}"></label>
<label title="For short shows: how many episodes air back to back in each slot, e.g. 2 for 11-minute episodes in a 30-minute slot. They're built as one slot, with a commercial break between them (and any breaks inside them); the show's OP plays before the first and its ED after the last. The guide lists each at its share of the slot (:00 and :15). Takes effect when the schedule is generated.">Episodes per slot<input name="perslot" class="xs" value="{perslot or 1}"></label>
<label>Categories<input name="category" class="m" list="cats" value="{e(cat)}" placeholder="e.g. kids, cartoon"></label>
<label>Ad categories<input name="adcats" class="m" list="fcats" value="{e(ads)}" placeholder="any, or e.g. kids, -beer"></label>
<label class="cb"><input type="checkbox" name="serial" {'checked' if serial == 1 else ''}> air in order</label>
<label class="cb"><input type="checkbox" name="seasonlock" {'checked' if lock == 1 else ''}> season lock</label>
<label class="cb" title="When its breaks are found, leave out parts that fill the whole 16:9 frame instead of the framed picture: an uploader's intro, outro or plug"><input type="checkbox" name="cutwide" {'checked' if cutwide == 1 else ''}> cut full-frame 16:9 parts</label>
<label title="How easily a frame counts as black when its breaks are found. Normal is right for clean video; loose or loosest finds breaks on tapes whose black is grey or noisy, or very short; strict or strictest stops dark scenes being taken for breaks.">Black sensitivity{blackselect("blacklevel", black)}</label>
<label title="When its breaks are found, none is taken sooner than this many minutes into an episode: raise it for shows with a long cold open before the titles. Empty: {A.FIRST_BREAK // 60}.">First break after (min)<input name="firstbreak" class="xs" value="{firstval}" placeholder="{A.FIRST_BREAK // 60}"></label>
<label title="Softens this show&#39;s episodes slightly for composite/RF TVs (less dot crawl on sharp outlines, less flicker on thin lines). The channel&#39;s setting unless chosen here; the ads in its breaks follow the channel. Takes effect on the next day built.">Composite filter{compsel}</label>
<label title="For files with several audio tracks: a language (eng, ja…) or #2 for the second track. Empty: the channel's preferred language. An episode can choose its own.">Audio<input name="audiolang" class="s" list="langs" value="{e(alang or '')}" placeholder="channel&#39;s"></label>{langdatalist()}
<div class="row" style="flex:1 1 100%;gap:10px">
<label>OP {themeselect("opid", "op", opid)}</label>
<label>plays<select name="opplace">{"".join(f'<option value="{k}"{" selected" if (opplace or "before") == k else ""}>{v}</option>' for k, v in OP_PLACES.items())}</select></label>
<label>ED {themeselect("edid", "ed", edid)}</label>
<label>plays<select name="edplace">{"".join(f'<option value="{k}"{" selected" if (edplace or "after") == k else ""}>{v}</option>' for k, v in ED_PLACES.items())}</select></label>
<a class="small" href="/fillers/op">OP/ED clips…</a></div>
<label title="How episodes whose picture is wider than 4:3 (e.g. 16:9) are fitted to the 4:3 screen; an episode can choose differently on its own page">Wider than 4:3 {wideselect(wide)}</label>
<button class="go">Save</button></form>
<p class="dim small">Changing the slot here doesn't change episodes already added (each has its own slot length).
Ad categories: which commercials its breaks play (matched against commercials' categories); -name leaves a
category out (kids, -cereal or just -beer). Empty = any commercial. They win over the plan block's, but the block's
-exclusions still apply.</p></div>
<h2>Episodes ({len(eps)})</h2>
<form method="post" action="/show/{sid}/removeeps" id="rmeps" class="row" style="margin:0 0 6px">
<button class="danger"{confirm("Remove the ticked episodes from the library? Their scheduled airings get other episodes of the show. The files are left alone.")}>Remove ticked</button>
<span class="dim small">Tick episodes in the list to remove them, scheduled or not.</span></form>
<div class="panel"><table><tr><th></th><th class="num">id</th><th>ep</th><th>title</th><th class="num">length</th><th class="num">breaks</th><th>crop</th><th>notes</th></tr>
{t or '<tr><td colspan=7 class=dim>none yet</td></tr>'}</table>
<p>{f'<form method="post" action="/show/{sid}/autogen" class="inline"><button>Find breaks ({pending} pending{f", {whole} with none found" if whole else ""})</button></form> ' if pending or whole else ''}{f'<form method="post" action="/show/{sid}/autogen" class="inline"><input type="hidden" name="redo" value="1"><button' + confirm(f"Find the breaks again for all {len(eps)} episodes? Their current segments, including hand edits, are replaced.") + '>Find breaks again for all</button></form> ' if eps else ''}<form method="post" action="/show/{sid}/autocrop" class="inline"><button>Autocrop episodes without crop</button></form>
<form method="post" action="/show/{sid}/autocrop" class="inline"><input type="hidden" name="force" value="1"><button>Redo autocrop for all</button></form></p></div>
<h2>Descriptions</h2><div class="panel row" style="align-items:center">
<span>{sum(1 for row in eps if row[0] in descs)} of {len(eps)} episodes have a description.</span>
<a class="btn" href="/show/{sid}/meta">Get descriptions from TVmaze / TMDB…</a>
<a class="btn" href="/show/{sid}/meta?what=titles">Get episode titles from TVmaze / TMDB…</a></div>
{misspanel}
<h2>Add one episode</h2><div class="panel">{_epform(sid, epfile, oneguess[0], oneguess[1], oneguess[2], "Add", True,
                                                      os.path.dirname(eps[-1][5]) if eps and eps[-1][5] else "")}
<p class="dim small">Pick a file and the season, episode and title are filled in from its name. Its slot is the
show&#39;s; breaks are found with Find breaks.</p></div>
<h2>Add episodes from a folder</h2><div class="panel"><form method="post" action="/show/{sid}/episodes" class="row">
<label>Folder on the server<input name="folder" class="l" value="{e(pick)}" required></label>
<a class="btn" href="/browse?dirs=1&back={q(f'/show/{sid}')}&dir={q(pick or '')}">Browse…</a>
<label class="cb"><input type="checkbox" name="dryrun" checked> dry run (just list what it finds)</label>
<label class="cb" title="With a dry run: cut a few samples of each file the way a build would, to make sure playout can air it. Takes about a minute per file."><input type="checkbox" name="check"> and check playout can air them (slow)</label>
<button class="go">Go</button></form>
<p class="dim small">File names are read with guessit (season, episode, title). Breaks are found later with autogen;
crop with autocrop.</p></div>
{f'<h2>Remove</h2><div class="panel"><form method="post" action="/show/{sid}/remove"><button class="danger"' + confirm("Remove this show?") + '>Remove show</button></form></div>' if not eps else ''}
{datalist("cats", categories())}{datalist("fcats", fillercats())}"""
    return layout(title, body, "library", r.msg)


def post_show(r, sid, action):
    sid = int(sid)
    url = f"/show/{sid}"
    if action == "edit":
        try:
            slot = intarg(r.f("slot"), "Slot", 1, 1440) * 60
        except SystemExit as ex:
            back(url, False, str(ex))
        try:
            opid, edid = formclip(r, "opid", "op", False), formclip(r, "edid", "ed", False)
            alang = formaudio(r)
            first = A.firstbreakval(r.f("firstbreak"))
            perslot = S.perslotval(r.f("perslot")) if "perslot" in r.form else None
            try:
                comp = L.showcomposite(r.f("composite"))
            except ValueError as ex:
                raise SystemExit(str(ex))
        except SystemExit as ex:
            back(url, False, str(ex))
        oldslot = (db("SELECT timeslotlen FROM shows WHERE id = %s", (sid,)) or [[None]])[0][0]
        opplace = r.f("opplace") if r.f("opplace") in OP_PLACES else "before"
        edplace = r.f("edplace") if r.f("edplace") in ED_PLACES else "after"
        dbx("UPDATE shows SET title = %s, timeslotlen = %s, category = %s, serial = %s, seasonlock = %s, adcats = %s, "
            "cutwide = %s, opid = %s, edid = %s, opplace = %s, edplace = %s, wide = %s, blacklevel = %s, "
            "audiolang = %s, firstbreak = %s, composite = %s, perslot = %s WHERE id = %s",
            (r.f("title").strip(), slot, normcats(r.f("category")), 1 if r.has("serial") else 0,
             1 if r.has("seasonlock") else 0, adcatsval(r.f("adcats")), 1 if r.has("cutwide") else 0,
             opid, edid, opplace, edplace, formwide(r),
             None if formblack(r) in (None, A.BLACK_DEFAULT) else formblack(r), alang, first, comp, perslot, sid))
        if oldslot and slot != oldslot:
            # its episodes at the old slot length move with it (the schedule picks episodes by slot length)
            dbx("UPDATE content SET timeslotlen = %s WHERE showid = %s AND type = 'show' AND timeslotlen = %s",
                        (slot, sid, oldslot))
        note = _locked(themewarn, sid) if opid or edid else ""
        back(url, True, "Saved." + ("\n" + note if note else ""))
    if action == "autogen":
        title = db("SELECT title FROM shows WHERE id = %s", (sid,))
        argv = ["addcontent.py", "autogen", "--show", str(sid)] + (["--redo"] if r.f("redo") else [])
        name = f"{'Find breaks again' if r.f('redo') else 'Find breaks'}: {title[0][0] if title else sid}"
        raise Redirect(f"/job/{startjob(name, argv, backurl=url)}")
    if action == "autocrop":
        argv = ["addcontent.py", "autocrop", "--show", str(sid)] + (["--force"] if r.f("force") else [])
        raise Redirect(f"/job/{startjob(f'Autocrop show {sid}', argv, backurl=url)}")
    if action == "removeeps":
        want = {int(v) for v in r.form.get("rm", []) if str(v).isdigit()}
        ids = [row[0] for row in db("SELECT id FROM content WHERE showid = %s AND type = 'show'", (sid,)) if row[0] in want]
        if not ids:
            back(url, False, "Tick the episodes to remove first.")
        back(url, True, removecontent(ids, f"{len(ids)} episode{'s' if len(ids) != 1 else ''}"))
    if action == "addep":
        path = r.f("file").strip()
        if not path or not os.path.isfile(path):
            back(url, False, f"No such file: {path}")
        if os.path.splitext(path)[1].lower() not in VIDEO_EXT:
            back(url, False, f"Not a video file: {os.path.basename(path)}")
        if db("SELECT id FROM content WHERE sourcepath = %s", (path,)):
            back(url, False, f"{os.path.basename(path)} is already in the library.")
        try:
            se = int(r.f("season")) if r.f("season").strip() else None
            ep = int(r.f("episode")) if r.f("episode").strip() else None
        except ValueError:
            back(url, False, "Season and episode are numbers (or empty).")
        title = r.f("title").strip()
        if not title:
            back(url, False, "Give it a title.")
        slot = db("SELECT timeslotlen FROM shows WHERE id = %s", (sid,))[0][0]
        length = A.gettime(path)
        if length is None:
            back(url, False, f"Can't read the length of {os.path.basename(path)} (damaged or incomplete?).")
        if length >= float(slot):
            back(url, False, f"It's {length / 60:.1f} min, longer than the show's {slot / 60:g}-minute slot.")
        warn = ""
        cid = A.addep(sid, se, ep, slot, title, path, "autogen", 0, 0, 0, 0, 0, 0)
        tag = f"S{(se or 0):02d}E{(ep or 0):02d}"
        back(url, True, f"Added {tag} {title} (#{cid}). Its breaks are found with Find breaks." + warn)
    if action == "episodes":
        slot = db("SELECT timeslotlen FROM shows WHERE id = %s", (sid,))[0][0]
        argv = ["addcontent.py", "episodes", str(sid), str(slot), r.f("folder")]
        follow = None
        if r.has("dryrun"):
            follow = ("Add these episodes", list(argv))
            argv += ["--dry-run"] + (["--check"] if r.has("check") else [])
        raise Redirect(f"/job/{startjob(f'Episodes for show {sid}', argv, backurl=url, followup=follow)}")
    if action == "remove":
        if db("SELECT COUNT(*) FROM content WHERE showid = %s", (sid,))[0][0]:
            back(url, False, "It still has episodes.")
        dbx("DELETE FROM shows WHERE id = %s", (sid,))
        back("/shows", True, f"Show #{sid} removed.")
    raise NotFound()


def page_movies(r):
    rows = db("SELECT id, title, year, timeslotlen, segments, sourcepath, cropw FROM content "
              "WHERE type = 'movie' ORDER BY title")
    t = ""
    for cid, title, year, slot, segs, path, cw in rows:
        length, _ = segsinfo(segs)
        t += (f'<tr><td><img class="thumb" loading="lazy" onerror="this.style.visibility=&quot;hidden&quot;" src="/thumb/{cid}.jpg"></td><td class="num dim">{cid}</td>'
              f'<td><a href="/item/{cid}">{e(title)}</a></td><td>{year or ""}</td><td class="num">{mins(slot)}</td>'
              f'<td class="num">{A._mmss(length) if length else "-"}</td><td>{notes(path, segs)}'
              f'{"" if cw else "<span class=tag>no crop</span>"}</td></tr>')
    pick = r.q("pick")
    body = f"""<div class="crumbs"><a href="/library">Library</a></div><h1>Movies</h1>
<div class="panel"><table><tr><th></th><th class="num">id</th><th>title</th><th>year</th><th class="num">slot</th><th class="num">length</th><th>notes</th></tr>
{t or '<tr><td colspan=7 class=dim>none</td></tr>'}</table></div>
<p><a class="btn" href="/movies/meta">Get descriptions from TMDB…</a></p>
<h2>Add a movie</h2><div class="panel"><form method="post" action="/movies/add" class="row">
<label>Title<input name="title" class="l" required></label><label>Year<input name="year" class="xs"></label>
<label>Slot (minutes)<input name="slot" class="xs" value="120" required></label>
<label>File<input name="file" class="l" value="{e(pick)}" required></label>
<a class="btn" href="/browse?back={q('/movies')}&dir={q(os.path.dirname(pick) if pick else '')}">Browse…</a>
<label>Description<input name="description" class="l"></label><button class="go">Add</button></form>
<p class="dim small">Breaks are found later with autogen (Library → Tools).</p></div>"""
    return layout("Movies", body, "library", r.msg)


def post_movie_add(r):
    try:
        slot = intarg(r.f("slot"), "Slot", 1, 1440) * 60
        year = intarg(r.f("year"), "Year", 1900, 2100, blank=None)
        path = r.f("file").strip()
        if not os.path.isfile(path):
            raise SystemExit(f"no such file on the server: {path}")
    except SystemExit as ex:
        back("/movies", False, str(ex))
    ok, out, cid = call(A.addmovie, r.f("title").strip(), year, r.f("description"), slot, path, "autogen")
    if ok:
        raise Redirect(f"/item/{cid}", "ok", f"Movie #{cid} added.")
    back("/movies", ok, out)


def post_seasons(r):
    pairs = []
    i = 0
    while r.has(f"cat{i}"):
        pairs.append((r.f(f"cat{i}"), r.f(f"weeks{i}").strip()))
        i += 1
    if r.f("newcat").strip():
        if not r.f("newweeks").strip():
            back("/fillers/commercial", False, "Give the new category's weeks too, e.g. 48-53.")
        pairs.append((r.f("newcat"), r.f("newweeks").strip()))
    errors, changed = [], 0
    with LOCK:
        have = {c.lower(): wk for c, wk in db("SELECT category, weeks FROM adwindows")}
        for cat, wk in pairs:
            key = cat.strip().lower().lstrip("-!")
            if (have.get(key) or "") == L.tidyweeks(wk):
                continue
            try:
                L.setadwindow(cat, wk or None)
                changed += 1
            except ValueError as ex:
                errors.append(f"{cat}: {ex}")
    if errors:
        back("/fillers/commercial", False, "; ".join(errors) + (f" ({changed} other change(s) saved)" if changed else ""))
    back("/fillers/commercial", True, f"{changed} seasonal categor{'ies' if changed != 1 else 'y'} saved; "
                                      "from the next day file built." if changed else "Nothing changed.")


def page_fillers(r, kind):
    if kind not in KINDS:
        raise NotFound()
    cat = r.q("category")
    rows = db("SELECT id, title, segments, category, sourcepath, cropw FROM content WHERE type = %s"
              " ORDER BY sourcepath, id", (kind,))
    wides = ({cid: w for cid, w in db("SELECT id, wide FROM content WHERE type = 'musicvideo'")}
             if kind == "musicvideo" else {})
    slots = ({cid: s for cid, s in db("SELECT id, timeslotlen FROM content WHERE type = 'infomercial'")}
             if kind == "infomercial" else {})
    if cat:
        rows = [row for row in rows if L.hascat(row[3], cat)]
    t, total = "", 0
    for cid, title, segs, c, path, cw in rows:
        length, _ = segsinfo(segs)
        total += length or 0
        playable = bool(length) and segs != "autogen"
        name = title or os.path.basename(path or "")
        play = (f'<button type="button" class="small" data-name="{e(name)}" onclick="pv({cid}, this)">▶</button>'
                if playable else "")
        t += (f'<tr id="r{cid}"><td><a href="/item/{cid}"><img class="thumb" loading="lazy" onerror="this.style.visibility=&quot;hidden&quot;" src="/thumb/{cid}.jpg"></a></td>'
              f'<td class="num dim">{cid}</td><td><a href="/item/{cid}">{e(name)}</a>'
              f'<div class="dim small">{e(os.path.basename(path or ""))}</div></td>'
              f'<td class="num">{A._mmss(length) if length else "-"}'
              + (f'<div class="dim small">{(slots.get(cid) or 0) // 60}-min slot</div>' if kind == "infomercial" else "")
              + f' {play}</td>'
              + (f'<td><input class="s catedit" list="fcats" data-id="{cid}" value="{e(c)}" placeholder="none"'
                 f' data-was="{e(c)}"><span class="saved dim small"></span></td>' if kind in ("commercial", "musicvideo")
                 else f'<td>{chip(c)}</td>')
              + (f'<td>{wideedit(cid, wides.get(cid))}</td>' if kind == "musicvideo" else "")
              + f'<td>{notes(path, segs)}'
              f'{"" if cw else "<span class=tag>no crop</span>"}</td></tr>')
    if kind in ("op", "ed"):
        users = {}
        for sid, title, cid in db(f"SELECT id, title, {kind}id FROM shows WHERE {kind}id IS NOT NULL AND {kind}id <> 0"):
            users.setdefault(cid, []).append(f'<a href="/show/{sid}">{e(title)}</a>')
        n = {cid: k for cid, k in db(f"SELECT {kind}id, COUNT(*) FROM content WHERE {kind}id IS NOT NULL AND {kind}id <> 0 "
                                     f"GROUP BY {kind}id")}
        for cid in n:
            users.setdefault(cid, []).append(f"{n[cid]} episode{'s' if n[cid] != 1 else ''}/movie{'s' if n[cid] != 1 else ''}")
        t = re.sub(r'<tr id="r(\d+)">(.*?)</tr>',
                   lambda m: m.group(0)[:-5] + f'<td class="small">{", ".join(users.get(int(m.group(1)), [])) or "<span class=dim>not used</span>"}</td></tr>',
                   t, flags=re.S)
    cats = fillercats() if kind == "commercial" else musiccats() if kind == "musicvideo" else []
    filt = (f"<p><a class='btn' href='/fillers/{kind}'>all</a> " + "".join(
        f'<a class="btn" href="/fillers/{kind}?category={q(c)}">{e(c)}</a> ' for c in cats) + "</p>") if cats else ""
    pick = "" if r.q("folderpick") else r.q("pick")
    body = f"""<div class="crumbs"><a href="/library">Library</a></div><h1>{KINDS[kind]}</h1>{filt}
<p class="dim">{len(rows)} clip{'s' if len(rows) != 1 else ''}, {A._mmss(total)} in total.
{'<a href="/splitcoms">Split a compilation into commercials…</a>' if kind == 'commercial' else ''}</p>
{'<p class="dim small">Played by dark plan blocks (category <i>dark</i>: the channel goes off the air). A sign-off plays at the start of the block, a sign-on ends it just before the next programme. Each block uses the one picked on the plan page, or the first one here.</p>' if kind in ('signoff', 'signon') else ''}
{'<p class="dim small">Give a clip to a show on the show&#39;s page; an episode or movie can use another one (or none) on its own page. Set the segments to the part of the file to play, e.g. the opening of episode 1.</p>' if kind in ('op', 'ed') else ''}
<div class="panel"><table><tr><th></th><th class="num">id</th><th>title / file</th><th class="num">length</th><th>category</th>{'<th>wider than 4:3</th>' if kind == 'musicvideo' else ''}<th>notes</th>{'<th>used by</th>' if kind in ('op', 'ed') else ''}</tr>
{t or '<tr><td colspan=6 class=dim>none</td></tr>'}</table></div>
{adcatpanel() if kind == 'commercial' else ''}{seasonpanel() if kind == 'commercial' else ''}
<h2>Add one</h2><div class="panel"><form method="post" action="/fillers/{kind}/add" class="row">
<label>File<input name="file" class="l" value="{e(pick)}" required></label>
<a class="btn" href="/browse?back={q('/fillers/' + kind)}&dir={q(os.path.dirname(pick) if pick else '')}">Browse…</a>
<label>Title<input name="title" class="m"{' placeholder="e.g. Littl Bits opening"' if kind in ('op', 'ed') else ' placeholder="e.g. WXYZ 1985 sign-off"' if kind in ('signoff', 'signon') else ' placeholder="Artist - Title (default: from its tags or name)"' if kind == 'musicvideo' else ''}></label>
<label>Segments<input name="segments" class="m" placeholder="whole file"></label>
{'<label>Category<input name="category" class="s" list="fcats"></label>' if kind in ('commercial', 'musicvideo') else ''}
{'<label>Slot (minutes)<input name="slot" class="xs" placeholder="auto"></label><label>Description<input name="description" class="l"></label>' if kind == 'infomercial' else ''}
<button class="go">Add</button></form>
{'<p class="dim small">The slot defaults to its length rounded up to the next half hour. Plan blocks with the category <b>infomercials</b> schedule them, like movies: each one once before any repeat. An infomercial plays straight through: no breaks inside it, only the usual one at the end of its slot.</p>' if kind == 'infomercial' else ''}{MUSICHELP if kind == 'musicvideo' else ''}</div>{infobulk(r) if kind == 'infomercial' else ''}{musicwide(r, cat, len(rows)) if kind == 'musicvideo' and rows else ''}{musicbulk(r) if kind == 'musicvideo' else ''}{datalist("fcats", cats)}
{CATEDIT_JS.replace("/fillers/commercial/category", f"/fillers/{kind}/category") if kind in ('commercial', 'musicvideo') else ''}{WIDEEDIT_JS if kind == 'musicvideo' else ''}{FLOATPLAYER}"""
    return layout(KINDS[kind], body, "library", r.msg)


# A small player in the corner of the window: ▶ on a row plays that clip as
# it'll air (its segments, crop and widescreen setting) without scrolling the
# page. The preview is made the first time (a few seconds), then kept.
FLOATPLAYER = """<div id="pvbox" style="display:none;position:fixed;right:16px;bottom:16px;z-index:50;width:400px;max-width:calc(100vw - 32px);
background:var(--panel,#1b1b1b);border:1px solid var(--line,#444);border-radius:8px;padding:6px;box-shadow:0 6px 24px rgba(0,0,0,.5)">
<div class="row" style="justify-content:space-between;align-items:center;margin-bottom:4px">
<span id="pvlabel" class="small"></span><button type="button" class="small" onclick="pvclose()" title="close">✕</button></div>
<video id="pv" controls preload="none" style="width:100%;display:block;background:#000"></video></div>
<script>
function pv(id, btn){
  const v = document.getElementById('pv'), lab = document.getElementById('pvlabel');
  document.getElementById('pvbox').style.display = '';
  const name = (btn && btn.dataset.name) || ('#' + id);
  lab.textContent = name + ' (making the preview…)';
  v.oncanplay = function(){ lab.textContent = name; };
  v.onerror = function(){ lab.textContent = name + ': no preview (file missing?)'; };
  document.querySelectorAll('tr.playing').forEach(r => r.classList.remove('playing'));
  const row = document.getElementById('r' + id); if (row) row.classList.add('playing');
  v.src = '/preview/' + id + '/all/0.mp4'; v.play().catch(function(){});
}
function pvclose(){
  const v = document.getElementById('pv'); v.pause(); v.removeAttribute('src'); v.load();
  document.getElementById('pvbox').style.display = 'none';
  document.querySelectorAll('tr.playing').forEach(r => r.classList.remove('playing'));
}
</script>"""


# Commercials list: each category box saves on its own when you leave it (or
# press Enter), without reloading, so you keep your place in a long list.
CATEDIT_JS = """<script>
document.querySelectorAll('input.catedit').forEach(function (inp) {
  var note = inp.nextElementSibling;
  function save() {
    if (inp.value === inp.dataset.was) return;
    note.textContent = ' saving…';
    fetch('/fillers/commercial/category', {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: 'id=' + encodeURIComponent(inp.dataset.id) + '&category=' + encodeURIComponent(inp.value)})
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { note.textContent = ' ' + (d.error || 'not saved'); note.className = 'saved bad small'; return; }
        inp.value = inp.dataset.was = d.category; note.textContent = ' ✓ saved'; note.className = 'saved dim small';
        setTimeout(function () { if (note.textContent === ' ✓ saved') note.textContent = ''; }, 2500);
      })
      .catch(function () { note.textContent = ' not saved (connection)'; note.className = 'saved bad small'; });
  }
  inp.addEventListener('change', save);
  inp.addEventListener('keydown', function (ev) { if (ev.key === 'Enter') { ev.preventDefault(); inp.blur(); } });
});
</script>"""


def infobulk(r):
    pick = (r.q("pick") or "") if r.q("folderpick") else ""
    return f"""<h2>Add a folder of them</h2><div class="panel"><form method="post" action="/infomercials/bulk" class="row">
<label>Folder on the server<input name="folder" class="l" value="{e(pick)}" required></label>
<a class="btn" href="/browse?dirs=1&back={q('/fillers/infomercial?folderpick=1')}&dir={q(pick)}">Browse…</a>
<label class="cb"><input type="checkbox" name="recursive"> subfolders too</label>
<label class="cb"><input type="checkbox" name="dryrun" checked> dry run (just list what it finds)</label>
<label class="cb" title="With a dry run: cut a few samples of each file the way a build would, to make sure playout can air it. Takes about a minute per file."><input type="checkbox" name="check"> and check playout can air them (slow)</label>
<button class="go">Go</button></form>
<p class="dim small">Every video file becomes an infomercial titled from its file name (rename any on its page), its slot
its length rounded up to the next half hour. Files already in the library are skipped.</p></div>"""


MUSICHELP = """<p class="dim small">Plan blocks with the category <b>music</b> play them (<b>music:80s</b>: only those in
category 80s), packed into half hours: videos back to back, then the commercial break at the end of each half hour.
Each half hour's videos are picked when its day file is built: the ones that have gone longest without airing on the
channel first, so every one plays before any repeats. A video plays whole, or the segments set on its page.</p>"""


def wideedit(cid, current):
    """A music video's 'wider than 4:3' picker for its row in the list."""
    opts = [("", f"default ({L.WIDE_DEFAULT})")] + [(k, k if k != "centercut" else "centre cut") for k in L.WIDE_MODES]
    return (f'<select class="wideedit small" data-id="{cid}" data-was="{e(current or "")}" title="If the picture is wider '
            f'than 4:3 (e.g. 16:9)">' + "".join(f'<option value="{k}"{" selected" if (current or "") == k else ""}>'
                                                f'{e(v)}</option>' for k, v in opts)
            + '</select><span class="saved dim small"></span>')


WIDEEDIT_JS = """<script>
document.querySelectorAll('select.wideedit').forEach(function (sel) {
  var note = sel.nextElementSibling;
  sel.addEventListener('change', function () {
    note.textContent = ' saving…';
    fetch('/fillers/musicvideo/wide', {method: 'POST', headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: 'id=' + encodeURIComponent(sel.dataset.id) + '&wide=' + encodeURIComponent(sel.value)})
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { note.textContent = ' ' + (d.error || 'not saved'); note.className = 'saved bad small'; sel.value = sel.dataset.was; return; }
        sel.dataset.was = sel.value; note.textContent = ' ✓'; note.className = 'saved dim small';
        setTimeout(function () { if (note.textContent === ' ✓') note.textContent = ''; }, 2500);
      })
      .catch(function () { note.textContent = ' not saved (connection)'; note.className = 'saved bad small'; sel.value = sel.dataset.was; });
  });
});
</script>"""


def musicwide(r, cat, n):
    """Set 'wider than 4:3' for every music video on the page (all, or the category shown)."""
    which = f"the {n} music video{'s' if n != 1 else ''} in {cat}" if cat else f"all {n} music videos"
    opts = "".join(f'<option value="{k}">{e(v)}</option>' for k, v in L.WIDE_MODES.items())
    return f"""<h2>Wider than 4:3</h2><div class="panel"><form method="post" action="/fillers/musicvideo/widebulk" class="row">
<input type="hidden" name="category" value="{e(cat or '')}">
<label>Set {e(which)} to <select name="wide">{opts}<option value="default">the default ({L.WIDE_DEFAULT})</option></select></label>
<button{confirm(f"Set how {which} are fitted when wider than 4:3? Their own settings are replaced.")}>Set</button></form>
<p class="dim small">How a picture wider than 4:3 (e.g. 16:9) is fitted to the screen. Pick a category above first to
set just those; each video can still be changed in its row or on its page. A video that's 4:3 (or cropped to 4:3)
isn't affected. It takes effect from the next day file built.</p></div>"""


def post_musicwide(r):
    try:
        cid = int(r.f("id"))
    except ValueError:
        raise JSONReply({"ok": False, "error": "which music video?"})
    w = r.f("wide")
    if w and w not in L.WIDE_MODES:
        raise JSONReply({"ok": False, "error": f"no such setting: {w}"})
    if not db("SELECT id FROM content WHERE id = %s AND type = 'musicvideo'", (cid,)):
        raise JSONReply({"ok": False, "error": f"no music video #{cid}"})
    L.dbexec("UPDATE content SET wide = %s WHERE id = %s", (w or None, cid))
    raise JSONReply({"ok": True, "wide": w})


def post_musicwidebulk(r):
    cat = r.f("category").strip()
    ok, out, _ = call(A.setwidemany, r.f("wide"), "musicvideo", cat or None)
    back("/fillers/musicvideo" + (f"?category={q(cat)}" if cat else ""), ok, out.strip().splitlines()[-1] if out.strip() else "")


def musicbulk(r):
    pick = (r.q("pick") or "") if r.q("folderpick") else ""
    nocrop, total = db("SELECT SUM(CASE WHEN cropw IS NULL OR cropw = 0 THEN 1 ELSE 0 END), COUNT(*) FROM content "
                       "WHERE type = 'musicvideo'")[0]
    nocrop, total = int(nocrop or 0), int(total or 0)
    crop = (f"""<h2>Crop</h2><div class="panel"><form method="post" action="/tools" class="row">
<button name="tool" value="autocrop-music"{'' if nocrop else ' disabled'}>Autocrop music videos without crop ({nocrop})</button>
<button name="tool" value="autocrop-music-all"{confirm(f"Detect the crop again for all {total} music videos? Crops set by hand are replaced.")}>Redo autocrop for all</button>
</form><p class="dim small">Finds the black borders of each music video and crops them; only music videos are
touched. Any it isn't sure about are left as they are: set those on their own pages. Runs in the background.</p></div>"""
            if total else "")
    return crop + f"""<h2>Add a folder of them</h2><div class="panel"><form method="post" action="/musicvideos/bulk" class="row">
<label>Folder on the server<input name="folder" class="l" value="{e(pick)}" required></label>
<a class="btn" href="/browse?dirs=1&back={q('/fillers/musicvideo?folderpick=1')}&dir={q(pick)}">Browse…</a>
<label>Categories<input name="category" class="s" list="fcats" placeholder="e.g. 80s, rock"></label>
<label class="cb"><input type="checkbox" name="recursive"> subfolders too</label>
<label class="cb"><input type="checkbox" name="dryrun" checked> dry run (just list what it finds)</label>
<label class="cb" title="With a dry run: cut a few samples of each file the way a build would, to make sure playout can air it. Takes about a minute per file."><input type="checkbox" name="check"> and check playout can air them (slow)</label>
<button class="go">Go</button></form>
<p class="dim small">Every video file becomes a music video titled <i>Artist - Title</i>, from its tags if it has them,
else from its file name (fix any on its page). Files already in the library are skipped.</p></div>"""


def post_musicbulk(r):
    folder = r.f("folder").strip()
    if not os.path.isdir(folder):
        back("/fillers/musicvideo", False, f"no such folder on the server: {folder}")
    cats = normcats(r.f("category"))
    argv = (["addcontent.py", "musicvideos", folder] + (["--recursive"] if r.has("recursive") else [])
            + (["--category", cats] if cats else []))
    follow = ("Add these music videos", argv) if r.has("dryrun") else None
    jid = startjob(f"{'Look for' if follow else 'Add'} music videos: {os.path.basename(folder.rstrip('/')) or folder}",
                   argv + (["--dry-run"] + (["--check"] if r.has("check") else []) if follow else []),
                   backurl="/fillers/musicvideo", followup=follow)
    raise Redirect(f"/job/{jid}")


def post_infobulk(r):
    folder = r.f("folder").strip()
    if not os.path.isdir(folder):
        back("/fillers/infomercial", False, f"no such folder on the server: {folder}")
    argv = ["addcontent.py", "infomercials", folder] + (["--recursive"] if r.has("recursive") else [])
    follow = ("Add these infomercials", argv) if r.has("dryrun") else None
    jid = startjob(f"{'Look for' if follow else 'Add'} infomercials: {os.path.basename(folder.rstrip('/')) or folder}",
                   argv + (["--dry-run"] + (["--check"] if r.has("check") else []) if follow else []),
                   backurl="/fillers/infomercial", followup=follow)
    raise Redirect(f"/job/{jid}")


def post_filler_category(r, kind):
    if kind not in ("commercial", "musicvideo"):
        raise NotFound()
    noun = "music video" if kind == "musicvideo" else "commercial"
    try:
        cid = int(r.f("id"))
    except ValueError:
        raise JSONReply({"ok": False, "error": f"which {noun}?"})
    if not db("SELECT id FROM content WHERE id = %s AND type = %s", (cid, kind)):
        raise JSONReply({"ok": False, "error": f"no {noun} #{cid}"})
    cats = normcats(r.f("category"))
    dbx("UPDATE content SET category = %s WHERE id = %s", (cats, cid))
    raise JSONReply({"ok": True, "category": cats or ""})


def post_filler_add(r, kind):
    if kind not in KINDS:
        raise NotFound()
    url = f"/fillers/{kind}"
    path = r.f("file").strip()
    if not os.path.isfile(path):
        back(url, False, f"no such file on the server: {path}")
    segs = r.f("segments").strip() or None
    if segs:
        err = checksegs(segs)
        if err:
            back(url, False, err)

    def add():
        if kind == "infomercial":
            if not r.f("title").strip():
                raise SystemExit("give it a title (it's shown in the guide)")
            slot = intarg(r.f("slot"), "Slot", 1, 1440, blank=None)
            return A.addinfomercial(r.f("title").strip(), path, slot, segs, r.f("description").strip())
        if kind == "musicvideo":
            return A.addmusicvideo(path, normcats(r.f("category")), r.f("title").strip() or None, segments=segs)
        return A.addfiller(kind, path, segs, normcats(r.f("category")) if kind == "commercial" else None,
                           title=r.f("title").strip() or None)
    ok, out, cid = call(add)
    if ok:
        raise Redirect(f"/item/{cid}", "ok", (out + "\n" if out else "") + f"Added #{cid}.")
    back(url, ok, out)


def adcatpanel():
    """The commercial categories: how many commercials are in each, and which
    shows, movies and plan blocks play them; plus ad categories asked for that
    no commercial has."""
    counts = {}
    for (text,) in db("SELECT category FROM content WHERE type = 'commercial'"):
        for c in L.catset(text):
            counts[c] = counts.get(c, 0) + 1
    users, kept = {}, {}

    def note(text, link):
        want, never = L.adtags(text)
        for c in want:
            users.setdefault(c, []).append(link)
        for c in never:
            kept.setdefault(c, []).append(link)
    for sid, title, ads in db("SELECT id, title, adcats FROM shows WHERE adcats IS NOT NULL AND adcats <> ''"):
        note(ads, f'<a href="/show/{sid}">{e(title)}</a>')
    for cid, title, ads in db("SELECT id, title, adcats FROM content WHERE type = 'movie' "
                              "AND adcats IS NOT NULL AND adcats <> ''"):
        note(ads, f'<a href="/item/{cid}">{e(title)}</a>')
    for bid, ch, ads in db("SELECT id, channel, adcats FROM plan WHERE adcats IS NOT NULL AND adcats <> ''"):
        note(ads, f'<a href="/plan/{ch}#b{bid}">ch {ch} block #{bid}</a>')
    names = sorted(set(counts) | set(users) | set(kept))
    if not names:
        return ""
    rows = "".join(
        f'<tr><td>{chip(c)}</td><td class="num">{counts.get(c, 0) or "<span class=bad>0</span>"}</td>'
        f'<td class="small">{", ".join(users.get(c, [])) or "<span class=dim>-</span>"}</td>'
        f'<td class="small">{", ".join(kept.get(c, [])) or "<span class=dim>-</span>"}</td></tr>'
        for c in names)
    untagged = db("SELECT COUNT(*) FROM content WHERE type = 'commercial' AND (category IS NULL OR category = '')")[0][0]
    return f"""<h2>Categories</h2><div class="panel">
<table style="width:auto"><tr><th>category</th><th class="num">commercials</th><th>played by</th><th>kept out of</th></tr>{rows}</table>
<p class="dim small">A show, movie or plan block with ad categories plays only commercials in them, repeating
them when there aren't enough to fill a break (a show's own ad categories win over its block's). Everything
without ad categories plays any commercial. "Kept out of": ad categories like -beer, which leave that category out
(a block's exclusions apply to every show in it). An ad category with 0 commercials plays any commercial until some are
tagged. {untagged} commercial{'s have' if untagged != 1 else ' has'} no category: they only air where any
commercial can.</p></div>"""


def checksegs(segs):
    if segs.strip() == "autogen":
        return None
    try:
        for p in segs.split(";"):
            if p.strip():
                a, b = p.split("-")
                if L.tstofloat(b) <= L.tstofloat(a):
                    return f"segment {p.strip()}: the end must be after the start"
    except (ValueError, IndexError):
        return f"bad segments {segs!r}: expected start-end;start-end (seconds or HH:MM:SS.mmm), or autogen"
    return None


ITEMCOLS = ("id, type, showid, seasonid, episodeid, timeslotlen, title, description, year, sourcepath, segments, "
            "category, oset, cropw, croph, cropx, cropy, adcats, opid, edid, wide, audiolang, loudness, gainadj")


ADHELP = ("Ad categories: which commercials its breaks play (matched against commercials' categories); "
          "-name leaves a category out, e.g. kids, -cereal or just -beer. Empty = any commercial.")


def adcatsval(text):
    """An ad categories field as stored: 'Kids, !Beer' -> 'kids, -beer', or None."""
    return L.catlist(text) or None


def getitem(cid):
    rows = db(f"SELECT {ITEMCOLS} FROM content WHERE id = %s", (int(cid),))
    if not rows:
        raise NotFound()
    return dict(zip([c.strip() for c in ITEMCOLS.split(",")], rows[0]))


def page_item(r, cid):
    it = getitem(cid)
    t = it["type"]
    length, breaks = segsinfo(it["segments"])
    scheduled = db("SELECT COUNT(*) FROM schedule WHERE contentid = %s", (it["id"],))[0][0]
    if t == "show":
        show = db("SELECT title FROM shows WHERE id = %s", (it["showid"],))
        crumbs = (f'<a href="/library">Library</a> / <a href="/shows">Shows</a> / '
                  f'<a href="/show/{it["showid"]}">{e(show[0][0] if show else "?")}</a>')
        heading = f"S{(it['seasonid'] or 0):02d}E{(it['episodeid'] or 0):02d} {e(it['title'])}"
    elif t == "movie":
        crumbs = '<a href="/library">Library</a> / <a href="/movies">Movies</a>'
        heading = e(it["title"])
    else:
        crumbs = f'<a href="/library">Library</a> / <a href="/fillers/{t}">{KINDS.get(t, t)}</a>'
        heading = e(it["title"] or os.path.basename(it["sourcepath"] or ""))
    f = []
    if t == "show":
        f += [f'<label>Season<input name="seasonid" class="xs" value="{e(it["seasonid"])}"></label>',
              f'<label>Episode<input name="episodeid" class="xs" value="{e(it["episodeid"])}"></label>']
    f.append(f'<label>Title<input name="title" class="l" value="{e(it["title"])}"></label>')
    if t in ("movie", "musicvideo"):
        f.append(f'<label>Year<input name="year" class="xs" value="{e(it["year"])}"></label>')
    if t in ("show", "movie", "infomercial"):
        f.append(f'<label style="flex:1 1 100%">Description (shown in the guide)'
                 f'<textarea name="description" rows="3" style="width:100%">{e(it["description"])}</textarea></label>')
    if t in ("show", "movie", "infomercial"):
        f.append(f'<label>Slot (minutes)<input name="slot" class="xs" value="{(it["timeslotlen"] or 0) // 60}"></label>')
    if t in ("commercial", "movie", "musicvideo"):
        f.append(f'<label>Categories<input name="category" class="m" list="fcats" value="{e(it["category"])}" '
                 f'placeholder="{"e.g. 80s, rock" if t == "musicvideo" else "e.g. kids, toys"}"></label>')
    if t == "show":
        sw = db("SELECT wide FROM shows WHERE id = %s", (it["showid"],))
        sw = sw[0][0] if sw and sw[0][0] in L.WIDE_MODES else L.WIDE_DEFAULT
        inherit = "the show's (" + sw + ")"
        f.append(f'<label title="If the picture is wider than 4:3 (e.g. 16:9)">Wider than 4:3 '
                 f'{wideselect(it["wide"], inherit)}</label>')
    else:
        f.append(f'<label title="If the picture is wider than 4:3 (e.g. 16:9)">Wider than 4:3 {wideselect(it["wide"])}</label>')
    showlang = None
    if t == "show":
        sl = db("SELECT audiolang FROM shows WHERE id = %s", (it["showid"],))
        showlang = sl[0][0] if sl else None
    aph = (f"show&#39;s ({e(L.describeaudio(showlang))})" if showlang else
           "show&#39;s / channel&#39;s" if t == "show" else "channel&#39;s")
    gaval = f"{it['gainadj']:+g}" if it["gainadj"] else ""
    f.append(f'<label title="Loudness adjustment in dB, on top of the normalizing (e.g. -3 if this still plays too loud)">'
             f'Loudness ±dB<input name="gainadj" class="xs" value="{gaval}" placeholder="0"></label>')
    f.append(f'<label title="For files with several audio tracks: a language (eng, ja…) or #2 for the second track">'
             f'Audio<input name="audiolang" class="s" list="langs" value="{e(it["audiolang"] or "")}" '
             f'placeholder="{aph}"></label>')
    if t in ("show", "movie"):
        inherit = None
        if t == "show":
            sh = db("SELECT opid, edid FROM shows WHERE id = %s", (it["showid"],))
            sop, sed = sh[0] if sh else (None, None)
            lab = lambda cid: f"the show's ({'#' + str(cid) if cid else 'none'})"
            f.append(f'<label>OP {themeselect("opid", "op", it["opid"], lab(sop))}</label>')
            f.append(f'<label>ED {themeselect("edid", "ed", it["edid"], lab(sed))}</label>')
        else:
            f.append(f'<label>OP {themeselect("opid", "op", it["opid"])}</label>')
            f.append(f'<label>ED {themeselect("edid", "ed", it["edid"])}</label>')
    if t == "movie":
        f.append(f'<label>Ad categories<input name="adcats" class="m" list="fcats" value="{e(it["adcats"])}" '
                 f'placeholder="any, or e.g. kids, -beer" title="{e(ADHELP)}"></label>')
    f.append(f'<label style="flex:1 1 100%">File<input name="sourcepath" class="xl" value="{e(it["sourcepath"])}"></label>')
    findbreaks = ""
    if t in ("show", "movie", "infomercial"):
        has = (it["segments"] or "").strip() not in ("", "autogen")
        warn = confirm("Find the breaks again? Its current segments, including hand edits, are replaced.") if has else ""
        sb = db("SELECT s.blacklevel FROM content c JOIN shows s ON s.id = c.showid WHERE c.id = %s AND c.type = 'show'",
                (it["id"],))
        showlv = sb[0][0] if sb and sb[0][0] in A.BLACK_LEVELS else A.BLACK_DEFAULT
        deflabel = f"black: {'show' if t == 'show' else 'default'} ({A.BLACK_LEVELS[showlv][0]})"
        findbreaks = (f'<form method="post" action="/item/{it["id"]}/autogen" class="inline" '
                      f'title="How easily a frame counts as black, this time only">'
                      f'{blackselect("black", None, deflabel)}'
                      f'<button{warn}>{"Find breaks again" if has else "Find breaks"}</button></form>')
    f.append(f'<label style="flex:1 1 100%">Segments (start-end;start-end, or autogen)'
             f'<textarea name="segments" rows="2" style="width:100%">{e(it["segments"])}</textarea></label>')
    f.append(f'<label>Time offset (s)<input name="oset" class="xs" value="{e(it["oset"] or 0)}"></label>')
    for k in ("cropw", "croph", "cropx", "cropy"):
        f.append(f'<label>{k}<input name="{k}" class="xs" value="{e(it[k] or 0)}"></label>')
    info = (f"{A._mmss(length)} running time" if length else "running time unknown") + \
           (f", {breaks} break{'s' if breaks != 1 else ''}" if breaks else "") + \
           (f", in the schedule {scheduled} time{'s' if scheduled != 1 else ''}" if scheduled else ", not in the schedule")
    stamp = int(time.time())
    body = f"""<div class="crumbs">{crumbs}</div><h1>{heading} <span class="dim small">#{it['id']} {e(t)}</span></h1>
<p class="dim">{info} {notes(it['sourcepath'], it['segments'])}</p>
<div style="display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start">
<div><img class="preview" width="480" src="/thumb/{it['id']}.jpg?box=1&v={stamp}" alt="preview">
<div class="dim small">A frame 40% into the first segment. The yellow box is the crop (the picture airs scaled to 4:3).</div>
<form method="post" action="/item/{it['id']}/autocrop" class="inline"><button>Detect crop</button></form>
{findbreaks}
{f'<a class="btn" href="/item/{it["id"]}/meta">Get description from TMDB…</a>' if t == "movie" else ''}</div>
<div class="panel" style="flex:1;min-width:380px"><form method="post" action="/item/{it['id']}/edit" class="row">{''.join(f)}
<button class="go">Save</button></form>
<p class="dim small">Crop 0×0 means no crop. Times in segments are seconds (12.5) or HH:MM:SS.mmm.</p></div></div>
{previewpanel(it)}
{audiotracks(it["sourcepath"], it["audiolang"] or showlang) if it["sourcepath"] and os.path.isfile(it["sourcepath"]) else ""}{langdatalist()}
{loudpanel(it)}
<h2>Remove</h2><div class="panel">
{(f'<p class="dim">It&#39;s in the schedule ({scheduled} airing{"s" if scheduled != 1 else ""}). Removing it gives each airing '
   + ('another episode of the show (the one scheduled least).' if t == "show" else 'up: that time gets filler.') + '</p>') if scheduled else ''}
<form method="post" action="/item/{it["id"]}/remove"><button class="danger"{confirm(("Remove this from the library? Its " + str(scheduled) + " scheduled airing(s) get " + ("another episode." if t == "show" else "filler.") if scheduled else "Remove this from the library?") + " The file itself is left alone.")}>Remove from the library</button></form>
</div>{datalist("fcats", musiccats() if t == "musicvideo" else fillercats())}"""
    return layout(it["title"] or f"#{it['id']}", body, "library", r.msg)


class JSONReply(Exception):
    def __init__(self, data):
        self.data = data


def post_item(r, cid, action):
    it = getitem(cid)
    url = f"/item/{it['id']}"
    if action == "autogen":
        if it["type"] not in ("show", "movie", "infomercial"):
            back(url, False, "Breaks are found for episodes, movies and infomercials.")
        name = it["title"] or os.path.basename(it["sourcepath"] or "")
        lv = formblack(r, "black")
        argv = ["addcontent.py", "autogen", "--id", str(it["id"])] + (["--black", str(lv)] if lv else [])
        label = f"Find breaks: {name}" + (f" (black {lv} {A.BLACK_LEVELS[lv][0]})" if lv else "")
        raise Redirect(f"/job/{startjob(label, argv, backurl=url)}")
    if action == "split":
        if it["type"] not in ("commercial", "bumper"):
            raise JSONReply({"ok": False, "error": "only commercials and bumpers can be split"})
        try:
            at = previewtime(it, r.f("key"), float(r.f("t")))
            keepsegs, newsegs, newid = splititem(it, at)
        except ValueError:
            raise JSONReply({"ok": False, "error": "bad playhead position"})
        except SystemExit as ex:
            raise JSONReply({"ok": False, "error": str(ex)})
        msg = (f"Split at {fmtts(at, True)}: this one is now {keepsegs}; the rest is new {it['type']} #{newid} "
               f"({newsegs}).")
        raise JSONReply({"ok": True, "url": f"/item/{it['id']}?m={flash('ok', msg)}#preview", "newid": newid})
    if action == "nudge":
        try:
            delta = float(r.f("delta"))
            if not -60 <= delta <= 60:
                raise ValueError
            segs = nudge(it, r.f("edge"), delta)
        except ValueError:
            raise JSONReply({"ok": False, "error": "bad nudge"})
        except SystemExit as ex:
            raise JSONReply({"ok": False, "error": str(ex)})
        dbx("UPDATE content SET segments = %s WHERE id = %s", (segs, it["id"]))
        it["segments"] = segs
        raise JSONReply({"ok": True, "segments": segs, "panel": previewinner(it)})
    if action == "autocrop":
        jid = startjob(f"Autocrop #{it['id']}", ["addcontent.py", "autocrop", "--id", str(it["id"]), "--force"],
                       backurl=url)
        raise Redirect(f"/job/{jid}")
    if action == "remove":
        dest = f"/show/{it['showid']}" if it["type"] == "show" else "/movies" if it["type"] == "movie" else f"/fillers/{it['type']}"
        back(dest, True, removecontent([it["id"]], f"#{it['id']}"))
    if action != "edit":
        raise NotFound()
    try:
        sets = {"title": r.f("title").strip() or None, "sourcepath": r.f("sourcepath").strip(),
                "segments": " ".join(r.f("segments").split()) or "autogen"}
        err = checksegs(sets["segments"])
        if err:
            raise SystemExit(err)
        try:
            sets["oset"] = float(r.f("oset") or 0)
        except ValueError:
            raise SystemExit("time offset must be a number of seconds")
        for k in ("cropw", "croph", "cropx", "cropy"):
            sets[k] = intarg(r.f(k), k, 0, 10000, blank=0)
        if bool(sets["cropw"]) != bool(sets["croph"]):
            raise SystemExit("set both cropw and croph, or neither")
        if it["type"] == "show":
            sets["seasonid"] = intarg(r.f("seasonid"), "Season", 0, 999, blank=None)
            sets["episodeid"] = intarg(r.f("episodeid"), "Episode", 0, 9999, blank=None)
        if it["type"] in ("show", "movie", "infomercial"):
            sets["timeslotlen"] = intarg(r.f("slot"), "Slot", 1, 1440) * 60
        if it["type"] in ("movie", "musicvideo"):
            sets["year"] = intarg(r.f("year"), "Year", 1900, 2100, blank=None)
        if it["type"] in ("show", "movie", "infomercial"):
            sets["description"] = r.f("description").strip() or None
        if it["type"] in ("commercial", "movie", "musicvideo"):
            sets["category"] = normcats(r.f("category"))
        if it["type"] == "movie":
            sets["adcats"] = adcatsval(r.f("adcats"))
        sets["wide"] = formwide(r)
        sets["audiolang"] = formaudio(r)
        ga = r.f("gainadj").strip().lower().replace("db", "")
        try:
            sets["gainadj"] = None if ga in ("", "0", "+0") else round(float(ga), 1)
        except ValueError:
            raise SystemExit("Loudness ±dB is a number, e.g. -3 or 2.5")
        if sets["gainadj"] is not None and not -20 <= sets["gainadj"] <= 20:
            raise SystemExit("Loudness ±dB is between -20 and 20")
        if it["type"] in ("show", "movie"):
            sets["opid"] = formclip(r, "opid", "op", it["type"] == "show")
            sets["edid"] = formclip(r, "edid", "ed", it["type"] == "show")
    except SystemExit as ex:
        back(url, False, str(ex))
    note = "" if os.path.isfile(sets["sourcepath"]) else "\nnote: that file isn't on the server"
    dbx("UPDATE content SET " + ", ".join(f"{k} = %s" for k in sets) + " WHERE id = %s", (*sets.values(), it["id"]))
    if it["type"] in ("show", "movie"):
        tw = _locked(themewarn, None, it["id"])
        note += ("\n" + tw) if tw else ""
    back(url, True, "Saved." + note)


# ---------------------------------------------------------------------------
# Preview frames
# ---------------------------------------------------------------------------
def thumb(cid, box):
    it = getitem(cid)
    path = it["sourcepath"]
    if not path or not os.path.isfile(path):
        return None
    try:
        first = (it["segments"] or "").split(";")[0]
        a, b = (L.tstofloat(v) for v in first.split("-"))
        at = a + 0.4 * (b - a)
    except (ValueError, IndexError):
        at = 60.0
    at = max(0.0, at + float(it["oset"] or 0))
    key = hashlib.md5(f"{path}|{os.path.getmtime(path)}|{at:.2f}|{box}|{it['cropw']}|{it['croph']}|"
                      f"{it['cropx']}|{it['cropy']}".encode()).hexdigest()
    out = os.path.join(CFG["datadir"], "thumbs", key + ".jpg")
    if os.path.exists(out):
        return out
    vf = "yadif"
    if box and it["cropw"] and it["croph"]:
        vf += f",drawbox=x={it['cropx'] or 0}:y={it['cropy'] or 0}:w={it['cropw']}:h={it['croph']}:color=yellow@0.9:t=3"
    vf += ",scale=iw*sar:ih,scale=" + ("480:-2" if box else "256:-2")
    tmp = out + ".tmp.jpg"
    with THUMBSEM:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{at:.3f}", "-i", path, "-frames:v", "1",
                        "-vf", vf, "-q:v", "4", tmp], capture_output=True, timeout=60)
    if os.path.exists(tmp):
        os.replace(tmp, out)
        return out
    return None


# ---------------------------------------------------------------------------
# Descriptions from the web (TVmaze for episodes, TMDB for movies)
# ---------------------------------------------------------------------------
CREDITS = ('<p class="dim small">Episode information from <a href="https://www.tvmaze.com" target="_blank" '
           'rel="noopener">TVmaze</a> (CC BY-SA 4.0). This product uses the TMDB API but is not endorsed or '
           'certified by TMDB.</p>')


def _meta():
    import metadata
    return metadata


def _short(text, n=140):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def page_show_meta(r, sid):
    M = _meta()
    sid = int(sid)
    try:
        title, pref, saved = M.showinfo(sid)
    except SystemExit:
        raise NotFound()
    crumbs = (f'<div class="crumbs"><a href="/library">Library</a> / <a href="/shows">Shows</a> / '
              f'<a href="/show/{sid}">{e(title)}</a></div>')
    prefer = r.q("prefer") if r.q("prefer") in M.SOURCES else pref
    sources = ["tvmaze"] + (["tmdb"] if M.tmdbkey() else [])
    given = {"tvmaze": r.q("tv"), "tmdb": r.q("tmdb")}
    titles = r.q("what") == "titles"
    what = "titles" if titles else ""
    word = "titles" if titles else "descriptions"

    def url(**changes):
        p = {"tv": given["tvmaze"] or "", "tmdb": given["tmdb"] or "", "prefer": prefer, "what": what}
        p.update({k: v for k, v in changes.items()})
        return f"/show/{sid}/meta?" + urllib.parse.urlencode({k: v for k, v in p.items() if v})

    pick = r.q("pick")
    if pick in sources:                                   # choosing the show on one source
        q_ = r.q("q") or title
        try:
            results = M.search_shows(pick, q_)
            err = ""
        except M.WebError as ex:
            results, err = [], str(ex)
        key = "tv" if pick == "tvmaze" else "tmdb"
        rows = "".join(
            f'<tr><td><b>{e(x["name"])}</b> <span class="dim">({e(x["year"] or "?")}'
            f'{", " + e(x["network"]) if x["network"] else ""})</span>'
            f'<div class="dim small">{e(_short(x["summary"], 240))}</div></td>'
            f'<td><a class="btn go" href="{e(url(**{key: x["id"]}))}">This one</a></td></tr>' for x in results)
        body = f"""{crumbs}<h1>Which show on {M.SOURCES[pick]} is “{e(title)}”?</h1>
{f'<div class="msg err">{e(err)}</div>' if err else ''}
<form method="get" class="row"><input type="hidden" name="pick" value="{pick}">
<input type="hidden" name="tv" value="{e(given['tvmaze'] or '')}"><input type="hidden" name="tmdb" value="{e(given['tmdb'] or '')}">
<input type="hidden" name="prefer" value="{e(prefer)}"><input type="hidden" name="what" value="{what}">
<label>Search<input name="q" class="l" value="{e(q_)}"></label><button>Search</button></form>
<div class="panel"><table>{rows or '<tr><td class="dim">Nothing found: try another spelling.</td></tr>'}</table></div>
<p><a href="{e(url())}">Back to the comparison</a></p>{CREDITS}"""
        return layout(M.SOURCES[pick], body, "library", r.msg)

    ids, problems = {}, {}
    for src in sources:
        try:
            ids[src] = int(given[src]) if given[src] else (saved.get(src) or M.automatch_show(title, src))
        except (M.WebError, ValueError) as ex:
            ids[src], problems[src] = None, str(ex)
        given[src] = ids[src] or ""
    try:
        rows = M.compareplan(sid, {s_: i for s_, i in ids.items() if i})
    except M.WebError as ex:
        return layout("Descriptions", f'{crumbs}<div class="msg err">{e(ex)}</div>{CREDITS}', "library", r.msg)
    cols = [s_ for s_ in sources if ids.get(s_)]

    def default(row):
        if M.current(row, titles):
            return "keep"
        for s_ in [prefer] + [x for x in cols if x != prefer]:
            if M.offered(row, s_, titles):
                return s_
        return "keep"

    heads = ""
    for s_ in sources:
        if ids.get(s_):
            link = (f'https://www.tvmaze.com/shows/{ids[s_]}' if s_ == "tvmaze"
                    else f'https://www.themoviedb.org/tv/{ids[s_]}')
            heads += (f'<th>{M.SOURCES[s_]} <a class="small" href="{link}" target="_blank" rel="noopener">#{ids[s_]}</a> · '
                      f'<a class="small" href="{e(url(pick=s_))}">change</a><br>'
                      f'<button type="button" class="small useall" data-src="{s_}">use all {M.SOURCES[s_]}</button></th>')
    missing = "".join(
        f'<p class="warn">{M.SOURCES[s_]}: {e(problems.get(s_) or "no clear match")} · '
        f'<a href="{e(url(pick=s_))}">find the show on {M.SOURCES[s_]}</a></p>'
        for s_ in sources if not ids.get(s_))
    if "tmdb" not in sources:
        missing += ('<p class="dim small">TMDB isn\'t set up: add LINEARTV_TMDB_KEY=... (free, from your TMDB account, '
                    'Settings › API) to /etc/lineartv.env and restart linear-web to compare with it.</p>')
    t = ""
    for x in rows:
        d = default(x)
        num = (f'S{x["season"]:02d}E{x["episode"]:02d}' if x["season"] is not None and x["episode"] is not None else "–")
        cell = lambda val, text, extra="": (
            f'<td class="small" style="vertical-align:top;max-width:360px"><label class="pick">'
            f'<input type="radio" name="ch{x["cid"]}" value="{val}" form="apply" data-src="{val}"'
            f'{" checked" if d == val else ""}{" disabled" if not text and val != "keep" else ""}> '
            f'<span>{e(text) if text else extra}</span></label></td>')
        first = (f'<a href="/item/{x["cid"]}">{num}</a>' if titles else num)
        t += (f'<tr><td style="vertical-align:top">{first}</td>'
              + ("" if titles else f'<td style="vertical-align:top;min-width:150px">'
                                   f'<a href="/item/{x["cid"]}">{e(x["title"])}</a></td>')
              + cell("keep", M.current(x, titles), '<span class="dim">(none)</span>')
              + "".join(cell(s_, M.offered(x, s_, titles),
                             '<span class="dim">not on ' + M.SOURCES[s_] + '</span>' if x["texts"].get(s_) is None
                             else f'<span class="dim">(no {"name" if titles else "text"})</span>') for s_ in cols)
              + "</tr>")
    prefbtns = " ".join(
        (f'<span class="tag good">prefers {M.SOURCES[s_]}</span>' if s_ == prefer else
         f'<a class="btn small" href="{e(url(prefer=s_))}">prefer {M.SOURCES[s_]}</a>') for s_ in sources)
    switch = (f'<p><a class="btn{" go" if not titles else ""}" href="{e(url(what=""))}">Descriptions</a> '
              f'<a class="btn{" go" if titles else ""}" href="{e(url(what="titles"))}">Episode titles</a></p>')
    howto = ("Pick, for each episode, which title to use. Every episode starts on “now”: use the "
             "“use all” buttons to take a source&#39;s names, then change any one by hand." if titles else
             "Pick, for each episode, which description to use. Episodes without one start on the preferred "
             "source; ones you already have start on “now”.")
    body = f"""{crumbs}<h1>{"Episode titles" if titles else "Descriptions"} for {e(title)}</h1>{switch}{missing}
<p class="dim">{howto} {prefbtns}</p>
<form id="apply" method="post" action="/show/{sid}/meta/apply" class="row">
<input type="hidden" name="tv" value="{e(ids.get('tvmaze') or '')}"><input type="hidden" name="tmdb" value="{e(ids.get('tmdb') or '')}">
<input type="hidden" name="prefer" value="{e(prefer)}"><input type="hidden" name="what" value="{what}">
<button class="go">Apply</button>
<button type="button" class="useall" data-src="keep">keep all as they are</button></form>
<div class="panel"><table><tr><th>ep</th>{"" if titles else "<th>title</th>"}<th>now</th>{heads}</tr>{t}</table></div>
<p class="dim small">Episodes are matched by season and episode number (or by title when an episode has no numbers).
The guide shows the new {word} from its next update.</p>{CREDITS}
<script>document.querySelectorAll('.useall').forEach(function(b){{b.addEventListener('click',function(){{
document.querySelectorAll('input[type=radio][data-src="'+b.dataset.src+'"]:not([disabled])').forEach(function(x){{x.checked=true}})}})}})</script>"""
    return layout(f"{'Titles' if titles else 'Descriptions'}: {title}", body, "library", r.msg)


def post_show_meta_apply(r, sid):
    M = _meta()
    sid = int(sid)
    try:
        ids = {"tvmaze": int(r.f("tv")) if r.f("tv") else None, "tmdb": int(r.f("tmdb")) if r.f("tmdb") else None}
        choices = {int(k[2:]): v[0] for k, v in r.form.items() if k.startswith("ch") and k[2:].isdigit()
                   and v and v[0] in M.SOURCES}
    except ValueError:
        back(f"/show/{sid}", False, "bad request")
    prefer = r.f("prefer") if r.f("prefer") in M.SOURCES else None
    titles = r.f("what") == "titles"
    try:
        with LOCK:
            n = M.applychoices(sid, ids, choices, prefer, titles)
    except (M.WebError, SystemExit) as ex:
        back(f"/show/{sid}/meta" + ("?what=titles" if titles else ""), False, str(ex))
    back(f"/show/{sid}", True, f"{n} episode {'title' if titles else 'description'}{'s' if n != 1 else ''} written.")


def page_item_meta(r, cid):
    M = _meta()
    it = getitem(cid)
    if it["type"] != "movie":
        raise NotFound()
    crumbs = (f'<div class="crumbs"><a href="/library">Library</a> / <a href="/movies">Movies</a> / '
              f'<a href="/item/{it["id"]}">{e(it["title"])}</a></div>')
    try:
        if not M.tmdbkey():
            raise M.WebError("TMDB needs a free API key. Make a TMDB account, copy the key from Settings › API, "
                             "add LINEARTV_TMDB_KEY=... to /etc/lineartv.env and restart linear-web.")
        movie, found, status = (None, None, "choose") if r.q("pick") else M.movieplan(it["id"])
        if status == "choose":
            q_, yr = r.q("q") or it["title"] or "", r.q("year") or (str(it["year"]) if it["year"] else "")
            results = M.tmdb_search(q_, yr or None) or (M.tmdb_search(q_) if yr else [])
            rows = "".join(
                f'<tr><td><b>{e(x["title"])}</b> <span class="dim">({e(x["year"] or "?")})</span>'
                f'<div class="small">{e(x["overview"]) or "<span class=dim>(no description)</span>"}</div></td>'
                f'<td><form method="post" action="/item/{it["id"]}/meta/apply"><input type="hidden" name="tmdb" value="{x["id"]}">'
                f'<button class="go"{"" if x["overview"] else " disabled"}>Use this</button></form></td></tr>'
                for x in results[:12])
            body = f"""{crumbs}<h1>Which movie on TMDB is “{e(it['title'])}”?</h1>
<form method="get" class="row"><input type="hidden" name="pick" value="1">
<label>Title<input name="q" class="l" value="{e(q_)}"></label><label>Year<input name="year" class="xs" value="{e(yr)}"></label>
<button>Search</button></form>
<div class="panel"><table>{rows or '<tr><td class="dim">Nothing found: try another title or no year.</td></tr>'}</table></div>{CREDITS}"""
            return layout("TMDB", body, "library", r.msg)
    except M.WebError as ex:
        return layout("TMDB", f'{crumbs}<div class="msg err">{e(ex)}</div>{CREDITS}', "library", r.msg)
    can = status in ("new", "changed")
    body = f"""{crumbs}<h1>Description for {e(it['title'])}</h1>
<p class="dim">Matched to TMDB: {e(found['title'])} ({e(found['year'] or '?')}) ·
<a href="/item/{it['id']}/meta?pick=1">not the right movie?</a></p>
<div class="panel"><table><tr><th style="width:50%">now</th><th>from TMDB</th></tr>
<tr><td class="small dim">{e(movie['current']) or '(none)'}</td><td class="small">{e(found['overview']) or '(TMDB has no description)'}</td></tr></table>
<form method="post" action="/item/{it['id']}/meta/apply" style="margin-top:10px"><input type="hidden" name="tmdb" value="{found['id']}">
<button class="go"{'' if can else ' disabled'}>{'Use the TMDB description' if can else 'Nothing to change'}</button></form></div>{CREDITS}"""
    return layout(f"Description: {it['title']}", body, "library", r.msg)


def post_item_meta_apply(r, cid):
    M = _meta()
    it = getitem(cid)
    try:
        tmdb = int(r.f("tmdb"))
        with LOCK:
            M.applymovie(it["id"], tmdb)
    except ValueError:
        back(f"/item/{cid}", False, "bad request")
    except M.WebError as ex:
        back(f"/item/{cid}/meta", False, str(ex))
    back(f"/item/{cid}", True, "Description written from TMDB.")


def page_movies_meta(r):
    M = _meta()
    crumbs = '<div class="crumbs"><a href="/library">Library</a> / <a href="/movies">Movies</a></div>'
    if not M.tmdbkey():
        return layout("TMDB", crumbs + '<div class="msg err">TMDB needs a free API key: add LINEARTV_TMDB_KEY=... to '
                      '/etc/lineartv.env and restart linear-web.</div>' + CREDITS, "library", r.msg)
    t, todo, err = "", 0, ""
    for (cid,) in db("SELECT id FROM content WHERE type = 'movie' ORDER BY title"):
        try:
            movie, found, status = M.movieplan(cid)
        except M.WebError as ex:
            err = str(ex)
            break
        can = status in ("new", "changed")
        todo += can
        lab = {"new": "new", "changed": "different", "same": "already the same", "none": "TMDB has no text",
               "choose": "no clear match"}.get(status, status)
        t += (f'<tr><td>{f"""<input type="checkbox" name="c" value="{cid}:{found["id"]}" form="apply"{" checked" if status == "new" else ""}>""" if can else ""}</td>'
              f'<td><a href="/item/{cid}">{e(movie["title"])}</a> <span class="dim">{e(movie["year"] or "")}</span>'
              + (f'<div class="dim small">TMDB: {e(found["title"])} ({e(found["year"] or "?")})</div>' if found else "")
              + f'</td><td class="small" style="max-width:520px">{e(_short(found["overview"] if found else "", 240))}</td>'
              f'<td><span class="tag {"good" if can else ""}">{e(lab)}</span>'
              + (f' <a href="/item/{cid}/meta?pick=1">choose…</a>' if status == "choose" else "") + "</td></tr>")
    body = f"""{crumbs}<h1>Movie descriptions from TMDB</h1>{f'<div class="msg err">{e(err)}</div>' if err else ''}
<form id="apply" method="post" action="/movies/meta/apply" class="row">
<button class="go"{'' if todo else ' disabled'}>Apply the ticked ones</button></form>
<div class="panel"><table><tr><th></th><th>movie</th><th>from TMDB</th><th></th></tr>{t}</table></div>
<p class="dim small">"New" ones start ticked; "different" ones (already have a description) don't. Movies are matched
by title and year; “no clear match” ones can be chosen by hand.</p>{CREDITS}"""
    return layout("Movie descriptions", body, "library", r.msg)


def post_movies_meta_apply(r):
    M = _meta()
    n = 0
    try:
        for v in r.form.get("c", []):
            cid, tmdb = (int(x) for x in v.split(":"))
            with LOCK:
                M.applymovie(cid, tmdb)
            n += 1
    except ValueError:
        back("/movies/meta", False, "bad request")
    except M.WebError as ex:
        back("/movies/meta", False, f"{n} written, then: {ex}")
    back("/movies", True, f"{n} movie description{'s' if n != 1 else ''} written from TMDB.")


# ---------------------------------------------------------------------------
# Video previews: what airs, made playable in a browser
# ---------------------------------------------------------------------------
PREVIEW_EDGE = 6.0              # seconds shown either side of a break
PREVIEW_GAP = 1.0               # black between the pieces, where the break is
PREVIEW_KEEP = 3 * 1024 ** 3    # previews kept on disk before the oldest go
_PVLOCKS = {}
PVSEM = threading.Semaphore(2)


def segparts(segments, oset=0.0):
    """[(start, end)] in the source file (time offset applied), or [] for
    autogen / unreadable segments."""
    if not segments or segments.strip() == "autogen":
        return []
    out = []
    try:
        for p in segments.split(";"):
            if p.strip():
                a, b = p.split("-")
                out.append((L.tstofloat(a) + oset, L.tstofloat(b) + oset))
    except (ValueError, IndexError):
        return []
    return out


def previewpieces(it, kind, n):
    """The pieces of the source to show, [(start, duration)], for:
    'all' (every part, a short black gap between), 'part' n (part n alone),
    'cut' n (the end of part n and the start of part n+1, around break n)."""
    parts = segparts(it["segments"], float(it["oset"] or 0))
    if not parts:
        return None
    if kind == "all":
        return [(a, b - a) for a, b in parts]
    if kind == "part" and 0 <= n < len(parts):
        a, b = parts[n]
        return [(a, b - a)]
    if kind == "start":
        a, b = parts[0]
        return [(a, min(PREVIEW_EDGE * 2, b - a))]
    if kind == "end":
        a, b = parts[-1]
        d = min(PREVIEW_EDGE * 2, b - a)
        return [(b - d, d)]
    if kind == "cut" and 0 <= n < len(parts) - 1:
        (a1, b1), (a2, b2) = parts[n], parts[n + 1]
        before, after = min(PREVIEW_EDGE, b1 - a1), min(PREVIEW_EDGE, b2 - a2)
        return [(b1 - before, before), (a2, after)]
    return None


def _picks(path, audio=None):
    """Audio and video stream numbers and channel count, chosen as the day
    files choose them (playout.py), if it can be loaded."""
    try:
        import playout as P
        track, ch = P.audiopick(path, audio)
        return track, ch, P.videopick(path)
    except Exception:
        return 0, 2, 0


def _previewcmd(path, pieces, it, encoder):
    audio = it.get("audiolang")
    if not audio and it.get("type") == "show" and it.get("showid") is not None:
        sl = _locked(db, "SELECT audiolang FROM shows WHERE id = %s", (it["showid"],))
        audio = sl[0][0] if sl else None
    track, ch, vtrack = _picks(path, audio)
    crop = (it["cropw"], it["croph"], it["cropx"] or 0, it["cropy"] or 0) if it["cropw"] and it["croph"] else None
    geom = L.videogeometry(path)
    mode = it.get("widemode") or L.WIDE_DEFAULT
    fit = (",".join(L.widefilters(geom, crop, mode, 640, 480)) if geom else
           (f"crop={crop[0]}:{crop[1]}:{crop[2]}:{crop[3]}," if crop else "") + "scale=640:480")
    # fields combined into frames (only where the source is interlaced), the
    # crop and fit to 4:3 as on air (letterbox etc.), with square pixels, as a browser shows it
    vf = (f"bwdif=mode=send_frame:deint=interlaced,{fit},setsar=1,"
          "fps=30000/1001,format=yuv420p")
    af = ("pan=stereo|c0=c0|c1=c0," if ch == 1 else "") + "aresample=48000,aformat=channel_layouts=stereo"
    cmd = ["ffmpeg", "-hide_banner", "-v", "error", "-y"]
    trims = []
    for start, dur in pieces:
        # exact to the frame, as on air (a .ts/.mpg recording's fast seek alone can land a few frames off)
        opts, vtrim, atrim = L.seekargs(path, start, dur)
        cmd += [o for o in opts if o != "-copyts" or "-copyts" not in cmd] + ["-i", path]
        trims.append((vtrim + "," if vtrim else "", atrim + "," if atrim else ""))
    gaps = len(pieces) > 1
    if gaps:
        cmd += ["-f", "lavfi", "-t", f"{PREVIEW_GAP}", "-i", "color=c=black:s=640x480:r=30000/1001",
                "-f", "lavfi", "-t", f"{PREVIEW_GAP}", "-i", "anullsrc=r=48000:cl=stereo"]
    if track is None:                        # no sound in the file: silence of the right length
        for _, dur in pieces:
            cmd += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
    fc, chain = [], []
    k = len(pieces)
    for i in range(k):
        fc.append(f"[{i}:v:{vtrack}]{trims[i][0]}{vf}[v{i}]")
        if track is None:
            fc.append(f"[{k + (2 if gaps else 0) + i}:a]anull[a{i}]")
        else:
            fc.append(f"[{i}:a:{track}]{trims[i][1]}{af},apad,atrim=0:{pieces[i][1]:.3f}[a{i}]")
        if i and gaps:
            chain += [f"[g{i}v]", f"[g{i}a]"]
        chain += [f"[v{i}]", f"[a{i}]"]
    if gaps:
        # one black gap between each pair of pieces, split from the gap inputs
        n = k - 1
        fc.append(f"[{k}:v]split={n}" + "".join(f"[g{i}v]" for i in range(1, k)) if n > 1 else f"[{k}:v]null[g1v]")
        fc.append(f"[{k + 1}:a]asplit={n}" + "".join(f"[g{i}a]" for i in range(1, k)) if n > 1 else f"[{k + 1}:a]anull[g1a]")
    total = k + (k - 1 if gaps else 0)
    fc.append("".join(chain) + f"concat=n={total}:v=1:a=1[v][a]")
    venc = (["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "26"] if encoder == "h264_nvenc" else
            ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26"])
    return cmd + ["-filter_complex", ";".join(fc), "-map", "[v]", "-map", "[a]"] + venc + \
        ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "-f", "mp4"]


def _tidypreviews(folder):
    files = []
    for fn in os.listdir(folder):
        p = os.path.join(folder, fn)
        try:
            st = os.stat(p)
            files.append((st.st_mtime, st.st_size, p))
        except OSError:
            pass
    total = sum(sz for _, sz, _ in files)
    for _, sz, p in sorted(files):
        if total <= PREVIEW_KEEP:
            break
        try:
            os.remove(p)
            total -= sz
        except OSError:
            pass


def preview(cid, kind, n):
    """Path of an MP4 of the given piece of item cid (made the first time,
    then kept), or None."""
    it = getitem(cid)
    path = it["sourcepath"]
    if not path or not os.path.isfile(path):
        return None
    pieces = previewpieces(it, kind, n)
    if not pieces:
        return None
    return makepreview(path, pieces, it, f"#{cid}")


NOCROP = {"cropw": 0, "croph": 0, "cropx": 0, "cropy": 0}


def makepreview(path, pieces, it, label):
    if it.get("id") and "widemode" not in it:
        it = dict(it, widemode=_locked(L.widemode, it["id"]))
    key = hashlib.md5(repr((path, os.path.getmtime(path), pieces, it["cropw"], it["croph"], it["cropx"],
                            it["cropy"], it.get("widemode"),
                            ("exactseek", L.EXACTSEEK_VERSION) if L.seekstart(path) is not None else None)
                           ).encode()).hexdigest()
    folder = os.path.join(CFG["datadir"], "previews")
    os.makedirs(folder, exist_ok=True)
    out = os.path.join(folder, key + ".mp4")
    lock = _PVLOCKS.setdefault(key, threading.Lock())
    with lock:                       # two requests for the same preview: make it once
        if os.path.exists(out):
            os.utime(out)
            return out
        tmp = out + ".part"
        with PVSEM:
            for enc in ([CFG.get("pvenc")] if CFG.get("pvenc") else ["h264_nvenc", "libx264"]):
                res = subprocess.run(_previewcmd(path, pieces, it, enc) + [tmp], capture_output=True, text=True,
                                     timeout=1800)
                if res.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                    CFG["pvenc"] = enc          # remember what works
                    break
                print(f"preview {label} with {enc} failed: " + " | ".join(res.stderr.strip().splitlines()[-3:]),
                      file=sys.stderr, flush=True)
            else:
                return None
        os.replace(tmp, out)
    _tidypreviews(folder)
    _PVLOCKS.pop(key, None)
    return out


_FRAMEDUR = {}


def framedur(path):
    """One frame of the source, in seconds (from its frame rate)."""
    if path not in _FRAMEDUR:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=avg_frame_rate,r_frame_rate", "-of", "csv=p=0", path],
                             capture_output=True, text=True).stdout.strip().split(",")
        fd = None
        for rate in out:
            try:
                num, den = (float(v) for v in rate.split("/"))
                if num > 0 and den > 0 and 10 <= num / den <= 120:
                    fd = den / num
                    break
            except ValueError:
                continue
        _FRAMEDUR[path] = fd or (1001 / 30000)
    return _FRAMEDUR[path]


def fmtts(t, colons):
    """A segment time: HH:MM:SS.mmm if the item's segments use that style, else seconds."""
    t = max(t, 0.0) + 0.0              # never "-0.000": the dash separates start from end
    if not colons:
        return f"{t:.3f}"
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02d}:{(ms // 60000) % 60:02d}:{(ms // 1000) % 60:02d}.{ms % 1000:03d}"


def edges(parts):
    """The movable edges: [(key, label, preview kind, preview n)]."""
    out = [("start", "Start", "start", 0)]
    for i in range(len(parts) - 1):
        out.append((f"cut{i}", f"Break {i + 1}", "cut", i))
    out.append(("end", "End", "end", 0))
    return out


def edgetime(parts, key):
    if key == "start":
        return parts[0][0]
    if key == "end":
        return parts[-1][1]
    return parts[int(key[3:])][1]


MINPART = 0.5          # no part may be nudged shorter than this


def nudge(it, key, delta):
    """Move one edge of the item's segments by delta seconds (a break moves
    the end of one part and the start of the next together). Returns the new
    segments string, or raises SystemExit with the reason."""
    raw = segparts(it["segments"], 0.0)
    if not raw:
        raise SystemExit("this item has no segments to adjust yet")
    parts = [list(p) for p in raw]
    length = None
    if it["sourcepath"] and os.path.isfile(it["sourcepath"]):
        length = L.gettime(it["sourcepath"])
    oset = float(it["oset"] or 0)
    if key == "start":
        lo = max(0.0, -oset)            # the earliest start a segment can say
        if parts[0][0] + delta < lo:
            # would pass the start of the file: stop exactly at its first frame
            if parts[0][0] <= lo + 0.0005:
                raise SystemExit("the start is already at the beginning of the file")
            parts[0][0] = lo
        else:
            parts[0][0] += delta
    elif key == "end":
        if length is not None and parts[-1][1] + oset + delta > length:
            # would pass the end of the file: stop exactly at its end
            if parts[-1][1] + oset >= length - 0.0005:
                raise SystemExit(f"the end is already at the end of the file ({A._mmss(length)})")
            parts[-1][1] = length - oset
        else:
            parts[-1][1] += delta
    elif key.startswith("cut") and key[3:].isdigit() and int(key[3:]) < len(parts) - 1:
        i = int(key[3:])
        parts[i][1] += delta
        parts[i + 1][0] += delta
    else:
        raise SystemExit("unknown edge")
    for k, (pa, pb) in enumerate(parts):
        if pb - pa < MINPART:
            raise SystemExit(f"that would make part {k + 1} shorter than {MINPART:g} s")
    colons = ":" in it["segments"]
    return ";".join(f"{fmtts(pa, colons)}-{fmtts(pb, colons)}" for pa, pb in parts)


SPLITMIN = 1.0          # each side of a split must keep at least this much


def previewtime(it, key, t):
    """The segment time (time offset taken off) shown at second t of the
    preview `key` ('all', 'start', 'end', 'cutN', 'partN'), or raise SystemExit."""
    m = re.fullmatch(r"(all|start|end)|(cut|part)(\d+)", key or "")
    if not m:
        raise SystemExit("play the clip first, then pause where the next ad starts")
    kind, n = (m.group(1), 0) if m.group(1) else (m.group(2), int(m.group(3)))
    pieces = previewpieces(it, kind, n)
    if not pieces:
        raise SystemExit("nothing to split")
    pos = 0.0
    for i, (start, dur) in enumerate(pieces):
        if t < pos + dur + 0.001:
            return start + max(0.0, t - pos) - float(it["oset"] or 0)
        pos += dur
        if len(pieces) > 1 and i < len(pieces) - 1:
            if t < pos + PREVIEW_GAP:
                raise SystemExit("the playhead is on the black gap between two parts: move it into the picture")
            pos += PREVIEW_GAP
    raise SystemExit("the playhead is past the end of the clip")


def splititem(it, at):
    """Split commercial/bumper `it` at segment time `at`: it keeps what's
    before, a new item gets what's after. Returns (kept segments, new segments, new id)."""
    parts = segparts(it["segments"], 0.0)
    if not parts:
        raise SystemExit("this item has no segments to split")
    before = sum(min(b, at) - a for a, b in parts if a < at)
    after = sum(b - max(a, at) for a, b in parts if b > at)
    if before < SPLITMIN or after < SPLITMIN:
        raise SystemExit(f"too close to the {'start' if before < SPLITMIN else 'end'}: "
                         f"each piece needs at least {SPLITMIN:g} s")
    keep, new = [], []
    for a, b in parts:
        if b <= at:
            keep.append((a, b))
        elif a >= at:
            new.append((a, b))
        else:
            keep.append((a, at))
            new.append((at, b))
    colons = ":" in it["segments"]
    fmt = lambda ps: ";".join(f"{fmtts(a, colons)}-{fmtts(b, colons)}" for a, b in ps)
    keepsegs, newsegs = fmt(keep), fmt(new)
    title = it["title"]
    newtitle = (title + " (split)") if title else None
    fps = {}
    if it["type"] == "commercial":
        for name, segs in (("keep", keepsegs), ("new", newsegs)):
            try:
                fps[name] = A._fpfor(it["sourcepath"], segs) or None
            except Exception:
                fps[name] = None          # the fingerprint tool fills it in later
    with LOCK:
        L.dbexec("UPDATE content SET segments = %s, fingerprint = %s WHERE id = %s",
                 (keepsegs, fps.get("keep"), it["id"]))
        row = L.dbquery("SELECT nr FROM content WHERE id = %s", (it["id"],))
        newid = L.getmaxid("id", "content")
        L.dbexec("INSERT INTO content (id, type, sourcepath, segments, category, oset, nr, cropw, croph, cropx, "
                 "cropy, title, fingerprint) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                 (newid, it["type"], it["sourcepath"], newsegs, it["category"], it["oset"] or 0,
                  row[0][0] if row else 0, it["cropw"] or 0, it["croph"] or 0, it["cropx"] or 0,
                  it["cropy"] or 0, newtitle, fps.get("new")))
    return keepsegs, newsegs, newid



def previewpanel(it):
    """The preview player, its buttons and the nudge controls, for the item page."""
    parts = segparts(it["segments"], 0.0)
    cid = it["id"]
    if not it["sourcepath"] or not os.path.isfile(it["sourcepath"]):
        return ""
    if not parts:
        return ('<h2>Preview</h2><div class="panel dim">No breaks found yet, so there\'s nothing to preview: '
                'run autogen first (Library → Tools, or the show\'s page).</div>')
    return f'<h2 id="preview">Preview</h2><div class="panel" id="pvpanel">{previewinner(it)}</div>' + PVSCRIPT


def previewinner(it):
    parts = segparts(it["segments"], 0.0)
    cid = it["id"]
    long_ = it["type"] in ("show", "movie")
    stamp = hashlib.md5(f"{it['segments']}|{it['oset']}|{it['cropw']}|{it['croph']}|{it['cropx']}|{it['cropy']}"
                        .encode()).hexdigest()[:8]
    src = lambda kind, n: f"/preview/{cid}/{kind}/{n}.mp4?v={stamp}"
    btns = []
    if not long_:
        btns.append(("all", src("all", 0), "Whole clip, as it airs"))
    for i in range(len(parts) - 1):
        btns.append((f"cut{i}", src("cut", i), f"Break {i + 1} at {A._mmss(parts[i][1])}"))
    if long_ or len(parts) > 1:
        for i, (a, b) in enumerate(parts):
            btns.append((f"part{i}", src("part", i), f"Part {i + 1} ({A._mmss(a)}–{A._mmss(b)})"))
    buttons = "".join(f'<button type="button" class="pvbtn" data-key="{k}" data-src="{e(u)}">{e(t)}</button>'
                      for k, u, t in btns)
    frame = framedur(it["sourcepath"])
    fps = 1 / frame
    rows = ""
    for key, label, kind, n in edges(parts):
        t = edgetime(parts, key)
        steps = "".join(f'<button type="button" class="nudge" data-edge="{key}" data-delta="{d:.6f}" '
                        f'title="{e(tip)}">{e(txt)}</button>'
                        for d, txt, tip in ((-1.0, "−1 s", "1 second earlier"), (-frame, "−1 frame", "1 frame earlier"),
                                            (frame, "+1 frame", "1 frame later"), (1.0, "+1 s", "1 second later")))
        rows += (f'<tr><td><button type="button" class="pvbtn" data-key="{key}" data-src="{e(src(kind, n))}" '
                 f'title="Preview">▶ {e(label)}</button></td><td class="num" style="font-variant-numeric:tabular-nums">'
                 f'{e(fmtts(t, True))}</td><td style="white-space:nowrap">{steps}</td></tr>')
    note = ("Breaks: the last few seconds before the cut, a moment of black where the commercials go, then the "
            "first few seconds after it. " if long_ or len(parts) > 1 else "")
    splitter = ""
    if it["type"] in ("commercial", "bumper"):
        splitter = ('<div class="row" style="margin-top:12px;align-items:center;gap:10px">'
                    '<button type="button" class="split">✂ Split at the playhead</button>'
                    '<span class="dim small" id="pvpos">Two ads in one? Play it, pause where the second one '
                    'starts, then split: this one keeps the part before, and a new commercial gets the rest.</span></div>')
    return f"""<div style="display:flex;gap:18px;flex-wrap:wrap;align-items:flex-start">
<video id="pv" controls preload="none" width="480" height="360" src="{e(btns[0][1] if btns else src('start', 0))}"
 data-key="{btns[0][0] if btns else 'start'}" style="background:#000;border-radius:6px"></video>
<div style="flex:1;min-width:300px"><div class="row" style="gap:6px">{buttons}</div>
<table style="margin-top:12px;width:auto"><tr><th>adjust</th><th class="num">at</th><th></th></tr>{rows}</table>
{splitter}
<p class="dim small" id="pvnote">{note}As it will air: segments, crop and 4:3. Each nudge is saved at once and
its preview plays; a frame here is 1/{fps:.3g} s. The first play of each preview takes a few seconds while
it's prepared{' (a whole part of a show takes longer)' if long_ else ''}. Changes air from the next day-file build.</p></div></div>"""


PVSCRIPT = r"""<script>(function(){
var panel=document.getElementById('pvpanel');if(!panel)return;
function v(){return document.getElementById('pv')}
function mark(key){panel.querySelectorAll('.pvbtn').forEach(function(x){x.style.borderColor=x.dataset.key===key?'var(--acc)':''})}
function play(key,src){var p=v();p.src=src;p.dataset.key=key;mark(key);p.play().catch(function(){})}
function note(t){var n=document.getElementById('pvnote');if(n)n.textContent=t}
mark(v().dataset.key);
panel.addEventListener('error',function(){note("Couldn't make this preview: the file may be unreadable. The web service log (journalctl -u linear-web) has the details.")},true);
panel.addEventListener('click',function(ev){
 var b=ev.target.closest('button');if(!b)return;
 if(b.classList.contains('pvbtn')){play(b.dataset.key,b.dataset.src);return}
 if(b.classList.contains('split')){
  var p=v();if(!p.currentSrc){note('Play the clip first, then pause where the next ad starts.');return}
  p.pause();b.disabled=true;
  fetch(location.pathname.replace(/\/?$/,'')+'/split',{method:'POST',credentials:'same-origin',
    headers:{'Content-Type':'application/x-www-form-urlencoded'},
    body:new URLSearchParams({key:p.dataset.key||'',t:p.currentTime.toFixed(3)})})
  .then(function(r){return r.json()}).then(function(j){
    if(j.ok){location.href=j.url}else{b.disabled=false;note(j.error)}})
  .catch(function(){b.disabled=false;note('That didn\'t save (connection problem?). Reload and try again.')});
  return}
 if(!b.classList.contains('nudge'))return;
 var all=panel.querySelectorAll('button');all.forEach(function(x){x.disabled=true});
 var body=new URLSearchParams({edge:b.dataset.edge,delta:b.dataset.delta});
 fetch(location.pathname.replace(/\/?$/,'')+'/nudge',{method:'POST',body:body,credentials:'same-origin',
   headers:{'Content-Type':'application/x-www-form-urlencoded'}})
 .then(function(r){return r.json()}).then(function(j){
   if(!j.ok){all.forEach(function(x){x.disabled=false});note(j.error);return}
   panel.innerHTML=j.panel;
   var seg=document.querySelector('textarea[name=segments]');if(seg)seg.value=j.segments;
   var t=panel.querySelector('.pvbtn[data-key="'+b.dataset.edge+'"]');if(t)play(t.dataset.key,t.dataset.src);
 }).catch(function(){all.forEach(function(x){x.disabled=false});note('That didn\'t save (connection problem?). Reload the page and try again.')});
});
})()</script>"""

# ---------------------------------------------------------------------------
# Commercial compilations
# ---------------------------------------------------------------------------
def page_splitcoms(r):
    pick = r.q("pick")
    body = f"""<div class="crumbs"><a href="/library">Library</a> / <a href="/fillers/commercial">Commercials</a></div>
<h1>Split a commercial compilation</h1>
<div class="panel"><p class="dim">Finds the ads by the black-and-silent gaps between them, checks each against the
library for duplicates, and makes a contact sheet. The first run only looks; you then add them from the job page.</p>
<form method="post" action="/splitcoms" class="row">
<label>Compilation file<input name="file" class="l" value="{e(pick)}" required></label>
<a class="btn" href="/browse?back={q('/splitcoms')}&dir={q(os.path.dirname(pick) if pick else '')}">Browse…</a>
<label>Category<input name="category" class="s" list="fcats"></label>
<label>Black threshold<input name="black" class="xs" value="0.10"></label>
<label>Silence (dB)<input name="silence" class="xs" value="-45"></label>
<label title="Black at least this long counts as a gap between ads by itself; shorter black still marks the cut when it falls inside a silence. 0 = even a single black frame">Shortest black (s)<input name="blackmin" class="xs" value="0.08"></label>
<label class="cb"><input type="checkbox" name="flagged"> include odd-length pieces</label>
<label class="cb"><input type="checkbox" name="nodupes"> skip duplicate check</label>
<label class="cb"><input type="checkbox" name="tape"> whole recorded tape (shows with commercial breaks)</label>
<button class="go">Look for ads</button></form>
<p class="dim small">For VHS try black 0.15 and silence -40. If it misses cuts where the gap between ads is only a flash of black, try shortest black 0.03 (about one frame), or 0 for any black frame. For a whole recorded tape, tick "whole recorded tape":
the shows are left out, and only ads that sit in a break (two or more in a row) are taken.</p></div>{datalist("fcats", fillercats())}"""
    return layout("Split a compilation", body, "library", r.msg)


def post_splitcoms(r):
    path = r.f("file").strip()
    if not os.path.isfile(path):
        back("/splitcoms", False, f"no such file on the server: {path}")
    try:
        black, silence = float(r.f("black") or 0.10), float(r.f("silence") or -45)
        blackmin = float(r.f("blackmin") or 0.08)
    except ValueError:
        back("/splitcoms", False, "the thresholds must be numbers")
    if not 0 <= blackmin <= 5:
        back("/splitcoms", False, "shortest black: between 0 and 5 seconds")
    args = [path, "--black-th", str(black), "--silence-db", str(silence), "--black-min", f"{blackmin:g}"]
    if r.f("category").strip():
        args += ["--category", normcats(r.f("category"))]
    if r.has("flagged"):
        args.append("--include-flagged")
    if r.has("nodupes"):
        args.append("--no-dupes")
    if r.has("tape"):
        args.append("--tape")
    jid = startjob(f"Split {os.path.basename(path)}",
                   ["addcontent.py", "splitcoms", *args, "--dry-run", "--save-pieces", "pieces.json"],
                   backurl="/fillers/commercial", sheet=True,
                   followup=("Add these commercials", ["addcontent.py", "splitcoms", *args, "--no-sheet"]))
    JOBS[jid].pickfrom = path
    raise Redirect(f"/job/{jid}")


# ---------------------------------------------------------------------------
# On now, and a day's lineup with hand edits
# ---------------------------------------------------------------------------
def parsedate(text):
    try:
        return S.parsedate(text or "today")
    except ValueError:
        raise SystemExit(f"bad date {text!r} (YYYY-MM-DD)")


def dayfile(ch, date):
    return f"{L.MEDIA_ROOT}/ch{L.chanstr(ch)}/{L.DAYNAMES[date.weekday()]}.ts"


def page_now(r):
    now = datetime.now()
    with LOCK:
        chans = [c for c in L.allchannels() if c["enabled"]]
        items = {c["number"]: S._upcoming(c["number"], now) for c in chans}
    cards = ""
    for c in chans:
        up = items[c["number"]]
        cur = [x for x in up if x[0] <= now]
        nxt = [x for x in up if x[0] > now][:3]
        if cur:
            start, end, row = cur[0]
            done = (now - start).total_seconds() / max((end - start).total_seconds(), 1) * 100
            nowhtml = (f'<div class="ontitle">{e(S.title(row))}</div>'
                       f'<div class="dim small">{start:%H:%M}-{end:%H:%M} · {S._mins(end - now)} left {chip(row["category"])}</div>'
                       f'<div class="bar"><div style="width:{done:.0f}%"></div></div>')
        else:
            nowhtml = ('<div class="ontitle dim">filler</div><div class="dim small">'
                       + (f"until {nxt[0][0]:%H:%M}" if nxt else "nothing scheduled today or tomorrow") + "</div>")
        nxthtml = "".join(f'<div class="small"><span class="dim">{"" if st.date() == now.date() else st.strftime("%a ")}{st:%H:%M}</span> {e(S.title(rw))}</div>'
                          for st, en, rw in nxt)
        cards += (f'<div class="panel oncard"><div class="row" style="justify-content:space-between;align-items:baseline">'
                  f'<h2 style="margin:0">{c["number"]} <span style="color:var(--text)">{e(c["name"])}</span></h2>'
                  f'<a href="/day/{c["number"]}">lineup</a></div>{nowhtml}<div style="margin-top:8px">{nxthtml}</div></div>')
    body = (f'<h1>On now <span class="dim small">{now:%a %Y-%m-%d %H:%M}</span></h1>'
            + (f'<div class="oncards">{cards}</div>' if cards else '<p class="dim">No channels are on the air.</p>'))
    return layout("On now", body, "now", r.msg, refresh=60)


def timeline(rows):
    """Rows plus the gaps between them: [("gap", start, end) | ("row", row, overlap secs)]."""
    out, pos = [], 0
    for i, rw in enumerate(rows):
        if rw["start"] > pos:
            out.append(("gap", pos, rw["start"]))
        end = rw["start"] + rw["length"]
        over = end - rows[i + 1]["start"] if i + 1 < len(rows) and end > rows[i + 1]["start"] else 0
        out.append(("row", rw, over))
        pos = max(pos, end)
    if pos < 86400:
        out.append(("gap", pos, 86400))
    return out, pos


def page_day(r, n):
    ch = int(n)
    c = _locked(L.getchannel, ch)
    if not c:
        raise NotFound()
    try:
        date = parsedate(r.q("date"))
    except SystemExit as ex:
        raise Redirect(f"/day/{ch}", "err", str(ex))
    today = datetime.now().date()
    with LOCK:
        rows = L.dayschedule(ch, date)
        week, dname = L.dateinfo(date)
        try:
            season = S.seasonof(ch, week)
        except SystemExit:
            season = None
        chans = L.allchannels()
    items, end = timeline(rows)
    ds = date.isoformat()
    times = [S.fmt(rw["start"]) for rw in rows]
    t = ""
    for kind, a, b in items:
        if kind == "gap":
            t += (f'<tr class="gap"><td>{S.fmt(a)}</td><td>{S.fmt(b)}</td><td colspan="2" class="dim">filler '
                  f'({(b - a) // 60} min: commercials, bumpers, test card)</td>'
                  f'<td><a class="btn" href="/day/{ch}/pick?date={ds}&time={S.fmt(a)}&mode=add">Add…</a></td></tr>')
            continue
        rw, over = a, b
        tm = S.fmt(rw["start"])
        cid = rw["contentid"]
        ttl = e(S.title(rw))
        if cid:
            ttl = f'<a href="/item/{cid}">{ttl}</a>'
        others = "".join(f"<option>{x}</option>" for x in times if x != tm)
        warn = (f'<div class="warn small">runs {over // 60} min into the next slot, which then starts late</div>'
                if over else "")
        t += f"""<tr><td><b>{tm}</b></td><td>{S.fmt(rw['start'] + rw['length'])}</td>
<td>{ttl}{warn}</td><td>{chip(rw['category'])} <span class="tag">{e(rw['type'])}</span></td>
<td style="white-space:nowrap"><a class="btn" href="/day/{ch}/pick?date={ds}&time={tm}&mode=replace">Replace…</a>
<form method="post" action="/day/{ch}/edit" class="inline"><input type="hidden" name="cmd" value="remove">
<input type="hidden" name="date" value="{ds}"><input type="hidden" name="time" value="{tm}">
<button class="danger"{confirm(f"Remove the {tm} slot? Filler airs there instead.")}>Remove</button></form>
<details><summary class="small dim">move / swap</summary>
<form method="post" action="/day/{ch}/edit" class="row" style="margin:6px 0"><input type="hidden" name="cmd" value="move">
<input type="hidden" name="date" value="{ds}"><input type="hidden" name="time" value="{tm}">
<label>Move to<input name="newtime" class="xs" placeholder="HH:MM" required></label>
<label>on<input type="date" name="newdate" value="{ds}"></label><button>Move</button></form>
<form method="post" action="/day/{ch}/edit" class="row"><input type="hidden" name="cmd" value="swap">
<input type="hidden" name="date" value="{ds}"><input type="hidden" name="time" value="{tm}">
<label>Swap with<input name="othertime" class="xs" list="times{ch}" placeholder="HH:MM" required></label>
<label>on<input type="date" name="otherdate" value="{ds}"></label><button>Swap</button></form></details></td></tr>"""
    tail = ""
    if end > 86400:
        tail = f'<div class="msg err">The day runs {(end - 86400) // 60} min past midnight: the end is cut off.</div>'
    rebuild = ""
    if date in (today, today + timedelta(days=1)):
        f = dayfile(ch, date)
        built = (f"built {datetime.fromtimestamp(os.path.getmtime(f)):%a %H:%M}" if os.path.exists(f)
                 else "not built yet")
        rebuild = (f'<div class="panel row" style="align-items:center;justify-content:space-between">'
                   f'<span>{"Today" if date == today else "Tomorrow"}\'s day file: {built}. Edits to this day only air after a rebuild'
                   f'{" (the channel switches to the new file within seconds)" if date == today else ""}.</span>'
                   f'<form method="post" action="/day/{ch}/rebuild" class="inline"><input type="hidden" name="date" value="{ds}">'
                   f'<button class="go">Rebuild day file</button></form></div>')
    chsel = "".join(f'<option value="{x["number"]}" {"selected" if x["number"] == ch else ""}>{x["number"]} {e(x["name"])}</option>'
                    for x in chans)
    nav = (f'<form method="get" action="/day/{ch}" class="row" style="align-items:center">'
           f'<a class="btn" href="/day/{ch}?date={date - timedelta(days=1)}">◀ {(date - timedelta(days=1)):%a}</a>'
           f'<input type="date" name="date" value="{ds}" onchange="this.form.submit()">'
           f'<a class="btn" href="/day/{ch}?date={date + timedelta(days=1)}">{(date + timedelta(days=1)):%a} ▶</a>'
           f'<a class="btn" href="/day/{ch}">today</a>'
           f'<select onchange="location=\'/day/\'+this.value+\'?date={ds}\'">{chsel}</select></form>')
    body = f"""<div class="crumbs"><a href="/now">On now</a> / <a href="/channel/{ch}">{ch} {e(c['name'])}</a></div>
<h1>{date:%A %Y-%m-%d} <span class="dim small">channel {ch} · week {week}{' · ' + e(season[1]) if season else ''}</span></h1>
{nav}
<p class="dim small">The schedule repeats yearly by week and weekday, so an edit here applies to week {week}'s {date:%A}
until {'its season (' + e(season[1]) + ') is regenerated' if season else 'you change it (this week is in no season)'}.
You'll get a warning if a regeneration would wipe it before it airs.</p>
{rebuild}{tail}
<div class="panel"><table><tr><th>start</th><th>end</th><th>programme</th><th>category</th><th></th></tr>
{t}</table></div>{datalist("times" + str(ch), times)}"""
    return layout(f"Ch {ch} {ds}", body, "now", r.msg)


def post_day_edit(r, n):
    ch = int(n)
    cmd = r.f("cmd")
    ds = r.f("date")
    url = f"/day/{ch}?date={q(ds)}"
    try:
        date = parsedate(ds)
        newdate = parsedate(r.f("newdate")) if r.f("newdate") else None
        otherdate = parsedate(r.f("otherdate")) if r.f("otherdate") else None
        showid = intarg(r.f("showid"), "show id", 1) if cmd in ("replace", "add") and r.f("showid") else None
        contentid = (intarg(r.f("contentid"), "content id", 1)
                     if cmd in ("replace", "add") and showid is None else None)
    except SystemExit as ex:
        back(url, False, str(ex))
    tm = r.f("time").strip()

    def edit():
        touched = S.schedit(cmd, ch, date, tm, contentid=contentid, showid=showid, newtime=r.f("newtime").strip(),
                            newdate=newdate, othertime=r.f("othertime").strip(), otherdate=otherdate)
        for d in touched:
            S.wipewarning(ch, d)
        return touched
    ok, out, touched = call(edit)
    if ok:
        done = {"replace": f"Replaced the {tm} slot.", "add": f"Added at {tm}.", "remove": f"Removed the {tm} slot.",
                "move": f"Moved {tm} to {r.f('newtime')}" + (f" on {newdate}" if newdate and newdate != date else "") + ".",
                "swap": f"Swapped {tm} with {r.f('othertime')}" + (f" on {otherdate}" if otherdate and otherdate != date else "") + "."}[cmd]
        today = datetime.now().date()
        built = [d for d in touched if d in (today, today + timedelta(days=1)) and os.path.exists(dayfile(ch, d))]
        if built:
            done += ("\nThe day file for " + " and ".join(str(d) for d in built)
                     + (" is" if len(built) == 1 else " are") + " already built: rebuild "
                     + ("it" if len(built) == 1 else "them") + " for this to air.")
        out = done + ("\n" + out.strip() if out.strip() else "")
    back(url, ok, out)


def post_day_rebuild(r, n):
    ch = int(n)
    try:
        date = parsedate(r.f("date"))
    except SystemExit as ex:
        back(f"/day/{ch}", False, str(ex))
    jid = startjob(f"Rebuild channel {ch} {date}", ["playout.py", "build", str(ch), date.isoformat()],
                   backurl=f"/day/{ch}?date={date}")
    raise Redirect(f"/job/{jid}")


def search(text=None, showid=None):
    """Episodes and movies: matching a title, or every episode of a show."""
    base = ("SELECT c.id, c.type, s.title, c.seasonid, c.episodeid, c.title, c.timeslotlen, c.year, c.showid "
            "FROM content c LEFT JOIN shows s ON s.id = c.showid ")
    if showid is not None:
        return db(base + "WHERE c.type = 'show' AND c.showid = %s ORDER BY c.seasonid, c.episodeid, c.id", (showid,))
    like = f"%{text}%"
    return db(base + "WHERE c.type IN ('show', 'movie', 'infomercial') AND (c.title LIKE %s OR s.title LIKE %s) "
                     "ORDER BY s.title, c.seasonid, c.episodeid, c.title LIMIT 200", (like, like))


def page_pick(r, n):
    ch = int(n)
    mode = r.q("mode") if r.q("mode") in ("add", "replace") else "add"
    ds, tm, text = r.q("date"), r.q("time"), r.q("q").strip()
    try:
        date = parsedate(ds)
    except SystemExit as ex:
        raise Redirect(f"/day/{ch}", "err", str(ex))
    ds = date.isoformat()
    rows = _locked(L.dayschedule, ch, date)
    cur = next((x for x in rows if S.fmt(x["start"]) == tm), None)
    try:
        startsec = cur["start"] if cur else S.hmtosec(tm)
    except (ValueError, AttributeError):
        startsec = 0
    nextstart = min((x["start"] for x in rows if x["start"] > startsec), default=86400)
    if mode == "replace" and not cur:
        raise Redirect(f"/day/{ch}?date={ds}", "err", f"nothing starts at {tm} on {ds}")
    if text:
        found, heading = search(text=text), f"Matching “{e(text)}”"
    elif cur and cur["type"] == "show" and cur["contentid"]:
        sid = db("SELECT showid FROM content WHERE id = %s", (cur["contentid"],))
        found = search(showid=sid[0][0]) if sid else []
        heading = f"Other episodes of {e(cur['showtitle'])}"
    else:
        found, heading = [], "Search for an episode or movie"
    room = nextstart - startsec
    res = ""
    for cid, ctype, stitle, se, ep, ctitle, slot, year, showid in found:
        label = (f"{e(stitle)} <span class='dim'>S{(se or 0):02d}E{(ep or 0):02d}</span> {e(ctitle)}" if ctype == "show"
                 else f"{e(ctitle)}" + (f" <span class='dim'>({year})</span>" if year else "") + " <span class='tag'>movie</span>")
        here = cur and cur["contentid"] == cid
        fit = "" if not slot or slot <= room else f'<span class="tag bad">{(slot - room) // 60} min too long</span>'
        res += (f'<tr><td class="num dim">{cid}</td><td>{label}{" <span class=tag>scheduled here now</span>" if here else ""}</td>'
                f'<td class="num">{mins(slot)}</td><td>{fit}</td>'
                f'<td><button form="pickf" name="contentid" value="{cid}" class="go">{"Put here" if mode == "replace" else "Add"}</button></td></tr>')
    if found and not res:
        res = '<tr><td class="dim">none</td></tr>'
    # any episode of a show: the shows found (and the one in the slot now)
    shows = {}
    if cur and cur["type"] == "show" and cur["contentid"]:
        sid = db("SELECT c.showid, s.title, s.timeslotlen FROM content c JOIN shows s ON s.id = c.showid "
                 "WHERE c.id = %s", (cur["contentid"],))
        if sid:
            shows[sid[0][0]] = (sid[0][1], sid[0][2])
    if text:
        like = f"%{text}%"
        for sid, stitle, slot in db("SELECT id, title, timeslotlen FROM shows WHERE title LIKE %s ORDER BY title "
                                    "LIMIT 50", (like,)):
            shows[sid] = (stitle, slot)
    for cid, ctype, stitle, se, ep, ctitle, slot, year, showid in found:
        if ctype == "show" and showid is not None and showid not in shows:
            shows[showid] = (stitle, None)
    anyrows = ""
    for sid, (stitle, slot) in shows.items():
        if slot is None:
            got = db("SELECT timeslotlen FROM shows WHERE id = %s", (sid,))
            slot = got[0][0] if got else None
        fit = "" if not slot or slot <= room else f'<span class="tag bad">{(slot - room) // 60} min too long</span>'
        anyrows += (f'<tr><td>{e(stitle)}</td><td class="num">{mins(slot)}</td><td>{fit}</td>'
                    f'<td><button form="pickf" name="showid" value="{sid}" class="go">'
                    f'{"Any episode here" if mode == "replace" else "Add any episode"}</button></td></tr>')
    anypanel = (f'<h2>Any episode of a show</h2><div class="panel"><table><tr><th>show</th><th class="num">slot</th>'
                f'<th></th><th></th></tr>{anyrows}</table><p class="dim small">The episode is picked for you: a serial '
                f'show gets the one after its last airing on this channel, any other show the one it has gone '
                f'longest without here.</p></div>') if anyrows else ""
    what = (f"Replace {tm} <b>{e(S.title(cur))}</b> ({mins(cur['length'])})" if mode == "replace"
            else "Add a programme")
    body = f"""<div class="crumbs"><a href="/day/{ch}?date={ds}">Channel {ch} · {date:%A %Y-%m-%d}</a></div>
<h1>{what}</h1>
<form id="pickf" method="post" action="/day/{ch}/edit" class="row">
<input type="hidden" name="cmd" value="{mode}"><input type="hidden" name="date" value="{ds}">
{f'<input type="hidden" name="time" value="{e(tm)}">' if mode == "replace" else f'<label>At<input name="time" class="xs" value="{e(tm)}" required></label>'}
<span class="dim small">{f"{room // 60} min until the next slot" if room < 86400 else ""}</span></form>
<form method="get" action="/day/{ch}/pick" class="row" style="margin-top:12px">
<input type="hidden" name="mode" value="{mode}"><input type="hidden" name="date" value="{ds}"><input type="hidden" name="time" value="{e(tm)}">
<label>Search titles<input name="q" class="l" value="{e(text)}" autofocus></label><button>Search</button></form>
{anypanel}
<h2>{heading}</h2><div class="panel"><table><tr><th class="num">id</th><th>title</th><th class="num">slot</th><th></th><th></th></tr>
{res or '<tr><td class="dim" colspan=5>Search above.</td></tr>'}</table></div>"""
    return layout("Pick", body, "now", r.msg)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
UNITS = [("linear-playout.service", "Playout (streams every channel)"),
         ("linear-build.timer", "Nightly build timer"), ("linear-build.service", "Nightly day-file build"),
         ("linear-guide.timer", "Guide timer"), ("linear-guide.service", "Guide to EPG Jr."),
         ("linear-tuner.service", "HDHomeRun tuner (Plex/Jellyfin)"),
         ("linear-web.service", "This web interface")]
TROUBLE = re.compile(r"missing|restarting|stalled|failed|error|warning|traceback|nothing left|unfilled|late before",
                     re.I)
_DURCACHE = {}
_LIBCACHE = {}


def systemctl(*args):
    """Output of systemctl, or None if it can't be run."""
    try:
        p = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout


def journal(unit, lines=300, since=None):
    cmd = ["journalctl", "-u", unit, "--no-pager", "-o", "short-iso", "-n", str(lines)]
    if since:
        cmd += ["--since", since]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return None, str(ex)
    if p.returncode != 0 and not p.stdout:
        return None, p.stderr.strip() or "journalctl failed"
    return p.stdout, None


def unitinfo(unit):
    out = systemctl("show", unit, "-p", "LoadState,ActiveState,SubState,Result,ExecMainStatus,"
                    "ExecMainStartTimestamp,ExecMainExitTimestamp,ActiveEnterTimestamp,"
                    "NextElapseUSecRealtime,LastTriggerUSec")
    if out is None:
        return None
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _ts(v):
    v = (v or "").strip()
    return "" if v in ("", "n/a", "0") else v


def tunerusage(port=5004):
    """' · 1 of 3 tuners in use (ch 3: 2 viewers)' from the tuner service."""
    import json
    try:
        with __import__("urllib.request").request.urlopen(f"http://127.0.0.1:{port}/tuners.json", timeout=2) as f:
            t = json.load(f)
    except (OSError, ValueError):
        return ""
    act = t.get("active", [])
    who = ", ".join(f"ch {a['channel']}: {a['viewers']} viewer{'s' if a['viewers'] != 1 else ''}" for a in act)
    return f" · {len(act)} of {t.get('tuners')} tuners in use" + (f" ({who})" if who else "")


def duration(path):
    """Length of a day file (cached by size and time)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_size, st.st_mtime_ns)
    if key not in _DURCACHE:
        _DURCACHE[key] = L.gettime(path)
    return _DURCACHE[key]


def probestream(port, timeout=3.0):
    """Connect to a channel's HTTP stream and check MPEG-TS bytes arrive."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sk:
            sk.settimeout(timeout)
            sk.sendall(b"GET / HTTP/1.0\r\nUser-Agent: lineartv-status\r\n\r\n")
            data, deadline = b"", time.monotonic() + timeout
            while len(data) < 8192 and time.monotonic() < deadline:
                chunk = sk.recv(8192)
                if not chunk:
                    break
                data += chunk
    except ConnectionRefusedError:
        return "bad", "nothing listening"
    except OSError as ex:
        return "bad", str(ex)
    body = data.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in data else b""
    if b"\x47" in body[:400] and len(body) >= 188:
        return "ok", "sending"
    return "warn", "connected, but no video arriving"


def libraryproblems():
    """Missing files etc. Checking every file takes a while, so it's cached for 10 minutes."""
    if _LIBCACHE.get("at", 0) > time.time() - 600:
        return _LIBCACHE["data"]
    rows = db("SELECT id, type, sourcepath FROM content")
    missing = [(cid, t, p) for cid, t, p in rows if p and not os.path.exists(p)]
    data = {"missing": missing, "checked": len(rows),
            "pending": db("SELECT COUNT(*) FROM content WHERE segments = 'autogen'")[0][0],
            "noeps": db("SELECT s.id, s.title FROM shows s LEFT JOIN content c ON c.showid = s.id "
                        "WHERE c.id IS NULL ORDER BY s.title"),
            "notestcard": not db("SELECT COUNT(*) FROM content WHERE type = 'testcard'")[0][0]}
    _LIBCACHE.update(at=time.time(), data=data)
    return data


def badge(level, text):
    cls = {"ok": "good", "warn": "", "bad": "bad", "off": ""}[level]
    return f'<span class="tag {cls}">{e(text)}</span>'


def dbsize():
    if not L.usingsqlite():
        return ""
    try:
        size = sum(os.path.getsize(L.SQLITE_PATH + x) for x in ("", "-wal") if os.path.exists(L.SQLITE_PATH + x))
    except OSError:
        return ""
    return f' <span class="dim">({size / 1e6:.1f} MB)</span>'


def page_status(r):
    now = datetime.now()
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    with LOCK:
        chans = L.allchannels()
        sched = {c["number"]: {d: L.dayschedule(c["number"], d) for d in (today, tomorrow)} for c in chans}
        plans = {c["number"]: S.planrows(c["number"]) for c in chans}
        cats = set(categories())
        moviecats_ = set(moviecats())
        infocount = db("SELECT COUNT(*) FROM content WHERE type = 'infomercial' AND timeslotlen > 0")[0][0]
        musiccount = db("SELECT COUNT(*) FROM content WHERE type = 'musicvideo'")[0][0]
        musiccats_ = set(musiccats())
        seasonnames, upcoming = {}, []
        for c in chans:
            try:
                seasonnames[c["number"]] = {nm for _, nm, _ in S.seasons(c["number"])}
                if c["enabled"]:
                    for d, w, nm in S.nextstarts(c["number"], today):
                        regen = d - timedelta(days=S.REGEN_DAYS)
                        if (regen - today).days <= 21:
                            done = S._token(d, w) in S.regendone(c["number"])
                            upcoming.append((regen, c["number"], nm, d, done))
            except SystemExit as ex:
                seasonnames[c["number"]] = None
                upcoming.append((today, c["number"], f"seasons broken: {ex}", today, False))
    problems = []
    bi = unitinfo("linear-build.service") or {}
    building = bi.get("ActiveState") == "activating"

    # streams, probed in parallel
    probes = {}
    def probe(n):
        probes[n] = probestream(C.HTTP_BASE_PORT + n)
    ths = [threading.Thread(target=probe, args=(c["number"],)) for c in chans if c["enabled"]]
    for t in ths:
        t.start()
    for t in ths:
        t.join(6)

    rows = ""
    for c in chans:
        n = c["number"]
        chdir = f"{L.MEDIA_ROOT}/ch{L.chanstr(n)}"
        cells = []
        for d in (today, tomorrow):
            f = dayfile(n, d)
            if os.path.exists(f):
                dur = duration(f)
                st = os.stat(f)
                built = datetime.fromtimestamp(st.st_mtime)
                lvl = "ok" if dur and dur >= 86400 - 60 else "warn"
                txt = f"{st.st_size / 1e9:.1f} GB · {A._mmss(dur) if dur else '?'} · built {built:%a %H:%M}"
                if lvl == "warn" and c["enabled"]:
                    problems.append(f"Channel {n}: {d:%A}'s file is short ({A._mmss(dur) if dur else 'unreadable'}); "
                                    "the channel shows nothing after it ends")
            elif d == tomorrow and building:
                lvl, txt = "warn", "being built"
            else:
                lvl, txt = ("bad" if c["enabled"] else "off"), "missing"
                if c["enabled"]:
                    problems.append(f"Channel {n}: {'today' if d == today else 'tomorrow'}'s day file is missing"
                                    + (" (nothing airs)" if d == today else ""))
            short = txt in ("missing", "being built")
            cells.append(f"{badge(lvl, 'ok' if lvl == 'ok' else txt if short else 'short')} "
                         f"<span class='small dim'>{'' if short else e(txt)}</span>")
        try:
            extra = sorted(fn for fn in os.listdir(chdir) if fn.endswith(".ts") and
                           fn not in (os.path.basename(dayfile(n, today)), os.path.basename(dayfile(n, tomorrow))))
        except OSError:
            extra = []
        # schedule for today
        rs = sched[n][today]
        covered = sum(min(x["start"] + x["length"], 86400) - x["start"] for x in rs)
        if not rs:
            sch = badge("warn" if c["enabled"] else "off", "empty") + " <span class='small dim'>all filler</span>"
            if c["enabled"]:
                problems.append(f"Channel {n}: nothing scheduled today (week {today.isocalendar()[1]}): generate the schedule")
        else:
            sch = f"{len(rs)} items <span class='small dim'>{covered * 100 // 86400}% of the day</span>"
        if not sched[n][tomorrow] and rs and c["enabled"]:
            problems.append(f"Channel {n}: nothing scheduled tomorrow")
        # stream
        if not c["enabled"]:
            strm = badge("off", "off air")
        else:
            lvl, why = probes.get(n, ("warn", "no answer"))
            strm = badge(lvl, why if lvl != "ok" else "on air") + f" <span class='small dim'>:{C.HTTP_BASE_PORT + n}</span>"
            if lvl != "ok":
                problems.append(f"Channel {n}: stream {why}")
        # plan checks
        pl = plans[n]
        notes = []
        if not pl:
            notes.append("no plan")
        for b in pl:
            mc = S.moviecat(b["category"])
            mu = S.musiccat(b["category"])
            mx = S.mixcat(b["category"])
            if S.darkcat(b["category"]) is not False:
                pass                                  # off the air: needs nothing from the library
            elif mx is not False:
                if mx.lower() not in {c.lower() for c in cats}:
                    notes.append(f"block #{b['id']}: no shows in {mx!r}")
            elif mu is not False:
                if not musiccount or (mu and mu not in musiccats_):
                    notes.append(f"block #{b['id']}: no music videos" + (f" in {mu!r}" if mu else ""))
            elif S.isinfoblock(b["category"]):
                if not infocount:
                    notes.append(f"block #{b['id']}: no infomercials in the library")
            elif mc is False and b["category"] not in cats:
                notes.append(f"block #{b['id']}: no shows in {b['category']!r}")
            elif mc and mc not in moviecats_:
                notes.append(f"block #{b['id']}: no movies in {mc!r}")
            if b["season"] and seasonnames.get(n) is not None and b["season"] not in seasonnames[n]:
                notes.append(f"block #{b['id']}: season {b['season']!r} doesn't exist")
        if S.planoverlaps(pl):
            notes.append("plan blocks overlap")
        lp = L.logopath(c)
        if lp and not os.path.isfile(lp):
            notes.append("logo file missing")
        if extra:
            notes.append("leftover " + ", ".join(extra))
        if c["enabled"]:
            problems += [f"Channel {n}: {x}" for x in notes if not x.startswith("leftover")]
        rows += (f'<tr class="{"" if c["enabled"] else "dim"}"><td class="num"><b>{n}</b></td>'
                 f'<td><a href="/day/{n}">{e(c["name"])}</a></td><td>{strm}</td><td>{cells[0]}</td><td>{cells[1]}</td>'
                 f'<td>{sch}</td><td class="small">{"<br>".join(e(x) for x in notes)}</td></tr>')

    # services
    svc = ""
    sysok = True
    for unit, label in UNITS:
        info = unitinfo(unit)
        if info is None:
            sysok = False
            break
        if info.get("LoadState") == "not-found":
            svc += f'<tr><td>{e(label)}</td><td class="dim small">{unit}</td><td>{badge("off", "not installed")}</td><td></td><td></td></tr>'
            continue
        active, sub, result = info.get("ActiveState"), info.get("SubState"), info.get("Result")
        if unit.endswith(".timer"):
            lvl = "ok" if active == "active" else "bad"
            state = "waiting" if active == "active" else active
            last, nxt = _ts(info.get("LastTriggerUSec")), _ts(info.get("NextElapseUSecRealtime"))
            detail = (f"last {last}" if last else "never run") + (f" · next {nxt}" if nxt else "")
        elif unit in ("linear-build.service", "linear-guide.service"):
            if active == "activating":
                lvl, state = "warn", "running now"
            elif result == "success" or (result == "" and info.get("ExecMainStatus") == "0"):
                lvl, state = "ok", "last run OK"
            else:
                lvl, state = "bad", f"last run failed ({result}, exit {info.get('ExecMainStatus')})"
            detail = (f"started {_ts(info.get('ExecMainStartTimestamp'))}" if _ts(info.get("ExecMainStartTimestamp"))
                      else "hasn't run since boot")
        else:
            lvl = "ok" if active == "active" and sub == "running" else "bad"
            state = f"{active} ({sub})"
            detail = f"since {_ts(info.get('ActiveEnterTimestamp'))}" if active == "active" else ""
            if unit == "linear-tuner.service" and lvl == "ok":
                detail += tunerusage()
        if lvl == "bad":
            problems.append(f"{label}: {state}")
        svc += (f'<tr><td>{e(label)}</td><td class="dim small">{unit}</td><td>{badge(lvl, state)}</td>'
                f'<td class="small dim">{e(detail)}</td>'
                f'<td><a href="/status/log/{unit.split(".")[0]}">log</a></td></tr>')
    if not sysok:
        svc = '<tr><td class="dim">systemctl isn\'t available here, so service states can\'t be shown.</td></tr>'

    # playout trouble in the last 24 hours
    log, err = journal("linear-playout", lines=4000, since="-24h")
    trouble = [ln for ln in (log or "").splitlines() if TROUBLE.search(ln)]
    troublehtml = (f'<pre class="log">{e(chr(10).join(trouble[-60:]))}</pre>' if trouble else
                   f'<p class="dim">{e(err) if err else "Nothing unusual in the last 24 hours."}</p>')
    if len(trouble) > 20:
        problems.append(f"Playout logged {len(trouble)} warnings or restarts in the last 24 hours")

    # disks
    disks, seen = "", set()
    for label, path in (("Day files", L.MEDIA_ROOT), ("Web data", CFG["datadir"])):
        try:
            du = __import__("shutil").disk_usage(path)
            dev = os.stat(path).st_dev
        except OSError:
            continue
        if dev in seen:
            continue                         # same disk as above
        seen.add(dev)
        pct = du.used / du.total * 100
        lvl = "bad" if du.free < 60e9 else "warn" if pct > 90 else "ok"
        if lvl == "bad":
            problems.append(f"{label} disk: only {du.free / 1e9:.0f} GB free")
        disks += (f'<tr><td>{label}</td><td class="dim small">{e(path)}</td><td>{badge(lvl, f"{du.free / 1e9:.0f} GB free")}</td>'
                  f'<td class="small dim">{du.used / 1e12:.2f} of {du.total / 1e12:.2f} TB used ({pct:.0f}%)</td></tr>')

    # library
    lib = libraryproblems()
    libhtml = []
    if lib["missing"]:
        libhtml.append(f"{len(lib['missing'])} item{'s point' if len(lib['missing']) != 1 else ' points'} at files that are gone: "
                       + ", ".join(f'<a href="/item/{cid}">#{cid}</a>' for cid, _, _ in lib["missing"][:30])
                       + (" …" if len(lib["missing"]) > 30 else ""))
        problems.append(f"{len(lib['missing'])} library file{'s' if len(lib['missing']) != 1 else ''} missing")
    if lib["pending"]:
        libhtml.append(f'{lib["pending"]} items have breaks pending (<a href="/library">run autogen</a>); they air without breaks until then')
    if lib["noeps"]:
        libhtml.append("Shows with no episodes: " + ", ".join(f'<a href="/show/{sid}">{e(t)}</a>' for sid, t in lib["noeps"]))
    if lib["notestcard"]:
        if db("SELECT COUNT(*) FROM content WHERE type = 'bumper'")[0][0]:
            libhtml.append("There's no test card: the ends of gaps are filled with bumpers cut to fit")
        else:
            libhtml.append("There's no test card or bumper: gaps commercials can't fill are left short, "
                           "and day files come out short (out of sync)")
            problems.append("No test card or bumper in the library")
    libhtml = "".join(f"<li>{x}</li>" for x in libhtml) or "<li class='dim'>No problems found.</li>"

    regen = "".join(f'<tr><td>{rg}</td><td>channel {ch}</td><td>{e(nm)}</td><td class="dim small">starts {d}</td>'
                    f'<td>{badge("ok", "done") if done else badge("warn", "due") if rg <= today else ""}</td></tr>'
                    for rg, ch, nm, d, done in sorted(upcoming))

    summary = ('<div class="msg ok">Everything looks fine.</div>' if not problems else
               '<div class="msg err">' + e("\n".join(problems)) + "</div>")
    body = f"""<h1>Status <span class="dim small">{now:%a %Y-%m-%d %H:%M:%S}</span></h1>{summary}
<h2>Channels</h2><div class="panel"><table><tr><th class="num">ch</th><th>name</th><th>stream</th>
<th>today ({today:%a})</th><th>tomorrow ({tomorrow:%a})</th><th>today's schedule</th><th>notes</th></tr>{rows}</table></div>
<h2>Services</h2><div class="panel"><table>{svc}</table></div>
<h2>Disk</h2><div class="panel"><table>{disks or '<tr><td class=dim>-</td></tr>'}</table>
<p class="dim small">A day file is about 20-55 GB; each channel keeps two.</p>
<p class="small">Database: {e(L.dbdescribe())}{dbsize()}</p></div>
<h2>Playout warnings, last 24 hours</h2>{troublehtml}
<h2>Library</h2><div class="panel"><ul>{libhtml}</ul><p class="dim small">Checked {lib['checked']} items (re-checked every 10 minutes).</p></div>
<h2>Season regenerations, next 3 weeks</h2><div class="panel"><table>{regen or '<tr><td class=dim>none due</td></tr>'}</table></div><h2>Credits</h2>{CREDITS}"""
    return layout("Status", body, "status", r.msg, refresh=120)


def page_log(r, unit):
    if f"{unit}.service" not in [u for u, _ in UNITS]:
        raise NotFound()
    lines = intarg(r.q("n") or "300", "lines", 10, 20000)
    trouble = r.q("only") == "1"
    log, err = journal(unit, lines=lines * (10 if trouble else 1))
    text = log or err or ""
    if trouble:
        text = "\n".join(ln for ln in text.splitlines() if TROUBLE.search(ln))
    body = f"""<div class="crumbs"><a href="/status">Status</a></div><h1>{e(unit)} log</h1>
<p><a class="btn" href="?n={lines}">last {lines} lines</a> <a class="btn" href="?n=2000">last 2000</a>
<a class="btn" href="?n={lines}&only=1">only warnings and restarts</a></p>
<pre class="log" id="log">{e(text)}</pre><script>var l=document.getElementById('log');l.scrollTop=l.scrollHeight</script>"""
    return layout(f"{unit} log", body, "status", r.msg)


# ---------------------------------------------------------------------------
# Background jobs (the command-line tools, run as subprocesses)
# ---------------------------------------------------------------------------
class Job:
    pass


def startjob(title, argv, backurl=None, followup=None, sheet=False):
    """argv[0] is one of our scripts. followup = (button label, argv) offered
    when it finishes successfully (e.g. the real run after a dry run)."""
    j = Job()
    with LOCK:
        jid = max(JOBS, default=0) + 1
        JOBS[jid] = j
    j.id, j.title, j.backurl, j.followup = jid, title, backurl, followup
    j.dir = os.path.join(CFG["datadir"], "jobs", str(jid) + "-" + secrets.token_hex(3))
    os.makedirs(j.dir, exist_ok=True)
    j.sheet = os.path.join(j.dir, "sheet.jpg") if sheet else None
    if j.sheet:
        argv = argv + ["--sheet", j.sheet]
    j.argv = argv
    j.log = os.path.join(j.dir, "log.txt")
    j.started, j.ended, j.rc, j.stopped = datetime.now(), None, None, False
    cmd = [sys.executable, "-u", os.path.join(HERE, argv[0]), *argv[1:]]
    logf = open(j.log, "w")
    logf.write("$ " + " ".join(shlex.quote(a) for a in argv) + "\n")
    logf.flush()
    # its own process group, so Stop can end the ffmpeg runs it starts too
    j.proc = subprocess.Popen(cmd, cwd=j.dir, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              start_new_session=True)

    def wait():
        rc = j.proc.wait()
        j.ended = datetime.now()
        if j.stopped and rc != 0:
            logf.write(f"\n--- stopped with the Stop button after {(j.ended - j.started).seconds}s\n")
        logf.close()
        j.rc = rc
    threading.Thread(target=wait, daemon=True).start()
    return jid


def stopjob(j):
    """End the job and everything it started (ffmpeg etc.): SIGTERM to its
    process group, then SIGKILL to whatever is still there after 5 s."""
    import signal
    try:
        pgid = os.getpgid(j.proc.pid)
    except ProcessLookupError:
        return

    def sig(s):
        try:
            os.killpg(pgid, s)
            return True
        except ProcessLookupError:
            return False
    j.stopped = True
    if not sig(signal.SIGTERM):
        return

    def finish():
        time.sleep(5)
        sig(signal.SIGKILL)          # anything ignoring SIGTERM, e.g. a stuck ffmpeg
    threading.Thread(target=finish, daemon=True).start()


def jobstatus(j):
    if j.rc is None:
        return '<span class="tag">running</span>'
    if j.rc == 0:
        return '<span class="tag good">done</span>'
    if getattr(j, "stopped", False):
        return '<span class="tag">stopped</span>'
    return f'<span class="tag bad">failed ({j.rc})</span>'


def page_jobs(r):
    rows = "".join(f'<tr><td class="num dim">{j.id}</td><td><a href="/job/{j.id}">{e(j.title)}</a></td>'
                   f'<td>{j.started:%H:%M:%S}</td><td>{jobstatus(j)}</td></tr>'
                   for j in sorted(JOBS.values(), key=lambda j: -j.id))
    body = f"""<h1>Jobs</h1><div class="panel"><table><tr><th class="num">#</th><th>job</th><th>started</th><th></th></tr>
{rows or '<tr><td colspan=4 class=dim>none since the web service started</td></tr>'}</table></div>"""
    return layout("Jobs", body, "jobs", r.msg, refresh=5 if any(j.rc is None for j in JOBS.values()) else None)


def page_job(r, jid):
    j = JOBS.get(int(jid))
    if not j:
        raise NotFound()
    try:
        with open(j.log, errors="replace") as f:
            log = f.read()
    except OSError:
        log = ""
    if len(log) > 400_000:
        log = "…\n" + log[-400_000:]
    running = j.rc is None
    took = ((j.ended or datetime.now()) - j.started).seconds
    sheet = (f'<h2>Contact sheet</h2><a href="/job/{j.id}/sheet.jpg"><img class="preview" src="/job/{j.id}/sheet.jpg"></a>'
             if j.sheet and os.path.exists(j.sheet) else "")
    follow = ""
    picker = pickpanel(j) if j.followup and j.rc == 0 else ""
    if j.followup and j.rc == 0 and not picker:
        follow = (f'<form method="post" action="/job/{j.id}/followup" class="inline"><button class="go">{e(j.followup[0])}</button></form>')
    stop = (f'<form method="post" action="/job/{j.id}/stop" class="inline"><button class="danger">Stop</button></form>'
            if running else "")
    body = f"""<div class="crumbs"><a href="/jobs">Jobs</a></div><h1>{e(j.title)} {jobstatus(j)}</h1>
<p class="dim">Started {j.started:%Y-%m-%d %H:%M:%S}, {took}s{' so far' if running else ''}.
{f'<a href="{e(j.backurl)}">Back</a>' if j.backurl else ''}</p>
<p>{follow} {stop}</p>{picker}<pre class="log">{e(log)}</pre>{sheet}"""
    return layout(j.title, body, "jobs", r.msg, refresh=2 if running else None)


def jobpieces(j):
    """The pieces a look-through run saved (see splitcoms --save-pieces), or None."""
    if not getattr(j, "pickfrom", None):
        return None
    try:
        with open(os.path.join(j.dir, "pieces.json")) as f:
            return json.load(f)["pieces"]
    except (OSError, ValueError, KeyError):
        return None


def pickpanel(j):
    pieces = jobpieces(j)
    if not pieces:
        return ""

    def note(p):
        if p.get("flag"):
            return f'<span class="tag">{e(p["flag"])}</span>'
        if p.get("dupe"):
            return f'<span class="tag">{e(p["dupe"])}</span>'
        weak = {p.get("cut_in"), p.get("cut_out")} & {"black", "silence"}
        return '<span class="tag good">new</span>' + (' <span class="dim small">one edge was black-only or '
                                                       'silence-only: check it</span>' if weak else "")
    # the split form's category, as each piece's starting category
    fa = j.followup[1] if j.followup else []
    default = fa[fa.index("--category") + 1] if "--category" in fa[:-1] else ""
    rows = "".join(
        f'<tr{" class=dim" if p.get("flag") == "programme" else ""}>'
        f'<td><input type="checkbox" name="n" value="{p["n"]}" form="pick"{" checked" if p.get("add") else ""}'
        f' data-new="{1 if p.get("add") else 0}"></td>'
        f'<td class="num">{p["n"]}</td>'
        f'<td><img src="/job/{j.id}/piece/{p["n"]}.jpg" loading="lazy" width="120" alt="" title="play"'
        f' style="display:block;cursor:pointer;border-radius:3px;background:#000;min-height:40px" onclick="pv({p["n"]})"></td>'
        f'<td class="num">{fmthms(p["start"])}</td>'
        f'<td class="num">{int(round(p["length"])) // 60}:{int(round(p["length"])) % 60:02d}</td>'
        f'<td><input class="s pickcat" name="cat{p["n"]}" form="pick" list="fcats" value="{e(default)}" placeholder="none"></td>'
        f'<td>{note(p)}</td>'
        f'<td><button type="button" class="small" onclick="pv({p["n"]})">▶ play</button></td></tr>'
        for p in pieces)
    return f"""<h2>Choose which to add</h2><div class="panel">
<form id="pick" method="post" action="/job/{j.id}/followup"></form>
<div id="pvbox" style="display:none;position:fixed;right:16px;bottom:16px;z-index:50;width:400px;max-width:calc(100vw - 32px);
background:var(--panel,#1b1b1b);border:1px solid var(--line,#444);border-radius:8px;padding:6px;box-shadow:0 6px 24px rgba(0,0,0,.5)">
<div class="row" style="justify-content:space-between;align-items:center;margin-bottom:4px">
<span id="pvlabel" class="small"></span><button type="button" class="small" onclick="pvclose()" title="close">✕</button></div>
<video id="pv" controls preload="none" style="width:100%;display:block;background:#000"></video></div>
<p class="row"><button type="button" onclick="tick(1)">All</button> <button type="button" onclick="tick(0)">None</button>
<button type="button" onclick="tick(2)">Back to the suggested ones</button>
<span style="margin-left:auto"></span><input id="allcat" class="s" list="fcats" placeholder="category" value="{e(default)}">
<button type="button" onclick="setcats(false)" title="Put this category in every ticked row">Set for ticked</button>
<button type="button" onclick="setcats(true)" title="Add this category to every ticked row's categories">Add to ticked</button></p>
<table style="width:auto"><tr><th></th><th class="num">#</th><th></th><th class="num">start</th><th class="num">length</th><th>category</th><th>notes</th><th></th></tr>{rows}</table>
{datalist("fcats", fillercats())}
<p class="dim small">The ticked ones are the splitter's picks. Tick any piece to add it as a commercial, even one it left
out (a lone piece, a duplicate, an odd length); untick any you don't want. Each one gets the category in its row
(several: separate them with commas; empty = none); “Set for ticked” fills in every ticked row at once. “play” shows the piece exactly as it'll be added, in a player in the corner of the window.
Adding reuses this scan, so it doesn't go through the file again.</p>
<button class="go" form="pick">Add the ticked commercials</button></div>
<script>
function tick(m){{document.querySelectorAll('input[name=n]').forEach(c=>c.checked=m==2?c.dataset.new=="1":!!m)}}
function setcats(add){{const v=document.getElementById('allcat').value.trim();
document.querySelectorAll('input[name=n]:checked').forEach(c=>{{const box=c.closest('tr').querySelector('input.pickcat');
if(!add){{box.value=v;return}}
const have=box.value.split(/[,;]/).map(s=>s.trim()).filter(Boolean);
v.split(/[,;]/).map(s=>s.trim()).filter(Boolean).forEach(x=>{{if(!have.some(h=>h.toLowerCase()==x.toLowerCase()))have.push(x)}});
box.value=have.join(', ')}})}}
function pv(n){{const v=document.getElementById('pv');document.getElementById('pvbox').style.display='';
document.getElementById('pvlabel').textContent='Piece '+n;
document.querySelectorAll('tr.playing').forEach(r=>r.classList.remove('playing'));
const row=document.querySelector('input[name=n][value="'+n+'"]');if(row)row.closest('tr').classList.add('playing');
v.src='/job/{j.id}/piece/'+n+'.mp4';v.play()}}
function pvclose(){{const v=document.getElementById('pv');v.pause();v.removeAttribute('src');v.load();
document.getElementById('pvbox').style.display='none';document.querySelectorAll('tr.playing').forEach(r=>r.classList.remove('playing'))}}
</script>"""


def fmthms(t):
    t = max(float(t), 0)
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:04.1f}"


def piecethumb(jid, n):
    """A small picture from 40% into piece n of a split job (made once, kept in the job's folder)."""
    j = JOBS.get(int(jid))
    pieces = jobpieces(j) if j else None
    p = next((p for p in pieces or [] if p["n"] == n), None)
    if not p or not os.path.isfile(j.pickfrom):
        return None
    out = os.path.join(j.dir, "thumbs", f"{n}.jpg")
    if os.path.exists(out):
        return out
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = out + ".tmp.jpg"
    with THUMBSEM:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{p['start'] + 0.4 * p['length']:.3f}", "-i", j.pickfrom,
                        "-frames:v", "1", "-vf", "yadif,scale=iw*sar:ih,scale=160:-2", "-q:v", "5", tmp],
                       capture_output=True, timeout=60)
    if os.path.exists(tmp):
        os.replace(tmp, out)
        return out
    return None


def piecepreview(jid, n):
    j = JOBS.get(int(jid))
    pieces = jobpieces(j) if j else None
    p = next((p for p in pieces or [] if p["n"] == n), None)
    if not p or not os.path.isfile(j.pickfrom):
        return None
    return makepreview(j.pickfrom, [(p["start"], p["length"])], NOCROP, f"job {jid} piece {n}")


def post_job(r, jid, action):
    j = JOBS.get(int(jid))
    if not j:
        raise NotFound()
    if action == "stop" and j.rc is None:
        stopjob(j)
        raise Redirect(f"/job/{j.id}", "ok", "Stopping.")
    if action == "followup" and j.followup and j.rc == 0:
        label, argv = j.followup
        if jobpieces(j):
            picked = sorted({int(v) for v in r.form.get("n", []) if v.isdigit()})
            if not picked:
                raise Redirect(f"/job/{j.id}", "err", "Nothing ticked, so nothing to add.")
            argv = argv + ["--reuse", os.path.join(j.dir, "pieces.json"), "--pick", ",".join(map(str, picked))]
            cats = {str(n): normcats(r.f(f"cat{n}")) for n in picked if r.has(f"cat{n}")}
            if cats:
                with open(os.path.join(j.dir, "cats.json"), "w") as f:
                    json.dump(cats, f)
                argv += ["--cat-file", os.path.join(j.dir, "cats.json")]
            label = f"Add {len(picked)} commercial{'s' if len(picked) != 1 else ''}"
        j.followup = None                      # only once
        raise Redirect(f"/job/{startjob(label, argv, backurl=j.backurl)}")
    raise Redirect(f"/job/{j.id}")


# ---------------------------------------------------------------------------
# Picking files on the server
# ---------------------------------------------------------------------------
def _allowed(path):
    real = os.path.realpath(path)
    return any(real == root or real.startswith(root.rstrip("/") + "/") for root in CFG["roots"])


def page_browse(r):
    backurl = r.q("back") or "/"
    if not backurl.startswith("/"):
        backurl = "/"
    dirsonly = r.q("dirs") == "1"
    images = r.q("images") == "1"
    exts = IMAGE_EXT if images else VIDEO_EXT
    keep = f"&images=1" if images else ""
    d = r.q("dir") or CFG["roots"][0]
    if not os.path.isdir(d):
        d = os.path.dirname(d) if os.path.isdir(os.path.dirname(d)) else CFG["roots"][0]
    if not _allowed(d):
        d = CFG["roots"][0]
    d = os.path.realpath(d)
    try:
        names = sorted(os.listdir(d), key=str.lower)
    except OSError as ex:
        names = []
        err = str(ex)
    else:
        err = ""
    sep = "&" if "?" in backurl else "?"
    rows = ""
    parent = os.path.dirname(d)
    if d not in CFG["roots"] and _allowed(parent):
        rows += f'<tr><td><a href="/browse?dir={q(parent)}&back={q(backurl)}&dirs={int(dirsonly)}{keep}">⬑ ..</a></td><td></td></tr>'
    for nm in names:
        if nm.startswith("."):
            continue
        p = os.path.join(d, nm)
        if os.path.isdir(p):
            pickit = f' <a class="btn" href="{e(backurl)}{sep}pick={q(p)}">use this folder</a>' if dirsonly else ""
            rows += f'<tr><td><a href="/browse?dir={q(p)}&back={q(backurl)}&dirs={int(dirsonly)}{keep}">📁 {e(nm)}</a></td><td>{pickit}</td></tr>'
        elif not dirsonly and os.path.splitext(nm)[1].lower() in exts:
            try:
                size = os.path.getsize(p) / 1e9
            except OSError:
                size = 0
            rows += (f'<tr><td><a href="{e(backurl)}{sep}pick={q(p)}">{"🖼" if images else "🎞"} {e(nm)}</a></td>'
                     f'<td class="dim num">{size * 1000:.1f} MB</td></tr>' if images else
                     f'<tr><td><a href="{e(backurl)}{sep}pick={q(p)}">🎞 {e(nm)}</a></td><td class="dim num">{size:.2f} GB</td></tr>')
    roots = " ".join(f'<a class="btn" href="/browse?dir={q(rt)}&back={q(backurl)}&dirs={int(dirsonly)}{keep}">{e(rt)}</a>' for rt in CFG["roots"])
    use = f'<p><a class="btn go" href="{e(backurl)}{sep}pick={q(d)}">Use {e(d)}</a></p>' if dirsonly else ""
    body = f"""<h1>Pick a {'folder' if dirsonly else 'logo image' if images else 'video file'}</h1><p>{roots}</p>
<p class="dim">{e(d)}</p>{use}{'<div class="msg err">' + e(err) + '</div>' if err else ''}
<div class="panel"><table>{rows or '<tr><td class=dim>nothing here</td></tr>'}</table></div>
<p><a href="{e(backurl)}">Cancel</a></p>"""
    return layout("Browse", body, "library", r.msg)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
ROUTES = [
    ("GET", r"/", page_channels), ("POST", r"/channels/add", post_channel_add),
    ("GET", r"/channel/(\d+)", page_channel), ("POST", r"/channel/(\d+)/edit", post_channel_edit),
    ("POST", r"/channel/(\d+)/remove", post_channel_remove), ("POST", r"/channel/(\d+)/logo", post_channel_logo),
    ("POST", r"/channel/(\d+)/playlist", post_channel_playlist),
    ("GET", r"/plan/(\d+)", page_plan), ("POST", r"/plan/(\d+)/add", post_plan_add),
    ("POST", r"/plan/(\d+)/edit/(\d+)", post_plan_edit), ("POST", r"/plan/(\d+)/remove/(\d+)", post_plan_remove),
    ("POST", r"/plan/(\d+)/generate", post_plan_generate),
    ("GET", r"/seasons/(default|\d+)", page_seasons),
    ("POST", r"/seasons/(default|\d+)/(add|edit|remove|copy|revert)", post_season),
    ("GET", r"/library", page_library), ("POST", r"/tools", post_tools),
    ("GET", r"/shows", page_shows), ("POST", r"/shows/add", post_show_add),
    ("GET", r"/show/(\d+)", page_show), ("POST", r"/show/(\d+)/(edit|autogen|autocrop|episodes|addep|removeeps|remove)", post_show),
    ("GET", r"/movies", page_movies), ("POST", r"/movies/add", post_movie_add),
    ("GET", r"/fillers/(\w+)", page_fillers), ("POST", r"/fillers/(\w+)/add", post_filler_add),
    ("POST", r"/fillers/musicvideo/wide", post_musicwide), ("POST", r"/fillers/musicvideo/widebulk", post_musicwidebulk),
    ("POST", r"/fillers/(\w+)/category", post_filler_category),
    ("POST", r"/fillers/commercial/seasons", post_seasons),
    ("POST", r"/infomercials/bulk", post_infobulk), ("POST", r"/musicvideos/bulk", post_musicbulk),
    ("GET", r"/item/(\d+)", page_item), ("POST", r"/item/(\d+)/(edit|autocrop|remove|nudge|split|autogen)", post_item),
    ("GET", r"/splitcoms", page_splitcoms), ("POST", r"/splitcoms", post_splitcoms),
    ("GET", r"/jobs", page_jobs), ("GET", r"/job/(\d+)", page_job),
    ("POST", r"/job/(\d+)/(stop|followup)", post_job),
    ("GET", r"/browse", page_browse),
    ("GET", r"/show/(\d+)/meta", page_show_meta), ("POST", r"/show/(\d+)/meta/apply", post_show_meta_apply),
    ("GET", r"/item/(\d+)/meta", page_item_meta), ("POST", r"/item/(\d+)/meta/apply", post_item_meta_apply),
    ("GET", r"/movies/meta", page_movies_meta), ("POST", r"/movies/meta/apply", post_movies_meta_apply),
    ("GET", r"/now", page_now), ("GET", r"/day/(\d+)", page_day), ("GET", r"/day/(\d+)/pick", page_pick),
    ("GET", r"/status", page_status), ("GET", r"/status/log/([\w-]+)", page_log),
    ("POST", r"/day/(\d+)/edit", post_day_edit), ("POST", r"/day/(\d+)/rebuild", post_day_rebuild),
]
ROUTES = [(m, re.compile(p + "$"), fn) for m, p, fn in ROUTES]

LOGIN = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Log in - Linear TV</title><style>{css}</style></head><body><form class="login" method="post" action="/login">
<div class="logo" style="font-weight:800;letter-spacing:.12em;color:var(--acc);font-size:20px;margin-bottom:16px">LINEAR TV</div>
{err}<p><input type="password" name="password" class="xl" placeholder="Password" autofocus required></p>
<input type="hidden" name="next" value="{next}"><button class="go">Log in</button></form></body></html>"""


class Req:
    def __init__(self, handler, form):
        self.h = handler
        u = urllib.parse.urlsplit(handler.path)
        self.path = u.path
        self.query = urllib.parse.parse_qs(u.query, keep_blank_values=True)
        self.form = form
        self.msg = self.q("m")

    def q(self, k):
        return self.query.get(k, [""])[0]

    def f(self, k):
        return self.form.get(k, [""])[0]

    def has(self, k):
        return k in self.form


class Handler(BaseHTTPRequestHandler):
    server_version = "lineartv-web"

    def log_message(self, fmt, *args):
        if CFG.get("verbose"):
            super().log_message(fmt, *args)

    def _authed(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and goodtoken(v):
                return True
        return False

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=()):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store" if ctype.startswith("text/html") else "private, max-age=3600")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _sendfile(self, path, ctype):
        """A file, with byte ranges (browsers need them to seek in a video)."""
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _redirect(self, url, headers=()):
        self.send_response(303)
        self.send_header("Location", url)
        self.send_header("Content-Length", "0")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()

    def _sameorigin(self):
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if not origin:
            return True
        return urllib.parse.urlsplit(origin).netloc == self.headers.get("Host")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        self._handle("GET", {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            return self._send(413, "too big")
        body = self.rfile.read(n).decode("utf-8", "replace")
        self._handle("POST", urllib.parse.parse_qs(body, keep_blank_values=True))

    def _handle(self, method, form):
        r = Req(self, form)
        try:
            if r.path == "/login":
                return self._login(r, method)
            if method == "POST" and not self._sameorigin():
                return self._send(403, "cross-site request refused", "text/plain")
            if not self._authed():
                if method == "GET" and not r.path.startswith(("/thumb/", "/job/")):
                    return self._redirect("/login?next=" + q(self.path))
                return self._redirect("/login")
            if r.path == "/logout" and method == "POST":
                return self._redirect("/login", [("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")])
            m = re.fullmatch(r"/thumb/(\d+)\.jpg", r.path)
            if m and method == "GET":
                p = thumb(m.group(1), r.q("box") == "1")
                if not p:
                    return self._send(404, "no preview", "text/plain")
                with open(p, "rb") as f:
                    return self._send(200, f.read(), "image/jpeg")
            m = re.fullmatch(r"/preview/(\d+)/(all|part|cut|start|end)/(\d+)\.mp4", r.path)
            if m and method == "GET":
                p = preview(m.group(1), m.group(2), int(m.group(3)))
                if not p:
                    return self._send(404, "no preview", "text/plain")
                return self._sendfile(p, "video/mp4")
            m = re.fullmatch(r"/job/(\d+)/piece/(\d+)\.jpg", r.path)
            if m and method == "GET":
                p = piecethumb(m.group(1), int(m.group(2)))
                if not p:
                    return self._send(404, "no picture", "text/plain")
                return self._sendfile(p, "image/jpeg")
            m = re.fullmatch(r"/job/(\d+)/piece/(\d+)\.mp4", r.path)
            if m and method == "GET":
                p = piecepreview(m.group(1), int(m.group(2)))
                if not p:
                    return self._send(404, "no preview", "text/plain")
                return self._sendfile(p, "video/mp4")
            m = re.fullmatch(r"/channel/(\d+)/logo\.jpg", r.path)
            if m and method == "GET":
                p = logopreview(m.group(1))
                if not p:
                    return self._send(404, "no logo", "text/plain")
                with open(p, "rb") as f:
                    return self._send(200, f.read(), "image/jpeg")
            m = re.fullmatch(r"/job/(\d+)/sheet\.jpg", r.path)
            if m and method == "GET":
                j = JOBS.get(int(m.group(1)))
                if not j or not j.sheet or not os.path.exists(j.sheet):
                    raise NotFound()
                with open(j.sheet, "rb") as f:
                    return self._send(200, f.read(), "image/jpeg")
            for meth, rx, fn in ROUTES:
                m = rx.fullmatch(r.path)
                if m and meth == method:
                    return self._send(200, fn(r, *m.groups()))
            raise NotFound()
        except Redirect as rd:
            self._redirect(rd.url)
        except JSONReply as jr:
            import json as _json
            self._send(200, _json.dumps(jr.data), "application/json")
        except NotFound:
            self._send(404, layout("Not found", "<h1>Not found</h1><p><a href='/'>Channels</a></p>"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (Exception, SystemExit):         # SystemExit: the database layer's "missing column" and the like
            tb = traceback.format_exc()
            print(tb, file=sys.stderr, flush=True)
            self._send(500, layout("Error", f"<h1>Something went wrong</h1><pre class='log'>{e(tb)}</pre>"))

    def _login(self, r, method):
        nxt = r.f("next") or r.q("next") or "/"
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        if method == "POST":
            if hmac.compare_digest(r.f("password").encode(), CFG["password"].encode()):
                return self._redirect(nxt, [("Set-Cookie", f"{COOKIE}={maketoken()}; Path=/; Max-Age={SESSION_DAYS * 86400}; "
                                                           "HttpOnly; SameSite=Strict")])
            time.sleep(1.5)
            return self._send(401, LOGIN.format(css=CSS, next=e(nxt), err='<div class="msg err">Wrong password.</div>'))
        return self._send(200, LOGIN.format(css=CSS, next=e(nxt), err=""))


def _datadir(given):
    for d in ([given] if given else [os.environ.get("LINEARTV_WEB_DATA"), "/var/lib/lineartv-web",
                                     os.path.expanduser("~/.local/state/lineartv-web")]):
        if not d:
            continue
        try:
            os.makedirs(os.path.join(d, "thumbs"), exist_ok=True)
            os.makedirs(os.path.join(d, "jobs"), exist_ok=True)
            if os.access(d, os.W_OK):
                return d
        except OSError:
            continue
    raise SystemExit("no writable data folder (give --datadir)")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="web.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=int(os.environ.get("LINEARTV_WEB_PORT", DEFAULT_PORT)))
    ap.add_argument("--bind", default=os.environ.get("LINEARTV_WEB_BIND", "0.0.0.0"),
                    help="address to listen on (default all; e.g. the server-VLAN address)")
    ap.add_argument("--datadir", help="for preview frames and job logs (default /var/lib/lineartv-web)")
    ap.add_argument("--browse-root", action="append",
                    help="folder the file picker may show (repeatable; default /tank/media)")
    ap.add_argument("--verbose", action="store_true", help="log every request")
    a = ap.parse_args(argv)
    pw = os.environ.get("LINEARTV_WEB_PASS")
    if not pw:
        raise SystemExit("set LINEARTV_WEB_PASS (e.g. in /etc/lineartv.env) to the password for the web interface")
    CFG.update(password=pw, datadir=_datadir(a.datadir), verbose=a.verbose,
               roots=[os.path.realpath(p) for p in (a.browse_root or ["/tank/media"])])
    CFG["secret"] = _secret(CFG["datadir"])
    httpd = ThreadingHTTPServer((a.bind, a.port), Handler)
    httpd.daemon_threads = True
    print(f"web.py: http://{a.bind if a.bind != '0.0.0.0' else '<this server>'}:{a.port}/ "
          f"(data in {CFG['datadir']})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
