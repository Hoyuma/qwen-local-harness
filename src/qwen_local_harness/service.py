"""Optional loopback gateway. Only the authenticated console can enroll clients."""

import hashlib
import json
import secrets
import socket
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import closing
from pathlib import Path

import anyio
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import chat_tools, demand, jobs, runtime, score_activity, tasks, vision
from .workspace import atomic_write
from .scores import PDF_LIMIT, Problem, Scores
from .agent import TOOL_CALL_TEXT, TOOL_MARKUP


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def response(status, code=200, **fields):
    return JSONResponse(dict(status=status, **fields), code, headers={"Cache-Control": "no-store"})


async def read(request):
    body = bytearray()
    async for part in request.stream():
        body.extend(part)
        # Four inline images (4 MiB each before base64), plus the text envelope.
        if len(body) > 26 * 1024 * 1024:
            raise ValueError
    data = json.loads(body or b"{}")
    if not isinstance(data, dict):
        raise ValueError
    return data


def context_usage(cfg, messages, tools=None):
    """Count the rendered prompt on the active model, including template overhead."""
    limit = runtime.props(cfg)["n_ctx"]
    body = {"messages": messages, "chat_template_kwargs": {"enable_thinking": False}}
    if tools:
        body["tools"] = tools
    template = runtime.http(cfg, "/apply-template", body, timeout=30)
    encoded = runtime.http(
        cfg,
        "/tokenize",
        {"content": template["prompt"], "parse_special": True, "add_special": False},
        timeout=30,
    )
    return len(encoded["tokens"]), limit


CONSOLE_WAIT = 600  # seconds the console's own chat waits for its turn
API_WAIT = 120      # seconds an app waits; a development step can take this long
API_DEFAULT_TOKENS = 4096
MAX_OUTPUT_TOKENS = 16384
GENERATION_TIMEOUT = 1500  # seconds, shorter than Tuzuri's 30-minute local timeout
TOOL_OPS = ("folders", "folder_add", "folder_remove", "tool", "changes", "apply", "discard", "revert")


def console_messages(messages):
    """Messages of a console tool conversation: text turns plus assistant tool calls and tool results."""
    if not isinstance(messages, list) or not 1 <= len(messages) <= 400:
        raise ValueError
    for m in messages:
        if not isinstance(m, dict) or m.get("role") not in ("system", "user", "assistant", "tool"):
            raise ValueError
        if m["role"] == "tool":
            if set(m) != {"role", "tool_call_id", "content"} or not all(
                isinstance(m[k], str) for k in ("tool_call_id", "content")
            ):
                raise ValueError
        elif m["role"] == "assistant" and "tool_calls" in m:
            if set(m) - {"role", "content", "tool_calls"} or not isinstance(m["tool_calls"], list):
                raise ValueError
            if m.get("content") is not None and not isinstance(m["content"], str):
                raise ValueError
            for call in m["tool_calls"]:
                function = call.get("function") if isinstance(call, dict) else None
                if (
                    not isinstance(function, dict)
                    or not isinstance(call.get("id"), str)
                    or not isinstance(function.get("name"), str)
                    or not isinstance(function.get("arguments"), str)
                ):
                    raise ValueError
        elif set(m) != {"role", "content"} or not isinstance(m["content"], (str, list)):
            raise ValueError
    if messages[-1]["role"] not in ("user", "tool"):
        raise ValueError


def reply_message(choice, allowed):
    """The assistant message to keep: reasoning removed, tool calls checked against the offered tools."""
    message = dict(choice.get("message") or {})
    content = message.get("content")
    if isinstance(content, str) and content.lstrip().startswith("<think>") and "</think>" in content:
        content = content.partition("</think>")[2].lstrip()
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments if arguments is not None else {}, ensure_ascii=False)
        calls.append({"id": str(call.get("id") or "call_" + uuid.uuid4().hex[:12]), "type": "function",
                      "function": {"name": str(function.get("name", "")), "arguments": arguments}})
    problems = []
    if len(calls) > 1:
        problems.append("multiple tool calls")
    for call in calls:
        if call["function"]["name"] not in allowed:
            problems.append("unknown tool " + call["function"]["name"])
        elif TOOL_MARKUP.search(call["function"]["arguments"]):
            problems.append("misparsed arguments")
    if isinstance(content, str) and TOOL_CALL_TEXT.search(content):
        problems.append("a tool call written as text")
    out = {"role": "assistant", "content": content if isinstance(content, str) else None}
    if calls:
        out["tool_calls"] = calls
    return out, problems


class Service:
    def __init__(self, sources, port, policy=None):
        self.sources, self.port, self.policy = sources, port, policy
        self.db = sources.home / "clients.sqlite3"
        self.lock = threading.RLock()
        self.changes = {}
        self.queue = deque()
        self.active = None
        self.abandoned = set()  # console tickets whose wait the person stopped
        self.lifecycle = None
        self.url = f"http://127.0.0.1:{port}"
        protected = [sources.home, getattr(sources, "runtime_config", None) and sources.runtime_config.parent]
        if getattr(sources, "projects_file", None):
            protected.append(sources.projects_file.parent)
        if policy:
            protected.append(Path(policy).parent)
        self.scores = Scores(self)
        self.tools = chat_tools.Tools(self.db, protected)
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, name TEXT, token TEXT UNIQUE,
              scope TEXT, rpm INTEGER);
            CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY, updated REAL, body TEXT);
            CREATE TABLE IF NOT EXISTS usage(at REAL, client TEXT, kind TEXT, status TEXT);
            """)

    def start_profile(self, profile):
        with self.lock:
            if self.lifecycle in ("starting", "stopping"):
                return
            self.lifecycle = "starting"
        try:
            cfg, _ = self.sources.config()
            allowed = runtime.allowance(self.policy)
            if not cfg or runtime.permitted(allowed, profile, {}):
                self.lifecycle = "forbidden"
                return
            result = runtime.start(cfg, allowed, profile, {}, "Desktop launch", "console")
            self.lifecycle = result["status"]
        except (OSError, ValueError, KeyError):
            self.lifecycle = "start_failed"

    def exit_app(self):
        with self.lock:
            if self.lifecycle in ("starting", "stopping") or self.scores.active or self.active or self.queue or any(
                change["status"] in ("waiting", "running") for change in self.changes.values()
            ):
                return response("busy", 409)
            cfg, _ = self.sources.config()
            if cfg and jobs.model_busy(runtime.base_url(cfg)):
                return response("busy", 409)
            self.lifecycle = "stopping"
            try:
                if cfg and runtime.managed(cfg):
                    result = runtime.stop(cfg, "Desktop exit", "console")
                    if result["status"] != "stopped":
                        self.lifecycle = result["status"]
                        return response(result["status"], 409)
                self.server.should_exit = True
                self.shutdown()
                return response("stopping")
            except Exception:
                self.lifecycle = "stop_failed"
                raise

    def start(self):
        import uvicorn

        app = Starlette(routes=[Route("/{path:path}", self.external, methods=["GET", "POST", "DELETE"])])
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, access_log=False, log_level="warning")
        )
        # On Windows SO_REUSEADDR can silently share a live listener across homes.
        # Keep API keys and requests on the same service instance.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock = socket.socket()
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(("127.0.0.1", self.port))
            except OSError as exc:
                sock.close()
                raise SystemExit(f"Cannot bind Qwen Local API port {self.port}: {exc}") from exc
        else:
            sock = self.server.config.bind_socket()
        threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True).start()

    def sql(self, query, *args):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, args)]

    def log(self, client, kind, status):
        self.sql("INSERT INTO usage VALUES (?,?,?,?)", time.time(), client, kind, status)

    async def external(self, request):
        if request.headers.get("host") != f"127.0.0.1:{self.port}" or "origin" in request.headers:
            return response("forbidden", 403)
        auth = request.headers.get("authorization", "")
        rows = (
            self.sql("SELECT * FROM clients WHERE token=?", sha(auth[7:])) if auth.startswith("Bearer ") else []
        )
        if not rows:
            return response("unauthorized", 401)
        client = rows[0]
        path = request.url.path
        scope = client["scope"]
        if (
            path.startswith("/v1/")
            and scope != "inference"
            or path.startswith("/management/")
            and (
                scope == "inference"
                or request.method != "GET"
                and not path.endswith("/preview")
                and scope != "runtime.write"
            )
        ):
            return response("forbidden", 403)
        with self.lock:
            recent = self.sql(
                "SELECT count(*) AS n FROM usage WHERE client=? AND kind='request' AND at>?",
                client["id"],
                time.time() - 60,
            )
            if recent[0]["n"] >= client["rpm"]:
                return response("rate_limited", 429)
            self.log(client["id"], "request", "received")
        try:
            body = await read(request)
            return await anyio.to_thread.run_sync(
                self.handle,
                client["id"],
                request.method,
                path,
                body,
                request.headers.get("idempotency-key", ""),
            )
        except (ValueError, KeyError, TypeError, OverflowError):
            return response("invalid_request", 422)
        except Exception:
            return response("service_unavailable", 503)

    async def score_pdf(self, request):
        """Authenticated console upload, separate from chat JSON and the public API."""
        from urllib.parse import unquote

        try:
            meta = request.headers["x-qwen-score"]
            if len(meta) > 4096:
                raise ValueError
            data = json.loads(unquote(meta))
            if not isinstance(data, dict) or data.get("action") != "start" or "url" in data:
                raise ValueError
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > PDF_LIMIT:
                    return response("too_large", 413, message="PDF は128 MiB以内で選んでください")
                raw.extend(chunk)
            data["binary"] = raw
            session = request.headers["x-qwen-console"]
            return JSONResponse(await anyio.to_thread.run_sync(self.scores.control, session, data))
        except Problem as error:
            return response("refused", 409, message=str(error))
        except (ValueError, KeyError, TypeError):
            return response("invalid_request", 422)
        except OSError:
            return response("unavailable", 503, message="楽譜を保存できません。空き容量を確認してください")

    async def control(self, request):
        try:
            data = await read(request)
            op = data.pop("op")
            if op == "score_profile":
                from .score_profile import settings
                try:
                    with self.lock:
                        return JSONResponse(settings(self.sources, data))
                except (AttributeError, ValueError, KeyError, OSError, TypeError):
                    return response("refused", 409, message="楽譜用のモデル設定を確認してください")
            if op == "score":
                try:
                    session = request.headers.get("x-qwen-console")
                    return JSONResponse(await anyio.to_thread.run_sync(self.scores.control, session, data))
                except Problem as error:
                    return response("refused", 409, message=str(error))
            if op in TOOL_OPS:
                try:
                    return JSONResponse(await anyio.to_thread.run_sync(self.tool_op, op, data))
                except (ValueError, OSError) as error:
                    return response("refused", 400, message=str(error)[:300])
            if op == "abandon":
                with self.lock:
                    if isinstance(data.get("ticket"), str) and any(t[0] == data["ticket"] for t in self.queue):
                        self.abandoned.add(data["ticket"])
                        return response("abandoned")
                return response("not_waiting")
            if op == "agent":
                cfg, _ = self.sources.config()
                if not cfg:
                    return response("runtime_unconfigured", 503)
                return await anyio.to_thread.run_sync(self.agent_step, cfg, data)
            if op in ("stop_task", "resume_task", "archive_task"):
                project, folder = self.sources.find_task(self.sources.projects(), data["task_id"])
                if not folder:
                    return response("unknown_task", 404)
                if op == "archive_task":
                    flag = folder / "ARCHIVED"
                    if data.get("archive") is False:
                        flag.unlink(missing_ok=True)
                        return response("restored")
                    if data.get("archive") is not True or tasks.running_job(folder):
                        return response("archive_refused", 409)
                    state = folder / "checkpoint.json"
                    if state.exists():
                        status = tasks.checkpoint_summary(state, folder.name)["status"]
                        if status not in ("completed", "operator_accepted", "ready_for_pr"):
                            return response("archive_refused", 409)
                    atomic_write(flag, str(time.time()).encode())
                    return response("archived")
                if op == "stop_task":
                    result = await anyio.to_thread.run_sync(
                        tasks.stop_task,
                        project["sessions"],
                        folder.name,
                        data["mode"],
                        data["reason"],
                        "console",
                        data.get("job_id"),
                    )
                    return JSONResponse(result)
                cfg, _ = self.sources.config()
                if not cfg or runtime.guarded(cfg, "console"):
                    return response("check_runtime", 409)
                endpoint = runtime.base_url(cfg)
                if project.get("base_url") and project["base_url"].rstrip("/") != endpoint:
                    return response("check_runtime", 409)
                if not await anyio.to_thread.run_sync(runtime.health, cfg):
                    return response("check_runtime", 409)
                state = folder / "checkpoint.json"
                if not state.exists():
                    return response("resume_refused", 409)
                raw = state.read_bytes()
                saved = json.loads(raw)
                if (
                    not project.get("workspace")
                    or Path(saved["workspace"]).resolve() != Path(project["workspace"]).resolve()
                    or data.get("revision") != hashlib.sha256(raw).hexdigest()
                    or not tasks.describe(folder, saved, tasks.task_jobs(folder))["can_resume"]
                    or tasks.running_job(folder)
                    or saved.get("project", {}).get("path") != project.get("config")
                ):
                    return response("resume_refused", 409)
                self.log("console", op, folder.name)
                argv = ["--resume", "--workspace", saved["workspace"], "--state", str(state), "--steps", "3"]
                job, _ = jobs.start(
                    folder,
                    "resume",
                    argv,
                    True,
                    model_url=endpoint,
                    extra={"checkpoint": str(state), "steps": 3, "steps_at_start": saved["steps"],
                           "workspace": saved["workspace"],
                           "managed_registry": str(self.sources.projects_file) if project.get("managed") else None},
                )
                return response(job["status"], job_id=job["job_id"])
            if op == "history":
                return response(
                    "ok",
                    chats=[
                        json.loads(r["body"]) for r in self.sql("SELECT body FROM chats ORDER BY updated DESC")
                    ],
                )
            if op == "save":
                chat = data["chat"]
                self.sql(
                    "INSERT OR REPLACE INTO chats VALUES(?,?,?)", chat["id"], time.time(), json.dumps(chat)
                )
                return response("saved")
            if op == "delete":
                self.sql("DELETE FROM chats WHERE id=?", data["id"])
                answers = data.get("answers", [])
                if not isinstance(answers, list) or not all(isinstance(a, str) for a in answers):
                    raise ValueError
                self.tools.discard(answers)
                return response("deleted")
            if op == "exit_app":
                return await anyio.to_thread.run_sync(self.exit_app)
            if op == "shutdown":
                with self.lock:
                    if (
                        self.scores.active
                        or self.active
                        or self.queue
                        or any(c["status"] in ("running", "waiting") for c in self.changes.values())
                    ):
                        return response("busy", 409)
                    self.server.should_exit = True
                    self.shutdown()
                    return response("stopping")
            if op == "queue":
                labels = {c["id"]: c["name"] for c in self.sql("SELECT id,name FROM clients")}
                labels["console"] = "チャット"
                cfg, _ = self.sources.config()
                url = runtime.base_url(cfg) if cfg else None
                job = jobs.live_holder(jobs.dev_lock_path(url)) if url else None
                step = jobs.live_holder(jobs.model_lock_path(url)) if url else None
                tasks_waiting = demand.queued(url) if url else []
                score = job and job.get("kind") == "score"
                score_active = step and step.get("kind") == "score"
                with self.lock:
                    return response(
                        "ok",
                        active=labels.get(self.active) or ("奏・画像校正" if score_active else None)
                        or ("開発の 1 ステップ" if step and step.get("job_id") == "step" else None),
                        waiting=([ "開発の次のステップ"] if url and jobs.live_holder(jobs.dev_wait_path(url)) else [])
                        + [labels.get(c, "失効") for _, c in self.queue] + tasks_waiting,
                        development=None if score else job and {"task_id": job.get("task_id"), "job_id": job.get("job_id")},
                    )
            if op == "list":
                with self.lock:
                    return response(
                        "ok",
                        url=self.url + "/v1",
                        model="qwen-local",
                        clients=self.sql("SELECT id,name,scope,rpm FROM clients"),
                        usage=self.sql("SELECT * FROM usage WHERE kind!='request' ORDER BY at DESC LIMIT 30"),
                        changes=[dict(v) for v in self.changes.values()],
                        active=self.active,
                        waiting=[item[1] for item in self.queue],
                    )
            if op == "issue":
                name, scope, rpm = data["name"], data["scope"], data["rpm"]
                if (
                    not isinstance(name, str)
                    or not 0 < len(name.strip()) <= 60
                    or scope not in ("inference", "runtime.read", "runtime.write")
                    or type(rpm) is not int
                    or not 1 <= rpm <= 120
                ):
                    raise ValueError
                token, uid = secrets.token_urlsafe(36), uuid.uuid4().hex
                self.sql("INSERT INTO clients VALUES(?,?,?,?,?)", uid, name, sha(token), scope, rpm)
                self.log(uid, "console.issue", scope)
                return response("issued", token=token, id=uid)
            if op == "revoke":
                self.sql("DELETE FROM clients WHERE id=?", data["id"])
                self.log(data["id"], "console.revoke", "revoked")
                return response("revoked")
            method, path = {
                "chat": ("POST", "/v1/chat/completions"),
                "runtime": ("GET", "/management/runtime"),
                "preview": ("POST", "/management/runtime/preview"),
                "change": ("POST", "/management/runtime/changes"),
                "cancel": ("DELETE", "/management/changes/" + str(data.get("id", ""))),
            }[op]
            return await anyio.to_thread.run_sync(
                self.handle, "console", method, path, data, data.pop("key", "")
            )
        except (ValueError, KeyError, TypeError, OverflowError):
            return response("invalid_request", 422)
        except Exception:
            return response("service_unavailable", 503)

    def handle(self, uid, method, path, data, key):
        if (method, path) == ("GET", "/v1/models"):
            cfg, _ = self.sources.config()
            modes = ["text"]
            try:
                if cfg and runtime.props(cfg).get("vision"):
                    modes.append("image")
            except (OSError, ValueError, KeyError):
                pass
            return response("ok", object="list", data=[{"id": "qwen-local", "object": "model", "modalities": modes}])
        if path.startswith("/management/changes/") and method in ("GET", "DELETE"):
            with self.lock:
                change = self.changes.get(path.split("/")[-1])
                if not change or uid not in ("console", change["client"]):
                    return response("not_found", 404)
                if method == "DELETE":
                    if change["status"] != "waiting":
                        return response("already_started", 409)
                    change["status"] = "cancelled"
                    self.log(uid, "cancel", "cancelled")
                return JSONResponse(change.copy())
        cfg, error = self.sources.config()
        if not cfg:
            return response("runtime_unconfigured", 503)
        if (method, path) == ("POST", "/v1/chat/completions"):
            return self.chat(cfg, uid, data)
        allowed = runtime.allowance(self.policy)
        state = runtime.managed(cfg)
        revision = sha(json.dumps([cfg["sha256"], state, allowed, runtime.owner(cfg)], sort_keys=True))
        if method == "GET" and path in ("/management/runtime", "/management/profiles"):
            profiles = runtime.profiles(cfg, allowed)
            if uid != "console":
                profiles["profiles"] = {
                    key: {k: v for k, v in value.items() if k != "extra_args"}
                    for key, value in profiles["profiles"].items()
                    if key in allowed["allowed_profiles"]
                }
                if profiles["current"]:
                    profiles["current"]["params"].pop("extra_args", None)
            return response(
                "ok",
                revision=revision,
                running=runtime.health(cfg),
                busy=bool(jobs.model_busy(runtime.base_url(cfg))),
                owner=runtime.owner(cfg),
                **profiles,
            )
        if method != "POST" or path not in ("/management/runtime/preview", "/management/runtime/changes"):
            return response("not_found", 404)
        if set(data) - {
            "profile",
            "overrides",
            "expected_revision",
            "when",
            "reason",
            "expires_in_seconds",
            "action",
        }:
            raise ValueError
        profile, overrides = data["profile"], data.get("overrides", {})
        if not isinstance(overrides, dict):
            raise ValueError
        params = runtime.resolve(cfg, profile, overrides)
        action = data.get("action", "apply")
        actor = "console" if uid == "console" else "api"
        if action not in ("apply", "stop") or action == "stop" and actor != "console":
            return response("forbidden", 403)
        if runtime.guarded(cfg, actor) or runtime.permitted(allowed, profile, overrides):
            return response("forbidden", 403)
        same = bool(state and params == state["params"] and action == "apply")
        if path.endswith("/preview"):
            return response(
                "preview",
                revision=revision,
                params={k: v for k, v in params.items() if k != "extra_args"},
                restart=bool(state and not same),
                busy=bool(jobs.model_busy(runtime.base_url(cfg))),
                rate=runtime.rate(cfg),
            )
        reason = data["reason"]
        when = data.get("when", "now")
        ttl = data.get("expires_in_seconds", 600)
        if when == "checkpoint" and uid != "console":
            return response("forbidden", 403)
        if (
            not isinstance(reason, str)
            or not 0 < len(reason.strip()) <= 200
            or not 1 <= len(key) <= 128
            or when not in ("now", "when_idle", "checkpoint")
            or type(ttl) is not int
            or not 1 <= ttl <= 3600
        ):
            raise ValueError
        fingerprint = sha(json.dumps(data, sort_keys=True))
        cid = sha(uid + ":" + key)
        with self.lock:
            if cid in self.changes:
                old = self.changes[cid]
                return (
                    JSONResponse(old.copy(), 202 if old["status"] in ("waiting", "running") else 200)
                    if old["digest"] == fingerprint
                    else response("conflict", 409)
                )
            if data["expected_revision"] != revision:
                return response("revision_conflict", 409)
            if same:
                self.changes[cid] = {
                    "status": "unchanged",
                    "id": cid,
                    "client": uid,
                    "digest": fingerprint,
                    "profile": profile,
                }
                return response("unchanged", id=cid)
            if state and action == "apply" and runtime.rate(cfg)["retry_after_seconds"]:
                return response("rate_limited", 429, **runtime.rate(cfg))
            if when == "now" and bool(jobs.model_busy(runtime.base_url(cfg))):
                return response("model_busy", 409)
            change = {
                "id": cid,
                "digest": fingerprint,
                "client": uid,
                "status": "waiting",
                "profile": profile,
                "expires": time.time() + ttl,
                "action": action,
            }
            self.changes[cid] = change
            threading.Thread(target=self.apply, args=(change, data, revision, actor), daemon=True).start()
            return JSONResponse(change.copy(), 202)

    def apply(self, change, data, revision, actor):
        uid = change["client"]
        try:
            while True:
                with self.lock:
                    if change["status"] == "cancelled":
                        return
                    if time.time() >= change["expires"]:
                        change["status"] = "expired"
                        break
                    if actor == "api" and not self.sql(
                        "SELECT id FROM clients WHERE id=? AND scope='runtime.write'", uid
                    ):
                        change["status"] = "revoked"
                        break
                    cfg, _ = self.sources.config()
                    allowed = runtime.allowance(self.policy)
                    state = runtime.managed(cfg)
                    if (
                        sha(json.dumps([cfg["sha256"], state, allowed, runtime.owner(cfg)], sort_keys=True))
                        != revision
                    ):
                        change["status"] = "revision_conflict"
                        break
                    change["status"] = "running"
                reason = uid + " " + data["reason"]
                args = (cfg, allowed, data["profile"], data.get("overrides", {}), reason, actor)
                if change["action"] == "stop":
                    result = runtime.stop(cfg, reason, actor)
                elif state:
                    result = runtime.reconfigure(*args, pause_jobs=data.get("when") == "checkpoint")
                else:
                    result = runtime.start(*args)
                with self.lock:
                    if result["status"] != "model_busy" or data.get("when") != "when_idle":
                        change.update(status=result["status"], paused_tasks=result.get("paused_tasks", []))
                        break
                    change["status"] = "waiting"
                time.sleep(1)
        except Exception:
            change["status"] = "failed"
        self.log(uid, "runtime", change["status"])

    def settings(self, data):
        settings = data.get("settings") or {}
        if (
            not isinstance(settings, dict)
            or set(settings) - {"mode", "folder", "web", "allow"}
            or settings.get("mode", "off") not in chat_tools.MODES
            or not isinstance(settings.get("web", False), bool)
            or not isinstance(settings.get("allow", []), list)
            or set(settings.get("allow", [])) - {"web", "write", "command"}
        ):
            raise ValueError("Invalid tool settings")
        if settings.get("folder"):
            self.tools.folder(settings["folder"])
        return settings

    def tool_op(self, op, data):
        tools = self.tools
        if op == "folders":
            projects = self.sources.projects()["projects"]
            known = {f["path"] for f in tools.folders()}
            suggestions = [
                {"name": p["name"], "path": str(p["workspace"])}
                for p in projects
                if p.get("workspace") and str(Path(p["workspace"]).resolve()) not in known
            ]
            return {"status": "ok", "folders": tools.folders(), "suggestions": suggestions}
        if op == "folder_add":
            return {"status": "added", "id": tools.add_folder(data["name"], data["path"])}
        if op == "folder_remove":
            tools.remove_folder(data["id"])
            return {"status": "removed"}
        if op == "discard":
            answers = data["answers"]
            if not isinstance(answers, list) or not all(isinstance(a, str) for a in answers):
                raise ValueError("answers")
            tools.discard(answers)
            return {"status": "discarded"}
        answer = data["answer"]
        if not isinstance(answer, str) or not 0 < len(answer) <= 64:
            raise ValueError("answer")
        if op == "changes":
            return {"status": "ok", "changes": tools.changes(answer)}
        if op == "apply":
            result = tools.apply(answer)
            self.log("console", "chat.apply", result["status"])
            return result
        if op == "revert":
            result = tools.revert(answer)
            self.log("console", "chat.revert", result["status"])
            return result
        # op == "tool": one call the model asked for
        settings = self.settings(data)
        drafting = data.get("draft", False) is True
        call = data["call"]
        name = call["function"]["name"]
        try:
            arguments = json.loads(call["function"]["arguments"] or "{}")
        except ValueError:
            return {"status": "error", "result": {"error": "The arguments are not valid JSON"}}
        if not isinstance(arguments, dict):
            return {"status": "error", "result": {"error": "Arguments must be a JSON object"}}
        verdict, reasons = chat_tools.decision(settings, name, arguments, drafting)
        summary = {"category": chat_tools.SPECS.get(name, ("?",))[0], "summary": chat_tools.summarize(name, arguments)}
        if verdict == "deny":
            return {"status": "denied", "reasons": reasons, **summary,
                    "result": {"error": "Not allowed in this conversation: " + "; ".join(reasons)}}
        if verdict == "ask" and data.get("approved") is not True:
            preview = tools.preview(settings, answer, drafting, name, arguments)
            return {"status": "needs_approval", "reasons": reasons, "preview": preview, **summary}
        try:
            result = tools.run(settings, answer, drafting, name, arguments)
            status = "ok"
        except (ValueError, OSError, KeyError) as error:
            result, status = {"error": str(error)[:500]}, "error"
        self.log("console", "chat.tool." + name, status)
        return {"status": status, "decision": verdict, "reasons": reasons, **summary, "result": result}

    def agent_step(self, cfg, data):
        """One model request of a console tool conversation. Tools come from the settings, not the caller."""
        if set(data) - {"messages", "settings", "max_tokens", "temperature", "final", "ticket"}:
            raise ValueError
        settings = self.settings(data)
        messages = data["messages"]
        console_messages(messages)
        has_attachment = any(isinstance(m.get("content"), list) for m in messages)
        names = [] if data.get("final") or has_attachment else chat_tools.offered(settings)
        tools = [chat_tools.tool_schema(n) for n in names]
        return self.generate(
            cfg, "console", messages, data.get("max_tokens", 1024), data.get("temperature", 0.7), tools, names,
            data.get("ticket"),
        )

    def chat(self, cfg, uid, data):
        if (
            set(data) - {"model", "messages", "stream", "max_tokens", "temperature", "response_format"}
            or data.get("model") != "qwen-local"
            or data.get("stream", False) is not False
        ):
            raise ValueError
        messages = data["messages"]
        tokens = data.get("max_tokens", API_DEFAULT_TOKENS)
        temperature = data.get("temperature", 0.7)
        response_format = data.get("response_format")
        if "response_format" in data:
            if not isinstance(response_format, dict) or set(response_format) != {"type", "json_schema"} or response_format["type"] != "json_schema":
                raise ValueError
            schema = response_format["json_schema"]
            if (not isinstance(schema, dict) or set(schema) - {"name", "schema", "strict"}
                    or not isinstance(schema.get("name"), str) or not schema["name"]
                    or not isinstance(schema.get("schema"), dict)
                    or ("strict" in schema and type(schema["strict"]) is not bool)):
                raise ValueError
        if (
            not isinstance(messages, list)
            or not 1 <= len(messages) <= 100
            or any(
                not isinstance(m, dict)
                or set(m) != {"role", "content"}
                or m["role"] not in ("system", "user", "assistant")
                or not isinstance(m["content"], (str, list))
                for m in messages
            )
            or messages[-1]["role"] != "user"
            or type(tokens) is not int
            or not 1 <= tokens <= MAX_OUTPUT_TOKENS
            or type(temperature) not in (int, float)
            or not 0 <= temperature <= 2
        ):
            raise ValueError
        return self.generate(cfg, uid, messages, tokens, temperature, response_format=response_format)

    def generate(self, cfg, uid, messages, tokens, temperature, tools=None, names=(), ticket_id=None, response_format=None, check=None):
        if (
            type(tokens) is not int
            or not 1 <= tokens <= MAX_OUTPUT_TOKENS
            or type(temperature) not in (int, float)
            or not 0 <= temperature <= 2
        ):
            raise ValueError
        if ticket_id is not None and (not isinstance(ticket_id, str) or not 0 < len(ticket_id) <= 64):
            raise ValueError
        ticket = (ticket_id or uuid.uuid4().hex, uid)
        deadline = time.monotonic() + (check() if check else CONSOLE_WAIT if uid == "console" else API_WAIT)
        url = runtime.base_url(cfg)
        me = {**jobs.identity(), "job_id": "inference"}
        if score_activity.from_kanade(self.sources):
            me["kind"] = "score"
        marker = jobs.inference_wait_path(url)
        with self.lock:
            if self.lifecycle == "stopping":
                return response("stopping", 503)
            if len(self.queue) >= 20:
                return response("queue_full", 429)
            self.queue.append(ticket)
        owner = None
        status = "timeout"
        try:
            while time.monotonic() < deadline:
                with self.lock:
                    if check:
                        check()
                    if ticket[0] in self.abandoned:
                        self.abandoned.discard(ticket[0])
                        status = "cancelled"
                        return response(status, 409)
                    if self.queue[0] == ticket:
                        # A development step waiting for the model goes first (jobs.take_turn).
                        if not jobs.live_holder(jobs.dev_wait_path(url)) and \
                                jobs.acquire(jobs.model_lock_path(url), me) is True:
                            owner = me
                            self.queue.popleft()
                            self.active = uid
                            jobs.release(marker, me)
                            break
                        if not marker.exists():
                            marker.parent.mkdir(parents=True, exist_ok=True)
                            atomic_write(marker, json.dumps({**me, "at": time.time()}).encode())
                time.sleep(0.2)
            if not owner:
                return response("model_busy", 409)
            if uid != "console" and not self.sql(
                "SELECT id FROM clients WHERE id=? AND scope='inference'", uid
            ):
                status = "revoked"
                return response(status, 403)
            if runtime.guarded(cfg, "console" if uid == "console" else "api"):
                status = "gpu_not_assigned"
                return response(status, 403)
            try:
                text_messages, images = vision.for_count(messages)
            except ValueError:
                status = "invalid_image"
                return response(status, 422)
            if images and not runtime.http(cfg, "/props").get("modalities", {}).get("vision"):
                status = "vision_unavailable"
                return response(status, 409)
            used, limit = context_usage(cfg, text_messages, tools)
            # Configured projector limit plus delimiters. Never send base64 to the tokenizer.
            used += images * (2048 + 32)
            if used + tokens > limit:
                status = "context_length_exceeded"
                return response(
                    status,
                    413,
                    prompt_tokens=used,
                    max_tokens=tokens,
                    context_limit=limit,
                    error={
                        "message": "Split the documents or select a larger context.",
                        "type": "invalid_request_error",
                        "code": status,
                    },
                )
            started = time.monotonic()
            body = {
                "messages": messages,
                "max_tokens": tokens,
                "temperature": temperature,
                "stream": False,
                "chat_template_kwargs": {"enable_thinking": False},
            }
            if tools:
                body.update(tools=tools, tool_choice="auto", parallel_tool_calls=False)
            if response_format is not None:
                body["response_format"] = response_format
            timeout = min(GENERATION_TIMEOUT, check()) if check else GENERATION_TIMEOUT
            result = runtime.http(cfg, "/v1/chat/completions", body, timeout=timeout)
            choice = result["choices"][0]
            if tools is not None:
                message, problems = reply_message(choice, names)
                if not message.get("tool_calls") and not (message["content"] or "").strip():
                    problems.append("empty answer")
                status = "invalid_reply" if problems else "completed"
                return response(
                    status,
                    elapsed=round(time.monotonic() - started, 2),
                    usage=result.get("usage", {}),
                    prompt_tokens=used,
                    context_limit=limit,
                    finish_reason=choice.get("finish_reason"),
                    message=message,
                    problems=problems,
                )
            content = choice["message"]["content"]
            if not isinstance(content, str):
                raise ValueError
            status = "completed"
            return response(
                status,
                id=ticket[0],
                object="chat.completion",
                model="qwen-local",
                created=int(time.time()),
                elapsed=round(time.monotonic() - started, 2),
                usage=result.get("usage", {}),
                choices=[
                    {
                        "index": 0,
                        "finish_reason": choice["finish_reason"],
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            )
        except (ValueError, OSError, KeyError, TypeError, IndexError):
            status = "upstream_failed"
            return response(status, 502)
        finally:
            with self.lock:
                if ticket in self.queue:
                    self.queue.remove(ticket)
                if not self.queue:
                    jobs.release(marker, me)
                if owner:
                    jobs.release(jobs.model_lock_path(url), owner)
                    self.active = None
            self.log(uid, "chat", status)
