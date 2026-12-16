#!/usr/bin/env python3
"""Show, second by second, how much of the border around the picture differs
from its usual look, for the start and end of one episode, movie or file.
That is what autogen's "cut full-frame 16:9 parts" goes by: a second where
more than WIDE_SHARE of the border differs counts as full frame. Changes nothing.

  widecheck.py CONTENTID [SECONDS]     (SECONDS at each end, default 60)
"""
import subprocess
import sys

import addcontent as A


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cid = int(sys.argv[1])
    secs = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0
    row = A.dbquery("SELECT c.sourcepath, c.cropw, c.croph, c.cropx, c.cropy, s.cutwide FROM content c "
                    "LEFT JOIN shows s ON s.id = c.showid AND c.type = 'show' WHERE c.id = %s", (cid,))
    if not row:
        raise SystemExit(f"no content #{cid}")
    path, cw, ch, cx, cy, cutwide = row[0]
    size = A.framesize(path)
    if not size:
        raise SystemExit(f"can't read {path}")
    fw, fh = size[0], size[1]
    if cw and ch:
        crop, where = (cw, ch, cx or 0, cy or 0), "stored"
    else:
        res, crop, note = A.detectcrop(path)
        where = "detected now"
        if res != "crop":
            raise SystemExit(f"no border around the picture found ({res}: {note}); nothing to compare")
    print(f"{path}\nframe {fw}x{fh}, picture {crop[0]}x{crop[1]} at {crop[2]},{crop[3]} ({where}); "
          f"show's cut-16:9 setting: {'on' if cutwide else 'off'}")
    cells = A._bordercells(crop, fw, fh)
    gw, gh = A.WIDE_GRID
    print(f"{len(cells)} border cells to compare (needs {0.05 * gw * gh:.0f}+)")
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-an", "-vf",
                          f"fps={A.WIDE_FPS},scale={gw}:{gh}:flags=area,format=gray", "-f", "rawvideo", "-"],
                         capture_output=True).stdout
    frames = A._frames(raw)
    cellset = set(cells)
    ref = bytes(sorted(f[c] for f in frames)[len(frames) // 2] if c in cellset else 0 for c in range(gw * gh))
    avgref = sum(ref[c] for c in cells) / len(cells)
    limits = [A._widediff(ref[c]) for c in cells]
    print(f"usual border brightness {avgref:.0f}/255; full frame = over {A.WIDE_SHARE:.0%} of the border "
          f"differing by over {sum(limits) / len(limits):.0f} grey levels (on average), for {A.WIDE_MIN:g}s or more\n")
    step = 1 / A.WIDE_FPS
    n = int(secs * A.WIDE_FPS)
    total = len(frames)

    def show(lo, hi):
        for k in range(lo, hi, A.WIDE_FPS):            # one line a second
            group = frames[k:k + A.WIDE_FPS]
            shares = [A._wideshare(f, cells, ref, limits) for f in group]
            bright = sum(f[c] for f in group for c in cells) / (len(cells) * len(group))
            share = max(shares)
            bar = "#" * round(share * 40)
            mark = "FULL" if share > A.WIDE_SHARE else ""
            print(f"  {A._mmss(k * step):>8}  {share:5.0%} {bar:<40} {mark:4}  border brightness {bright:3.0f}")

    print("start:")
    show(0, min(n, total))
    if total > n:
        print("end:")
        lo = max(n, total - n)
        show(lo - lo % A.WIDE_FPS, total)          # whole seconds, so each line is one second
    print("\nWhat autogen finds:", A.widespans(path, crop, fw, fh, raw) or "no full-frame parts")


if __name__ == "__main__":
    main()
