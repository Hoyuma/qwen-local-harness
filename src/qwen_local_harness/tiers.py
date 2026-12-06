"""Light and deliberate tiers, review signals and the forced plan review.

A task starts light or deliberate by a harness rule (section 4.1 of
DESIGN-qwen-capability-harness.md). Signals found while it runs (a failing test, a rejection, a
repeated error, steps without progress, rework, a rejected reply, a compaction) raise a light task
to deliberate and ask for a plan review: a notice is appended to the history and every tool other
than update_plan returns an error until a plan arrives. When the same kind of signal comes back
after REVIEW_LIMIT reviews, the task halts with needs_guidance. Everything Qwen sees is appended
to the history, never placed near the top, so the prompt prefix and its cache stay valid.
"""
TIERS = ("light", "deliberate")
MODES = ("auto",) + TIERS
REWORK_WRITES = 4      # a fifth write to one path is rework
QUIET_STEPS = 3        # steps without a signal or warning after which a review is settled
REVIEW_LIMIT = 2       # reviews of one kind of signal before needs_guidance
THINK_STEPS = 0        # default [agent] think_steps: off until measured on the real model
# Signals that ask for a review without counting toward needs_guidance.
BENIGN = ("deliberate_start", "compaction")
REASONS = {
    "deliberate_start": "this task runs in deliberate mode",
    "test_failed": "a test failed",
    "rejected": "the reviewer rejected the candidate",
    "same_error": "a tool returned the same error twice",
    "no_progress": "several steps made no progress",
    "rework": "one file was rewritten many times or returned to an earlier version",
    "rejected_reply": "your last reply could not be run",
    "compaction": "the conversation was compacted",
    "unverified_assumption": "you are writing while your plan has unverified assumptions",
}
WRITES = ("create_file", "edit_file", "edit_file_multi", "ensure_final_newline")


def initial_tier(state, files, mode="auto"):
    """(tier, rule) for a new task: the operator's [agent] mode, else deliberate for three or more
    writable paths or a writable path that does not exist yet (a file to create), else light."""
    if mode in TIERS:
        return mode, "operator"
    paths = state.get("write_paths") or []
    if state.get("write_patterns"):
        return "deliberate", "write_patterns"
    if len(paths) >= 3:
        return "deliberate", "write_paths"
    for path in paths:
        try:
            if not files.path(path).exists():
                return "deliberate", "file_to_create"
        except ValueError:
            continue
    return "light", "default"


def start(state, files, audit):
    """Set the tier of a task that has none (a new task, or a checkpoint from before tiers)."""
    if state.get("tier"):
        return
    mode = ((state.get("project") or {}).get("agent") or {}).get("mode", "auto")
    tier, rule = initial_tier(state, files, mode)
    state["tier"] = tier
    # A tier the operator set stays: signals do not raise it (a fixed light task behaves as before tiers).
    state["tier_fixed"] = rule == "operator"
    audit("tier_change", {"from": None, "to": tier, "rule": rule, "step": state["steps"]})
    if tier == "deliberate":
        signal(state, "deliberate_start")


def signal(state, kind, detail=None):
    """Queue a signal; apply() acts on the queue between steps."""
    if state.get("final"):
        return
    queue = state.setdefault("signal_queue", [])
    if kind not in [item["kind"] for item in queue]:
        queue.append({"kind": kind, **({"detail": detail} if detail else {})})


def apply(state, audit):
    """Act on queued signals. Returns a needs_guidance halt detail, or None."""
    queue = state.pop("signal_queue", [])
    if not queue or state.get("final"):
        return None
    kinds = [item["kind"] for item in queue]
    serious = [kind for kind in kinds if kind not in BENIGN]
    if kinds == ["compaction"] and state.get("plan") and not state.get("plan_required"):
        # The plan survives in the compaction snapshot; with no other signal a review adds steps
        # (and a compaction sooner) without new information.
        audit("plan_review_skipped", {"signals": kinds, "step": state["steps"], "reason": "plan_kept"})
        return None
    if state.get("tier", "light") == "light":
        if not serious or state.get("tier_fixed"):
            return None
        state["tier"] = "deliberate"
        audit("tier_change", {"from": "light", "to": "deliberate", "signals": serious, "step": state["steps"]})
    counts = state.setdefault("review_counts", {})
    for kind in serious:
        if counts.get(kind, 0) >= REVIEW_LIMIT:
            return {"reason": "needs_guidance", "signal": kind, "reviews": counts[kind],
                    "detail": next(item.get("detail") for item in queue if item["kind"] == kind),
                    "plan": state.get("plan")}
    for kind in serious:
        counts[kind] = counts.get(kind, 0) + 1
    required = state.get("plan_required") or {"signals": [], "since_step": state["steps"]}
    required["signals"] = list(dict.fromkeys(required["signals"] + kinds))
    state["plan_required"] = required
    state["quiet_steps"] = 0
    state["review_focus"] = True
    audit("plan_review_required", {"signals": kinds, "step": state["steps"], "tier": state["tier"]})
    reasons = "; ".join(REASONS[kind] for kind in kinds)
    state["history"].append({"role": "user", "content":
        f"Harness notice: {reasons}. Review your plan before continuing: call update_plan with what you "
        "revise for what you have learned (steps, step_status, assumptions or evidence, and next). Other tools "
        "return an error until then."})
    return None


def blocked(state, name):
    """The error for a call made while a plan review is required, or None when it may run."""
    if state.get("plan_required") and name != "update_plan":
        return "Call update_plan first: the harness asked for a plan review."
    return None


def think_now(state, finalize=False):
    """Whether the next request may think: a deliberate task that owes a plan review (its first
    plan, or the answer to a signal), while [agent] think_steps allows another thinking step."""
    limit = ((state.get("project") or {}).get("agent") or {}).get("think_steps", THINK_STEPS)
    return (not finalize and not state.get("final") and state.get("tier") == "deliberate"
            and bool(state.get("plan_required")) and state.get("think_used", 0) < limit)


def after_step(state, name, arguments, result, warning=None, gated=False):
    """Detect signals from the executed call and settle reviews. `warning` is the kind of a
    no-progress warning given at this step ("same_error" or "no_progress")."""
    ok = isinstance(result, dict) and "error" not in result
    if warning:
        signal(state, warning)
    if name == "update_plan" and ok:
        state.pop("plan_required", None)
        state["plan_reviews"] = state.get("plan_reviews", 0) + 1
    elif name == "run_tests" and ok and result.get("status") == "failed":
        signal(state, "test_failed", {"failures": result.get("failures", [])[:3]})
    elif name in WRITES and ok and not gated:
        plan = state.get("plan") or {}
        if state.get("tier") == "light" and not state.get("tier_fixed") and any(not item["verified"] for item in plan.get("assumptions", [])):
            signal(state, "unverified_assumption")
        log = state.setdefault("write_log", {}).setdefault(result["path"], {"count": 0, "shas": []})
        before = arguments.get("expected_sha256") if isinstance(arguments, dict) else None
        if before and not log["shas"]:
            log["shas"].append(before)
        log["count"] += 1
        if result["sha256"] in log["shas"]:
            signal(state, "rework", {"path": result["path"], "kind": "reverted"})
        elif log["count"] > REWORK_WRITES:
            signal(state, "rework", {"path": result["path"], "kind": "writes", "count": log["count"]})
            log["count"] = 0
        log["shas"] = (log["shas"] + [result["sha256"]])[-8:]
    if state.get("signal_queue") or warning or gated or (name == "update_plan" and ok):
        state["quiet_steps"] = 0  # the count starts after the review
    else:
        state["quiet_steps"] = state.get("quiet_steps", 0) + 1
        if state["quiet_steps"] >= QUIET_STEPS:
            state["review_focus"] = False
