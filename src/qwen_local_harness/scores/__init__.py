"""Authenticated console-only score jobs. No autonomous recovery or desktop relaunch."""

import base64
import copy
import hashlib
import json
import re
import shutil
import threading
import time
import unicodedata
import uuid

from ..workspace import atomic_write
from . import adapters, alignment, directed, music, pipeline, review
from .music import Problem, require


def intent(value):
    if not isinstance(value, str) or len(value) > 100:
        return False
    text = re.sub(r"\s", "", unicodedata.normalize("NFKC", value)).lower()
    return bool(
        re.fullmatch(
            r"(?:この)?(?:楽譜を)?(?:musescoreに)?(?:打ち込|打ちこ|うちこ)んで(?:ください)?[!。?、.]*",
            text,
        )
    )


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


PDF_LIMIT = 128 << 20


def signature(kind, pages):
    return hashlib.sha256(kind.encode() + b":" + pages.encode() + b":")


def upload(data):
    if "binary" in data:
        raw = data["binary"]
        kind = "pdf"
        require(
            isinstance(raw, bytearray) and len(raw) <= PDF_LIMIT and raw.startswith(b"%PDF-"),
            "PDF の形式または容量を確認してください",
        )
    else:
        url = data.get("url")
        require(
            isinstance(url, str) and len(url) < 25 << 20,
            "楽譜を1点添付してください（18 MiB まで）",
        )
        match = re.match("data:(?:image/(png|jpeg)|application/(pdf));base64,", url)
        require(match, "PDF・PNG・JPEG を添付してください")
        raw = base64.b64decode(url[match.end() :], validate=True)
        kind = match[1] or match[2]
        require(
            0 < len(raw) <= 18 << 20
            and raw.startswith({"pdf": b"%PDF-", "png": b"\x89PNG\r\n\x1a\n", "jpeg": b"\xff\xd8\xff"}[kind]),
            "形式とサイズを確認してください（18 MiB まで）",
        )
    pages = data.get("pages", "")
    require(
        isinstance(pages, str)
        and re.fullmatch(r"(?:[1-9]\d{0,3}(?:-[1-9]\d{0,3})?)?", pages)
        and (not pages or kind == "pdf"),
        "PDF の範囲は 2 または 1-3 の形式で指定してください",
    )
    return kind, raw, pages


class Scores:
    def __init__(self, service):
        self.service = service
        self.root = service.sources.home.resolve() / ".scores"
        self.lock = threading.RLock()
        self.active = {}
        self.epoch = uuid.uuid4().hex

    def save(self, state):
        state["serial"] += 1
        path = adapters.safe(self.root / state["job"] / "job.json")
        atomic_write(path, json.dumps(state, ensure_ascii=False).encode())

    def read(self, job):
        path = adapters.safe(self.root / job / "job.json")
        require(path.is_file(), "楽譜データがありません")
        s = pipeline.read_json(path)
        require(s["job"] == job)
        if s["busy"] and job not in self.active:
            s.update(
                busy=False,
                stage="中断",
                reason="前回のサービスが停止しました。自動再実行はしません",
            )
            self.save(s)
        return s

    def purge(self):
        if not self.root.exists():
            return
        for child in adapters.safe(self.root).iterdir():
            if not re.fullmatch("[a-f0-9]{32}", child.name) or child.name in self.active:
                continue
            try:
                s = self.read(child.name)
                if time.time() - s["created"] > (86400 if s["temporary"] else 30 * 86400):
                    shutil.rmtree(adapters.safe(child))
            except (ValueError, KeyError, OSError):
                continue

    def library(self, owner):
        """Only independent jobs. Old chat cards retain their own restore check."""
        rows = []
        with self.lock:
            if self.root.exists():
                for child in adapters.safe(self.root).iterdir():
                    if not re.fullmatch("[a-f0-9]{32}", child.name):
                        continue
                    try:
                        s = self.read(child.name)
                        if (
                            not s.get("standalone")
                            or s["temporary"]
                            and (s["owner"] != owner or s["epoch"] != self.epoch)
                        ):
                            continue
                        rows.append(
                            {
                                "job": s["job"],
                                "created": s["created"],
                                "temporary": s["temporary"],
                                "title": s["metadata"].get("title", "")[:100],
                                "stage": s["stage"],
                            }
                        )
                    except (ValueError, KeyError, OSError):
                        continue
        return {"jobs": sorted(rows, key=lambda r: r["created"], reverse=True)}

    def control(self, session, data):
        require(
            session and data.get("mode") in ("ask", "full"),
            "楽譜の保存と起動には「ツールと権限」で「確認して実行」を選択してください",
        )
        op = data["action"]
        if op == "diagnose":
            return adapters.diagnose()
        if op == "library":
            require(isinstance(data.get("tab"), str) and re.fullmatch("[0-9a-f]{32}", data["tab"]))
            return self.library(digest((session + "|" + data["tab"]).encode()))
        for k in ("chat", "tab", "job"):
            require(isinstance(data[k], str) and re.fullmatch("[0-9a-f]{32}", data[k]))
        job = data["job"]
        temporary = data["temporary"]
        require(type(temporary) is bool)
        owner = digest((session + "|" + data["tab"]).encode())
        standalone = data.get("standalone") is True
        if standalone:
            require(data["chat"] == job and data["mode"] == "ask")
            require(op != "start" or data.get("button") is True)
        if op == "start":
            require(
                intent(data.get("prompt")) or data.get("button") is True,
                "楽譜として打ち込む場合は明示してください",
            )
            kind, raw, pages = upload(data)
            value = signature(kind, pages)
            value.update(raw)
            fingerprint = value.hexdigest()
        with self.lock:
            base = adapters.safe(self.root / job)
            require(
                not adapters.safe(self.root / ("deleted-" + job)).exists(),
                "削除した送信です。添付し直してください",
            )
            if op == "start" and not base.exists():
                require(not self.active, "別の楽譜を処理中です")
                require(
                    not any((p / ".git").exists() for p in self.root.parents),
                    "Git の外にコンソールホームを指定してください",
                )
                choices = data.get("choices", {})
                require(
                    isinstance(choices, dict)
                    and set(choices) <= {"audiveris", "musescore"}
                    and all(re.fullmatch("[0-9a-f]{16}", v) for v in choices.values())
                )
                self.purge()
                base.mkdir(parents=True, mode=0o700)
                (base / "original").write_bytes(raw)
                s = {
                    "job": job,
                    "standalone": standalone,
                    "chat": data["chat"],
                    "owner": owner,
                    "epoch": self.epoch,
                    "session": digest(session.encode()),
                    "temporary": temporary,
                    "mode": data["mode"],
                    "created": time.time(),
                    "serial": 0,
                    "attempt": 0,
                    "kind": kind,
                    "choices": choices,
                    "fingerprint": fingerprint,
                    "pages": pages,
                }
                return self.start(s, base)
            s = self.read(job)
            require(
                bool(s.get("standalone")) == standalone
                and (s["chat"], s["mode"], s["temporary"]) == (data["chat"], data["mode"], temporary),
                "会話または権限が異なります",
            )
            if (
                op == "restore"
                and not temporary
                and (
                    s["epoch"] != self.epoch
                    or (s.get("session") != digest(session.encode()) and not s["busy"])
                )
            ):
                if not standalone:
                    saved = self.service.sql(
                        "SELECT body FROM chats WHERE id IN (?,?)",
                        data["chat"],
                        str(uuid.UUID(data["chat"])),
                    )
                    require(
                        saved and any(t.get("score") == job for t in json.loads(saved[0]["body"])["turns"])
                    )
                s.update(owner=owner, epoch=self.epoch, session=digest(session.encode()))
                self.save(s)
                return self.public(s)
            require(
                s["owner"] == owner and s["epoch"] == self.epoch,
                "このタブでは操作できません",
            )
            folder = adapters.safe(base / str(s["attempt"]))
            if op == "start":
                require(
                    s["fingerprint"] == fingerprint,
                    "同じ送信 ID に異なる添付または範囲があります",
                )
            elif op == "cancel":
                require(
                    s["stage"] not in ("起動要求済み", "完了", "確認待ち"),
                    "起動要求後は取り消せません",
                )
                require(
                    s["busy"]
                    and data.get("attempt") == s["attempt"]
                    and data.get("operation") == s["operation"]
                )
                self.active[job].set()
            elif op != "status":
                require(
                    not s["busy"] and data.get("serial") == s["serial"] and data.get("best") == s["best"],
                    "処理中または古い版です。再読み込みしてください",
                )
                if op == "delete":
                    (self.root / ("deleted-" + job)).touch(exist_ok=False)
                    shutil.rmtree(base)
                    return {"deleted": True}
                if op == "retry":
                    require(s["stage"] in ("失敗", "中断") and not s["best"] and not self.active)
                    with adapters.safe(base / "original").open("rb") as saved:
                        value = hashlib.file_digest(saved, lambda: signature(s["kind"], s["pages"]))
                    require(
                        value.hexdigest() == s["fingerprint"],
                        "保存された原譜が変わっています",
                    )
                    return self.start(s, base)
                require(s["best"], "利用できる版がありません")
                if op in ("overlay", "overlay_save", "overlay_export"):
                    require(s["mapped"], "原譜との位置対応を確認できません")
                    return alignment.control(folder, s, data)
                if op == "preview":
                    rev = s["best"]
                    if data.get("candidate") is True:
                        report = s.get("focus")
                        require(
                            report
                            and report.get("rev")
                            and report["base"] == rev
                            and data["index"] in [r["index"] for r in report["changes"]],
                            "指定範囲の候補がありません",
                        )
                        rev = report["rev"]
                    return pipeline.preview(folder, rev, data["index"], s["mapped"])
                if op in ("focus_plan", "focus", "focus_accept", "focus_discard"):
                    require(s["mapped"], "原譜との位置対応を確認できません")
                    if op == "focus_plan":
                        return directed.plan(data["text"], music.inspect(pipeline.score(folder / s["best"])))
                    if op == "focus":
                        item = directed.selection(data, s["measures"])
                        return self.run(s, folder, op, item)
                    require(s.get("focus") and s["focus"]["base"] == s["best"], "指定範囲の候補がありません")
                    if op == "focus_accept":
                        require(s["focus"].get("rev"))
                        return self.run(s, folder, op)
                    s.update(
                        focus=None,
                        reason="指定範囲の確認を終了しました",
                        stage="確認待ち" if s["holds"] or s.get("unchecked") else "完了",
                    )
                    self.save(s)
                    return self.public(s)
                if op == "correct":
                    bars = music.inspect(pipeline.score(folder / s["best"]))
                    i, p = review.correction(data["text"], bars, s["best"])
                    s["holds"].insert(0, {"index": i, "reason": "本人の修正候補", "proposal": p})
                    s["stage"] = "確認待ち"
                    self.save(s)
                elif op in ("keep", "defer", "apply"):
                    index = data["item"]
                    require(type(index) is int and 0 <= index < len(s["holds"]))
                    item = s["holds"][index]
                    if op == "apply":
                        require("proposal" in item and item["proposal"]["revision"] == s["best"])
                        return self.run(s, folder, op, item)
                    if op == "keep":
                        s["holds"].pop(index)
                    else:
                        item["deferred"] = True
                    s["stage"] = "確認待ち" if s["holds"] or s.get("unchecked") else "完了"
                    self.save(s)
                elif op in ("undo", "open", "initial", "resume", "recheck"):
                    if op == "recheck":
                        require(s["mapped"], "原譜との位置対応を確認できません")
                    if op == "resume":
                        require(s["mapped"] and (s["unchecked"] or s["stage"] in ("失敗", "中断")))
                    require(op != "undo" or s["history"])
                    return self.run(s, folder, op)
                else:
                    raise Problem("楽譜操作を確認してください")
            return self.public(s, compact=op == "status" and data.get("compact") is True)

    def public(self, s, *, compact=False):
        keys = "completed_pages span elapsed job busy serial stage reason best initial opened page measures target vision calls checked unchecked holds rejected attempt operation mapped"
        result = {key: s.get(key) for key in keys.split()}
        result["metadata"] = s.get("metadata", {})
        result["layout"] = s.get("layout")
        result["focused"] = s.get("focused", [])
        result["skipped"] = s.get("skipped", [])
        result["review_measures"] = len({h["index"] for h in s["holds"] if "index" in h and h.get("scope") != "score"})
        if not s["busy"]:
            if previous := s.get("previous_review"):
                result["previous_review"] = {
                    "best": previous["best"],
                    "holds": [
                        {key: h[key] for key in ("index", "reason", "scope") if key in h}
                        for h in previous["holds"]
                    ],
                }
            if s.get("focus") and s["focus"]["base"] == s["best"]:
                result["focus"] = {k: s["focus"][k] for k in ("start", "end", "messages", "changes")}
            result["directed"] = [
                {"index": int(i), "marks": labels}
                for h in s["history"]
                for i, labels in h["proposal"].get("directed", {}).items()
            ]
            result["changes"] = [
                {"index": h["index"], "marks": h["proposal"].get("marks", [])}
                for h in s["history"]
                if "marks" in h["proposal"]
            ] + [
                {"index": int(i), "marks": labels}
                for h in s["history"]
                for i, labels in h["proposal"].get("recovered", {}).items()
            ]
        if s["busy"] and s.get("started_at"):
            result["elapsed"] = round(max(s["elapsed"], time.time() - s["started_at"]), 1)
        if compact and s["busy"]:
            result["hold_count"] = len(result.pop("holds"))
            result["rejected_count"] = len(result.pop("rejected"))
            result.pop("checked")
        result["accepted"] = len(s["history"])
        result["automatic"] = sum(not h["manual"] for h in s["history"])
        return copy.deepcopy(result)

    def start(self, s, base):
        s.update(
            attempt=s["attempt"] + 1,
            elapsed=0,
            best=None,
            initial=None,
            opened=None,
            history=[],
            previous_review=None,
            layout=None,
            focused=[],
            skipped=[],
            focus=None,
            holds=[],
            rejected=[],
            pending=[],
            tried=0,
            metadata={},
            notes_audited=False,
            header_done=False,
            survey_rev=None,
            completed_pages=0,
            span=[],
            page=[],
            measures=0,
            target=[],
            calls=0,
            checked=[],
            unchecked=0,
            vision="",
            mapped=False,
        )
        folder = base / str(s["attempt"])
        folder.mkdir()
        shutil.copyfile(adapters.safe(base / "original"), folder / "input")
        return self.run(s, folder, "start")

    def run(self, s, folder, op, item=None):
        require(not self.active, "別の楽譜を処理中です")
        job = s["job"]
        require(self.service.lifecycle != "stopping", "サービスを停止中です")
        cancelled = threading.Event()
        timed = op in ("start", "resume", "recheck", "focus")
        previous = s["elapsed"]
        s.update(
            started_at=time.time() - previous if timed else None,
            stage="受領",
            busy=True,
            reason="",
            operation=uuid.uuid4().hex,
        )
        self.save(s)
        self.active[job] = cancelled

        def update(**fields):
            with self.lock:
                require(not cancelled.is_set(), "キャンセルしました")
                s.update(fields)
                if timed:
                    s["elapsed"] = round(previous + time.monotonic() - started, 1)
                self.save(s)

        def worker():
            session = None
            try:
                from ..score_profile import ScoreSession
                session = ScoreSession(self.service, cancelled, update)
                with session as service:
                    pipeline.Pipeline(service, folder, s, update, cancelled, self.lock).work(op, item)
            except Exception as error:  # noqa: BLE001 - native decoders must fail closed without leaking paths
                with self.lock:
                    s.update(
                        stage="中断" if cancelled.is_set() else "失敗",
                        reason=(session.error if session and session.error and not cancelled.is_set()
                                else str(error) if isinstance(error, Problem)
                                else s["stage"] + "で処理できませんでした"),
                    )
            finally:
                with self.lock:
                    self.active.pop(job, None)
                    s.update(busy=False)
                    if timed:
                        s["elapsed"] = round(previous + time.monotonic() - started, 1)
                    self.save(s)

        started = time.monotonic()
        threading.Thread(target=worker, daemon=True, name="score-conversion").start()
        return self.public(s)
