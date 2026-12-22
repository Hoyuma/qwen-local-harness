"""Read isolated printed totals on a raster page. Never infer free-form text."""

from functools import lru_cache
from string import ascii_lowercase

from PIL import Image, ImageChops, ImageDraw, ImageFont

from . import compare

CONFUSABLE = "BSCDoOlIsZ"
JAPANESE = "合計回今余全台令会含谷各番追加時針社評許汁口囗団図国四円日目田囲因同用曲"
LATIN = ("arial.ttf", "times.ttf", "calibri.ttf", "georgia.ttf", "DejaVuSans.ttf")


def normalized(mask, word):
    return mask.resize((64 if word else 24, 32), Image.Resampling.BOX)


@lru_cache(maxsize=1)
def templates():
    """Use local fonts only. Missing Japanese glyphs cannot justify a match."""
    banks = {}
    faces = (*LATIN, "meiryo.ttc", "YuGothR.ttc", "msgothic.ttc", "msmincho.ttc")
    for name in (None, *faces):
        for size in (32, 40, 42):
            try:
                font = ImageFont.truetype(name, size) if name else ImageFont.load_default(size=size)
            except OSError:
                continue
            tokens = list("0123456789"+ascii_lowercase+"BSCODIZ") + ["times", "volte"]
            if name and name.endswith(".ttc") and len({bytes(font.getmask(c)) for c in "合計回"}) == 3:
                tokens += ["合計", *JAPANESE]
            for token in tokens:
                im = Image.new("L", (200, 80))
                ImageDraw.Draw(im).text((2, 2), token, font=font, fill=255)
                for mask in (im, im.point(lambda v: 255 if v > 110 else 0)):
                    if box := mask.getbbox():
                        glyph = mask.crop(box)
                        banks.setdefault(token, []).append(
                            (glyph.width/glyph.height, normalized(glyph, len(token) > 1)))
    return banks


def distance(glyph, token):
    # One minus the intersection over union. Empty space should never
    # make two thin, dissimilar glyphs look like a close match.
    aspect = glyph.width/glyph.height
    sample = normalized(glyph, len(token) > 1)
    error = 1
    for ratio, mask in templates().get(token, ()):
        if not .78 <= ratio/aspect <= 1.24:
            continue
        delta = sum(ImageChops.difference(sample, mask).tobytes())
        union = sum(ImageChops.lighter(sample, mask).tobytes())
        if union:
            error = min(error, delta/union)
    return error


def read_number(glyph):
    scores = sorted((distance(glyph, str(d)), d) for d in range(10))
    if scores[0][0] <= .38 and scores[0][0] + .08 <= scores[1][0]:
        rivals = [c for c in CONFUSABLE if distance(glyph, c) <= scores[0][0] + .045]
        return str(scores[0][1]), rivals
    return None, []


def matches_word(letters, word, alternatives=ascii_lowercase+"0123456789"):
    # A whole-word score can hide one different character (e.g. volta
    # instead of volte). All five shapes must also agree separately.
    if len(letters) != len(word):
        return False
    if word == "volte":
        # Lowercase o must have the x-height of v/e, not the cap height
        # of a digit zero. Compare the unscaled glyphs before normalization.
        _, o, ascender, _, e = letters
        if o.height > .88 * ascender.height or abs(o.height-e.height) > 2:
            return False
    for glyph, expected in zip(letters, word):
        error = distance(glyph, expected)
        if error > .4 or any(distance(glyph, other) <= error+.035
                              for other in alternatives if expected != other):
            return False
    return True


@lru_cache(maxsize=1)
def latin_fonts():
    fonts = [ImageFont.load_default(size=n) for n in (28, 32, 40)]
    for face in LATIN:
        for size in (28, 34, 40, 43, 48):
            try:
                fonts.append(ImageFont.truetype(face, size))
            except OSError:
                break
    return fonts


def line_distance(mask, text):
    """Check whole-label spacing when digit 1 and letters I/l look alike."""
    sample = mask.resize((144, 36), Image.Resampling.BOX)
    error = 1
    for font in latin_fonts():
        ink = Image.new("L", (384, 80))
        ImageDraw.Draw(ink).text((2, 2), text, font=font, fill=255)
        ink = ink.crop(ink.getbbox()).resize(sample.size, Image.Resampling.BOX)
        delta = sum(ImageChops.difference(sample, ink).tobytes())
        union = sum(ImageChops.lighter(sample, ink).tobytes())
        if union:
            error = min(error, delta/union)
    return error


def parse_label(mask):
    """Recognize the entire row, including all prefixes and suffixes."""
    runs = compare.groups(i for i, ink in enumerate(mask.getprojection()[0]) if ink)
    if not 3 <= len(runs) <= 12:
        return

    def part(a, b):
        region = mask.crop((runs[a][0], 0, runs[b-1][-1]+1, mask.height))
        return region.crop(region.getbbox())

    japanese = runs[0][-1] + 1 >= mask.height * .8
    if japanese:
        split = [i for i in range(2, min(5, len(runs)-1)) if distance(part(0, i), "合計") < .44]
        if len(split) != 1:
            return
        first, last = split[0], len(runs)-1
        if not matches_word([part(0, 1), part(1, first), part(last, last+1)], "合計回", JAPANESE):
            return
    else:
        # The space before times/volte must be larger than all digit gaps.
        gaps = [b[0]-a[-1]-1 for a, b in zip(runs, runs[1:])]
        space = max(gaps)
        first, last = 0, gaps.index(space)+1
        if gaps.count(space) != 1 or not .15 <= space/mask.height <= .7:
            return
        suffix = part(last, len(runs))
        score, word = min((distance(suffix, token), token) for token in ("times", "volte"))
        if score > .43 or not matches_word([part(i, i+1) for i in range(last, len(runs))], word):
            return
    if not 1 <= last-first <= 5:
        return
    value, ambiguous = "", False
    for i in range(first, last):
        glyph = part(i, i+1)
        if glyph.height < (.7 if japanese else .85) * mask.height:
            return
        digit, rivals = read_number(glyph)
        if not digit or (not value and digit == "0"):
            return
        if rivals:
            if japanese or value or digit != "1" or not set(rivals) <= {"l", "I"}:
                return
            ambiguous = True
        value += digit
    if not japanese and (ambiguous or word == "volte"):
        text = value + " " + word
        error = line_distance(mask, text)
        if ambiguous and (error > .35 or any(line_distance(mask, c+text[1:]) < error+.08 for c in ("I", "l"))):
            return
        if word == "volte" and line_distance(mask, value+" voIte") <= error+.015:
            return
    if 2 <= int(value) <= 10000:
        return int(value)


def scan(image, box):
    """Look past the barline so a clipped word cannot count as a label."""
    x, y, end, bottom = box
    space = (bottom-y) / 12
    if space < 7 or y < 0 or end-x < 8*space:
        return
    right = min(image.width, end+round(space*6))
    band = image.crop((x, y, right, y+round(3.8*space)))
    mask = band.point(lambda v: 255 if v < 145 else 0)
    # Require blank margins even beyond the label and above the first staff line.
    a = (end-x)//2
    area = mask.crop((a, 0, mask.width, mask.height))
    limits = area.getbbox()
    if not limits:
        return
    left, top, stop, base = limits
    if (min(left, top, area.width-stop, area.height-base) < 3
            or not .7*space <= base-top <= 2.2*space
            or not 2.3*space <= stop-left <= 10*space
            or a+stop > end-x+min(2*space, (stop-left)/4)
            or mask.crop((0, 0, a, base)).getbbox()):
        return
    # A nearby second line may qualify the count, e.g. "additional".
    if top < 2*space:
        above = image.crop((x, max(0, y+top-round(2*space)), right, y))
        if above.height and above.getextrema()[0] < 145:
            return
    result = parse_label(area.crop(limits))
    if result:
        label = [f"×{result}", x+a+left, y+top, x+a+stop]
        # Only mask the text in the OMR copy if its outer border is clean.
        bounds = (a+left-3, top-3, a+stop+3, base+3)
        border = band.crop(bounds)
        border.paste(255, (1, 1, border.width-1, border.height-1))
        if border.getextrema()[0] >= 245:
            return label, [label[1]-3, label[2]-3, label[3]+3, y+base+3]


def scan_page(image, boxes, check):
    labels = []
    for box in boxes:
        check()
        x, y, end, bottom = box
        h = bottom-y
        if y < 0 or bottom > image.height or h < 84 or end-x < h*2/3:
            continue
        edge = image.crop((end-round(h/3), y, end, bottom)).resize((64, 192), Image.Resampling.LANCZOS)
        # Both a separated thin / thick pair of strokes and the two dots
        # must be present. A plain barline or two notes cannot justify this.
        strokes = compare.groups(u for u in range(45, 64) if
                                 sum(edge.getpixel((u, v)) < 145 for v in range(64, 129)) >= 60)
        if (len(strokes) == 2 and 1 <= len(strokes[0]) <= 5 and strokes[1][-1] >= 62
                and 4 <= strokes[1][0]-strokes[0][-1] <= 10 and compare.repeat_dots(edge, "backward")):
            label = scan(image, box)
            if label:
                labels.append(label)
                if len(labels) > 128:
                    return []
    return labels
