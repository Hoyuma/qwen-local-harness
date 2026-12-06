# 次のセッションへの引き継ぎ

## そのまま渡す指示

> このリポジトリの README、運用ガイド、試行履歴を読み、Qwen4-35B-A3B とこのハーネスの調整を続けてください。最初に Qwen の /health と /props、Pythonテスト、Claude Code のデモを順に確認します。実プロジェクトは隔離したコピーに限定し、生成した差分と固定テストは操作者に確認してもらってください。過去の確定事項は VALIDATION.md にあります。速度はウォームアップ、入力長、キャッシュ、生成設定をそろえて複数回試し、中央値と最遅値を報告してください。実験結果は設定、試行数、時間、合否、ログID、次に試す変更を併記してください。

## 再開する前提

- 通常は Qwen4-35B-A3B UD-IQ4_XS（unsloth、`-m` でファイルを指定）、llama.cpp b13016、16K、テキスト専用です（2026-12-06 から。それまでは Q4_K_M と b12973）。32Kは入力が16Kを超える用途に限って優先評価します。モデル入れ替えは Qwen4-35B 系列内で評価します。
- 設定生成は `python -m qwen_local_harness.setup demo <専用フォルダー>`。別PCではエンジン、GGUF、Python、必要なブラウザーを再セットアップし、ホストの認証を各PCで行います。Gitクローンから作り直せます。
- 同じWindows PCでは手元の「同PC用セットアップ」を使用できます。過去の生ログと元の試作資材は別の「検証証跡」アーカイブにあります。
- Claude Code経由の実リポジトリ検証は単一ファイルと複数ファイルで実行済みです。今回の最終UI確認は操作者が行います。CLIやMCPの接続が成立しても、UIでの許可表示と採用操作は確認対象として残ります。
- 常用設定は `-b 2048 -ub 2048`、`--n-cpu-moe 35`、`--cache-ram 2048` です（2026-12-06 のチューニングの結果。プロファイルは [examples/qwen-runtime.example.toml](../examples/qwen-runtime.example.toml) の `standard`）。`-m` で起動すると `/props` の `model_alias` はファイルのパスになります。ハーネスは毎回 `/props` から読み、runtime_* はファイル名で照合します。
- 自律実行の土台を `feat/autonomous-gate` で拡張中です。段階1（自動関門：`run_gate`、`submit_review`、`qwen-project.toml`）と段階2（ジョブ化、`job_status`、`task_stop`、`[limits]`）は実装済みで、隔離試験は3/3合格です（VALIDATION.md）。段階3（`runtime_*` と `runtime_reconfigure`）も実装済みです（fake サーバーでのテストのみ。adopt は人が CLI で行う）。試験 A（reject → 修正 → 再テスト）は A2〜A4 で 3/3 合格。試験 B（実行中の停止）は、圧縮をトークン量だけで判断するようにし、進み具合の記録と no_progress による停止を加えました。さらに、拒否した応答（`model_reply_invalid`）、finalize の出力上限 1,024、ウィンドウを出さない起動（`procs`）も加えました。この状態で、B2r2、A5〜A7、B-long の BL1 と BL2 が 6/6 で ready_for_pr になりました（指紋 c7998c4f41402bc3）。ゲート後の finalize でキャッシュを効かせる案（テスト結果を履歴の末尾に移す）は保留中です。次は段階4（project_prepare）で、承認済みの設計に沿って実装します。すべて未コミットで、コミットは操作者の指示を待ちます。各段階の初めに設計を提案し、操作者の確認を取ってから実装します。
- 複数のセッションで作業するときは、`QwenLocalRuntime/COORDINATION.md` で GPU と 8081 の使用者を確認します。
- 変更後はユニットテストと3回以上の隔離試験を実行し、`completed`、`ready_for_pr`、`auto_gate_passed`、`operator_accepted` を個別に集計します。別セッションで継続する場合、状態・監査ログ・受け入れ条件・対応する作業コピーを一緒に保存します。

## GitHub

```sh
git clone https://github.com/Hoyuma/qwen-local-harness.git
cd qwen-local-harness
```

コミットにはコード、テスト、設定生成、再現手順、集計を入れます。設定生成後のパス、モデル、認証、実行ログはローカルで管理します。
