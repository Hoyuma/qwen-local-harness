"""Run with PYTHONPATH=src and the browser extra installed."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright
from test_console import write_task
from test_runtime import FAKE, PROJECT, RUNTIME, free_port

from qwen_local_harness import procs, runtime

with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
    home = Path(tmp)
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
        browser = pw.chromium.launch(channel="msedge")
        page = browser.new_page(viewport={"width": 1200, "height": 800})
        page.set_default_timeout(8000)
        page.on("pageerror", lambda e: print(e))
        page.goto(url)
        page.get_by_text("最初のプロジェクトを登録").wait_for()
        for project, status in [("在庫管理", "halted"), ("帳票出力", "paused")]:
            sessions = home / project / "sessions"
            write_task(sessions, status)
            path = next(sessions.glob("*/checkpoint.json"))
            data = json.loads(path.read_bytes())
            data["objective"] = (
                "通信失敗時の再試行回数を変更" if status == "halted" else "月別の明細を出力する" * 10
            )
            path.write_text(json.dumps(data), encoding="utf8")
            with registry.open("a", encoding="utf8") as f:
                f.write(f'[[project]]\nname="{project}"\nparent={json.dumps(str(sessions.parent))}\n')
        page.reload()
        page.get_by_text("詳細を確認").first.wait_for()
        if output := os.environ.get("QWEN_SCREENSHOT_DIR"):
            page.screenshot(path=Path(output) / "home.png", full_page=True)
        page.get_by_text("詳細を確認").first.click()
        page.get_by_text("監査ログの末尾", exact=True).click()
        if output:
            page.screenshot(path=Path(output) / "development.png", full_page=True)
        page.locator("input").first.fill("35")
        page.context.set_offline(True)
        page.locator("#error").wait_for()
        page.context.set_offline(False)
        page.get_by_text("再取得", exact=True).click()
        page.locator("#error").wait_for(state="hidden")
        page.set_viewport_size({"width": 390, "height": 800})
        page.get_by_text("← 開発一覧").click()
        page.get_by_placeholder("依頼・プロジェクトを検索").fill("月別")
        page.locator("tbody tr").click()
        page.get_by_text("← 開発一覧").click()
        assert page.locator("input").first.input_value() == "月別"
        page.set_viewport_size({"width": 1200, "height": 850})
        page.get_by_text("モデル設定", exact=True).click()
        page.get_by_placeholder("変更理由").fill("browser smoke")
        page.get_by_text("起動・変更を確認").click()
        page.get_by_text("この内容で確定").click()
        page.get_by_text("waiting", exact=True).first.wait_for()
        for _ in range(30):
            if runtime.health(cfg):
                break
            page.wait_for_timeout(300)
        assert runtime.health(cfg)
        page.get_by_text("チャット", exact=True).click()
        page.get_by_placeholder("メッセージを入力").fill("候補を提案")
        page.get_by_label("生成数").select_option("5")
        page.get_by_text("送信", exact=True).click()
        page.get_by_text("採用", exact=True).nth(4).click()
        page.get_by_placeholder("メッセージを入力").fill("続き")
        page.get_by_text("送信", exact=True).click()
        page.get_by_text("sample 3", exact=True).wait_for()
        page.get_by_text("アプリ連携", exact=True).click()
        page.get_by_placeholder("アプリ名").fill("test")
        page.get_by_text("発行", exact=True).click()
        page.get_by_text("閉じる", exact=True).click()
        page.get_by_text("失効", exact=True).wait_for()
        browser.close()
    finally:
        server.terminate()
        server.wait()
        if runtime.managed(cfg):
            runtime.stop(cfg, "test cleanup", "operator")
