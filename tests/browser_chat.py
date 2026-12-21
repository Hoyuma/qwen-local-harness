"""Exercise tool budgets and resumable chat with PYTHONPATH=src and the browser extra installed.

QWEN_BROWSER=<path> uses that Chromium instead of Edge (for example on Linux)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright
from test_runtime import FAKE, PROJECT, RUNTIME, free_port

from qwen_local_harness import procs, runtime

os.environ["FAKE_CHAT_SECONDS"] = "0.6"
with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
    home = Path(tmp)
    os.environ["QWEN_MODEL_LOCK_DIR"] = str(home / "locks")
    os.environ["KANADE_RUNTIME"] = str(home / "qwen-runtime.toml")
    (home / "console").mkdir()
    registry = home / "console/projects.toml"
    owner = home / "gpu-owner.txt"
    owner.write_text("harness")
    config = home / "qwen-runtime.toml"
    config.write_text(
        RUNTIME.format(
            command=json.dumps([sys.executable, str(FAKE)]), port=free_port(), owner=json.dumps(str(owner))
        ).replace("[guard]", '[guard]\nactors={harness=["operator","console","api"]}')
    )
    policy = home / "policy.toml"
    policy.write_text(PROJECT)
    cfg = runtime.load(config)
    model = procs.popen([sys.executable, str(FAKE), "--port", str(cfg["port"])])
    server = procs.popen(
        [
            sys.executable,
            "-m",
            "qwen_local_harness.console",
            "--home",
            tmp,
            "--no-window",
            "--service-port",
            str(free_port()),
            "--policy",
            str(policy),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        url = server.stdout.readline().strip()
        browser = pw.chromium.launch(**({"executable_path": os.environ["QWEN_BROWSER"]}
                                        if os.environ.get("QWEN_BROWSER") else {"channel": "msedge"}))
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.set_default_timeout(18000)
        page.on("pageerror", lambda e: print(e))
        page.on("dialog", lambda d: d.accept())
        page.goto(url)
        page.get_by_text("最初のプロジェクトを登録").wait_for()
        page.get_by_role("button", name="チャット", exact=True).click()
        page.locator("#chat-input").fill("作業中の下書き")
        # Tools: register a folder, ask before writing, and keep several candidates as drafts.
        work = Path(tempfile.mkdtemp())   # outside the console's home, which cannot be registered
        (work / "notes.md").write_text("old\n", encoding="utf8")
        page.get_by_role("button", name="＋ 新しい会話").click()
        page.get_by_text("ツールと権限").click()
        page.get_by_text("フォルダーを登録・解除").click()
        page.get_by_label("フォルダーの表示名").fill("作業")
        page.get_by_label("フォルダーのパス").fill(str(work))
        page.get_by_role("button", name="登録", exact=True).click()
        page.get_by_label("フォルダー", exact=True).select_option(label="作業")
        page.get_by_text("確認して実行", exact=True).click()
        page.get_by_placeholder("メッセージを入力").fill('TOOL read_file {"path":"notes.md"}')
        page.locator("#chat-send").click()
        page.get_by_role("button", name="今の設定で送信").click()
        page.get_by_text("done:", exact=False).first.wait_for()
        page.locator("#chat-send", has_text="送信 ↑").wait_for()
        # An exhausted budget waits for a decision, persists across reload and never repeats a call.
        page.get_by_role("button", name="＋ 新しい会話").click()
        page.get_by_role("heading", name="新しい会話").wait_for()
        page.get_by_label("ツールの用途").select_option("project")
        page.get_by_text("用途別の上限を設定").click()
        limit = page.get_by_label("プロジェクト調査の上限")
        assert limit.input_value() == "64"
        limit.fill("1")
        limit.blur()
        page.get_by_text("1 案 1 回ごとに確認").wait_for()
        page.get_by_placeholder("メッセージを入力").fill('TOOL read_file {"path":"notes.md"}')
        page.locator("#chat-send").click()
        page.get_by_role("button", name="両方を有効にして送信").click()
        page.get_by_text("ここまでをまとめる").wait_for()
        assert page.title().startswith("（確認待ち）")
        assert page.locator(".progress-line").last.inner_text().startswith("ツール 1 / 1 回")
        page.reload()
        page.locator(".conversation", has_text="続行確認待ち").first.click()
        page.get_by_text("ここまでをまとめる").wait_for()
        assert page.get_by_label("ツールの用途").input_value() == "project"
        page.get_by_text("ここまでをまとめる").click()
        page.get_by_role("button", name="続きを実行", exact=False).click()
        page.get_by_text("done:", exact=False).first.wait_for()
        assert page.locator(".step").count() == 1
        page.locator("#chat-send", has_text="送信 ↑").wait_for()
        page.get_by_placeholder("メッセージを入力").fill('TOOL list_files {"path":"."}')
        page.locator("#chat-send").click()
        page.get_by_role("button", name="続ける", exact=False).click()
        page.locator("#chat-send", has_text="送信 ↑").wait_for()
        assert page.locator(".step").count() == 2
        assert not page.title().startswith("（確認待ち）")
        browser.close()
        shutil.rmtree(work)
    except Exception:
        if "page" in locals() and not page.is_closed():
            print(page.locator("body").inner_text()[-1200:])
        raise
    finally:
        server.terminate()
        server.wait()
        model.terminate()
        model.wait()
