#!/usr/bin/python3
"""Linear TV channels: which channels exist and how they're set up.

    channels.py list
    channels.py add    NUMBER NAME [--callsign CALL] [--rf RF] [--notes TEXT] [--bumperset SET]
                              [--logo FILE] [--disabled]
    channels.py edit   NUMBER [--name NAME] [--callsign CALL] [--rf RF] [--notes TEXT]
                              [--bumperset SET] [--logo FILE] [--enable | --disable]
    channels.py remove NUMBER [--purge]

The playout service runs every enabled channel (within a minute of a
change) on http://<server>:8000+NUMBER/, and the nightly job builds day
files for every enabled channel. A channel uses the default seasons unless
it's given its own (schedule.py seasons).

--callsign is the short name guides show (EPG Jr allows 5 characters; if
unset it's made from the name). --rf is a note of the RF/cable channel it's
modulated onto; --bumperset and
--logo are stored for future use. Use "" to clear a field (e.g. --rf "").
Needs LINEARTV_SQLITE (or, for MariaDB, LINEARTV_DB_PASS) in the environment.
"""
import argparse
import sys

import os

from lineartv import (dbquery, dbexec, chanstr, getchannel, allchannels, requirechannel,
                      MEDIA_ROOT, callsign, parselogopos, parselogosize, logopath, logosettings,
                      LOGO_CORNERS, audiopref, loudtarget, compositelevel, scramblestyle)

HTTP_BASE_PORT = 8000                      # must match playout.py


def counts(number):
    """How much belongs to a channel: plan blocks, schedule rows, own seasons."""
    n = int(number)
    return {"plan blocks": dbquery("SELECT COUNT(*) FROM plan WHERE channel = %s", (n,))[0][0],
            "schedule rows": dbquery("SELECT COUNT(*) FROM schedule WHERE channel = %s", (n,))[0][0],
            "seasons": dbquery("SELECT COUNT(*) FROM seasons WHERE channel = %s", (n,))[0][0]}


def showchannels():
    chans = allchannels()
    if not chans:
        print("No channels yet. Add one with: channels.py add NUMBER NAME")
        return
    print(f"{'ch':>4}  {'name':20} {'call':5} {'on':3} {'port':5} {'rf':6} {'seasons':8} {'plan':>4}  extras")
    for c in chans:
        n = counts(c["number"])
        extras = []
        if c["bumperset"]:
            extras.append(f"bumpers: {c['bumperset']}")
        if c["logo"]:
            st = logosettings(c)
            missing = "" if os.path.isfile(st["path"]) else " (MISSING)"
            extras.append(f"logo: {c['logo']}{missing} {st['secs']:g}s {st['pos']} {st['size']}"
                          + (f" margin {st['margin']:g}%" if c.get("logomargin") is not None else ""))
        if c.get("audiolang"):
            extras.append(f"audio: {c['audiolang']}")
        if c.get("loudtarget"):
            extras.append("loudness: off" if c["loudtarget"] == "off" else f"loudness: {c['loudtarget']} LUFS")
        if c.get("composite"):
            extras.append(f"composite filter: {c['composite']}")
        if c.get("scramble"):
            extras.append("SCRAMBLED")
        if c.get("onceaday"):
            extras.append("once a day per show")
        if c.get("newsdir"):
            extras.append(f"news from {c['newsdir']}")
        if c["notes"]:
            extras.append(c["notes"])
        print(f"{c['number']:>4}  {(c['name'] or '')[:20]:20} {callsign(c)[:5]:5} {'yes' if c['enabled'] else 'no':3} "
              f"{HTTP_BASE_PORT + c['number']:<5} {(c['rf'] or '-')[:6]:6} "
              f"{'own' if n['seasons'] else 'default':8} {n['plan blocks']:>4}  {'; '.join(extras)}")


FIELDS = ("name", "callsign", "rf", "notes", "bumperset", "logo",
          "logosecs", "logopos", "logosize", "logomargin", "audiolang", "loudtarget", "composite", "scramble",
          "kind", "playorder", "onceaday", "newsdir", "newsmaxage")


def _checklogo(fields):
    """Validate/normalise the logo settings in fields (in place). "" = back to the default."""
    try:
        if fields.get("logopos"):
            fields["logopos"] = parselogopos(fields["logopos"])
        if fields.get("logosize"):
            fields["logosize"] = parselogosize(fields["logosize"])
    except ValueError as ex:
        raise SystemExit(str(ex))
    for k, lo, hi, what in (("logosecs", 1, 600, "logo seconds"), ("logomargin", 0, 25, "logo margin (%)")):
        v = fields.get(k)
        if v in (None, ""):
            continue
        try:
            n = int(float(v))
        except ValueError:
            raise SystemExit(f"{what}: {v!r} isn't a number")
        if not lo <= n <= hi:
            raise SystemExit(f"{what} must be between {lo} and {hi}")
        fields[k] = n
    if fields.get("logo") and not os.path.isfile(logopath({"logo": fields["logo"]})):
        print(f"note: logo file {logopath({'logo': fields['logo']})} doesn't exist (yet); "
              "the channel airs without a logo until it does")


def _checknumber(number):
    if not 1 <= int(number) <= 999:
        raise SystemExit("channel numbers go from 1 to 999")


def _checkcall(fields):
    if fields.get("callsign") and len(fields["callsign"]) > 5:
        print(f"note: {fields['callsign']!r} is longer than 5 characters; EPG Jr will cut it short")


def chanadd(number, name, enabled=True, **fields):
    """Add a channel. fields: callsign, rf, notes, bumperset, logo."""
    _checknumber(number)
    if not (name or "").strip():
        raise SystemExit("the channel needs a name")
    if getchannel(number):
        raise SystemExit(f"channel {number} already exists (use: channels.py edit)")
    _checkcall(fields)
    _checklogo(fields)
    dbexec("INSERT INTO channels (number, name, enabled, rf, notes, bumperset, logo, callsign, "
           "logosecs, logopos, logosize, logomargin) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
           (int(number), name.strip(), 1 if enabled else 0, fields.get("rf") or None,
            fields.get("notes") or None, fields.get("bumperset") or None, fields.get("logo") or None,
            fields.get("callsign") or None, fields.get("logosecs") or None, fields.get("logopos") or None,
            fields.get("logosize") or None,
            fields["logomargin"] if fields.get("logomargin") not in (None, "") else None))
    print(f"added channel {number}. Next: give it a plan (schedule.py plan add {number} ...), "
          f"then schedule.py generate {number} --season START_WEEK.\n"
          f"Its files go in {MEDIA_ROOT}/ch{chanstr(number)}; it airs on port "
          f"{HTTP_BASE_PORT + int(number)} once it has day files.")


def chanedit(number, enabled=None, **fields):
    """Change a channel. A field given as "" is cleared; None leaves it alone."""
    requirechannel(number)
    changes = {k: (v.strip() if isinstance(v, str) else v) for k, v in fields.items()
               if k in FIELDS and v is not None}
    if "name" in changes and not changes["name"]:
        raise SystemExit("the channel needs a name")
    _checklogo(changes)
    if changes.get("audiolang"):
        try:
            changes["audiolang"] = audiopref(changes["audiolang"])
        except ValueError as ex:
            raise SystemExit(str(ex))
        if changes["audiolang"] and changes["audiolang"].startswith("#"):
            raise SystemExit("a channel's audio choice is a language (e.g. eng); track numbers are per show or item")
    if "kind" in changes and changes["kind"] is not None:
        k = changes["kind"].strip().lower()
        if k not in ("", "scheduled", "schedule", "playlist"):
            raise SystemExit(f"channel type: {changes['kind']!r} isn't scheduled or playlist")
        changes["kind"] = "playlist" if k == "playlist" else ""
    if "newsdir" in changes and changes["newsdir"] is not None:
        d = changes["newsdir"].strip()
        if d and not os.path.isdir(os.path.expanduser(d)):
            raise SystemExit(f"news folder: {d} isn't a folder")
        changes["newsdir"] = os.path.abspath(os.path.expanduser(d)) if d else ""
    if "newsmaxage" in changes and changes["newsmaxage"] is not None:
        v = str(changes["newsmaxage"]).strip()
        if v == "":
            changes["newsmaxage"] = 0
        else:
            try:
                h = int(v)
            except ValueError:
                raise SystemExit(f"news max age: {v!r} isn't a number of hours")
            if not 1 <= h <= 720:
                raise SystemExit("news max age: between 1 and 720 hours")
            changes["newsmaxage"] = h
    if "onceaday" in changes and changes["onceaday"] is not None:
        v = str(changes["onceaday"]).strip().lower()
        if v not in ("on", "off", "1", "0", "yes", "no", ""):
            raise SystemExit(f"once a day: {changes['onceaday']!r} isn't on or off")
        changes["onceaday"] = 1 if v in ("on", "1", "yes") else 0
    if "playorder" in changes and changes["playorder"] is not None:
        o = changes["playorder"].strip().lower()
        if o not in ("", "order", "shuffle"):
            raise SystemExit(f"playlist order: {changes['playorder']!r} isn't order or shuffle")
        changes["playorder"] = "shuffle" if o == "shuffle" else ""
    if "scramble" in changes and changes["scramble"] is not None:
        try:
            changes["scramble"] = scramblestyle(changes["scramble"]) or ""
        except ValueError as ex:
            raise SystemExit(str(ex))
    if "composite" in changes and changes["composite"] is not None:
        try:
            changes["composite"] = compositelevel(changes["composite"]) or ""
        except ValueError as ex:
            raise SystemExit(str(ex))
    if "loudtarget" in changes and changes["loudtarget"] is not None:
        try:
            changes["loudtarget"] = loudtarget(changes["loudtarget"])
        except ValueError as ex:
            raise SystemExit(str(ex))
    changes = {k: (v if v not in ("", None) else None) for k, v in changes.items()}
    if enabled is not None:
        changes["enabled"] = 1 if enabled else 0
    if not changes:
        raise SystemExit("nothing to change (see: channels.py edit --help)")
    _checkcall(changes)
    sets = ", ".join(f"{k} = %s" for k in changes)
    old = getchannel(number)
    dbexec(f"UPDATE channels SET {sets} WHERE number = %s", (*changes.values(), int(number)))
    if "enabled" in changes and bool(changes["enabled"]) != old["enabled"]:
        print(f"channel {number} {'enabled' if changes['enabled'] else 'disabled'}; "
              "the playout service picks this up within a minute")


def chanremove(number, purge=False):
    requirechannel(number)
    n = counts(number)
    if any(n.values()) and not purge:
        have = ", ".join(f"{v} {k}" for k, v in n.items() if v)
        raise SystemExit(f"channel {number} still has {have}. Disable it instead "
                         f"(channels.py edit {number} --disable), or add --purge to delete all of it.")
    for table in ("plan", "schedule", "seasons"):
        dbexec(f"DELETE FROM {table} WHERE channel = %s", (int(number),))
    dbexec("DELETE FROM channels WHERE number = %s", (int(number),))
    print(f"removed channel {number}. Its media folder {MEDIA_ROOT}/ch{chanstr(number)} "
          "was left alone.")


def playlistcmd(number, action, args):
    import playlist
    c = getchannel(number)
    if not c:
        raise SystemExit(f"no channel {number}")
    if action == "add":
        if len(args) < 2:
            raise SystemExit("playlist add: item ID, show ID or folder PATH")
        print(playlist.add(number, args[0], " ".join(args[1:])))
    elif action in ("remove", "up", "down"):
        if len(args) != 1:
            raise SystemExit(f"playlist {action}: the entry's # (from: channels.py playlist {number})")
        if action == "remove":
            playlist.remove(number, args[0])
        else:
            playlist.move(number, args[0], -1 if action == "up" else 1)
    kind = "a playlist channel" if playlist.isplaylist(c) else \
        f"not a playlist channel yet (channels.py edit {number} --type playlist)"
    print(f"channel {number} {c['name']}: {kind}, {playlist.ORDERS[playlist.playorder(c)]}; "
          f"{playlist.describe(number)}")
    for e in playlist.entries(number):
        print(f"  #{e['id']:<5} {e['kind']:7s} {e['ref']}")
    return 0


def main(argv):
    ap = argparse.ArgumentParser(prog="channels.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list the channels")

    def fields(p, add):
        if not add:
            p.add_argument("--name")
        p.add_argument("--callsign", help="short name for guides, up to 5 characters (EPG Jr)")
        p.add_argument("--rf", help="RF/cable channel it's modulated onto (a note)")
        p.add_argument("--notes")
        p.add_argument("--bumperset", help="bumper set (for future use)")
        p.add_argument("--logo", help="logo image (PNG with transparency is best); a bare name is looked "
                                       "for in the logos folder; \"\" removes it")
        p.add_argument("--logo-secs", dest="logosecs", help="seconds the logo stays up, once per programme (default 15)")
        p.add_argument("--logo-pos", dest="logopos",
                       help="corner: br (lower right, default), bl, tr or tl")
        p.add_argument("--logo-size", dest="logosize",
                       help="small (default), medium, large, or a %% of the picture height")
        p.add_argument("--logo-margin", dest="logomargin",
                       help="%% in from the edges (default 8, inside what old TVs hide)")
        if not add:
            p.add_argument("--audio-lang", dest="audiolang",
                           help="preferred audio language for files with several tracks (e.g. eng, English, ja); "
                                "\"\" for none (the file's default track)")
            p.add_argument("--loudness", dest="loudtarget",
                           help="loudness every file is brought to, in LUFS (default -24, US broadcast), "
                                "or off; \"\" for the default")
            p.add_argument("--type", dest="kind", choices=["scheduled", "playlist"],
                           help="playlist: just plays its list of clips over and over, no time slots or "
                                "commercials (the list: channels.py playlist N ...)")
            p.add_argument("--news-dir", dest="newsdir", metavar="FOLDER",
                           help="the folder a bot writes newscasts to; the newest plays in the news slots at the "
                                "end of blocks that have one (\"\" for none)")
            p.add_argument("--news-max-age", dest="newsmaxage", metavar="HOURS",
                           help="a newscast older than this isn't used; the slot's commercials play instead "
                                "(default 24)")
            p.add_argument("--once-a-day", dest="onceaday", choices=["on", "off"],
                           help="a show airs at most once a day, across all the channel's blocks, unless no "
                                "other show can fill the slot (from the next schedule generated)")
            p.add_argument("--order", dest="playorder", choices=["order", "shuffle"],
                           help="a playlist channel's order: as listed (default) or shuffled")
            p.add_argument("--scramble", dest="scramble", choices=["on", "off"],
                           help="scramble the channel like an old premium cable channel: torn, rolling, "
                                "mostly colourless picture and a muffled sound with sync buzz (default off)")
            p.add_argument("--composite", dest="composite", choices=["off", "light", "strong"],
                           help="soften the picture slightly for composite/RF on a CRT: less dot crawl on sharp "
                                "edges and less flicker on thin lines (default off)")

    p = sub.add_parser("add", help="add a channel")
    p.add_argument("number", type=int)
    p.add_argument("name")
    fields(p, True)
    p.add_argument("--disabled", action="store_true", help="add it switched off")

    p = sub.add_parser("edit", help="change a channel")
    p.add_argument("number", type=int)
    fields(p, False)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--enable", action="store_true")
    g.add_argument("--disable", action="store_true")

    p = sub.add_parser("playlist", help="a playlist channel's list of clips: show, add, remove, move")
    p.add_argument("number", type=int)
    p.add_argument("action", nargs="?", default="list", choices=["list", "add", "remove", "up", "down"])
    p.add_argument("args", nargs="*", help="add: item ID | show ID | folder PATH; remove/up/down: ENTRY "
                                           "(the # from list)")

    p = sub.add_parser("remove", help="remove a channel")
    p.add_argument("number", type=int)
    p.add_argument("--purge", action="store_true",
                   help="also delete its plan, schedule and seasons")

    a = ap.parse_args(argv)
    if a.cmd == "list":
        showchannels()
        return 0
    if a.cmd == "add":
        chanadd(a.number, a.name, not a.disabled,
                **{k: getattr(a, k, None) for k in FIELDS if k != "name"})
    elif a.cmd == "edit":
        chanedit(a.number, True if a.enable else False if a.disable else None,
                 **{k: getattr(a, k) for k in FIELDS})
    elif a.cmd == "remove":
        chanremove(a.number, a.purge)
    elif a.cmd == "playlist":
        return playlistcmd(a.number, a.action, a.args)
    showchannels()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
