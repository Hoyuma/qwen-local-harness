"""Bound score-only context. The service tokenizes the final rendered template."""
import json


def output_tokens(ctx):
    return min(2048, max(512, ctx // 32))


def budget(ctx):
    # Upper bound by UTF-8 bytes for byte fallback. Leave room for template,
    # instructions, schema, one paired image and the entire generation budget.
    return ctx - 2080 - min(2048, ctx // 4) - output_tokens(ctx)


def window(bars, indices, ctx):
    remaining = budget(ctx)
    chosen = {}
    parts = {bars[i].get("part") for i in indices}
    lo, hi = min(indices), max(indices)
    radius = min(24, max(1, ctx // 4096))
    def take(i, data):
        nonlocal remaining
        if i in chosen or not 0 <= i < len(bars) or bars[i].get("part") not in parts:
            return True
        size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()) + 2
        if size > remaining:
            return False
        chosen[i] = data
        remaining -= size
        return True
    for i in sorted(indices):
        if not take(i, bars[i]):
            return None
    for d in range(1, radius + 1):
        for i in (lo - d, hi + d):
            if 0 <= i < len(bars):
                take(i, bars[i])
    # Keep distant structural landmarks terse. Never pass raw XML or other parts.
    for d in range(radius + 1, min(len(bars), 512) + 1):
        for i in (lo - d, hi + d):
            if not 0 <= i < len(bars):
                continue
            b = bars[i]
            if b.get("marks") or b.get("rest_count", 1) > 1:
                take(i, {k: b.get(k) for k in ("measure_index", "part", "marks", "rest_count", "repeat_evidence") if k in b})
    return json.dumps([chosen[i] for i in sorted(chosen)], ensure_ascii=False, separators=(",", ":"))


BLOCK = 8


def shared(bars, index, ctx):
    """The same text for every measure of a block, so the server can reuse what it has read.

    A window that moves with the measure differs from its first byte. The block's window
    covers every member's own window. If the budget would cut anything a member had on
    its own, that member keeps its own window: reuse never costs the model information.
    """
    own = window(bars, {index}, ctx)
    if own is None:
        return None
    start = index - index % BLOCK
    part = bars[index].get("part")
    group = {i for i in range(start, min(start + BLOCK, len(bars))) if bars[i].get("part") == part}
    whole = window(bars, group, ctx)
    if whole is None:
        return own
    known = {(b.get("part"), b.get("measure_index")): b for b in json.loads(whole)}
    for bar in json.loads(own):
        wide = known.get((bar.get("part"), bar.get("measure_index")), {})
        if any(key not in wide or wide[key] != value for key, value in bar.items()):
            return own
    return whole
