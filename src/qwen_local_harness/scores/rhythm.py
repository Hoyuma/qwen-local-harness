"""Conservative visual checks for one incorrect written duration in a simple bar."""

from fractions import Fraction

from . import compare, music, recovery
from .music import require


def rest(image, box):
    x, top, end, bottom = box
    width = end - x
    # A half rest sits on the middle rule. A whole rest hangs from a rule.
    if 17 <= width <= 23 and 87 <= top <= 90 and 93 <= bottom <= 95:
        dark = sum(v < 145 for v in image.crop(box).tobytes())
        if dark >= .86 * width * (bottom-top):
            return "2"
    if 10 <= width <= 16 and 69 <= top <= 75 and 116 <= bottom <= 122:
        # Two broad bends and a thin diagonal above them, not a single stem.
        def ink(a, b):
            return sum(v < 145 for v in image.crop((x, a, end, b)).tobytes())
        if (3 <= ink(71, 78) <= 24 and 2 <= ink(83, 84) <= 10
                and ink(84, 94) >= 59 and ink(100, 110) >= 44 and ink(115, 121) > 0):
            return "1"


def read(image, bar):
    """Read all symbols, including neighbours. Return durations and horizontal extents."""
    if image is None or image.height != 192:
        return None
    boxes = []
    for box in compare.symbols(image, edges=True, min_width=4):
        x, top, end, bottom = box
        if ((x == 0 or end == image.width) and end-x <= 5 and 65 <= top <= 69 and 123 <= bottom <= 128
                and image.crop(box).getextrema()[1] < 145):
            continue
        boxes.append(box)
    # Removing staff lines during segmentation can also hide dots or other
    # isolated ink sitting directly on a rule. Check the unmodified image.
    if len(boxes) > 2 * len(bar["events"]) + 1:
        return None
    gaps = [x for x in range(8, image.width - 8)
            if not any(a-2 <= x <= b+1 for a, _, b, _ in boxes)]
    pixels = image.load()
    for y in range(64, 129, 16):
        thick = (x for x in gaps if sum(pixels[x, j] < 135 for j in range(y-3, y+4)) >= 4)
        if any(len(group) >= 3 for group in compare.groups(thick)):
            return None
    if boxes and bar["clef"] == "G2":
        x, top, end, bottom = boxes[0]
        if compare.wide_treble(image, boxes) or (
            x <= 6 and 37 <= end-x <= 50 and 5 <= top <= 47 and 146 <= bottom <= 165
            and len(boxes) > 1 and boxes[1][0]-end >= 16
            and not compare.right_stroke(image, top, end, bottom, 14)
        ):
            boxes.pop(0)
    lengths, spans = [], []
    for event in bar["events"]:
        if not boxes:
            return None
        box = boxes.pop(0)
        x, top, end, bottom = box
        if x < 8 or end > image.width-8 or (spans and x-spans[-1][1] < 25):
            return None
        if event["pitch"] == "rest":
            length = rest(image, box)
            if not length:
                return None
        else:
            if not (17 <= end-x <= 24 and 50 <= bottom-top <= 73):
                return None
            heads = compare.glyph(image.crop((x-7, 0, end+7, image.height)), 1)
            if not heads:
                return None
            center, shape, sharp = heads[0]
            if (sharp or shape not in ("filled", "half") or not 64 <= center <= 128
                    or recovery.staff_pitch((center-96)//8, bar["clef"]) != event["pitch"]):
                return None
            length = "1" if shape == "filled" else "2"
            if boxes and boxes[0][0]-end <= 17:
                a, b, c, d = boxes.pop(0)
                # A dot next to a note on a line sits in the space above.
                expected = center if center % 16 else center-8
                if not (5 <= a-end <= 14 and 4 <= c-a <= 7 and 4 <= d-b <= 7
                        and abs((b+d)/2-expected) <= 2
                        and 15 <= sum(v < 145 for v in image.crop((a, b, c, d)).tobytes()) <= 36):
                    return None
                length = "3/2" if length == "1" else "3"
                end = c
        lengths.append(length)
        spans.append((x, end))
    if boxes:
        return None
    return lengths, spans


def delta(bar, source, drawn):
    if not bar.get("rhythm_check") or bar.get("marks"):
        return None
    left, right = read(source, bar), read(drawn, bar)
    if not left or not right or right[0] != [e["duration"] for e in bar["events"]]:
        return None
    changed = [i for i, (a, b) in enumerate(zip(left[0], right[0])) if a != b]
    if len(changed) != 1 or sum(map(Fraction, left[0])) != Fraction(bar["expected"]):
        return None
    i = changed[0]
    before, after = right[0][i], left[0][i]
    if {before, after} == {"1", "2"}:
        feature = "rest" if bar["events"][i]["pitch"] == "rest" else "head"
    elif {before, after} in ({"1", "3/2"}, {"2", "3"}):
        feature = "dot"
    else:
        return None
    return i, before, after, feature, left[1][i], right[1][i]


def question(pair, change):
    i, left, right = pair
    _, before, after, feature, a, b = change
    if feature == "rest":
        # Identical scale and vertical extent on both sides. Enlarge the
        # entire staff, keeping the location of the rest relative to it.
        from PIL import Image

        x1, x2 = sum(a)//2, sum(b)//2
        margin = min(26, x1, left.width-x1, x2, right.width-x2)

        def staff(image, span):
            x = sum(span)//2
            return image.crop((x-margin, 48, x+margin, 144)).resize(
                (4*margin, 192), Image.Resampling.LANCZOS)

        prompt = ("Classify each central black mark independently. On the left staff (source) "
                  "and the right staff (render), is the mark a tall vertical zigzag or a "
                  "short horizontal rectangular block sitting on the middle line? "
                  "Ignore text and the five horizontal staff lines. If unclear answer unknown.")
        options = {"enum": ["zigzag", "block", "other", "unknown"]}
        image = compare.pair_image([(i, staff(left, a), staff(right, b))], focus=True)
        shapes = {"1": "zigzag", "2": "block"}
        return (image, prompt, {"source": options, "render": options}), {
            "source": shapes[after], "render": shapes[before]}
    query, marked = {
        "head": ("a hollow (white centre) notehead, as opposed to a solid black notehead", {"2"}),
        "dot": ("a separate small black augmentation dot immediately to the RIGHT of the notehead", {"3/2", "3"}),
    }[feature]
    def region(image, span):
        x = span[0]+10
        return image.crop((max(0, x-42), 0, min(image.width, x+42), image.height))
    prompt = ("Compare the single rhythmic symbol centred on each staff. Which side shows " + query +
              "? Left is SOURCE and right is RENDER. Ignore any visible words. If unclear answer unknown.")
    spec = (compare.pair_image([(i, region(left, a), region(right, b))], focus=True), prompt,
            {"source": {"enum": ["left", "right", "both", "neither", "unknown"]}})
    return spec, {"source": "left" if after in marked else "right"}


def verify_native(measure, bar):
    """Check type, dots, order, pitches and rests in Studio's native file."""
    if measure.get("len") is not None:
        require(measure.get("len") == str(Fraction(bar["end"]) / 4))
    require(len(measure.findall("voice")) == 1 and
            not any(e.tag in {"Tuplet", "endTuplet", "duration", "location", "tick", "grace"}
                    for e in measure.iter()))
    events = [e for e in measure.find("voice") if e.tag in ("Chord", "Rest")]
    require(len(events) == len(bar["events"]))
    for e, event in zip(events, bar["events"]):
        kind, dots = music.VALUES[event["duration"]]
        require(len(e.findall("durationType")) == 1 and e.findtext("durationType") == kind
                and len(e.findall("dots")) <= 1 and e.findtext("dots", "0") == str(dots))
        if event["pitch"] == "rest":
            require(e.tag == "Rest" and not e.findall("Note"))
        else:
            require(e.tag == "Chord" and len(e.findall("Note")) == 1
                    and len(e.findall("Note/pitch")) == 1
                    and e.findtext("Note/pitch") == str(recovery.midi_pitch(event["pitch"])))
