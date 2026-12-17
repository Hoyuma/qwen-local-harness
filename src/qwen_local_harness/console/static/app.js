// The operator console (C1, read only). Values are written with textContent only, never as HTML.
const $ = (id) => document.getElementById(id);
const state = { view: "overview", csrf: sessionStorage.getItem("qwen-console-csrf"), task: null, status: null,
  auditFilter: { n: "100", names: "", actors: "" } };

// --- small DOM helpers -----------------------------------------------------------------------
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat()) {
    if (child === undefined || child === null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}
const text = (value) => value === undefined || value === null || value === "" ? "—" :
  typeof value === "object" ? JSON.stringify(value) : String(value);
const json = (value) => el("pre", {}, JSON.stringify(value, null, 2));
const card = (title, ...body) => el("section", { class: "card" }, el("h2", {}, title), ...body);
const when = (seconds) => seconds ? new Date(seconds * 1000).toLocaleString("ja-JP") : "—";
const ago = (seconds) => seconds === undefined || seconds === null ? "—" :
  seconds < 90 ? `${Math.round(seconds)} 秒` : `${Math.round(seconds / 60)} 分`;
function kv(pairs) {
  return el("dl", { class: "kv" }, pairs.filter(Boolean).flatMap(([key, value]) =>
    [el("dt", {}, key), el("dd", {}, value instanceof Node ? value : text(value))]));
}
function table(columns, rows, onClick, selected) {
  return el("table", {},
    el("thead", {}, el("tr", {}, columns.map(([label]) => el("th", {}, label)))),
    el("tbody", {}, rows.length ? rows.map((row) => el("tr", {
      class: [onClick ? "click" : "", selected && selected(row) ? "selected" : ""].join(" ").trim() || null,
      tabindex: onClick ? 0 : null,
      onkeydown: onClick ? e => { if (e.key === "Enter") onClick(row); } : null,
      onclick: onClick ? () => onClick(row) : null },
      columns.map(([, get]) => { const value = get(row); return el("td", {}, value instanceof Node ? value : text(value)); })))
      : [el("tr", {}, el("td", { colspan: columns.length, class: "muted" }, "（なし）"))]));
}
const GOOD = ["running", "ready_for_pr", "completed", "operator_accepted", "passed", "approve", "done", "succeeded"];
const BAD = ["halted", "failed", "orphaned", "unavailable_task", "interrupted_write", "rollback_failed", "reject",
  "stopped", "worker_error", "error"];
const tag = (value) => el("span", { class: "tag " + (GOOD.includes(value) ? "ok" : BAD.includes(value) ? "bad" : "warn") }, text(value));

// --- talking to the console server ------------------------------------------------------------
async function api(path) {
  const response = await fetch(path, { credentials: "same-origin" });
  if (response.status === 401) throw new Error("login_required");
  if (!response.ok) throw new Error(`${response.status} ${await response.text()}`);
  return response.json();
}
async function post(path, body) {
  return fetch(path, { method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-Qwen-Console": state.csrf || "login" },
    body: JSON.stringify(body || {}) });
}
async function login() {
  // #k=<one-time value>, optionally &view=<screen>[/<task id>] to open that screen after login.
  const match = location.hash.match(/^#k=([A-Za-z0-9_-]+)(?:&view=([a-z]+(?:\/[0-9a-f-]{36})?))?$/);
  history.replaceState(null, "", match && match[2] ? "/#/" + match[2] : "/");   // the value leaves the address bar at once
  if (!match) return;
  const response = await post("/login", { key: match[1] });
  if (response.ok) {
    state.csrf = (await response.json()).csrf;
    sessionStorage.setItem("qwen-console-csrf", state.csrf);
  }
}
function loginNeeded() {
  $("view").replaceChildren(card("ログインが必要です",
    el("p", {}, "この窓の一度だけの値は使われたか、期限（60 秒）が切れました。"),
    el("p", {}, "操作画面をもう一度起動してください（起動中なら、新しい窓が開きます）。"),
    el("pre", {}, "pythonw -m qwen_local_harness.console --home <runtime のフォルダー>")));
}

// --- the band at the top ------------------------------------------------------------------------
function band(status) {
  const server = status.server;
  const up = server.status === "running";
  const props = server.props || {};
  const model = props.model ? String(props.model).split(/[\\/]/).pop() : "";
  $("band-server").textContent = `サーバー：${up ? "動作中" : server.status === "stopped" ? "停止" : "状態未確認"}${up && props.n_ctx ? `（n_ctx ${props.n_ctx}${model ? "、" + model : ""}）` : ""}`;
  $("band-server").className = "pill " + (up ? "ok" : "bad");
  $("band-owner").textContent = `GPU の使用者：${server.gpu_owner || "（不明）"}`;
  $("band-jobs").textContent = `実行中のジョブ：${status.running.length}`;
  $("band-jobs").className = "pill" + (status.running.length ? " warn" : "");
  $("band-attention").textContent = `注意：${status.attention.length}`;
  $("band-attention").className = "pill" + (status.attention.length ? " bad" : " ok");
  $("band-webui").href = status.webui;
  $("band-webui").textContent = "llama.cpp の Web UI";
  $("band-webui-note").hidden = !status.running.length;
  $("band-webui-note").textContent = "※ジョブの実行中です。Web UI で話すと、ジョブの速度とキャッシュに響きます";
  $("band-time").textContent = "更新 " + new Date(status.time * 1000).toLocaleTimeString("ja-JP");
}

// --- the five screens -----------------------------------------------------------------------------
const views = {};

views.system = async () => {
  const status = state.status || await api("/api/status");
  const server = status.server;
  const config = status.config;
  const blocks = [];
  if (!config.loaded) {
    blocks.push(el("div", { class: config.error ? "note bad" : "note info" },
      config.error ? `runtime の設定を読めません：${config.error}` :
        `runtime の設定（qwen-runtime.toml）がありません。いまは ${server.base_url} の /health と /props だけを読んでいます。`,
      el("br"), `作り方：ハーネスの ${config.example} を ${status.home}\\qwen-runtime.toml に写し、[guard] の owner_file を直します。`));
  }
  blocks.push(el("div", { class: "grid" },
    card("サーバー", kv([
      ["状態", tag(server.status)], ["URL", server.base_url],
      ["管理", server.managed ? "ハーネスが管理" : server.external ? "外部（Start-Qwen.ps1 など）" : "—"],
      ["プロファイル", server.profile], ["n_ctx", server.props && server.props.n_ctx],
      ["モデル", server.props && server.props.model], ["ビルド", server.props && server.props.build],
      ["スロット", server.props && server.props.slots],
      ["VRAM", server.vram ? `${server.vram.used_mib} / ${server.vram.total_mib} MiB` : null],
      ["最後の変更", server.last_change ? `${server.last_change.name}（${server.last_change.actor}、${when(server.last_change.at)}）` : null]])),
    card("GPU と設定", kv([
      ["GPU の使用者", server.gpu_owner || "（gpu-owner.txt を読めません）"], ["使用者のファイル", status.owner_file],
      ["runtime の設定", config.path || "（なし）"], ["フォルダー", status.home],
      ["プロジェクト", status.counts.projects], ["タスク", status.counts.tasks]]))));
  blocks.push(card(`実行中のジョブ（${status.running.length}）`, table([
    ["プロジェクト", (r) => r.project], ["タスク", (r) => r.task_id.slice(0, 8)], ["種類", (r) => r.running_job.kind],
    ["段", (r) => r.tier], ["ステップ", (r) => r.running_job.progress.steps ?? r.steps],
    ["経過", (r) => ago(r.running_job.progress.elapsed_seconds)],
    ["最後の進み", (r) => ago(r.running_job.progress.seconds_since_progress) + " 前"],
    ["最後の操作", (r) => (r.running_job.progress.last_action || {}).name]],
    status.running, (r) => openTask(r.task_id))));
  blocks.push(card(`注意（${status.attention.length}）`, table([
    ["種類", (n) => tag(n.kind)], ["プロジェクト", (n) => n.project], ["タスク", (n) => n.task_id && n.task_id.slice(0, 8)],
    ["内容", (n) => n.text]], status.attention, (n) => n.task_id && openTask(n.task_id))));
  return blocks;
};

views.server = async () => {
  const info = await api("/api/server");
  const blocks = [];
  if (state.status?.service && !info.config_error && info.profiles) blocks.push(await settingsPanel());
  if (info.config_error) blocks.push(el("div", { class: "note bad" }, `runtime の設定を読めません：${info.config_error}`));
  const status = info.status;
  blocks.push(el("div", { class: "grid" },
    card("状態（/health と /props）", kv([
      ["状態", tag(status.status)], ["URL", status.base_url], ["外部", status.external ? "はい" : "いいえ"],
      ["管理", status.managed ? "はい" : "いいえ"], ["adopt", status.adopted ? "はい" : null],
      ["プロファイル", status.profile], ["プロセス", status.process && status.process.pid],
      ["props", status.props ? json(status.props) : status.props_error]])),
    card("直近の速度（監査ログの timings、モデルは使いません）", kv([
      ["サンプル数", info.speed.samples], ["入力の処理（トークン/秒）", info.speed.prompt_per_second],
      ["生成（トークン/秒）", info.speed.predicted_per_second], ["最新", when(info.speed.latest_at)]]))));
  const listening = info.find_server.listening || [];
  blocks.push(card(`ポート ${info.find_server.port} で待ち受けているプロセス`, listening.length ? listening.map((item) => el("div", {},
    kv([["PID", item.pid], ["実行ファイル", item.executable], ["コマンド行", item.command_line],
      ["読み取った値", json(item.values)]]),
    item.candidates.length ? table([["候補のプロファイル", (c) => c.profile], ["一致", (c) => c.matches ? tag("passed") : tag("違いあり")],
      ["違い", (c) => Object.keys(c.differences).length ? JSON.stringify(c.differences) : "なし"]], item.candidates)
      : el("p", { class: "muted small" }, "（runtime の設定がないので、プロファイルとは照合していません）")))
    : el("p", { class: "muted" }, "待ち受けているプロセスはありません")));
  if (info.profiles) {
    const rows = Object.entries(info.profiles.profiles).map(([name, p]) => ({ name, ...p }));
    blocks.push(card("プロファイル（表示だけ）", table([["名前", (p) => p.name], ["モデル", (p) => p.model], ["ctx", (p) => p.ctx],
      ["batch", (p) => p.batch], ["ubatch", (p) => p.ubatch], ["n_cpu_moe", (p) => p.n_cpu_moe], ["parallel", (p) => p.parallel],
      ["追加の引数", (p) => p.extra_args.join(" ")]], rows),
      el("h3", {}, "再起動の上限"), json(info.profiles.rate_limit), el("h3", {}, "モデル"), json(info.models)));
  }
  blocks.push(card("値の上限（ハーネスが受け付ける範囲）", json(info.limits)));
  if (info.log) blocks.push(card("サーバーのログの末尾", el("p", { class: "muted small" }, info.log.path), el("pre", {}, info.log.tail)));
  return [...await views.system(), ...blocks];
};

const stage = t => t.running_job ? "実行中" : t.review_stage ?
  ({plan:"計画",implementation:"実装",result:"結果"})[t.review_stage] + " " + t.review_state : ({
  stale_approval:"承認後に変更あり",
  halted:"停止", interrupted_write:"書き込み中断", unavailable_task:"取得不可",
  paused:"一時停止", ready_for_pr:"PR 作成可能", completed:"完了", operator_accepted:"採用済み"
})[t.status] || "未記録";
const link = (label, onclick) => el("button", {onclick, type:"button"}, label);
const titleOf = t => t.title || "目的未記録 · " + t.task_id.slice(0,8);
const development = rows => table([
  ["プロジェクト / 依頼", t => el("strong", {}, t.project, "  /  ", titleOf(t))],
  ["工程", t => tag(stage(t))], ["次の担当", t => t.next_actor || "未記録"], ["次の作業", t => t.plan_next || "未記録"],
  ["停止理由", t => t.running_job ? null : ({needs_guidance:"指示待ち",step_limit:"ステップ上限"})[t.pause_reason] || t.pause_reason], ["更新", t => when(t.updated_at)]
], rows, t => openTask(t.task_id));

views.overview = async () => {
  const {attention, counts, running, server} = state.status || await api("/api/status");
  const {tasks} = await api("/api/tasks");
  const queue = state.status?.service ? await control("queue") : null;
  const active = tasks.filter(t => t.running_job || !["completed","ready_for_pr","operator_accepted"].includes(t.status));
  return [el("small", {}, "ホーム　 /　 すべてのプロジェクト"),
    el("h1", {}, attention.length ? "あなたの確認が " + attention.length + " 件あります" : "確認事項なし"),
    ...attention.map(n => el("section", {class:"notice"}, tag("要確認"),
      el("strong", {}, n.project || n.kind, "　", tasks.find(t => t.task_id === n.task_id)?.title),
      el("p", {}, n.text === "needs_guidance" ? "次の指示が必要です。変更内容を確認してください。" : n.text), link("詳細を確認　→", () => n.task_id ? openTask(n.task_id) :
        show(["registry_error","project_error"].includes(n.kind) ? "projects" : "server")))),
    !counts.projects && card("最初のプロジェクトを登録", el("p", {}, "登録簿に作業フォルダーを追加し、README の接続手順で Claude Code または Codex に MCP を登録します。"), link("登録方法を見る", () => show("projects"))),
    card("進行中の開発　" + active.length, development(active.slice(0,6)), link("開発一覧へ　→", () => show("tasks"))),
    card("モデルの利用状況", tag(server.status), "　", server.props?.model,
      el("p", {}, "実行中のジョブ　", running.map(t => t.project + " / " + titleOf(t)).join("、") || "なし"),
      queue && el("p", {}, "生成中　",queue.active || "なし","　次の順番　", queue.waiting.join(" → ") || "なし"),
      link("モデル設定を見る", () => show("server")))];
};

views.tasks = async () => {
  if (state.task) {
    const cards = await taskDetail(state.task);
    const index = state.panel || 0;
    return [link("← 開発一覧", () => openTask(null)), cards[0],
      el("div", {class:"panels"}, cards.slice(1).map((c,i) =>
        link(c.querySelector("h2").textContent, () => { state.panel=i; render(); }))), cards[index+1]];
  }
  const {tasks} = await api("/api/tasks");
  const search = el("input", {placeholder:"依頼・プロジェクトを検索", value:state.filter || "", "aria-label":"開発を検索"});
  const result = el("div");
  search.oninput = () => {
    state.filter = search.value;
    result.replaceChildren(development(tasks.filter(t => (t.project + titleOf(t) + t.task_id).includes(state.filter))));
  };
  search.oninput();
  return [el("h1", {}, "開発"), card("依頼一覧", search, result)];
};

function planView(plan) {
  if (!plan) return el("p", { class: "muted" }, "（計画なし）");
  return el("div", {}, kv([["目的", plan.goal], ["次", plan.next]]),
    el("ol", { class: "plan" }, (plan.steps || []).map((step) => el("li", { class: step.status }, `[${step.status}] ${step.text}`))));
}

async function taskDetail(taskId) {
  const t = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
  const s = t.summary;
  const feedback=el("span",{role:"status"});
  const handoff=el("details",{},el("summary",{},"引き継ぎを確認"),
    el("p",{},"親 AI に貼り付けると外部に送信される場合があります。内容を確認してください。"));
  const preview=el("textarea",{rows:7,"aria-label":"引き継ぎ内容"},[
    t.project, "依頼 " + (t.flow?.request_id || t.task_id), "タスク " + t.task_id,
    (t.objective || "").slice(0,180), "状態 " + stage(s),
    ...["plan","implementation","result"].map(k=>k+" "+(t.flow?.[k]?.verdict||"未記録")+" "+(t.flow?.[k]?.sha256||"")),
    "次に workspace_task_status(task_id="+t.task_id+") で版と指摘を再確認"
  ].join("\n"));
  handoff.append(preview,action("確認した内容をコピー",feedback,async()=>{
    await navigator.clipboard.writeText(preview.value); feedback.textContent="コピーしました";
  }));
  const stop = mode => async()=>{
    const reason=prompt(mode==="now"?"強制停止します。書き込み中断の危険があります。理由を入力":"安全停止の理由を入力");
    if(reason) feedback.textContent=(await control("stop_task",{task_id:taskId,mode,reason})).status;
  };
  const f = state.auditFilter;
  const query = new URLSearchParams({ n: f.n || "100", names: f.names, actors: f.actors });
  let audit;
  try { audit = (await api(`/api/tasks/${encodeURIComponent(taskId)}/audit?${query}`)).events; }
  catch (error) { audit = [{ error: String(error.message) }]; }
  const input = (key, placeholder, size) => el("input", { value: f[key], placeholder, size,
    onchange: (event) => { f[key] = event.target.value.trim(); render(); } });
  return [
    card((t.objective || "目的未記録").slice(0,60), el("code", {}, t.task_id), handoff,
      state.status?.service && el("div",{},action("安全停止",feedback,stop("checkpoint")),
        action("再開",feedback,async()=>{feedback.textContent=(await control("resume_task",{task_id:taskId})).status;}),
        el("details",{},el("summary",{},"緊急操作"),action("強制停止",feedback,stop("now")))),feedback, kv([["プロジェクト", t.project], ["状態", tag(stage(s))], ["親の最終確認",when(s.last_received)], ["自律", s.autonomy],
      ["ステップ", s.steps], ["段", t.tier ? `${t.tier}${t.tier_fixed ? "（固定）" : ""}` : null], ["思考を使った回数", t.think_used],
      ["止まった理由", s.pause_reason], ["halted", s.halted], ["却下した応答（連続）", t.invalid_replies],
      ["書けるパス", t.write_paths], ["作業フォルダー", t.workspace], ["記録のフォルダー", t.run_dir]]),
      el("h3", {}, "目的"), el("pre", {}, text(t.objective))),
    card(`計画（更新 ${t.plan_updates || 0} 回）`, planView(t.plan)),
    card("変更差分",el("pre",{}, t.diff ?? "未記録"), t.diff_truncated && "差分の一部を表示しています"),
    card("ゲートとレビュー",
      t.flow && el("div", {}, el("h3", {}, "親 AI　", t.flow.parent), table([
        ["時刻", e => when(e.at)], ["工程", e => e.stage], ["判定", e => tag(e.verdict)],
        ["版", e => e.sha256], ["理由", e => e.reasons]], t.flow.events)) ,
      el("h3", {}, "待っているゲートの依頼"), s.behavior_request ? json(s.behavior_request) : el("p", { class: "muted" }, "なし"),
      el("h3", {}, "ゲートの結果（直近）"), table([["状態", (r) => tag(r.status)], ["通過", (r) => r.passed], ["失敗", (r) => r.failed],
        ["終了コード", (r) => r.exit_code], ["時間切れ", (r) => r.timed_out ? "はい" : "いいえ"],
        ["秒", (r) => r.duration_ms !== undefined ? (r.duration_ms / 1000).toFixed(1) : null],
        ["失敗の内容", (r) => r.failures && r.failures.length ? JSON.stringify(r.failures).slice(0, 300) : null]], t.behavior.results),
      el("h3", {}, "レビュー"), table([["判定", (r) => tag(r.verdict)], ["理由", (r) => r.reasons]], t.reviews),
      el("h3", {}, "変更"), s.changes && s.changes.length ? json(s.changes) : el("p", { class: "muted" }, "なし")),
    card("run_tests の結果", table([["状態", (r) => tag(r.status)], ["通過", (r) => r.passed], ["失敗", (r) => r.failed],
      ["時間切れ", (r) => r.timed_out ? "はい" : "いいえ"], ["キャッシュ", (r) => r.cached ? "はい" : "いいえ"],
      ["秒", (r) => r.duration_ms !== undefined ? (r.duration_ms / 1000).toFixed(1) : null]], t.run_tests)),
    card("思考と、却下した応答",
      el("h3", {}, "思考"), table([["ステップ", (r) => r.step], ["要求", (r) => r.requested], ["思考のトークン", (r) => r.tokens],
        ["終わり方", (r) => r.finish_reason]], t.thinking),
      el("h3", {}, "却下した応答"), table([["ステップ", (r) => r.step], ["理由", (r) => r.reason], ["終わり方", (r) => r.finish_reason],
        ["内容", (r) => text(r.content).slice(0, 200)]], t.rejected_replies)),
    card("ジョブ（新しい順）", table([["ジョブ", (j) => j.job_id.slice(0, 8)], ["種類", (j) => j.kind], ["状態", (j) => tag(j.status || j.job_status)],
      ["ジョブの状態", (j) => j.job_status], ["作成", (j) => when(j.created_at)], ["終了", (j) => when(j.finished_at)]], t.jobs),
      t.stop_requests.length ? [el("h3", {}, "停止の依頼"), json(t.stop_requests)] : null),
    card("監査ログの末尾", el("div", { class: "toolbar" }, "件数", input("n", "100", 4), "name", input("names", "例：edit_file,run_tests", 24),
      "actor", input("actors", "例：qwen,harness", 16)),
    table([["name", (e) => e.name], ["actor", (e) => e.actor], ["内容", (e) => JSON.stringify(e.result ?? e.arguments ?? e).slice(0, 400)]],
      [...audit].reverse())),
  ];
}

function openTask(taskId) { state.panel = 0; state.task = taskId; show("tasks"); }

views.records = async () => {
  const r = await api("/api/records");
  const {tasks} = await api("/api/tasks");
  const blocks = [card("依頼別の最終ジョブ", table([["時刻", t => when(t.last_job.created_at)],
    ["依頼", titleOf], ["プロジェクト", t => t.project], ["種別", t => t.last_job.kind],
    ["結果", t => tag(t.last_job.status)]], tasks.filter(t => t.last_job), t => openTask(t.task_id)))];
  if (r.config_error) blocks.push(el("div", { class: "note bad" }, `runtime の設定を読めません：${r.config_error}`));
  blocks.push(card("runtime の監査ログ（新しい順）", el("p", { class: "muted small" }, r.runtime_log || "runtime の設定がないので、監査ログはありません"),
    table([["日時", (e) => when(e.at)], ["操作", (e) => e.name], ["actor", (e) => e.actor], ["理由", (e) => e.reason],
      ["結果", (e) => e.result && tag(e.result.status)]], [...r.runtime].reverse())));
  blocks.push(card("GPU の使用者の履歴（新しい順）", el("p", { class: "muted small" }, r.owner_history_file),
    table([["日時", (e) => when(e.at)], ["前", (e) => e.from], ["後", (e) => e.to], ["actor", (e) => e.actor], ["理由", (e) => e.reason]],
      [...r.owner_history].reverse())));
  return blocks;
};

views.projects = async () => {
  const p = await api("/api/projects");
  const blocks = [];
  if (!p.exists) {
    blocks.push(el("div", { class: "note info" }, `登録簿がありません：${p.registry}`, el("br"),
      "C1 では、登録簿は人が手で書きます（画面からは足せません）。次の形で作ってください。"), el("pre", {}, p.example));
  }
  if (p.error) blocks.push(el("div", { class: "note bad" }, `登録簿を読めません：${p.error}`));
  blocks.push(card(`プロジェクト（${p.projects.length}）`, el("p", { class: "muted small" }, p.registry),
    table([["名前", (x) => x.name], ["形式", (x) => x.layout], ["自律", (x) => x.autonomy], ["タスク", (x) => x.tasks],
      ["設定", (x) => x.config_exists ? "あり" : x.config ? "なし" : "—"], ["draft", (x) => x.draft ? "あり" : null],
      ["親フォルダー", (x) => x.parent], ["問題", (x) => x.error || x.config_error ? tag("error") : null]], p.projects)));
  for (const x of p.projects) {
    blocks.push(card(x.name, kv([["親フォルダー", x.parent], ["形式", x.layout], ["sessions", x.sessions],
      ["作業フォルダー", x.workspace], ["プロジェクトの設定", x.config], ["autonomy", x.autonomy],
      ["[runtime]", x.runtime ? json(x.runtime) : null], ["基準", x.criteria], ["サーバー", x.base_url],
      ["問題", x.error || x.config_error]])));
  }
  return blocks;
};

// --- navigation and refresh -------------------------------------------------------------------
let revision = 0;
function offline() {
  $("error").hidden = false;
  $("error").replaceChildren("取得できません。最終確認 " + ($("band-time").textContent || "未確認"), link("再取得", async () => { await refreshBand(); render(); }));
}
async function render(auto=false) {
  const ticket = ++revision;
  try {
    if (auto && state.view==="tasks" && $("view").contains(document.activeElement)) return;
    const blocks = await views[state.view]();
    if (ticket !== revision) return;
    const view = $("view");
    if (auto && (view.contains(document.activeElement) || !getSelection().isCollapsed)) return;
    const old = [...view.querySelectorAll("details,pre,.card")].map(n => [n.open,n.scrollTop,n.scrollLeft]);
    const y = scrollY;
    view.replaceChildren(...blocks.filter(Boolean));
    if (auto) {
      view.querySelectorAll("details,pre,.card").forEach((n,i) => {
        if (old[i]) [n.open,n.scrollTop,n.scrollLeft] = old[i];
      });
      scrollTo(0,y);
    }
    if (state.online) $("error").hidden = true;
  } catch (error) {
    if (ticket !== revision) return;
    if (error.message === "login_required") loginNeeded();
    else offline();
  }
}
function show(view) {
  state.view = view; scrollTo(0,0);
  for (const button of document.querySelectorAll("nav#tabs button")) button.classList.toggle("active", button.dataset.view === view);
  history.replaceState(null, "", "/#/" + view + (view === "tasks" && state.task ? "/" + state.task : ""));
  render();
}
async function refreshBand() {
  state.online = false;
  try {
    state.status = await api("/api/status");
    band(state.status); state.online = true;
  } catch (error) {
    if (error.message === "login_required") loginNeeded(); else offline();
  }
}

async function start() {
  if (location.hash.startsWith("#k=")) await login();
  const route = location.hash.match(/^#\/(\w+)(?:\/([0-9a-f-]{36}))?$/);
  if (route && Object.hasOwn(views,route[1])) { state.view = route[1]; state.task = route[2] || null; }
  for (const button of document.querySelectorAll("nav#tabs button")) button.addEventListener("click", () => show(button.dataset.view));
  await refreshBand();
  if (state.status?.service) {
    for (const [name,label] of [["chat","チャット"],["apps","アプリ連携"]]) {
      $("tabs").append(el("button", {"data-view":name, onclick:()=>show(name)}, label));
    }
  }
  show(state.view);
  setInterval(async () => {
    await refreshBand();
    if (["overview", "tasks"].includes(state.view) && state.online) render(true);
  }, 5000);
  const beat = () => post("/api/heartbeat", {}).catch(() => {});
  beat();
  setInterval(beat, 60000);
}
// boot after registering all views

async function control(op, fields={}) {
  const reply = await post("/api/control", {op,...fields});
  const data = await reply.json();
  if (data.status==="context_length_exceeded") {
    throw new Error(`入力 ${data.prompt_tokens} ＋ 出力枠 ${data.max_tokens} が上限 ${data.context_limit} トークンを超えます。文書を分割するかモデル設定を変更してください。`);
  }
  if (!reply.ok) throw new Error(data.status || "取得失敗");
  return data;
}
function action(label, out, fn) {
  const button = link(label, async () => {
    button.disabled = true;
    try { await fn(); }
    catch (e) { out.textContent = "処理できませんでした　" + e.message; }
    finally { button.disabled = false; }
  });
  return button;
}
const select = (name, choices) => el("select", {"aria-label":name},
  choices.map(v => el("option",{value:v},v)));

async function settingsPanel() {
  const info = await control("runtime");
  const {changes} = await control("list");
  const profile = select("起動設定",info.allowed_profiles);
  for (const option of profile.options) {
    const params=info.profiles[option.value];
    if (params) option.textContent=option.value+"　"+params.ctx.toLocaleString("ja-JP")+" トークン";
  }
  if (info.allowed_profiles.includes(info.current?.profile)) profile.value=info.current.profile;
  const summary=el("p",{class:"muted"});
  function describe() {
    const p=info.profiles[profile.value];
    summary.textContent=p ? `入力と出力の合計上限 ${p.ctx}　batch / ubatch ${p.batch} / ${p.ubatch}　CPU MoE ${p.n_cpu_moe}` : "許可された設定がありません";
  }
  describe();
  profile.onchange=()=>{describe();out.replaceChildren();};
  const reason = el("input",{placeholder:"変更理由", "aria-label":"変更理由"});
  const out = el("div",{role:"status"});
  const preview = async (mode,operation) => {
    const body = {profile:profile.value,action:operation,when:mode,reason:reason.value};
    if (!body.reason.trim()) throw Error("理由を入力してください");
    const plan = await control("preview",body);
    out.replaceChildren(kv([["現在",json(info.current)],["変更案",operation==="stop"?"停止":json(plan.params)],
      ["再起動",plan.restart?"必要":"不要"],["使用中",plan.busy?"はい":"いいえ"],["再試行まで",plan.rate.retry_after_seconds+" 秒"]]));
    if(mode==="checkpoint") out.append(el("p",{},"実行中の開発ジョブを区切りで一時停止します。再開は手動です。"));
    const key = crypto.randomUUID();
    out.append(action("この内容で確定",out,async()=>{
      const r=await control("change",{...body,key,expected_revision:plan.revision});
      out.textContent=r.status;
      await render();
    }));
  };
  return card("起動設定の変更",el("p",{},info.running?"稼働中":"停止中","　GPU 使用者　",info.owner),
    summary,profile,reason,el("br"),action("起動・変更を確認",out,()=>preview("now","apply")),
    action("空き次第の変更を確認",out,()=>preview("when_idle","apply")),
    action("区切りで停止して変更",out,()=>preview("checkpoint","apply")),
    action("停止を確認",out,()=>preview("now","stop")),out,
    el("h3",{},"予約と結果"),link("更新",()=>render()),
    changes.map(c=>el("p",{},c.profile,"　",c.client,"　",tag(c.status),"　期限 ",when(c.expires),
      c.status==="waiting" && action("取消",out,async()=>{await control("cancel",{id:c.id}); render();}))));
}

views.apps = async () => {
  const data=await control("list");
  const name=el("input",{placeholder:"アプリ名","aria-label":"アプリ名"});
  const scope=select("権限",["inference","runtime.read","runtime.write"]);
  const rpm=el("input",{type:"number",value:10,min:1,max:120,"aria-label":"毎分上限"});
  const out=el("div",{role:"status"});
  return [el("h1",{},"アプリ連携"),card("この PC のテキスト生成",kv([["ベース URL",data.url],["モデル ID",data.model]]),
    el("p",{},"画像・OCR・ツール呼び出しは対象外です。管理用のキーは生成に使えません。"),
    action("設定値をコピー",out,async()=>{await navigator.clipboard.writeText(data.url+"\n"+data.model); out.textContent="コピーしました";})),
    card("キーを発行",name,scope," 毎分 ",rpm,action("発行",out,async()=>{
      const result=await control("issue",{name:name.value,scope:scope.value,rpm:Number(rpm.value)});
      out.replaceChildren("今回だけ表示します。保存後に閉じてください。",el("pre",{},result.token),link("閉じる",()=>render()));
    }),out),
    card("登録済みのアプリ",data.clients.map(c=>el("p",{},c.name,"　",tag(c.scope),"　毎分 ",c.rpm," 回　",
      action("失効",out,async()=>{if(confirm(c.name+" のキーを失効しますか？")){await control("revoke",{id:c.id}); render();}})))),
    card("常駐サービス",action("操作画面と API を終了",out,async()=>{
      if(confirm("モデルは別に停止してください。操作画面と API を終了しますか？")){
        await control("shutdown"); $("view").replaceChildren("終了を要求しました。この窓を閉じてください。");
      }
    })),
    card("直近の利用",table([["日時",r=>when(r.at)],["依頼元",r=>data.clients.find(c=>c.id===r.client)?.name||r.client],
      ["操作",r=>r.kind],["結果",r=>tag(r.status)]],data.usage))];
};

function conversation(turns=[],temporary=false) {
  return {id:crypto.randomUUID(),temporary,turns:structuredClone(turns),draft:""};
}
let chat, pending=false, cancel=false, chatError="";
async function saveChat() {
  if (!chat.temporary) await control("save",{chat:{...chat,draft:""}});
}
function context(turns) {
  return turns.flatMap(t=>[{role:"user",content:t.prompt},{role:"assistant",content:t.answers[t.pick].text}]);
}
async function generate(count,retry=false) {
  if (pending) return;
  const last=chat.turns.at(-1);
  if (!retry && (!chat.draft.trim() || (last && last.pick==null))) return;
  const turn=retry?last:{prompt:chat.draft,answers:[],pick:null};
  if (!retry) { chat.turns.push(turn); chat.draft=""; }
  pending=true; cancel=false; chatError="";
  const messages=[...context(chat.turns.slice(0,-1)),{role:"user",content:turn.prompt}];
  try {
    for(let i=0;i<count && !cancel;i++) {
      pending=(i+1)+" / "+count+"　順番待ち・生成中";
      if(state.view==="chat") await render();
      const r=await control("chat",{messages,model:"qwen-local",temperature:0.7,max_tokens:512});
      turn.answers.push({text:r.choices[0].message.content,elapsed:r.elapsed,stop:r.choices[0].finish_reason});
      if(count===1 && turn.answers.length===1) turn.pick=0;
      await saveChat();
    }
  } catch(e) { chatError=e.message; }
  finally { pending=false; if(state.view==="chat") render(); }
}
views.chat = async () => {
  const {chats}=await control("history");
  chat ||= conversation();
  const input=el("textarea",{rows:4,placeholder:"メッセージを入力","aria-label":"メッセージ",
    oninput:e=>chat.draft=e.target.value},chat.draft);
  const count=select("生成数",["1","2","3","4","5"]);
  function open(next) {
    if (pending) return;
    input.disabled=true;
    chat=next;
    chatError="";
    render();
  }
  const last=chat.turns.at(-1);
  return [el("h1",{},"ローカルチャット"),
    card("会話",link("＋ 新しい会話",()=>open(conversation())),link("一時会話",()=>open(conversation([],true))),
      chats.map(c=>link(c.turns[0]?.prompt.slice(0,24)||"会話",()=>open(c))),
      el("p",{},chat.temporary?"一時会話 · 画面のメモリ内のみ":"保存先　ホームフォルダー内 clients.sqlite3",
        "　履歴 ",new Blob([JSON.stringify(chat.turns)]).size," B　外部 AI への自動転送なし"),
      !pending && link("この会話を削除",async()=>{if(confirm("会話を削除しますか？")){
        if(!chat.temporary) await control("delete",{id:chat.id}); open(conversation());}})),
    ...chat.turns.map((t,n)=>card(t.prompt,el("div",{class:"answers"},t.answers.map((a,i)=>
      el("section",{class:t.pick===i?"chosen":""},el("strong",{},"案 "+(i+1)+(t.pick===i?"　✓ 採用":"")),
        el("pre",{},a.text),el("small",{},a.elapsed+" 秒　"+a.stop),
        !pending && t===last && link("採用",async()=>{t.pick=i; await saveChat();render();}),
        !pending && link("この案から分岐",()=>{const next=conversation(chat.turns.slice(0,n+1),chat.temporary);
          next.turns[n].pick=i;open(next);})))))),
    card("Qwen Local　·　"+(state.status?.server?.props?.n_ctx || "上限未確認")+"　·　temperature 0.7　·　最大 512 トークン",
      chatError && el("p",{role:"alert"},chatError),input,el("br"),"生成数 ",count,
      pending ? el("span",{},pending,link("残りを中止",()=>{cancel=true;})) :
        [last && last.pick==null ? " 採用する案を選んでください" : link("送信",()=>generate(+count.value)),
          last && link("再生成",()=>generate(+count.value,true))])];
};
start();
