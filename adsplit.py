#!/usr/bin/python3
"""Find the individual commercials in a long compilation, spot duplicates by
audio fingerprint, and make a contact sheet. Used by addcontent.py
(splitcoms, fingerprint); not run on its own.

How ads are found:
  1. One pass over the file with ffmpeg's blackdetect and silencedetect.
     A moment that is black AND silent is a strong boundary; black only or
     silent only is a weak one (fades inside an ad usually keep their sound).
  2. Choose the boundaries that make the pieces closest to standard ad
     lengths (STANDARD_LENGTHS), preferring the common 15s and 30s over
     long spots (LENGTH_PRIOR). A stray fade in the middle of a 30 s ad is
     ignored because cutting there gives two odd lengths; a missed boundary
     shows up as a non-standard piece and is flagged.
  3. Whole-tape mode (a recorded tape with programmes and breaks): long
     pieces (over TAPE_MAX_AD) are programme stretches, and ads only count
     in runs of two or more between them, so a scene that fades out twice
     30 s apart isn't taken for a commercial.
"""
import base64
import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter, defaultdict

CUTS_VERSION = 4              # how cut points are placed: saved scans from another version are made again
MIN_BLACK = 0.08              # seconds: shorter black only places a cut inside a silence (the split's
                              # "shortest black" setting; 0 = any black frame counts on its own)
STANDARD_LENGTHS = (10, 15, 30, 60, 90, 120)   # seconds; US ad lengths of the era
LENGTH_TOLERANCE = 1.5        # seconds either side of a standard length that still count as it
MIN_AD = 4.0                  # shorter pieces are never ads (title cards, gaps)
MAX_AD = 130.0                # longer pieces are flagged as "too long"
PIECE_COST = 0.5              # every cut costs a little, so ads aren't split needlessly
# Reward for cutting at each kind of boundary. A black-and-silent gap is
# almost always a real boundary, so its reward outweighs even an odd-length
# piece: those gaps are always cut, and standard lengths only decide which
# of the weaker (black-only / silence-only) hints to use.
STRONG, WEAK_BLACK, WEAK_SILENCE = 8.0, 0.8, 0.4
# How unlikely each length is, added to its piece's cost. 15s and 30s were
# the everyday spots; 60s and longer were rarer, so two or three 30s with only
# a weak hint between them are split rather than read as one long ad. A real
# 60 with a stray fade inside is still kept whole unless the fade happens to
# fall exactly at the half-way mark.
LENGTH_PRIOR = {10: 0.4, 15: 0.0, 30: 0.0, 60: 0.6, 90: 1.2, 120: 1.5}

DUPE_BER = 0.25               # fingerprints closer than this (bit error rate) are the same ad
DUPE_LENGTH_SLACK = 2.5       # ...and only if their lengths are within this many seconds


def fmt(secs):
    secs = max(secs, 0)
    return f"{int(secs // 3600)}:{int(secs % 3600 // 60):02d}:{secs % 60:04.1f}"


def mmss(secs):
    s = int(round(secs))
    return f"{s // 60}:{s % 60:02d}"


# ---------------------------------------------------------------------------
# Finding boundaries
# ---------------------------------------------------------------------------
def _scan(path, black_th, silence_db, gpu):
    cmd = ['ffmpeg', '-hide_banner', '-nostats']
    if gpu:
        cmd += ['-hwaccel', 'cuda']
    cmd += ['-i', str(path),
            # d=0: even a black flash of one frame (shorter ones only place cuts inside silences)
            '-vf', f'blackdetect=d=0:pix_th={black_th}:pic_th=0.98',
            '-af', f'silencedetect=n={silence_db}dB:d=0.12',
            '-f', 'null', '-']
    return subprocess.run(cmd, capture_output=True, text=True)


def boundaries(path, black_th=0.10, silence_db=-45, black_min=None):
    """(duration, [(time, strength, kind)]) for every possible boundary.
    black_min: the shortest black (seconds) that counts on its own (default
    MIN_BLACK); shorter black only places a cut inside a silence."""
    black_min = MIN_BLACK if black_min is None else max(float(black_min), 0.0)
    result = _scan(path, black_th, silence_db, gpu=True)
    if result.returncode != 0 or "black_start" not in result.stderr and "silence_start" not in result.stderr:
        result = _scan(path, black_th, silence_db, gpu=False)      # no CUDA: decode on the CPU
    err = result.stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    duration = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0
    found = [(float(a), float(b)) for a, b in
             re.findall(r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)", err)]
    blacks = [b for b in found if b[1] - b[0] >= black_min - 1e-6]
    flashes = [b for b in found if b[1] - b[0] < black_min - 1e-6]      # a frame or two of black
    s_starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", err)]
    s_ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", err)]
    silences = list(zip(s_starts, s_ends + [duration] * (len(s_starts) - len(s_ends))))

    cands = []
    used_silence = set()
    for bs, be in blacks:
        overlap = [(max(bs, ss), min(be, se), i) for i, (ss, se) in enumerate(silences)
                   if ss < be and bs < se]
        if overlap:
            # black and silent together: a real boundary. The cut goes in the
            # middle of the black, not of the overlap: when the sound runs a
            # little behind the picture (common in recordings), the overlap is
            # a sliver at the black's very edge, and a cut there leaves no black
            # at the start of the next ad (or the end of this one)
            a, b, i = max(overlap, key=lambda o: o[1] - o[0])
            used_silence.add(i)
            cands.append(((bs + be) / 2, STRONG, "black+silence", bs, be))
        else:
            cands.append(((bs + be) / 2, WEAK_BLACK, "black", bs, be))
    # a silence with only a black flash in it (too short to count on its own):
    # a real boundary too, cut on the flash rather than the middle of the silence
    for i, (ss, se) in enumerate(silences):
        if i in used_silence:
            continue
        inside = [(fs, fe) for fs, fe in flashes if fs < se and ss < fe]
        if inside:
            mid = (ss + se) / 2
            fs, fe = min(inside, key=lambda f: abs((f[0] + f[1]) / 2 - mid))
            used_silence.add(i)
            cands.append(((fs + fe) / 2, STRONG, "black+silence", fs, fe))
    for i, (ss, se) in enumerate(silences):
        if i not in used_silence and se - ss >= 0.2:
            cands.append(((ss + se) / 2, WEAK_SILENCE, "silence", ss, se))

    # merge candidates closer than 0.3 s, keeping the strongest
    cands.sort()
    merged = []
    for c in cands:
        if merged and c[0] - merged[-1][0] < 0.3:
            if c[1] > merged[-1][1]:
                merged[-1] = c
        else:
            merged.append(c)
    return duration, [c for c in merged if 0.5 < c[0] < duration - 0.5]


TAPE_LONG_COST = 4.0          # whole-tape mode: a programme stretch costs the same however long
TAPE_MAX_AD = 65.0            # whole-tape mode: longer pieces are programme (90/120 s spots were rare;
                              # a stretch of show between two scene fades often isn't)
TAPE_MIN_RUN = 2              # whole-tape mode: ads in a break come in runs of at least this many
LONE = "lone piece inside a programme"


def _piececost(length, tape=False):
    """(cost, nearest standard length, flag) for a piece of this length."""
    if length < MIN_AD:
        return 8.0, None, "too short"
    std = min(STANDARD_LENGTHS, key=lambda s: abs(length - s))
    # A cut piece carries some of the black gap at each end, and tape speed
    # wanders, so a real 30 often measures 31.0-31.5s: it counts as standard
    # within 1.5s, or 5% of the longer lengths (60: 3s, 120: 6s). How much an
    # off length costs when choosing cuts still grows from the tighter scale,
    # so a whole 30 with a stray fade inside isn't split into two 15s.
    tol = max(LENGTH_TOLERANCE, 0.05 * std)
    scale = max(1.0, 0.03 * std)
    d = abs(length - std)
    if tape and length > TAPE_MAX_AD:
        return TAPE_LONG_COST, None, "programme"
    if length > MAX_AD:
        # On a compilation a long piece is a missed boundary, and the longer it
        # is the more it should be broken up. On a whole tape long pieces are
        # the programmes themselves: one flat cost, so they aren't carved into
        # ad-sized bits wherever a scene fades out.
        if tape:
            return TAPE_LONG_COST, None, "programme"
        return 4.0 + (length - MAX_AD) / 30, None, "too long"
    if d <= tol:
        return PIECE_COST + 0.5 * d / scale + LENGTH_PRIOR.get(std, 0.0), std, None
    return PIECE_COST + 3.0 + min(d, 30) / 10, None, "not a standard length"


def planads(duration, cands, tape=False):
    """Choose the boundaries that best split the file into standard-length
    ads. Returns [{start, end, length, std, flag, cut_in, cut_out}].
    tape: the file is a whole recorded tape (programmes with breaks), not a
    compilation of ads; long pieces are programmes and cost a flat amount."""
    points = [(0.0, 0.0, "start", 0.0, 0.0)] + [tuple(c) + (c[0], c[0]) * (len(c) < 5) for c in cands] \
        + [(duration, 0.0, "end", duration, duration)]
    n = len(points)
    best = [float("inf")] * n
    prev = [None] * n
    best[0] = 0.0
    for j in range(1, n):
        reward = points[j][1]
        for i in range(j):
            length = points[j][0] - points[i][0]
            cost = best[i] + _piececost(length, tape)[0] - reward
            if cost < best[j]:
                best[j], prev[j] = cost, i
    path, j = [], n - 1
    while j is not None:
        path.append(j)
        j = prev[j]
    path.reverse()
    at = slide(points, path, tape)
    pieces = []
    for a, b in zip(path, path[1:]):
        start, end = at[a], at[b]
        _, std, flag = _piececost(end - start, tape)
        pieces.append({"start": round(start, 3), "end": round(end, 3), "length": round(end - start, 3),
                       "std": std, "flag": flag, "cut_in": points[a][2], "cut_out": points[b][2]})
    return pieces


SLIDE_STEP = 1001 / 30000      # cuts slide a frame at a time
SLIDE_GAIN = 0.1              # ...and only when the pieces either side come out this much closer to standard


def _offby(length):
    """How far a piece is from the nearest standard length (seconds)."""
    return min(abs(length - s) for s in STANDARD_LENGTHS)


def slide(points, path, tape=False):
    """Where each chosen cut goes within its black (or silence): the middle,
    unless a point elsewhere in it brings the pieces either side closer to
    standard lengths (an ad that opens or closes with a second of black: the
    cut belongs at the black's edge, not in its middle). {point index: time}."""
    at = {i: points[i][0] for i in path}
    for _ in range(2):                         # neighbours move too: a second pass settles it
        for k in range(1, len(path) - 1):
            i, before, after = path[k], at[path[k - 1]], at[path[k + 1]]
            lo, hi = points[i][3], points[i][4]
            if hi - lo < 2 * SLIDE_STEP:
                continue
            mid = points[i][0]
            score = lambda t: _offby(t - before) + _offby(after - t)
            best, bt = score(mid), mid
            n = int((hi - lo) / SLIDE_STEP)
            for step in range(n + 1):
                t = lo + step * SLIDE_STEP
                if score(t) < best - 1e-9:
                    best, bt = score(t), t
            at[i] = bt if score(mid) - best >= SLIDE_GAIN else mid
    return at


def _runs(pieces):
    """The runs of ad-sized pieces between programme stretches, as lists of
    indexes into pieces."""
    runs, cur = [], []
    for i, p in enumerate(pieces):
        if p["flag"] == "programme":
            if cur:
                runs.append(cur)
            cur = []
        else:
            cur.append(i)
    if cur:
        runs.append(cur)
    return runs


def _clean(pieces, run):
    """Every cut in and around the run is black and silent at once, the way
    stations joined spots (a scene fading out keeps its sound)."""
    real = [pieces[i] for i in run if pieces[i]["flag"] != "too short"]
    return bool(real) and all(p["cut_in"] in ("black+silence", "start") and p["cut_out"] in ("black+silence", "end")
                              for p in real)


def tapefilter(pieces, minrun=TAPE_MIN_RUN):
    """Whole-tape mode: a commercial break is a run of ads between programme
    stretches. A run counts as a break when it has minrun standard-length
    pieces or more, or when every cut in and around it is black and silent
    (a break whose inner boundary was missed: two 30s read as one 60). Any
    other run is a scene that happened to fade out twice: its pieces are
    flagged LONE and not added (rescue() takes a run back when one of its
    pieces turns out to be a known ad). Returns the number of breaks."""
    for run in _runs(pieces):
        ads = sum(1 for i in run if not pieces[i]["flag"])
        if ads >= minrun or _clean(pieces, run):
            continue
        for i in run:
            if pieces[i]["flag"] != "too short":
                pieces[i]["flag"] = LONE
    return countbreaks(pieces)


def countbreaks(pieces):
    """Runs with anything in them that isn't LONE."""
    return sum(1 for run in _runs(pieces)
               if any(pieces[i]["flag"] not in (LONE, "too short") for i in run))


def rescue(pieces, index):
    """Piece `index` is a known ad (its fingerprint matched one): its run was a
    break after all. Its LONE pieces get back the flag their length gives
    them (None for a standard length). Returns how many changed."""
    changed = 0
    for run in _runs(pieces):
        if index in run:
            for i in run:
                p = pieces[i]
                if p["flag"] == LONE:
                    p["flag"] = None if p.get("std") else "not a standard length"
                    changed += 1
    return changed


# ---------------------------------------------------------------------------
# Audio fingerprints (Chromaprint)
# ---------------------------------------------------------------------------
_FPTOOL = None


def fptool():
    """'ffmpeg' if ffmpeg has the chromaprint muxer, 'fpcalc' if that tool is
    installed, else None (duplicate detection off)."""
    global _FPTOOL
    if _FPTOOL is None:
        out = subprocess.run(['ffmpeg', '-hide_banner', '-muxers'], capture_output=True, text=True).stdout
        if re.search(r"\bchromaprint\b", out):
            _FPTOOL = "ffmpeg"
        elif shutil.which("fpcalc"):
            _FPTOOL = "fpcalc"
        else:
            _FPTOOL = ""
    return _FPTOOL or None


def fingerprint(path, start, length):
    """Chromaprint fingerprint (numpy uint32 array) of the audio from `start`
    for `length` seconds, or None if it can't be made."""
    try:
        import numpy as np
    except ImportError:
        return None
    tool = fptool()
    if tool == "ffmpeg":
        cmd = ['ffmpeg', '-v', 'error', '-ss', f"{start:.3f}", '-i', str(path), '-t', f"{length:.3f}",
               '-vn', '-f', 'chromaprint', '-fp_format', 'raw', '-']
        out = subprocess.run(cmd, capture_output=True).stdout
        if len(out) < 40:
            return None
        return np.frombuffer(out[: len(out) // 4 * 4], dtype="<u4").copy()
    if tool == "fpcalc":
        with tempfile.TemporaryDirectory() as tmp:
            wav = os.path.join(tmp, "a.wav")
            subprocess.run(['ffmpeg', '-v', 'error', '-ss', f"{start:.3f}", '-i', str(path),
                            '-t', f"{length:.3f}", '-vn', '-ac', '1', '-ar', '11025', wav],
                           capture_output=True)
            out = subprocess.run(['fpcalc', '-raw', '-length', str(int(length) + 1), wav],
                                 capture_output=True, text=True).stdout
        m = re.search(r"FINGERPRINT=([-\d,]+)", out)
        if not m:
            return None
        return np.array([int(v) & 0xFFFFFFFF for v in m[1].split(",")], dtype=np.uint32)
    return None


def fpencode(fp):
    return base64.b64encode(fp.astype("<u4").tobytes()).decode() if fp is not None else None


def fpdecode(text):
    if not text:
        return None
    import numpy as np
    return np.frombuffer(base64.b64decode(text), dtype="<u4").copy()


def fpcompare(a, b, maxshift=24):
    """Bit error rate between two fingerprints at their best alignment
    (shifts up to ~3 s): about 0.0-0.2 for the same audio, ~0.5 otherwise."""
    import numpy as np
    best = 1.0
    shorter = min(len(a), len(b))
    if shorter < 16:
        return best
    for shift in range(-maxshift, maxshift + 1):
        if shift >= 0:
            x, y = a[shift:], b
        else:
            x, y = a, b[-shift:]
        n = min(len(x), len(y))
        if n < 0.8 * shorter:
            continue
        diff = np.bitwise_xor(x[:n], y[:n])
        bits = np.unpackbits(diff.view(np.uint8)).sum()
        best = min(best, bits / (32.0 * n))
    return best


class FPIndex:
    """Finds which known ad (if any) a fingerprint matches. Candidates are
    found quickly by shared 20-bit chunks, then checked properly."""

    def __init__(self):
        self.fps = {}
        self.lengths = {}
        self.index = defaultdict(set)

    def add(self, key, fp, length):
        if fp is None:
            return
        self.fps[key] = fp
        self.lengths[key] = length
        for v in set((fp >> 12).tolist()):
            self.index[v].add(key)

    def match(self, fp, length):
        """(key, bit error rate) of the best match, or (None, None)."""
        if fp is None:
            return None, None
        hits = Counter()
        for v in set((fp >> 12).tolist()):
            for key in self.index.get(v, ()):
                hits[key] += 1
        best = (None, None)
        for key, n in hits.most_common(8):
            if n < 3 or abs(self.lengths[key] - length) > DUPE_LENGTH_SLACK:
                continue
            ber = fpcompare(fp, self.fps[key])
            if ber <= DUPE_BER and (best[1] is None or ber < best[1]):
                best = (key, ber)
        return best


# ---------------------------------------------------------------------------
# Contact sheet
# ---------------------------------------------------------------------------
def _thumb(path, t, out, w=240, h=180):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-ss', f"{t:.2f}", '-i', str(path), '-frames:v', '1',
                    '-vf', f'scale={w}:{h}:force_original_aspect_ratio=decrease,'
                           f'pad={w}:{h}:(ow-iw)/2:(oh-ih)/2', out], capture_output=True)
    return os.path.exists(out)


def contactsheet(path, pieces, out, cols=6):
    """One thumbnail per piece (40% of the way in), labelled with its number,
    start, length and status. Returns the sheet's path, or None."""
    with tempfile.TemporaryDirectory() as tmp:
        thumbs = []
        for k, p in enumerate(pieces):
            f = os.path.join(tmp, f"t{k:04d}.jpg")
            if not _thumb(path, p["start"] + 0.4 * p["length"], f):
                f = None
            thumbs.append(f)
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError:
            # no Pillow: plain grid without labels, in order
            frames = [t for t in thumbs if t]
            if not frames:
                return None
            for k, t in enumerate(frames):
                os.replace(t, os.path.join(tmp, f"s{k:04d}.jpg"))
            rows = (len(frames) + cols - 1) // cols
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-i', os.path.join(tmp, 's%04d.jpg'),
                            '-vf', f'tile={cols}x{rows}', '-frames:v', '1', out], capture_output=True)
            return out if os.path.exists(out) else None

        tw, th, lh, pad = 240, 180, 34, 6
        rows = (len(pieces) + cols - 1) // cols
        title_h = 30
        sheet = Image.new("RGB", (cols * (tw + pad) + pad, title_h + rows * (th + lh + pad) + pad), (24, 24, 24))
        draw = ImageDraw.Draw(sheet)
        try:
            font = ImageFont.load_default(size=13)
            bold = ImageFont.load_default(size=15)
        except TypeError:                       # older Pillow
            font = bold = ImageFont.load_default()
        draw.text((pad, 8), os.path.basename(str(path)), fill=(230, 230, 230), font=bold)
        colours = {"new": (70, 170, 90), "flag": (210, 70, 60), "dupe": (120, 120, 120)}
        for k, (p, t) in enumerate(zip(pieces, thumbs)):
            x = pad + (k % cols) * (tw + pad)
            y = title_h + pad + (k // cols) * (th + lh + pad)
            state = ("dupe" if p.get("flag") in ("programme", LONE) else "flag" if p.get("flag")
                     else "dupe" if p.get("dupe") else "new")
            draw.rectangle([x - 3, y - 3, x + tw + 2, y + th + 2], outline=colours[state], width=3)
            if t:
                sheet.paste(Image.open(t), (x, y))
            draw.text((x, y + th + 4), f"#{k + 1}  {fmt(p['start'])}  {mmss(p['length'])}",
                      fill=(235, 235, 235), font=font)
            note = (p["flag"] if p.get("flag") else p["dupe"] if p.get("dupe") else "new")
            draw.text((x, y + th + 19), note[:34], fill=colours[state], font=font)
        sheet.save(out, quality=88)
    return out
