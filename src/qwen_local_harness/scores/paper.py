"""Distinguish unused, pre-printed manuscript paper from music without deleting the source."""

from itertools import pairwise

from PIL import Image, ImageFilter, ImageOps

from . import compare


def inspect(image):
    """Return a non-music hint and any completely empty staff bands at the margins."""
    if image.width < 700 or not 1.05 < image.height / image.width < 1.9:
        return False, []
    ratio = 1400 / image.width
    im = image.resize((1400, round(image.height * ratio)), Image.Resampling.LANCZOS)
    ink = ImageOps.invert(im).point(lambda v: 255 if v > 102 else 0)
    if image.getextrema()[0] >= 250:
        return True, []
    rr = ink.resize((1, im.height), Image.Resampling.BOX).tobytes()
    peaks = compare.groups(i for i, b in enumerate(rr) if b > 45)
    if len(peaks) < 20:
        return False, []
    solid = ink.filter(ImageFilter.MinFilter(5))
    bands = []
    while len(peaks) >= 5:
        y = [sum(g) / len(g) for g in peaks[:5]]
        step = (y[4] - y[0]) / 4
        if not (6 < step < 28 and all(abs(v - y[0] - k * step) < step * 0.2 for k, v in enumerate(y))):
            peaks.pop(0)
            continue
        del peaks[:5]
        top, bottom = round(y[0]), round(y[4])
        strip = ink.crop((0, top, im.width, bottom))
        columns = strip.resize((im.width, 1), Image.Resampling.BOX).tobytes()
        vertical = compare.groups(i for i, v in enumerate(columns) if v >= 190)
        box = solid.crop((0, top, im.width, bottom)).getbbox()
        empty = not box and not vertical
        # A diagonal page cancellation may cross a rule, but has no thick glyphs.
        bare = not box and len(vertical) <= 1
        bands.append((top, bottom, empty, bare, box))
    if len(bands) < 4:
        return False, []
    gaps = [b[0] - a[0] for a, b in pairwise(bands)]
    regular = (
        len(bands) >= 6
        and max(gaps) < 1.12 * min(gaps)
        and bands[0][0] < im.height * 0.14
        and bands[-1][1] > im.height * 0.85
    )
    marked = [b for b in bands if not b[3]]
    # Permit a right-aligned byline on one rule only when a large centred title
    # occupies the space BETWEEN other rules and no clef is visible anywhere.
    if regular and len(marked) <= 1:
        if not marked:
            return True, []
        box = marked[0][4]
        if (
            box
            and box[0] > im.width / 2
            and any(
                solid.crop((350, a[1] + 8, 1050, b[0] - 8)).histogram()[255] > 1800
                for a, b in pairwise(bands)
                if b[0] - a[1] > 32
            )
        ):
            return True, []
    blank = []
    if len(marked) >= 2:
        for top, bottom, empty, _, _ in bands:
            if empty and (top < marked[0][0] or top > marked[-1][0]):
                blank.append([round((top - 5) / ratio), round((bottom + 5) / ratio)])
    return False, blank
