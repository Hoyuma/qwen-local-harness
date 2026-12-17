"""Bounded file tools for an operator-selected, isolated workspace."""
import ast
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import procs

LIMIT = 512_000  # whole-file cap; tool outputs stay windowed (read_file, find_text, diff)
VISIBLE = {".py", ".rs", ".js", ".ts", ".md", ".txt", ".json", ".toml", ".csv", ".css", ".html", ".yaml", ".yml"}
COMPONENT = re.compile(r'[^<>:"\\|?*\x00-\x1f\x7f]{1,100}')
RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", re.I)


SEARCH_FILES = 200        # files scanned by one find_text call
SEARCH_CHARS = 8_000_000  # text scanned by one find_text call
SEARCH_HITS = 20          # matches returned by one find_text call
REGEX_LINE = 2000         # characters of each line a regular expression sees
REGEX_SECONDS = 3         # Python's re has no time limit, so patterns run in a child process
# The child reads {"pattern", "wanted", "files": [[path, text], ...]} and prints the matches.
REGEX_CHILD = r"""
import json, re, sys
job = json.load(sys.stdin)
pattern = re.compile(job["pattern"])
hits = []
for path, text in job["files"]:
    for number, line in enumerate(text.splitlines(), 1):
        if pattern.search(line[:%d]):
            hits.append({"path": path, "line": number, "text": line[:260]})
            if len(hits) == job["wanted"]:
                break
    if len(hits) == job["wanted"]:
        break
json.dump(hits, sys.stdout)
""" % REGEX_LINE


def regex_hits(pattern, files, wanted):
    """Line matches of a regular expression, in file order, at most `wanted`, found by a child
    process that is stopped after REGEX_SECONDS."""
    job = json.dumps({"pattern": pattern, "wanted": wanted, "files": files}).encode()
    try:
        # A venv's python.exe on Windows is a launcher: stopping it would leave the real interpreter
        # running the pattern, so start the base interpreter directly (no site packages are needed).
        python = getattr(sys, "_base_executable", None) or sys.executable
        result = procs.run([python, "-I", "-S", "-X", "utf8", "-c", REGEX_CHILD], input=job,
                           capture_output=True, timeout=REGEX_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        raise ValueError(f"The regular expression took longer than {REGEX_SECONDS} seconds; simplify it")
    if result.returncode:
        raise ValueError("The regular expression search failed")
    return json.loads(result.stdout)


def digest(data):
    return hashlib.sha256(data).hexdigest()


SEPARATED_INT=re.compile(r"-?\d{1,3}(?:,\d{3})+")


def separated_int(text):
    """The integer that a string such as "2,057" or "-1,000,000" writes with thousands separators,
    else None. Only a whole value in groups of three counts, so "1,5" and "12,34" stay text."""
    return int(text.replace(",","")) if isinstance(text,str) and SEPARATED_INT.fullmatch(text.strip()) else None


def parse_json(data):
    def invalid_constant(value):
        raise ValueError("Invalid JSON constant: "+value)
    return json.loads(data,parse_constant=invalid_constant)


def atomic_write(path, data):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(100):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                # Windows refuses the replace while another process (a status reader) has the file open.
                if attempt == 99:
                    raise
                time.sleep(0.02)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


class Files:
    suffixes = VISIBLE  # the file types the tools may read or write

    def __init__(self, root):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("Workspace root must be a directory")

    def path(self, relative, *, directory=False, new_directory=False):
        if relative == "." and directory:
            return self.root
        parts = relative.split("/")
        if len(parts) > 12 or any(
            not COMPONENT.fullmatch(p) or p.startswith((".", " ")) or p.endswith((".", " "))
            or RESERVED.fullmatch(p.split(".", 1)[0]) for p in parts
        ):
            raise ValueError("Use ordinary workspace-relative paths")
        path = self.root
        for part in parts:
            path /= part
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if path.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError("Links and reparse points are outside the task scope")
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                raise ValueError("Hard-linked files are outside the task scope")
        if directory:
            if not path.is_dir():
                raise ValueError("Directory does not exist")
        elif not new_directory and path.suffix.lower() not in self.suffixes:
            raise ValueError("Unsupported file type")
        return path

    def read_bytes(self, path):
        if not path.is_file() or path.stat().st_size > LIMIT:
            raise ValueError("Expected a regular text file no larger than 512 KB")
        with path.open("rb") as stream:
            data = stream.read(LIMIT + 1)
        if len(data) > LIMIT or b"\0" in data:
            raise ValueError("Unsupported text file")
        return data

    def list_files(self, directory="."):
        parent = self.path(directory, directory=True)
        entries = []
        for item in sorted(parent.iterdir()):
            relative = item.relative_to(self.root).as_posix()
            try:
                self.path(relative, directory=item.is_dir())
            except ValueError:
                continue
            if item.is_dir() or item.is_file():
                entries.append({"path": relative, "directory": item.is_dir()})
            if len(entries) == 100:
                break
        return {"entries": entries, "limit": 100}

    def read_file(self, path, start=1, count=80):
        if not 1 <= start or not 1 <= count <= 120:
            raise ValueError("Invalid line range")
        data = self.read_bytes(self.path(path))
        lines = data.decode("utf-8-sig").splitlines()
        selection = "\n".join(lines[start-1:start+count-1])
        return {"path": path, "sha256": digest(data), "start": start, "total_lines": len(lines),
                "text": selection[:4800], "text_truncated": len(selection)>4800,
                "ends_with_newline": data.endswith((b"\n",b"\r"))}

    def searchable(self, start, pattern=""):
        """(relative path, text) of the visible text files under start, in a fixed order; with
        pattern, only files whose name matches it."""
        for current, folders, files in os.walk(start):
            allowed = []
            for name in sorted(folders):
                try:
                    self.path((Path(current)/name).relative_to(self.root).as_posix(), directory=True)
                    allowed.append(name)
                except ValueError:
                    continue
            folders[:] = allowed
            for name in sorted(files):
                if pattern and not fnmatch.fnmatchcase(name, pattern):
                    continue
                relative = (Path(current)/name).relative_to(self.root).as_posix()
                try:
                    yield relative, self.read_bytes(self.path(relative)).decode("utf-8-sig")
                except (ValueError, OSError):
                    continue

    def find_text(self, query, directory=".", regex=False, glob="", offset=0):
        """Find a literal string, or a regular expression with regex=true, in up to SEARCH_FILES
        files (glob filters file names, e.g. *.py). Returns up to SEARCH_HITS matches after the
        first `offset`, and next_offset when more matches follow."""
        if not query.strip() or len(query) > 160:
            raise ValueError("Use a nonempty search string of at most 160 characters")
        if glob and (len(glob) > 60 or "/" in glob or "\\" in glob):
            raise ValueError("glob matches file names only, e.g. *.py")
        if not 0 <= offset <= 2000:
            raise ValueError("offset must be between 0 and 2000")
        if regex:
            try:
                re.compile(query)
            except re.error as exc:
                raise ValueError("Invalid regular expression: "+str(exc))
        start = self.path(directory, directory=True)
        files, scanned, size, truncated = [], 0, 0, False
        for relative, text in self.searchable(start, glob):
            if scanned == SEARCH_FILES or size + len(text) > SEARCH_CHARS:
                truncated = True
                break
            files.append((relative, text))
            scanned += 1
            size += len(text)
        wanted = offset + SEARCH_HITS + 1
        hits = regex_hits(query, files, wanted) if regex else [
            {"path": relative, "line": i, "text": line[:260]}
            for relative, text in files for i, line in enumerate(text.splitlines(), 1) if query in line][:wanted]
        result = {"matches": hits[offset:offset+SEARCH_HITS], "scanned": scanned,
                  "limited": truncated or len(hits) == wanted}
        if len(hits) == wanted:
            result["next_offset"] = offset + SEARCH_HITS
        return result

    def create_file(self, path, text):
        target = self.path(path)
        data = text.encode()
        if len(data)>LIMIT or b"\0" in data:
            raise ValueError("Invalid text size or content")
        with target.open("xb") as stream:
            stream.write(data)
        return {"path":path,"sha256":digest(data),"created":True}

    def make_directory(self, path):
        target=self.path(path, new_directory=True)
        target.mkdir()
        return {"path":path,"created":True}

    def edit_file(self, path, expected_sha256, old, new):
        target = self.path(path)
        data = self.read_bytes(target)
        if digest(data) != expected_sha256:
            raise ValueError("File changed since read. Read again before editing")
        text = data.decode("utf-8-sig")
        if "\r\n" in text:
            old, new = (v.replace("\r\n","\n").replace("\n","\r\n") for v in (old,new))
        if not old or text.count(old) != 1:
            raise ValueError("The old text must occur exactly once")
        updated = text.replace(old,new,1).encode("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8")
        if len(updated)>LIMIT or b"\0" in updated:
            raise ValueError("Invalid text size or content")
        if self.read_bytes(target) != data:
            raise ValueError("File changed during edit")
        atomic_write(target,updated)
        diff = "".join(difflib.unified_diff(text.splitlines(True),updated.decode("utf-8-sig").splitlines(True),
                       fromfile=path,tofile=path))
        return {"path":path,"sha256":digest(updated),"diff":diff[:4000],"diff_truncated":len(diff)>4000}

    def edit_file_multi(self, path, expected_sha256, edits):
        """Replace up to 8 spans of one file in one write. Every old text must occur exactly once and
        the spans must not overlap; otherwise nothing is written. Returns one unified diff."""
        if not 1 <= len(edits) <= 8:
            raise ValueError("Give 1 to 8 edits")
        target = self.path(path)
        data = self.read_bytes(target)
        if digest(data) != expected_sha256:
            raise ValueError("File changed since read. Read again before editing")
        text = data.decode("utf-8-sig")
        spans = []
        for number, edit in enumerate(edits, 1):
            old, new = edit["old"], edit["new"]
            if "\r\n" in text:
                old, new = (v.replace("\r\n","\n").replace("\n","\r\n") for v in (old,new))
            if not old or text.count(old) != 1:
                raise ValueError(f"Edit {number}: the old text must occur exactly once; nothing was written")
            begin = text.index(old)
            spans.append((begin, begin+len(old), new, number))
        spans.sort()
        for (_, end, _, first), (begin, _, _, second) in zip(spans, spans[1:]):
            if begin < end:
                raise ValueError(f"Edits {first} and {second} overlap; nothing was written")
        updated = text
        for begin, end, new, _ in reversed(spans):
            updated = updated[:begin] + new + updated[end:]
        encoded = updated.encode("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8")
        if len(encoded)>LIMIT or b"\0" in encoded:
            raise ValueError("Invalid text size or content")
        if self.read_bytes(target) != data:
            raise ValueError("File changed during edit")
        atomic_write(target,encoded)
        diff = "".join(difflib.unified_diff(text.splitlines(True),updated.splitlines(True),
                       fromfile=path,tofile=path))
        return {"path":path,"sha256":digest(encoded),"edits":len(spans),"diff":diff[:4000],
                "diff_truncated":len(diff)>4000}

    def check_file(self, path, check):
        target = self.path(path)
        data = self.read_bytes(target)
        if check == "sha256":
            return {"passed":True,"path":path,"sha256":digest(data)}
        try:
            if check == "json" and target.suffix.lower() == ".json":
                parse_json(data)
            elif check == "python_syntax" and target.suffix.lower() == ".py":
                ast.parse(data,filename=path)
            else:
                raise ValueError("Choose sha256, json for .json or python_syntax for .py")
        except (SyntaxError,ValueError) as exc:
            return {"passed":False,"path":path,"error":str(exc)}
        return {"passed":True,"path":path,"sha256":digest(data)}

    def assert_text(self, path, expected, final_newline=False):
        data=self.read_bytes(self.path(path))
        actual=data.decode("utf-8-sig")
        # Compare text, not line separators: a CRLF file matches expected text written with LF.
        def normal(text):
            return text.replace("\r\n","\n").replace("\r","\n")
        wanted=normal(expected)+("\n" if final_newline else "")
        crlf=actual.count("\r\n")
        lf=actual.count("\n")-crlf
        endings="mixed" if crlf and lf else "crlf" if crlf else "lf" if lf else "none"
        return {"passed":normal(actual)==wanted,"path":path,"sha256":digest(data),
                "actual":actual[:700],"ends_with_newline":actual.endswith(("\n","\r")),"line_endings":endings}

    def ensure_final_newline(self, path, expected_sha256):
        target=self.path(path)
        data=self.read_bytes(target)
        if digest(data)!=expected_sha256:
            raise ValueError("File changed since read")
        if data.endswith((b"\n",b"\r")):
            return {"path":path,"sha256":digest(data),"changed":False}
        newline=b"\r\n" if b"\r\n" in data else b"\n"
        if len(data)+len(newline)>LIMIT:
            raise ValueError("Text file size limit exceeded")
        if self.read_bytes(target)!=data:
            raise ValueError("File changed during edit")
        atomic_write(target,data+newline)
        return {"path":path,"sha256":digest(data+newline),"changed":True}

    def assert_json_value(self, path, key, expected_json):
        data=self.read_bytes(self.path(path))
        document=parse_json(data)
        # Qwen may write a number with thousands separators ("2,057"), which is not JSON.
        number=separated_int(expected_json)
        expected=parse_json(expected_json) if number is None else number
        if not isinstance(document,dict) or key not in document:
            return {"passed":False,"path":path,"error":"Key missing from JSON object"}
        actual=document[key]
        passed=type(actual) is type(expected) and actual==expected
        return {"passed":passed,"path":path,"key":key,
                "actual_json":json.dumps(actual,ensure_ascii=False)[:700],"sha256":digest(data)}

    def run_reviewed_command(self, profile, path=""):
        if profile == "python_version" and path == "":
            arguments=[sys.executable,"-I","-S","--version"]
        elif profile == "json_validate":
            target=self.path(path)
            if target.suffix.lower()!=".json":
                raise ValueError("json_validate requires a JSON file")
            try:
                parse_json(self.read_bytes(target))
            except ValueError as exc:
                return {"profile":profile,"passed":False,"output":str(exc)}
            arguments=[sys.executable,"-I","-S","-X","utf8","-m","json.tool",str(target)]
        else:
            raise ValueError("Unknown reviewed command profile or invalid path")
        result=procs.run(arguments,cwd=self.root,stdin=subprocess.DEVNULL,capture_output=True,
                              timeout=8,check=False)
        return {"profile":profile,"passed":result.returncode==0,"exit_code":result.returncode,
                "output":(result.stdout+result.stderr).decode("utf-8",errors="replace")[:1200]}

    def git_review(self, view):
        metadata=self.root/".git"
        if not metadata.is_dir() or metadata.is_symlink() or (
            getattr(metadata.lstat(),"st_file_attributes",0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Git review requires the root of an operator-owned clone")
        git=shutil.which("git")
        if not git:
            raise ValueError("Git is unavailable")
        profiles={
            "status":["status","--short","--untracked-files=normal","--ignore-submodules=all"],
            "unstaged":["diff","--no-ext-diff","--no-textconv","--ignore-submodules=all"],
            "staged":["diff","--cached","--no-ext-diff","--no-textconv","--ignore-submodules=all"],
        }
        if view not in profiles:
            raise ValueError("Choose status, unstaged or staged")
        env={name:value for name,value in os.environ.items() if not name.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_OPTIONAL_LOCKS="0",GIT_TERMINAL_PROMPT="0")
        result=procs.run([git,"-c","core.fsmonitor=false","--no-pager",*profiles[view]],
                              cwd=self.root,env=env,stdin=subprocess.DEVNULL,capture_output=True,
                              timeout=8,check=False)
        output=(result.stdout+result.stderr).decode("utf-8",errors="replace")
        return {"view":view,"passed":result.returncode==0,"output":output[:4000],
                "output_truncated":len(output)>4000}
