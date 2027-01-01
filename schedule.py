#!/usr/bin/python3
"""Linear TV schedule: generate it automatically from each channel's plan,
and adjust it by hand.

    schedule.py plan list   CHANNEL                     the plan: which category airs when
    schedule.py plan add    CHANNEL DAYS HH:MM-HH:MM CATEGORY [--season NAME]
    schedule.py plan edit   CHANNEL BLOCK_ID [--days D] [--time T] [--category C] [--season S]
    schedule.py plan remove CHANNEL BLOCK_ID

    schedule.py generate CHANNEL WEEK_FROM WEEK_TO      automatic schedule from the plan
    schedule.py generate CHANNEL --season START_WEEK    the same for one whole season
    schedule.py seasons list   CHANNEL|default          seasons and when each regenerates
    schedule.py seasons add    CHANNEL|default START-END NAME
    schedule.py seasons edit   CHANNEL|default NAME [--weeks START-END] [--name NEW]
    schedule.py seasons remove CHANNEL|default NAME
    schedule.py seasons copy   default CHANNEL         give a channel its own copy to change
    schedule.py now      [CHANNEL...]                   what's on now and next (every enabled channel)
    schedule.py list     CHANNEL DATE                   a day's lineup, gaps and overlaps
    schedule.py find     TEXT                           content IDs by show/episode/movie title
    schedule.py replace  CHANNEL DATE HH:MM CONTENTID   put a specific episode/movie in a slot
    schedule.py add      CHANNEL DATE HH:MM CONTENTID   add something at a time
    schedule.py remove   CHANNEL DATE HH:MM             empty a slot (filler airs there)
    schedule.py move     CHANNEL DATE HH:MM NEW_HH:MM [--to-date DATE]
    schedule.py swap     CHANNEL DATE HH:MM HH:MM [--other-date DATE]

The schedule is a yearly cycle of ISO weeks (Monday-Sunday) that repeats
every year. A DATE (YYYY-MM-DD, "today" or "tomorrow") just picks its week
and weekday, so an edit applies to that week every year until changed.

Seasons live in the database: a shared default set, which any channel can
replace with its own. A season is START-END weeks, e.g. 40-8 (wraps into the
next year), or just START to run until the next season. The nightly job
regenerates a season REGEN_DAYS days before it starts, so it isn't a straight
rerun of last year.

Edits change that week's rows directly. They last until the season is next
regenerated (once a year), so next year's airing is fresh. Editing a week
whose season hasn't been regenerated yet for its next airing gives a warning,
because that regeneration would wipe the edit.

Day files for today and tomorrow are already built; after editing those days,
add --rebuild (or run "playout.py build CHANNEL DATE") for the change to air.
Needs LINEARTV_SQLITE (or, for MariaDB, LINEARTV_DB_PASS) in the environment.
"""
import argparse
import random
import re
import sys
from datetime import date as _date, datetime, timedelta

from lineartv import (dbquery, dbexec, getmaxid, dateinfo, dayschedule, DAYNAMES,
                      allchannels, requirechannel, hascat, catset, catlist, adtags, dashvalues, getchannel)


# ---------------------------------------------------------------------------
# Dates, times and rows
# ---------------------------------------------------------------------------
def parsedate(text):
    today = datetime.now().date()
    if text == "today":
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    return datetime.strptime(text, "%Y-%m-%d").date()


def hmtosec(hhmm):
    """'06:30' -> 23400. '24:00' -> 86400."""
    h, m = hhmm.strip().split(":")[:2]
    secs = int(h) * 3600 + int(m) * 60
    if not 0 <= secs <= 86400 or not 0 <= int(m) < 60:
        raise ValueError(f"bad time {hhmm!r}")
    return secs


def fmt(secs):
    secs = int(secs)
    return f"{secs // 3600:02d}:{(secs % 3600) // 60:02d}"


def rowat(channel, date, hhmm):
    """The schedule row starting at hhmm on that date's week and weekday."""
    start = hmtosec(hhmm)
    for r in dayschedule(channel, date):
        if r["start"] == start:
            return r
    raise SystemExit(f"nothing scheduled on channel {channel} at {hhmm} on {date} "
                     f"(see: schedule.py list {channel} {date})")


def title(r):
    t = r["showtitle"] or "?"
    if r["episodetitle"]:
        t += " - " + r["episodetitle"]
    if r["seasonid"] is not None and r["episodeid"] is not None:
        t += f" (S{r['seasonid']}E{r['episodeid']})"
    return t


def contentfields(contentid):
    """Schedule fields for a content id (an episode or a movie)."""
    rows = dbquery("SELECT id, type, showid, seasonid, episodeid, title, description, timeslotlen "
                   "FROM content WHERE id = %s", (int(contentid),))
    if not rows:
        raise SystemExit(f"no content with id {contentid} (try: schedule.py find TITLE)")
    cid, ctype, showid, seasonid, episodeid, ctitle, desc, slotlen = rows[0]
    if ctype not in ("show", "movie", "infomercial"):
        raise SystemExit(f"content {contentid} is a {ctype}; only episodes, movies and infomercials can be scheduled")
    if not slotlen:
        raise SystemExit(f"content {contentid} has no time slot length")
    f = {"type": ctype, "contentid": cid, "length": int(slotlen), "episodedes": desc}
    if ctype == "show":
        show = dbquery("SELECT title FROM shows WHERE id = %s", (showid,))
        f.update(showid=showid, seasonid=seasonid, episodeid=episodeid,
                 showtitle=show[0][0] if show else None, episodetitle=ctitle)
    else:
        f.update(showid=None, seasonid=None, episodeid=None, showtitle=ctitle, episodetitle=None)
    return f


_KEEP = set()          # (week, day)s a generate run leaves as they are (--keep-today)


def addsched(channel, date_or_week, startsec, fields, category, day=None):
    """Insert one schedule row. date_or_week is a date, or a week number
    when day is given (used by generate). Returns None, inserting nothing,
    for a day a generate run is keeping."""
    if day is None:
        week, day = dateinfo(date_or_week)
    else:
        week = date_or_week
        if (int(week), day) in _KEEP:
            return None
    startsec = int(startsec)
    newid = getmaxid('id', 'schedule')
    dbexec("INSERT INTO schedule (id, channel, day, type, showid, seasonid, episodeid, contentid, "
           "showtitle, episodetitle, episodedes, category, week, hour, minute, length) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
           (newid, int(channel), day, fields["type"], fields.get("showid"), fields.get("seasonid"),
            fields.get("episodeid"), fields.get("contentid"), fields.get("showtitle"),
            fields.get("episodetitle"), fields.get("episodedes"), category, week,
            startsec // 3600, (startsec % 3600) // 60, fields.get("length")))
    return newid


def setfields(rowid, fields):
    dbexec("UPDATE schedule SET type = %s, showid = %s, seasonid = %s, episodeid = %s, contentid = %s, "
           "showtitle = %s, episodetitle = %s, episodedes = %s, length = %s WHERE id = %s",
           (fields["type"], fields.get("showid"), fields.get("seasonid"), fields.get("episodeid"),
            fields.get("contentid"), fields.get("showtitle"), fields.get("episodetitle"),
            fields.get("episodedes"), fields.get("length"), rowid))


def rowfields(r):
    """The content part of an existing row, to copy elsewhere (move/swap)."""
    full = dbquery("SELECT type, showid, seasonid, episodeid, contentid, showtitle, episodetitle, "
                   "episodedes, length FROM schedule WHERE id = %s", (r["id"],))[0]
    keys = ("type", "showid", "seasonid", "episodeid", "contentid", "showtitle",
            "episodetitle", "episodedes", "length")
    return dict(zip(keys, full))


YEARDAYS = 53 * 7      # the schedule repeats yearly, by ISO week and weekday
SPREAD = 7 * 86400     # anyepisode: a serial skips episodes airing this close to the slot


def _yearpos(week, day):
    """A schedule row's place in the yearly cycle, in days."""
    d = (day or "")[:3].lower()
    return (int(week) - 1) * 7 + (DAYNAMES.index(d) if d in DAYNAMES else 0)


PERSLOT_MAX = 4


def slotshare(slot, perslot):
    """(episodes, seconds each is listed for) in one slot of a show: its
    episodes per slot (None = 1), each listed at a whole-minute share (the
    last one takes what's left)."""
    n = max(1, min(int(perslot or 1), PERSLOT_MAX))
    step = (int(slot) // n) // 60 * 60
    return (n, step) if n > 1 and step >= 60 else (1, int(slot))


def perslotval(value):
    """Episodes per slot from what was typed: None for one ('', 1), else 2-4.
    SystemExit if it isn't."""
    v = str(value).strip() if value is not None else ""
    if v in ("", "0", "1"):
        return None
    if not v.isdigit() or not 2 <= int(v) <= PERSLOT_MAX:
        raise SystemExit(f"episodes per slot: 1 to {PERSLOT_MAX}, not {value!r}")
    return int(v)


def anyepisode(ch, date, time, showid, skip=None):
    """The episode of a show to put in a slot when no particular one is
    asked for. A serial show gets the episode after the one it aired last
    (before this slot) on the channel, so the story carries on. Any other
    show gets the episode it has gone longest without, counting airings
    before and after the slot (never-aired ones first, a random one of
    those). A serial skips episodes that air within a week of the slot
    (no repeat the same day); if every one does, the other rule applies. skip: the schedule row being replaced, left out of the count.
    Returns a content id; SystemExit if the show has no episodes."""
    sh = dbquery("SELECT id, title, timeslotlen, serial FROM shows WHERE id = %s", (int(showid),))
    if not sh:
        raise SystemExit(f"no show with id {showid}")
    sid, title, slot, serial = sh[0]
    eps = list(geteps(sid, slot, "none")) if slot else []
    if not eps:     # none at the show's slot length: any of its episodes
        eps = list(dbquery("SELECT id,showid,seasonid,episodeid,timeslotlen,title,description FROM content "
                           "WHERE showid = %s AND type = 'show' AND timeslotlen > 0 ORDER BY seasonid, episodeid",
                           (sid,)))
    if not eps:
        raise SystemExit(f"{title} has no episodes")
    eps.sort(key=lambda e: (e[2] or 0, e[3] or 0))
    week, day = dateinfo(date)
    here = _yearpos(week, day) * 86400 + hmtosec(time)
    whole = YEARDAYS * 86400
    offsets = {}            # content id -> [seconds from this slot, -half year .. +half year]
    for rid, cid, w, d, h, m in dbquery("SELECT id, contentid, week, day, hour, minute FROM schedule "
                                        "WHERE channel = %s AND showid = %s AND type = 'show'", (int(ch), sid)):
        if rid == skip or cid is None:
            continue
        off = (_yearpos(w, d) * 86400 + int(h) * 3600 + int(m) * 60 - here) % whole
        if off > whole // 2:
            off -= whole
        offsets.setdefault(cid, []).append(off)
    ids = [e[0] for e in eps]
    gap = {cid: min(abs(o) for o in offsets[cid]) if cid in offsets else float("inf") for cid in ids}
    if serial == 1:
        before = [(max(o for o in offs if o < 0), cid) for cid, offs in offsets.items()
                  if cid in ids and any(o < 0 for o in offs)]
        first = ids.index(max(before)[1]) + 1 if before else 0
        # in order from there, skipping any that air within a week of the slot
        for i in range(len(ids)):
            cid = ids[(first + i) % len(ids)]
            if gap[cid] >= SPREAD:
                return cid
    best = max(gap.values())
    return random.choice([cid for cid in ids if gap[cid] == best])


def schedit(cmd, ch, date, time, contentid=None, newtime=None, newdate=None, othertime=None, otherdate=None,
            showid=None):
    """One hand edit of a day's schedule: replace / add / remove / move /
    swap. Returns the dates it touched. Raises SystemExit or ValueError
    with the reason if it can't be done. For replace and add, showid in
    place of contentid: an episode of that show is chosen (anyepisode)."""
    touched = [date]
    if cmd in ("replace", "add") and contentid is None:
        if showid is None:
            raise SystemExit("give an episode (content id) or a show")
        skip = rowat(ch, date, time)["id"] if cmd == "replace" else None
        contentid = anyepisode(ch, date, time, showid, skip)
        f = contentfields(contentid)
        print(f"picked {f['showtitle']} S{(f['seasonid'] or 0):02d}E{(f['episodeid'] or 0):02d} "
              f"{f['episodetitle'] or ''} (#{contentid})".rstrip())
    if cmd == "replace":
        r = rowat(ch, date, time)
        f = contentfields(contentid)
        was = rowshow(r)
        if f.get("showid") is not None and f["showid"] == was and r.get("length") and r["length"] < f["length"]:
            f["length"] = r["length"]        # another episode in its share of a slot (e.g. :15-:30)
        setfields(r["id"], f)
        if showid is not None and was != int(showid):
            fillshare(ch, date, r["start"], showid, r["id"])
    elif cmd == "add":
        start = hmtosec(time)
        if start >= 86400:
            raise SystemExit("a slot can't start at 24:00")
        if any(r["start"] == start for r in dayschedule(ch, date)):
            raise SystemExit(f"something already starts at {time}; use replace instead")
        rid = addsched(ch, date, start, contentfields(contentid), "added")
        if showid is not None:
            fillshare(ch, date, start, showid, rid)
    elif cmd == "remove":
        r = rowat(ch, date, time)
        dbexec("DELETE FROM schedule WHERE id = %s", (r["id"],))
    elif cmd == "move":
        r = rowat(ch, date, time)
        newdate = newdate or date
        newstart = hmtosec(newtime)
        if newstart >= 86400:
            raise SystemExit("a slot can't start at 24:00")
        if any(x["start"] == newstart and x["id"] != r["id"] for x in dayschedule(ch, newdate)):
            raise SystemExit(f"something already starts at {newtime} on {newdate}; "
                             "remove or move it first, or use swap")
        week, day = dateinfo(newdate)
        dbexec("UPDATE schedule SET week = %s, day = %s, hour = %s, minute = %s WHERE id = %s",
               (week, day, newstart // 3600, (newstart % 3600) // 60, r["id"]))
        touched.append(newdate)
    elif cmd == "swap":
        otherdate = otherdate or date
        r1 = rowat(ch, date, time)
        r2 = rowat(ch, otherdate, othertime)
        if r1["id"] == r2["id"]:
            raise SystemExit("that's the same slot")
        f1, f2 = rowfields(r1), rowfields(r2)
        setfields(r1["id"], f2)
        setfields(r2["id"], f1)
        touched.append(otherdate)
    else:
        raise SystemExit(f"unknown edit {cmd!r}")
    return sorted(set(touched))


def rowshow(r):
    """The show id of a schedule row's episode (None for anything else)."""
    if not r.get("contentid"):
        return None
    row = dbquery("SELECT showid FROM content WHERE id = %s AND type = 'show'", (r["contentid"],))
    return row[0][0] if row else None


def fillshare(ch, date, start, showid, rowid):
    """After a show with several episodes per slot was put in a slot by hand
    (replace/add with a show): list the first at its share of the slot and
    add the others after it, each an episode picked as anyepisode does,
    where nothing else starts in the slot."""
    sh = dbquery("SELECT timeslotlen, perslot FROM shows WHERE id = %s", (int(showid),))
    if not sh or not sh[0][0]:
        return
    n, step = slotshare(sh[0][0], sh[0][1])
    if n < 2:
        return
    taken = {r["start"] for r in dayschedule(ch, date) if r["id"] != rowid}
    if any(start < t < start + int(sh[0][0]) for t in taken):
        print(f"note: something else already airs within this {int(sh[0][0]) // 60}-minute slot, so only one "
              f"episode was put in it")
        return
    dbexec("UPDATE schedule SET length = %s WHERE id = %s", (step, rowid))
    for k in range(1, n):
        t = start + step * k
        cid = anyepisode(ch, date, f"{t // 3600:02d}:{(t % 3600) // 60:02d}", showid)
        f = dict(contentfields(cid), length=step if k < n - 1 else int(sh[0][0]) - step * k)
        addsched(ch, date, t, f, "added")
        print(f"and {f['showtitle']} S{(f['seasonid'] or 0):02d}E{(f['episodeid'] or 0):02d} "
              f"{f['episodetitle'] or ''} (#{cid}) at {t // 3600:02d}:{(t % 3600) // 60:02d}".rstrip())


# ---------------------------------------------------------------------------
# Showing a day
# ---------------------------------------------------------------------------
def showday(channel, date):
    week, day = dateinfo(date)
    rows = dayschedule(channel, date)
    season = seasonof(channel, week)
    print(f"Channel {channel} - {day.capitalize()} {date} (week {week}"
          + (f", {season[1]}" if season else "") + ")")
    pos = 0
    for i, r in enumerate(rows):
        if r["start"] > pos:
            print(f"   {fmt(pos)}-{fmt(r['start'])}  {'':6} (gap - filler)")
        end = r["start"] + r["length"]
        cid = f"#{r['contentid']}" if r["contentid"] else ""
        print(f"   {fmt(r['start'])}-{fmt(end)}  {r['type']:6} {title(r)}  {cid}")
        if i + 1 < len(rows) and end > rows[i + 1]["start"]:
            print(f"   !! overlaps the next slot by {(end - rows[i + 1]['start']) // 60} min "
                  "- the next one will start late")
        pos = max(pos, end)
    if pos < 86400:
        print(f"   {fmt(pos)}-24:00  {'':6} (gap - filler)")
    elif pos > 86400:
        print(f"   !! runs {(pos - 86400) // 60} min past midnight - the end will be cut off")


def finishedit(channel, dates, rebuild):
    """After an edit: show the day(s), and deal with day files already built."""
    today = datetime.now().date()
    for date in sorted(set(dates)):
        print()
        showday(channel, date)
        if date in (today, today + timedelta(days=1)):
            if rebuild:
                import playout
                playout.buildday(channel, date)
                if date == today:
                    print("\nToday's file is rebuilt; the channel switches to it within a few seconds.")
            else:
                print(f"\nNote: the {date} day file is already built. To air this change run\n"
                      f"  python3 playout.py build {channel} {date}"
                      + ("\n(the channel switches to the new file within a few seconds)" if date == today else ""))


def replaceairings(contentids):
    """Before items are removed from the library: give each scheduled airing
    of them another episode of the same show with the same slot length (the
    one scheduled least, so repeats stay spread out), or drop the airing (its
    time gets filler) when there's none, as for movies. Returns
    (replaced, dropped, built): built is the (channel, date) day files already
    made (today, tomorrow) that still have the removed ones until rebuilt."""
    ids = {int(i) for i in contentids}
    if not ids:
        return 0, 0, []
    ph = ", ".join(["%s"] * len(ids))
    rows = dbquery(f"SELECT id, channel, week, day, showid, length, type, contentid FROM schedule "
                   f"WHERE contentid IN ({ph}) ORDER BY week, day, hour, minute", tuple(ids))
    count = {cid: n for cid, n in dbquery("SELECT contentid, COUNT(*) FROM schedule "
                                          "WHERE contentid IS NOT NULL GROUP BY contentid")}
    today = datetime.now().date()
    near = {dateinfo(d): d for d in (today, today + timedelta(days=1))}
    built, cands = set(), {}
    replaced = dropped = 0
    for rid, ch, week, day, showid, length, stype, old in rows:
        d = near.get((week, day))
        if d:
            built.add((int(ch), d))
        eps = []
        if stype == "show" and showid is not None:
            if length is None:
                got = dbquery("SELECT timeslotlen FROM content WHERE id = %s", (old,))
                length = got[0][0] if got else None
            key = (showid, length)
            if key not in cands:
                cands[key] = [ep for ep in dbquery(
                    "SELECT id, showid, seasonid, episodeid, timeslotlen, title, description FROM content "
                    "WHERE showid = %s AND type = 'show' AND timeslotlen = %s", (showid, length)) if ep[0] not in ids]
            eps = cands[key]
        if eps:
            least = min(count.get(ep[0], 0) for ep in eps)
            ep = random.choice([x for x in eps if count.get(x[0], 0) == least])
            count[ep[0]] = count.get(ep[0], 0) + 1
            dbexec("UPDATE schedule SET contentid = %s, seasonid = %s, episodeid = %s, episodetitle = %s, "
                   "episodedes = %s WHERE id = %s", (ep[0], ep[2], ep[3], ep[5], ep[6], rid))
            replaced += 1
        else:
            dbexec("DELETE FROM schedule WHERE id = %s", (rid,))
            dropped += 1
    return replaced, dropped, sorted(built)


# ---------------------------------------------------------------------------
# Automatic schedule generation (from the plan)
# ---------------------------------------------------------------------------
def geteps(showid, timeslotlen, seasonid):
    if seasonid == "none":
        query = ("SELECT id,showid,seasonid,episodeid,timeslotlen,title,description FROM content "
                 "WHERE showid = %s AND timeslotlen = %s ORDER BY seasonid, episodeid")
        return dbquery(query, (showid, timeslotlen))
    query = ("SELECT id,showid,seasonid,episodeid,timeslotlen,title,description FROM content "
             "WHERE showid = %s AND seasonid = %s AND timeslotlen = %s ORDER BY seasonid, episodeid")
    return dbquery(query, (showid, seasonid, timeslotlen))


# A multi-part story: titles ending in a part marker, like "(Part 1)", "Part 2",
# "Pt. 3", "(1)", "1 of 2", "Part One", "Part II".
_PARTWORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
              "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}
_PARTNUM = r"(?:\d{1,2}|one|two|three|four|five|six|i{1,3}|iv|vi?)"
PART_RE = re.compile(
    r"^(?P<base>.*?)[\s,:;\-\u2013\u2014]*(?:"
    r"[(\[]\s*(?:part|pt\.?)?\s*(?P<a>" + _PARTNUM + r")(?:\s*of\s*(?P<ma>\d{1,2}))?\s*[)\]]"
    r"|(?:part|pt\.?)\s*(?P<b>" + _PARTNUM + r")(?:\s*of\s*(?P<mb>\d{1,2}))?"
    r"|(?P<c>\d{1,2})\s*of\s*(?P<mc>\d{1,2})"
    r")\s*$", re.I)


def _plain(text):
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def partinfo(title):
    """(story key, part number) for an episode title with a part marker, else None."""
    m = PART_RE.match((title or "").strip())
    if not m or not _plain(m.group("base")):
        return None
    n = (m.group("a") or m.group("b") or m.group("c")).lower()
    n = int(n) if n.isdigit() else _PARTWORDS[n]
    of = m.group("ma") or m.group("mb") or m.group("mc")
    if n < 1 or (of and n > int(of)):                 # "Top 10 of 2" isn't a part
        return None
    return _plain(m.group("base")), n


def keepparts(episodes):
    """Shuffle episodes, but keep each multi-part story together and in part
    order, so the show airs part 1, then part 2 at its next airing, and so on.
    An unmarked episode named like a story ("The Pilot" with "The Pilot (Part 2)")
    is its part 1. Episode rows as geteps gives them (title at [5])."""
    return [ep for u in storyunits(episodes) for ep in u]


def storyunits(episodes):
    """keepparts' stories: [[episode, ...]] shuffled, each multi-part story one
    list in part order, every other episode a list of its own."""
    stories, units = {}, []
    for ep in episodes:
        pi = partinfo(ep[5])
        if pi:
            if pi[0] not in stories:
                stories[pi[0]] = []
                units.append(stories[pi[0]])
            stories[pi[0]].append((pi[1], ep))
    for ep in episodes:
        if partinfo(ep[5]):
            continue
        key = _plain(ep[5])
        if key in stories and not any(n == 1 for n, _ in stories[key]):
            stories[key].append((1, ep))
        else:
            units.append([(0, ep)])
    split = []
    for u in units:
        parts = [n for n, _ in u]
        if len(set(parts)) == len(parts):          # part numbers decide the order
            split.append(sorted(u, key=lambda x: (x[0], x[1][2] or 0, x[1][3] or 0)))
            continue
        # two stories share a name (a "Halloween" two-parter in two seasons):
        # in season/episode order, a new story starts where the part number doesn't go up
        cur = []
        for n, ep in sorted(u, key=lambda x: (x[1][2] or 0, x[1][3] or 0)):
            if cur and n <= cur[-1][0]:
                split.append(cur)
                cur = []
            cur.append((n, ep))
        split.append(cur)
    units = split
    random.shuffle(units)
    return [[ep for _, ep in u] for u in units]


def pickepisodes(show, category):
    """Episode list for a show, ordered (serial) or shuffled with multi-part
    stories kept together and in order (see keepparts)."""
    showid, title, slotlen, serial, seasonlock = show
    if seasonlock == 1:
        seasons = [r[0] for r in dbquery("SELECT DISTINCT seasonid FROM content WHERE showid = %s", (showid,))]
        random.shuffle(seasons)
        # prime: stick to one season; other blocks: add seasons until there are 20+ episodes
        minimum = 1 if category == "prime" else 20
        episodes = []
        for season in seasons:
            episodes += geteps(showid, slotlen, season)
            if len(episodes) >= minimum:
                break
    else:
        episodes = list(geteps(showid, slotlen, "none"))
    if serial == 1:
        episodes.sort(key=lambda e: (e[2] or 0, e[3] or 0))
    else:
        episodes = keepparts(episodes)
    return episodes


def _neardays(days):
    """The block's days and the days either side of them, as numbers 0-6."""
    idx = {DAYNAMES.index(d) for d in days if d in DAYNAMES}
    return idx | {(i + 1) % 7 for i in idx} | {(i - 1) % 7 for i in idx}


def schedshows(channel, weeks, days, blockstart, blockend, category, episodes, rotations=None):
    """Lay out a block: choose a show for each slot. Every show gets a turn
    before any repeats, and never the same show twice in a row if there's
    another choice. Returns [(start, show)]; episodes are handed out later,
    in airing order (see mkschedule). `episodes` caches each show's list.

    rotations: shared between the blocks of one generation run, so blocks
    with the same category on different days (a 'prime' block per night) take
    turns from one rotation: each show gets a night before any show gets two,
    and when shows must repeat, one isn't put on the night before or after
    (or the same night as) another airing of it if there's another choice.

    rotations["_onceaday"] (the channel's "one airing a day per show"): no
    show goes on a day it already airs on, in any block, while another show
    fits the slot; rotations["_aired"] keeps each show's (week, day)s."""
    # a show can have several categories ("kids, cartoon"): it can fill a block for any of them
    allshows = [tuple(r[:5]) for r in dbquery("SELECT id, title, timeslotlen, serial, seasonlock, category "
                                              "FROM shows") if hascat(r[5], category)]
    allshows = [sh for sh in allshows if sh[2]]
    rot = (rotations if rotations is not None else {}).setdefault(
        (category or "").strip().lower(), {"unused": None, "days": {}})
    if rot["unused"] is None:
        rot["unused"] = list(allshows)
    unused = rot["unused"]                 # shared with the category's other blocks
    near = _neardays(days)
    mine = {DAYNAMES.index(d) for d in days if d in DAYNAMES}
    once = bool(rotations is not None and rotations.get("_onceaday"))
    aired = rotations.setdefault("_aired", {}) if rotations is not None else {}
    cells = {(int(w), d) for w in weeks for d in mine}        # the days this block airs on
    last = None
    slots = []
    ptr = blockstart
    while ptr < blockend:
        remain = blockend - ptr
        fits = [sh for sh in unused if int(sh[2]) <= remain]
        if not fits:
            # everything that fits has had a turn: allow repeats
            unused[:] = list(allshows)
            fits = [sh for sh in unused if int(sh[2]) <= remain and sh != last] or \
                   [sh for sh in unused if int(sh[2]) <= remain]
        if not fits:
            print(f"generate: no '{category}' show fits {remain // 60} min left at {fmt(ptr)}")
            break
        if once:
            # not on a day it already airs on (any block), while another show fits:
            # first from the rotation, then any show that fits even if it's had its turn
            fresh = [sh for sh in fits if not (aired.get(sh[0], set()) & cells)]
            if not fresh:
                fresh = [sh for sh in allshows if int(sh[2]) <= remain and not (aired.get(sh[0], set()) & cells)]
            if fresh:
                fits = fresh
            else:
                print(f"generate: {fmt(ptr)} on {fmtdays(days)}: every '{category}' show that fits already airs "
                      f"that day, so one repeats")
        # not on this block's nights, or the nights either side, if another can go here
        spaced = [sh for sh in fits if not (rot["days"].get(sh[0], set()) & near)]
        show = random.choice(spaced or fits)
        if show in unused:
            unused.remove(show)
        if show[0] not in episodes:
            episodes[show[0]] = [pickepisodes(show, category), 0]
        if not episodes[show[0]][0]:
            print(f"generate: show {show[0]} ({show[1]}) has no episodes of length {show[2]}, skipping")
            allshows.remove(show)
            continue
        slots.append((ptr, show))
        rot["days"].setdefault(show[0], set()).update(mine)
        aired.setdefault(show[0], set()).update(cells)
        last = show
        ptr += int(show[2])
    return slots


def moviecat(category):
    """For a movie block: None for plain 'movie' (any movie), 'loop' for 'movie:loop'
    (only movies in category loop). False if it isn't a movie block."""
    c = (category or "").strip().lower()
    if c == "movie":
        return None
    if c.startswith("movie:") and c[6:].strip():
        return c[6:].strip()
    return False


def musiccat(category):
    """For a music video block: None for plain 'music' (any music video), '80s'
    for 'music:80s' (only those in category 80s). False if it isn't one."""
    c = (category or "").strip().lower()
    if c in ("music", "musicvideos", "music videos"):
        return None
    if c.startswith("music:") and c[6:].strip():
        return c[6:].strip()
    return False


MUSIC_SLOT = 1800      # a music block is aired as half hours: videos, then a commercial break
MUSIC_TITLE = "Music Videos"


def schedmusic(channel, weeks, days, blockstart, blockend, category):
    """Fill a block with half-hour music video slots (the last one shorter if
    the block doesn't end on a half hour). Which videos play in each is chosen
    when its day file is built (playout.musichalfhour), so videos added later
    join in."""
    only = musiccat(category)
    vids = [r for r in dbquery("SELECT category FROM content WHERE type = 'musicvideo' AND timeslotlen > 0")
            if not only or hascat(r[0], only)]
    if not vids:
        print(f"generate: no music videos{f' in category {only!r}' if only else ''} yet; the {category!r} block "
              f"on {','.join(days)} is scheduled anyway and airs filler until there are some")
    label = f"{only[:1].upper()}{only[1:]} {MUSIC_TITLE}" if only else MUSIC_TITLE     # '80s Music Videos'
    for week in weeks:
        for day in days:
            ptr = blockstart
            while blockend - ptr >= 60:
                length = min(MUSIC_SLOT, blockend - ptr)
                addsched(channel, week, ptr, {"type": "music", "showtitle": label, "length": length},
                         category, day=day)
                ptr += length


# A dark block: the channel goes off the air. The block's sign-off clip plays
# at its start, then the screen chosen by the category (dark = snow, or
# dark:snow, dark:black, dark:bars for colour bars and tone, dark:testcard
# for the library's test card), and the sign-on clip ends at the block's end.
# A block that runs to midnight and carries on in a dark block at 00:00 the
# next day plays neither clip there (playout.darkpieces).
DARK_SCREENS = {"snow": "snow", "static": "snow", "black": "black", "bars": "bars", "colorbars": "bars",
                "colourbars": "bars", "tone": "bars", "testcard": "testcard", "test card": "testcard",
                "testcards": "testcard", "card": "testcard"}
DARK_DEFAULT = "snow"
DARK_TITLE = "Off the Air"


def darkcat(category):
    """For a dark block: its screen ('snow', 'black', 'bars' or 'testcard';
    None when the name after dark: isn't one of those). False if it isn't a
    dark block."""
    c = (category or "").strip().lower()
    if c in ("dark", "off", "offair", "off air", "off the air"):
        return DARK_DEFAULT
    if c.startswith("dark:"):
        return DARK_SCREENS.get(c[5:].strip().replace("-", "").replace("_", ""), DARK_SCREENS.get(c[5:].strip()))
    return False


def scheddark(channel, weeks, days, blockstart, blockend, category):
    """One 'Off the Air' row for the whole block each day; the day build lays
    out the sign-off, the screen and the sign-on inside it."""
    for week in weeks:
        for day in days:
            addsched(channel, week, blockstart, {"type": "dark", "showtitle": DARK_TITLE,
                                                  "length": blockend - blockstart}, category, day=day)


def mixcat(category):
    """For a mixed block ('mix:history'): 'history', the category whose shows'
    episodes it picks from. False if it isn't one."""
    c = (category or "").strip()
    return c[4:].strip() if c.lower().startswith("mix:") and c[4:].strip() else False


def schedmix(channel, weeks, days, blockstart, blockend, category, rotations):
    """A mixed block: each slot gets an episode picked at random from every
    show in the category together (e.g. documentaries kept as 'History 30',
    'History 60' by slot length), each equally likely whatever its show or
    length; every one airs once before any repeats (the rotation is shared by
    the category's mixed blocks in this run), and each day is laid out on its
    own. A multi-part story airs its parts back to back."""
    only = mixcat(category)
    shows = [tuple(r[:5]) for r in dbquery("SELECT id, title, timeslotlen, serial, seasonlock, category FROM shows")
             if hascat(r[5], only) and r[2]]
    units = []                              # (show, [episodes]) to air together
    for sh in shows:
        for u in storyunits(list(geteps(sh[0], sh[2], "none"))):
            units.append((sh, u))
    if not units:
        print(f"generate: no episodes in the shows of category {only!r}; the {category!r} block airs filler")
        return
    rot = rotations.setdefault(("mix", only.lower()), {"left": []})
    left = rot["left"]                      # units not aired yet in this rotation
    ulen = lambda u: int(u[0][2]) * len(u[1])
    shortest = min(ulen(u) for u in units)
    mine = [d for d in DAYNAMES if d in days]
    for week in weeks:
        for day in mine:
            ptr = blockstart
            while blockend - ptr >= shortest:
                remain = blockend - ptr
                fits = [u for u in left if ulen(u) <= remain]
                if not fits:
                    # every one that fits has aired: start the rotation again
                    left[:] = [u for u in units if u not in left] + left
                    fits = [u for u in left if ulen(u) <= remain]
                    if not fits:
                        break
                sh, eps = random.choice(fits)
                left.remove((sh, eps))
                for ep in eps:
                    fields = {"type": "show", "contentid": ep[0], "showid": sh[0], "seasonid": ep[2],
                              "episodeid": ep[3], "showtitle": sh[1], "episodetitle": ep[5],
                              "episodedes": ep[6], "length": int(sh[2])}
                    addsched(channel, week, ptr, fields, category, day=day)
                    ptr += int(sh[2])


INFOMERCIALS = "infomercials"      # the plan category that schedules infomercials


def isinfoblock(category):
    """An infomercial block: 'infomercials' (or 'infomercial')."""
    return (category or "").strip().lower() in (INFOMERCIALS, "infomercial")


def schedmovies(channel, weeks, days, blockstart, blockend, category, ctype="movie"):
    """Fill a block with movies (or, ctype 'infomercial', infomercials): each
    one once before any repeats, never twice on one day if there's a choice."""
    only = moviecat(category) if ctype == "movie" else None
    noun = "movie" if ctype == "movie" else "infomercial"
    movies = list(dbquery("SELECT id, title, timeslotlen, year, description, category FROM content WHERE type = %s",
                          (ctype,)))
    movies = [m[:5] for m in movies if m[2] and (not only or hascat(m[5], only))]
    if not movies:
        print(f"generate: no {noun}s{f' in category {only!r}' if only else ''} with a slot length; "
              f"{category!r} block on {','.join(days)} airs filler")
        return
    pool = list(movies)

    def allowed(m, remain):
        length = int(m[2])
        if ctype != "movie":
            return length <= remain
        if remain == 10800:   # a 3-hour gap only takes a 3-hour movie
            return length == 10800
        if remain == 14400:   # a 4-hour gap is filled with 2-hour movies
            return length == 7200
        return length <= remain

    for week in weeks:
        for day in days:
            ptr = blockstart
            tonight = []
            while ptr < blockend:
                remain = blockend - ptr
                fits = [m for m in pool if allowed(m, remain)]
                if not fits:
                    # every one that fits has been used: allow repeats, but
                    # prefer the ones aired least on this day, and never the
                    # one that just aired if there's any choice
                    pool = list(movies)
                    fits = [m for m in pool if allowed(m, remain)]
                    if len(fits) > 1 and tonight:
                        fits = [m for m in fits if m != tonight[-1]] or fits
                    if fits:
                        least = min(tonight.count(m) for m in fits)
                        fits = [m for m in fits if tonight.count(m) == least]
                if not fits:
                    print(f"generate: no {noun} fits the last {remain}s of the block (week {week}, {day}): filler")
                    break
                movie = random.choice(fits)
                pool.remove(movie)
                tonight.append(movie)
                fields = {"type": ctype, "contentid": movie[0], "showtitle": movie[1],
                          "episodedes": movie[4], "length": int(movie[2])}
                addsched(channel, week, ptr, fields, category, day=day)
                ptr += int(movie[2])


def mkschedule(channel, weeks, keep=()):
    """(Re)generate the given ISO weeks for the channel from its plan (the
    plan table), replacing everything in those weeks (edits included).
    Blocks tied to a season only go into that season's weeks. Refuses, and
    changes nothing, if the plan is empty or has overlapping blocks.
    keep: (week, day)s left exactly as they are, e.g. today's, whose day
    file is already on the air. Returns True if it generated."""
    _KEEP.clear()
    _KEEP.update((int(w), d) for w, d in keep)
    try:
        return _mkschedule(channel, weeks)
    finally:
        _KEEP.clear()


def _mkschedule(channel, weeks):
    channel = int(channel)
    weeks = sorted({int(w) for w in weeks})     # each once (a week given twice would be filled twice)
    blocks = planrows(channel)
    if not blocks:
        print(f"generate: channel {channel} has no plan (see: schedule.py plan --help); nothing changed")
        return False
    clashes = planoverlaps(blocks)
    if clashes:
        print(f"generate: channel {channel}'s plan has overlapping blocks; nothing changed. Fix these first:")
        for a, b, days in clashes:
            print(f"  #{a['id']} {fmtblock(a)}  overlaps  #{b['id']} {fmtblock(b)}  on {fmtdays(days)}")
        return False

    inweeks = "week IN (" + ", ".join(["%s"] * len(weeks)) + ")"
    kept = [(w, d) for w, d in _KEEP if w in weeks]
    spare = "".join(" AND NOT (week = %s AND day = %s)" for _ in kept)
    dbexec(f"DELETE FROM schedule WHERE channel = %s AND {inweeks}{spare}",
           (channel, *weeks, *[x for wd in kept for x in wd]))
    for w, d in kept:
        print(f"generate: keeping week {w} {d} (today) as it is")

    episodes = {}                          # each show's episode list + position
    rotations = {}                         # each category's turn-taking, shared by its blocks
    chan = getchannel(channel) or {}
    rotations["_onceaday"] = bool(chan.get("onceaday"))     # one airing a day per show, across blocks
    layout = []                            # (weeks, days, start, show, category) per show slot
    for b in blocks:
        bweeks = weeks
        if b["season"]:
            bweeks = [w for w in weeks if (seasonof(channel, w) or (None, None))[1] == b["season"]]
            if not bweeks:
                continue
        if isinfoblock(b["category"]):
            schedmovies(channel, bweeks, b["days"], b["start"], b["end"], b["category"], "infomercial")
        elif darkcat(b["category"]) is not False:
            scheddark(channel, bweeks, b["days"], b["start"], b["end"], b["category"])
        elif musiccat(b["category"]) is not False:
            schedmusic(channel, bweeks, b["days"], b["start"], b["end"], b["category"])
        elif mixcat(b["category"]) is not False:
            schedmix(channel, bweeks, b["days"], b["start"], b["end"], b["category"], rotations)
        elif moviecat(b["category"]) is not False:
            schedmovies(channel, bweeks, b["days"], b["start"], b["end"], b["category"])
        else:
            for start, show in schedshows(channel, bweeks, b["days"], b["start"], b["end"],
                                          b["category"], episodes, rotations):
                layout.append((set(bweeks), set(b["days"]), start, show, b["category"]))

    # Hand out episodes in airing order, so each show plays its episodes in
    # sequence across the days, and a show in two slots on one day gets two
    # different episodes. A show with several episodes per slot gets that
    # many in a row, each listed at its share of the slot (e.g. :00 and :15).
    perslot = {r[0]: r[1] for r in dbquery("SELECT id, perslot FROM shows")}
    for week in weeks:
        for day in DAYNAMES:
            for wks, dys, start, show, category in sorted(
                    (x for x in layout if week in x[0] and day in x[1]), key=lambda x: x[2]):
                eps = episodes[show[0]]
                n, step = slotshare(int(show[2]), perslot.get(show[0]))
                for k in range(n):
                    ep = eps[0][eps[1] % len(eps[0])]
                    eps[1] += 1
                    fields = {"type": "show", "contentid": ep[0], "showid": show[0], "seasonid": ep[2],
                              "episodeid": ep[3], "showtitle": show[1], "episodetitle": ep[5],
                              "episodedes": ep[6], "length": step if k < n - 1 else int(show[2]) - step * k}
                    addsched(channel, week, start + step * k, fields, category, day=day)
    print(f"generate: channel {channel}, weeks {weekranges(weeks)} done")
    return True


# ---------------------------------------------------------------------------
# The plan: which category airs when, per channel
# ---------------------------------------------------------------------------
# Days in the plan accept names (mon, tuesday), numbers 0-6 with 0 = Sunday,
# ranges (mon-fri, 1-5, sat-sun) and
# weekdays / weekends / daily. They are stored as names, Monday first.
DAYNUM = {"0": "sun", "1": "mon", "2": "tue", "3": "wed", "4": "thu", "5": "fri", "6": "sat", "7": "sun"}
DAYSETS = {"weekdays": DAYNAMES[:5], "weekday": DAYNAMES[:5], "weekends": DAYNAMES[5:],
           "weekend": DAYNAMES[5:], "daily": DAYNAMES, "all": DAYNAMES, "everyday": DAYNAMES}


def _dayindex(tok):
    if tok in DAYNUM:
        return DAYNAMES.index(DAYNUM[tok])
    if tok[:3] in DAYNAMES:
        return DAYNAMES.index(tok[:3])
    raise ValueError(f"unknown day {tok!r}")


def parsedays(text):
    """'1,2,3,4,5' / 'mon-fri' / 'weekends' / 'sat,0' -> ['mon', ...] (Monday first)."""
    out = set()
    for tok in text.lower().replace(" ", "").split(","):
        if not tok:
            continue
        if tok in DAYSETS:
            out |= set(DAYSETS[tok])
        elif "-" in tok:
            i, end = (_dayindex(t) for t in tok.split("-", 1))
            while True:
                out.add(DAYNAMES[i])
                if i == end:
                    break
                i = (i + 1) % 7
        else:
            out.add(DAYNAMES[_dayindex(tok)])
    if not out:
        raise ValueError(f"no days in {text!r}")
    return [d for d in DAYNAMES if d in out]


def fmtdays(days):
    """['mon','tue','wed','thu','fri'] -> 'mon-fri'; ['mon','wed'] -> 'mon,wed'."""
    idx = sorted(DAYNAMES.index(d) for d in days)
    if len(idx) == 7:
        return "daily"
    runs, run = [], [idx[0]]
    for i in idx[1:]:
        if i == run[-1] + 1:
            run.append(i)
        else:
            runs.append(run)
            run = [i]
    runs.append(run)
    return ",".join(DAYNAMES[r[0]] if len(r) == 1 else
                    f"{DAYNAMES[r[0]]},{DAYNAMES[r[1]]}" if len(r) == 2 else
                    f"{DAYNAMES[r[0]]}-{DAYNAMES[r[-1]]}" for r in runs)


def parsetimes(text):
    """'06:00-09:00' -> (21600, 32400)."""
    try:
        a, b = text.split("-")
        start, end = hmtosec(a), hmtosec(b)
    except ValueError:
        raise SystemExit(f"bad time range {text!r} (expected HH:MM-HH:MM, e.g. 06:00-09:00)")
    if start >= end:
        raise SystemExit(f"{text}: the end must be after the start (use 24:00 for midnight)")
    return start, end


def planrows(channel):
    rows = dbquery("SELECT id, days, starttime, endtime, category, season, adcats, opid, news, adtime, "
                   "signoffid, signonid FROM plan WHERE channel = %s ORDER BY starttime, id", (int(channel),))
    return [{"id": r[0], "days": r[1].split(","), "start": int(r[2]), "end": int(r[3]),
             "category": r[4], "season": r[5] or None, "adcats": r[6] or "", "opid": r[7] or None,
             "news": r[8] or None, "adtime": r[9] if r[9] is not None else None,
             "signoffid": r[10], "signonid": r[11]}
            for r in rows]


def blockadtime(value):
    """A music block's commercial time per half hour from what was typed:
    minutes ('4', '3.5', '4:30') or None for the channel's usual ('', 'usual').
    Returns seconds. SystemExit if it isn't."""
    v = str(value).strip().lower() if value is not None else ""
    if v in ("", "usual", "auto", "default"):
        return None
    try:
        if ":" in v:
            m, sec = v.split(":", 1)
            secs = int(m) * 60 + int(sec)
        else:
            secs = int(round(float(v.rstrip("m")) * 60))
    except ValueError:
        raise SystemExit(f"commercial time: {value!r} isn't a number of minutes (e.g. 4, 3.5 or 4:30)")
    if not 0 <= secs <= 1200:
        raise SystemExit("commercial time: between 0 and 20 minutes per half hour")
    return secs


def blocknews(value):
    """A block's news slot from what was typed: seconds (10-600), 'on' for the
    usual 90, or None for none ('', 0, off). SystemExit if it isn't."""
    v = str(value).strip().lower() if value is not None else ""
    if v in ("", "0", "off", "none", "no"):
        return None
    if v in ("on", "yes"):
        return 90
    try:
        secs = int(float(v.rstrip("s")))
    except ValueError:
        raise SystemExit(f"news: {value!r} isn't a number of seconds (or on/off)")
    if not 10 <= secs <= 600:
        raise SystemExit("news: between 10 and 600 seconds")
    return secs


def blockop(value):
    """A block's OP from what was typed: a clip id (of type op), or None for
    none ('', 0, none). SystemExit if it isn't an OP clip."""
    v = str(value).strip().lower() if value is not None else ""
    if v in ("", "0", "none", "no"):
        return None
    if not v.isdigit():
        raise SystemExit(f"OP: give the OP clip's number, not {value!r}")
    row = dbquery("SELECT type FROM content WHERE id = %s", (int(v),))
    if not row:
        raise SystemExit(f"OP: no library item #{v}")
    if row[0][0] != "op":
        raise SystemExit(f"OP: #{v} is a {row[0][0]}, not an OP clip")
    return int(v)


SIGN_KINDS = {"signoff": "sign-off", "signon": "sign-on"}


def blocksign(value, kind):
    """A dark block's sign-off or sign-on clip from what was typed: None for
    the first one in the library ('', auto), 0 for none (0, none, off), or a
    clip id of that type. SystemExit if it isn't."""
    label = SIGN_KINDS[kind]
    v = str(value).strip().lower() if value is not None else ""
    if v in ("", "auto", "default", "first"):
        return None
    if v in ("0", "none", "no", "off"):
        return 0
    if not v.isdigit():
        raise SystemExit(f"{label}: give the {label} clip's number (or auto / none), not {value!r}")
    row = dbquery("SELECT type FROM content WHERE id = %s", (int(v),))
    if not row:
        raise SystemExit(f"{label}: no library item #{v}")
    if row[0][0] != kind:
        raise SystemExit(f"{label}: #{v} is a {row[0][0]}, not a {label} clip")
    return int(v)


def fmtsign(b):
    """How a dark block's sign-off / sign-on read in the plan listing."""
    if darkcat(b["category"]) is False:
        return ""
    def one(v):
        return "first in library" if v is None else "none" if v == 0 else f"#{v}"
    return f"  (sign-off {one(b.get('signoffid'))}, sign-on {one(b.get('signonid'))})"


def fmtblock(b):
    season = f"  [{b['season']} only]" if b["season"] else ""
    ads = f"  (ads: {b['adcats']})" if b.get("adcats") else ""
    op = f"  (OP #{b['opid']})" if b.get("opid") else ""
    news = f"  (news {b['news']}s at the end)" if b.get("news") else ""
    adtime = (f"  ({b['adtime'] // 60}:{b['adtime'] % 60:02d} of commercials per half hour)"
              if b.get("adtime") is not None and musiccat(b["category"]) is not False else "")
    return (f"{fmtdays(b['days']):16} {fmt(b['start'])}-{fmt(b['end'])}  {b['category']}{season}{ads}{op}{news}"
            f"{adtime}{fmtsign(b)}")


def planoverlaps(blocks):
    """[(block, block, shared days)] for blocks that air at the same time.
    Blocks tied to two different seasons never clash."""
    out = []
    for i, a in enumerate(blocks):
        for b in blocks[i + 1:]:
            if a["season"] and b["season"] and a["season"] != b["season"]:
                continue
            shared = [d for d in a["days"] if d in b["days"]]
            if shared and a["start"] < b["end"] and b["start"] < a["end"]:
                out.append((a, b, shared))
    return out


def plangaps(blocks):
    """{(start, end): [days]} for times no block covers (they air filler)."""
    gaps = {}
    for day in DAYNAMES:
        spans = sorted((b["start"], b["end"]) for b in blocks if day in b["days"] and not b["season"])
        pos = 0
        for start, end in spans:
            if start > pos:
                gaps.setdefault((pos, start), []).append(day)
            pos = max(pos, end)
        if pos < 86400:
            gaps.setdefault((pos, 86400), []).append(day)
    return gaps


def checkcategory(category):
    dark = darkcat(category)
    if dark is not False:
        if dark is None:
            print(f"note: {category!r}: the screen after dark: isn't one of snow, black, bars, testcard; "
                  f"it shows {DARK_DEFAULT}")
        elif dark == "testcard" and not dbquery("SELECT id FROM content WHERE type = 'testcard'"):
            print("note: there's no test card in the library yet, so that block shows colour bars "
                  "(add one: addcontent.py testcard FILE)")
        return
    mix = mixcat(category)
    if mix is not False:
        if not any(hascat(r[0], mix) for r in dbquery("SELECT category FROM shows WHERE timeslotlen > 0")):
            print(f"note: no shows have category {mix!r} yet, so that block will air filler")
        return
    only = musiccat(category)
    if only is not False:
        if not any(not only or hascat(r[0], only)
                   for r in dbquery("SELECT category FROM content WHERE type = 'musicvideo'")):
            print(f"note: no music videos{f' have category {only!r}' if only else ''} yet, so that block will air "
                  f"filler (add some: addcontent.py musicvideos FOLDER{f' --category {only}' if only else ''})")
        return
    if isinfoblock(category):
        if not dbquery("SELECT id FROM content WHERE type = 'infomercial' AND timeslotlen > 0"):
            print("note: there are no infomercials yet, so that block will air filler "
                  "(add some: addcontent.py infomercial FILE --slot 30)")
        return
    only = moviecat(category)
    if only is None:
        return
    if only:
        if not any(hascat(r[0], only) for r in dbquery("SELECT category FROM content WHERE type = 'movie'")):
            print(f"note: no movies have category {only!r} yet, so that block will air filler "
                  f"(add it to a movie's categories on its page in the web interface)")
        return
    if not any(hascat(r[0], category) for r in dbquery("SELECT category FROM shows")):
        print(f"note: no shows have category {category!r} yet, so that block will air filler")


def checkseason(channel, season):
    if season and season not in [n for _, n, _ in seasons(channel)]:
        raise SystemExit(f"no season named {season!r} (see: schedule.py seasons list {channel})")


def showplan(channel):
    blocks = planrows(channel)
    print(f"Channel {channel} plan:")
    if not blocks:
        print("  (empty) - add blocks with: schedule.py plan add CHANNEL DAYS HH:MM-HH:MM CATEGORY")
        return
    for b in blocks:
        print(f"  #{b['id']:<4} {fmtblock(b)}")
    clashes = planoverlaps(blocks)
    for a, b, days in clashes:
        print(f"  !! #{a['id']} and #{b['id']} overlap on {fmtdays(days)} "
              f"({fmt(max(a['start'], b['start']))}-{fmt(min(a['end'], b['end']))})")
    if clashes:
        print("  generate won't run until the overlaps are fixed (plan edit / plan remove)")
    gaps = plangaps(blocks)
    if gaps:
        seasonal = any(b["season"] for b in blocks)
        print("  unplanned (airs filler)" + (", not counting season-only blocks:" if seasonal else ":"))
        for (start, end), days in sorted(gaps.items(), key=lambda g: (g[0][0], DAYNAMES.index(g[1][0]))):
            print(f"     {fmtdays(days):16} {fmt(start)}-{fmt(end)}")


def planadd(channel, days, times, category, season=None, adcats=None, opid=None, news=None, adtime=None,
            signoff=None, signon=None):
    days = parsedays(days)
    signoff = blocksign(signoff, "signoff")
    signon = blocksign(signon, "signon")
    opid = blockop(opid)
    news = blocknews(news)
    adtime = blockadtime(adtime)
    start, end = parsetimes(times)
    checkseason(channel, season)
    new = {"id": "new", "days": days, "start": start, "end": end, "category": category, "season": season}
    clashes = [c for c in planoverlaps(planrows(channel) + [new]) if new in c[:2]]
    if clashes:
        a, b, d = clashes[0]
        old = a if a is not new else b
        raise SystemExit(f"that overlaps #{old['id']} {fmtblock(old)} on {fmtdays(d)}; "
                         "edit or remove that block first")
    newid = getmaxid("id", "plan")
    adcats = catlist(adcats) or None
    dbexec("INSERT INTO plan (id, channel, days, starttime, endtime, category, season, adcats, opid, news, adtime, "
           "signoffid, signonid) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
           (newid, int(channel), ",".join(days), start, end, category, season, adcats, opid, news, adtime,
            signoff, signon))
    checkcategory(category)
    checkadcats(adcats)
    return newid


def checkadcats(adcats):
    """Warn about ad categories no commercial has (a show or block whose wanted
    categories all have no commercials plays any commercial)."""
    want, never = adtags(adcats)
    if not want and not never:
        return
    have = set()
    for (text,) in dbquery("SELECT category FROM content WHERE type = 'commercial'"):
        have |= catset(text)
    missing = sorted(want - have)
    if missing and not want & have:
        print(f"note: no commercials are in {', '.join(missing)} yet, so it plays any commercial until some are")
    elif missing:
        print(f"note: no commercials are in {', '.join(missing)} yet")
    if never - have:
        print(f"note: no commercials are in {', '.join(sorted(never - have))} anyway, so leaving it out changes nothing yet")


def planedit(channel, blockid, days=None, times=None, category=None, season=None, noseason=False, adcats=None,
             opid=None, news=None, adtime=None, signoff=None, signon=None):
    """adcats: None leaves them as they are; '' clears them. opid: None leaves
    the block's OP as it is; '' or 0 removes it; else an OP clip's id.
    signoff/signon: None leaves them; '' or auto = the first in the library,
    0/none = none, else a clip id."""
    blocks = planrows(channel)
    b = next((x for x in blocks if x["id"] == blockid), None)
    if b is None:
        raise SystemExit(f"channel {channel} has no plan block #{blockid}")
    if days:
        b["days"] = parsedays(days)
    if times:
        b["start"], b["end"] = parsetimes(times)
    if category:
        b["category"] = category
    if season:
        checkseason(channel, season)
        b["season"] = season
    if noseason:
        b["season"] = None
    if adcats is not None:
        b["adcats"] = catlist(adcats)
    if opid is not None:
        b["opid"] = blockop(opid)
    if news is not None:
        b["news"] = blocknews(news)
    if adtime is not None:
        b["adtime"] = blockadtime(adtime)
    if signoff is not None:
        b["signoffid"] = blocksign(signoff, "signoff")
    if signon is not None:
        b["signonid"] = blocksign(signon, "signon")
    clashes = [c for c in planoverlaps(blocks) if b in c[:2]]
    if clashes:
        a, o, d = clashes[0]
        other = o if a is b else a
        raise SystemExit(f"that would overlap #{other['id']} {fmtblock(other)} on {fmtdays(d)}")
    dbexec("UPDATE plan SET days = %s, starttime = %s, endtime = %s, category = %s, season = %s, adcats = %s, "
           "opid = %s, news = %s, adtime = %s, signoffid = %s, signonid = %s WHERE id = %s",
           (",".join(b["days"]), b["start"], b["end"], b["category"], b["season"], b["adcats"] or None, b["opid"],
            b["news"], b["adtime"], b["signoffid"], b["signonid"], blockid))
    checkcategory(b["category"])
    if adcats:
        checkadcats(b["adcats"])


# ---------------------------------------------------------------------------
# Seasons
# ---------------------------------------------------------------------------
# A season is regenerated this many days before it starts, giving time to
# review it ("schedule.py list") and make hand edits before it airs.
REGEN_DAYS = 7


def _span(start, end):
    """Weeks from start to end inclusive, wrapping past week 53 to week 1."""
    weeks, w = [start], start
    while w != end:
        w = 1 if w == 53 else w + 1
        weeks.append(w)
    return weeks


def _seasonraw(channel):
    """[(start, end or None, name)] stored for a channel, or for the default
    set when channel is None."""
    if channel is None:
        rows = dbquery("SELECT startweek, endweek, name FROM seasons WHERE channel IS NULL")
    else:
        rows = dbquery("SELECT startweek, endweek, name FROM seasons WHERE channel = %s", (int(channel),))
    return [(int(r[0]), int(r[1]) if r[1] is not None else None, r[2]) for r in rows]


def _resolve(raw, where="seasons"):
    """[(start, end|None, name)] -> [(start, name, [weeks])] sorted by start.
    A season with no end runs until the week before the next one starts.
    Raises SystemExit if two seasons share a week."""
    raw = sorted(raw)
    out, seen = [], {}
    for i, (start, end, name) in enumerate(raw):
        if end is None:
            if len(raw) == 1:
                end = 53 if start == 1 else start - 1
            else:
                nxt = raw[(i + 1) % len(raw)][0]
                end = 53 if nxt == 1 else nxt - 1
        weeks = _span(start, end)
        for w in weeks:
            if w in seen:
                raise SystemExit(f"{where}: week {w} would be in both {seen[w]!r} and {name!r}")
            seen[w] = name
        out.append((start, name, weeks))
    return out


def hasownseasons(channel):
    return channel is not None and bool(_seasonraw(channel))


def seasons(channel):
    """[(start week, name, [weeks]), ...] sorted by start: the channel's own
    seasons, or the default set if it has none (channel None = the defaults).
    Weeks in no season keep looping as they are and aren't regenerated."""
    raw = _seasonraw(channel) if channel is not None else []
    return _resolve(raw or _seasonraw(None))


def seasonweeks(channel, start):
    """The weeks of the season starting in week `start`."""
    for s, name, weeks in seasons(channel):
        if s == start:
            return weeks
    raise SystemExit(f"no season starts in week {start} (see: schedule.py seasons list {channel})")


def seasonof(channel, week):
    """(start week, name) of the season a week is in, or None."""
    for s, name, weeks in seasons(channel):
        if week in weeks:
            return s, name
    return None


def weekranges(weeks):
    """[40, 41, ..., 53, 1, 2] -> '40-53, 1-2'"""
    out, run = [], [weeks[0]]
    for w in weeks[1:]:
        if w == run[-1] + 1:
            run.append(w)
        else:
            out.append(run)
            run = [w]
    out.append(run)
    return ", ".join(f"{r[0]}-{r[-1]}" if len(r) > 1 else str(r[0]) for r in out)


def nextstarts(channel, today):
    """Upcoming season starts: [(date, start week, name)], soonest first.
    A start in week 53 only happens in years that have a week 53."""
    out = []
    for week, name, _ in seasons(channel):
        for year in (today.year - 1, today.year, today.year + 1, today.year + 2):
            try:
                d = date_fromiso(year, week)
            except ValueError:
                continue
            if d > today:
                out.append((d, week, name))
                break
    return sorted(out)


def date_fromiso(year, week):
    return _date.fromisocalendar(year, week, 1)


def _token(start, week):
    return f"{start.isoformat()} week {week}"


def regendone(channel):
    """Season starts already regenerated for (kept in channels.regendone)."""
    rows = dbquery("SELECT regendone FROM channels WHERE number = %s", (int(channel),))
    text = rows[0][0] if rows and rows[0][0] else ""
    return {l.strip() for l in text.splitlines() if l.strip()}


def markregen(channel, start, week):
    """Record that the season starting on `start` has been regenerated, so
    the nightly job doesn't do it again (and wipe edits made since)."""
    done = regendone(channel)
    done.add(_token(start, week))
    keep = sorted(done)[-20:]             # old entries aren't needed
    dbexec("UPDATE channels SET regendone = %s WHERE number = %s", ("\n".join(keep), int(channel)))


def nextairing(date, today):
    """The next time (on or after today) the date's week and weekday air."""
    week, wday = date.isocalendar()[1], date.isocalendar()[2]
    if date >= today:
        return date
    for year in range(today.year, today.year + 3):
        try:
            d = _date.fromisocalendar(year, week, wday)
        except ValueError:
            continue                      # no week 53 that year
        if d >= today:
            return d
    return None


def wipewarning(channel, date, today=None):
    """Warn if the edited week's season will be regenerated (wiping the edit)
    before that week next airs."""
    today = today or datetime.now().date()
    airs = nextairing(date, today)
    if airs is None:
        return
    season = seasonof(channel, airs.isocalendar()[1])
    if season is None:
        return                            # weeks outside seasons never regenerate
    start, name = season
    # the start of the season occurrence that contains `airs`
    starts = [d for y in (airs.year - 1, airs.year) for d in [_startdate(y, start)] if d and d <= airs]
    if not starts:
        return
    sstart = max(starts)
    if sstart <= today or _token(sstart, start) in regendone(channel):
        return                            # that airing's season is already generated
    regen = max(sstart - timedelta(days=REGEN_DAYS), today)
    current = seasonof(channel, today.isocalendar()[1])
    if current and current[0] == start:
        # the week already aired this season; next time is after next year's regeneration
        print(f"\nWARNING: week {date.isocalendar()[1]} has already aired this {name}. It next airs on "
              f"{airs}, but {name} is regenerated before then (around {regen}), so this edit "
              f"won't air.")
        return
    print(f"\nWARNING: {name} (starting {sstart}) hasn't been regenerated yet. That happens "
          f"around {regen} and will wipe this edit before it airs on {airs}.\n"
          f"To keep the edit, regenerate the season now and then make the edit again:\n"
          f"  python3 schedule.py generate {channel} --season {start}")


def _startdate(year, week):
    try:
        return _date.fromisocalendar(year, week, 1)
    except ValueError:
        return None


def regenerate_if_due(channel, today=None):
    """Called by the nightly job. If a season starts within REGEN_DAYS days and
    hasn't been regenerated for this start yet, regenerate its weeks
    Returns True if it regenerated."""
    today = today or datetime.now().date()
    upcoming = [s for s in nextstarts(channel, today) if (s[0] - today).days <= REGEN_DAYS]
    if not upcoming:
        return False
    start, week, name = upcoming[0]
    if _token(start, week) in regendone(channel):
        return False                      # already done for this season start
    print(f"regenerate: channel {channel}: {name} starts {start}, regenerating its weeks")
    if not mkschedule(channel, seasonweeks(channel, week)):
        print(f"regenerate: channel {channel}: not regenerated; will try again tomorrow")
        return False
    markregen(channel, start, week)
    return True


def _target(text):
    """'default' -> None (the default seasons), else a channel number."""
    if text.lower() in ("default", "defaults"):
        return None
    try:
        n = int(text)
    except ValueError:
        raise SystemExit(f"{text!r}: expected a channel number or 'default'")
    requirechannel(n)
    return n


def _label(target):
    return "the default seasons" if target is None else f"channel {target}'s seasons"


def _affected(target):
    """Channels whose seasons a change to `target` affects."""
    if target is not None:
        return [target]
    return [c for c in _allnumbers() if not hasownseasons(c)]


def _allnumbers():
    return [c["number"] for c in allchannels()]


def parseweeks(text):
    """'40-8' -> (40, 8); '40' -> (40, None)."""
    try:
        parts = text.split("-")
        start = int(parts[0])
        end = int(parts[1]) if len(parts) > 1 else None
    except (ValueError, IndexError):
        raise SystemExit(f"bad weeks {text!r} (expected START-END like 40-8, or START)")
    for w in (start, end):
        if w is not None and not 1 <= w <= 53:
            raise SystemExit(f"week {w} out of range 1-53")
    return start, end


def seasonadd(target, weeks, name):
    raw = _seasonraw(target)
    if any(n == name for _, _, n in raw):
        raise SystemExit(f"{_label(target)} already have one called {name!r}")
    start, end = parseweeks(weeks)
    _resolve(raw + [(start, end, name)], _label(target))       # refuses overlaps
    first_own = target is not None and not raw
    dbexec("INSERT INTO seasons (id, channel, name, startweek, endweek) VALUES (%s, %s, %s, %s, %s)",
           (getmaxid("id", "seasons"), target, name, start, end))
    if first_own:
        print(f"note: channel {target} now uses its own seasons instead of the defaults "
              f"(to start from a copy of the defaults: schedule.py seasons copy default {target})")
        _checkplanseasons(target)


def seasonedit(target, name, weeks=None, newname=None):
    raw = _seasonraw(target)
    if not any(n == name for _, _, n in raw):
        raise SystemExit(f"{_label(target)} have no season called {name!r}")
    if newname and newname != name and any(n == newname for _, _, n in raw):
        raise SystemExit(f"{_label(target)} already have one called {newname!r}")
    new = []
    for s0, e0, n in raw:
        if n == name:
            if weeks:
                s0, e0 = parseweeks(weeks)
            n = newname or n
        new.append((s0, e0, n))
    _resolve(new, _label(target))
    where = "channel IS NULL" if target is None else "channel = %s"
    params = () if target is None else (target,)
    if weeks:
        s0, e0 = parseweeks(weeks)
        dbexec(f"UPDATE seasons SET startweek = %s, endweek = %s WHERE name = %s AND {where}",
               (s0, e0, name, *params))
    if newname and newname != name:
        dbexec(f"UPDATE seasons SET name = %s WHERE name = %s AND {where}", (newname, name, *params))
        for ch in _affected(target):        # plan blocks follow the rename
            dbexec("UPDATE plan SET season = %s WHERE channel = %s AND season = %s", (newname, ch, name))


def seasonremove(target, name):
    if not any(n == name for _, _, n in _seasonraw(target)):
        raise SystemExit(f"{_label(target)} have no season called {name!r}")
    users = [(ch, r[0]) for ch in _affected(target)
             for r in dbquery("SELECT id FROM plan WHERE channel = %s AND season = %s", (ch, name))]
    if users:
        blocks = ", ".join(f"channel {ch} #{bid}" for ch, bid in users)
        raise SystemExit(f"plan blocks still use {name!r} ({blocks}); edit them first "
                         "(schedule.py plan edit CHANNEL ID --season OTHER or --no-season)")
    where = "channel IS NULL" if target is None else "channel = %s"
    dbexec(f"DELETE FROM seasons WHERE name = %s AND {where}",
           (name,) if target is None else (name, target))


def seasoncopy(source, target, replace=False):
    if target is None:
        raise SystemExit("copy into a channel, not into the defaults")
    if _seasonraw(target) and not replace:
        raise SystemExit(f"channel {target} already has its own seasons; add --replace to overwrite them")
    raw = _seasonraw(source) if source is not None else _seasonraw(None)
    if source is not None and not raw:
        raw = _seasonraw(None)
    dbexec("DELETE FROM seasons WHERE channel = %s", (target,))
    for start, end, name in raw:
        dbexec("INSERT INTO seasons (id, channel, name, startweek, endweek) VALUES (%s, %s, %s, %s, %s)",
               (getmaxid("id", "seasons"), target, name, start, end))
    _checkplanseasons(target)


def _checkplanseasons(channel):
    names = {n for _, n, _ in seasons(channel)}
    for bid, season in dbquery("SELECT id, season FROM plan WHERE channel = %s AND season IS NOT NULL",
                               (channel,)):
        if season not in names:
            print(f"note: plan block #{bid} is tied to {season!r}, which channel {channel} "
                  "no longer has; it won't be scheduled until fixed")


def showseasons(target):
    if target is None:
        ss = _resolve(_seasonraw(None))
        print("Default seasons (used by every channel without its own):")
    else:
        ss = seasons(target)
        src = "its own" if hasownseasons(target) else "the defaults"
        print(f"Channel {target} seasons ({src}; regenerated {REGEN_DAYS} days before they start):")
    if not ss:
        print("  (none) - add some with: schedule.py seasons add default 40-8 winter")
        return
    today = datetime.now().date()
    nxt = {w: d for d, w, _ in nextstarts(target, today)}
    cur = seasonof(target, today.isocalendar()[1])
    for week, name, weeks in ss:
        mark = "  <- now" if cur and cur[0] == week else ""
        d = nxt.get(week)
        when = f"next starts {d} (regenerates {d - timedelta(days=REGEN_DAYS)})" if d else ""
        print(f"  {name:12} weeks {weekranges(weeks):14} {when}{mark}")
    inseason = {w for _, _, weeks in ss for w in weeks}
    loose = [w for w in range(1, 54) if w not in inseason]
    if loose:
        print(f"  ({'week' if len(loose) == 1 else 'weeks'} {weekranges(loose)} "
              f"{'is' if len(loose) == 1 else 'are'} in no season: {'it loops' if len(loose) == 1 else 'they loop'} as {'it is' if len(loose) == 1 else 'they are'})")


# ---------------------------------------------------------------------------
# What's on now
# ---------------------------------------------------------------------------
def _upcoming(channel, now):
    """Items from now on: [(start datetime, end datetime, row)], today then tomorrow."""
    out = []
    for d in (now.date(), now.date() + timedelta(days=1)):
        base = datetime.combine(d, datetime.min.time())
        for r in dayschedule(channel, d):
            start = base + timedelta(seconds=r["start"])
            out.append((start, start + timedelta(seconds=r["length"]), r))
    return [x for x in out if x[1] > now]


def _mins(td):
    m = int(td.total_seconds() // 60)
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m"


def guide(channels=None, now=None):
    """What's airing now and next on each channel, from the schedule."""
    now = now or datetime.now()
    chans = {c["number"]: c for c in allchannels()}
    numbers = channels or [n for n, c in sorted(chans.items()) if c["enabled"]]
    if not numbers:
        print("no enabled channels (see: channels.py list)")
        return
    print(f"On now - {now:%a %Y-%m-%d %H:%M}")
    for n in numbers:
        c = chans.get(n)
        name = c["name"] if c else "?"
        off = "" if not c or c["enabled"] else "  (disabled: not airing)"
        print(f"\n  {n:>3}  {name}{off}")
        if off:
            continue
        items = _upcoming(n, now)
        cur = [x for x in items if x[0] <= now]
        nxt = [x for x in items if x[0] > now]
        if cur:
            start, end, r = cur[0]
            print(f"       now   {start:%H:%M}-{end:%H:%M}  {title(r)}  ({_mins(end - now)} left)")
        else:
            until = f" until {nxt[0][0]:%H:%M}" if nxt else ""
            print(f"       now   filler{until}")
        for start, end, r in nxt[:2]:
            day = "" if start.date() == now.date() else f"{start:%a} "
            print(f"       next  {day}{start:%H:%M}-{end:%H:%M}  {title(r)}")
        if not items:
            print("       (nothing scheduled today or tomorrow)")


# ---------------------------------------------------------------------------
# Finding content
# ---------------------------------------------------------------------------
def findcontent(text):
    like = f"%{text}%"
    rows = dbquery("SELECT c.id, c.type, s.title, c.seasonid, c.episodeid, c.title, c.timeslotlen, c.year "
                   "FROM content c LEFT JOIN shows s ON s.id = c.showid "
                   "WHERE c.type IN ('show', 'movie', 'infomercial') AND (c.title LIKE %s OR s.title LIKE %s) "
                   "ORDER BY s.title, c.seasonid, c.episodeid, c.title LIMIT 100", (like, like))
    if not rows:
        print(f"nothing matches {text!r}")
    for cid, ctype, stitle, season, ep, ctitle, slotlen, year in rows:
        mins = f"{int(slotlen) // 60} min" if slotlen else "? min"
        if ctype == "show":
            print(f"  #{cid:<6} show   {stitle} S{season}E{ep} - {ctitle}  ({mins})")
        elif ctype == "infomercial":
            print(f"  #{cid:<6} infomercial  {ctitle}  ({mins})")
        else:
            print(f"  #{cid:<6} movie  {ctitle}" + (f" ({year})" if year else "") + f"  ({mins})")
    if len(rows) == 100:
        print("  ... (first 100 shown; narrow the search)")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def main(argv):
    ap = argparse.ArgumentParser(prog="schedule.py", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("generate", help="automatic schedule from the plan")
    p.add_argument("channel", type=int)
    p.add_argument("wstart", type=int, nargs="?", help="first ISO week")
    p.add_argument("wend", type=int, nargs="?", help="last ISO week (wraps past 53 if smaller)")
    p.add_argument("--season", type=int, metavar="START_WEEK",
                   help="regenerate the whole season starting in this week")
    p.add_argument("--keep-today", action="store_true",
                   help="leave today's schedule as it is (its day file is already on the air)")

    p = sub.add_parser("plan", help="the channel's plan: which category airs when")
    psub = p.add_subparsers(dest="plancmd", required=True)
    q = psub.add_parser("list", help="show the plan, overlaps and unplanned time")
    q.add_argument("channel", type=int)
    q = psub.add_parser("add", help="add a block",
                        description="DAYS: mon-fri, sat,sun, weekdays, weekends, daily, "
                                    "or numbers 0-6 (0 = Sunday)")
    q.add_argument("channel", type=int)
    q.add_argument("days", help="e.g. mon-fri, weekends, 1,2,3,4,5")
    q.add_argument("times", help="HH:MM-HH:MM, e.g. 06:00-09:00 (24:00 for midnight)")
    q.add_argument("category", help="show category, 'movie' (any movie), 'movie:NAME' (only movies in category "
                                    "NAME), 'infomercials', 'music' (music videos, packed into half hours) / "
                                    "'music:NAME' (only those in category NAME), or 'mix:NAME' (episodes picked "
                                    "at random from all the shows in category NAME together), or 'dark' "
                                    "(off the air: sign-off, snow, sign-on; dark:black, dark:bars or "
                                    "dark:testcard for another screen)")
    q.add_argument("--season", help="only in this season (see: schedule.py seasons list CHANNEL)")
    q.add_argument("--ads", metavar="CATEGORIES",
                   help="commercials to play, e.g. kids, 'kids, toys', or -beer to leave beer out "
                        "(default: any; a show's own ad categories win, the block's exclusions always apply)")
    q.add_argument("--op", metavar="ID", help="an OP clip (its library number) run at the start of the block, "
                                              "in front of its first show")
    q.add_argument("--news", metavar="SECONDS", help="a news slot at the end of the block (on = 90 s): the "
                                                     "channel's newest newscast plays there")
    q.add_argument("--ad-time", metavar="MINUTES", help="music blocks: commercial time per half hour, e.g. 4 or "
                                                        "4:30 (default: the channel's usual)")
    q.add_argument("--sign-off", metavar="CLIPID", help="dark blocks: the sign-off clip played at the start "
                                                        "(default: the first in the library; none for none)")
    q.add_argument("--sign-on", metavar="CLIPID", help="dark blocks: the sign-on clip that ends the block "
                                                       "(default: the first in the library; none for none)")
    q = psub.add_parser("edit", help="change a block")
    q.add_argument("channel", type=int)
    q.add_argument("blockid", type=int)
    q.add_argument("--days")
    q.add_argument("--time", dest="times")
    q.add_argument("--category")
    q.add_argument("--season")
    q.add_argument("--no-season", action="store_true", help="make it apply all year")
    q.add_argument("--ads", metavar="CATEGORIES", help="commercials to play, -name to leave one out ('' for any)")
    q.add_argument("--op", metavar="ID", help="the block's OP clip, run at its start (0 or none: no OP)")
    q.add_argument("--news", metavar="SECONDS", help="the block's news slot at its end (on = 90 s; off: none)")
    q.add_argument("--ad-time", metavar="MINUTES", help="music blocks: commercial time per half hour "
                                                        "(usual: the channel's usual)")
    q.add_argument("--sign-off", metavar="CLIPID", help="dark blocks: the sign-off clip (auto: the first in "
                                                        "the library; none for none)")
    q.add_argument("--sign-on", metavar="CLIPID", help="dark blocks: the sign-on clip (auto / none)")
    q = psub.add_parser("remove", help="remove a block")
    q.add_argument("channel", type=int)
    q.add_argument("blockid", type=int)

    p = sub.add_parser("seasons", help="the seasons (a channel's own, or the defaults)")
    ssub = p.add_subparsers(dest="seasoncmd", required=True)
    tgt = "a channel number, or 'default' for the shared default seasons"
    q = ssub.add_parser("list", help="show seasons and when each is regenerated")
    q.add_argument("target", help=tgt)
    q = ssub.add_parser("add", help="add a season")
    q.add_argument("target", help=tgt)
    q.add_argument("weeks", help="START-END, e.g. 40-8 (wraps into the next year), or START")
    q.add_argument("name")
    q = ssub.add_parser("edit", help="change a season's weeks or name")
    q.add_argument("target", help=tgt)
    q.add_argument("name")
    q.add_argument("--weeks")
    q.add_argument("--name", dest="newname")
    q = ssub.add_parser("remove", help="remove a season")
    q.add_argument("target", help=tgt)
    q.add_argument("name")
    q = ssub.add_parser("copy", help="give a channel its own copy of the defaults (or another channel's)")
    q.add_argument("source", help=tgt)
    q.add_argument("target", help="channel number")
    q.add_argument("--replace", action="store_true")

    p = sub.add_parser("now", help="what's on now and next")
    p.add_argument("channels", nargs="*", type=int, help="default: every enabled channel")

    p = sub.add_parser("list", help="show a day's lineup")
    p.add_argument("channel", type=int)
    p.add_argument("date")

    p = sub.add_parser("find", help="find content IDs by title")
    p.add_argument("text")

    def edit(name, helptext, extra=()):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("channel", type=int)
        p.add_argument("date")
        p.add_argument("time", help="HH:MM")
        for a, h in extra:
            if a == "contentid":
                p.add_argument(a, help=h, type=int, nargs="?")
                p.add_argument("--show", type=int, metavar="SHOWID",
                               help="instead of a content id: any episode of this show (the next one for a "
                                    "serial, else the one it has gone longest without)")
            else:
                p.add_argument(a, help=h)
        p.add_argument("--rebuild", action="store_true",
                       help="rebuild the day file if it's already built (today/tomorrow)")
        return p

    edit("replace", "put a specific episode/movie in a slot", [("contentid", "content id, from: schedule.py find TITLE")])
    edit("add", "add an episode/movie at a time", [("contentid", "content id, from: schedule.py find TITLE")])
    edit("remove", "empty a slot (filler airs there)")
    edit("move", "move a slot to another time", [("newtime", "HH:MM")]).add_argument(
        "--to-date", help="move to another day")
    edit("swap", "swap two slots", [("othertime", "HH:MM")]).add_argument(
        "--other-date", help="the other slot is on another day")

    a = ap.parse_args(dashvalues(argv, {"--ads"}))
    if getattr(a, "channel", None) is not None:
        requirechannel(a.channel)

    if a.cmd == "generate":
        if a.season:
            weeks = seasonweeks(a.channel, a.season)
            today = datetime.now().date()
            current = seasonof(a.channel, today.isocalendar()[1])
            if not (current and current[0] == a.season):
                # generating ahead: this is the upcoming airing's regeneration
                for d, w, _ in nextstarts(a.channel, today):
                    if w == a.season:
                        markregen(a.channel, d, w)
                        print(f"(counts as the regeneration for {d}; the nightly job won't redo it)")
        elif a.wstart and a.wend:
            weeks = _span(a.wstart, a.wend)
        else:
            raise SystemExit("give WEEK_FROM WEEK_TO, or --season START_WEEK")
        keep = [dateinfo(datetime.now().date())] if a.keep_today else []
        mkschedule(a.channel, weeks, keep)
        return 0
    if a.cmd == "plan":
        if a.plancmd == "add":
            try:
                planadd(a.channel, a.days, a.times, a.category, a.season, a.ads, a.op, a.news, a.ad_time,
                        a.sign_off, a.sign_on)
            except ValueError as e:
                raise SystemExit(str(e))
        elif a.plancmd == "edit":
            try:
                planedit(a.channel, a.blockid, a.days, a.times, a.category, a.season, a.no_season, a.ads, a.op,
                         a.news, a.ad_time, a.sign_off, a.sign_on)
            except ValueError as e:
                raise SystemExit(str(e))
        elif a.plancmd == "remove":
            if not any(b["id"] == a.blockid for b in planrows(a.channel)):
                raise SystemExit(f"channel {a.channel} has no plan block #{a.blockid}")
            dbexec("DELETE FROM plan WHERE id = %s", (a.blockid,))
        showplan(a.channel)
        return 0
    if a.cmd == "seasons":
        if a.seasoncmd == "copy":
            target = _target(a.target)
            seasoncopy(_target(a.source), target, a.replace)
        else:
            target = _target(a.target)
            if a.seasoncmd == "add":
                seasonadd(target, a.weeks, a.name)
            elif a.seasoncmd == "edit":
                if not (a.weeks or a.newname):
                    raise SystemExit("nothing to change (give --weeks and/or --name)")
                seasonedit(target, a.name, a.weeks, a.newname)
            elif a.seasoncmd == "remove":
                seasonremove(target, a.name)
        showseasons(target)
        return 0
    if a.cmd == "now":
        for ch in a.channels:
            requirechannel(ch)
        guide(a.channels or None)
        return 0
    if a.cmd == "find":
        findcontent(a.text)
        return 0

    date = parsedate(a.date)
    if a.cmd == "list":
        showday(a.channel, date)
        return 0

    if a.cmd in ("replace", "add") and (a.contentid is None) == (a.show is None):
        raise SystemExit("give a content id or --show SHOWID (one of them)")
    touched = schedit(a.cmd, a.channel, date, a.time, contentid=getattr(a, "contentid", None),
                      showid=getattr(a, "show", None),
                      newtime=getattr(a, "newtime", None),
                      newdate=parsedate(a.to_date) if getattr(a, "to_date", None) else None,
                      othertime=getattr(a, "othertime", None),
                      otherdate=parsedate(a.other_date) if getattr(a, "other_date", None) else None)
    ch = a.channel
    for d in sorted(set(touched)):
        wipewarning(ch, d)
    finishedit(a.channel, touched, a.rebuild)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
