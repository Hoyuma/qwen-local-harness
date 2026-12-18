"""Settings written only by the signed-in operator console, never the app or MCP API."""
import json
import sys
import tempfile
import tomllib
import uuid
from pathlib import Path

import tomlkit
from starlette.responses import JSONResponse

from .. import project, runtime, scope, registry as bindings
from ..workspace import Files, atomic_write, digest


def read(path):
    if path.is_symlink():
        raise ValueError("リンク先の設定は編集できません")
    raw = path.read_bytes() if path.exists() else b""
    return tomlkit.parse(raw.decode("utf-8-sig")), digest(raw)


def save(path, revision, doc):
    if read(path)[1] != revision:
        raise ValueError("設定が変更されました。再読み込みしてください")
    data = tomlkit.dumps(doc).encode()
    tomllib.loads(data.decode())
    atomic_write(path, data)


ADVANCED = ("models", "profiles", "reconfigure", "benchmark")


def settings(console):
    sources = console.sources
    registry = sources.projects_file.absolute()
    args = ["-P", "-m", "qwen_local_harness.mcp_workspace"]
    env = {"QWEN_PROJECT_REGISTRY": str(registry), "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    cfg, _ = sources.config()
    if cfg:
        env.update(QWEN_RUNTIME_CONFIG=cfg["path"], QWEN_BASE_URL=runtime.base_url(cfg))
    command = str(Path(sys.executable).with_name("python.exe")) if sys.executable.endswith("pythonw.exe") else sys.executable
    server = dict(command=command, args=args, env=env)
    result = dict(registry_revision=read(registry)[1],
                  claude=json.dumps({"mcpServers": {"qwen_local": server}}, indent=2, ensure_ascii=False),
                  codex=tomlkit.dumps({"mcp_servers": {"qwen_local": dict(server, tool_timeout_sec=255)}}))
    policy = getattr(getattr(console, "service", None), "policy", None)
    if cfg:
        doc, _ = read(sources.runtime_config)
        result["advanced"] = tomlkit.dumps({k: doc[k] for k in ADVANCED if k in doc})
        result.update(limits=runtime.LIMITS, profiles=cfg["profiles"], models=list(cfg["models"]),
                      runtime_revision=cfg["sha256"])
        if policy:
            path = Path(policy)
            result.update(policy_revision=read(path)[1], policy=runtime.allowance(path))
    return result


def model(console, body):
    cfg, error = console.sources.config()
    if not cfg:
        raise ValueError(error)
    if body["action"] == "policy":
        path = Path(console.service.policy)
        doc, rev = read(path)
        values = project.runtime_allowance(body["values"])
        if set(values["allowed_profiles"]) - set(cfg["profiles"]):
            raise ValueError("不明なプロファイルです")
        for key, (low, high) in values["ranges"].items():
            a, b = runtime.LIMITS[key]
            if not a <= low <= high <= b:
                raise ValueError(f"{key} は {a}〜{b} の範囲です")
        if "runtime" not in doc:
            doc["runtime"] = {}
        doc["runtime"].update(values)
    else:
        path = console.sources.runtime_config
        doc, rev = read(path)
        if body["action"] == "advanced":
            updated = tomlkit.parse(body["content"])
            if set(updated) - set(ADVANCED) or not {"models", "profiles"} <= set(updated):
                raise ValueError("モデル・プロファイル・再起動・測定設定のみ指定できます")
            for key in ADVANCED:
                if key in updated:
                    doc[key] = updated[key]
                elif key in doc:
                    del doc[key]
        else:
            values = body["values"]
            if set(values) != set(runtime.TUNABLE) | {"model"}:
                raise ValueError("起動設定の項目を確認してください")
            doc["profiles"][body["name"]].update(values)
        with tempfile.TemporaryDirectory() as tmp:
            check = Path(tmp) / "runtime.toml"
            check.write_bytes(tomlkit.dumps(doc).encode())
            checked = runtime.load(check)
            if body["action"] == "advanced":
                for name, model in checked["models"].items():
                    if not all(isinstance(value, str) and value.strip() for value in model.values()):
                        raise ValueError(f"{name} のモデル指定を確認してください")
                for name in checked["profiles"]:
                    if not name or any(c in name for c in "/\\:") or ".." in name:
                        raise ValueError("不正なプロファイル名です")
                policy = getattr(console.service, "policy", None)
                if set(runtime.allowance(policy)["allowed_profiles"]) - set(checked["profiles"]):
                    raise ValueError("削除するプロファイルの起動許可を先に外してください")
    save(path, body["revision"], doc)
    return {"saved": True}


def preview(workspace, content):
    if len(content.encode()) > 65536:
        raise ValueError("設定は 64 KiB 以内です")
    with tempfile.TemporaryDirectory() as tmp:
        check = Path(tmp) / "qwen-project.toml"
        check.write_bytes(content.encode())
        project.load(check, workspace)
    doc = tomllib.loads(content)
    write = doc["write"]
    files = Files(Path(workspace))
    for path in write.get("paths", []):
        files.path(path)
    patterns = [scope.check_pattern(p) for p in write.get("patterns", [])]
    matched = scope.pattern_files(workspace, patterns, doc.get("gate", {}).get("protected", []))
    if len(matched) > write.get("max_pattern_files", scope.PATTERN_FILES):
        raise ValueError("パターンに一致するファイルが上限を超えています")
    return dict(content=content, paths=sorted(set(matched + write.get("paths", []))))


def project_fields(content, changes):
    """Change only form fields. Preserve comments, write scope, named checks and clone metadata."""
    keys = {"limits": {"max_steps", "max_task_minutes", "max_job_minutes", "no_progress_steps",
                       "self_test_runs", "self_test_timeout_seconds"},
            "agent": {"mode", "think_steps", "instructions_file"},
            "review": {"max_rejects"}, "runtime": {"allowed_profiles", "ranges"},
            "gate": {"command", "result", "timeout_seconds", "max_runs"}}
    doc = tomlkit.parse(content)
    for section, values in changes.items():
        if section == "autonomy":
            doc[section] = values
            continue
        if section not in keys or not isinstance(values, dict) or set(values) - keys[section]:
            raise ValueError("編集できない項目です")
        if section not in doc:
            doc[section] = {}
        for key, value in values.items():
            if value is None and key in ("instructions_file", "command"):
                doc[section].pop(key, None)
            else:
                doc[section][key] = value
    return tomlkit.dumps(doc)


def change(console, body):
    action = body["action"]
    if action in ("profile", "policy", "advanced"):
        return model(console, body)
    sources = console.sources
    registry = sources.projects_file.absolute()
    doc, rev = read(registry)
    snapshot = sources.projects()
    if snapshot.get("error") or snapshot["revision"] != rev:
        raise ValueError("登録簿を確認してください")
    rows = snapshot["projects"]
    if action in ("connect", "preview", "fields", "remove") and (
            type(body["index"]) is not int or not 0 <= body["index"] < len(rows)):
        raise ValueError("登録先を確認してください")
    if action == "connect":
        if rev != body["revision"]:
            raise ValueError("登録簿が変更されました")
        row = rows[body["index"]]
        workspace = Path(row["workspace"])
        if not row.get("managed") or str(workspace) != body["workspace"] or workspace.resolve() != workspace:
            raise ValueError("共通登録簿の作業先を確認してください")
        bindings.binding(registry, workspace)
        client = body["client"]
        target = workspace / {"codex": ".codex/config.toml", "claude": ".mcp.json"}[client]
        if target.parent.resolve() != target.parent or target.is_symlink():
            raise ValueError("リンクは対象外です")
        target.parent.mkdir(exist_ok=True)
        content = settings(console)[client]
        try:
            with target.open("x", encoding="utf8") as file:
                file.write(content)
        except FileExistsError:
            raise ValueError("既存の設定は上書きしません。下の接続設定と照合してください") from None
        return {"saved": True}
    if action in ("preview", "fields"):
        row = rows[body["index"]]
        if row["config_revision"] != body["revision"] or row["config"] != body["config"]:
            raise ValueError("設定が変更されました")
        if action == "fields":
            return {"content": project_fields(row["config_content"], body["changes"])}
        config = tomlkit.parse(row["config_content"])
        if set(body["values"]) != {"paths", "patterns", "max_pattern_files"}:
            raise ValueError("書き込み設定を確認してください")
        config["write"].update(body["values"])
        if "gate" not in config:
            config["gate"] = {}
        config["gate"]["protected"] = body["protected"]
        return preview(row["workspace"], tomlkit.dumps(config))
    if rev != body["revision"]:
        raise ValueError("登録簿が変更されました。再読み込みしてください")
    if action == "remove":
        del doc["project"][body["index"]]
    elif action in ("add", "import", "check"):
        name = body["name"].strip()
        if not name or len(name) > 100 or not Path(body["workspace"]).is_absolute():
            raise ValueError("名前と作業フォルダーの絶対パスを指定してください")
        workspace = Path(body["workspace"]).resolve(strict=True)
        if not workspace.is_dir() or workspace in (Path.home(), workspace.parent):
            raise ValueError("専用の作業フォルダーを指定してください")
        for path in (sources.home, registry.parent, sources.runtime_config, getattr(getattr(console, "service", None), "policy", None)):
            if path and (Path(path).resolve().is_relative_to(workspace) or workspace.is_relative_to(Path(path).resolve())):
                raise ValueError("管理設定と作業フォルダーを分けてください")
        for row in rows:
            if row["name"].casefold() == name.casefold() or (row.get("workspace") and Path(row["workspace"]).resolve() == workspace):
                raise ValueError("同じ名前または作業先が登録済みです")
            if any(row.get(k) and Path(row[k]).resolve().is_relative_to(workspace) for k in ("config", "sessions", "parent")):
                raise ValueError("ほかの管理設定と作業先を分けてください")
            if row.get("workspace"):
                other = Path(row["workspace"]).resolve()
                if workspace.is_relative_to(other) or other.is_relative_to(workspace):
                    raise ValueError("登録済みの作業範囲と重なります")
        if action == "import":
            parent = workspace.parent
            if any(row.get("parent") and Path(row["parent"]).resolve() == parent for row in rows):
                raise ValueError("この親フォルダーは登録済みです")
            if workspace.name != "repo" or not (parent / "sessions").is_dir():
                raise ValueError("既存の repo と同階層に sessions が必要です")
            if any((parent / name).resolve() != parent / name for name in ("sessions","qwen-project.toml")):
                raise ValueError("設定と記録先にはリンクを使えません")
            project.load(parent / "qwen-project.toml", workspace)
        else:
            if set(body["values"]) != {"paths", "patterns", "max_pattern_files"}:
                raise ValueError("書き込み設定を確認してください")
            content = tomlkit.dumps({"write": body["values"], "gate": {"protected": body["protected"]}})
            result = preview(workspace, content)
            if action == "check":
                return result
            parent = sources.home.resolve() / "managed" / uuid.uuid4().hex
            if parent.resolve() != parent:
                raise ValueError("管理先にリンクがあります")
            parent.mkdir(parents=True)
            try:
                path = parent / "qwen-project.toml"
                atomic_write(path, content.encode())
                project.load(path, workspace)
                (parent / "sessions").mkdir()
            except Exception:
                path.unlink(missing_ok=True)
                parent.rmdir()
                raise
        if "project" not in doc:
            doc["project"] = tomlkit.aot()
        doc["project"].append(tomlkit.item(dict(name=name, parent=str(parent), managed_workspace=str(workspace))))
    else:
        raise ValueError("unknown action")
    registry.parent.mkdir(parents=True, exist_ok=True)
    save(registry, rev, doc)
    return {"saved": True}


async def endpoint(request):
    console = request.app.state.console
    try:
        body = await request.json() if request.method == "POST" else None
        with console.lock:
            return JSONResponse(change(console, body) if body is not None else settings(console))
    except (ValueError, KeyError, TypeError, OSError, IndexError, AttributeError, tomlkit.exceptions.TOMLKitError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
