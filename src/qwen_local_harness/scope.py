"""Which files Qwen may write: write.paths exactly, plus files matching write.patterns that are not
protected. Pattern files are enumerated by name (nothing is read) and bounded by a limit.

Patterns are globs relative to the workspace: * and ? stay inside one folder, ** spans folders
("src/**/*.py" also matches src/a.py). Protected patterns keep their existing fnmatch meaning, and a
protected file is never writable, whatever the write patterns say.
"""
import fnmatch
import os
import re
from functools import lru_cache
from pathlib import Path, PurePosixPath

SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
PATTERN_FILES = 50        # default [write] max_pattern_files
MAX_PATTERN_FILES = 500
MAX_PATTERNS = 32


def check_pattern(pattern):
    """Raise ValueError for a pattern that could reach outside the workspace."""
    if (not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 200 or pattern.startswith(("/", "\\"))
            or "\\" in pattern or ":" in pattern or ".." in PurePosixPath(pattern).parts):
        raise ValueError("write.patterns must be relative globs inside the workspace, without '..' or '\\'")
    if not re.search(r"[*?\[]", pattern):
        raise ValueError(f"write.patterns entry {pattern!r} has no wildcard; list exact files in write.paths")
    return pattern


@lru_cache(maxsize=256)
def _regex(pattern):
    out, index = [], 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out) + r"\Z")


def matches(path, patterns):
    return any(_regex(pattern).match(path) for pattern in patterns)


def is_protected(path, protected):
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in protected)


def writable(path, paths, patterns, protected):
    """A listed path, or a path matching a write pattern that is not protected."""
    return path in paths or (matches(path, patterns) and not is_protected(path, protected))


def could_contain(directory, patterns, protected):
    """For make_directory: whether a write pattern can match files inside the folder."""
    if is_protected(directory, protected) or is_protected(directory + "/x", protected):
        return False
    folder = directory.rstrip("/") + "/"
    for pattern in patterns:
        fixed = re.split(r"[*?\[]", pattern, maxsplit=1)[0]
        if folder.startswith(fixed[:fixed.rfind("/") + 1]) or fixed.startswith(folder):
            return True
    return False


def pattern_files(root, patterns, protected):
    """Existing files that match a write pattern and are not protected, sorted (names only)."""
    if not patterns:
        return []
    root = Path(root)
    found = []
    for current, folders, names in os.walk(root):
        folders[:] = sorted(name for name in folders if name not in SKIP_DIRS
                            and not (Path(current) / name).is_symlink())
        for name in names:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            if matches(relative, patterns) and not is_protected(relative, protected):
                found.append(relative)
    return sorted(found)
