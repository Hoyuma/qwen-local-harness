"""Optional loopback gateway. Only the authenticated console can enroll clients."""

import hashlib
import json
import secrets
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

from . import jobs, runtime, tasks


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


def response(status, code=200, **fields):
    return JSONResponse(dict(status=status, **fields), code, headers={"Cache-Control": "no-store"})


async def read(request):
    body = bytearray()
    async for part in request.stream():
        body.extend(part)
        # Up to 200k characters, including JSON-escaped surrogate pairs.
        if len(body) > 3 * 1024 * 1024:
            raise ValueError
    data = json.loads(body or b"{}")
    if not isinstance(data, dict):
        raise ValueError
    return data


def context_usage(cfg, messages):
    """Count the rendered prompt on the active model, including template overhead."""
    limit = runtime.props(cfg)["n_ctx"]
    template = runtime.http(
        cfg,
        "/apply-template",
        {"messages": messages, "chat_template_kwargs": {"enable_thinking": False}},
        timeout=30,
    )
    encoded = runtime.http(
        cfg,
        "/tokenize",
        {"content": template["prompt"], "parse_special": True, "add_special": False},
        timeout=30,
    )
    return len(encoded["tokens"]), limit


class Service:
    def __init__(self, sources, port, policy=None):
        self.sources, self.port, self.policy = sources, port, policy
        self.db = sources.home / "clients.sqlite3"
        self.lock = threading.RLock()
        self.changes = {}
        self.queue = deque()
        self.active = None
        self.url = f"http://127.0.0.1:{port}"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, name TEXT, token TEXT UNIQUE,
              scope TEXT, rpm INTEGER);
            CREATE TABLE IF NOT EXISTS chats(id TEXT PRIMARY KEY, updated REAL, body TEXT);
            CREATE TABLE IF NOT EXISTS usage(at REAL, client TEXT, kind TEXT, status TEXT);
            """)

    def start(self):
        import uvicorn

        app = Starlette(routes=[Route("/{path:path}", self.external, methods=["GET", "POST", "DELETE"])])
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, access_log=False, log_level="warning")
        )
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

    async def control(self, request):
        try:
            data = await read(request)
            op = data.pop("op")
            if op in ("stop_task", "resume_task"):
                project, folder = self.sources.find_task(self.sources.projects(), data["task_id"])
                if not folder:
                    return response("unknown_task", 404)
                if op == "stop_task":
                    result = await anyio.to_thread.run_sync(
                        tasks.stop_task,
                        project["sessions"],
                        folder.name,
                        data["mode"],
                        data["reason"],
                        "console",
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
                saved = json.loads(state.read_bytes())
                if (
                    not project.get("workspace")
                    or Path(saved["workspace"]).resolve() != Path(project["workspace"]).resolve()
                    or saved.get("pending")
                    or saved.get("halted")
                    or saved.get("final")
                    or saved.get("behavior", {}).get("pending")
                    or tasks.running_job(folder)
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
                    extra={"checkpoint": str(state), "steps": 3, "steps_at_start": saved["steps"]},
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
                return response("deleted")
            if op == "shutdown":
                with self.lock:
                    if (
                        self.active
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
                with self.lock:
                    return response(
                        "ok",
                        active=labels.get(self.active),
                        waiting=[labels.get(c, "失効") for _, c in self.queue],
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
            return response(
                "ok", object="list", data=[{"id": "qwen-local", "object": "model", "modalities": ["text"]}]
            )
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
                busy=jobs.model_lock_path(runtime.base_url(cfg)).exists(),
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
                busy=jobs.model_lock_path(runtime.base_url(cfg)).exists(),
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
            if when == "now" and jobs.model_lock_path(runtime.base_url(cfg)).exists():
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

    def chat(self, cfg, uid, data):
        if (
            set(data) - {"model", "messages", "stream", "max_tokens", "temperature"}
            or data.get("model") != "qwen-local"
            or data.get("stream", False) is not False
        ):
            raise ValueError
        messages = data["messages"]
        tokens = data.get("max_tokens", 512)
        temperature = data.get("temperature", 0.7)
        if (
            not isinstance(messages, list)
            or not 1 <= len(messages) <= 100
            or any(
                not isinstance(m, dict)
                or set(m) != {"role", "content"}
                or m["role"] not in ("system", "user", "assistant")
                or not isinstance(m["content"], str)
                for m in messages
            )
            or messages[-1]["role"] != "user"
            or type(tokens) is not int
            or not 1 <= tokens <= 4096
            or type(temperature) not in (int, float)
            or not 0 <= temperature <= 2
        ):
            raise ValueError
        ticket = (uuid.uuid4().hex, uid)
        deadline = time.monotonic() + 30
        with self.lock:
            if len(self.queue) >= 20:
                return response("queue_full", 429)
            self.queue.append(ticket)
        owner = None
        status = "timeout"
        try:
            while time.monotonic() < deadline:
                with self.lock:
                    if self.queue[0] == ticket:
                        owner, _, busy = runtime.take_model_lock(cfg, False, "inference")
                        if owner:
                            self.queue.popleft()
                            self.active = uid
                            break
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
            used, limit = context_usage(cfg, messages)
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
            result = runtime.http(
                cfg,
                "/v1/chat/completions",
                {
                    "messages": messages,
                    "max_tokens": tokens,
                    "temperature": temperature,
                    "stream": False,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
                timeout=500,
            )
            choice = result["choices"][0]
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
                if owner:
                    jobs.release(jobs.model_lock_path(runtime.base_url(cfg)), owner)
                    self.active = None
            self.log(uid, "chat", status)
