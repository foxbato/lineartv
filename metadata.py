#!/usr/bin/python3
"""Episode and movie descriptions from the web, for the library and the guide.

Episodes come from TVmaze (free, no key) or TMDB, chosen per show. Movies
come from TMDB. TMDB needs
a free API key: put LINEARTV_TMDB_KEY=... (the "API Key" or the longer "API
Read Access Token" from your TMDB account's API settings) in
/etc/lineartv.env.

Nothing is changed until you say so: each command shows what it would set,
and --apply writes it. The web interface does the same with tick boxes.

    metadata.py search [--tmdb] "Northern Exposure"   shows on TVmaze (or TMDB), with their ids
    metadata.py show SHOWID [--source tvmaze|tmdb] [--tvmaze ID | --tmdb ID] [--titles] [--apply] [--only-empty]
    metadata.py movie CONTENTID [--tmdb ID] [--apply]
    metadata.py movies [--apply] [--only-empty]    every movie with a clear match

A show's TVmaze id and a movie's TMDB id are remembered once applied, so
later runs go straight there. Give --tvmaze / --tmdb to correct a wrong match.

Episode information is from TVmaze (https://www.tvmaze.com, CC BY-SA 4.0).
This product uses the TMDB API but is not endorsed or certified by TMDB.
"""
import argparse
import html
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from lineartv import dbquery, dbexec

TVMAZE = os.environ.get("LINEARTV_TVMAZE_URL", "https://api.tvmaze.com")
TMDB = os.environ.get("LINEARTV_TMDB_URL", "https://api.themoviedb.org/3")
USER_AGENT = "lineartv/1.0 (home retro TV channels)"
TVMAZE_GAP = 0.6          # seconds between TVmaze calls (its limit is 20 per 10 s)
CACHE_SECS = 900

_lock = threading.Lock()
_last = {"tvmaze": 0.0}
_cache = {}


class WebError(Exception):
    pass


def _get(url, headers=None, site="tvmaze"):
    """JSON from url, politely: TVmaze calls are spaced out, and a 'too many
    requests' answer is retried after a pause. Cached for a while."""
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < CACHE_SECS:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                               **(headers or {})})
    for attempt in range(4):
        with _lock:
            if site == "tvmaze":
                wait = _last["tvmaze"] + TVMAZE_GAP - time.time()
                if wait > 0:
                    time.sleep(wait)
                _last["tvmaze"] = time.time()
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
                _cache[url] = (time.time(), data)
                return data
        except urllib.error.HTTPError as ex:
            if ex.code == 429 and attempt < 3:
                time.sleep(2 + 3 * attempt)
                continue
            if ex.code == 404:
                return None
            if ex.code == 401:
                raise WebError(f"{site}: the API key was refused (check LINEARTV_TMDB_KEY)")
            raise WebError(f"{site}: HTTP {ex.code}")
        except (urllib.error.URLError, TimeoutError, OSError) as ex:
            raise WebError(f"{site}: can't reach it ({getattr(ex, 'reason', ex)})")
        except ValueError:
            raise WebError(f"{site}: unreadable answer")
    raise WebError(f"{site}: still too many requests; try again in a minute")


def plain(text):
    """HTML summary -> plain text."""
    if not text:
        return ""
    text = re.sub(r"<\s*br\s*/?>|</p>\s*<p>", "\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def norm(title):
    """Title for comparing: lower case, letters and digits only, no leading 'the'."""
    t = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    return re.sub(r"^the ", "", t)


# ---------------------------------------------------------------------------
# TVmaze (episodes)
# ---------------------------------------------------------------------------
def tvmaze_search(query):
    """[{id, name, year, network, summary}] best first."""
    data = _get(f"{TVMAZE}/search/shows?q={urllib.parse.quote(query)}") or []
    out = []
    for item in data:
        s = item.get("show") or {}
        net = (s.get("network") or s.get("webChannel") or {}).get("name")
        out.append({"id": s.get("id"), "name": s.get("name") or "", "year": (s.get("premiered") or "")[:4],
                    "network": net or "", "summary": plain(s.get("summary")), "url": s.get("url") or ""})
    return [o for o in out if o["id"]]


def tvmaze_episodes(tvid):
    """{(season, number): {name, airdate, summary}} including specials."""
    data = _get(f"{TVMAZE}/shows/{int(tvid)}/episodes?specials=1")
    if data is None:
        raise WebError(f"TVmaze has no show {tvid}")
    eps = {}
    for e in data:
        key = (e.get("season"), e.get("number"))
        if key[0] is None or key[1] is None:
            continue
        eps[key] = {"name": e.get("name") or "", "airdate": e.get("airdate") or "",
                    "summary": plain(e.get("summary")), "url": e.get("url") or ""}
    return eps


SOURCES = {"tvmaze": "TVmaze", "tmdb": "TMDB"}
IDCOL = {"tvmaze": "tvmazeid", "tmdb": "tmdbid"}


def search_shows(source, query):
    return tvmaze_search(query) if source == "tvmaze" else tmdb_tv_search(query)


def episodes(source, extid):
    return tvmaze_episodes(extid) if source == "tvmaze" else tmdb_tv_episodes(extid)


def automatch_show(title, source="tvmaze"):
    """The show's id on that source when exactly one result has its name, else None."""
    results = search_shows(source, title)
    exact = [r for r in results if norm(r["name"]) == norm(title)]
    return exact[0]["id"] if len(exact) == 1 else None


def showinfo(showid):
    """(title, preferred source, {source: saved id})."""
    rows = dbquery("SELECT title, metasource, tvmazeid, tmdbid FROM shows WHERE id = %s", (showid,))
    if not rows:
        raise SystemExit(f"no show #{showid}")
    title, pref, tv, tm = rows[0]
    return title, (pref if pref in SOURCES else "tvmaze"), {"tvmaze": tv, "tmdb": tm}


def compareplan(showid, ids):
    """Each of the show's episodes with its description now and each source's.
    ids: {source: that source's show id, or None to leave it out}.
    Returns [row] with row = {cid, season, episode, title, current,
    texts: {source: text or None (no such episode) or "" (no text)}, names: {source: title}}."""
    eps = {src: episodes(src, extid) for src, extid in ids.items() if extid}
    byname = {src: {norm(v["name"]): k for k, v in e.items() if v["name"]} for src, e in eps.items()}
    rows = []
    for cid, se, ep, etitle, desc in dbquery(
            "SELECT id, seasonid, episodeid, title, description FROM content WHERE showid = %s AND type = 'show' "
            "ORDER BY seasonid, episodeid, id", (showid,)):
        r = {"cid": cid, "season": se, "episode": ep, "title": etitle or "", "current": (desc or "").strip(),
             "texts": {}, "names": {}}
        for src, e in eps.items():
            hit = e.get((se, ep))
            if hit is None and etitle and norm(etitle) in byname[src]:      # no numbers: try the title
                hit = e[byname[src][norm(etitle)]]
            r["texts"][src] = hit["summary"] if hit else None
            r["names"][src] = hit["name"] if hit else ""
        rows.append(r)
    return rows


def current(row, titles=False):
    """What an episode has now: its title, or its description."""
    return row["title"] if titles else row["current"]


def offered(row, src, titles=False):
    """What a source has for an episode: its name, or its description.
    None: the source doesn't have the episode; "": it has no name / text."""
    if row["texts"].get(src) is None:
        return None
    return (row["names"].get(src) or "").strip() if titles else row["texts"][src]


def showplan(showid, source=None, extid=None, onlyempty=False, titles=False):
    """What one source would change: (title, source, its show id, [row]) with
    row = {cid, season, episode, title, current, new, status, tvname}; status
    is new / changed / same / kept / none (no text there) / nomatch.
    titles: the episode titles instead of the descriptions."""
    title, pref, saved = showinfo(showid)
    source = source or pref
    extid = extid or saved.get(source) or automatch_show(title, source)
    if not extid:
        raise SystemExit(f"no clear {SOURCES[source]} match for {title!r}: find it with  metadata.py search "
                         f"{'--tmdb ' if source == 'tmdb' else ''}\"{title}\"  then give "
                         f"{'--tmdb' if source == 'tmdb' else '--tvmaze'} ID")
    rows = []
    for r in compareplan(showid, {source: extid}):
        text, now = offered(r, source, titles), current(r, titles)
        if text is None:
            status, new = "nomatch", ""
        elif not text:
            status, new = "none", ""
        elif now == text:
            status, new = "same", text
        elif now and onlyempty:
            status, new = "kept", text
        else:
            status, new = ("changed" if now else "new"), text
        rows.append(dict(r, new=new, status=status, tvname=r["names"][source]))
    return title, source, int(extid), rows


def remember(showid, ids, prefer=None):
    """Save the show's ids on each source (and which source it prefers)."""
    for src, extid in ids.items():
        if extid:
            dbexec(f"UPDATE shows SET {IDCOL[src]} = %s WHERE id = %s", (int(extid), showid))
    if prefer in SOURCES:
        dbexec("UPDATE shows SET metasource = %s WHERE id = %s", (prefer, showid))


def applyshow(showid, source, extid, cids=None, onlyempty=False, titles=False):
    """Write one source's descriptions (or titles) for the show's episodes
    (only cids if given). Returns how many changed."""
    title, source, extid, rows = showplan(showid, source, extid, onlyempty, titles)
    col = "title" if titles else "description"
    n = 0
    for r in rows:
        if r["status"] in ("new", "changed") and (cids is None or r["cid"] in cids):
            dbexec(f"UPDATE content SET {col} = %s WHERE id = %s", (r["new"], r["cid"]))
            n += 1
    remember(showid, {source: extid}, source)
    return n


def applychoices(showid, ids, choices, prefer=None, titles=False):
    """choices: {content id: source} (anything else = keep). Writes each
    chosen description (or title) and remembers the ids. Returns how many changed."""
    rows = {r["cid"]: r for r in compareplan(showid, {s: i for s, i in ids.items()
                                                      if i and s in set(choices.values())})}
    col = "title" if titles else "description"
    n = 0
    for cid, src in choices.items():
        r = rows.get(cid)
        text = r and offered(r, src, titles)
        if text and text != current(r, titles):
            dbexec(f"UPDATE content SET {col} = %s WHERE id = %s", (text, cid))
            n += 1
    remember(showid, ids, prefer)
    return n


# ---------------------------------------------------------------------------
# TMDB
# ---------------------------------------------------------------------------
def tmdbkey():
    return (os.environ.get("LINEARTV_TMDB_KEY") or "").strip()


def _tmdb(path, **params):
    key = tmdbkey()
    if not key:
        raise WebError("TMDB needs a free API key: put LINEARTV_TMDB_KEY=... in /etc/lineartv.env "
                       "(from your TMDB account: Settings > API)")
    headers = {}
    if key.startswith("eyJ"):             # the long "API Read Access Token"
        headers["Authorization"] = "Bearer " + key
    else:                                  # the short "API Key"
        params["api_key"] = key
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    return _get(f"{TMDB}{path}?{q}", headers, site="tmdb")


def tmdb_tv_search(query):
    """TV shows on TMDB: [{id, name, year, network, summary}] best first."""
    data = _tmdb("/search/tv", query=query, include_adult="false") or {}
    return [{"id": t.get("id"), "name": t.get("name") or "", "year": (t.get("first_air_date") or "")[:4],
             "network": "", "summary": (t.get("overview") or "").strip(),
             "url": f"https://www.themoviedb.org/tv/{t.get('id')}"} for t in data.get("results", []) if t.get("id")]


def tmdb_tv_episodes(tvid):
    """{(season, number): {name, airdate, summary}} for a TMDB show, every season."""
    show = _tmdb(f"/tv/{int(tvid)}")
    if not show:
        raise WebError(f"TMDB has no show {tvid}")
    eps = {}
    for season in show.get("seasons", []):
        n = season.get("season_number")
        if n is None:
            continue
        data = _tmdb(f"/tv/{int(tvid)}/season/{int(n)}") or {}
        for e in data.get("episodes", []):
            key = (e.get("season_number", n), e.get("episode_number"))
            if key[1] is None:
                continue
            eps[key] = {"name": e.get("name") or "", "airdate": e.get("air_date") or "",
                        "summary": (e.get("overview") or "").strip(), "url": ""}
    return eps


def tmdb_search(title, year=None):
    """[{id, title, year, overview}] best first."""
    data = _tmdb("/search/movie", query=title, year=year, include_adult="false") or {}
    return [{"id": m.get("id"), "title": m.get("title") or "", "year": (m.get("release_date") or "")[:4],
             "overview": (m.get("overview") or "").strip()} for m in data.get("results", []) if m.get("id")]


def tmdb_movie(tmdbid):
    m = _tmdb(f"/movie/{int(tmdbid)}")
    if not m:
        raise WebError(f"TMDB has no movie {tmdbid}")
    return {"id": m.get("id"), "title": m.get("title") or "", "year": (m.get("release_date") or "")[:4],
            "overview": (m.get("overview") or "").strip()}


def automatch_movie(title, year):
    """The TMDB search result when exactly one has this title (and year,
    within one, if known), else None."""
    results = tmdb_search(title, year) or (tmdb_search(title) if year else [])
    exact = [r for r in results if norm(r["title"]) == norm(title)
             and (not year or not r["year"] or abs(int(r["year"]) - int(year)) <= 1)]
    return exact[0] if len(exact) == 1 else None


def movieplan(cid, tmdbid=None, onlyempty=False):
    """(movie row dict, proposed dict or None, status) for one movie."""
    rows = dbquery("SELECT id, title, year, description, tmdbid FROM content WHERE id = %s AND type = 'movie'",
                   (cid,))
    if not rows:
        raise SystemExit(f"#{cid} isn't a movie")
    mid, title, year, desc, saved = rows[0]
    movie = {"cid": mid, "title": title or "", "year": year, "current": (desc or "").strip()}
    tmdbid = tmdbid or saved
    if tmdbid:
        found = tmdb_movie(tmdbid)
    else:
        found = automatch_movie(title or "", year)      # its search result already has the overview
        if not found:
            return movie, None, "choose"
    if not found["overview"]:
        return movie, found, "none"
    if movie["current"] == found["overview"]:
        return movie, found, "same"
    if movie["current"] and onlyempty:
        return movie, found, "kept"
    return movie, found, "changed" if movie["current"] else "new"


def applymovie(cid, tmdbid, text=None):
    """Write a movie's description (TMDB's overview unless text is given) and remember its TMDB id."""
    if text is None:
        text = tmdb_movie(tmdbid)["overview"]
    dbexec("UPDATE content SET description = %s, tmdbid = %s WHERE id = %s", (text, int(tmdbid), cid))


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def _short(text, n=60):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def main(argv):
    ap = argparse.ArgumentParser(prog="metadata.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("search", help="find a show on TVmaze (or TMDB with --tmdb)")
    p.add_argument("title")
    p.add_argument("--tmdb", action="store_true", help="search TMDB instead of TVmaze")
    p = sub.add_parser("show", help="episode descriptions for one show (from the show's preferred source)")
    p.add_argument("showid", type=int)
    p.add_argument("--source", choices=["tvmaze", "tmdb"], help="where from (default: the show's choice, else tvmaze)")
    p.add_argument("--tvmaze", type=int, help="the show's TVmaze id (see: search)")
    p.add_argument("--tmdb", type=int, help="the show's TMDB id (see: search --tmdb)")
    p.add_argument("--apply", action="store_true", help="write them (otherwise just show what would change)")
    p.add_argument("--only-empty", action="store_true", help="leave descriptions that are already set")
    p.add_argument("--titles", action="store_true", help="episode titles instead of descriptions")
    p = sub.add_parser("movie", help="one movie's description from TMDB")
    p.add_argument("cid", type=int)
    p.add_argument("--tmdb", type=int, help="the movie's TMDB id")
    p.add_argument("--apply", action="store_true")
    p = sub.add_parser("movies", help="descriptions for every movie with a clear TMDB match")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--only-empty", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "search":
            for r in search_shows("tmdb" if a.tmdb else "tvmaze", a.title):
                print(f"{r['id']:>7}  {r['name']} ({r['year'] or '?'}, {r['network'] or '?'})  {_short(r['summary'])}")
        elif a.cmd == "show":
            source = a.source or ("tmdb" if a.tmdb and not a.tvmaze else "tvmaze" if a.tvmaze else None)
            extid = a.tmdb if source == "tmdb" else a.tvmaze
            title, source, tvid, rows = showplan(a.showid, source, extid, a.only_empty, a.titles)
            print(f"{title}: {SOURCES[source]} show {tvid}" + (", episode titles" if a.titles else ""))
            for r in rows:
                num = f"S{r['season']:02d}E{r['episode']:02d}" if r["season"] is not None and r["episode"] is not None else "   –  "
                print(f"  {num} {_short(r['title'], 28):28} "
                      f"{r['status']:8} {_short(r['new'] if r['status'] in ('new', 'changed') else '', 70)}")
            todo = sum(1 for r in rows if r["status"] in ("new", "changed"))
            if a.apply:
                print(f"{applyshow(a.showid, source, tvid, onlyempty=a.only_empty, titles=a.titles)} "
                      f"{'titles' if a.titles else 'descriptions'} written")
            else:
                print(f"{todo} would change (add --apply to write them)")
        elif a.cmd == "movie":
            movie, found, status = movieplan(a.cid, a.tmdb)
            if status == "choose":
                print(f"no clear TMDB match for {movie['title']!r}; candidates:")
                for r in tmdb_search(movie["title"], movie["year"])[:8]:
                    print(f"  {r['id']:>8}  {r['title']} ({r['year'] or '?'})  {_short(r['overview'])}")
                print("then: metadata.py movie", a.cid, "--tmdb ID --apply")
                return 1
            print(f"{movie['title']} -> TMDB {found['id']} {found['title']} ({found['year']}): {status}")
            print("  " + (found["overview"] or "(TMDB has no description)"))
            if a.apply and status in ("new", "changed"):
                applymovie(a.cid, found["id"], found["overview"])
                print("written")
        elif a.cmd == "movies":
            n = 0
            for (cid,) in dbquery("SELECT id FROM content WHERE type = 'movie' ORDER BY title"):
                movie, found, status = movieplan(cid, onlyempty=a.only_empty)
                print(f"  #{cid:<6} {_short(movie['title'], 34):34} {status:8} "
                      + (f"TMDB {found['id']} ({found['year']})" if found else "pick by hand: metadata.py movie " + str(cid)))
                if a.apply and status in ("new", "changed"):
                    applymovie(cid, found["id"], found["overview"])
                    n += 1
            print(f"{n} written" if a.apply else "add --apply to write the new / changed ones")
    except WebError as ex:
        raise SystemExit(str(ex))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
