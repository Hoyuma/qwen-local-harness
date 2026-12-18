# 運用ガイド

## 親 AI が委任を判断する場合

Codex と Claude Code は `qwen-local` スキルを利用して、依頼内の独立した調査や小さな変更を Qwen に任せられます。使うかどうかは親が判断します。利用者が「委任なし」「調査だけ」と指定した場合はその範囲を守ります。

| 場所 | 役割 |
|---|---|
| AGENTS.md と、それを参照する CLAUDE.md | 親に共通の判断基準とレビュー責任 |
| 両クライアントの qwen-local スキル | 委任前の照合、ツール選択、待機、結果の検証 |
| 操作画面の登録簿 | 作業先直下に対応する設定とセッションの選択 |
| qwen-project.toml | 書き込み範囲、保護対象、テスト、実行上限とモデル起動許可 |

1. 新規委任時は `status` と `project_context` を確認します。共通登録なら `managed=true` です。実際の作業先、設定パス・SHA-256、許可・保護対象を照合します。対象不明や未接続なら親が作業を継続します。自動で別の作業先や設定を作りません。
2. 調査には `consult` で必要なファイルだけを指定します。匿名化した一般的な検討には `propose` を使えます。秘密や個人データを渡さず、外部検索の有効な環境で無断の外部通信を起こさないようにします。
3. 編集の依頼があり、許可された既存・新規ファイルに限定できる場合は `run_workspace_task` の `write_paths` で絞ります。`autonomy` はテストとレビューの進め方です。手動なら `review_parent` を省きます。自動なら段階レビューを使い、親が差分と検証結果を確認します。自動委任による権限追加や承認の省略はありません。
4. 結果は親が元ファイルと照合します。設定、対象、ハッシュが変わった場合は古いテスト結果やレビューを使い回しません。利用者には委任した範囲と親の確認結果を伝えます。

## ツール

| 目的 | 呼び出し |
|---|---|
| エンジン・モデル・コンテキストを確認 | MCP `status` |
| テキストだけの提案 | MCP `propose(task)` または `qwen_local_harness.qwen_propose` |
| 指定ファイルを使った相談 | MCP `consult(question, paths)`。作業コピー内のテキスト最大8件、合計16000文字。ファイル名と SHA-256 を返します。編集しません |
| パッチ出力 | MCP `export_patch(task_id)`。開始時のバイト列から Git patch を作り sessions 内のパスとハッシュを返す。範囲外の変更があれば拒否する。古いタスクや基準が大きすぎるタスクでは利用できない |
| 作業を開始・再開・確認 | MCP `run_workspace_task(task, steps)`、`resume_workspace_task(task_id, steps, finalize)`、`workspace_task_status(task_id)`。操作する呼び出しの既定は3ステップ |
| ファイルを扱う | Qwenの `list_files`、`read_file`、`find_text`、`create_file`、`make_directory`、`edit_file`、`edit_file_multi`、`ensure_final_newline`、`list_changes` |
| 複数か所の編集 | `edit_file_multi(path, expected_sha256, edits)` は 1 つのファイルの最大 8 か所を 1 回で書き換える。どの `old` も 1 回だけ現れ、互いに重ならないときだけ書き、1 件でも満たさなければ何も書かない。差分は 1 つにまとめて返す |
| 検索 | `find_text` は文字列のほかに、`regex=true` で Python の正規表現、`glob`（ファイル名、例 `*.py`）、`offset`（続きの取得、`next_offset` を返す）。1 回 20 件、200 ファイルまで。正規表現は子プロセスで 3 秒まで、各行の先頭 2,000 文字だけを調べる |
| ファイルの検査 | Qwenの `check_file` はJSON・Python構文・SHA-256。`assert_text` と `assert_json_value` は独立条件にも指定可能 |
| 固定コマンド | Qwenの `run_reviewed_command` は `python_version`（path なし）と `json_validate`。引数は定義済み項目だけ |
| Gitの確認 | `--allow-git-review` で `git_review` を有効化。状態、ステージ済み・未ステージ差分の照会 |
| 公開Issueを調べる | `--allow-public-search` で `search_public` と `read_public` を有効化。公開Playwright Python Issueの検索とヒット済み番号の取得。固定シナリオを試すMCPは `verify_research_fixture` |
| Playwright | MCP `verify_browser_fixture`。外部通信を止めた専用HTMLで表示の読み取り、ボタンクリック、動的な値の提出を試す |
| 失敗を見て修正する | MCP `verify_repair_fixture` は固定CPython算術。実プロジェクトではQwenの `request_behavior`、操作者のテスト・結果登録・再開 |
| 自動関門 | MCP `run_gate(task_id)`、`submit_review(task_id, sha256, verdict, reasons, scope_checked)`。[自動関門](#auto-gate)を参照 |
| 進行状態を記録 | Qwenの `update_plan` と `finish_task`、操作者の `--verify` と `--accept-behavior` |
| 計画 | `update_plan(next, goal?, steps?, step_status?, assumptions?, evidence?)`。goal は完了の条件（300 文字まで）、steps は `{text, status: todo|doing|done}` を 12 件まで、next は次の一手（200 文字まで）、assumptions は `{text, verified}` を 6 件まで、evidence は確かめた根拠を 6 件まで。最初の計画では goal と steps を送る（goal がなければ、タスクの最初の空でない行を goal にして受け付け、結果に `goal_from_task` を返す）。goal と steps を両方送ると計画全体を置き換え、それ以外は送った欄だけを置き換える（部分更新）。`step_status` は `{step: 番号, status}` で、番号のステップの状態だけを変える（steps と同時には送れない。範囲外の番号はエラーで、番号付きのステップを添える）。まとめた計画は JSON で 1,600 文字（約 400 トークン）まで。Qwen への結果は `status`（例 `done 1-6; doing 7; todo 8`）を含み、steps を送ったときだけ番号付きのステップを 1 回返す。監査ログの結果には、まとめた計画の `plan_sha256` が入る（Qwen の履歴には入れない）。最新の計画は `checkpoint.json` の `plan` に残り、圧縮のスナップショットには番号付きの行（`1 [done] …`）で載る。深刻な合図（reject、テストの失敗など。圧縮と deliberate の開始は除く）で見直しを求められているときは、next だけの更新は拒む（ステップの状態、steps、assumptions、evidence のどれかを変える）。`save_progress` の代わり（古いチェックポイントのメモは今までどおりスナップショットに出す） |

未知のリポジトリは専用の作業コピーへ入れます。編集対象は `--write-path` またはMCPの `QWEN_AGENT_WRITE_PATHS` に相対パスで指定し、MCPの未指定時は読み取り専用です。CLIは `--read-only` か書き込み先を明示して使います。モデルが提案したコマンドは人が確認して、必要なテストだけを別のシェルで実行します。Playwrightの現行対象は固定フィクスチャ、検索の現行対象は指定された公開Issueです。

## 一時停止と圧縮

- `step_budget` / `time_budget` は、実行済みツールとファイルハッシュを保存した区切りです。同じroot・状態ファイルで再開します。`operator_review_required` はテスト待ちです。
- 状態照会は最後の保存内容を返し、推論を行いません。受け入れ後にファイルを手で編集した場合は `--verify` で現行ハッシュと合格を照合します。`interrupted_write` では作業コピーと監査ログを人が照合します。
- 同一チェックポイントはプロセスロックで保護します。同じ作業フォルダーは一度に一つのタスクで使ってください。CLIで別タスクを始めるときは別の作業コピーと状態ファイルを作ります。
- MCPの作業呼び出しはジョブとして実行し、`wait_seconds` を過ぎると `job_id` を返します（[長い作業](#jobs)）。1回のジョブは `max_job_minutes`（設定がなければ10分）で次の保存地点に区切ります。提案とフィクスチャには別の制限があります。
- 圧縮は入力のトークン量だけで判断します。入力 + 出力上限 + 128 が n_ctx の 78% に達したときに古い会話を捨てます（16K では入力が約 12,000 トークン）。出力上限は通常 640、finalize だけ 1,024 で、余白の計算にも同じ値を使います。件数で圧縮する `--compact-every N` は既定で無効（0）で、指定したときだけ効きます。MCP は区切りごとの圧縮（`--final-compact`）を使わなくなりました。CLI では指定できます。
- 圧縮で残す状態は、圧縮した時点で固定します。次の圧縮まで同じ文面なので、その後のステップでもプロンプトの先頭が変わらず、llama.cpp のキャッシュが効きます。残す状態の中身は次のとおりです。
  - 済んだ変更：ファイルごとの要約（例：`"qty": 5 → "qty": 6`。1 件 200 文字まで、64 件まで）
  - write.paths のうち、まだ変えていないファイル（64 件まで）
  - `update_plan` の最新の計画（古いチェックポイントでは `save_progress` のメモ）
  - 最近の道具の結果
  - 全体は 2,000 トークンまでです。超えたら、道具の結果、要約の長さ（80 文字）、パスだけ、の順に削ります。
  - 記録はチェックポイントの `progress`（変更、読んだパス）と `snapshot` に残り、停止と再開の後も消えません。
- 進展がなければ止めます（`halted: no_progress`）。進展とみなすのは、書き込みの成功、初めて読むファイルやフォルダーの読みの成功、`request_behavior`、`finish_task` です。
  - 進展のないステップが `[limits] no_progress_steps`（既定 12）続くと止まります。4 ステップ前に一度だけ、済んだ変更とまだのファイルを添えた警告を Qwen に送ります。
  - 実際に実行された道具が同じエラーを 3 回続けて返した場合も止まります（`kind: same_error`）。2 回目のあとに警告を送ります。1 ターンに複数の呼び出しがあって実行されなかったものは数えません。
  - 数はチェックポイントに残り、再開しても続きから数えます。ゲートの実行、レビュー、人の再開メモで 0 に戻ります。
  - 警告は監査ログに `no_progress_warning`、停止は `halt` として残ります。`notify_operator` が付きます。
  - プロジェクト設定のない CLI の作業でも同じ規則で止まります。
- 出力上限で切れた応答や、道具の呼び出しがない応答は実行せず、1 ステップとして数えます（`worker_error` にはしません）。
  - 監査ログに `model_reply_rejected` として、`finish_reason`、`usage`、`timings`、出力上限、本文と呼び出しの先頭 400 文字を残します。
  - Qwen には「切れた／呼び出しがなかったので、完全な呼び出しを 1 つ送ること」と履歴の末尾に伝えて、やり直させます（finalize では要約を 600 文字以内にするよう添えます）。
  - 2 回続くと `pause_reason: model_reply_invalid` で止まります。再開すると数え直します。進展のないステップとしても数えます。
  - 監査ログの `reason` は、切れた応答が `cut_off`、呼び出しのない応答が `no_tool_call`、引数が壊れた応答が `tool_arguments_misparsed` です。
  - 本文に `<tool_call>` を文字で書いた応答（サーバーが呼び出しとして読まなかったもの）は `tool_call_text` とし、「タグを書かずに道具を直接呼ぶこと」と伝えます。
  - 道具を渡さない呼び出し（`qwen_propose` の propose と repair）で応答に `<tool_call>` が入ったときは、注意を添えて 1 回だけやり直します。結果の `tool_call_text` に最初の応答（先頭 400 文字）を残し、やり直しでも残った分は欄から取り除いて `tool_call_text_removed` を付けます。
- 要求には `parallel_tool_calls: false` を付けます（1 回に 1 つの呼び出し。Qwen のテンプレートはこの欄を読まないので、描画は変わりません。llama.cpp b13016 では、複数の呼び出しを 1 つに抑えました）。
- 整数の引数（read_file の start と count、find_text の offset、read_public の number、update_plan の step_status の step）は、`2,057` のような 3 桁区切りの文字列も受け付けます。監査ログには Qwen が送ったままの値を残します。assert_json_value の expected_json も、値全体が 3 桁区切りの整数なら数として比べます。
- 引数の文字列に、道具の呼び出しの書式（`</parameter>`、`<parameter=`、`</function>`、`<function=`）が入っている応答も、同じように実行せずにやり直させます（`reason: tool_arguments_misparsed`）。
  - これは llama.cpp の不具合（[issue #33752](https://github.com/ggml-org/llama.cpp/issues/33752)）への備えです。Qwen が空の引数を 1 つの改行で書くと、サーバーが次の引数までを値として読み込み、あとの引数が消えます。空の引数が最後にあると、値が `""` ではなく書式の断片になることがあります。
  - 監査ログには、該当した引数の名前（`misparsed`）と、生の arguments（先頭 2,000 文字）を残します。
  - Qwen には「空の文字列を送らないこと。edit_file で削除するときは、前後の 1 行を old と new の両方に含め、new を空にしないこと」と伝えます。指示文と edit_file の説明にも同じことを書いてあります。`run_reviewed_command` の python_version は、path を省略して呼べます。
  - 副作用：これらの書式を中身に含むファイル（llama.cpp のパーサーやそのテストなど）は、Qwen が編集できません。この検出は設定では切れません。
- 段（light と deliberate）：タスクの初めに、ハーネスが規則で決めます。
  - `qwen-project.toml` の `[agent] mode`（`auto` | `light` | `deliberate`、既定 `auto`）で人が指定すると、その段に固定します。合図があっても上げません（light に固定すると、段がなかったときと同じ動きです）。
  - `auto` のときは、write.paths が 3 件以上か、まだない書き込み先（作るファイル）があれば deliberate、それ以外は light です。
  - deliberate で始まるタスクは、最初に `update_plan` を求めます。
  - 作業中の合図：テストの失敗（`run_tests` かゲート）、reject、同じエラーの 2 回目（警告と同じ条件）、進展のないステップの警告、やり直し（同じパスへの 5 回目の書き込み、または前の版に戻した書き込み）、受け付けなかった応答（続けての 1 回目）、`update_plan` で確かめていない仮定を出したままの書き込み（light のとき）、圧縮（deliberate のときだけ）。ただし、計画がすでにあり、見直しを求めている途中でもなく、ほかの合図もない圧縮では見直しを求めません（計画は圧縮のスナップショットに残るためです。監査ログには `plan_review_skipped` を記録します）。
  - 合図があると、light は deliberate に上がります（監査ログの `tier_change`）。そして履歴の末尾に見直しの通知を足し（`plan_review_required`）、`update_plan` が来るまで、ほかの道具はエラーで返します。このエラーは同じエラーの数に入れず、進展のないステップとして数えます。
  - 同じ種類の合図で 2 回見直したあと、その合図がまた出たら `halted: needs_guidance` で止めます。止めるときは、計画を添えます。圧縮と deliberate の開始は、この数に入れません。
  - finalize では見直しを求めません。
  - `job_status` の `progress.tier` に今の段を出します。
- 思考：deliberate の段で見直しを求められたステップ（最初の計画と、合図に応える `update_plan`）でだけ、`enable_thinking: true`（`reasoning_effort: low`）で頼みます。
  - そのステップだけ出力の上限を 2,048 にし、圧縮と余白の計算にも同じ値を使います。切れたら、ほかと同じく受け付けなかった応答として扱います。
  - 回数の上限は `[agent] think_steps`（0〜12、**既定 0 で無効**）です。既定の値は、テンプレートの確認と実機の測定のあとで決めます。
  - 思考の本文は履歴に残しません。監査ログの `thinking` に、先頭 400 文字とトークン数を残します。頼んでいないのに思考が返ってきたときも同じです（`requested: false`）。
  - `job_status` の `progress.think_used` に使った回数を出します。
  - 注意：テンプレートによっては、思考の有無で system の先頭行が変わります（Qwen4 の ggml-org 版は `Reasoning effort is set to off.`）。その場合、思考するステップと、その次のステップで、プロンプトの全体を処理し直します。モデルを替えたら、次の手順で確かめてから有効にしてください。
    ```powershell
    & $py -m qwen_local_harness.template_probe <試行のフォルダか checkpoint.json> --out <出力先>
    ```
    サーバーの /props からテンプレートを取り出して保存し（ファイル名に SHA-256 の先頭）、/apply-template で 4 通りを比べます。結果は report.txt と report.json に書きます。比べるのは、生成プロンプトありで思考のオンとオフ、生成プロンプトなしで同じ比較、前の assistant ターンに思考の本文があるときとないとき（思考オフ、思考オン）です。先頭が保たれないときは、終了コードが 1 になります。
- finalize でも道具の一覧は変えません（プロンプトのキャッシュを生かすため）。`finish_task` 以外の呼び出しはエラーとして返します。指示文で要約を 600 文字以内に求めます。テストの結果は、先頭のメッセージには埋め込まず、ゲートの実行後に履歴の末尾へ追記します（`Test outcome (harness record ...)`、manual では `Operator outcome`）。そのため、ゲートの前後でプロンプトの先頭がそろい、キャッシュが効きます。圧縮のスナップショットには、最新の結果を載せます。reject したときのレビューの理由も、次の実行の初めに、テストの結果のあとへ 1 回だけ追記します（`Reviewer feedback on the previous candidate (harness record; ...)`）。approve しても消さないので、reject と approve の前後でもプロンプトの先頭は変わりません。スナップショットには、最後のレビューが reject のときだけ、その理由を載せます。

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

<a id="auto-gate"></a>
## 自動関門（qwen-project.toml）

テストの実行と合否の記録はハーネスが決まった処理で行い、差分が意図どおりかの判断はホスト（Claude）がレビューとして提出します。関門は「ハーネスのテスト合格」**かつ**「現在のSHA-256へのapproveレビュー」で通ります。mainへの取り込み（PRのマージ）は人が行います。

### 設定ファイル

人が書き、作業コピーの**外**に置きます。MCPでは `QWEN_PROJECT_CONFIG` にパスを指定します。指定すると `QWEN_AGENT_WRITE_PATHS` と `QWEN_AGENT_BEHAVIOR_PATHS` は使われません。CLIでは新規タスクで `--project-config` を指定します。

```toml
autonomy = "auto-until-pr"        # manual | auto-until-pr | full-auto
[write]
paths = ["inventory.json"]        # 書き込みとテスト対象スナップショットを兼ねる
[gate]
command = ["{python}", "-I", "-m", "unittest", "discover", "-s", "tests"]  # argv。シェルは通さない。{python} はハーネスのPython
result = "unittest"               # unittest | pytest | exit_code
timeout_seconds = 120             # 1〜3600（ジョブとして実行）
max_runs = 3                      # 1〜8
protected = ["tests/**"]          # 書き込み先と重ねられない
[review]
max_rejects = 2                   # 0〜8
[agent]
mode = "auto"                     # auto | light | deliberate（段の固定）
think_steps = 0                   # 思考してよいステップの数（0〜12、0 で無効）
# instructions_file = "project-rules.md" # 任意。設定ファイルからの相対パス、作業コピー外
[limits]
self_test_runs = 6                # Qwen の run_tests の回数（0〜20、0 で一覧から外す）
self_test_timeout_seconds = 120   # run_tests の時間の上限（既定は 120 と gate の timeout_seconds の小さいほう。gate を超えない）
```

`[agent] instructions_file` は操作者が管理する UTF-8 ファイル（最大12,000バイト）です。開始時の内容を各ステップのプロンプトに添え、変更や削除を検出するとタスクを停止します。設定ファイルと同様に委譲先の作業コピーの外に置いてください。

追加テストは `[gate.checks.knowledge]` のようなテーブルに `command = ["pnpm", "--filter", "@tuzuri/knowledge", "test"]` と任意の `result = "exit_code"` を登録し、`run_gate(task_id, name="knowledge")` で実行します。追加テストは対象 SHA と結果を記録しますが、必須の `run_gate(task_id)` とレビューを置き換えません。テストは操作者が登録したコマンドだけです。

`run_tests(selector?)` は、自動モードでゲートがあるときだけ Qwen の道具の一覧に入ります。`[gate] command` と同じコマンドを、Qwen が自分で実行します。
- `selector` で絞り込めます。unittest では `-k` に渡す名前（例 `test_module.TestClass.test_method`）、pytest ではノード ID（例 `tests/test_x.py::test_y`）です。どちらも protected のテストファイルを指すものだけを受け付け、それ以外の引数やオプションは渡せません。
- 結果は参考の情報です。`checkpoint.json` の `self_tests` とログ `self-test-<n>.log` に残し、ゲートの結果（`behavior.results`）には入れません。`max_runs` も減りません。終わるには、今までどおり `request_behavior` → `run_gate` → レビューが必要です。
- 実行の前後に、ゲートと同じ確認をします（設定、protected、範囲外の変更）。`task_stop` で止まり、止めたときは何も記録しません。
- 時間の上限を超えたときは `status: timed_out` を返します。失敗とは扱わず（`test_failed` の合図を出さず）、回数も減らしません。`self_tests` には記録します。ゲート自身のタイムアウトは、今までどおり失敗です。
- selector なしの実行は、ゲートと同じテストです（道具の説明でも伝え、変更ができたら `request_behavior` を呼ぶよう促します）。同じスナップショットで selector なしの結果（合格か不合格）がすでにあれば、実行せずにその結果を `cached: true` で返し、回数も減らしません。
- Qwen に返すのは、合否の数、失敗名（12 件まで）、出力の末尾 1,500 文字、残りの回数です。Qwen の書いたコードがホスト上で実行される回数はその分増えます。0 にすれば、今までと同じです。

タスク開始時に、設定のSHA-256、protectedに一致するファイル一覧、作業コピー全体の一覧、書き込み対象の元テキスト（`baseline.json`）を固定します。以後、次のいずれかで `halted` になり、人への通知対象になります（`notify_operator: true`）。

| 停止理由 | 条件 |
|---|---|
| `config_changed` | 設定ファイルの内容が変わった |
| `protected_changed` | テストなど保護対象が変更・追加・削除された（テスト実行中を含む） |
| `out_of_scope_change` | 書き込み先以外のファイルが変わった（`.git`、`__pycache__` 等のキャッシュは除外） |
| `source_changed_during_gate` | テスト実行中に対象スナップショットが変わった |
| `gate_budget_exhausted` / `review_budget_exhausted` | `max_runs` / `max_rejects` を超えた |

停止したタスクは `--verify` 以外を受け付けません。`--verify` も、停止したタスクでは `passed` と `auto_gate_passed` を false にします（承認の後に保護したテストを変えた場合など）。人が原因を確認し、必要なら新しいタスクで始め直します。

### 書き込み先のパターン（write.patterns）

```toml
[write]
paths = ["src/app/config.py"]        # 完全一致（パターンがあれば空でも構いません）
patterns = ["src/app/**/*.py"]       # glob で 0〜32。* と ? は 1 つのフォルダーの中、** はフォルダーをまたぐ
max_pattern_files = 50               # 依頼ごとの既存・新規ファイルの合計上限（1〜500、既定 50）
```

- パターンに一致するファイルにも書けます（新しいファイルを作ることもできます）。ただし、保護するファイル（gate.protected に一致するもの）は、パターンに一致しても書けません。
- パターンには、ワイルドカードを 1 つ以上含めてください。`..`、絶対パス、`\` は拒否します。ワイルドカードのないファイルは write.paths に書きます。
- プロジェクトには上限を超える候補を登録できます。親は例えば `write_paths=["src/app/config.py", "src/app/new.py"]` と指定します。既存の編集と新規作成で計 2 件です。指定するとタスクの許可とテスト・レビュー対象はこの一覧に絞られます。新規ファイルの未作成と空ファイルは異なる版です。
- 上限を超えると MCP はジョブ開始前に `write_scope_too_large` と `files`（対象件数）、`limit`（上限）、`retry_with: write_paths` を返します。必要に応じて `project_context.write_limit` を参照し、対象を絞って再依頼します。
- 省略時は明示パス（未作成も含む）と現在のパターン一致分を重複なく合算します。従来の設定で合計が上限を超える場合も、新しい依頼では対象を指定してください。残り枠があればパターンによる新規作成も可能です。旧タスクの再開時は従来の計数方法を維持します。
- 対象外の変更を検出するため、開始時や検査時に作業先全体を走査します。ビルド生成物が多い場合は専用コピーが便利です。5,000 件を超える基準一覧はチェックポイントと同じ場所の `.manifest.json` に保存し、ハッシュを照合します。バックアップ時は一緒に保管してください。
- パターンがあるタスクは、`[agent] mode` を決めていなければ deliberate で始めます。Qwen には、書き込み先とパターンを、最初のメッセージで一度だけ伝えます。

### 流れ（auto-until-pr / full-auto）

1. `run_workspace_task` → Qwenが編集し `request_behavior` を呼ぶと `pause_reason: gate_requested` で止まる
   - `write_paths` は作業先からの相対ファイル名を列挙します。範囲外や保護対象は拒否します。実行中タスクの範囲は変わりません。
   - Qwen の履歴に入る `request_behavior` の結果では、ファイルごとの sha256 の一覧（manifest）を件数（`files`）に置き換えます。1 ファイルあたり約 67 トークンで、そのあとのすべての要求に残るためです。`sha256` と `request_id` は残します。checkpoint（`behavior.pending`、`behavior.results`）、監査ログ、`run_gate` やレビューの結果には、manifest がそのまま残ります。直すファイルは、Qwen 自身の編集の結果と、レビューの理由に書かれたパスで伝わります。
2. `run_gate(task_id)` → ハーネスが設定のコマンドを実行。結果は `source: "harness"` で記録され、`scope`（範囲外の変更）と `diff`（元テキストとの差分）を返す。全出力は `sessions/<task>/gate-<request_id>.log`
3. 合格なら `submit_review(task_id, sha256, verdict, reasons, scope_checked)`。不合格なら `resume_workspace_task` で診断をQwenに返す
4. approve → `resume_workspace_task(finalize=true)` → 状態は `ready_for_pr`。
   - finalize の前提を満たさないときは、Qwen を呼ばずに `status: finalize_refused` を返します。前提とは、現在のソースに対するテストの合格と承認のレビュー（ゲートの条件、`behavior_gate`）、および受け入れ条件です。
   - 返り値の `checks` に条件ごとの合否が入り、監査ログにも `finalize_refused` として残ります。ジョブは `finished` で、タスクの状態は変わりません（`task_status`）。
   - 条件を満たしてから、もう一度 finalize してください。`worker_error` は予期しない例外のときだけです。
   - reject → 理由が履歴の末尾への注記になり、`resume_workspace_task` で修正させる

レビューは現在のSHA-256にだけ結び付くため、ソースが変わると無効になります。レビューに合否や件数を含めることはできません（フィールドを拒否）。`operator_accepted` は自動では立ちません。`--verify` は `passed`、`auto_gate_passed`、`operator_accepted` を分けて返します。

`manual` では従来の `--behavior-result` と `--accept-behavior` をそのまま使い、`run_gate` と `submit_review` は `disabled_in_manual_mode` を返します。段階1では `auto-until-pr` と `full-auto` の動作は同じで、違い（PRの自動作成など）は段階4〜5で入ります。

注意：テストはホスト上でそのまま実行されます（環境変数の絞り込みとタイムアウトのみ。サンドボックスではありません）。Qwenの書いたコードが実行される点は、人が手で実行していた従来と同じです。

Claude Code では設定ファイルを `permissions.deny`（例：`Edit(//C:/path/qwen-project.toml)`、`Write(...)`）で保護してください（生成機能は段階5）。

<a id="jobs"></a>
<a id="project-prepare"></a>
## プロジェクトの準備（project_prepare）

1 つのプロジェクトに 1 つの親フォルダーを使います。親フォルダーは、どのリポジトリの中でもない場所に置きます。

```
<親フォルダー>\
  qwen-project.toml         人が書く（有効な設定はこれだけ）
  qwen-project.draft.toml   1 回目が作る下書き（読み込まれない）
  repo\                     クローン（専用ブランチ）。委譲するワークスペース
  sessions\                 チェックポイント、監査ログ、ジョブ、ベースラインのログ
  prepare.json              1 回目の記録（クローン元、base、ブランチ、分岐点、推定したテスト）
  prepared.json             2 回目の記録（準備ができた状態）
```

- **1 回目**（親フォルダーが空か、まだないとき）：`project_prepare(parent, source, base, name)`。
  - `include_working_changes=true` を指定すると、`base` がソースの現在の HEAD である場合に限り、追跡済みのステージ済み・未ステージ差分を新しいコピー内のコミットに記録します。未追跡ファイルは `untracked_paths` に明示した非除外のテキストファイルだけを含めます。元のリポジトリは変更しません。ソースが取得中に変化すれば失敗します。新しい親フォルダーでのみ使用できます。
  - source はローカルのリポジトリのパスだけを受け付けます。URL は拒否します。クローン元には何も書きません。
  - `git clone --no-hardlinks` で `repo\` にクローンし、`qwen/<name>-<yyyymmdd>` のブランチを base から作ります。同じ名前のブランチがクローン元にあれば拒否します。main、master、base そのものでは作業しません。
  - テストの仕組みは、ファイルだけを見て推定します（何も実行しません）。pytest、unittest、npm、不明の 4 通りです。
  - 下書きを書いて `needs_operator_config` を返します。下書きには、推定したテストの命令、保護するパスの既定、空の write.paths、autonomy = "manual" が入ります。保護するパスの既定には、テストのフォルダー、pyproject.toml、package.json などが含まれます。
- **人の作業**：下書きを読んで直し、`qwen-project.toml` として保存して、`draft = true` の行を消します。gate.command は repo\ で一度実行し、通ることを確かめてから採用します。このファイルは Claude と Qwen に変更させません（下の「設定ファイルを Claude Code から保護する」）。
- **2 回目**（同じ parent で呼ぶ）：次を確かめ、すべて満たせば `prepared.json` を書いて `ready` を返します。満たさないときは、理由を付けて拒否します。
  - 設定：読めること、schema が 1 であること、draft でないこと、今の検査をすべて通ること。`[project]` を書いた場合は、name、source、base が 1 回目の記録と同じであること。
  - クローン：専用ブランチにいること（`wrong_branch`）、未コミットの変更がないこと（`uncommitted_changes`。テストが残すキャッシュは除きます）、1 回目の分岐点を含むこと（`fork_point_mismatch`）。
  - write.paths：repo\ の中の相対パスで、`..` とリンクを含まず、フォルダーがあること。
  - protected：一致するファイルが 1 つ以上あること。
  - gate.command：実行できること。manual でも、ベースラインのために必要です。
  - ベースラインのテスト：変更前の状態で合格すること（`baseline_failed`）。失敗を許す設定はありません。ログは `sessions\baseline-*.log` に残します。
  - qwen-runtime.toml（`QWEN_RUNTIME_CONFIG` があるとき）：読めること、allowed_profiles が実在するプロファイルであること。
- 同じ状態でもう一度呼ぶと、テストを回さずに同じ記録を返します（`reused`）。設定やクローンが変わっていれば、確かめ直して記録を作り直します（`replaced: config_changed` など）。
- **作業を始めるとき**：`QWEN_PROJECT_CONFIG` の隣に `prepared.json` があれば、`run_workspace_task` は始める前に、設定の sha256、ブランチ、保護するファイルが記録と同じかを確かめます。違えば `prepared_mismatch` を返して始めません。そのときは project_prepare をもう一度呼びます。
- 片付け（人だけ）：`& $py -m qwen_local_harness.project_prepare --parent <親フォルダー> --remove --reason "..."`。prepare.json のあるフォルダーだけを消します。MCP からはできません。
- MCP の `project_prepare` はジョブとして動きます（`wait_seconds` を過ぎたら `job_status`）。ジョブの記録は一時フォルダーの `qwen-local-harness\prepare` に置きます（`QWEN_PREPARE_JOBS` で変えられます）。人は CLI でも同じ操作ができます：`& $py -m qwen_local_harness.project_prepare --parent <親フォルダー> --source <リポジトリ> --base main --name <名前>`。
- 設定ファイルの先頭には `schema = 1` を書いてください。書いていないファイルも 1 として読みます。`write.patterns` の扱いは「自動関門」の節に書きました。

## 長い作業（ジョブ）と停止

`run_workspace_task`、`resume_workspace_task`、`run_gate`、`submit_review` はすべて、MCP から切り離した別プロセス（ジョブ）で実行します。

- `wait_seconds`（0〜230、既定200）以内に終われば従来と同じ結果を返します。終わらなければ `{status:"running", job_id, progress}` を返します。
- `job_status(job_id, wait_seconds)` は終わるまで最大 `wait_seconds` 待ってから返します（ロングポーリング）。実行中は `progress` に、今のステップ数と上限（`steps`、`step_limit`）、最後の行動の要約（`last_action`）、経過秒（`elapsed_seconds`）、最後の進展からの秒（`seconds_since_progress`）、ホストのジョブから切り離せたか（`host_detached`）を返します。
- `task_stop(task_id, reason, mode)`：
  - `checkpoint`（既定）：Qwen は次のステップの区切りで保存して止まります（`pause_reason: stopped_by_request`）。`resume_workspace_task` で再開できます。テスト実行中なら、テストのプロセスツリーを止め、結果は記録しません（テストの要求は残るので、もう一度 `run_gate` できます）。
  - `now`：ジョブのプロセスツリーをすぐに強制終了します。書き込みの途中なら `interrupted_write` になり、人が確認します。
    - テストの実行中なら、記録しておいたテストのプロセス（`sessions/<task>/gate.proc`）も止めます。両方が止まったことを確かめてから、タスクのロックを外します。止まらなかったときは `stop_failed` と、残っている PID を返します。
    - Windows では `taskkill /T` で子孫ごと止めます。Linux と macOS では、子孫をたどって止めます。自分のグループを率いるプロセスはグループごと、そうでないプロセス（adopt したサーバーなど）は PID で止めます。
  - `reason` は必須で、監査ログに `stop_requested`（actor 付き）として残ります。
- 同じタスクの二重実行は `task_busy` です。別タスクのモデルジョブは、エンドポイントごとの SQLite キューにランナーが参加した順に待ちます。先頭だけが開発ロックを取得し、終了まで保持します。チャットと API は従来通りステップ間に入れます。停止したランナーの順番は次のランナーが PID と起動時刻で確認して除外します。
- 待機中も `status=running` です。`job_status=queued` と `queue_position`（次が 1）を確認し、同じ `job_id` で待ちます。`wait_seconds` は応答を待つ時間です。順番待ちは最大 30 分で `queue_timeout` になります。待機中に `task_stop(task_id, reason)` を送ると `cancelled` になります。実行開始と重なった場合は通常の安全停止となるためジョブ結果を確認します。
- 開始時に登録先、設定と共通指示、依頼、チェックポイント、書き込み対象のハッシュを照合します。待機中に変われば `queue_inputs_changed` で実行を見送ります。再送前に差分を確認します。別ファイルへの独立した依頼は `write_paths` で範囲を絞れます。複数タスクで同じ作業先を共有した場合、既存タスクの範囲外変更検査やレビューのやり直しは引き続き必要です。
- `run_workspace_task` の任意引数 `title` には 80 字以内の日本語の依頼名を指定します。MCP 接続時のクライアント名は表示専用です。レビュー担当の指定には従来どおり `review_parent` を使います。
- Python バージョンの確認直後や、同じ読み取りなどの結果が続いた場合は一時的にそのツールを候補から外します。同じ結果の反復や交互の繰り返しでは目的を再提示し、監査ログに `tool_redirect` を記録します。進展がない場合の停止条件は引き続き有効です。
- モデルそのものはモデルロック `model-<host>-<port>.lock` で、1回の要求の間だけ持ちます。開発ジョブはステップごとに取り、ツール、テスト、レビューの間は手放すので、その合間に操作画面のチャットとアプリの要求が1件ずつ入ります。開発が優先です：ジョブが次のステップを待つ間（`.devwait`）はチャットとアプリの新しい要求を始めず、ジョブは各ステップの前に待っている要求（`.inference`）を最大1件だけ先に通します。待った時間はそのターンの時間予算に数えません（タスク全体の制限には数えます）。待っている間の停止依頼は、その場で区切りの停止になります。テストだけの `run_gate` とレビューはモデルのロックを取りません。
- 1スロット（並列数1）では、間にチャットが入ると開発ジョブのプロンプトキャッシュが入れ替わり、次のステップで履歴を読み直す時間がかかります（`--cache-ram` で戻る分は短くなります）。チャットやアプリを使わない間は従来と同じです。
- ジョブの記録は `sessions/<task>/jobs/<job_id>.json`（出力は `.log`、起動時の情報は `.launch`）。生死は **PID と起動時刻の組** で判定し、PID が使い回されても誤判定しません。記録が実行中のままプロセスが消えていれば `orphaned` と報告し、そのロックは次の取得時に回収されます。
- Windows では `CREATE_NO_WINDOW`（見えないコンソール）、`CREATE_NEW_PROCESS_GROUP`、可能なら `CREATE_BREAKAWAY_FROM_JOB` で起動し、breakaway が拒否された環境ではフラグを外して起動し直します。そのときホストの Job Object が kill-on-close だと、ホストの終了とともにジョブも終わります（`host_detached: false`、`orphaned` で検出）。Claude デスクトップアプリ上では breakaway が許可されていることを確認済みです。
- 以前の `DETACHED_PROCESS` はコンソールを持たないため、その子（テスト、git、taskkill）がそれぞれ新しいウィンドウを開いていました。ハーネスが起動するプロセスはすべて `procs.run` / `procs.popen` / `procs.check_output` を通り、Windows では `CREATE_NO_WINDOW` が付きます。

`qwen-project.toml` の `[limits]`：

```toml
[limits]
max_job_minutes = 10     # 1回のジョブ（Qwen の連続ステップ）の上限。1〜120
max_task_minutes = 120   # タスク開始からの上限。超えると halted: time_limit。1〜1440。操作の入口に加え、Qwen の各ステップの前と、推論の返答を受けた直後にも確かめる。推論の timeout は残りの時間で抑える
max_steps = 80           # タスク全体の Qwen ステップ数。超えると halted: step_limit。1〜400
no_progress_steps = 12   # 進展のないステップがこの数続くと halted: no_progress。4〜60
```

`gate.timeout_seconds` の上限は 3600 秒になりました。ステップ数の指定は1回の呼び出しで 1〜40 です。

<a id="runtime"></a>
## llama.cpp の起動・停止と設定変更（runtime_*）

マシンの設定 `qwen-runtime.toml`（例：[examples/qwen-runtime.example.toml](../examples/qwen-runtime.example.toml)）を人が書き、ワークスペースの外（例：`QwenLocalRuntime\runtime\`）に置いて、MCP の `QWEN_RUNTIME_CONFIG` で指定します。サーバーの起動コマンド、共通の引数、モデル、プロファイル（ctx、batch、ubatch、n_cpu_moe、parallel、追加引数）、再起動の回数と間隔の上限、GPU 使用者ファイル、速度測定の条件を書きます。

Claude が自分で選べる範囲は、プロジェクト設定 `qwen-project.toml` の `[runtime]` で決めます。

```toml
[runtime]
allowed_profiles = ["standard", "long"]
ranges = { ctx = [4096, 32768], batch = [256, 2048], ubatch = [128, 2048] }
```

範囲外の値、許可されていないプロファイル、新しいモデルは `needs_operator_approval` を返します。モデルが `/props` の値と一致するかは、`hf` なら文字列のまま、`gguf` なら（llama.cpp がパスで報告するので）ファイル名で、大文字小文字と区切り文字を無視して比べます。人は CLI で同じ操作を実行できます（監査ログの actor は `operator`）。

| 道具 | 内容 |
|---|---|
| `runtime_status` | 動いているか、ハーネスが起動したものか外部のものか、`/props` で実際に適用された n_ctx・モデル・ビルド、VRAM、GPU 使用者、最後の変更 |
| `runtime_profiles` | プロファイル、許可されたプロファイルと範囲、今の設定、再起動の上限と次に変更できるまでの秒数 |
| `runtime_start(profile, reason, overrides)` | 止まっているときだけ起動し、`/props` の値が要求どおりか確かめる |
| `runtime_stop(reason, pause_jobs)` | ハーネスが起動（または adopt）したサーバーだけを止める。Qwen の作業が実行中なら `model_busy`、`pause_jobs` なら区切りで止めてから |
| `runtime_reconfigure(reason, profile, overrides, benchmark)` | 実行中の Qwen の作業を区切りで止め（`paused_tasks`）、止めて新しい設定で起動し、`/props` で確かめる。失敗（起動失敗、タイムアウト、値の不一致、VRAM 不足）なら元の設定に戻す（`rolled_back`）。`benchmark` で変更の前後に同じ入力長で速度を測る（ウォームアップ後、中央値と最遅値） |

- 起動・停止・変更は、`guard.owner_file`（`QwenLocalRuntime\runtime\gpu-owner.txt`）の最初の行の名前（GPU の使用者）について、操作した actor が `[guard] actors` で許されているときだけ行います。それ以外は `gpu_not_assigned`（`allowed_actors` つき）で拒否します。ファイルがない、または読めないときも拒否します。照会（status、profiles、find-server）はいつでもできます。
  - `[guard] actors` がないときは、使用者が `harness` のときに `claude` と `operator` だけが操作できます（前と同じです）。
  - 例：`actors = { harness = ["claude", "operator"], user = ["operator", "console"] }` と書くと、使用者が `user` のあいだも、人の CLI（operator）と操作画面（console）は操作できます。Claude（MCP）は操作できません。
  - actor は `operator`、`claude`、`console` の 3 つです。`console` は操作画面のためのもので、権限は operator と同じです（adopt、`--force`、set-owner ができます）。監査ログで区別するために分けています。
- GPU の使用者の切り替え（`set-owner`）は人だけの操作です。モデルのロックを持つ作業や runtime のジョブが動いているあいだは拒否します（`model_busy`、`runtime_busy`）。`gpu-owner.txt` を書き換え、同じフォルダーの `gpu-owner-history.jsonl` と runtime の監査ログに、変更前と変更後、actor、理由を残します。COORDINATION.md は書き換えません。複数のセッションで開発しているあいだは、司令塔が切り替えます。
- 起動・停止・変更はジョブとして実行し、`wait_seconds` を過ぎると `job_id` を返します（`job_status` で受け取ります）。開発ロックとモデルロックの両方を取るので、Qwen の作業のステップの合間に再起動することはありません。
- 再起動は `min_interval_seconds` と `max_per_hour` で制限します（`rate_limited` と `retry_after_seconds`）。人は CLI の `--force` で上限を越えられます。
- 止めた作業は `resume_workspace_task` で再開します。各実行で `/props` の n_ctx を読み直すので、圧縮のしきい値（n_ctx の 78%）も新しい値に合わせて変わります。チェックポイントの `runtime_history` に、実行ごとの n_ctx、モデル、ビルドが残ります。
- 記録は `state_dir` の `state.json`（今のサーバーの PID と起動時刻、プロファイル、引数）、`audit.jsonl`（操作ごとの actor、reason、変更前後の値、結果、速度、所要時間）、`logs/server-*.log`（サーバーの出力）です。

### 人の操作（CLI）

```powershell
# QwenLocalRuntime を置いた場所（違う場所なら書き換える）
$root = "$env:USERPROFILE\Documents\Codex\QwenLocalRuntime"
$py = "$root\venv\Scripts\python.exe"
$cfg = "$root\runtime\qwen-runtime.toml"
& $py -m qwen_local_harness.runtime status --config $cfg
# 8081 で待ち受けているプロセスの PID、コマンドライン、合うプロファイルの候補を調べる（読むだけ）
& $py -m qwen_local_harness.runtime find-server --config $cfg
# 外部で起動したサーバーを一度だけ登録する（PID は llama-server.exe のもの）
& $py -m qwen_local_harness.runtime adopt --config $cfg --pid <PID> --profile standard --reason "register the tuned server"
# 範囲外の変更や上限の無視は人だけが行う
& $py -m qwen_local_harness.runtime reconfigure --config $cfg --profile long --set ctx=49152 --benchmark --reason "..." --force
# GPU の使用者を切り替える（人だけ）
& $py -m qwen_local_harness.runtime set-owner --config $cfg --owner user --reason "..."
```

タスクとジョブの読み取り、停止、監査ログの末尾、直近の速度は、MCP に依存しない `qwen_local_harness.tasks`（`list_tasks`、`stop_task`、`tail_audit`、`recent_speed`）にあります。MCP の道具と操作画面は、どちらもここを呼びます。停止の監査ログには、頼んだ actor（MCP からは `claude`）が残ります。

### 設定ファイルを Claude Code から保護する

`qwen-project.toml`、`qwen-runtime.toml`、`gpu-owner.txt` は、Claude と Qwen に変更させません。ハーネスは Claude Code の権限設定を変更しないので、人が次のように設定します。

1. Claude Code の設定ファイル（ユーザー全体なら `%USERPROFILE%\.claude\settings.json`、プロジェクトなら `.claude\settings.json`）を開きます。
2. `permissions.deny` に、各ファイルの Edit と Write を加えます。Windows の絶対パスは `//C:/...` の形で書きます。下の例の `<ユーザー名>` と `C:/path/to/...` は、自分のパスに置き換えてください。

```json
{
  "permissions": {
    "deny": [
      "Edit(//C:/Users/<ユーザー名>/Documents/Codex/QwenLocalRuntime/runtime/**)",
      "Write(//C:/Users/<ユーザー名>/Documents/Codex/QwenLocalRuntime/runtime/**)",
      "Edit(//C:/path/to/qwen-project.toml)",
      "Write(//C:/path/to/qwen-project.toml)"
    ]
  }
}
```

3. Claude Code を開き直し、設定が効いていることを確かめます（対象のファイルを編集しようとすると拒否される）。シェル経由の書き換えは deny では止められないので、ハーネス側でもプロジェクト設定のハッシュを照合しています（変更されると `halted: config_changed`）。

## 操作画面（見るだけ、C1）

サーバー、GPU の使用者、ジョブとタスク、記録、プロジェクトを 1 つの窓で見る画面です。C1 は**見るだけ**で、画面からは何も変えません（起動・停止・adopt・タスクの停止などは C2 以降）。モデルと GPU は使わず、サーバーには `/health` と `/props` を読みに行くだけです。

```powershell
$root = "$env:USERPROFILE\Documents\Codex\QwenLocalRuntime"
& "$root\venv\Scripts\pythonw.exe" -m qwen_local_harness.console --home "$root\runtime"
```

- `127.0.0.1` の 8090〜8099 のうち空いているポートで待ち受け、Edge のアプリの窓を開きます（Edge がなければ既定のブラウザー）。
- `--home` のフォルダー（runtime のフォルダー）から読むもの：
  - `gpu-owner.txt`、`gpu-owner-history.jsonl`
  - `qwen-runtime.toml`（あれば。`QWEN_RUNTIME_CONFIG` か `--runtime-config` でも指定できます）
  - `console\projects.toml`（プロジェクトの登録簿。`--projects` で別の場所も指定できます）
- `qwen-runtime.toml` がないときは、`QWEN_BASE_URL`（既定 `http://127.0.0.1:8081`）の `/health` と `/props` を読んで表示し、設定の作り方を案内します。
- 二重起動はしません：`console\console.lock` があり、その画面が動いていれば、2 回目の起動は窓を開き直すだけです。
- 窓を閉じて 15 分たつと終わります（`--idle-minutes` で変えられます）。

### プロジェクトの登録簿

操作画面で登録・解除できます。[共通登録簿の使い方](CONSOLE.md#共通登録簿) を参照してください。既存の手書き登録も読み取れます。

```toml
[[project]]
name = "inventory"
parent = "C:/work/qwen/inventory"
```

共通登録では `managed_workspace` が作業先、`parent` が設定と記録の保存先です。従来の `parent` は次のどちらかとして読みます。
- **project_prepare の親フォルダー**：`sessions\`、`qwen-project.toml`、`repo\`、`prepared.json`。
- **旧式**：フォルダーの `.mcp.json` の env に `QWEN_AGENT_SESSIONS` があれば、そこに書かれたパス（`QWEN_AGENT_WORKSPACE`、`QWEN_PROJECT_CONFIG` なども）を使います。

### 守り

- 待ち受けは `127.0.0.1` だけです。`Host` が `127.0.0.1:<port>` か `localhost:<port>` でなければ 421 で断ります。
- 合言葉はディスクにも環境変数にも書きません。
  - 窓の URL の `#k=` の後ろに一度だけの値を入れ、ページが `/login` で HttpOnly・SameSite=Strict の Cookie に替えます。
  - 値は 1 回使うか 60 秒で無効になります。期限が切れたら、もう一度起動すれば新しい窓が開きます。
- POST は、`Origin` が `http://127.0.0.1:<port>` と完全に一致し、`Content-Type: application/json` と `X-Qwen-Console` ヘッダーがあるときだけ受け付けます。`/api/` の POST には、セッションの CSRF の値も要ります。
- CORS のヘッダーは返しません。すべての応答に CSP（`default-src 'self'; frame-ancestors 'none'`）、`nosniff`、`no-store` を付けます。
- 画面は値を `textContent` だけで書くので、監査ログや Qwen の出力にスクリプトが入っていても実行されません。
- C1 の POST は `/login`、`/api/heartbeat`、`/reopen`（2 回目の起動が、動いている画面に窓を開かせる）だけです。`/reopen` は一度だけの値を返さず、画面のプロセスが自分で窓を開きます。
- 注意：窓を開くときの値は Edge のコマンド行に載るので、同じユーザーのプロセスからは読めます。1 回使えば無効になります。人だけの操作を入れる C2 では、ネイティブの確認ダイアログで別に守ります。

読むだけの API（JSON、Cookie が要る）：`/api/status`、`/api/server`、`/api/tasks`、`/api/tasks/{id}`、`/api/tasks/{id}/audit?n=&names=&actors=`、`/api/records`、`/api/projects`、`/api/speed`。中身は `runtime` と `tasks` の関数を直接呼び、MCP のモジュールは使いません。

## 取得するログ

状態ファイルの隣の `*.audit.jsonl` にツール名、引数、結果が残ります。各行に `actor`（`qwen`・`harness`・`claude`）と時刻、Qwenの行には入力トークン数・`usage`・`timings`、`harness_gate` の行にはコマンドと設定のハッシュ・終了コード・所要時間、`claude_review` の行には判定・理由・確認範囲・任意の自己申告トークン数が入ります。`checkpoint.json` に進捗・圧縮の前後・差分のハッシュ・合否・最終状態が残ります。llama.cppの起動ログは別ログとして保存してください。クラウド側ホストでMCPを使う場合、ツールに渡した指示と返した差分はそのホストに送信されます。
