"""Bound score-only context. The service tokenizes the final rendered template."""
import json


def output_tokens(ctx):
    return min(2048, max(512, ctx // 32))


def window(bars, indices, ctx):
    # Upper bound by UTF-8 bytes for byte fallback. Leave room for template,
    # instructions, schema, one paired image and the entire generation budget.
    remaining = ctx - 2080 - min(2048, ctx // 4) - output_tokens(ctx)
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
