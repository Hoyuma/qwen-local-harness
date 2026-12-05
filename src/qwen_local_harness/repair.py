"""Bounded, verifier-driven repairs of return expressions in CPython functions."""
import argparse
import ast
import calendar
import inspect
import json
import statistics
import time
from pathlib import Path

from .qwen_propose import infer, request

CASES = {
    "isleap": (calendar.isleap, "year % 4 == 0", {"year"},
               [(y,) for y in range(1596, 2410)]),
    "leapdays": (calendar.leapdays, "(y2 - y1) // 4", {"y1", "y2"},
                 [(y, y + width) for y in range(1596, 2020, 3) for width in (0, 1, 4, 100, 401)]),
    "median_low": (statistics.median_low, "data[n // 2]", {"data", "n"},
                   [([3, 1, 4, 2][:i],) for i in range(1, 5)] + [([-8, -2],), ([1, 1],)]),
}
NODES = (ast.Expression, ast.BinOp, ast.Add, ast.Sub, ast.Mod, ast.FloorDiv, ast.Compare,
         ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.BoolOp, ast.And,
         ast.Or, ast.UnaryOp, ast.USub, ast.Not, ast.Subscript, ast.Name, ast.Load, ast.Constant)


def verify(code, prefix, original, names, examples):
    try:
        tree = ast.parse(code.strip(), mode="eval")
        nodes = list(ast.walk(tree))
        if len(nodes) > 100 or any(not isinstance(n, NODES) for n in nodes):
            return "Use only an arithmetic, comparison or indexing expression."
        if any(isinstance(n, ast.Name) and n.id not in names for n in nodes):
            return "The expression uses an unavailable variable."
        if any(isinstance(n, ast.Constant) and (type(n.value) is not int or abs(n.value) > 10000) for n in nodes):
            return "Use small integer constants."
        namespace = {}
        exec(prefix + "return " + ast.unparse(tree), dict(original.__globals__), namespace)
        candidate = namespace[original.__name__]
        for args in examples:
            expected = original(*args)
            actual = candidate(*args)
            if type(expected) != type(actual) or actual != expected:
                return f"Input {args!r} expected {expected!r}, got {actual!r}."
        return None
    except (SyntaxError, ValueError, TypeError, ArithmeticError, IndexError, NameError) as exc:
        return str(exc)


def repair(messages, propose, check):
    attempts = []
    for _ in range(2):
        reply = propose(messages)
        attempts.append(reply)
        if reply["status"] != "proposal":
            break
        code = reply["result"]["proposal"].strip()
        feedback = check(code)
        reply["test_failure"] = feedback
        if feedback is None:
            return {"passed": True, "attempts": attempts}
        messages = messages + [{"role": "assistant", "content": json.dumps(reply["result"])},
                               {"role": "user", "content": feedback + " Correct the expression only in proposal."}]
    return {"passed": False, "attempts": attempts}


def evaluate(seeds=(42, 73, 119), case_names=tuple(CASES)):
    props = request("/props")
    for seed in seeds:
        for name in case_names:
            fn, bug, names, examples = CASES[name]
            prefix, correct = inspect.getsource(fn).rsplit("return ", 1)
            check = lambda expr: verify(expr, prefix, fn, names, examples)
            assert check(correct) is None and check(bug) is not None
            task = ("Repair the final return expression of this Python function. Keep all preceding lines. "
                    "Return JSON with summary and proposal. proposal must be the replacement expression alone "
                    "without a return keyword or fences. Available names: " + ", ".join(sorted(names))
                    + "\n" + prefix + "return " + bug)
            started = time.monotonic()
            result = repair([{"role": "user", "content": task}], lambda m: infer(
                m, props["model_alias"], 16384, "off", 384, 120, seed=seed,
                temperature=0.7, cache_prompt=False), check)
            row = dict(case=name, seed=seed, model=props["model_path"], seconds=time.monotonic()-started, **result)
            yield row


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("output", type=Path)
    with p.parse_args().output.open("a", encoding="utf-8") as output:
        for row in evaluate():
            output.write(json.dumps(row) + "\n")
            output.flush()
