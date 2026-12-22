"""Per-runtime score preference. No chat defaults or operator policy are changed."""
import os
import time
from pathlib import Path
import tempfile

from . import runtime
from .demand import Unavailable, VisionLease


def preference(path, value=None):
    path = Path(path).with_name("score-profile.txt")
    if value is not None:
        if not isinstance(value, str) or not value or len(value) > 80 or not all(
            c.isalnum() or c in "_-" for c in value
        ):
            raise ValueError
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as handle:
            handle.write(value)
        try:
            os.replace(handle.name, path)
        finally:
            Path(handle.name).unlink(missing_ok=True)
    return os.getenv("KANADE_QWEN_PROFILE") or os.getenv("QWEN_SCORE_PROFILE") or (
        path.read_text(encoding="utf8").strip() if path.is_file() else "documents"
    )


def settings(sources, data):
    path = sources.runtime_config
    cfg, _ = sources.config()
    if not path or not cfg or set(data) - {"profile"}:
        raise ValueError
    choices = {name: profile["ctx"] for name, profile in cfg["profiles"].items()
               if "--no-mmproj" not in cfg["args"] + profile.get("extra_args", [])}
    if "profile" in data and data["profile"] not in choices:
        raise ValueError
    return {"profile": preference(path, data.get("profile")), "profiles": choices,
            "override": bool(os.getenv("KANADE_QWEN_PROFILE") or os.getenv("QWEN_SCORE_PROFILE"))}


def require_profile(path, cfg, profile):
    explicit = os.getenv("KANADE_QWEN_PROFILE") or os.getenv("QWEN_SCORE_PROFILE") or (
        Path(path).with_name("score-profile.txt").is_file()
    )
    params = runtime.resolve(cfg, profile, {})
    if not explicit and params["ctx"] != 65536:
        raise Unavailable("既定の楽譜用 documents は画像対応 65536 が必要です。楽譜設定で選択してください")
    if "--no-mmproj" in cfg["args"] + params["extra_args"]:
        raise Unavailable("画像対応の楽譜プロファイルを選択してください")


def verify(cfg, profile, active):
    expected = runtime.resolve(cfg, profile, {})
    info = runtime.props(active)
    if not info["vision"] or info.get("n_ctx") != expected["ctx"]:
        raise Unavailable(f"楽譜用 {profile} は {expected['ctx']} 必要です。実際 {info.get('n_ctx')}。"
                          "画像対応の指定プロファイルで起動し直すか楽譜設定を変更してください")
    if active is cfg and not runtime.same_model(cfg, expected, info["model"]):
        raise Unavailable("楽譜用と異なるモデルが起動中です。終了せずに保留しました")
    return dict(active, _score_ctx=expected["ctx"])


class ScoreSession:
    """One lazy lease per console operation, never mutate the shared Service."""
    def __init__(self, service, cancelled, update):
        self.service, self.cancelled, self.update = service, cancelled, update
        self.sources = self
        self.lease = self.active = None
        self.attempted = False
        self.error = None
        self.private = None
        self.deadline = float("inf")

    def generate(self, *args, **kwargs):
        if self.private is not None:
            return self.private.generate(*args, **kwargs)
        return self.service.generate(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.service, name)

    def __enter__(self):
        if not getattr(self.service.sources, "runtime_config", None):
            return self.service
        return self

    def __exit__(self, *args):
        if self.lease:
            self.lease.close()
        if self.error and not self.cancelled.is_set():
            self.update(reason=self.error)

    def config(self):
        if self.attempted:
            return self.active, self.error
        self.attempted = True
        try:
            path = Path(self.service.sources.runtime_config)
            cfg, _ = self.service.sources.config()
            profile = preference(path)
            if not cfg or cfg["host"] != "127.0.0.1" or profile not in cfg["profiles"]:
                raise Unavailable("楽譜用の画像対応プロファイルとローカル設定を確認してください")
            require_profile(path, cfg, profile)
            policy = self.service.policy
            self.lease = VisionLease(cfg, runtime.allowance(policy), profile,
                                     lambda: self.cancelled.is_set() or time.monotonic() >= self.deadline,
                                     lambda stage: self.update(stage=stage),
                                     seconds=max(0, min(1800, self.deadline - time.monotonic())),
                                     borrow_only=not policy)
            active = self.lease.acquire()
            if self.lease.child is not None:
                # The public queue may be blocked waiting on our exclusive lock.
                # A private endpoint must not queue behind its own lock.
                import copy
                from collections import deque
                self.private = copy.copy(self.service)
                self.private.queue = deque()
                self.private.abandoned = set()
                self.private.active = None
            self.active = verify(cfg, profile, active)
        except Unavailable as exc:
            self.error = str(exc)
        except (OSError, ValueError, KeyError, TypeError):
            self.error = "楽譜の画像校正を保留。モデル設定と空きVRAMを確認してください"
        return self.active, self.error
