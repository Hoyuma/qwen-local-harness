"""Operator-owned MCP bindings. Only an exact, unique launch directory can select a project."""
import os
import tomllib
from pathlib import Path

from . import project


def binding(registry, directory):
    registry = Path(registry).resolve(strict=True)
    directory = Path(directory).resolve(strict=True)
    entries = tomllib.loads(registry.read_text("utf-8-sig")).get("project", [])
    matches = [e for e in entries if e.get("managed_workspace") and
               Path(e["managed_workspace"]) == directory]
    if len(matches) != 1:
        raise ValueError("操作画面で作業フォルダーを一意に登録し、その直下から再接続してください")
    entry = matches[0]
    parent = Path(entry["parent"]).resolve(strict=True)
    config = parent / "qwen-project.toml"
    sessions = parent / "sessions"
    if (not directory.is_dir() or not sessions.is_dir() or registry.is_relative_to(directory)
            or parent.is_relative_to(directory) or config.resolve(strict=True) != config
            or sessions.resolve() != sessions or directory.is_relative_to(sessions)):
        raise ValueError("プロジェクトの隔離設定を確認してください")
    project.load(config, directory)
    return dict(QWEN_AGENT_WORKSPACE=str(directory), QWEN_AGENT_SESSIONS=str(sessions),
                QWEN_PROJECT_CONFIG=str(config))


def check_binding():
    if path := os.getenv("QWEN_PROJECT_REGISTRY"):
        expected = binding(path, Path.cwd())
        if any(os.getenv(k) != v for k, v in expected.items()):
            raise ValueError("登録先が変更されました。MCP に再接続してください")
