"""Read a small, isolated wind part label on an image-only first page.

Recognizing the pitch class is grounds for review, never for changing a score.
Neither OCR output nor free-form text is retained.
"""

from functools import lru_cache
from string import ascii_uppercase, digits

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from . import adapters, compare, staff_context


@lru_cache(maxsize=1)
def fonts():
    available = [ImageFont.load_default(size=n) for n in (32, 36)]
    for name in ("times.ttf", "georgia.ttf", "CENTURY.TTF", "cambria.ttc",
                 "calibri.ttf", "arial.ttf", "DejaVuSans.ttf"):
        for size in (28, 36):
            try:
                available.append(ImageFont.truetype(name, size))
            except OSError:
                break
    return available


def normalize(mask):
    return mask.resize((24, 32), Image.Resampling.BOX).filter(ImageFilter.GaussianBlur(1))


@lru_cache(maxsize=96)
def shapes(token):
    result = []
    for font in fonts():
        mask = Image.new("L", (120, 80))
        ImageDraw.Draw(mask).text((3, 3), token, font=font, fill=255)
        glyph = mask.crop(mask.getbbox())
        result.append((glyph.width / glyph.height, normalize(glyph)))
    return result


def distance(a, b):
    return sum(ImageChops.difference(a, b).tobytes()) / max(1, sum(ImageChops.lighter(a, b).tobytes()))


def match(mask, expected, rivals):
    sample = normalize(mask)
    aspect = mask.width / mask.height

    def error(token):
        return min((distance(sample, shape) for ratio, shape in shapes(token)
                    if .68 <= ratio / aspect <= 1.42), default=1)

    score = error(expected)
    return score <= .38 and all(score + .03 < error(other) for other in rivals if other != expected)


def runs(mask, gap=1):
    return compare.groups((i for i, v in enumerate(mask.getprojection()[0]) if v), gap)


def piece(mask, run):
    sample = mask.crop((run[0], 0, run[-1]+1, mask.height))
    return sample.crop(sample.getbbox())


def dotted(mask):
    groups = compare.groups(i for i, ink in enumerate(mask.getprojection()[1]) if ink)
    return len(groups) == 2 and groups[0][-1] < .35*mask.height and len(groups[1]) > .5*mask.height


def read(mask):
    # Clarinet in B-flat / E-flat only. Check the repeated "in" and "at"
    # shapes against this line itself as well as local typefaces.
    words = runs(mask, round(mask.height * .3))
    if len(words) != 3:
        return
    name, link, key = (piece(mask, word) for word in words)
    letters, middle, parts = runs(name), runs(link), runs(key)
    if (len(letters) != 8 or len(middle) != 2 or len(parts) not in (4, 5, 6)
            or min(name.height, link.height, key.height) < .85 * mask.height
            or any(b[0]-a[-1] > mask.height for a, b in zip(words, words[1:]))):
        return
    first, dash = (piece(key, g) for g in parts[:2])
    if (first.height < .8*mask.height or not .2 <= dash.width / mask.height <= .55
            or dash.height > .22*mask.height
            or not .48 <= key.crop((parts[1][0], 0, parts[1][-1]+1, key.height)).getbbox()[1]/key.height <= .76):
        return
    if match(first, "B", ascii_uppercase + digits):
        pitch = 10
    elif match(first, "E", ascii_uppercase + digits):
        pitch = 3
    else:
        return
    glyphs = [piece(name, run) for run in letters]
    # The l has no right-hand top serif or dot. A capital I can be
    # indistinguishable in a sans-serif face, so require visible asymmetry.
    stem = glyphs[1]
    if (stem.crop((0, 0, stem.width, stem.height//3)).getbbox()[2] >= stem.width
            or not dotted(glyphs[4]) or not dotted(piece(link, middle[0]))):
        return
    rivals = ("GOQ", "1i", "ou", "vnFP", "1", "mh", "coa89", "fI")
    for glyph, expected, other in zip(glyphs, "Clarinet", rivals):
        if not match(glyph, expected, other):
            return
    for glyph, run in zip(glyphs[4:6], middle):
        token = piece(link, run)
        if (abs(glyph.height-token.height) > 2 or abs(glyph.width-token.width) > 2
                or distance(normalize(glyph), normalize(token)) > .31):
            return
    # The printed fl can be a ligature, and the feet of a and t can touch.
    a, t = glyphs[2], glyphs[-1]
    for end in (3, 4):
        if not 1 <= len(parts)-end <= 2:
            continue
        fl = piece(key, parts[2]+parts[end-1])
        at = piece(key, parts[end]+parts[-1])
        if (fl.height < .86 * mask.height or not match(fl, "fl", (
                "fi", "fI", "f1", "ft", "1l", "il", "Il", "tl", "rl", "ll", "ff"))
                or abs(at.height-max(a.height, t.height)) > 2
                or not -1 <= at.width-a.width-t.width <= .22 * mask.height):
            continue
        replica = Image.new("L", at.size)
        replica.paste(a, (0, at.height-a.height))
        replica.paste(t, (at.width-t.width, at.height-t.height))
        if distance(normalize(replica), normalize(at)) <= .2:
            return pitch


def loops(staff, symbol):
    """Require a narrow upper loop, curled body and a separate stem below the staff."""
    left, _, right, _ = symbol
    width = right-left

    def ink(y):
        return compare.groups(i for i in range(width) if staff.getpixel((left+i, y)) < 145)

    return (any(len(row) == 2 and row[0][0] > width/4 and row[1][0]-row[0][-1] >= 3
                for row in map(ink, range(53, 61)))
            and any(len(row) >= 3 and row[0][0] < width/4 and row[-1][-1] > .75*width
                    for row in map(ink, (106, 107, 108, 116, 117, 118)))
            and any(len(row) == 2 and len(row[0]) > len(row[1]) and row[1][0] > width/2
                    for row in map(ink, range(138, 149))))


def locate(image, box):
    x, top, right, bottom = box
    space = (bottom-top) / 12
    if not (12 <= space <= 60 and 0 <= top < bottom <= image.height and 0 <= x < right <= image.width):
        return
    # A measure rectangle may include the name. Locate the actual start
    # of all five lines before interpreting the first clef and the label.
    edges = []
    for i in range(5):
        y = round(top+(4+i)*space)
        band = image.crop((0, y-2, right, y+3)).point(lambda v: 255 if v < 145 else 0)
        edge = next((g[0] for g in runs(band) if len(g) > 4*space), None)
        if edge is None:
            return
        edges.append(edge)
    left = min(edges)
    if max(edges)-left > 2 or not (8*space < left < right-6*space):
        return
    region = image.crop((0, top, left-2, bottom)).point(lambda v: 255 if v < 145 else 0)
    bounds = region.getbbox()
    if not bounds:
        return
    l, y, r, b = bounds
    if (l < 3 or not .5*space <= left-r <= 3*space or not 8*space <= r-l <= 21*space
            or not max(20, space) <= b-y <= 2.2*space or abs((y+b)/2 - 6*space) > .65*space):
        return
    staff = image.crop((left, top, right, bottom)).resize(
        (min(1600, round(16*(right-left)/space)), 192), Image.Resampling.LANCZOS)
    if staff_context.clef(staff, opening=True) != "G2":
        return
    symbol = next(compare.symbols(staff, min_width=3, edges=True), None)
    if not symbol or not loops(staff, symbol):
        return
    a, u, e, v = (round(i * space / 16) for i in symbol)
    pitch = read(region.crop(bounds))
    if pitch:
        label = [[l, top+y, r, top+b], [left+a, top+u, left+e, top+v], pitch]
        if staff_context.labelled(label, box):
            return label


def check_label(row, box, path, check):
    check()
    if "transposing_label" in row:
        return
    # A lost or damaged page is not the same as a page without a label.
    try:
        image = adapters.load(path)
    except OSError:
        raise adapters.Problem("保存した原譜画像を読み取れません") from None
    try:
        label = locate(image, box)
    except (ValueError, ArithmeticError):
        return
    if label:
        row["transposing_label"] = label

