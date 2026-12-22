"""Cross-process FIFO for development and on-demand local model clients.

Run one lease per worker process. The queue stores process identity, not input.
Existing servers are borrowed. A cold start owns only its private subprocess.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import time
import uuid

from qwen_local_harness import jobs, procs, runtime


def wait_for_slot(url, owner, stop, report, seconds):
    lock = jobs.dev_lock_path(url)
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds
    with closing(sqlite3.connect(lock.with_suffix(".queue.sqlite3"), isolation_level=None)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS waiting (id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT)")
        ticket = db.execute("INSERT INTO waiting(owner) VALUES (?)", (json.dumps(owner),)).lastrowid
        position = None
        acquired = False
        try:
            while True:
                if stop():
                    return "cancelled"
                if time.monotonic() >= deadline:
                    return "queue_timeout"
                rows = db.execute("SELECT id, owner FROM waiting WHERE id < ? ORDER BY id", (ticket,)).fetchall()
                ahead = 0
                for number, record in rows:
                    if jobs.alive(json.loads(record)):
                        ahead += 1
                    else:
                        db.execute("DELETE FROM waiting WHERE id = ?", (number,))
                if not ahead and jobs.acquire(lock, owner) is True:
                    acquired = True
                    return None
                if position != ahead + 1:
                    position = ahead + 1
                    report(position)
                time.sleep(0.25)
        finally:
            try:
                db.execute("DELETE FROM waiting WHERE id = ?", (ticket,))
            except sqlite3.Error:
                if acquired:
                    jobs.release(lock, owner)
                raise


def waiting_owners(url):
    """Internal FIFO snapshot. Never expose owner records to clients."""
    path = jobs.dev_lock_path(url).with_suffix(".queue.sqlite3")
    if not path.exists():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            rows = db.execute("SELECT owner FROM waiting ORDER BY id LIMIT 100").fetchall()
        return [item for item in (json.loads(row[0]) for row in rows)
                if isinstance(item, dict) and jobs.alive(item)]
    except (ValueError, TypeError, OverflowError, OSError, sqlite3.Error):
        return []


def queued(url):
    return ["奏・画像校正" if item.get("kind") == "score" else "開発タスク"
            for item in waiting_owners(url)]


class Unavailable(Exception):
    """Safe explanation for remote progress and local recovery."""


class VisionLease:
    def __init__(self, cfg, allowed, profile, stop, report, seconds=1800, borrow_only=False):
        self.borrow_only = borrow_only
        self.cfg, self.allowed, self.profile = cfg, allowed, profile
        self.stop, self.report, self.seconds = stop, report, seconds
        self.owner = {**jobs.identity(), "kind": "score", "since": time.time(), "job_id": uuid.uuid4().hex}
        self.url = runtime.base_url(cfg)
        self.child = self.endpoint = None
        self.slot = self.exclusive = False
        self.closed = False
        self.outcome = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _check(self):
        if self.stop():
            raise Unavailable("Qwen の依頼を取り消しました")
        if runtime.guarded(self.cfg, "console"):
            raise Unavailable("結の GPU 使用許可を確認してください")

    def acquire(self):
        if self.closed:
            raise Unavailable("Qwen の処理は終了しています")
        self._check()
        if self.endpoint:
            return self.endpoint
        try:
            self.endpoint = self._acquire()
            return self.endpoint
        except BaseException:
            self.close()
            raise

    def _acquire(self):
        if self.cfg["host"] != "127.0.0.1" or (not self.borrow_only and runtime.permitted(self.allowed, self.profile, {})):
            raise Unavailable("結のローカル接続先と起動プロファイルの許可を確認してください")
        self.report("結のタスクに追加 ・ Qwen の順番待ち")
        end = time.monotonic() + self.seconds
        status = wait_for_slot(self.url, self.owner, self.stop,
                               lambda n: self.report(f"結のタスクに追加 ・ 順番待ち {n} 番目"), self.seconds)
        if status:
            raise Unavailable("Qwen の待機を取り消しました" if status == "cancelled" else "Qwen の待機時間を超えました")
        self.slot = True
        self._check()
        # Do not let a cold start overlap a chat or an application inference.
        while jobs.acquire(jobs.model_lock_path(self.url), self.owner) is not True:
            self._check()
            if time.monotonic() >= end:
                raise Unavailable("Qwen の推論待ちが時間切れになりました")
            time.sleep(0.2)
        self.exclusive = True
        self._check()
        params = runtime.resolve(self.cfg, self.profile, {})
        self.report(f"楽譜用 {self.profile} ・ 要求 {params['ctx']} トークン")
        if runtime.health(self.cfg):
            info = runtime.props(self.cfg)
            if info.get("n_ctx") != params["ctx"]:
                raise Unavailable(f"起動中 {info.get('n_ctx')}、楽譜用 {params['ctx']}。既存モデルは維持しました。"
                                  "利用終了後に停止して再試行するか、楽譜用設定で明示的に切り替えてください")
            if not info["vision"] or not runtime.same_model(self.cfg, params, info["model"]):
                raise Unavailable("起動中のモデルが画像校正に対応していません。モデルは変更していません")
            # Service.generate takes the inference lock per request. Keep the
            # job slot to prevent runtime changes between pages.
            jobs.release(jobs.model_lock_path(self.url), self.owner)
            self.exclusive = False
            self.outcome = "起動済みの画像モデルを共用 ・ 終了後も維持"
            self.report(self.outcome)
            return self.cfg
        if self.borrow_only:
            raise Unavailable("楽譜用モデルを手動起動するか起動許可設定を確認してください")
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex((self.cfg["host"], self.cfg["port"])) == 0 or runtime.managed(self.cfg):
                raise Unavailable("既存の Qwen が起動中です。後で再試行してください")
        model = self.cfg["models"][params["model"]]
        if (not model.get("gguf") or not Path(model["gguf"]).is_file()
                or "--no-mmproj" in self.cfg["args"] + params["extra_args"]
                or not Path(self.cfg["command"][0]).is_absolute()):
            raise Unavailable("画像対応のローカル GGUF とプロファイルを確認してください")
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            private = dict(self.cfg, port=port.getsockname()[1])
        if private["port"] == self.cfg["port"]:
            raise Unavailable("専用ポートを確保できません")
        self.report("Qwen を画像校正用に起動中")
        runtime.audit(self.cfg, "demand_start", "console", "score vision", {"status": "starting"})
        # Never detach from the caller's Windows Job Object or publish a
        # temporary endpoint as the operator's managed server.
        alias = "score-" + uuid.uuid4().hex
        argv = runtime.argv(private, params) + ["--alias", alias]
        if "--offline" not in argv:
            argv.append("--offline")
        self.child = procs.popen(argv, env={**os.environ, **private["env"]},
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + private["startup_timeout"]
        while time.monotonic() < deadline:
            self._check()
            if self.child.poll() is not None:
                raise Unavailable(f"楽譜用 {self.profile} の起動失敗。空きVRAMと設定を確認し、必要なら楽譜用設定で32Kを選択してください")
            if runtime.health(private):
                info = runtime.props(private)
                if (not info["vision"] or info["model"] != alias or info["n_ctx"] != params["ctx"]
                        or self.child.poll() is not None):
                    raise Unavailable("起動した画像モデルの照合に失敗しました")
                self.report("Qwen の自動起動完了 ・ 画像校正中")
                return private
            time.sleep(0.25)
        raise Unavailable("Qwen の起動が時間切れになりました")

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            if self.child is not None:
                if self.child.poll() is None:
                    self.child.terminate()
                    try:
                        self.child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.child.kill()
                        self.child.wait(timeout=5)
                self.outcome = "奏専用の Qwen を終了しました"
                try:
                    runtime.audit(self.cfg, "demand_stop", "console", "score vision", {"status": "stopped"})
                except OSError:
                    pass
        finally:
            try:
                if self.exclusive:
                    jobs.release(jobs.model_lock_path(self.url), self.owner)
            finally:
                if self.slot:
                    jobs.release(jobs.dev_lock_path(self.url), self.owner)
