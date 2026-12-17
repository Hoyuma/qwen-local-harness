# 開発の見守りとローカルサービス

## 起動と終了

通常の起動方法と既存 URL は [運用ガイド](OPERATIONS.md) を参照。標準では閲覧専用です。ホームの確認事項から対象の依頼に進みます。開発では依頼名、プロジェクト、ID で検索し、計画、変更差分、レビュー、ジョブや監査ログを確認できます。古い記録で担当者が分からない場合は未記録と表示します。

常駐版の例です。依存関係を入れた Python でリポジトリのルートから実行します。

~~~powershell
$env:PYTHONPATH = "$PWD\src"
$homeDir = "C:\LLM\Qwen4\console"
python -m qwen_local_harness.console --home $homeDir --service-port 18787 --policy "$homeDir\policy.toml"
~~~

- 操作画面は 8090〜8099 の空きポートで Edge に開きます。再度同じホームを指定すると窓が開きます。窓を閉じてもサービスは動き続けます。モデル設定で停止を確認した後、アプリ連携の「操作画面と API を終了」を押します。
- ホームに qwen-runtime.toml を置きます。[設定例](../examples/qwen-runtime.example.toml) の実行ファイル、モデル、GPU 所有者ファイルを合わせます。guard.actors で利用を認める所有者にだけ console と api を追加します。所有者ファイルを書き換える操作は提供しません。
- --policy は信頼できるプロジェクト設定を指定します。例として [runtime] に allowed_profiles = ["standard"] を指定すると standard のみ使えます。上書きには明示的な範囲が必要です。ポリシーなしでは変更を許可しません。複数プロジェクトを登録するときは全体に許せる制限を選んでください。登録簿からの制限の自動合成はありません。
- 登録簿はホームの console/projects.toml または --projects の指定先です。データ、実行設定、権限、ログを委譲先のワークスペース外に置きます。既存の登録簿やチェックポイントの移行は不要です。
- チャットはホームの clients.sqlite3 に平文保存します。一時会話はブラウザーのメモリ内にだけ保持し、会話の切り替えや再読み込みで失われます。削除は論理的な操作であり、ディスク上の完全消去を保証しません。キーは発行時だけ表示し、DB にハッシュを保存します。利用履歴には会話本文を保存しません。変更理由やアプリ名に秘密を書かないでください。
- 複数案は同じ入力を使い、各案ごとにロックを解放します。残りを中止すると実行中の案が終わってから停止します。採用した案だけを次に送ります。チャットと API は先着順で最大30秒ロックを待ちます。直接 llama.cpp を呼ぶツールは排他の対象外です。

## Claude Code と Codex のレビュー手順

Claude Code では review_parent="claude"、Codex では review_parent="codex" を使用します。親の指定は記録用の申告で、認証ではありません。既存の manual と従来の自動ゲートは従来どおり使えます。

1. runtime_status と runtime_profiles で使用権、プロファイル、稼働状況を確認します。許可された範囲で runtime_start を使用します。自動ゲートを設定した隔離プロジェクトで run_workspace_task に review_parent と task を渡します。task には目的、対象外、受入条件、設計、変更範囲を記載します。実際の書き込み権限はプロジェクト設定で制限します。
2. running の間は job_status で待ちます。workspace_task_status で計画と版を読みます。review_stage に task_id、stage="plan"、sha256=plan_sha256、verdict、reasons を渡します。受領は receive、承認は approve、差し戻しは reject です。受領から5分を過ぎると親の応答未確認になります。計画の目標、テスト項目、前提が変われば再確認します。
3. resume_workspace_task で実装へ進みます。gate_requested で workspace_task_status を読み直して差分を確認し、stage="implementation" と implementation_sha256 を使って同様に判定します。差し戻した場合は修正を再開します。差分が省略されていれば実ファイルを確認してください。
4. run_gate が実行した固定テストと対象 SHA、件数、漏れ、未実行のテストを確認します。失敗時は修正からやり直します。成功した版を submit_review で判定し、承認後に resume_workspace_task(finalize=true) を呼びます。ready_for_pr は PR 作成可能を表します。PR 作成、マージ、人の採用は別操作です。
5. 親を閉じてもレビューは自動で再開されません。開発詳細の「引き継ぎを確認」で不要な情報を除き、同じプロジェクトに接続した親へ渡します。外部の親 AI に渡す内容は PC 外へ送信され得ます。別セッションでは最初に workspace_task_status を読み、実行中なら job_status で待ちます。

## アプリ連携

127.0.0.1 のみで受け付けます。アプリ別に発行したキーを Authorization の Bearer トークンとして送ります。ブラウザーからの直接アクセスは受け付けません。

| 権限 | 操作 |
| --- | --- |
| inference | GET /v1/models と POST /v1/chat/completions。綴では OpenAI 互換、ベース URL http://127.0.0.1:18787/v1、モデル qwen-local。テキストのみ。画像・OCR・ツール・ストリームは非対応 |
| runtime.read | GET /management/runtime、GET /management/profiles、POST /management/runtime/preview |
| runtime.write | 上記に加え POST /management/runtime/changes、GET または DELETE /management/changes/{id}。自分の予約を照会・取消 |

変更は preview に profile と任意の overrides を送って確認します。changes には同じ値、取得した revision を expected_revision として、理由 reason と when を渡します。Idempotency-Key ヘッダーは要求ごとに一意にします。when は now または when_idle。expires_in_seconds は1〜3600秒で、既定600秒です。予約と重複防止の記録はプロセス内のみです。再起動後は適用状態を再確認します。管理外のサーバーの停止や強制中断はできません。

## 文書をまとめて処理する場合

綴の入力文字数とモデルのトークン数には固定の換算比がありません。API は最大 3 MiB の JSON を受け取り、稼働中のモデルでテンプレート適用後の入力を数えます。入力と出力枠（既定512）の合計が上限を超えると、生成前に HTTP 413 と context_length_exceeded、prompt_tokens、max_tokens、context_limit を返します。長い原稿を黙って削る処理や、生成キーで自動的にモデルを再起動する処理はありません。上限超過時は文書単位に分けるか、許可された長文用プロファイルをモデル設定で選択してください。

### 長文用の設定例

RTX 2070 SUPER 8 GB、b13418、UD-IQ4_XS の日本語合成文書で、long（32K、batch / ubatch 1024、CPU MoE 36）は30,028トークンを51.1秒、下記の documents は55,942トークンを94.6秒で入力処理しました。各1回で冒頭・中間・末尾の番号をすべて取得できました。任意の文書の要約精度を保証する試験ではありません。16K に収まる作業では standard を推奨します。

以下を設定に追加し、利用を許可するポリシーの allowed_profiles に documents を追加します。GPU 使用量は他のアプリにも依存します。モデル設定で切り替え、処理後も選択した設定が続きます。

~~~toml
[profiles.documents]
model = "ud_iq4xs"
ctx = 65536
batch = 2048
ubatch = 1024
n_cpu_moe = 36
parallel = 1
extra_args = ["-ctk", "q8_0", "-ctv", "q8_0"]
~~~

## 実機試験と切り戻し

2026-12-18、RTX 2070 SUPER 8 GB、llama.cpp b13418、Qwen4-35B-A3B UD-IQ4_XS で確認。ctx 16384、batch / ubatch 2048、CPU MoE 35、並列1。初回起動108.9秒、再起動時16.82秒。初回の短文入力処理79.93秒。ウォームアップ後の3000トークン入力3回で中央値3942.1 ms、最大4119.5 ms、生成速度中央値25.16、最低25.04トークン/秒。短文後の GPU 使用量6744 MiB は瞬間値です。

隔離デモの inventory.json で retries のみを3から7へ変更し、固定テスト1件とレビュー後に ready_for_pr を確認しました。チャット5案と同時に綴相当の system / user 要約を API から実行しました。綴 Desktop 本体、全処理の三者同時負荷、旧版との同条件比較、GPU のピークは未確認です。

戻す場合は新しいモデルとサービスを順に停止し、従来の起動方法に戻してください。旧エンジンと旧モデルを保存しておき、従来のチェックアウトに戻す場合も新しい段階レビューのタスクは新しい版で完了してください。旧版は新しい承認条件を認識しません。

試験は python -m unittest discover -s tests と、Edge とブラウザー用依存関係のある環境で python tests/browser_console.py を実行します。後者は一時フォルダーと疑似モデルを使います。
