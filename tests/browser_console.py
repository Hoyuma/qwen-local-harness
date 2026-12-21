"""Run with PYTHONPATH=src and the browser extra installed.

QWEN_BROWSER=<path> uses that Chromium instead of Edge (for example on Linux)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from playwright.sync_api import sync_playwright
from test_console import write_task
from test_runtime import FAKE, PROJECT, RUNTIME, free_port

from qwen_local_harness import jobs, procs, runtime, score_activity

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
        page.set_default_timeout(8000)
        page.on("pageerror", lambda e: print(e))
        page.on("dialog", lambda d: d.accept())
        page.goto(url)
        page.get_by_text("最初のプロジェクトを登録").wait_for()
        page.get_by_role("button", name="チャット", exact=True).click()
        page.locator("#chat-input").fill("作業中の下書き")
        worker = SimpleNamespace(sources=SimpleNamespace(score_origin="kanade"))
        state = {}
        pipe = SimpleNamespace(service=worker, s=state, update=state.update)
        model_lock = jobs.model_lock_path(runtime.base_url(cfg))
        owner = dict(jobs.identity(), kind="score", job_id="dedicated")
        with score_activity.progress(pipe):
            pipe.update(stage="Audiveris で認識", page=[1, 2, 3], completed_pages=1, span=[2, 3])
            page.locator("#kanade-open").click()
            dialog = page.get_by_role("dialog", name="奏からの依頼")
            dialog.get_by_text("1 / 3", exact=True).wait_for()
            assert "実行中 1 件" in page.locator("#band-jobs").inner_text()
            assert jobs.acquire(model_lock, owner) is True
            try:
                pipe.update(stage="Qwen 画像校正", measures=16, mapped=True, unchecked=6,
                            completed_pages=3, span=[], target=[11, 12])
                dialog.get_by_text("10 / 16", exact=True).wait_for()
                assert "奏" in page.locator("#band-owner").inner_text()
                for width, height in [(390, 844), (820, 1180), (1180, 820), (1200, 800)]:
                    page.set_viewport_size(dict(width=width, height=height))
                    assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth")
            finally:
                jobs.release(model_lock, owner)
        dialog.get_by_text("現在、奏からの依頼はありません。").wait_for()
        dialog.get_by_role("button", name="閉じる").click()
        assert page.locator("#chat-input").input_value() == "作業中の下書き"
        assert "application/pdf" not in page.locator("#attachment input").get_attribute("accept")
        page.get_by_role("button", name="楽譜の打ち込み", exact=True).click()
        page.locator("#score-file").set_input_files({"name": "sample.pdf", "mimeType": "application/pdf",
                                                    "buffer": b"%PDF-test"})
        page.get_by_placeholder("全ページ / 2-4").fill("2-3")
        page.get_by_role("button", name="打ち込みを開始").wait_for()
        page.get_by_role("button", name="チャット", exact=True).click()
        assert page.locator("#chat-input").input_value() == "作業中の下書き"
        page.locator("#chat-input").fill("")
        page.get_by_role("button", name="ホーム", exact=True).click()
        page.get_by_text("最初のプロジェクトを登録").wait_for()
        for project, status in [("在庫管理", "halted"), ("帳票出力", "paused")]:
            sessions = home / project / "sessions"
            write_task(sessions, status)
            path = next(sessions.glob("*/checkpoint.json"))
            data = json.loads(path.read_bytes())
            data["objective"] = (
                "通信失敗時の再試行回数を変更" if status == "halted" else "月別の明細を出力する" * 10
            )
            if status == "paused":
                data["operator_accepted"] = True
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
        assert "月別の明細を出力する" * 10 in page.locator("tbody tr").inner_text()
        page.locator("tbody tr").click()
        page.get_by_role("button", name="アーカイブ", exact=True).wait_for()
        assert page.get_by_text("確認して再開", exact=True).count() == 0
        page.get_by_role("button", name="アーカイブ", exact=True).click()
        page.get_by_role("button", name="アーカイブ（1）", exact=True).click()
        page.locator("tbody tr").click()
        page.get_by_role("button", name="一覧に戻す", exact=True).click()
        page.get_by_text("依頼一覧", exact=True).wait_for()
        assert page.locator("input").first.input_value() == "月別"
        page.set_viewport_size({"width": 1200, "height": 850})
        page.get_by_text("モデル設定", exact=True).click()
        page.get_by_text("起動の許可と上書き範囲", exact=True).click()
        icons = page.locator(".settings table .help")
        assert len({round(icon.bounding_box()["x"]) for icon in icons.all()}) == 1
        page.set_viewport_size({"width": 390, "height": 800})
        last_help = page.locator(".manage .help:visible").last
        last_help.hover()
        tip = last_help.get_by_role("tooltip").bounding_box()
        assert tip["x"] >= 0 and tip["x"] + tip["width"] <= 390
        assert tip["y"] >= 0 and tip["y"] + tip["height"] <= 800
        page.set_viewport_size({"width": 1200, "height": 850})
        if output:
            page.locator(".settings table").first.screenshot(path=Path(output) / "model-help.png")
        page.get_by_label("batch 下限", exact=True).fill("128")
        page.get_by_text("起動ポリシーを保存", exact=True).click()
        page.get_by_text("起動の許可と上書き範囲", exact=True).locator("..").locator("input[aria-label='batch 下限'][value='128']").wait_for(state="attached")
        page.get_by_role("radio", name="long").click()
        page.get_by_text("詳細を編集（今回だけの上書き）").click()
        page.get_by_label("batch", exact=True).fill("512")
        # The preview should track edits without waiting for blur or another fetch.
        page.get_by_role("cell", name="512", exact=True).wait_for()
        page.get_by_role("radio", name="standard").click()
        page.get_by_label("変更理由").fill("browser smoke")
        page.get_by_text("いますぐ", exact=True).click()
        page.get_by_text("起動内容を確認").click()
        page.get_by_text("この内容で確定").wait_for()
        page.get_by_label("変更理由").fill("updated browser smoke")
        assert page.get_by_text("この内容で確定").count() == 0
        page.get_by_text("起動内容を確認").click()
        page.get_by_text("この内容で確定").click()
        page.get_by_text("受け付けました").wait_for()
        if output:
            page.screenshot(path=Path(output) / "settings.png", full_page=True)
        for _ in range(30):
            if runtime.health(cfg):
                break
            page.wait_for_timeout(300)
        assert runtime.health(cfg)
        page.get_by_role("button", name="プロジェクト", exact=True).click()
        page.get_by_text("＋ プロジェクトを追加", exact=True).click()
        with tempfile.TemporaryDirectory() as scratch:
            Path(scratch, "example.py").write_text("pass")
            Path(scratch, "second.py").write_text("pass")
            page.get_by_label("依頼ごとのファイル上限", exact=True).first.fill("1")
            page.get_by_label("プロジェクト名", exact=True).fill("共同作業")
            page.get_by_label("作業先の絶対パス").fill(scratch)
            page.get_by_label("許可パターン", exact=True).first.fill("*.py")
            page.get_by_text("書き込み範囲を確認", exact=True).first.click()
            page.locator("pre", has_text="example.py").first.wait_for()
            page.get_by_text("このまま登録できます", exact=False).wait_for()
            page.get_by_text("共通登録簿に追加", exact=True).click()
            page.get_by_role("heading", name="共同作業", exact=True).wait_for()
            page.get_by_text("書き込み許可を編集", exact=True).click()
            page.get_by_label("許可ファイル", exact=True).last.fill("note.md")
            page.get_by_text("書き込み範囲を確認", exact=True).last.click()
            page.get_by_text("許可を保存", exact=True).click()
            page.locator("dd", has_text="note.md").wait_for()
            page.get_by_text("プロジェクト設定を編集", exact=True).click()
            page.get_by_label("タスクの手数", exact=True).fill("42")
            page.get_by_label("batch 下限", exact=True).fill("128")
            page.get_by_label("batch 上限", exact=True).fill("256")
            page.get_by_role("checkbox", name="standard").check()
            page.get_by_text("設定を保存", exact=True).click()
            page.locator("dd", has_text="standard").wait_for()
            page.get_by_text("プロジェクト設定を編集", exact=True).click()
            assert page.get_by_label("タスクの手数", exact=True).input_value() == "42"
            assert page.get_by_label("batch 上限", exact=True).input_value() == "256"
            page.get_by_text("登録を解除", exact=True).click()
            page.get_by_role("heading", name="共同作業", exact=True).wait_for(state="detached")
            assert Path(scratch, "example.py").exists()
        page.get_by_role("button", name="チャット", exact=True).click()
        assert page.get_by_label("回答言語").input_value() == "ja"
        page.get_by_text("生成設定", exact=False).first.click()
        page.get_by_label("回答スタイル").select_option("short")
        page.set_viewport_size({"width": 2560, "height": 1440})
        assert page.locator("main").bounding_box()["width"] > 1900
        page.set_viewport_size({"width": 1200, "height": 850})
        # Render untrusted model text without executing HTML or activating unsafe links.
        result = page.evaluate("""async () => {
          const {renderMarkdown} = await import('/static/markdown.js');
          const node = renderMarkdown('# 見出し\\n\\n* **天気**: 晴れ\\n\\n[安全](https://example.com) [危険](javascript:alert(1))\\n\\n<img src=x onerror=alert(1)>');
          return {heading: node.querySelector('h1')?.textContent, strong: node.querySelector('li strong')?.textContent,
            safe: node.querySelector('a[href^="https:"]')?.rel, unsafe: node.querySelector('a[href^="javascript:"]') !== null,
            image: node.querySelector('img') !== null, text: node.textContent};
        }""")
        japanese = page.evaluate("""async () => {
          const {renderMarkdown} = await import('/static/markdown.js');
          const node = renderMarkdown('明日以降は**「厳冬」**に。強い**「大雪」**を伴う。気温は**低い**です。 `**「例」**`');
          return {strong: [...node.querySelectorAll('strong')].map(n => n.textContent),
                  text: node.textContent, code: node.querySelector('code').textContent};
        }""")
        assert japanese["strong"] == ["「厳冬」", "「大雪」", "低い"]
        assert japanese["code"] == "**「例」**"
        assert result["heading"] == "見出し" and result["strong"] == "天気"
        assert "noopener" in result["safe"] and not result["unsafe"] and not result["image"]
        assert "<img" in result["text"]
        # Each answer takes a moment (FAKE_CHAT_SECONDS): the first one can be adopted while the
        # others are still generated.
        page.get_by_placeholder("メッセージを入力").fill("候補を提案")
        page.get_by_label("生成数").select_option("5")
        page.locator("#chat-send").click()
        page.get_by_role("button", name="今の設定で送信").click()
        page.get_by_role("button", name="採用", exact=True).first.click()
        page.get_by_text("✓ 採用").wait_for()
        assert page.get_by_text("残りの生成を中止").count() == 1
        page.get_by_text("5 / 5 案を生成済み").wait_for()
        assert page.locator(".answer.chosen").count() == 1
        page.get_by_label("生成数").select_option("1")
        page.get_by_placeholder("メッセージを入力").fill("続き")
        page.locator("#chat-send").click()
        # System preference + previous pair + prompt.
        page.get_by_text("sample 4", exact=True).wait_for()
        assert page.locator(".answer.single").last.evaluate("n => getComputedStyle(n).borderTopWidth") == "0px"
        page.get_by_label("回答の表示").select_option("plain")
        assert page.locator(".answer .text").count() > 0
        page.get_by_label("回答の表示").select_option("markdown")
        assert page.locator(".answer .markdown").count() > 0
        page.locator("#chat-send", has_text="送信 ↑").wait_for()
        # A failed request gives the message back instead of locking the conversation.
        assert runtime.stop(cfg, "browser smoke", "operator")["status"] == "stopped"
        page.get_by_placeholder("メッセージを入力").fill("止まっているとき")
        page.locator("#chat-send").click()
        page.get_by_role("alert").wait_for()
        assert page.get_by_placeholder("メッセージを入力").input_value() == "止まっているとき"
        assert runtime.start(cfg, runtime.allowance(policy), "standard", {}, "browser smoke", "operator")["status"] == "started"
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
        args = json.dumps({"path": "notes.md", "old": "old", "new": "new"})
        page.get_by_placeholder("メッセージを入力").fill("TOOL edit_file " + args)
        page.locator("#chat-send").click()
        page.get_by_role("button", name="今の設定で送信").click()
        page.get_by_text("ファイルを書き換えます", exact=True).wait_for()
        assert page.get_by_placeholder("メッセージを入力").input_value() == ""
        assert "+new" in page.get_by_label("変更の差分").inner_text()
        # On another screen the question is still announced, and one click brings it back.
        page.get_by_role("button", name="ホーム", exact=True).click()
        page.locator("#approval-bar").get_by_text("確認待ち", exact=True).wait_for()
        assert page.title().startswith("（確認待ち）")
        if output:
            page.screenshot(path=Path(output) / "approval-bar.png")
        assert page.get_by_role("button", name="チャット（確認待ち 1 件）").count() == 1
        page.get_by_role("button", name="チャットで確認する　→").click()
        page.locator("#approval-bar").wait_for(state="hidden")
        if output:
            page.screenshot(path=Path(output) / "chat-approval.png", full_page=True)
        assert (work / "notes.md").read_text(encoding="utf8") == "old\n"
        page.get_by_role("button", name="許可", exact=True).click()
        page.get_by_text("done:", exact=False).first.wait_for()
        assert not page.title().startswith("（確認待ち）")
        assert (work / "notes.md").read_text(encoding="utf8") == "new\n"
        page.get_by_role("button", name="この案の変更を元に戻す").click(no_wait_after=True)
        page.wait_for_timeout(500)
        assert (work / "notes.md").read_text(encoding="utf8") == "old\n"
        page.get_by_role("button", name="＋ 新しい会話").click()
        page.get_by_role("heading", name="新しい会話").wait_for()
        page.get_by_label("生成数").select_option("2")
        page.get_by_placeholder("メッセージを入力").fill("TOOL write_file " + json.dumps({"path": "plan.md", "content": "draft"}))
        page.locator("#chat-send").click()
        page.get_by_role("button", name="今の設定で送信").click()
        page.get_by_text("2 / 2 案を生成済み").wait_for()
        assert not (work / "plan.md").exists()
        page.get_by_role("button", name="採用して反映").first.click()
        page.get_by_text("下書き 1 ファイル（反映済み）").wait_for()
        assert (work / "plan.md").read_text(encoding="utf8") == "draft"
        if output:
            page.screenshot(path=Path(output) / "chat-drafts.png", full_page=True)
        page.get_by_text("アプリ連携", exact=True).click()
        page.get_by_placeholder("アプリ名").fill("test")
        page.get_by_text("発行", exact=True).click()
        page.get_by_text("閉じる", exact=True).click()
        page.get_by_text("失効", exact=True).wait_for()
        browser.close()
        shutil.rmtree(work)
    finally:
        server.terminate()
        server.wait()
        if runtime.managed(cfg):
            runtime.stop(cfg, "test cleanup", "operator")
