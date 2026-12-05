# 運用ガイド

## ツール

| 目的 | 呼び出し |
|---|---|
| エンジン・モデル・コンテキストを確認 | MCP `status` |
| テキストだけの提案 | MCP `propose(task)` または `qwen_local_harness.qwen_propose` |
| 作業を開始・再開・確認 | MCP `run_workspace_task(task, steps)`、`resume_workspace_task(task_id, steps, finalize)`、`workspace_task_status(task_id)`。操作する呼び出しの既定は3ステップ |
| ファイルを扱う | Qwenの `list_files`、`read_file`、`find_text`、`create_file`、`make_directory`、`edit_file`、`ensure_final_newline`、`list_changes` |
| ファイルの検査 | Qwenの `check_file` はJSON・Python構文・SHA-256。`assert_text` と `assert_json_value` は独立条件にも指定可能 |
| 固定コマンド | Qwenの `run_reviewed_command` は `python_version` と `json_validate`。引数は定義済み項目だけ |
| Gitの確認 | `--allow-git-review` で `git_review` を有効化。状態、ステージ済み・未ステージ差分の照会 |
| 公開Issueを調べる | `--allow-public-search` で `search_public` と `read_public` を有効化。公開Playwright Python Issueの検索とヒット済み番号の取得。固定シナリオを試すMCPは `verify_research_fixture` |
| Playwright | MCP `verify_browser_fixture`。外部通信を止めた専用HTMLで表示の読み取り、ボタンクリック、動的な値の提出を試す |
| 失敗を見て修正する | MCP `verify_repair_fixture` は固定CPython算術。実プロジェクトではQwenの `request_behavior`、操作者のテスト・結果登録・再開 |
| 進行状態を記録 | Qwenの `save_progress` と `finish_task`、操作者の `--verify` と `--accept-behavior` |

未知のリポジトリは専用の作業コピーへ入れます。編集対象は `--write-path` またはMCPの `QWEN_AGENT_WRITE_PATHS` に相対パスで指定し、MCPの未指定時は読み取り専用です。CLIは `--read-only` か書き込み先を明示して使います。モデルが提案したコマンドは人が確認して、必要なテストだけを別のシェルで実行します。Playwrightの現行対象は固定フィクスチャ、検索の現行対象は指定された公開Issueです。

## 一時停止と圧縮

- `step_budget` / `time_budget` は、実行済みツールとファイルハッシュを保存した区切りです。同じroot・状態ファイルで再開します。`operator_review_required` はテスト待ちです。
- 状態照会は最後の保存内容を返し、推論を行いません。受け入れ後にファイルを手で編集した場合は `--verify` で現行ハッシュと合格を照合します。`interrupted_write` では作業コピーと監査ログを人が照合します。
- 同一チェックポイントはプロセスロックで保護します。同じ作業フォルダーは一度に一つのタスクで使ってください。CLIで別タスクを始めるときは別の作業コピーと状態ファイルを作ります。
- MCPの作業呼び出しは120秒を目安に次の保存地点まで処理し、170秒の外側の制限も持ちます。通信中の各処理が終わる時刻には幅があります。提案とフィクスチャには別の制限があります。
- `--final-compact` は目標、独立条件、進捗、ファイルハッシュ、変更、出典を残し、古い会話列を除いた前後のトークン数を比較します。削減できた時だけ採用します。詳細は監査ログを参照し、再開直後は必要なファイルを読み返します。

<a id="demo-approval"></a>
## UIデモのテスト登録

PowerShellの例です。 `$py` と `$demo` はREADMEの値、`$taskId` はMCPが返したタスクIDを使います。macOS/Linuxでは `"$py" -X utf8 …` と同じ引数で実行できます。

```powershell
$taskId = '<task_id>'
$state = Join-Path $demo "sessions/$taskId/checkpoint.json"
$base = @('-X','utf8','-m','qwen_local_harness.agent','--workspace',"$demo/workspace",'--state',$state,'--resume')

# Qwenがテストを要求する前に止まった場合のみ、差分を確認してから実行
# & $py @base --request-behavior
$verdict = & $py -X utf8 -m qwen_local_harness.setup test-demo $demo $taskId | ConvertFrom-Json
$verdict
& $py @base --behavior-result $verdict.receipt
```

デモの検査はJSONキーの集合と各値の4項目です。失敗時は通常の `resume_workspace_task` でQwenへ診断を返します。合格ならホストに `resume_workspace_task(task_id, steps=1, finalize=true)` を指示できます。CLIの場合は `& $py @base --steps 1 --finalize` です。保存内容を採用する場合は `& $py @base --verify`、Qwenの報告を待たずに操作者が採用する場合は `& $py @base --accept-behavior` を使います。

### 自分のリポジトリで使う

1. MCPの生成設定を別名で複製し、`QWEN_AGENT_WORKSPACE` と、その外の `QWEN_AGENT_SESSIONS` を指定します。必要に応じて `QWEN_AGENT_PUBLIC_SEARCH=1`、`QWEN_AGENT_GIT_REVIEW=1`、`QWEN_AGENT_INCLUDE_DIFF=1` を追加します。最後の設定は差分をMCPホストへ返します。
2. `QWEN_AGENT_WRITE_PATHS` と `QWEN_AGENT_BEHAVIOR_PATHS` はJSON配列です。ゲート対象にすべての書き込み予定ファイルと検査上重要な既存ファイルを入れます。新規ファイルをゲートに含める場合は、操作者が先に空ファイルや雛形を作成しておきます。受け入れ条件は作業コピーの外に `criteria.json` を置き、`QWEN_AGENT_CRITERIA` に指定します。
3. `request_id` と `sha256` を取得し、対象差分と対象外の変更をレビューした上で、既存のプロジェクトテストを別プロセスで実行します。結果を作業コピーの外のJSONに記録します。フィールドは `request_id`、`sha256`、整数の `passed` と `failed`、失敗メッセージの配列 `failures` です。
4. `--behavior-result` で登録します。候補が途中で変わった場合は `--refresh-behavior-request` で新しい対象ハッシュを発行し、その版を検査します。保存された旧版の合格は現行版には使えません。

## 取得するログ

状態ファイルの隣の `*.audit.jsonl` にツール名、引数、結果が残ります。`checkpoint.json` に進捗・圧縮の前後・差分のハッシュ・合否・最終状態が残ります。llama.cppの起動ログは別ログとして保存してください。クラウド側ホストでMCPを使う場合、ツールに渡した指示と返した差分はそのホストに送信されます。
