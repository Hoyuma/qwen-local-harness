# Qwen Local Harness

Qwen4-35B-A3B をローカルで動かし、指定した作業フォルダーでファイル編集、検査、公開 Issue の調査、作業の中断・再開を行う Python ハーネスです。CLI から直接利用でき、Claude Code や Codex にはローカル stdio MCP サーバーとして接続できます。

Python 3.11 以上と、Qwen4 に対応した llama.cpp ビルド、Qwen4-35B-A3B の GGUF が必要です。この版の実機検証は Windows、llama.cpp b13016、unsloth の UD-IQ4_XS、16K で行いました（それ以前は b12973 と Q4_K_M）。

## 1. Qwen を起動する

ハードウェアに合った llama.cpp を用意し、GGUF の実パスを指定します。別の端末でヘルスチェックを実行し、`status: ok` を確認してください。

```sh
llama-server -m "/path/to/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf" -c 16384 -np 1 --host 127.0.0.1 --port 8081 --no-mmproj
curl http://127.0.0.1:8081/health
```

利用するバイナリで `--help` を確認してください。分割された GGUF は 1 つ目のファイルを渡すと残りも読み込みます。GPUオフロードとバッチは機種ごとに調整します（検証機の設定は [examples/qwen-runtime.example.toml](examples/qwen-runtime.example.toml) の `profiles.standard`）。Qwenが大きすぎるシステムでは、同じ35B系列内の量子化や短いコンテキストを検討してください。エンジンは `/props`、`/apply-template`、`/tokenize`、`/v1/chat/completions` を使います。loopback の別ポートを使う場合は `QWEN_BASE_URL` を設定します。

### ハーネスを介さず会話する

ブラウザーで `http://127.0.0.1:8081/` を開き、llama.cppに同梱のWeb UIが有効ならそのまま会話できます。APIでは `/v1/models` のモデルIDを `/v1/chat/completions` に渡します。ブラウザーUIの提供有無はエンジンのビルドによります。

## 2. インストールとCLI

リポジトリのルートで実行します。PowerShellではCLIを呼ぶ前に `& $py` を使います。

```powershell
python -m venv .venv
$py = (Resolve-Path '.venv/Scripts/python.exe').Path
& $py -m pip install -e .
$demo = Join-Path $PWD 'runtime/demo'
& $py -m qwen_local_harness.setup demo $demo
'Explain how to validate an inventory JSON file.' | & $py -X utf8 -m qwen_local_harness.qwen_propose -
```

```sh
python3 -m venv .venv
py="$PWD/.venv/bin/python"
"$py" -m pip install -e .
demo="$PWD/runtime/demo"
"$py" -m qwen_local_harness.setup demo "$demo"
printf '%s\n' 'Explain how to validate an inventory JSON file.' | "$py" -X utf8 -m qwen_local_harness.qwen_propose -
```

Playwrightを使う場合は同じPythonで `-m pip install -e ".[browser]"`、続けて `-m playwright install chromium` を実行します。デモ設定に `--browser-channel msedge` を付けると、インストール済みのEdgeを選べます。引数なしのデモはブラウザー機能以外でも使えます。

### ファイルを編集するCLI

```powershell
$state = Join-Path $demo 'sessions/cli-demo.json'
& $py -X utf8 -m qwen_local_harness.agent --workspace "$demo/workspace" --state $state --task "$demo/objective.txt" --criteria "$demo/criteria.json" --write-path inventory.json --steps 3 --final-compact
& $py -X utf8 -m qwen_local_harness.agent --workspace "$demo/workspace" --state $state --resume --verify
```

macOS/Linuxでも同じモジュールに同じ引数を渡せます。新規タスクには新しい状態ファイル名を使います。次のMCPデモも試す場合は、別名の新規デモを作って初期値3を揃えます。CLIの `--read-only` で書き込みを禁止できます。

## 3. Claude Code / Codex と接続する

両クライアントで `qwen-local` スキルを有効にすると、親 AI は依頼の範囲内で調査や小さな変更を任意に委任できます。[委任の判断とレビュー](docs/OPERATIONS.md#親-ai-が委任を判断する場合)を参照してください。

実案件では [操作画面の共通登録簿](docs/CONSOLE.md#共通登録簿) を使うと、Codex と Claude Code が同じ作業先・書き込み許可を参照します。更新後は起動用の Python で `python -m pip install -e .` を実行し、操作画面を再起動してください。

デモ作成で `.mcp.json` と `.codex/config.toml` が生成されます。MCPサーバーはデモ内の `workspace/` を扱い、書き込みは `inventory.json` に制限されます。

### Claude Code の対話画面

デモフォルダーで新しい対話セッションを起動します。作業フォルダーの信頼確認やプロジェクトMCPの確認が表示された場合は、デモフォルダーと `qwen_local` を確認して許可します。その後 `/mcp` を開きます。

```powershell
Set-Location $demo
claude
```

```sh
cd "$demo"
claude
```

Claude Codeを利用するには各PCで認証します。Claude Desktopでは **Code** タブで新しい **Local** セッションを作り、生成した `.mcp.json` があるデモフォルダーを開きます。Worktreeはオフにします。プロジェクトのMCPが表示されたら `qwen_local` を許可します。

`/mcp` に表示されない場合は、デモフォルダーで `claude mcp get qwen_local` を実行します。`Pending approval` なら、同じフォルダーを指定して新しい対話セッションを開き、承認画面を確認します。既存セッションが別フォルダーやWorktreeで起動している場合は、デモ本体を指定して開き直します。[Claude Code MCP](https://code.claude.com/docs/en/mcp) · [Claude Code Desktop](https://code.claude.com/docs/en/desktop)

### Codex CLI / Codexアプリ

デモフォルダーをローカルプロジェクトとして開き、Codexの信頼確認を行います。対話版の `/mcp` で `qwen_local` を確認します。既存設定への登録が必要な場合は、生成した `.codex/config.toml` の `[mcp_servers.qwen_local]` とその `.env` テーブルをユーザー設定に追加し、`codex mcp get qwen_local` で確認できます。ツール実行時間は255秒です。[Codex MCP](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)

### UIで確認する順番

1. `qwen_local` の `status` を呼び、35B・16384・`ok` を確認します。スタンドアロンと同じサーバーを参照します。
2. 次のメッセージをClaude CodeまたはCodexへ送ります。

   > qwen_local の run_workspace_task を使って inventory.json の retries を整数7に更新し、それ以外は維持してください。編集直後に request_behavior を呼ぶよう Qwen に伝え、テスト待ちになったら task_id と差分を表示して待ってください。ホスト側でファイルを書き換えたり、テストを承認したりしないでください。

3. `operator_review_required` と差分を確認します。先に `step_budget` になったら `workspace_task_status` から変更と保留を確認し、必要なら `resume_workspace_task` で同じタスクを進めます。レビュー済みの差分なら下記の `--request-behavior` で現在の候補をテスト待ちにできます。
4. [テストと承認の操作](docs/OPERATIONS.md#demo-approval) を実施します。合格結果を登録したら、ホスト側で `resume_workspace_task(task_id, steps=1, finalize=true)` を呼び、Qwenの完了報告を確認します。最後に `--verify` で実ファイルを独立検査します。
5. ブラウザー確認は `verify_browser_fixture` を明示して呼びます。公開Issue調査の確認は `verify_research_fixture` と指定します。

## 開発を再開する

- [ツール一覧・運用・承認](docs/OPERATIONS.md)
- [次のセッションへの引き継ぎ](docs/HANDOFF.md)
- [試行履歴・評価・ロードマップ](docs/VALIDATION.md)
- テストは `python -m unittest discover -s tests -v`。モデルを使う隔離試験は `python -X utf8 tests/live_smoke.py runtime/live --repeat 3`。
- 対応する最も古い Python（3.11）での合否は、PR の CI（3.11、ubuntu・macOS・Windows）を正とします。手元の Python が新しいときは、バージョンで分かれる処理（`sys.version_info` の分岐）を、`unittest.mock.patch.object(sys, "version_info", (3, 11, 9))` で差し替えて両方の側を確かめてください。

モデル、Python環境、認証、チェックポイント、機種固有の絶対パスや実行ログは各PCで管理します。公開配布時のライセンスはリポジトリ管理者が決定してください。

## 開発の見守り・ローカルチャット・アプリ連携

[起動、レビュー手順、API、実機試験と切り戻し](docs/CONSOLE.md) を参照してください。通常起動は閲覧専用です。チャット、キー発行、設定操作は明示的に常駐サービスを起動した場合に有効です。

[奏の画像校正とモデルの順番待ち](docs/score-queue.md)
