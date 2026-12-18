"""Which files Qwen may write: write.paths exactly, plus files matching write.patterns that are not
protected. Pattern files are enumerated by name (nothing is read) and bounded by a limit.

Patterns are globs relative to the workspace: * and ? stay inside one folder, ** spans folders
("src/**/*.py" also matches src/a.py). Protected patterns keep their existing fnmatch meaning, and a
protected file is never writable, whatever the write patterns say.
"""
import fnmatch
import os
import re
import stat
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
    return any(fnmatch.fnmatch(path, pattern) for pattern in protected)


def writable(path, paths, patterns, protected):
    """A listed path, or a path matching a write pattern that is not protected."""
    return not is_protected(path, protected) and (path in paths or matches(path, patterns))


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


def traversable(path):
    """Never descend through a symlink or a Windows junction."""
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def pattern_files(root, patterns, protected):
    """Existing files that match a write pattern and are not protected, sorted (names only)."""
    if not patterns:
        return []
    root = Path(root)
    found = []
    for current, folders, names in os.walk(root):
        folders[:] = sorted(name for name in folders if name not in SKIP_DIRS
                            and traversable(Path(current) / name))
        for name in names:
            path = Path(current) / name
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            if matches(relative, patterns) and not is_protected(relative, protected):
                found.append(relative)
    return sorted(found)


class ScopeLimit(ValueError):
    def __init__(self, count, limit):
        self.count = count
        self.limit = limit
        super().__init__(f"Task scope includes {count} files (limit {limit}). "
                         "Retry with fewer explicit write_paths, including any new files.")

    def response(self):
        return {"status": "write_scope_too_large", "files": self.count, "limit": self.limit,
                "retry_with": "write_paths", "error": str(self)}


def task_settings(files, policy, requested):
    """Only narrow the operator policy. Explicit requests never expand project-wide globs."""
    limit = policy["pattern_limit"]
    paths = policy["write_paths"]
    patterns = policy["write_patterns"]
    protected = policy["protected"]
    if requested is None:
        # Omitting write_paths must not bypass the task limit. Paths also matched by a
        # glob count once, and declared prospective paths already consume a slot.
        count = len(set(paths).union(pattern_files(files.root, patterns, protected)))
        if count > limit:
            raise ScopeLimit(count, limit)
        return policy
    if len(requested) > limit:
        raise ScopeLimit(len(requested), limit)
    unique = {name.casefold() for name in requested}
    if not requested or len(unique) != len(requested):
        raise ValueError("Supply distinct nonempty write_paths")
    for name in requested:
        target = files.path(name)
        if (not writable(name, paths, patterns, protected)
                or any(part in SKIP_DIRS for part in name.split("/")[:-1])):
            raise ValueError("Write path is outside the operator's allowlist: " + name)
        if target.exists() and not target.is_file():
            raise ValueError("Expected a file path: " + name)
        for parent in PurePosixPath(name).parents:
            if parent == PurePosixPath("."):
                break
            directory = files.root / parent
            if parent.as_posix().casefold() in unique or (directory.exists() and not directory.is_dir()):
                raise ValueError("Expected a parent directory: " + str(parent))
    return {**policy, "write_paths": list(requested), "write_patterns": [], "narrowed": True}


def task_files(root, state):
    """Legacy checkpoints budgeted only pattern matches, not the explicitly listed files."""
    paths, patterns = state.get("write_paths", []), state.get("write_patterns", [])
    protected = state.get("project", {}).get("protected_patterns", [])
    matched = set(pattern_files(root, patterns, protected))
    if state.get("total_budget"):
        matched.update(paths)
    return matched
