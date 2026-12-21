"""The console's Web app and its local access protections.

Protections, in the order a request meets them:
- Host must be 127.0.0.1:<port> or localhost:<port> (421 otherwise; DNS rebinding).
- Only GET, HEAD and POST. A POST needs Origin exactly http://127.0.0.1:<port>, Content-Type
  application/json and the X-Qwen-Console header, so neither a form on another site nor a simple
  request can send one.
- Everything under /api/ needs the session cookie. The cookie comes from /login, which takes the
  one-time value the launcher put in the window URL's fragment (single use, valid 60 seconds).
  The passphrase is never written to disk or to the environment. A POST under /api/ must also
  carry the session's CSRF value in X-Qwen-Console.
- Every answer has CSP default-src 'self' and frame-ancestors 'none', nosniff and no-store, and
  no CORS headers. The page writes values with textContent only.

The project configuration editor only writes registered project settings after validation and a
revision check. /reopen asks the running console to open a window with a fresh one-time value.
"""
import hmac
import hashlib
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .. import tasks, project, jobs, runtime, score_activity
from ..workspace import atomic_write
from . import data, manage

STATIC = Path(__file__).with_name("static")
COOKIE = "qwen_console"
KEY_SECONDS = 60
IDLE_SECONDS = 15 * 60
STATUS_SECONDS = 2       # /api/status answers from a cache this old at most (health, nvidia-smi)
FIND_SECONDS = 30        # find_server reads process command lines; reuse it this long
REOPEN_SECONDS = 5       # at most one window per this many seconds through /reopen
SECURITY_HEADERS = [
    (b"content-security-policy", b"default-src 'self'; frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
]


class Console:
    """The state of one running console: its port, the one-time login value, sessions, activity."""

    def __init__(self, port, sources, idle_seconds=IDLE_SECONDS, clock=time.time):
        self.port = port
        self.sources = sources
        self.origin = f"http://127.0.0.1:{port}"
        self.hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.idle_seconds = idle_seconds
        self.clock = clock
        self.sessions = {}          # cookie value -> CSRF value
        self.key = None
        self.key_expires = 0.0
        self.last_seen = clock()
        self.lock = threading.Lock()
        self.cache = {}
        self.open_window = None    # set by the launcher: opens a window at a URL
        self.reopened = 0.0

    def new_key(self):
        """A fresh one-time login value for a window URL (#k=...). The previous one stops working."""
        with self.lock:
            self.key = secrets.token_urlsafe(32)
            self.key_expires = self.clock() + KEY_SECONDS
            return self.key

    def window_url(self):
        return f"{self.origin}/#k={self.new_key()}"

    def redeem(self, value):
        """A new (cookie, csrf) pair if value is the current one-time value and still valid."""
        with self.lock:
            good = isinstance(value, str) and self.key is not None and self.clock() <= self.key_expires \
                and hmac.compare_digest(value.encode(), self.key.encode())
            self.key = None if good else self.key
            if not good:
                return None
            cookie, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.sessions[cookie] = csrf
            self.last_seen = self.clock()
            return cookie, csrf

    def touch(self):
        self.last_seen = self.clock()

    def idle(self):
        return self.clock() - self.last_seen > self.idle_seconds

    def cached(self, name, seconds, compute):
        now = self.clock()
        hit = self.cache.get(name)
        if hit and now - hit[0] < seconds:
            return hit[1]
        value = compute()
        self.cache[name] = (now, value)
        return value


class Guard:
    """ASGI middleware with the checks above; it also adds the security headers to every answer."""

    def __init__(self, app, console):
        self.app = app
        self.console = console

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def secured(message):
            if message["type"] == "http.response.start":
                message["headers"] = [(name, value) for name, value in message.get("headers", [])
                                      if not name.lower().startswith(b"access-control-")] + SECURITY_HEADERS
            await send(message)

        refusal = self.refuse(scope)
        if refusal:
            return await refusal(scope, receive, secured)
        if scope["path"].startswith("/api/"):
            self.console.touch()
        await self.app(scope, receive, secured)

    def refuse(self, scope):
        console, headers, method, path = self.console, Headers(scope=scope), scope["method"], scope["path"]
        if headers.get("host") not in console.hosts:
            return PlainTextResponse("Misdirected request", status_code=421)
        if method not in ("GET", "HEAD", "POST"):
            return PlainTextResponse("Method not allowed", status_code=405)
        if method == "POST":
            if headers.get("origin") != console.origin:
                return PlainTextResponse("Origin refused", status_code=403)
            expected = "application/pdf" if path == "/api/score-pdf" else "application/json"
            if headers.get("content-type", "").split(";")[0].strip().lower() != expected:
                return PlainTextResponse("Unsupported content type", status_code=415)
            if not headers.get("x-qwen-console"):
                return PlainTextResponse("Missing X-Qwen-Console", status_code=403)
        if path.startswith("/api/"):
            csrf = console.sessions.get(cookie_value(headers))
            if csrf is None:
                return JSONResponse({"error": "login_required"}, status_code=401)
            if method == "POST" and not hmac.compare_digest(headers.get("x-qwen-console", "").encode(), csrf.encode()):
                return PlainTextResponse("CSRF value refused", status_code=403)
        return None


def cookie_value(headers):
    for part in headers.get("cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE:
            return value
    return None


# --- routes --------------------------------------------------------------------------------

async def index(request):
    return FileResponse(STATIC / "index.html", media_type="text/html; charset=utf-8")


async def login(request):
    console = request.app.state.console
    try:
        body = await request.json()
    except ValueError:
        body = None
    issued = console.redeem(body.get("key") if isinstance(body, dict) else None)
    if not issued:
        return JSONResponse({"error": "login_refused",
                             "hint": "The window's one-time value was used or expired. Start the console again."},
                            status_code=403)
    cookie, csrf = issued
    response = JSONResponse({"csrf": csrf})
    response.set_cookie(COOKIE, cookie, httponly=True, samesite="strict", path="/")
    return response


async def reopen(request):
    console = request.app.state.console
    if not console.open_window:
        return JSONResponse({"error": "no_window"}, status_code=503)
    with console.lock:
        if console.clock() - console.reopened < REOPEN_SECONDS:
            return JSONResponse({"error": "too_soon"}, status_code=429)
        console.reopened = console.clock()
    console.open_window(console.window_url())
    return JSONResponse({"ok": True})


async def heartbeat(request):
    return JSONResponse({"ok": True, "idle_seconds": request.app.state.console.idle_seconds})


def inference_source(console, cfg, server, running):
    """Identify a request, never infer the caller solely from GPU ownership or a queued job."""
    holder = jobs.live_holder(jobs.model_lock_path(server["base_url"]))
    return _source(console, cfg, server, running, holder)


def _source(console, cfg, server, running, holder):
    service = getattr(console, "service", None)
    if holder:
        if holder.get("kind") == "score":
            return "奏 · 画像校正" if holder.get("job_id") == "inference" else "奏 · 画像校正用に確保"
        if holder.get("job_id") == "step":
            for row in running:
                if row["task_id"] == holder.get("task_id"):
                    return "開発 · " + row["project"] + " / " + (row.get("title") or row["task_id"][:8])
        if service and holder.get("job_id") == "inference" and holder["pid"] == os.getpid():
            with service.lock:
                uid = service.active
                if uid == "console":
                    return "チャット"
                clients = service.sql("SELECT name FROM clients WHERE id=?", uid)
                if clients:
                    return "API · " + clients[0]["name"]
        return "不明"
    if server.get("gpu_owner") not in (None, "harness"):
        return "不明"
    if server["status"] == "stopped":
        return "モデル停止中"
    try:
        slots = runtime.http(cfg or console.sources.probe(), "/slots", timeout=0.6)
        if isinstance(slots, list) and slots and all(isinstance(s, dict) and s.get("is_processing") is False for s in slots):
            return "待機中"
    except (ValueError, OSError):
        pass
    return "不明"


def overview(console):
    sources = console.sources
    cfg, error = sources.config()
    server = sources.server(cfg)
    projects = sources.projects()
    rows = sources.tasks(projects)
    records = sources.records(cfg)
    running = [{key: row.get(key) for key in ("project", "title", "task_id", "status", "steps", "tier", "running_job")}
               for row in rows if row.get("running_job")]
    holder = jobs.live_holder(jobs.model_lock_path(server["base_url"]))
    scores = score_activity.snapshot(server["base_url"], holder)
    source = _source(console, cfg, server, running, holder)
    if source == "待機中" and any(job["phase"] == "shared" for job in scores):
        source = "待機中 · 奏が画像校正中"
    return data.clip({
        "inference_source": source,
        "score_jobs": scores,
        "time": console.clock(), "server": server,
        "config": {"path": str(sources.runtime_config) if sources.runtime_config else None, "error": error,
                   "loaded": bool(cfg), "example": "examples/qwen-runtime.example.toml"},
        "home": str(sources.home), "owner_file": str(sources.owner_file(cfg)),
        "webui": server["base_url"], "running": running,
        "attention": data.attention(error, server, projects, rows, records),
        "counts": {"projects": len(projects["projects"]), "tasks": len(rows)},
    })


def api_status(request):
    console = request.app.state.console
    return JSONResponse({**console.cached("status", STATUS_SECONDS, lambda: overview(console)),
                         "lifecycle": getattr(getattr(console, "service", None), "lifecycle", None),
                         "service": hasattr(console, "service")})


def api_server(request):
    console = request.app.state.console
    sources = console.sources
    cfg, error = sources.config()
    found = console.cached("find", FIND_SECONDS, lambda: sources.find_server(cfg))
    return JSONResponse(data.clip({"status": console.cached("status", STATUS_SECONDS, lambda: overview(console))["server"],
                                   "config_error": error, "find_server": found, **sources.server_detail(cfg),
                                   "speed": sources.speed(sources.projects())}))


def api_tasks(request):
    sources = request.app.state.console.sources
    return JSONResponse({"tasks": sources.tasks(sources.projects())})


def located(request):
    sources = request.app.state.console.sources
    try:
        return sources.find_task(sources.projects(), request.path_params["task_id"])
    except ValueError:
        return None, None


def api_task(request):
    project, run_dir = located(request)
    if not run_dir:
        return JSONResponse({"error": "unknown_task"}, status_code=404)
    return JSONResponse(data.task_detail(project, run_dir))


def api_task_audit(request):
    project, run_dir = located(request)
    if not run_dir:
        return JSONResponse({"error": "unknown_task"}, status_code=404)
    query = request.query_params
    try:
        n = int(query.get("n", "100"))
        names = tuple(item for item in query.get("names", "").split(",") if item) or None
        actors = tuple(item for item in query.get("actors", "").split(",") if item) or None
        events = tasks.tail_audit(run_dir / "checkpoint.audit.jsonl", n, names, actors)
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=400)
    return JSONResponse(data.clip({"task_id": run_dir.name, "events": events}, 1500))


def api_records(request):
    sources = request.app.state.console.sources
    cfg, error = sources.config()
    return JSONResponse({**sources.records(cfg), "config_error": error})


def api_projects(request):
    return JSONResponse(request.app.state.console.sources.projects())


async def api_project_config(request):
    """Edit only a registered project config; reject stale or invalid replacements."""
    try:
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"index", "config", "revision", "content"}:
            raise ValueError("invalid request")
        index, revision, content = body["index"], body["revision"], body["content"]
        rows = request.app.state.console.sources.projects()["projects"]
        if type(index) is not int or not 0 <= index < len(rows) or not isinstance(content, str) or len(content) > 65536:
            raise ValueError("invalid project or content")
        row = rows[index]
        if not row.get("config_exists") or not row.get("workspace") or body["config"] != row["config"]:
            raise ValueError("project config and workspace are required")
        path = Path(row["config"])
        if path.is_symlink():
            raise ValueError("symbolic link config is not supported")
        with request.app.state.console.lock:
            original = path.read_bytes()
            if hashlib.sha256(original).hexdigest() != revision:
                return JSONResponse({"error": "revision_conflict"}, status_code=409)
            fd, name = tempfile.mkstemp(prefix=".qwen-config-", suffix=".toml", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(content.encode("utf-8"))
                project.load(name, row["workspace"])
            finally:
                Path(name).unlink(missing_ok=True)
            atomic_write(path, content.encode("utf-8"))
        return JSONResponse({"status": "saved", "prepared": row.get("layout") == "prepared"})
    except (OSError, ValueError, KeyError, TypeError) as error:
        return JSONResponse({"error": str(error)}, status_code=400)


def api_speed(request):
    sources = request.app.state.console.sources
    return JSONResponse(sources.speed(sources.projects()))


async def not_found(request, exc):
    return JSONResponse({"error": "not_found"}, status_code=getattr(exc, "status_code", 404))


ROUTES = [
    Route("/", index),
    Route("/login", login, methods=["POST"]),
    Route("/reopen", reopen, methods=["POST"]),
    Route("/api/heartbeat", heartbeat, methods=["POST"]),
    Route("/api/status", api_status),
    Route("/api/server", api_server),
    Route("/api/tasks", api_tasks),
    Route("/api/tasks/{task_id}", api_task),
    Route("/api/tasks/{task_id}/audit", api_task_audit),
    Route("/api/records", api_records),
    Route("/api/projects", api_projects),
    Route("/api/manage", manage.endpoint, methods=["GET", "POST"]),
    Route("/api/project-config", api_project_config, methods=["POST"]),
    Route("/api/speed", api_speed),
    Mount("/static", StaticFiles(directory=STATIC)),
]


def create_app(console):
    routes = list(ROUTES)
    if hasattr(console, "service"):
        routes.append(Route("/api/control", console.service.control, methods=["POST"]))
        routes.append(Route("/api/score-pdf", console.service.score_pdf, methods=["POST"]))
    app = Starlette(routes=routes, exception_handlers={404: not_found, 405: not_found})
    app.state.console = console
    app.add_middleware(Guard, console=console)
    return app
