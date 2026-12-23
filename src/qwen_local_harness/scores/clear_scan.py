"""Read clear, single-staff parts straight from the picture of one page.

Audiveris expects engraved shapes and loses most of a hand-copied part. This
reader follows the five lines, straightens every staff and measures heads, stems,
beams, rests, accidentals and repeat signs. A bar counts as read only when its
values fill the metre; everything else is returned with its doubt. The same
hand draws its signs alike, so signs confirmed by one pass support the next.

Runs as its own process (see adapters.decode): no imports from the package besides
the reference drawings, no network, no text from the page in the output.
"""

import base64
import bisect
import json
import math
import statistics
import sys
import zlib
from fractions import Fraction as F
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    import engraved_shapes
    import scan_shapes
else:
    from . import engraved_shapes, scan_shapes


def groups(it, gap=1):
    o = []
    for i in it:
        if o and o[-1][-1] + gap >= i:
            o[-1].append(i)
        else:
            o.append([i])
    return o


def staves(im):
    """five lines on a possibly slanted page: rows of the left third and right third."""
    W, H = im.size
    out = []

    def rows(a, b):
        r = im.crop((a, 0, b, H)).resize((1, H), Image.Resampling.BOX).tobytes()
        l = [(statistics.mean(g), len(g)) for g in groups(i for i, v in enumerate(r) if v < 175)]
        l = [y for y, n in l]
        k = []
        while len(l) >= 5:
            s = (l[4] - l[0]) / 4
            if s > 8 and all(abs(l[i] - l[0] - i * s) < 0.2 * s for i in range(5)):
                k.append((l[0], s))
                l = l[5:]
            else:
                l.pop(0)
        return k

    # Any window can be interrupted by notes; combine several across the page.
    seen = []
    for f in (0.12, 0.2, 0.28, 0.36, 0.44, 0.52, 0.6, 0.68, 0.76, 0.84):
        for y, q in rows(int(W * f), int(W * (f + 0.03))):
            seen.append((y, q, W * (f + 0.015)))
    if not seen:
        return out
    q0 = statistics.median(q for _, q, _ in seen)
    clusters = []
    for y, q, x in sorted(seen):
        if abs(q - q0) > 0.12 * q0:
            continue
        c = next((c for c in clusters if abs(c[-1][0] - y) < 3 * q0), None)
        if c is None:
            clusters.append([(y, q, x)])
        else:
            c.append((y, q, x))
    for c in clusters:
        if len(c) < 2:
            continue
        q = statistics.median(t[1] for t in c)

        # beams and ledger lines can look like a sixth line: take the comb seen most widely
        def seen5(y0, x0):
            n = 0
            for f in range(5, 96, 5):
                x = W * f / 100
                col = (
                    im.crop((int(x), 0, int(x) + max(6, int(W * 0.012)), H))
                    .resize((1, H), Image.Resampling.BOX)
                    .tobytes()
                )
                near = lambda t: min(col[max(0, min(H - 1, round(t) + o))] for o in range(-4, 5)) < 175
                n += all(near(y0 + k * q) for k in range(5)) - 0.5 * near(y0 - q) - 0.5 * near(y0 + 5 * q)
            return n

        y, _, x = max(c, key=lambda t: (seen5(t[0], t[2]), -abs(t[2] - W / 2)))
        out.append((y, y, q, x, x))
    return out


def trace(im, y, s, x0):
    """Follow a comb of five lines in narrow strips, both ways. Returns {x: top line y}."""
    W, H = im.size
    step = max(8, round(s * 0.6))
    path = {}

    def prof(x):
        a = max(0, x - step)
        return im.crop((a, 0, min(W, x + step), H)).resize((1, H), Image.Resampling.BOX).tobytes()

    def score(p, t):
        v = 0
        hit = 0
        for k in range(5):
            j = t + k * s
            if not 1 <= j < H - 1:
                return -999, 0
            on = 255 - min(p[round(j) - 1], p[round(j)], p[min(H - 1, round(j) + 1)])
            mid = 255 - p[min(H - 1, round(j + s / 2))]
            v += on - 0.5 * mid
            hit += on > 70
        return v, hit

    for sign in (-1, 1):
        t = y
        x = round(x0)
        miss = 0
        while 0 <= x < W:
            p = prof(x)
            (v, h), t2 = max((score(p, t + o / 2), t + o / 2) for o in range(-6, 7))
            if h >= 4:
                t = 0.5 * t + 0.5 * t2
                path[x] = t
                miss = 0
            else:
                miss += 1
                if miss > 3:
                    break
            x += sign * step
    return path


U = 20  # pixels per staff space
TOP = 7
TALL = 18  # spaces above the top line, total height


def rectify(im, y0, s, x0):
    W, H = im.size
    path = trace(im, y0, s, x0)
    xs = sorted(path)
    sm = [(x, statistics.median(path[q] for q in xs[max(0, i - 4) : i + 5])) for i, x in enumerate(xs)]
    left, right = xs[0], xs[-1]
    k = U / s
    w = round((right - left + 3 * s) * k)
    org = left - 1.5 * s
    out = Image.new("L", (w, TALL * U), 255)
    step = 60
    X = [a for a, _ in sm]

    def yat(x):
        i = bisect.bisect(X, x)
        if i == 0:
            return sm[0][1]
        if i == len(X):
            return sm[-1][1]
        (a, b), (c, d) = sm[i - 1], sm[i]
        return b + (d - b) * (x - a) / (c - a)

    mesh = []
    for u in range(0, w, step):
        v = min(w, u + step)
        a = org + u / k
        b = org + v / k
        ya = yat(a) - TOP * s
        yb = yat(b) - TOP * s
        mesh.append(((u, 0, v, TALL * U), (a, ya, a, ya + TALL * s, b, yb + TALL * s, b, yb)))
    # white margin so that nothing is sampled outside
    pad = int(12 * s)
    big = Image.new("L", (W + 2 * pad, H + 2 * pad), 255)
    big.paste(im, (pad, pad))
    mesh = [(b, tuple(v + pad for v in q)) for b, q in mesh]
    out = big.transform(out.size, Image.Transform.MESH, mesh, Image.Resampling.BICUBIC, fillcolor=255)
    return out, (org, s), yat


def page(path):
    im = ImageOps.autocontrast(Image.open(path).convert("L"), cutoff=(1, 20))
    return [rectify(im, y0, s, x0) for y0, y1, s, x0, x1 in staves(im)]


L = [TOP * U + k * U for k in range(5)]


def binar(st):
    return st.point(lambda v: 255 if v < 150 else 0)  # white = ink


def comps(b, minarea=1):
    """8-connected runs; returns list of (bbox, area, runs)."""
    w, h = b.size
    raw = b.tobytes()
    par = []
    runs = []
    prev = []

    def find(i):
        while par[i] != i:
            par[i] = par[par[i]]
            i = par[i]
        return i

    for y in range(h):
        row = raw[y * w : (y + 1) * w]
        cur = []
        x = row.find(255)
        while x >= 0:
            e = row.find(0, x)
            e = w if e < 0 else e
            i = len(par)
            par.append(i)
            runs.append((y, x, e))
            cur.append(i)
            x = row.find(255, e)
        j = 0
        for i in cur:
            _, a, z = runs[i]
            while j < len(prev) and runs[prev[j]][2] < a:
                j += 1
            k = j
            while k < len(prev) and runs[prev[k]][1] <= z:
                r, s = find(i), find(prev[k])
                if r != s:
                    par[max(r, s)] = min(r, s)
                k += 1
        prev = cur
    d = {}
    for i, r in enumerate(runs):
        d.setdefault(find(i), []).append(r)
    out = []
    for rs in d.values():
        area = sum(e - x for _, x, e in rs)
        if area >= minarea:
            out.append(
                (
                    (min(r[1] for r in rs), rs[0][0], max(r[2] for r in rs), max(r[0] for r in rs) + 1),
                    area,
                    rs,
                )
            )
    return sorted(out, key=lambda c: c[0])


MID = L[2]


def shift_min(b, dx, dy, n):
    out = b
    lo = -(n // 2)
    for k in range(n):
        o = lo + k
        if o:
            out = ImageChops.darker(out, ImageChops.offset(b, dx * o, dy * o))
    return out


def shift_max(b, dx, dy, n):
    out = b
    lo = -(n // 2)
    for k in range(n):
        o = lo + k
        if o:
            out = ImageChops.lighter(out, ImageChops.offset(b, dx * o, dy * o))
    return out


def unline(b):
    """Drop staff-line pixels, following each line, but keep strokes thicker than the line."""
    w, h = b.size
    px = b.load()
    out = b.copy()
    q = out.load()
    found = []
    for y in L:
        c = float(y)
        for x in range(w):
            r = round(c)
            t = next((r + o for o in (0, 1, -1, 2, -2, 3, -3, 4, -4) if px[x, r + o]), None)
            if t is None:
                continue
            a = z = t
            while px[x, a - 1]:
                a -= 1
            while px[x, z + 1]:
                z += 1
            if z - a < 7:
                c = max(y - 6, min(y + 6, c + 0.12 * ((a + z) / 2 - c)))
            found.append((x, a, z))
    lw = statistics.median(z - a + 1 for _, a, z in found) if found else 3
    HEAD["lw"] = lw
    for x, a, z in found:
        if z - a + 1 <= lw + 1:
            for t in range(a, z + 1):
                q[x, t] = 0
    # level leftovers with nothing above or below
    for (x0, y0, x1, y1), area, rs in comps(out, 1):
        if y1 - y0 <= lw + 3 and any(abs((y0 + y1) / 2 - y) < 6 for y in L) and (x1 - x0 >= 9 or area < 14):
            for y, i, e in rs:
                for x in range(i, e):
                    q[x, y] = 0
    return out


HEAD = {}


def oval(w=28, h=19, tilt=-24, rim=4.5):
    """Pixels of a head's outline and of its inside, around its centre."""
    c, s = math.cos(math.radians(tilt)), math.sin(math.radians(tilt))
    edge, inside = [], []
    for y in range(-14, 15):
        for x in range(-18, 19):
            u, v = x * c + y * s, y * c - x * s
            if math.hypot(u / (w / 2 - rim), v / (h / 2 - rim)) < 0.95:
                inside.append((x, y))
            elif math.hypot(u / (w / 2), v / (h / 2)) <= 1:
                edge.append((x, y))
    return edge, inside


OVAL = oval()


class Staff:
    def __init__(s, st):
        s.gray = st
        s.b = binar(st)
        s.u = unline(s.b)
        s.w, s.h = st.size
        s.B = s.b.load()
        s.P = s.u.load()
        s.long = []
        s.boxes()
        s.bars()
        s.ledgers()
        s.heads()
        s.stems()
        s.hollow()
        s.named = printed_clef(s)
        s.group()
        s.lines()

    def vrun(s, x, y, P=None, gap=0):
        P = P or s.P
        a = y
        z = y
        while a > 0 and P[x, a - 1]:
            a -= 1
        while z < s.h - 1 and P[x, z + 1]:
            z += 1
        return a, z

    def boxes(s):
        """Framed rehearsal marks above the staff are not notes."""
        s.frames = []
        for (x0, y0, x1, y1), area, rs in comps(ImageChops.invert(s.u), 500):
            if (
                28 <= x1 - x0 <= 110
                and 26 <= y1 - y0 <= 70
                and y1 < L[0] + 4
                and area > 0.45 * (x1 - x0) * (y1 - y0)
            ):
                s.frames.append((x0 - 9, y0 - 9, x1 + 9, y1 + 9))
        for (x0, y0, x1, y1), area, rs in comps(s.u, 60):
            # a frame cut by the crop still has its long level base
            if y0 == 0 and y1 < L[0] - 6 and 40 <= x1 - x0 <= 110 and y1 > 30:
                s.frames.append((x0 - 2, 0, x1 + 2, y1 + 2))
        for f in s.frames:
            ImageDraw.Draw(s.u).rectangle(f, fill=0)
        s.P = s.u.load()

    def bars(s):
        """Vertical strokes spanning exactly the staff. Slanted hand strokes: allow 2 px per side."""
        P = s.B
        hit = []
        any3 = lambda x, y: P[x, y] or P[x - 1, y] or P[x + 1, y]
        for x in range(2, s.w - 2):
            n = sum(1 for y in range(L[0], L[4] + 1) if any3(x, y))
            if n < 77:
                continue
            up = 0
            for y in range(L[0] - 1, L[0] - 40, -1):
                if not (any3(x, y) or P[x - 2, y] or P[x + 2, y]):
                    break
                up += 1
            dn = 0
            for y in range(L[4] + 1, L[4] + 40):
                if not (any3(x, y) or P[x - 2, y] or P[x + 2, y]):
                    break
                dn += 1
            if up < 13 and dn < 13:
                hit.append(x)
        s.up = [(round(sum(g) / len(g)), g[-1] - g[0]) for g in groups(hit, 3) if g[-1] - g[0] <= 22]
        # two slanted strokes through an upright: repeat of two bars
        s.cross = []
        for x, t in s.up:

            def runs(c):
                r = []
                k = 0
                for y in range(L[0] - 4, L[4] + 6):
                    v = s.P[c, y] if 0 < c < s.w else 0
                    if v:
                        k += 1
                    elif k:
                        r.append((y - k / 2, k))
                        k = 0
                return [m for m, n in r if 4 <= n <= 15]

            a = [runs(x - o) for o in (15, 22, 29)]
            b = [runs(x + o) for o in (15, 22, 29)]
            if all(len(v) >= 2 for v in a + b):
                lo = statistics.mean(statistics.mean(v[-2:]) for v in a)
                hi = statistics.mean(statistics.mean(v[:2]) for v in b)
                if 4 < lo - hi < 40 and abs(lo - MID) < 22 and abs(hi - MID) < 22:
                    s.cross.append(x)
        for x in s.cross:
            for c in comps(s.u, 40):
                if x - 75 < c[0][0] and c[0][2] < x + 75 and c[0][1] > L[0] - 8 and c[0][3] < L[4] + 10:
                    for y, i, e in c[2]:
                        ImageDraw.Draw(s.u).line((i, y, e - 1, y), fill=0)
        s.P = s.u.load()

    def lines(s):
        """Uprights that belong to no note are barlines; one crossed by slanted strokes is a repeat."""
        s.barx = []
        for x, t in s.up:
            if any(c["stem"] and min(abs(c["stem"]["x"] - x), abs(c["stem"]["tx"] - x)) < 8 for c in s.C):
                continue
            if x in s.cross:
                continue
            if s.barx and x - s.barx[-1] < 26:
                s.barx[-1] = x
                continue
            s.barx.append(x)

    def ledgers(s):
        """Level strokes outside the staff, by long horizontal runs."""
        s.led = []
        raw = s.u.tobytes()
        rows = {}
        for y in list(range(6, L[0] - 9)) + list(range(L[4] + 10, s.h - 6)):
            row = raw[y * s.w : (y + 1) * s.w]
            x = row.find(255)
            while x >= 0:
                e = row.find(0, x)
                e = s.w if e < 0 else e
                if e - x >= 33:
                    rows.setdefault(y, []).append((x, e))
                x = row.find(255, e)
        act = []
        for y in sorted(rows):
            for x, e in rows[y]:
                m = next((t for t in act if t[3] >= y - 1 and min(t[1], e) - max(t[0], x) > 20), None)
                if m:
                    m[0] = min(m[0], x)
                    m[1] = max(m[1], e)
                    m[3] = y
                    m[4] += (e - x) * y
                    m[5] += e - x
                else:
                    act.append([x, e, y, y, (e - x) * y, e - x])
        for x, e, y0, y1, c, n in act:
            if e - x <= 125 and y1 - y0 <= 13:
                s.led.append((x, e, c / n))
            elif e - x > 125 and y1 - y0 <= 40:
                s.long = getattr(s, "long", []) + [(x, e, c / n)]
        # the arc of an open head beside its ledger line is not a second line
        s.led = [
            l
            for l in s.led
            if not any(
                o is not l
                and abs(o[2] - l[2]) < 14
                and o[0] <= (l[0] + l[1]) / 2 <= o[1]
                and o[1] - o[0] > 1.35 * (l[1] - l[0])
                for o in s.led
            )
        ]

    def heads(s):
        core = shift_min(shift_min(s.u, 0, 1, 12), 1, 0, 10)
        s.H = []
        cs = comps(core, 3)
        one = [
            c[0][3] - c[0][1] + 11
            for c in cs
            if c[0][3] - c[0][1] <= 17 and 4 <= c[0][2] - c[0][0] <= 22 and L[0] < c[0][1] < L[4]
        ]
        one = HEAD.get("h") or (min(24, max(17, statistics.median(one))) if len(one) > 4 else 19)
        for (x0, y0, x1, y1), area, rs in cs:
            w = x1 - x0 + 10
            t, z = y0 - 6, y1 + 5
            if w > 42 or w < 13:
                continue
            xc = sum((e - a) * (a + e - 1) / 2 for r, a, e in rs) / area
            for l in s.led:
                if l[0] - 4 <= xc <= l[1] + 4:
                    fit = lambda v: min(abs(v - one - 20 * k) for k in range(4)) + (9 if v < one - 6 else 0)
                    if t - 3 <= l[2] <= t + 9 and z - t >= 20 and fit(z - l[2] - 3) < fit(z - t):
                        t = l[2] + 3
                    elif z - 9 <= l[2] <= z + 3 and z - t >= 20 and fit(l[2] - 3 - t) < fit(z - t):
                        z = l[2] - 3
            h = z - t
            n = 1 + max(0, int((h - one) / 20 + 0.42))
            if n > 4:
                continue
            for i in range(n):
                hh = min(one + 1, h / n if n > 1 else h)
                yc = (t + z) / 2 if n == 1 else t + hh / 2 + i * (h - hh) / (n - 1)
                s.H.append(dict(x=xc, y=yc, w=min(w, 30), h=hh, kind="f", core=area / n))

    def stem(s, h):
        x, y, w = h["x"], h["y"], h["w"]
        best = None
        for d, rng in (
            (-1, range(round(x + w / 2 - 9), round(x + w / 2 + 7))),
            (1, range(round(x - w / 2 - 7), round(x - w / 2 + 9))),
        ):
            for c in rng:
                if not 3 < c < s.w - 3:
                    continue
                for y0 in (round(y), round(y) + d * 5, round(y) - d * 4):
                    if not (0 < y0 < s.h - 1 and s.P[c, y0]):
                        continue
                    cx, yy = c, y0
                    n = thin = 0
                    while 0 < yy + d < s.h - 1:
                        q = next(
                            (cx + o for o in (0, 1, -1) if 0 < cx + o < s.w - 1 and s.P[cx + o, yy + d]), None
                        )
                        if q is None or abs(q - c) > 10:
                            break
                        cx = q
                        yy += d
                        n += 1
                        if n > 12:
                            a = cx
                            while a > 0 and s.P[a - 1, yy] and cx - a < 12:
                                a -= 1
                            z = cx
                            while z < s.w - 1 and s.P[z + 1, yy] and z - cx < 12:
                                z += 1
                            thin += z - a <= 8
                    ty0, ty1 = cx, yy
                    if n >= 36 and thin >= 0.42 * (n - 12) and (best is None or n > best["n"]):
                        # how far the stroke runs past the head on the other side
                        cx, yy = c, y0
                        back = 0
                        while 0 < yy - d < s.h - 1:
                            q = next(
                                (cx + o for o in (0, 1, -1) if 0 < cx + o < s.w - 1 and s.P[cx + o, yy - d]),
                                None,
                            )
                            if q is None:
                                break
                            cx = q
                            yy -= d
                            back += 1
                        best = dict(n=n, x=c, tx=ty0, ty=ty1, d=d, back=back + (y0 - y) * -d)
        return best

    def hollow(s):
        """White islands of head size. The picture with its lines keeps thin rings closed."""
        s.O = []
        cand = []
        for src in (s.b, s.u):
            isl = []
            for (x0, y0, x1, y1), area, rs in comps(ImageChops.invert(src), 9):
                w, h = x1 - x0, y1 - y0
                if 5 <= w <= 36 and 2 <= h <= 20 and y0 > 7 and y1 < s.h - 7:
                    isl.append([x0, y0, x1, y1, area, rs])
            if src is s.b:  # halves split by a staff or ledger line
                isl.sort(key=lambda t: t[1])
                used = set()
                for i, p in enumerate(isl):
                    for j in range(i + 1, len(isl)):
                        q = isl[j]
                        if i in used or j in used:
                            continue
                        if (
                            0 <= q[1] - p[3] <= 13
                            and min(p[2], q[2]) - max(p[0], q[0]) >= 3
                            and q[3] - p[1] <= 21
                        ):
                            used |= {i, j}
                            cand.append(
                                [
                                    min(p[0], q[0]),
                                    p[1],
                                    max(p[2], q[2]),
                                    q[3],
                                    p[4] + q[4] + 4 * (min(p[2], q[2]) - max(p[0], q[0])),
                                    p[5] if p[4] > q[4] else q[5],
                                    p[5] + q[5],
                                ]
                            )
                cand += [p for i, p in enumerate(isl) if i not in used]
            else:
                cand += isl
        for x0, y0, x1, y1, area, rs, *both in cand:
            w, h = x1 - x0, y1 - y0
            if w < 6 or h < 5 or area < 24:
                continue
            # the wall must be drawn by hand or print, not borrowed from staff lines
            row = {}
            for y, a, e in both[0] if both else rs:
                row[y] = (min(a, row.get(y, (a, e))[0]), max(e, row.get(y, (a, e))[1]))
            free = [y for y in row if all(abs(y - t) > 3 for t in L)] or list(row)
            side = [0, 0]
            for y in free:
                a, e = row[y]
                side[0] += any(s.B[max(0, a - k), y] for k in (1, 2, 3))
                side[1] += any(s.B[min(s.w - 1, e - 1 + k), y] for k in (1, 2, 3))
            if min(side) < 0.6 * len(free):
                continue
            weak = False
            t0, t1 = min(row), max(row)
            top = [any(s.P[x, max(0, t0 - k)] for k in (1, 2, 3, 4)) for x in range(*row[t0])]
            bot = [any(s.P[x, min(s.h - 1, t1 + k)] for k in (1, 2, 3, 4)) for x in range(*row[t1])]
            if min(sum(top) / len(top), sum(bot) / len(bot)) < 0.3:
                # closed only by staff lines: a ring is round, the cell of a grid is not
                if area > 0.82 * w * h:
                    continue
                mx = lambda ys: statistics.mean((row[y][0] + row[y][1]) / 2 for y in ys)
                ys = sorted(row)
                q = max(1, len(ys) // 3)
                # an open head leans up to the right and fills the space between two lines
                weak = not (
                    14 <= w <= 28
                    and h >= 12
                    and 0.4 < area / (w * h) < 0.68
                    and 4 <= mx(ys[:q]) - mx(ys[-q:]) <= 16
                    and row[ys[0]][1] - row[ys[0]][0] < 0.75 * w
                    and row[ys[-1]][1] - row[ys[-1]][0] < 0.75 * w
                )
            xc, yc = (x0 + x1) / 2, (y0 + y1) / 2
            r, l0, l1 = max(rs, key=lambda t: t[2] - t[1])

            def out(d, x):
                k = 0
                while k < 16 and 0 < x < s.w - 1 and s.B[x, r]:
                    x += d
                    k += 1
                return k

            tl, tr = out(-1, l0 - 1), out(1, l1)
            W = w + min(tl, 8) + min(tr, 8)
            p, err = s.pos(xc, yc, max(W, w + 8))
            if W < 18 or W > 54 or p < -9 or p > 19:
                continue
            if (p < -1 or p > 9) and not any(k[0] - 6 <= xc <= k[1] + 6 for k in s.led):
                continue

            def wall(x):
                if not (0 < x < s.w and s.P[x, r]):
                    return False
                q = s.vrun(x, r)
                return q[0] < y0 - 9 and q[1] > y1 + 9

            if any(wall(l0 - k) for k in (1, 2, 3, 4)) and any(wall(l1 + k - 1) for k in (1, 2, 3, 4)):
                continue
            solid = [
                f
                for f in s.H
                if (f["stem"] or f["core"] >= 60) and abs(f["x"] - xc) < 20 and abs(f["y"] - yc) < 16
            ]
            if solid and (area < 70 or w < 10 or len(solid) > 1 or max(f["core"] for f in solid) >= 60):
                continue
            mine = solid
            m = next((k for k in s.O if abs(k["x"] - xc) < 12 and abs(k["y"] - yc) < 14), None)
            half = next(
                (
                    (k, l[2])
                    for k in s.O
                    for l in s.led
                    if l[0] < xc < l[1]
                    and abs(k["x"] - xc) < 24
                    and abs(k["y"] - yc) < 25
                    and min(k["y"], yc) < l[2] < max(k["y"], yc)
                    and min(area, k["area"]) < 190
                ),
                None,
            )
            if half and not m:  # one open head cut in two by its ledger line
                k, ly = half
                k.update(
                    x=(k["x"] + xc) / 2,
                    y=ly,
                    w=max(k["w"], W) + 4,
                    area=area + k["area"],
                    y0=min(k["y0"], y0),
                    y1=max(k["y1"], y1),
                )
                continue
            if m:
                if area > m["area"]:
                    m.update(x=xc, y=yc, w=max(W, w + 8), h=h + 7, area=area)
            else:
                s.O.append(
                    dict(
                        x=xc,
                        y=yc,
                        w=max(W, w + 8),
                        h=h + 7,
                        kind="o",
                        area=area,
                        weak=weak,
                        y0=y0,
                        y1=y1,
                        over=mine,
                        flat=wall(l0 - 1)
                        or wall(l0 - 2)
                        or s.P[max(0, l0 - 2), r]
                        and s.vrun(l0 - 2, r)[0] < y0 - 14,
                    )
                )

    def stems(s):
        for h in s.H:
            h["stem"] = s.stem(h)

    def beams(s, st, ys):
        """Strokes joining the tip on either side."""
        d = -st["d"]
        ty = st["ty"]
        tx = st["tx"]
        room = min(abs(y - ty) for y in ys) - 11
        res = []
        for sgn in (-1, 1):
            best = 0
            for off in (6, 8, 10, 12):
                x = tx + sgn * off
                if not 0 < x < s.w - 1:
                    continue
                n = 0
                last = -3
                k = -5
                run = 0
                while k <= min(46, room):
                    y = ty + d * k
                    ink = 0 < y < s.h and s.P[x, y]
                    if ink:
                        run += 1
                    if (not ink or k == min(46, room)) and run:
                        a = k - run
                        line = (
                            any(abs(y - d * (run + 1) / 2 - t) < 4.5 for t in L)
                            and run <= HEAD.get("lw", 3) + 3
                        )
                        if line:
                            pass
                        elif 2 <= run <= 15 and a - last <= ((13 if sgn < 0 else 21) if n == 0 else 15):
                            n += 1
                            last = k
                        elif run > 15 and a - last <= (13 if sgn < 0 else 21):
                            n += round(run / 14)
                            last = k
                        run = 0
                    k += 1
                best = max(best, n)
            res.append(best)
        return res

    def ring(s, x, y):
        """Darkness of the outline and of the lighter part inside a head standing here."""
        g = s.gray.load()

        def dark(p):
            return [255 - g[x + a, y + b] if 0 <= x + a < s.w and 0 <= y + b < s.h else 0 for a, b in p]

        edge, inside = OVAL
        light = sorted(dark(inside))
        return sum(dark(edge)) / len(edge) / 255, light[len(light) // 4] / 255

    def orphans(s):
        """A stem without a head: a ledger or staff line closed the hole of an open one."""
        taken = [h["stem"] for h in s.H + s.O if h["stem"] and (h["kind"] == "o" or h["core"] >= 45)]
        for (x0, y0, x1, y1), area, rs in comps(shift_min(s.u, 0, 1, 40), 2):
            if x1 - x0 > 9:
                continue
            x, a, z = round((x0 + x1) / 2), y0 - 20, y1 + 19
            if any(abs(x - b) < 9 for b, _ in s.up) or any(
                min(abs(x - t["x"]), abs(x - t["tx"])) < 10 for t in taken
            ):
                continue
            found = []
            for d, cx, end in ((-1, x - 12, z), (1, x + 12, a)):
                rough = []
                for i in (-3, 0, 3):
                    for y in range(end - 14, end + 15, 3):
                        edge, light = s.ring(cx + i, y)
                        rough.append((edge - light / 2, edge, light, cx + i, y, d))
                _, _, _, i, j, _ = max(rough)
                for q in (-1, 0, 1):
                    for y in (j - 1, j, j + 1):
                        edge, light = s.ring(i + q, y)
                        found.append((edge - light / 2, edge, light, i + q, y, d))
            _, edge, light, cx, y, d = max(found)
            # the inside of a solid head stays dark even where print or paper is uneven
            if edge < 0.72 or light > 0.72:
                continue
            h = dict(x=cx, y=y, w=28, h=20, kind="o", area=150, weak=False, y0=y - 6, y1=y + 6, over=[], flat=False)
            h["stem"] = s.stem(h)
            if h["stem"] and h["stem"]["d"] == d and s.held(h):
                if s.named and max(s.like(h)[1:]) < 0.55:
                    continue
                s.O.append(h)

    def like(s, h):
        """Likeness of a head to the engraved ones: solid, half and whole."""
        step = 2 * round((L[4] - h["y"]) / 2)
        out = []
        for name, half in (("blackHead", 12), ("halfHead", 12), ("wholeHead", 17)):
            x = h["x"] - half
            out.append(max(match(s, name, step + d, x - 4, x + 4)[0] for d in (-2, 0, 2)))
        return out

    def group(s):
        """Heads on one stem make a chord."""
        s.C = []
        for h in s.O:
            h["stem"] = s.stem(h)
            if s.named and h["weak"]:
                solid, half, whole = s.like(h)
                h["weak"] = max(half, whole) < max(0.8, solid + 0.08)
        s.orphans()
        # tremolo strokes hide a stem from the lower heads: share the one that passes by
        for h in s.O + [f for f in s.H if f["core"] > 70]:
            if h["stem"]:
                continue
            for g in s.O + s.H:
                t = g["stem"]
                if (
                    t
                    and g is not h
                    and min(g["y"], t["ty"]) - 4 <= h["y"] <= max(g["y"], t["ty"]) + 4
                    and abs(abs(t["x"] - h["x"]) - h["w"] / 2) < 8
                    and abs(g["x"] - h["x"]) < 26
                ):
                    h["stem"] = dict(t, back=0)
                    break
        s.cc = [c[0] for c in comps(s.u, 60)]
        s.O = [h for h in s.O if not (h["stem"] and s.symbol(h))]
        # a compact shape that reads well as an accidental or a rest is not a note
        for c in joined(comps(s.u, 40)):
            b = c[0]
            if (
                12 <= b[2] - b[0] <= 54
                and 40 <= b[3] - b[1] <= 92
                and any(b[0] <= h["x"] < b[2] and b[1] <= h["y"] < b[3] for h in s.O)
                and not any(
                    b[0] <= h["x"] < b[2] and b[1] <= h["y"] < b[3] and h["stem"] and h["core"] > 70
                    for h in s.H
                )
            ):
                if classify(mask(c), ("sharp", "natural", "flat", "q"))[0][0] < 0.7:
                    s.O = [h for h in s.O if not (b[0] <= h["x"] < b[2] and b[1] <= h["y"] < b[3])]
        lone = lambda h: any(
            c[0] <= h["x"] < c[2]
            and c[1] <= h["y"] < c[3]
            and 26 <= c[2] - c[0] <= 58
            and 14 <= c[3] - c[1] <= 48
            for c in s.cc
        )
        s.O = [
            h
            for h in s.O
            if not h["weak"]
            or not h["stem"]
            and lone(h)
            or h["stem"]
            and any(
                g is not h
                and not g["weak"]
                and g["stem"]
                and abs(g["x"] - h["x"]) < 13
                and 15 < abs(g["y"] - h["y"]) < 90
                for g in s.O
            )
        ]
        for o in s.O:  # the thick corner of an open head
            for f in o["over"]:
                if f in s.H:
                    s.H.remove(f)
        A = [
            h
            for h in s.H
            if h["stem"]
            and not s.inbeam(h)
            and not (s.symbol(h) and sum(abs(g["x"] - h["x"]) < 12 for g in s.H) < 3)
        ] + s.O
        # the corner of a beam is not a head
        A = [
            h
            for h in A
            if not any(
                g is not h
                and g["stem"]
                and abs(g["stem"]["tx"] - h["x"]) < 16
                and abs(g["stem"]["ty"] - h["y"]) < 17
                and abs(g["y"] - h["y"]) > 30
                and h.get("core", 200) < g.get("core", 200) + (0 if h["stem"]["d"] != g["stem"]["d"] else 40)
                for g in A
                if h["stem"]
            )
        ]
        A = [
            h
            for h in A
            if s.held(h)
            and not (
                h["stem"]
                and h["stem"]["n"] < 46
                and h.get("core", 0) < 60
                and h["kind"] == "f"
                and not any(s.beams(h["stem"], [h["y"]]))
            )
        ]
        if s.named:
            # Print: the stub of a beam, a flag or a rest does not look like an engraved head
            crowd = lambda h: any(  # noqa: E731
                g is not h and abs(g["x"] - h["x"]) < 34 and abs(g["y"] - h["y"]) < 24 for g in A
            )
            # the stubs of a tremolo stand on the stem, far from the head that carries it
            apart = lambda h: any(  # noqa: E731
                g is not h and abs(g["x"] - h["x"]) < 24 and abs(g["y"] - h["y"]) > 50 and s.like(g)[0] >= 0.8 for g in A
            )
            keep = []
            s.dropped = []
            for h in A:
                if any(abs(h["x"] - b) <= 6 for b, _ in s.up):
                    continue  # the space between two staff lines on a thick barline
                solid, half, whole = s.like(h)
                if h["kind"] == "f" and solid < (0.76 if apart(h) else 0.55 if crowd(h) else 0.68):
                    if solid >= 0.5 and h["core"] >= 60:
                        s.dropped.append(h["x"])
                    continue
                if h["kind"] == "f":
                    # the blob of a quarter rest, or a repeat dot between barlines
                    if solid < 0.8 and h["core"] < 60 and any(abs(h["x"] - b) < 18 for b, _ in s.up):
                        continue
                    if (solid < 0.88 or h["core"] < 50) and 143 < h["y"] < 217 and not crowd(h):
                        rest = match(s, "restQ", 40, h["x"] - 32, h["x"] + 4)[0]
                        if rest >= 0.72 and (rest > solid - 0.14 or h["core"] < 50):
                            continue
                        if solid < 0.8 and max(
                            match(s, n, 40 + d, h["x"] - 26, h["x"] + 2)[0]
                            for n in ("restE", "restS")
                            for d in range(-20, 41, 4)
                        ) > max(0.72, solid):
                            continue
                if h["kind"] == "o":
                    # a ledger line through a hole makes the drawing look solid, its paper does not
                    y = round(h["y"])
                    light = min(s.ring(round(h["x"]) + i, y + j)[1] for i in (-2, 0, 2) for j in (-2, 0, 2))
                    if solid > max(half, whole) + 0.02 and light > 0.77 or not h["stem"] and whole < 0.7:
                        continue
                    if h["y"] > L[4] + 14 and max(half, whole) < 0.78:
                        continue  # the bowl of a dynamic letter
                    if 143 < y < 217 and match(s, "restQ", 40, h["x"] - 30, h["x"] + 2)[0] >= 0.68:
                        continue
                    h["solid"] = max(half, whole)
                    if max(s.ring(round(h["x"]) + i, y + j)[0] for i in (-2, 0, 2) for j in (-2, 0, 2)) < 0.56:
                        continue
                h.setdefault("solid", solid)
                keep.append(h)
            A = keep
        A.sort(key=lambda h: h["x"])
        for h in A:
            t = h["stem"]
            m = None
            if not t and h["kind"] == "o":
                bb = next((c for c in s.cc if c[0] <= h["x"] < c[2] and c[1] - 1 <= h["y"] < c[3] + 1), None)
                x, y = round(h["x"]), round(h["y"])
                u = min(y, h["y0"] + 2)
                while u > 1 and not s.P[x, u]:
                    u -= 1
                u0 = s.vrun(x, u)[0]
                v = max(y, h["y1"] - 3)
                while v < s.h - 2 and not s.P[x, v]:
                    v += 1
                v1 = s.vrun(x, v)[1]
                tall = v1 - u0
                ring = (
                    bb
                    and 28 <= bb[2] - bb[0] <= 58
                    and 14 <= bb[3] - bb[1] <= 48
                    and bb[2] - bb[0] >= 0.95 * (bb[3] - bb[1])
                )
                if (
                    h["w"] < 25
                    or h["flat"]
                    or not bb
                    or not ring
                    and not 12
                    <= tall
                    <= (48 if any(l[0] - 6 <= x <= l[1] + 6 and abs(l[2] - y) < 26 for l in s.led) else 32)
                    or bb[2] - bb[0] > 110
                    or not ring
                    and bb[3] - bb[1] > 36
                    and not any(l[0] - 6 <= x <= l[1] + 6 and abs(l[2] - y) < 26 for l in s.led)
                ):
                    continue
            if t:
                for c in s.C:
                    q = c["stem"]
                    if q and q["d"] == t["d"] and abs(q["tx"] - t["tx"]) < 7 and abs(q["ty"] - t["ty"]) < 9:
                        m = c
            else:
                for c in s.C:
                    if not c["stem"] and abs(c["x"] - h["x"]) < 14:
                        m = c
            if m:
                m["heads"].append(h)
            else:
                s.C.append(dict(x=h["x"], stem=t, heads=[h]))
        out = []
        for c in s.C:
            hs = c["heads"]
            op = [h for h in hs if h["kind"] == "o"]
            fi = [h for h in hs if h["kind"] == "f"]
            if op and fi:
                # the pocket under a flag, or the thick corner of an open head
                if max(f["core"] for f in fi) >= 60 or len(fi) > 1:
                    hs = fi
                else:
                    hs = op
            if c["stem"]:
                end = (max if c["stem"]["d"] < 0 else min)(hs, key=lambda h: h["y"])
                if end["stem"]["back"] > end["h"] / 2 + 16:
                    continue
            c["heads"] = hs
            ys = [h["y"] for h in hs]
            ps = {}
            top = max(h.get("core", 99) for h in hs)
            hs = [
                h for h in hs if h["kind"] == "o" or h["core"] >= 12 or top < 50
            ] or hs  # crossing of stem and ledger line
            c["heads"] = hs
            for h in sorted(hs, key=lambda h: -h.get("core", h.get("area", 0))):
                q, err = s.pos(h["x"], h["y"], h["w"])
                # the two heads of a second stand on opposite sides of the stem
                if any(abs(q - r) == 1 and abs(g["x"] - h["x"]) < 14 for r, g in ps.items()):
                    continue
                ps.setdefault(q, h)
                h["doubt"] = err > 0.42
            c["doubt"] = any(h.get("doubt") for h in ps.values())
            if s.named:
                # printed ledger lines are as far apart as the staff lines
                c["doubt"] |= any(
                    abs(L[4] - 10 * q - h["y"]) > (6 if h["kind"] == "o" else 9) for q, h in ps.items()
                )
                c["doubt"] |= s.more(c, hs)
            c["pos"] = sorted(ps)
            c["x"] = statistics.mean(h["x"] for h in hs)
            c["open"] = sum(h["kind"] == "o" for h in hs) * 2 > len(hs)
            c["beam"] = s.beams(c["stem"], ys) if c["stem"] and not c["open"] else [0, 0]
            c["x0"] = min(h["x"] - h["w"] / 2 for h in hs)
            c["x1"] = max(h["x"] + h["w"] / 2 for h in hs)
            out.append(c)
        s.C = sorted(out, key=lambda c: c["x"])
        if s.named:
            for i, c in enumerate(s.C):
                a, b = c["beam"]
                before = s.C[i - 1]["beam"][1] if i else 0
                after = s.C[i + 1]["beam"][0] if i + 1 < len(s.C) else 0
                if a and not before:  # nothing starts a beam here: a slur touches the tip
                    c["beam"] = [0, b]
                elif a and b and before and after and before == after < max(a, b):
                    c["even"] = before  # a sloping beam read thicker between two equal ones
                elif (a > before > 0 and not b) or (b > after > 0 and not a):
                    c["even"] = before or after  # a stub, or the same beam read thicker at its end

    def more(s, c, hs):
        """Ink as heavy as a head beyond the last head of a chord, on the side away from the stem's tip."""
        if not c["stem"]:
            return False
        if all(h["kind"] == "o" for h in hs):
            # a third or more beside an open head, whose hole a line closed
            have = {q for h in hs for q in range(s.pos(h["x"], h["y"], h["w"])[0] - 1, s.pos(h["x"], h["y"], h["w"])[0] + 2)}
            x = statistics.mean(h["x"] for h in hs)
            for q in range(max(-1, min(have) - 3), min(9, max(have) + 3) + 1):
                if q not in have and max(s.like(dict(x=x, y=L[4] - 10 * q))[1:]) >= 0.7:
                    return True
        d = -c["stem"]["d"]
        h = max(hs, key=lambda h: h["y"] * d)
        x, y = round(h["x"]), round(h["y"])
        for k in range(15, 58, 3):
            v = y + d * k
            if not 10 <= v < s.h - 10:
                break
            rows = [sum(1 for a in range(x - 13, x + 14) if 0 <= a < s.w and s.P[a, v + b]) for b in (-5, 0, 5)]
            # letters and dynamics are as heavy, but do not have the outline of a head
            if min(rows) >= 11 and s.like(dict(x=x, y=v))[0] >= 0.7:
                return True
        return False

    def symbol(s, h):
        """Rests and sharps have ink well past the would-be head, away from the stem."""
        x, y = round(h["x"]), round(h["y"])
        bb = next(
            (
                c
                for c in s.cc
                if c[0] <= x < c[2] and c[1] <= y < c[3] and c[2] - c[0] <= 48 and c[3] - c[1] <= 90
            ),
            None,
        )
        if not bb:
            return False
        return (bb[3] - y if h["stem"]["d"] < 0 else y - bb[1]) > h["h"] / 2 + 7

    def held(s, h):
        """A head beyond the staff needs its ledger lines."""
        p = (L[4] - h["y"]) / 10
        if -1.8 <= p <= 9.8:
            return True
        if not h["stem"] and not any(
            l[1] - l[0] <= 74 and abs((l[0] + l[1]) / 2 - h["x"]) < 13 for l in s.led
        ):
            return False
        q = s.pos(h["x"], h["y"], h["w"])[0]
        need = (q - 8) // 2 if q > 8 else -q // 2
        n = len(
            {
                round(l[2] / 9)
                for l in s.led
                if l[0] - 8 <= h["x"] <= l[1] + 8
                and (
                    l[2] < L[0] - 8 and l[2] > h["y"] - 9 if p > 4 else l[2] > L[4] + 8 and l[2] < h["y"] + 9
                )
            }
        )
        return n >= max(1, need - 1)

    def inbeam(s, h):
        """A false head on a beam: the row through it is much longer than a head."""
        x, y = round(h["x"]), round(h["y"])
        t = h["stem"]
        if abs(t["ty"] - y) < 14:
            return True
        if not s.P[x, y]:
            return False
        a = z = x
        while a > 0 and s.P[a - 1, y]:
            a -= 1
        while z < s.w - 1 and s.P[z + 1, y]:
            z += 1
        return z - a > 46 and not any(l[0] - 4 <= x <= l[1] + 4 and abs(l[2] - y) < 9 for l in s.led)

    def pos(s, x, y, w=26):
        """Staff step above the bottom line (E4 in treble = 0). Count hand-drawn ledger lines."""
        p = (L[4] - y) / 10
        if -1.45 <= p <= 9.45:
            return round(p), abs(p - round(p))
        below = p < 0
        led = sorted(
            (
                l[2]
                for l in s.led
                if l[0] - 6 <= x <= l[1] + 6
                and l[1] - l[0] >= 0.95 * w
                and (l[2] > L[4] + 8 if below else l[2] < L[0] - 8)
            ),
            reverse=not below,
        )
        run = []
        for t in led:
            ref = run[-1] if run else (L[4] if below else L[0])
            if abs(t - ref) >= 12:
                run.append(t)
        near = [i for i, t in enumerate(run, 1) if (t - y if below else y - t) <= 6.5]
        if not run and -2.3 < p < 10.3:
            return (-1 if below else 9), 0.3  # no ledger line: still touching the staff
        if not near:
            return ((-1 if below else 9), 0.3) if -2.3 < p < 10.3 else (round(p), abs(p - round(p)))
        i = near[-1]
        d = (y - run[i - 1]) if below else (run[i - 1] - y)
        k = 2 * i + (1 if d > 6 else 0)
        return (-k if below else 8 + k), 0


def norm(m):
    return m.resize((24, 32), Image.Resampling.BOX).filter(ImageFilter.GaussianBlur(1.2))


@lru_cache(maxsize=1)
def drawings():
    data = zlib.decompress(base64.b85decode(scan_shapes.DATA))
    out = {}
    for i, (k, w, h) in enumerate(scan_shapes.INDEX):
        out.setdefault(k, []).append((w, h, Image.frombytes("L", (24, 32), data[i * 768 : (i + 1) * 768])))
    return out


def shapes(k):
    return drawings().get(k, [])


LEARN = {}


def dist(a, b):
    return sum(ImageChops.difference(a, b).tobytes()) / max(1, sum(ImageChops.lighter(a, b).tobytes()))


def classify(m, names):
    """Best shape among names with its distance; size is evidence as well."""
    n = norm(m)
    r = []
    for k in names:
        v = min(
            (
                dist(n, t)
                + 0.25 * abs(m.width - w) / max(m.width, w)
                + 0.35 * abs(m.height - h) / max(m.height, h)
                for w, h, t in shapes(k) + LEARN.get(k, [])
            ),
            default=9,
        )
        r.append((v, k))
    r.sort()
    return r


def mask(c):
    (x0, y0, x1, y1), _, rs = c
    m = Image.new("L", (x1 - x0, y1 - y0))
    d = ImageDraw.Draw(m)
    for y, a, e in rs:
        d.line((a - x0, y - y0, e - 1 - x0, y - y0), fill=255)
    return m


def joined(cs):
    """Rejoin small pieces of one sign that a removed staff line separated."""
    cs = list(cs)
    i = 0
    small = lambda b: b[2] - b[0] <= 54 and b[3] - b[1] <= 92
    while i < len(cs):
        a = cs[i]
        hit = False
        if small(a[0]) and L[0] - 40 < a[0][1] < L[4] + 30:
            for j in range(i + 1, len(cs)):
                b = cs[j]
                if b[0][0] > a[0][2] + 3:
                    break
                u = (
                    min(a[0][0], b[0][0]),
                    min(a[0][1], b[0][1]),
                    max(a[0][2], b[0][2]),
                    max(a[0][3], b[0][3]),
                )
                gx = max(a[0][0], b[0][0]) - min(a[0][2], b[0][2])
                gy = max(a[0][1], b[0][1]) - min(a[0][3], b[0][3])
                if (
                    small(b[0])
                    and small(u)
                    and u[2] - u[0] <= 34
                    and gx <= 3
                    and gy <= 4
                    and min(a[1], b[1]) > 14
                    and (gx > -4 or gy > -4)
                    and not (max(b[0][3] - b[0][1], a[0][3] - a[0][1]) < 20)
                ):
                    cs[i] = (u, a[1] + b[1], sorted(a[2] + b[2]))
                    del cs[j]
                    hit = True
                    break
        if not hit:
            i += 1
    return cs


def scan(S):
    """Everything besides notes: rests, accidentals, dots, repeat signs, long rests."""
    S.items = []
    S.loose = []
    S.start0 = S.named[1] + 50 if S.named else 0
    heads = [(h["x"], h["y"]) for c in S.C for h in c["heads"]]
    slashes = []
    dots = []
    free = S.u.copy()
    d = ImageDraw.Draw(free)
    for a, e, y in S.led:  # a long ledger line can touch the sign beside it
        hx = [(c["x0"], c["x1"]) for c in S.C if c["x1"] > a and c["x0"] < e]
        if hx:
            lo, hi = min(h[0] for h in hx) - 5, max(h[1] for h in hx) + 5
            for x in list(range(a, round(lo))) + list(range(round(hi), e)):
                t, z = S.vrun(x, round(y)) if S.P[min(x, S.w - 1), round(y)] else (0, 99)
                if z - t <= 11:
                    d.line((x, t, x, z), fill=0)
    for c in joined(comps(free, 8)):
        if c[1] < 14:
            continue
        (x0, y0, x1, y1), area, rs = c
        w, h = x1 - x0, y1 - y0
        xc, yc = (x0 + x1) / 2, (y0 + y1) / 2
        rows = {}
        for y, a, e in rs:
            rows.setdefault(y, []).append((a, e))

        def near(hx, hy):
            return any(
                a - 4 <= hx <= e + 4 for y in range(round(hy) - 9, round(hy) + 10) for a, e in rows.get(y, ())
            )

        if any(x0 - 3 <= hx <= x1 + 3 and y0 - 3 <= hy <= y1 + 3 and near(hx, hy) for hx, hy in heads):
            continue
        it = dict(x=xc, y=yc, box=c[0], area=area)
        if w <= 18 and h <= 18 and area >= 0.45 * w * h:
            dots.append((xc, yc, w, h))
            continue
        fill = area / (w * h)
        if 18 <= w <= 60 and 6 <= h <= 17 and fill > 0.68 and L[0] + 4 < yc < L[3]:
            sides = (*range(x0 - 4, x0 + 2), *range(x1 - 2, x1 + 4))
            tall = lambda x: 0 < x < S.w and S.P[x, round(yc)] and (lambda t, z: z - t)(*S.vrun(x, round(yc))) > 30  # noqa: E731
            if S.named and any(tall(x) for x in sides):
                continue  # the stub of a short beam
            S.items.append(dict(it, kind="block", k="w" if yc < L[1] + 10.5 else "h"))
            continue
        if w >= 30 and 14 <= h <= 110 and L[0] < yc < L[4] and L[0] - 14 < y0 and fill < 0.5:
            slashes.append(it)
        if 8 <= w <= 19 and 34 <= h <= 46 and fill > 0.8 and abs(yc - MID) < 14:
            S.items.append(dict(it, kind="longa"))
            continue
        if w >= 90 and h <= 46 and y0 > L[0] - 4 and y1 < L[4] + 24 and max(e - a for y, a, e in rs) >= 80:
            S.items.append(dict(it, kind="multi"))
            continue
        if w <= 20 and h >= 60 and any(abs(b - xc) < 9 for b in S.barx):
            continue
        if 10 <= w <= 54 and 24 <= h <= 94:
            r = classify(mask(c), ("sharp", "natural", "flat", "q", "e", "s"))
            S.items.append(dict(it, kind="sym", r=r, c=c))
    S.dots = dots
    # signs that touch a note or a beam: take the notes away and look again
    rest = ImageChops.subtract(S.u, shift_max(shift_max(shift_min(S.u, 1, 0, 29), 1, 0, 31), 0, 1, 3))
    d = ImageDraw.Draw(rest)
    for c in S.C:
        for h in c["heads"]:
            d.rectangle(
                (
                    h["x"] - h["w"] / 2 - 1,
                    h["y"] - h["h"] / 2 - 2,
                    h["x"] + h["w"] / 2 + 2,
                    h["y"] + h["h"] / 2 + 2,
                ),
                fill=0,
            )
        t = c["stem"]
        if t:
            a = min(c["heads"], key=lambda h: h["y"] * t["d"])
            d.line((t["x"], a["y"], t["tx"], t["ty"]), fill=0, width=9)
    for x in S.barx:
        d.line((x, L[0] - 6, x, L[4] + 6), fill=0, width=9)
    for c in joined(comps(rest, 14)):
        b = c[0]
        w, h = b[2] - b[0], b[3] - b[1]
        if not (12 <= w <= 54 and 34 <= h <= 92) or b[3] < 60 or b[1] > 280:
            continue
        if any(
            t["box"][0] < (b[0] + b[2]) / 2 < t["box"][2] and t["box"][1] < (b[1] + b[3]) / 2 < t["box"][3]
            for t in S.items
        ):
            continue
        r = classify(mask(c), ("sharp", "natural", "flat", "q", "e", "s"))
        if r[0][0] < 0.62:
            S.items.append(
                dict(
                    x=(b[0] + b[2]) / 2, y=(b[1] + b[3]) / 2, box=b, area=c[1], kind="sym", r=r, c=c, cut=True
                )
            )
    if S.named:
        # a stem as tall as the staff is not a barline: a head stands at it
        S.barx = [
            x
            for x in S.barx
            if not any(
                c["stem"] and min(abs(c["stem"]["x"] - x), abs(c["stem"]["tx"] - x)) < 5
                and any(h.get("solid", 0) >= 0.76 for h in c["heads"])
                for c in S.C
            )
        ]
        signs(S)
        # a stem whose head was not found: its bar cannot be complete
        S.loose = S.dropped + [
            (x0 + x1) / 2
            for (x0, y0, x1, y1), _, _ in comps(shift_min(S.u, 0, 1, 40), 2)
            if x1 - x0 <= 9
            and min(y1 + 19, L[4] + 10) - max(y0 - 20, L[0] - 10) >= 25  # frames and words stand outside
            and not (y0 - 20 <= L[0] + 8 and y1 + 19 >= L[4] - 8)  # as tall as a barline
            and not any(abs((x0 + x1) / 2 - b) < 12 for b, _ in S.up)
            and not any(c["x0"] - 6 <= (x0 + x1) / 2 <= c["x1"] + 16 for c in S.C)  # its own stem or flag
            and not any(x - 3 <= (x0 + x1) / 2 <= x + 24 for f in S.acc.values() for _, x, _ in f.values())
            and not any(
                abs(t["x"] - (x0 + x1) / 2) < 18 and max(t.get("rest", {"": 0}).values()) >= 0.7 for t in S.items
            )
        ]
    for x in S.cross:
        S.items.append(dict(x=x, y=MID, box=(x - 40, L[1], x + 40, L[3]), kind="rep", n=2))
    for t in slashes:
        a = [d for d in dots if t["box"][0] - 8 <= d[0] <= t["x"] and L[0] < d[1] < t["y"] + 2]
        b = [d for d in dots if t["x"] <= d[0] <= t["box"][2] + 8 and t["y"] - 2 < d[1] < L[4]]
        x0, y0, x1, y1 = t["box"]
        col = lambda q: [y for y in range(y0, y1) if 0 <= q < S.w and S.P[q, y]]
        l, r = col(x0 + 4), col(x1 - 5)
        slope = bool(l and r) and statistics.mean(l) - statistics.mean(r) > 8
        if a and b or not S.named and (a or b) and slope and x1 - x0 > 40:
            S.items.append(dict(t, kind="rep", n=1))
    for t in S.items:  # one sign drawn across a barline covers two bars
        if t["kind"] == "rep":
            mid = [x for x in S.barx if t["box"][0] + 14 < x < t["box"][2] - 14]
            if mid:
                t["n"] = 2
                S.barx = [x for x in S.barx if x not in mid]


def signs(S):
    """Rests and accidentals of engraved print, compared with their drawings in place."""
    for t in S.items:
        if t["kind"] != "sym" or not (L[0] - 25 < t["y"] < L[4] + 25):
            continue
        b = t["box"]
        off = round((MID + 2 - t["y"]) / 2) * 2
        t["rest"] = {
            k: max(0.0, *(match(S, n, 40 + d, b[0] - 8, b[0] + 8)[0] for d in {0, off if 6 < abs(off) < 45 else 0}))
            for k, n in (("q", "restQ"), ("e", "restE"), ("s", "restS"))
        }
    # a rest under a beam hangs lower or higher and often touches the stub beside it
    for a, b in zip(S.C, S.C[1:]):
        if not (a["beam"][1] and b["beam"][0]) or b["x0"] - a["x1"] < 26:
            continue
        x0, x1 = a["x1"] + 1, b["x0"] - 16
        if any(a["x1"] < t[0] < a["x1"] + 28 and L[0] - 30 < t[1] < L[4] + 30 for t in S.dots):
            continue  # the dot of the note before
        if S.u.crop((round(x0), L[0] - 20, round(x1) + 16, L[4])).getbbox() is None or any(
            x0 < t["x"] < b["x0"] and max(t.get("rest", {"": 0}).values()) >= 0.7 for t in S.items
        ):
            continue
        v, x, k, d = max(
            (*match(S, n, 40 + d, x0, x1), k, d) for k, n in (("e", "restE"), ("s", "restS")) for d in range(-20, 41, 4)
        )
        if v >= 0.74 and x1 > x0:
            box = (round(x), L[0], round(x) + 24, L[4] - 20)
            rest = dict.fromkeys("qes", 0.0)
            rest[k] = v
            r = [(1 - rest[n] if n in rest else 1.0, n) for n in ("sharp", "natural", "flat", "q", "e", "s")]
            S.items.append(dict(x=x + 12, y=MID - d, box=box, area=0, kind="sym", r=sorted(r), rest=rest, cut=True))
    S.acc = {}
    for c in S.C:
        many = len(c["heads"]) > 1
        x0, x1 = round(c["x0"]) - (58 if many else 34), round(c["x0"]) - 14
        for h in c["heads"]:
            y = round(h["y"])
            # the neighbour's head and stem are not a sign before this one
            x0 = max([x0] + [round(g["x"] + g["w"] / 2) + 2 for d in S.C if d is not c for g in d["heads"] if g["x"] < h["x"] and abs(g["y"] - h["y"]) < 34])  # noqa: E501
            if x1 < x0 or x1 < S.start0 or S.u.crop((max(0, x0), y - 20, x1 + 10, y + 20)).getbbox() is None:
                continue
            q = S.pos(h["x"], h["y"], h["w"])[0]
            step = 2 * round((L[4] - h["y"]) / 2)
            r = sorted(
                ((*max(match(S, n, step + d, x0, x1) for d in (-2, 0, 2)), n) for n in ("sharp", "flat", "natural")),
                reverse=True,
            )
            if r[0][0] >= (0.78 if r[0][2] == "flat" else 0.72) and r[0][0] - r[1][0] >= 0.05:
                S.acc.setdefault(id(c), {})[q] = (r[0][2], r[0][1], y)
                x = r[0][1]
                if r[0][2] == "flat" and max(match(S, "flat", step + d, x - 22, x - 8)[0] for d in (-2, 0, 2)) >= 0.7:
                    S.dropped.append(c["x"])  # a double flat


SHARPS = [8, 5, 9, 6, 3, 7, 4]
FLATS = [4, 7, 3, 6, 2, 5, 1]
ORDER_S = "FCGDAEB"
ORDER_F = "BEADGCF"
CLEF = dict(G=30, F=18, C=24)  # diatonic index (C0=0) of the bottom line: E4=4*7+2, G2=2*7+4, F3
LET = "CDEFGAB"


@lru_cache(maxsize=1)
def engraved():
    data = zlib.decompress(base64.b85decode(engraved_shapes.DATA))
    out, at = {}, 0
    for name, w, h, dx, dy in engraved_shapes.INDEX:
        out[name] = (Image.frombytes("L", (w, h), data[at : at + w * h]), dx, dy)
        at += w * h
    return out


def reduced(im, q):
    return im.filter(ImageFilter.GaussianBlur(2)).resize((im.width // q, im.height // q), Image.Resampling.BOX)


@lru_cache(maxsize=None)
def template(name, step, scale, q):
    """A sign standing on its staff, step tenths of a space above the bottom line.

    Staff lines agree wherever one looks. Their rows are left out of the comparison,
    except for a clef, which is large enough to be told apart with them.
    """
    im, dx, dy = engraved()[name]
    im = im.resize((round(im.width * scale), round(im.height * scale)))
    dx, dy = round(dx * scale), round(dy * scale)
    pad = 6 if q > 2 else 2
    y = L[4] - round(step * U / 20) + dy
    w = im.width + 2 * pad
    whole = Image.new("L", (w, TALL * U), 255)
    d = ImageDraw.Draw(whole)
    for t in L:
        d.rectangle((0, t - 1, w, t + 2), fill=0)
    whole.paste(0, (pad, y), im)
    clef = q > 2
    y0 = max(0, min(L[0] - 10, y - 4) if clef else y - 4)
    y1 = min(TALL * U, max(L[4] + 10, y + im.height + 4) if clef else y + im.height + 4)
    y0 -= y0 % q
    small = reduced(whole.crop((0, y0, w, y1 + -y1 % q)), q)
    w, h = small.size
    raw = small.tobytes()
    rows = [
        (j, list(raw[j * w : (j + 1) * w]))
        for j in range(h)
        if clef or all(abs(y0 + j * q + q / 2 - t) > 4 for t in L)
    ]
    n = w * len(rows)
    total = sum(sum(r) for _, r in rows)
    return rows, w, h, n, total, sum(v * v for _, r in rows for v in r) - total * total / n, y0 // q, pad - dx


SEEN = {}  # comparisons of one page, shared by its two passes


def match(S, name, step, x0, x1, scales=(0.92, 1.0), q=2):
    """(likeness -1 to 1, x of the sign's origin) at the best place between x0 and x1."""
    small = SEEN.setdefault(id(S.gray), {})
    known = (name, step, round(x0), round(x1), scales, q)
    if known not in small:
        small[known] = compare(S, small, name, step, x0, x1, scales, q)
    return small[known]


def compare(S, small, name, step, x0, x1, scales, q):
    if q not in small:
        im = reduced(S.gray, q)
        small[q] = (list(im.tobytes()), im.width, im.height)
    G, gw, gh = small[q]
    best = (-1.0, x0)

    def likeness(t, x, dy):
        rows, w, h, n, total, spread, top, _ = t
        if not (0 <= x <= gw - w and 0 <= top + dy <= gh - h):
            return -1.0
        s = g = gg = 0
        for j, r in rows:
            a = (top + dy + j) * gw + x
            line = G[a : a + w]
            g += sum(line)
            gg += sum(map(int.__mul__, line, line))
            s += sum(map(int.__mul__, line, r))
        return (s - g * total / n) / math.sqrt(max(gg - g * g / n, 1.0) * spread)

    for scale in scales:
        t = template(name, step, scale, q)
        left = t[7]
        lo, hi = max(0, round(x0 - left) // q), round(x1 - left) // q
        # every other column first, then the neighbourhood of the two best
        rough = sorted(((likeness(t, x, 0), x) for x in range(lo, hi + 1, 2)), reverse=True)[:2]
        for v, x in rough:
            if v < 0.35 or v < best[0] - 0.25:
                continue
            for i in (-1, 0, 1):
                if lo <= x + i <= hi:
                    for dy in (-1, 0, 1):
                        w = likeness(t, x + i, dy)
                        if w > best[0]:
                            best = (w, (x + i) * q + left)
    return best


CLEF_SIGNS = (("G", "gClef", 20), ("F", "fClef", 60), ("C", "cClef", 40))
SHIFT = dict(G=0, F=-2, C=-1)


def printed_clef(S):
    """An engraved clef at the head of the staff, or None for a hand this cannot name."""
    r = sorted(((*match(S, sign, step, 0, 90, q=4), c) for c, sign, step in CLEF_SIGNS), reverse=True)
    if r[0][0] >= 0.6 and r[0][0] - r[1][0] >= 0.1:
        return r[0][2], r[0][1]
    return None


def signature(S, clef, x, reach=44):
    """Signs of a printed key signature from x on: (number, sharps positive, x where they end)."""
    best = (0, 0, x, 0.0)
    for kind, pattern, sign in ((1, SHARPS, "sharp"), (-1, FLATS, "flat")):
        at, n, end, sure = x, 0, x, 0.0
        for p in pattern:
            x0, x1 = (at - 6, at + reach) if not n else (at + 9, at + 36)
            v, a = max(match(S, sign, 10 * (p + SHIFT[clef]) + d, x0, x1) for d in ((-2, 0, 2) if kind < 0 else (0,)))
            if v < (0.72 if not n else 0.6):
                break
            at, n, end, sure = a, n + 1, a + 20, sure + v
        if n and sure / n > best[3]:
            best = (n, kind, end, sure / n)
    return best[0] * best[1], best[2]


def metre_sign(S, x0, x1):
    """Printed time signature with its place: (upper, lower, doubt, box)."""
    first = min((c["x0"] for c in S.C if c["x"] > x0 + 6), default=x1)
    x1 = min(x1, first - 30)
    if x1 < x0:
        return None
    ink = S.u.crop((round(x0), L[0], round(x1) + 40, L[4])).getbbox()
    if ink is None or ink[3] - ink[1] < 60:
        return None
    found = []
    for step in (60, 20):
        r = sorted(((*match(S, "t%d" % k, step, x0, x1), k) for k in range(2, 10)), reverse=True)
        found.append(r)
        if r[0][0] < 0.5:
            break
    if len(found) < 2:
        found.append([(-1.0, x0, 0)])
    (v, x, a), (w, y, b) = found[0][0], found[1][0]
    if min(v, w) >= 0.76 and abs(x - y) < 12 and b in (2, 4, 8):
        return a, b, 1 - min(v, w), (round(min(x, y)) - 2, L[0], round(max(x, y)) + 38, L[4])
    v, x, sign = max((*match(S, k, 40, x0, x1), k) for k in ("common", "cut"))
    if v >= 0.8:
        a = 4 if sign == "common" else 2
        return a, a, 1 - v, (round(x) - 2, L[1], round(x) + 38, L[3])
    return None


def change(S, clef, key, x):
    """A key signature after a barline: (new key, x where music goes on), or None."""
    # print sets a double barline before it; elsewhere the signs belong to the first notes
    if not any(8 <= x - b <= 27 or abs(x - b) < 9 and wide >= 12 for b, wide in S.up):
        return None
    n, end = signature(S, clef, x + 4)
    pattern = SHARPS if key > 0 else FLATS
    undone, at = 0, end if n else x + 4
    for p in pattern[: abs(key)]:
        v, a = match(S, "natural", 10 * (p + SHIFT[clef]), at - 4, at + 40)
        if v >= 0.7:
            undone, at = undone + 1, a + 14
    if not undone and n == 0:
        return None
    if undone and not n:
        n2, end2 = signature(S, clef, at)
        n, at = n2, end2 if n2 else at
    if n == key and not undone:
        return None
    if n == 0 and undone < abs(key) or n * key > 0 and undone and undone + abs(n) != abs(key):
        return None  # part of a change: the next staff tells whether there was one
    return n, at


def stacked(S, x, printed):
    """A time signature that starts within a few spaces of x."""
    if printed:
        found = metre_sign(S, x, x + 80)
        if found:
            return found
        found = digits_at(S, x, x + 91)
        return found if found and found[2] < 0.5 else None
    return digits_at(S, x, x + 91)


def header(S):
    """Clef and key signature of one staff, with the x where music starts."""
    cs = [c for c in joined(comps(S.u, 20)) if c[0][0] < 330 and c[1] >= 40]
    tall = [c for c in cs if c[0][0] < 130 and c[0][3] - c[0][1] >= 48 and c[0][2] - c[0][0] >= 26]
    clef = None
    cx = 95
    if tall:
        tall[0][0]
        t = max(tall, key=lambda c: c[0][3] - c[0][1])[0]
        if t[3] - t[1] >= 100:
            clef = "G"
        else:
            two = [
                d
                for d in comps(S.u, 12)
                if d[0][2] - d[0][0] <= 14 and d[0][3] - d[0][1] <= 14 and t[2] - 6 <= d[0][0] <= t[2] + 22
            ]
            clef = (
                "F"
                if any(L[0] < (d[0][1] + d[0][3]) / 2 < L[1] for d in two)
                and any(L[1] < (d[0][1] + d[0][3]) / 2 < L[2] for d in two)
                else None
            )
        cx = min(t[2], 125)
        if clef == "F":
            cx = max([d[0][2] for d in two])
    # follow the signature pattern
    best = (0, None, cx)
    for kind, pat, names in ((1, SHARPS, ("sharp",)), (-1, FLATS, ("flat",))):
        x = cx - 12
        n = 0
        end = cx
        for p in pat:
            y = L[4] - p * 10 - (0 if kind > 0 else 9)
            y -= 0
            if clef == "F":
                y += 20
            hit = [
                c
                for c in cs
                if x < (c[0][0] + c[0][2]) / 2 < x + 62
                and 13 <= c[0][2] - c[0][0] <= 54
                and 30 <= c[0][3] - c[0][1] <= 84
                and -28 * (p >= 8 and kind > 0) - 14 < (c[0][1] + c[0][3]) / 2 - y < 14
            ]
            hit = [
                c
                for c in hit
                if classify(mask(c), ("sharp", "natural", "flat", "q"))[0][0] < 0.95
                and (classify(mask(c), ("sharp", "flat"))[0][1] == names[0])
            ]
            if not hit:
                break
            c = min(hit, key=lambda c: c[0][0])
            x = (c[0][0] + c[0][2]) / 2 + 4
            end = c[0][2]
            n += 1
        if n > best[0]:
            best = (n, kind, end)
    return clef, best[0] * (best[1] or 0), best[2]


def face(S):
    """Shape at the head of a staff, where its clef stands."""
    part = S.u.crop((8, L[0] - 30, 96, L[4] + 45))
    box = part.getbbox()
    return norm(part.crop(box)) if box else None


def digits_at(S, x0, x1):
    """Two stacked digits: a time signature."""
    cs = [
        c
        for c in comps(S.u, 60)
        if x0 - 4 <= c[0][0] and c[0][2] <= x1 + 4 and c[0][1] > L[0] - 45 and c[0][3] < L[4] + 30
    ]
    names = ["t%d" % k for k in range(2, 10)]
    for c in cs:
        b = c[0]
        w, h = b[2] - b[0], b[3] - b[1]
        if 72 <= h <= 100 and 20 <= w <= 48 and abs((b[1] + b[3]) / 2 - MID) < 10:
            m = mask(c)
            half = MID - b[1]
            rest = classify(m, ("q",))[0][0]
            r = [classify(m.crop(q), names)[0] for q in ((0, 0, w, half), (0, half, w, h))]
            if max(r[0][0], r[1][0]) < min(0.62, rest):
                return (int(r[0][1][1]), int(r[1][1][1]), max(r[0][0], r[1][0]), b)
    up = [
        c
        for c in cs
        if c[0][3] - c[0][1] >= 26
        and 14 <= c[0][2] - c[0][0] <= 64
        and (c[0][1] + c[0][3]) / 2 < MID + 2
        and c[0][3] < MID + 14
    ]
    dn = [
        c
        for c in cs
        if c[0][3] - c[0][1] >= 26
        and 14 <= c[0][2] - c[0][0] <= 64
        and (c[0][1] + c[0][3]) / 2 > MID
        and c[0][1] > MID - 14
    ]
    for a in up:
        for b in dn:
            if abs((a[0][0] + a[0][2]) - (b[0][0] + b[0][2])) < 36 and b[0][1] - a[0][3] < 22:
                r = [classify(mask(q).crop(mask(q).getbbox()), names)[0] for q in (a, b)]
                return (
                    int(r[0][1][1]),
                    int(r[1][1][1]),
                    max(r[0][0], r[1][0]),
                    (min(a[0][0], b[0][0]), a[0][1], max(a[0][2], b[0][2]), b[0][3]),
                )
    return None


def number(S, x0, x1, low=None, floor=L[4]):
    """Digits printed over a long rest, even when they touch its bar."""
    mid = round((x0 + x1) / 2)
    box = (max(0, mid - 48), 24, min(S.w, mid + 48), floor)
    im = S.u.crop(box)
    d = ImageDraw.Draw(im)
    raw = im.tobytes()
    w = im.width
    for y in range(im.height):
        row = raw[y * w : (y + 1) * w]
        if max((len(r) for r in row.split(bytes(1))), default=0) >= 60 and (low is None or y + 24 >= low - 3):
            d.line((0, y, w, y), fill=0)
    cs = [c for c in joined(comps(im, 30)) if c[0][3] - c[0][1] >= 22 and 7 <= c[0][2] - c[0][0] <= 88]
    if not cs:
        return None
    cs.sort(key=lambda c: -c[1])
    top = cs[0][0]
    keep = [
        c for c in cs if abs(c[0][3] - top[3]) < 12 and abs((c[0][3] - c[0][1]) - (top[3] - top[1])) < 14
    ][:2]
    keep.sort(key=lambda c: c[0][0])
    v = ""
    err = 0
    if len(keep) > 1 and keep[1][0][0] - keep[0][0][2] > 14:
        keep = [min(keep, key=lambda c: abs((c[0][0] + c[0][2]) / 2 - mid + box[0]))]
        err = 1.0  # a word stands beside the number
    for c in keep:
        m = mask(c)
        n = norm(m)
        r = sorted(
            (min(dist(n, t) + 0.3 * abs(m.width / m.height - w / h) for w, h, t in text_digits(k)), k)
            for k in range(10)
        )
        v += str(r[0][1])
        err = max(err, r[0][0])
        if S.named and r[1][0] - r[0][0] < 0.05:
            err = 1.0  # two digits fit about as well
    return int(v), err


@lru_cache(None)
def text_digits(k):
    out = [(w, h, t) for w, h, t in shapes("t%d" % k)]
    for f in (
        "times.ttf",
        "timesbd.ttf",
        "arial.ttf",
        "georgia.ttf",
        "segoepr.ttf",
        "comic.ttf",
        "Inkfree.ttf",
        "BRADHITC.TTF",
        "segoesc.ttf",
    ):
        try:
            font = ImageFont.truetype(f, 60)
        except OSError:
            continue
        im = Image.new("L", (120, 120))
        ImageDraw.Draw(im).text((30, 20), str(k), font=font, fill=255)
        m = im.crop(im.getbbox())
        out.append((m.width, m.height, norm(m)))
    return out


BASE = {"w": F(4), "h": F(2), "q": F(1), "e": F(1, 2), "s": F(1, 4)}


def measure(S, x0, x1, start):
    """Events between two barlines in reading order: dict(x,dur,pos|rest,acc,err)."""
    ev = []
    pend = []
    taken = []
    for c in S.C:
        if not x0 + 2 < c["x"] < x1 + 6 or c["x"] < start:
            continue
        if c["open"]:
            d = F(2) if c["stem"] else F(4)
        else:
            n = max(c["beam"])
            d = F(1) / 2 ** min(n, 4)
        dots = [
            t
            for t in S.dots
            if min(t[2], t[3]) >= 6
            and c["x1"] + 1 <= t[0] <= c["x1"] + 27
            and any(-13 <= t[1] - h["y"] <= 7 for h in c["heads"])
            # a dot over or under the next note is its staccato
            and not (S.named and any(o is not c and abs(o["x"] - t[0]) < 9 for o in S.C))
        ]
        e = dict(x=c["x"], d=d, dot=bool(dots), pos=c["pos"], c=c, acc={}, err=0)
        if S.named and dots:
            # a second dot beside the first: the length has no name here, so the bar has to be checked
            first = min(dots, key=lambda t: t[0])
            if any(
                min(t[2], t[3]) >= 6 and 11 <= t[0] - first[0] <= 24 and abs(t[1] - first[1]) < 5 for t in S.dots
            ):
                S.loose.append(c["x"])
        if S.named:
            for q, (n, x, y) in S.acc.get(id(c), {}).items():
                if q in c["pos"]:
                    e["acc"][q] = {"sharp": 1, "natural": 0, "flat": -1}[n]
                    taken.append((x, y))
        ev.append(e)
    for t in S.items:
        if not x0 - 2 < t["x"] < x1 + 2 or t["x"] < start:
            continue
        if t["kind"] == "block":
            if S.named and any(e["pos"] and abs(e["x"] - t["x"]) < 18 for e in ev):
                continue
            ev.append(dict(x=t["x"], d=BASE[t["k"]], dot=False, pos=None, err=0, k=t["k"]))
        elif t["kind"] == "sym" and S.named and "rest" in t:
            b = t["box"]
            if any(b[0] - 8 <= x + 8 <= b[2] + 8 and b[1] - 12 <= y <= b[3] + 12 for x, y in taken):
                continue
            v, k = max((v, k) for k, v in t["rest"].items())
            if v < 0.7:
                # a sign that fits no drawing in place may still have the outline of one
                sharp, name = min((d, k) for d, k in t["r"] if k in ("sharp", "natural", "flat"))
                y = t["y"] + (11 if name == "flat" else 0)
                near = sorted(
                    ((abs(h["y"] - y), e, h) for e in ev if e["pos"] is not None for h in e["c"]["heads"]
                     if -7 <= e["c"]["x0"] - b[2] <= 36 + (24 if len(e["pos"]) > 1 else 0)),
                    key=lambda q: q[0],
                )
                if near and near[0][0] <= 14 and sharp < 0.6:
                    pend.append((near, (sharp, name), t))
                    continue
            stands = any(c["x0"] - 5 <= t["x"] <= c["x1"] + 5 or c["stem"] and abs(c["stem"]["tx"] - t["x"]) < 20 for c in S.C)  # noqa: E501
            if v < 0.7 and not stands and 12 <= b[2] - b[0] and b[3] - b[1] >= 34 and L[0] - 12 < t["y"] < L[4] + 12:
                S.loose.append(t["x"])  # a sign that nothing here explains
            if v < 0.7 or any(e.get("t") and abs(e["x"] - t["x"]) < 20 for e in ev):
                continue
            dot = any(
                min(q[2], q[3]) >= 6 and b[2] + 2 <= q[0] <= b[2] + 22 and L[1] < q[1] < MID for q in S.dots
            )
            r = [(1.3 * (1 - v), k) for k, v in t["rest"].items()]
            ev.append(dict(x=t["x"], r=r, t=t, d=BASE[k], dot=dot, pos=None, err=1 - v, k=k))
        elif t["kind"] == "sym":
            r = dict((k, v) for v, k in t["r"])
            b = t["box"]
            hgt = b[3] - b[1]
            if hgt > 57:
                r["e"] += 0.25
            if hgt < 50:
                r["q"] += 0.25
            if r["s"] > 0.4:
                r["s"] += 0.15
            if r["q"] > 0.35 and hgt > 86:
                r["q"] += 0.2
            acc = min((r[k], k) for k in ("sharp", "natural", "flat"))
            rest = min((r[k], k) for k in ("q", "e", "s"))
            # position decides between look-alikes: a sign sits beside a head, a rest inside the staff
            y = lambda k: t["y"] + (11 if k == "flat" else 0)
            near = [
                (abs(h["y"] - y(acc[1])), e, h)
                for e in ev
                if e["pos"] is not None
                for h in e["c"]["heads"]
                if -7 <= e["c"]["x0"] - b[2] <= 36 + (24 if len(e["pos"]) > 1 else 0)
            ]
            near.sort(key=lambda v: v[0])
            inside = L[0] - 12 < b[1] and b[3] < L[4] + 16 and 143 < t["y"] < 205
            if near and near[0][0] <= 14 and acc[0] < rest[0] + 0.17 and acc[0] < 0.8:
                pend.append((near, acc, t))
            elif inside and rest[0] < 0.86 or rest[0] < 0.42 and 90 < t["y"] < 260:
                # height tells the three rests apart when the drawing style is unknown
                k = rest[1]
                ev.append(
                    dict(
                        x=t["x"],
                        r=[(v, k) for k, v in r.items()],
                        t=t,
                        d=BASE[k],
                        dot=any(
                            min(q[2], q[3]) >= 6 and b[2] + 2 <= q[0] <= b[2] + 22 and L[1] < q[1] < MID
                            for q in S.dots
                        ),
                        pos=None,
                        err=rest[0],
                        k=k,
                    )
                )
    # each head takes the sign that fits it best
    left = [
        (v + 0.2 * k, i, e, h)
        for i, (near, acc, t) in enumerate(pend)
        for k, (v, e, h) in enumerate(near)
        if v <= 14
    ]
    left.sort(key=lambda t: t[0])
    done = set()
    took = set()
    for v, i, e, h in left:
        p = S.pos(h["x"], h["y"], h["w"])[0]
        if i in done or (id(e), p) in took or S.named and p in e["acc"]:
            continue
        done.add(i)
        took.add((id(e), p))
        acc, t = pend[i][1:]
        e["acc"][p] = {"sharp": 1, "natural": 0, "flat": -1}[acc[1]]
        e["err"] = max(e["err"], acc[0])
        e.setdefault("signs", []).append((acc[1], t))
    ev.sort(key=lambda e: e["x"])
    if len(ev) == 2 and all(e["pos"] and e["c"]["open"] and not e["c"]["stem"] for e in ev):
        ev[0]["pair"] = ev[1]["pair"] = True  # a tremolo between two notes shows both at full length
    if S.named and not ev and x1 - x0 > 60:
        ev = lone_whole(S, max(x0 + 12, start), x1 - 34)
    return ev


def lone_whole(S, x0, x1):
    """A whole note that the removal of its staff line broke apart."""
    v, x, step = max((*match(S, "wholeHead", 10 * p, x0, x1), p) for p in range(-2, 11))
    if v < 0.8:
        return []
    h = dict(x=x + 17, y=L[4] - step * 10, w=35, h=20, kind="o", area=300, weak=False, stem=None)
    c = dict(x=x + 17, stem=None, heads=[h], pos=[step], open=True, beam=[0, 0], x0=x, x1=x + 35, doubt=False)
    S.C = sorted([*S.C, c], key=lambda c: c["x"])
    return [dict(x=x + 17, d=F(4), dot=False, pos=[step], c=c, acc={}, err=0)]


def repeats(S, x0, x1):
    """Two dots around the middle line beside a barline."""
    found = []
    pair = [
        (a[0], a)
        for a in S.dots
        for b in S.dots
        if abs(a[1] - MID + 10) < 5
        and abs(b[1] - MID - 10) < 5
        and abs(a[0] - b[0]) < 5
        and min(a[2], a[3], b[2], b[3]) >= 5
    ]
    for x, _ in pair:
        if any(
            c["x1"] - 2 <= x <= c["x1"] + 27
            and all(any(abs(h["y"] - y) < 13 for h in c["heads"]) for y in (MID - 10, MID + 10))
            for c in S.C
        ):
            continue
        if x0 + 6 <= x <= x0 + 48 and x0 > S.start:
            found.append("forward")
        elif x1 - 48 <= x <= x1 - 6:
            found.append("backward")
    return sorted(set(found))


def dur(e):
    return e["d"] * (F(3, 2) if e["dot"] else 1)


def options(S, e):
    """Possible values of one sign with the cost of believing each."""
    o = {}

    def put(d, c):
        if d not in o or c < o[d]:
            o[d] = c

    if e["pos"] is None:
        if e.get("r"):
            r = dict((k, v) for v, k in e["r"])
            m = min(r[k] for k in "qes")
            for k in "qes":
                put(BASE[k] * (F(3, 2) if e["dot"] else 1), 3 * (r[k] - m))
                put(BASE[k] * (F(3, 2)), 3 * (r[k] - m) + (0 if e["dot"] else 1.2))
            if min(r.values()) > 0.3:
                put(F(0), 1.1)  # not a rest after all
        else:
            put(BASE[e["k"]], 0)
            put(BASE["h" if e["k"] == "w" else "w"], 0.7)
            put(F(3), 1.0)
        return o
    c = e["c"]
    d = e["d"]
    put(d * (F(3, 2) if e["dot"] else 1), 0)
    put(d * (1 if e["dot"] else F(3, 2)), 0.9)
    if not c["open"]:
        n = max(c["beam"])
        if c.get("even"):
            put(F(1) / 2 ** c["even"], 0.3 if min(c["beam"]) else 0.55)
        for k in (n - 1, n + 1):
            if 0 <= k <= 4:
                put(F(1) / 2**k, 0.9 + (0.5 if n == 0 or k == 0 else 0))
                put(F(3, 2) / 2**k, 1.9)
        if n == 0 and c["stem"]:
            put(F(2), 1.6)
    elif c["stem"]:
        put(F(1), 1.6)
    else:
        put(F(2), 0.9 if S.named and not e.get("pair") else 0.2)
    return o


def solve(S, ev, M, x0, x1):
    """Cheapest reading whose values fill the bar."""
    if not ev:
        return [], "empty", 9
    if len(ev) == 1 and ev[0]["pos"] is None and ev[0].get("k") in ("w", "h"):
        return [(F(0), ev[0], M)], "rest", 0
    cl = []
    for e in ev:
        if cl and e["x"] - cl[-1][0]["x"] < 13 and e["pos"] is not None and cl[-1][0]["pos"] is not None:
            cl[-1].append(e)
        else:
            cl.append([e])
    lead = [min(c, key=dur) for c in cl]
    opt = [options(S, e) for e in lead]
    n = len(cl)
    threes = [
        t
        for t in S.items
        if t["kind"] == "sym"
        and x0 < t["x"] < x1
        and (t["y"] < L[0] + 10 or t["y"] > L[4] - 10)
        and 16 <= t["box"][3] - t["box"][1] <= 52
    ]
    # state: position -> {elapsed: (cost, values, how)}
    st = [{} for _ in range(n + 1)]
    st[0][F(0)] = (0, (), ())

    def put(i, t, v):
        if t <= M and (t not in st[i] or v[0] < st[i][t][0] - 1e-9):
            st[i][t] = v

    for i in range(n):
        for t, (c, vs, how) in list(st[i].items()):
            for d, k in opt[i].items():
                # long values rarely start off the beat
                off = 0 if d < F(3, 4) or (t * 2).denominator == 1 else 0.5
                put(i + 1, t + d, (c + k + off, vs + (d,), how))
            if i + 3 <= n:
                same = set(opt[i]) & set(opt[i + 1]) & set(opt[i + 2])
                mark = any(cl[i][0]["x"] - 24 <= q["x"] <= cl[i + 2][0]["x"] + 24 for q in threes)
                notes = sum(e["pos"] is not None for e in lead[i : i + 3])
                for d in same:
                    if d in (F(1, 4), F(1, 2), F(1), F(2)) and notes >= 2 and (t / d).denominator == 1:
                        k = sum(opt[j][d] for j in (i, i + 1, i + 2)) + (-0.05 if mark else 0.75)
                        beams = [e["c"]["beam"] if e["pos"] is not None else None for e in lead[i : i + 3]]
                        if S.named and (beams[0] and beams[0][0] or beams[2] and beams[2][1]):
                            k += 0.6  # its beam goes on: three of four notes are no triplet
                        elif S.named and notes < 3:
                            k += 0.6  # a rest within a triplet has to be seen by eye
                        put(i + 3, t + 2 * d, (c + k, vs + (d * F(2, 3),) * 3, how + ("triplet",)))
            if (
                i == 0
                and n >= 5
                and n != 8
                and all(e["pos"] is not None for e in lead)
                and len({min(o, key=o.get) for o in opt}) == 1
                and 0.75 < n * min(opt[0], key=opt[0].get) / M < 2
            ):
                put(n, M, (0.9 if n < 9 else 0.4, (M / n,) * n, ("tuplet",)))
    if M in st[n]:
        cost, vs, how = st[n][M]
        t = F(0)
        out = []
        for c, d in zip(cl, vs):
            if not d:
                continue
            out += [(t, e, d if len(c) == 1 else max(d, dur(e))) for e in c]
            t += d
        return out, " ".join(how) or "plain", cost
    t = F(0)
    out = []
    for c, o in zip(cl, opt):
        d = min(o, key=o.get)
        out += [(t, e, d) for e in c]
        t += d
    return out, "sum %s/%s" % (t, M), 9


def read(path, meter=F(4), clef=None, key=None, verbose=False):
    LEARN.clear()
    SEEN.clear()
    HEAD.pop("h", None)
    R = page(path)
    hs = [
        h["h"]
        for st, *_ in R
        for c in Staff(st).C
        if c["stem"] and len(c["heads"]) == 1
        for h in c["heads"]
        if h["kind"] == "f" and h["h"] < 30 and max(c["beam"]) <= 2
    ]
    if len(hs) > 7:
        HEAD["h"] = min(25, max(16, statistics.median(hs)))
    for turn in (0, 1):
        out, clef, key = once(R, meter, clef, key)
        if turn:
            break
        # distance from engraved shapes tells a copyist's hand from print
        far = [e["r"] and min(v for v, k in e["r"]) for m in out for t, e, d in m["ev"] if e.get("r")] + [
            min(v for v, k in q["r"]) for m in out for t, e, d in m["ev"] for _, q in e.get("signs", ())
        ]
        HEAD["style"] = round(statistics.median(far), 3) if len(far) > 4 else None
        # the same hand draws its signs alike: keep the ones the bars confirmed
        for m in out:
            if (
                m["how"] in ("plain", "triplet", "triplet triplet", "triplet triplet triplet")
                and m["cost"] < 0.35
                and len(m["ev"]) > 1
            ):
                for t, e, d in m["ev"]:
                    if e.get("r"):
                        k = next((k for k in "qes" if BASE[k] == d), None)
                        q = mask(e["t"]["c"]) if "c" in e["t"] else None
                        if k and not e["t"].get("cut") and len(LEARN.setdefault(k, [])) < 14:
                            LEARN[k].append((q.width, q.height, norm(q)))
                    for k, t2 in e.get("signs", ()):
                        q = mask(t2["c"])
                        v = sorted(a for a, b in t2["r"] if b in ("sharp", "natural", "flat"))
                        if v[1] - v[0] > 0.09 and not t2.get("cut") and len(LEARN.setdefault(k, [])) < 14:
                            LEARN[k].append((q.width, q.height, norm(q)))
    return out, clef, key


def once(R, meter, clef, key):
    SS = []
    for st, geo, top in R:
        S = Staff(st)
        scan(S)
        S.geo = geo
        S.top = top
        named = S.named
        S.sure = named is not None
        if named:
            k, end = signature(S, named[0], named[1] + 50)
            S.head = (named[0], k, max(end, named[1] + 56))
        else:
            S.head = header(S)
        SS.append(S)
    SS = [S for S in SS if S.head[0] or len(S.C) + len(S.items) > 4]
    vote = lambda v: statistics.mode(v) if v else None
    seen = [S.head for S in SS if S.head[0]]
    keys = [h[1] for h in seen]
    clef = clef or vote([h[0] for h in seen]) or "G"
    key = (
        key
        if key is not None
        else (
            max(
                sorted(set(keys)),
                key=lambda k: (keys.count(k) + 0.4 * sum(0 < q * k < k * k for q in keys), abs(k)),
            )
            if keys
            else 0
        )
    )
    known = [face(S) for S in SS if S.head[0] == clef]
    for i, S in enumerate(SS):
        # A missed sign gives a shorter signature and the first accidental a longer one. Anything else is a change.
        k = S.head[1]
        shorter = k * key >= 0 and abs(k) <= abs(key) + (1 if key else 0)
        near = [T.head[1] for T in SS[max(0, i - 1) : i + 2] if T is not S and T.head[0]]
        S.odd = (
            "staff" if S.head[0] and (S.head[0] != clef or not shorter and (abs(k) > 1 or k in near)) else ""
        )
        # A clef that could not be named has to look like one that could.
        mine = face(S)
        if not S.head[0] and not any(
            mine is not None and f is not None and dist(mine, f) < 0.5 for f in known
        ):
            S.odd = "clef"
    good = [S.head[2] for S in SS if S.head[1] == key]
    width = statistics.median(good) if good else 150
    raw = []
    printed = sum(S.sure for S in SS) > 0.6 * len(SS)
    for i, S in enumerate(SS):
        if printed and S.sure:
            # Engraved signs are told apart reliably. Read each staff by its own head.
            S.odd = ""
            S.start = S.head[2] - 2
        else:
            S.start = max(S.head[2] if S.head[1] == key else width, 60) - 2
        if printed and S.sure:
            # the digits of a time signature hide the barline just before them
            for j, x in enumerate(S.barx):
                near = [b for b, _ in S.up if 12 < x - b < 60]
                found = near and x > S.start + 30 and metre_sign(S, x - 44, x + 4)
                if found and any(found[3][0] < c["x"] < found[3][2] for c in S.C):
                    continue
                if found and found[3][0] - 4 <= x <= found[3][2] + 4:
                    before = [b for b in near if b < found[3][0] + 2]
                    if before:
                        S.barx[j] = before[-1]
            S.barx = [x for j, x in enumerate(S.barx) if not j or x - S.barx[j - 1] > 14]
        xs = [S.start - 1] + [x for x in S.barx if x > S.start + 30]
        bar_clef, bar_key = (S.head[0], S.head[1]) if printed and S.sure else (clef, key)
        news = {}
        if printed and S.sure:
            for x in xs[1:]:
                news[x] = change(S, bar_clef, news[max(news)][0] if news else bar_key, x)
                if news[x] is None:
                    del news[x]
        after = lambda x: news[x][1] if x in news else x + 4  # noqa: B023
        for x in list(xs):  # an upright of a time signature is not a barline
            ts = stacked(S, after(x), printed and S.sure)
            if ts and ts[2] < 0.85:
                xs = [q for q in xs if q <= x + 3 or not ts[3][0] - 3 <= q <= ts[3][2] + 3]
        # the change announced at the end of a line opens no bar
        told = stacked(S, after(xs[-1]), printed and S.sure)
        rest_of = told[3][2] if told and told[2] < 0.85 else after(xs[-1])
        if S.w - xs[-1] > 90 and any(c["x"] > max(xs[-1] + 20, rest_of) for c in S.C):
            xs.append(S.w - 30)
        for x0, x1 in zip(xs, xs[1:]):
            st = x0
            if x0 in news:
                bar_key = news[x0][0]
                st = news[x0][1]
            ts = stacked(S, after(x0), printed and S.sure)
            sign = None
            if ts and ts[2] < 0.85:
                m = F(4 * ts[0], ts[1]) if ts[1] in (2, 4, 8) else None
                sign = m if m and 1 <= m <= 8 else 0
                st = ts[3][2] - 2
            multi = [
                t
                for t in S.items
                if t["kind"] == "multi" and t["box"][2] - t["box"][0] > 0.2 * (x1 - st) and x0 < t["x"] < x1
            ]
            rep = [t for t in S.items if t["kind"] == "rep" and x0 < t["x"] < x1]
            b = dict(
                S=S,
                box=(x0, x1),
                sign=sign,
                digits=(ts[0], ts[1]) if ts and ts[2] < 0.85 else None,
                lines=repeats(S, x0, x1),
                ev=measure(S, x0, x1, st),
                kind="bar",
                **{"from": max(st, x0 + 6)},
                clef=bar_clef,
                key=bar_key,
            )
            if multi and sum(e["pos"] is not None for e in b["ev"]) < 2:
                n = number(S, multi[0]["box"][0], multi[0]["box"][2], multi[0]["box"][1])
                b.update(kind="multi", n=n)
            elif S.named and not b["ev"] and (long := [t for t in S.items if t["kind"] == "longa" and st < t["x"] < x1]):
                n = number(S, *long[0]["box"][0:3:2], floor=L[0] - 2)
                b.update(kind="multi", n=n if n and n[0] == 4 else (4, 1.0))
            elif rep and sum(e["pos"] is not None for e in b["ev"]) < 2:
                b.update(kind="rep", k=rep[0]["n"])
            # a two-bar sign whose own upright was taken for a barline
            if (
                b["kind"] == "rep"
                and b["k"] == 1
                and raw
                and raw[-1]["S"] is S
                and raw[-1]["kind"] == "bar"
                and not raw[-1]["ev"]
                and abs(rep[0]["box"][0] - x0) < 40
            ):
                p = raw.pop()
                b.update(k=2, box=(p["box"][0], x1))
            raw.append(b)
    if printed:
        first = {id(b["S"]): b["key"] for b in reversed(raw)}
        last = {id(b["S"]): b["key"] for b in raw}
        for i, S in enumerate(SS):
            if not S.sure or id(S) not in first:
                continue
            before = last.get(id(SS[i - 1])) if i else None
            after = SS[i + 1].head[1] if i + 1 < len(SS) and SS[i + 1].sure else None
            alone = first[id(S)] == last[id(S)] and before is not None and after is not None
            if alone and S.head[1] not in (before, after):
                S.odd = "staff"  # one staff in a key of its own: a sign too many or too few
            elif after is not None and after != last[id(S)]:
                # the key changed on this staff, somewhere after its last double barline
                double = [x for x in S.barx if any(8 <= x - b <= 27 or abs(x - b) < 9 and w >= 12 for b, w in S.up)]
                if double:
                    S.loose += [
                        (b["from"] + b["box"][1]) / 2 for b in raw if b["S"] is S and b["box"][0] >= double[-1] - 4
                    ]
    METRES = [F(4), F(3), F(2), F(6), F(5), F(3, 2), F(9, 2)]
    for b in raw:
        b["way"] = {m: solve(b["S"], b["ev"], m, *b["box"]) for m in METRES} if b["kind"] == "bar" else {}
    # cheapest path; a printed time signature makes its own metre likely and invites a change
    best = {m: (0 if m == meter else 0.5, ()) for m in METRES}
    for b in raw:
        nxt = {}
        for m in METRES:
            c = min(b["way"][m][2], 2.2) if b["way"] else 0
            if b["way"] and b["way"][m][1] == "rest":
                c = 0
            if b["sign"]:
                c += 0 if b["sign"] == m else 2.5
            nxt[m] = min(
                (
                    (v[0] + c + (0 if q == m else (1.0 if b["sign"] is not None else 4.5)), v[1] + (m,))
                    for q, v in best.items()
                ),
                key=lambda t: t[0],
            )
        best = nxt
    path = min(best.values(), key=lambda t: t[0])[1] if raw else ()
    out = []
    for b, m in zip(raw, path):
        g = dict(
            S=b["S"],
            box=b["box"],
            M=m,
            digits=b["digits"] if b["sign"] == m else None,
            lines=b["lines"],
            clef=b["clef"],
            key=b["key"],
        )
        if b["kind"] == "multi":
            n = b["n"]
            k = n[0] if n and 1 < n[0] <= 60 else 1
            for j in range(k):
                out.append(
                    dict(g, ev=[], how="multi", cost=0, ok=bool(n) and n[1] < 0.6, rest=True, n=k, part=j)
                )
        elif b["kind"] == "rep":
            for j in range(b["k"]):
                out.append(
                    dict(
                        g,
                        ev=[],
                        how="rep%d" % b["k"],
                        cost=0,
                        ok=True,
                        rep=b["k"],
                        part=j,
                        digits=g["digits"] if not j else None,
                        lines=[t for t in g["lines"] if j == (0 if t == "forward" else b["k"] - 1)],
                    )
                )
        else:
            o, how, cost = b["way"][m]
            out.append(
                dict(
                    g,
                    ev=o,
                    how=how,
                    cost=cost,
                    ok=cost < 0.5
                    and not b["S"].odd
                    and not any(b["from"] < x < b["box"][1] - 6 for x in b["S"].loose)
                    and not any(e["pos"] and e["c"].get("doubt") for e in b["ev"]),
                )
            )
    return out, clef, key


def arcs(S):
    """Curves between two notes: ties when the pitch stays, slurs otherwise."""
    A = []
    for c in comps(S.u, 40):
        b = c[0]
        w, h = b[2] - b[0], b[3] - b[1]
        if (
            w < 26
            or h > 95
            or h < 5
            or c[1] > w * 11
            or any(
                b[0] + 3 < q["x"] < b[2] - 3
                and b[1] < q["heads"][0]["y"] < b[3]
                and any(r[1] <= q["x"] < r[2] and abs(r[0] - q["heads"][0]["y"]) < 6 for r in c[2])
                for q in S.C
            )
        ):
            continue
        top = {}
        for y, a, e in c[2]:
            for x in (a, e - 1):
                top.setdefault(x // 6, []).append(y)
        ends = [statistics.mean(top[min(top)]), statistics.mean(top[max(top)])]
        midk = [k for k in top if abs(k * 6 - (b[0] + b[2]) / 2) < w * 0.15]
        if not midk:
            continue
        mid = statistics.mean(y for k in midk for y in top[k])
        bow = mid - (ends[0] + ends[1]) / 2
        if abs(bow) < 2.5 or max(e - a for y, a, e in c[2]) < w * 0.25:
            continue
        near = lambda x, y, side: min(
            (
                (abs(q["x"] - x) + 0.5 * min(abs(g["y"] - y) for g in q["heads"]), i)
                for i, q in enumerate(S.C)
                if side * (x - q["x"]) > -16
                and abs(q["x"] - x) < 46
                and min(abs(g["y"] - y) for g in q["heads"]) < 60
            ),
            default=(99, None),
        )[1]
        i, j = near(b[0], ends[0], 1), near(b[2], ends[1], -1)
        A.append((i, j, b))
    return A


def tie_marks(out):
    """Connect equal positions joined by a curve, also from one staff to the next."""
    curves = {}
    flat = []
    for m in out:
        curves.setdefault(id(m["S"]), arcs(m["S"]))
        for t, e, d in m["ev"]:
            flat.append((m, t, e, d))
    for (m, t, a, d), (n, u, b, _) in zip(flat, flat[1:]):
        if not a["pos"] or not b["pos"] or a is b:
            continue
        between = out[out.index(m) + 1 : out.index(n)] if m is not n else []
        if any(k["how"] in ("multi", "rest") or k["how"].startswith("rep") for k in between):
            continue
        S, T = m["S"], n["S"]
        both = set(a["pos"]) & set(b["pos"])
        if both != set(a["pos"]) or both != set(b["pos"]):
            continue  # chords that share one note are slurred
        if S is T:
            i, j = S.C.index(a["c"]), S.C.index(b["c"])
            joined_by = any(p == i and q == j for p, q, _ in curves[id(S)])
        else:
            i, j = S.C.index(a["c"]), T.C.index(b["c"])
            joined_by = any(
                p == i and (q is None or q == i) and box[2] > S.barx[-1] - 30
                for p, q, box in curves[id(S)]
                if S.barx
            ) or any(q == j and (p is None or p == j) for p, q, box in curves[id(T)])
        if joined_by:
            a["tie"] = sorted(both)
            b["tied"] = sorted(both)


def slurs(out):
    """Curves over different notes, as (first event, last event)."""
    links = []
    for S in {id(m["S"]): m["S"] for m in out}.values():
        ev = {}
        for m in out:
            if m["S"] is S and not m.get("rep"):
                for t, e, d in m["ev"]:
                    if e["pos"]:
                        ev.setdefault(S.C.index(e["c"]), e)
        for i, j, _ in arcs(S):
            if i in ev and j in ev and i < j and not (j == i + 1 and ev[i].get("tie")):
                links.append((ev[i], ev[j]))
    return links


def strokes(S, c):
    """Slanted strokes through a stem that no beam explains: a tremolo."""
    t = c["stem"]
    if not t:
        return 0
    ys = [h["y"] for h in c["heads"]]
    y = (min if t["d"] < 0 else max)(ys)
    count = []
    for off in (-7, 7):
        n = run = 0
        for k in range(12, abs(round(t["ty"] - y)) - 2):
            yy = round(y + t["d"] * k)
            ink = 0 < yy < S.h and S.P[min(S.w - 1, max(0, t["tx"] + off)), yy]
            if ink:
                run += 1
            elif run:
                n += 4 <= run <= 14
                run = 0
        count.append(n + (4 <= run <= 14))
    return min(count)


def marks(S, c):
    """Dots and wedges set against a head."""
    out = []
    hs = c["heads"]
    lo = max(h["y"] for h in hs)
    hi = min(h["y"] for h in hs)
    for x, y, w, h in S.dots:
        if abs(x - c["x"]) < 10 and (11 < y - lo < 44 or 11 < hi - y < 44) and 4 <= w <= 12 and 4 <= h <= 12:
            out.append("staccato")
            break
    for b, area in S.wedges:
        x, y = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        if abs(x - c["x"]) < 17 and (12 < y - lo < 78 or 12 < hi - y < 78):
            out.append("accent")
            break
    return out


def wedges(S):
    found = []
    for (x0, y0, x1, y1), area, rs in comps(S.u, 40):
        w, h = x1 - x0, y1 - y0
        if not (20 <= w <= 46 and 11 <= h <= 30 and w > h):
            continue
        rows = {}
        for y, a, e in rs:
            rows.setdefault(y, []).append((a, e))

        def right(ys):
            return statistics.mean(max(e for a, e in rows[y]) for y in ys if y in rows)

        def left(ys):
            return statistics.mean(min(a for a, e in rows[y]) for y in ys if y in rows)

        q = max(2, h // 4)
        mid = range((y0 + y1) // 2 - 1, (y0 + y1) // 2 + 2)
        if (
            all(y in rows for y in range(y0, y1))
            and right(mid) > max(right(range(y0, y0 + q)), right(range(y1 - q, y1))) + w * 0.12
            and left(mid) > min(left(range(y0, y0 + q)), left(range(y1 - q, y1))) + w * 0.25
        ):
            found.append(((x0, y0, x1, y1), area))
    return found


def ruled(im):
    """Level lines across the page, even where no complete staff can be measured."""
    W, H = im.size
    strips = 0
    for f in range(10, 90, 8):
        row = (
            im.crop((int(W * f / 100), 0, int(W * (f + 6) / 100), H))
            .resize((1, H), Image.Resampling.BOX)
            .tobytes()
        )
        strips += (
            len([g for g in groups(i for i, v in enumerate(row) if v < 150) if len(g) <= max(6, H // 400)])
            >= 4
        )
    return strips >= 5


def export(path):
    """JSON for clear_score. Coordinates are pixels of the given picture."""
    with Image.open(path, formats=["PNG"]) as im:
        size = im.size
    im = ImageOps.autocontrast(Image.open(path).convert("L"), cutoff=(1, 20))
    if not staves(im):
        if ruled(im):
            raise SystemExit("staff lines too small or broken")
        return dict(bars=[], slurs=[])
    out, clef, key = read(path)
    style = HEAD.get("style")
    for m in out:
        m["S"].wedges = getattr(m["S"], "wedges", None) or wedges(m["S"])
    tie_marks(out)
    links = slurs(out)
    ids = {}
    bars = []
    last = {}
    staff = {}

    def place(S, x0, x1):
        org, s = S.geo
        k = U / s
        a, b = org + x0 / k, org + x1 / k
        top = S.top
        return [
            max(0, round(a)),
            round(top((a + b) / 2) - 4 * s),
            min(size[0], round(b)),
            round(top((a + b) / 2) + 8 * s),
        ]

    def point(S, x, y):
        org, s = S.geo
        a = org + x * s / U
        return round(a, 1), round(S.top(a) + (y / U - TOP) * s, 1)

    for m in out:
        S = m["S"]
        x0, x1 = m["box"]
        n = m.get("rep") or 1
        if n == 2:
            w = (x1 - x0) / 2
            x0, x1 = x0 + m["part"] * w, x0 + (m["part"] + 1) * w
        row = dict(
            staff=staff.setdefault(id(S), len(staff)),
            box=place(S, x0 if x0 > S.start else 0, x1),
            metre=str(m["M"]),
            how=m["how"].split(" ")[0] if not m["how"].startswith("sum") else "sum",
            cost=round(float(m["cost"]), 2),
            ok=bool(m["ok"]),
            rep=m.get("rep", 0),
            rests=m.get("n", 0),
            digits=m["digits"],
            lines=m["lines"],
            why=m["S"].odd
            or ("height" if any(e["pos"] and e["c"].get("doubt") for _, e, _ in m["ev"]) else ""),
            part=m.get("part", 0),
            events=[],
            start=point(S, S.start, MID)[0] if x0 <= S.start else None,
            clef=m["clef"],
            key=m["key"],
        )
        signs = m["key"]
        alt = dict.fromkeys(ORDER_S[:signs], 1) if signs > 0 else dict.fromkeys(ORDER_F[:-signs], -1)
        acc = {}
        if not m.get("rep"):
            for t, e, d in m["ev"]:
                i = ids.setdefault(id(e), len(ids))
                ev = dict(
                    id=i,
                    at=str(t),
                    length=str(d),
                    base=str(e["d"]),
                    dot=bool(e["dot"]),
                    notes=[],
                    x=point(S, e["x"], MID)[0],
                )
                if e["pos"] is not None:
                    c = e["c"]
                    for q in e["pos"]:
                        if q in e["acc"]:
                            acc[q] = e["acc"][q]
                        elif q in e.get("tied", ()) and q in last:
                            acc[q] = last[q]
                        k = CLEF[m["clef"]] + q
                        ev["notes"].append(
                            dict(
                                step=LET[k % 7],
                                octave=k // 7,
                                alter=acc.get(q, alt.get(LET[k % 7], 0)),
                                sign=q in e["acc"],
                                tie=q in e.get("tie", ()),
                                tied=q in e.get("tied", ()),
                                y=point(
                                    S,
                                    e["x"],
                                    min(
                                        (h["y"] for h in c["heads"] if S.pos(h["x"], h["y"], h["w"])[0] == q),
                                        default=L[4] - q * 10,
                                    ),
                                )[1],
                            )
                        )
                    ev.update(
                        open=bool(c["open"]),
                        stem=c["stem"]["d"] if c["stem"] else 0,
                        tremolo=strokes(S, c) if c["open"] else 0,
                        marks=marks(S, c),
                    )
                row["events"].append(ev)
            last = acc
        bars.append(row)
    return dict(
        clef=clef,
        key=key,
        size=size,
        style=style,
        engraved=bool(out) and all(m["S"].sure for m in out),
        bars=bars,
        slurs=[[ids[id(a)], ids[id(b)]] for a, b in links if id(a) in ids and id(b) in ids],
    )


if __name__ == "__main__":
    Path(sys.argv[2]).write_text(json.dumps(export(sys.argv[1])), encoding="utf8")
