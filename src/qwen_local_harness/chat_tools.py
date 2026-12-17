"""Tools for the console's local chat: registered folders, drafts per candidate, commands and the web.

Who decides what (decision()):
- mode "off": no tools. "read": reading registered folders runs on its own; the web asks.
  "ask": reading runs on its own; the web, writes and commands ask. "full": everything runs on
  its own, except a command that command_risks() flags or a command while the answer is a draft.
- settings["allow"] lists the kinds ("web", "write", "command") a person allowed for the rest of
  a conversation after a question. It never covers a flagged command or a command during a draft.
- A chat that generates several candidates writes each candidate's files into its own draft (the
  drafts table). Reads of that candidate see its draft. Nothing reaches the folder until a person
  adopts the candidate and applies the draft. A single candidate writes directly; the first
  original of each file is kept so the person can revert the answer's changes.
- Commands cannot be drafted: they run in the real folder and never see a draft.
- File paths go through workspace.Files: relative, no links, no dot files, text types only.
- web_fetch connects only to public addresses on ports 80 and 443 (no loopback, private or
  link-local hosts: the model must not reach llama-server, this console or the router).

The model's text, file contents and web pages are data. Tool results go back to the model only.
"""
import difflib
import fnmatch
import hashlib
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import time
import uuid
from contextlib import closing
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from . import procs
from .workspace import LIMIT, Files, atomic_write

MODES = ("off", "read", "ask", "full")
TEXT_TYPES = {
    ".py", ".rs", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".md", ".txt", ".json", ".toml", ".csv",
    ".tsv", ".css", ".scss", ".html", ".htm", ".xml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".log",
    ".ps1", ".psm1", ".bat", ".cmd", ".sh", ".sql", ".c", ".h", ".cpp", ".hpp", ".cs", ".java", ".kt",
    ".go", ".rb", ".php", ".swift", ".vue", ".svelte", ".lua", ".r", ".tex", ".rst", ".adoc", ".svg",
}
RESULT_CHARS = 6000        # characters of one tool result sent back to the model
COMMAND_SECONDS = 120
COMMAND_OUTPUT = 8000
FETCH_BYTES = 2_000_000
FETCH_SECONDS = 15
SEARCH_RESULTS = 6
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) QwenLocal/0.1"

# name: (category, description, required, optional)
SPECS = {
    "list_files": ("read", "List the files and folders of a folder in the registered folder. path is relative; "
                   "omit it for the top.", {}, {"path": "string"}),
    "read_file": ("read", "Read lines of a text file in the registered folder (start from 1, up to 200 lines).",
                  {"path": "string"}, {"start": "integer", "count": "integer"}),
    "find_text": ("read", "Find a literal string in the text files of the registered folder. glob filters file "
                  "names, e.g. *.py.", {"query": "string"}, {"path": "string", "glob": "string"}),
    "write_file": ("write", "Create a text file or replace its whole content.",
                   {"path": "string", "content": "string"}, {}),
    "edit_file": ("write", "Replace one exact span of a text file. old must occur exactly once; read the file first.",
                  {"path": "string", "old": "string", "new": "string"}, {}),
    "run_command": ("command", "Run one shell command in the registered folder (PowerShell on Windows, sh "
                    "elsewhere). It has no input, a time limit and sees the real files, never a draft.",
                    {"command": "string"}, {}),
    "web_search": ("web", "Search the public web. Returns titles, URLs and snippets. The query leaves this PC.",
                   {"query": "string"}, {}),
    "web_fetch": ("web", "Read a public web page (http or https) as text. offset continues a long page.",
                  {"url": "string"}, {"offset": "integer"}),
}
LABELS = {"read": "ファイルの読み取り", "write": "ファイルの書き込み", "command": "コマンドの実行", "web": "インターネット"}

# A command matching any of these always asks, also with full access.
RISKS = [
    (r"\b(rm|rmdir|rd|del|erase|unlink|shred|remove-item|ri|clear-content)\b", "削除する"),
    (r"\b(mv|move|move-item|ren|rename|rename-item|cp|copy|copy-item|xcopy|robocopy|tee|set-content|"
     r"add-content|out-file|new-item|ni)\b", "ファイルを作成・移動・上書きする"),
    (r"(^|[^0-9&])>{1,2}(?!&)", "リダイレクトでファイルに書き込む"),
    (r"\b(format|mkfs|diskpart|fdisk|dd)\b", "ディスクを操作する"),
    (r"\b(shutdown|reboot|restart-computer|stop-computer|taskkill|kill|pkill|killall|stop-process|"
     r"stop-service|sc|net|reg|regedit|schtasks|crontab|systemctl|set-executionpolicy|sudo|su|runas|"
     r"chmod|chown|icacls|takeown|attrib|setx)\b", "システムや権限を変更する"),
    (r"\bgit\s+(push|reset|clean|checkout|switch|restore|rebase|merge|pull|stash|branch\s+-[dD]|"
     r"tag\s+-d|filter-branch|gc|reflog|remote|config|commit\s+--amend)\b", "Git の履歴や作業ツリーを変更する"),
    (r"\b(curl|wget|invoke-webrequest|iwr|invoke-restmethod|irm|start-bitstransfer|ssh|scp|sftp|ftp|"
     r"telnet|nc|ncat|socat)\b", "ネットワークに接続する"),
    (r"\b(iex|invoke-expression|invoke-command|icm|start-process|saps|eval|exec)\b", "別のコマンドを組み立てて実行する"),
    (r"\|\s*(sh|bash|zsh|cmd|pwsh|powershell|python3?|node|perl|ruby)\b", "出力をシェルや言語処理系に渡す"),
    (r"-(enc|encodedcommand|e)\s+[A-Za-z0-9+/=]{16,}", "エンコードしたコマンドを実行する"),
    (r"\b(pip3?|npm|pnpm|yarn|cargo|winget|choco|scoop|apt|apt-get|brew|gem|conda|uv|go|dotnet)\s+"
     r"(install|add|i|uninstall|remove|rm|publish|update|upgrade|get)\b|\bnpx\b|\bpipx\b",
     "パッケージを入れる・消す・公開する"),
    (r"(\$env:|\bprintenv\b|\benv\b|\bset\b\s*$|get-childitem\s+env:|\bgci\s+env:|\bdir\s+env:)",
     "環境変数（秘密を含み得る）を読む"),
    (r"(^|[\s'\"=(])(/|~|[A-Za-z]:[\\/]|\\\\)|\.\.[\\/]|(^|\s)\.\.(\s|$)", "登録フォルダーの外を指す"),
]
RISK_PATTERNS = [(re.compile(pattern, re.I | re.M), label) for pattern, label in RISKS]


def command_risks(command):
    """The reasons a command must be confirmed by a person even with full access."""
    found = [label for pattern, label in RISK_PATTERNS if pattern.search(command)]
    if len(command) > 400:
        found.append("長いコマンド")
    if "\n" in command.strip():
        found.append("複数行のコマンド")
    return list(dict.fromkeys(found))


def tool_schema(name):
    _, description, required, optional = SPECS[name]
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": {key: {"type": kind} for key, kind in (required | optional).items()},
        "required": list(required), "additionalProperties": False}}}


def offered(settings):
    """The tool names a conversation offers to the model."""
    mode = settings.get("mode", "off")
    names = []
    if mode != "off" and settings.get("folder"):
        names += ["list_files", "read_file", "find_text"]
        if mode in ("ask", "full"):
            names += ["write_file", "edit_file", "run_command"]
    if mode != "off" and settings.get("web"):
        names += ["web_search", "web_fetch"]
    return names


def decision(settings, name, arguments, drafting):
    """("auto" | "ask" | "deny", reasons)."""
    mode = settings.get("mode", "off")
    allow = settings.get("allow") or []
    if mode not in MODES:
        return "deny", ["不明な権限"]
    if name not in offered(settings):
        return "deny", ["この会話では使えないツールです"]
    category = SPECS[name][0]
    if category == "read":
        return "auto", []
    if category == "web":
        return ("auto", []) if mode == "full" or "web" in allow else ("ask", ["検索語や URL が PC の外に送られます"])
    if category == "write":
        if drafting:
            return "auto", ["この案の下書きに書き込みます（採用して反映するまでファイルは変わりません）"]
        return ("auto", []) if mode == "full" or "write" in allow else ("ask", ["ファイルを直接書き換えます"])
    reasons = command_risks(str(arguments.get("command", "")))
    if drafting:
        reasons.append("複数案の生成中です。コマンドは下書きではなく実際のフォルダーで動きます")
    if (mode == "full" or "command" in allow) and not reasons:
        return "auto", []
    return "ask", reasons or ["コマンドを実行します"]


def sha(data):
    return hashlib.sha256(data).hexdigest()


def clip(text, limit=RESULT_CHARS):
    return text if len(text) <= limit else text[:limit] + f"\n…（{len(text) - limit} 文字省略）"


class ChatFiles(Files):
    suffixes = TEXT_TYPES


# --- folders, drafts and backups --------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS folders(id TEXT PRIMARY KEY, name TEXT, path TEXT);
CREATE TABLE IF NOT EXISTS drafts(answer TEXT, folder TEXT, path TEXT, base TEXT, content BLOB,
  PRIMARY KEY(answer, path));
CREATE TABLE IF NOT EXISTS backups(answer TEXT, folder TEXT, path TEXT, original BLOB, written TEXT,
  at REAL, PRIMARY KEY(answer, path));
"""


class Tools:
    def __init__(self, db, protected=()):
        self.db = db
        # Folders that hold the console's own data, keys or settings never become chat folders.
        self.protected = [Path(p).resolve() for p in protected if p]
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(SCHEMA)

    def sql(self, query, *args):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(query, args)]

    # folders
    def folders(self):
        rows = self.sql("SELECT id,name,path FROM folders ORDER BY name")
        return [dict(row, exists=Path(row["path"]).is_dir()) for row in rows]

    def add_folder(self, name, path):
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 60 or not isinstance(path, str):
            raise ValueError("名前とフォルダーを入力してください")
        folder = Path(path.strip().strip('"'))
        if not folder.is_absolute():
            raise ValueError("絶対パスで指定してください")
        folder = folder.resolve()
        if not folder.is_dir():
            raise ValueError("フォルダーがありません")
        if folder == Path(folder.anchor) or folder == Path.home().resolve():
            raise ValueError("ドライブの直下やホームフォルダーは登録できません")
        for guarded in self.protected:
            if folder == guarded or guarded in folder.parents or folder in guarded.parents:
                raise ValueError("操作画面の設定やキーを含むフォルダーは登録できません")
        if any(Path(row["path"]) == folder for row in self.folders()):
            raise ValueError("登録済みです")
        uid = uuid.uuid4().hex
        self.sql("INSERT INTO folders VALUES(?,?,?)", uid, name.strip(), str(folder))
        return uid

    def remove_folder(self, uid):
        self.sql("DELETE FROM folders WHERE id=?", uid)

    def folder(self, uid):
        rows = self.sql("SELECT id,name,path FROM folders WHERE id=?", uid)
        if not rows:
            raise ValueError("登録されていないフォルダーです")
        return rows[0]

    def files(self, uid):
        return ChatFiles(Path(self.folder(uid)["path"]))

    # drafts
    def drafted(self, answer):
        return {row["path"]: row for row in self.sql("SELECT * FROM drafts WHERE answer=?", answer)}

    def current(self, files, relative, answer, drafting):
        """(bytes or None, from_draft) of a file as this answer sees it."""
        if drafting:
            row = self.drafted(answer).get(relative)
            if row:
                return row["content"], True
        target = files.path(relative)
        if not target.exists():
            return None, False
        return files.read_bytes(target), False

    def store(self, folder_id, files, relative, answer, drafting, data):
        if len(data) > LIMIT or b"\0" in data:
            raise ValueError("Invalid text size or content")
        target = files.path(relative)
        if target.exists() and not target.is_file():
            raise ValueError("Not a regular file")
        if drafting:
            row = self.drafted(answer).get(relative)
            base = row["base"] if row else (sha(files.read_bytes(target)) if target.exists() else "")
            self.sql("INSERT OR REPLACE INTO drafts VALUES(?,?,?,?,?)", answer, folder_id, relative, base, data)
            return
        original = files.read_bytes(target) if target.exists() else None
        self.sql("INSERT OR IGNORE INTO backups VALUES(?,?,?,?,?,?)",
                 answer, folder_id, relative, original, "", time.time())
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, data)
        self.sql("UPDATE backups SET written=? WHERE answer=? AND path=?", sha(data), answer, relative)

    def changes(self, answer):
        """The draft or the direct changes of an answer, each with a unified diff against the folder."""
        out = []
        for row in self.sql("SELECT * FROM drafts WHERE answer=? ORDER BY path", answer):
            files = self.files(row["folder"])
            target = files.path(row["path"])
            now = files.read_bytes(target) if target.exists() else None
            conflict = (sha(now) if now is not None else "") != row["base"]
            out.append({"path": row["path"], "kind": "draft", "conflict": conflict,
                        "diff": diff_text(row["path"], now, row["content"])})
        for row in self.sql("SELECT * FROM backups WHERE answer=? ORDER BY path", answer):
            files = self.files(row["folder"])
            target = files.path(row["path"])
            now = files.read_bytes(target) if target.exists() else None
            changed_since = (sha(now) if now is not None else "") != row["written"]
            out.append({"path": row["path"], "kind": "written", "conflict": changed_since,
                        "diff": diff_text(row["path"], row["original"], now)})
        return out

    def apply(self, answer):
        rows = self.sql("SELECT * FROM drafts WHERE answer=? ORDER BY path", answer)
        if not rows:
            return {"status": "empty", "applied": [], "conflicts": []}
        conflicts = []
        for row in rows:
            files = self.files(row["folder"])
            target = files.path(row["path"])
            now = sha(files.read_bytes(target)) if target.exists() else ""
            if now != row["base"]:
                conflicts.append(row["path"])
        if conflicts:
            return {"status": "conflict", "applied": [], "conflicts": conflicts}
        for row in rows:
            self.store(row["folder"], self.files(row["folder"]), row["path"], answer, False, row["content"])
        self.sql("DELETE FROM drafts WHERE answer=?", answer)
        return {"status": "applied", "applied": [row["path"] for row in rows], "conflicts": []}

    def discard(self, answers):
        for answer in answers:
            self.sql("DELETE FROM drafts WHERE answer=?", answer)

    def revert(self, answer):
        restored, conflicts = [], []
        for row in self.sql("SELECT * FROM backups WHERE answer=? ORDER BY path", answer):
            files = self.files(row["folder"])
            target = files.path(row["path"])
            now = sha(files.read_bytes(target)) if target.exists() else ""
            if now != row["written"]:
                conflicts.append(row["path"])
                continue
            if row["original"] is None:
                target.unlink()
            else:
                atomic_write(target, row["original"])
            restored.append(row["path"])
            self.sql("DELETE FROM backups WHERE answer=? AND path=?", answer, row["path"])
        return {"status": "conflict" if conflicts else "reverted", "restored": restored, "conflicts": conflicts}

    # running one call
    def run(self, settings, answer, drafting, name, arguments):
        if not isinstance(arguments, dict):
            raise ValueError("Arguments must be a JSON object")
        _, _, required, optional = SPECS[name]
        unknown = set(arguments) - set(required) - set(optional)
        missing = set(required) - set(arguments)
        if unknown or missing:
            raise ValueError(f"Unknown {sorted(unknown)} or missing {sorted(missing)} arguments")
        for key, kind in (required | optional).items():
            if key in arguments and type(arguments[key]) is not {"string": str, "integer": int}[kind]:
                raise ValueError(f"{key} must be a {kind}")
        if SPECS[name][0] == "web":
            return web_search(arguments["query"]) if name == "web_search" else \
                web_fetch(arguments["url"], arguments.get("offset", 0))
        folder_id = settings["folder"]
        files = self.files(folder_id)
        if name == "list_files":
            listed = files.list_files(arguments.get("path", ".") or ".")
            if drafting:
                known = {entry["path"] for entry in listed["entries"]}
                prefix = (arguments.get("path", ".").strip("/") + "/") if arguments.get("path", ".") not in ("", ".") else ""
                for path in self.drafted(answer):
                    if path.startswith(prefix) and "/" not in path[len(prefix):] and path not in known:
                        listed["entries"].append({"path": path, "directory": False, "draft": True})
            return listed
        if name == "read_file":
            start, count = arguments.get("start", 1), arguments.get("count", 120)
            if start < 1 or not 1 <= count <= 200:
                raise ValueError("Invalid line range")
            data, from_draft = self.current(files, arguments["path"], answer, drafting)
            if data is None:
                raise ValueError("File not found")
            lines = data.decode("utf-8-sig", errors="replace").splitlines()
            return {"path": arguments["path"], "draft": from_draft, "start": start, "total_lines": len(lines),
                    "text": "\n".join(f"{n}\t{line}" for n, line in
                                      enumerate(lines[start - 1:start - 1 + count], start))}
        if name == "find_text":
            return self.find(files, answer, drafting, arguments["query"], arguments.get("path", "."),
                             arguments.get("glob", ""))
        if name in ("write_file", "edit_file"):
            before, data = self.planned(files, answer, drafting, name, arguments)
            self.store(folder_id, files, arguments["path"], answer, drafting, data)
            return {"path": arguments["path"], "draft": drafting, "created": before is None,
                    "diff": clip(diff_text(arguments["path"], before, data), 3000)}
        if name == "run_command":
            return run_command(arguments["command"], files.root)
        raise ValueError("Unknown tool")

    def planned(self, files, answer, drafting, name, arguments):
        """(content before, content after) of a write, without writing."""
        before, _ = self.current(files, arguments["path"], answer, drafting)
        if name == "write_file":
            return before, arguments["content"].encode()
        if before is None:
            raise ValueError("File not found")
        text = before.decode("utf-8-sig")
        old, new = arguments["old"], arguments["new"]
        if "\r\n" in text:
            old, new = (v.replace("\r\n", "\n").replace("\n", "\r\n") for v in (old, new))
        if not old or text.count(old) != 1:
            raise ValueError(f"old must occur exactly once (found {text.count(old) if old else 0})")
        return before, text.replace(old, new, 1).encode("utf-8-sig" if before.startswith(b"\xef\xbb\xbf") else "utf-8")

    def preview(self, settings, answer, drafting, name, arguments):
        """What a person sees before allowing a write: the diff it would make."""
        if name not in ("write_file", "edit_file") or not isinstance(arguments.get("path"), str):
            return None
        try:
            before, data = self.planned(self.files(settings["folder"]), answer, drafting, name, arguments)
            return clip(diff_text(arguments["path"], before, data), 4000)
        except (ValueError, OSError, KeyError, TypeError) as error:
            return "（差分を作れません：" + str(error)[:200] + "）"

    def find(self, files, answer, drafting, query, directory, glob):
        if not query.strip() or len(query) > 160:
            raise ValueError("Use a nonempty search string of at most 160 characters")
        if glob and (len(glob) > 60 or "/" in glob or "\\" in glob):
            raise ValueError("glob matches file names only, e.g. *.py")
        start = files.path(directory or ".", directory=True)
        drafts = self.drafted(answer) if drafting else {}
        prefix = start.relative_to(files.root).as_posix()
        prefix = "" if prefix == "." else prefix + "/"
        texts, scanned = {}, 0
        for relative, text in files.searchable(start, glob):
            texts[relative] = text
            scanned += 1
            if scanned == 300:
                break
        for relative, row in drafts.items():
            if relative.startswith(prefix) and (not glob or fnmatch.fnmatchcase(relative.rsplit("/", 1)[-1], glob)):
                texts[relative] = row["content"].decode("utf-8-sig", errors="replace")
        hits = [{"path": relative, "line": number, "text": line[:240]}
                for relative, text in sorted(texts.items())
                for number, line in enumerate(text.splitlines(), 1) if query in line]
        return {"matches": hits[:30], "more": len(hits) > 30, "scanned": len(texts)}


def diff_text(path, before, after):
    def lines(data):
        return [] if data is None else data.decode("utf-8-sig", errors="replace").splitlines(True)
    return "".join(difflib.unified_diff(lines(before), lines(after),
                                        fromfile=path if before is not None else "/dev/null", tofile=path))


# --- commands -------------------------------------------------------------------------------------

def shell(command):
    if os.name == "nt":
        exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
        return [exe, "-NoProfile", "-NonInteractive", "-Command", command]
    return ["/bin/sh", "-c", command]


SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|ACCESS_?KEY|CREDENTIAL|COOKIE|SESSION", re.I)


def run_command(command, folder):
    if not command.strip() or len(command) > 2000:
        raise ValueError("Use a nonempty command of at most 2000 characters")
    env = {key: value for key, value in os.environ.items() if not SECRET_NAME.search(key)}
    started = time.monotonic()
    process = procs.popen(shell(command), cwd=str(folder), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=env)
    try:
        output, _ = process.communicate(timeout=COMMAND_SECONDS)
        timed_out = False
    except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate()
        timed_out = True
    text = output.decode("utf-8", errors="replace")
    if len(text) > COMMAND_OUTPUT:
        half = COMMAND_OUTPUT // 2
        text = text[:half] + f"\n…（{len(text) - COMMAND_OUTPUT} 文字省略）…\n" + text[-half:]
    return {"exit_code": process.returncode, "timed_out": timed_out,
            "seconds": round(time.monotonic() - started, 1), "output": text}


# --- the web ----------------------------------------------------------------------------------------

def public_address(host, port):
    """The first public IP address of host, or ValueError. Checked again for every redirect."""
    if port not in (80, 443):
        raise ValueError("Only ports 80 and 443 are allowed")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ValueError("The host name could not be resolved")
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%")[0])
        if not address.is_global or address.is_multicast:
            raise ValueError("Local and private addresses are not allowed")
    return infos[0][4][0]


class Pinned(HTTPSConnection):
    """An HTTPS connection to an address that was checked, with the original host name for TLS."""

    def __init__(self, host, address, port, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        sock = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class PinnedPlain(HTTPConnection):
    def __init__(self, host, address, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self.address = address

    def connect(self):
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


def http_get(url, method="GET", body=None, opener=None):
    """(final URL, content type, bytes). Follows up to 5 redirects, each to a public address."""
    for _ in range(6):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError("Use an http or https URL without credentials")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        address = public_address(parts.hostname, port)
        if opener:   # tests: the addresses are still checked
            status, headers, data = opener(method, url, body)
        else:
            kind = Pinned if parts.scheme == "https" else PinnedPlain
            connection = kind(parts.hostname, address, port, FETCH_SECONDS)
            try:
                headers_out = {"User-Agent": USER_AGENT, "Accept": "text/html,text/plain,application/json;q=0.9",
                               "Accept-Language": "ja,en;q=0.8"}
                if body is not None:
                    headers_out["Content-Type"] = "application/x-www-form-urlencoded"
                connection.request(method, (parts.path or "/") + ("?" + parts.query if parts.query else ""),
                                   body=body, headers=headers_out)
                reply = connection.getresponse()
                status, headers = reply.status, {k.lower(): v for k, v in reply.getheaders()}
                data = reply.read(FETCH_BYTES + 1)
            finally:
                connection.close()
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            url = urljoin(url, headers["location"])
            if status == 303 or status in (301, 302) and method == "POST":
                method, body = "GET", None
            continue
        if status >= 400:
            raise ValueError(f"HTTP {status}")
        if len(data) > FETCH_BYTES:
            data = data[:FETCH_BYTES]
        return url, headers.get("content-type", ""), data
    raise ValueError("Too many redirects")


class TextOf(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template", "head", "iframe"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "pre",
             "table", "ul", "ol", "header", "footer", "blockquote", "dd", "dt"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skipping, self.title, self.in_title = [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self.in_title = True
        if tag in self.SKIP:
            self.skipping += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.skipping:
            self.parts.append(data)

    def text(self):
        joined = "".join(self.parts)
        lines = [re.sub(r"[ \t\u3000\xa0]+", " ", line).strip() for line in joined.splitlines()]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def decode(data, content_type):
    match = re.search(r"charset=([\w-]+)", content_type, re.I) or \
        re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", data[:4000], re.I)
    charset = match.group(1) if match else "utf-8"
    charset = charset.decode() if isinstance(charset, bytes) else charset
    try:
        return data.decode(charset, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def web_fetch(url, offset=0, opener=None):
    if not isinstance(url, str) or len(url) > 2000:
        raise ValueError("Invalid URL")
    if not 0 <= offset <= FETCH_BYTES:
        raise ValueError("Invalid offset")
    final, content_type, data = http_get(url, opener=opener)
    kind = content_type.split(";")[0].strip().lower()
    if kind and not (kind.startswith("text/") or kind in ("application/json", "application/xhtml+xml",
                                                          "application/xml")):
        raise ValueError(f"Not a text page ({kind})")
    raw = decode(data, content_type)
    title = ""
    if "html" in kind or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        parser = TextOf()
        parser.feed(raw)
        title, raw = parser.title.strip(), parser.text()
    window = raw[offset:offset + RESULT_CHARS]
    result = {"url": final, "title": title, "text": window, "total_chars": len(raw)}
    if offset + RESULT_CHARS < len(raw):
        result["next_offset"] = offset + RESULT_CHARS
    return result


class DuckResults(HTMLParser):
    """Results of html.duckduckgo.com: <a class="result__a" href=...> and <a class="result__snippet">."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results, self.field = [], None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag == "a" and "result__a" in classes:
            self.results.append({"title": "", "url": real_url(attributes.get("href", "")), "snippet": ""})
            self.field = "title"
        elif "result__snippet" in classes and self.results:
            self.field = "snippet"

    def handle_endtag(self, tag):
        if tag in ("a", "td", "div"):
            self.field = None

    def handle_data(self, data):
        if self.field and self.results:
            self.results[-1][self.field] += data


def real_url(href):
    href = html.unescape(href)
    if href.startswith("//"):
        href = "https:" + href
    parts = urlsplit(href)
    if parts.path == "/l/" and "uddg" in parse_qs(parts.query):
        return parse_qs(parts.query)["uddg"][0]
    return href


def web_search(query, opener=None):
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("Use a nonempty query of at most 200 characters")
    _, content_type, data = http_get("https://html.duckduckgo.com/html/", "POST",
                                     urlencode({"q": query, "kl": "jp-jp"}).encode(), opener=opener)
    parser = DuckResults()
    parser.feed(decode(data, content_type))
    results = []
    for item in parser.results:
        if item["url"].startswith(("http://", "https://")) and "duckduckgo.com/y.js" not in item["url"]:
            results.append({key: re.sub(r"\s+", " ", value).strip() for key, value in item.items()})
        if len(results) == SEARCH_RESULTS:
            break
    if not results:
        return {"query": query, "results": [], "note": "No results (or the search page changed)."}
    return {"query": query, "results": results}


def summarize(name, arguments):
    """A short, human-readable line for the console."""
    if name in ("read_file", "list_files", "write_file", "edit_file"):
        return arguments.get("path", ".")
    if name == "find_text":
        return f"{arguments.get('query', '')}  ({arguments.get('path', '.')})"
    if name == "run_command":
        return arguments.get("command", "")
    if name == "web_search":
        return arguments.get("query", "")
    if name == "web_fetch":
        return arguments.get("url", "")
    return json.dumps(arguments, ensure_ascii=False)[:200]
