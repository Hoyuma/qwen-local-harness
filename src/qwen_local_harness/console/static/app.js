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
  $("band-server").textContent = `サーバー：${up ? "動作中" : "停止"}${up && props.n_ctx ? `（n_ctx ${props.n_ctx}${model ? "、" + model : ""}）` : ""}`;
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

views.overview = async () => {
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
  return blocks;
};

views.tasks = async () => {
  const list = await api("/api/tasks");
  const detail = state.task ? await taskDetail(state.task) : [card("タスクの詳細", el("p", { class: "muted" }, "左の一覧からタスクを選んでください"))];
  return [el("div", { class: "split" }, card(`タスク（${list.tasks.length}）`, table([
    ["プロジェクト", (t) => t.project], ["タスク", (t) => t.task_id.slice(0, 8)], ["状態", (t) => tag(t.status)],
    ["段", (t) => t.tier], ["ステップ", (t) => t.steps], ["ジョブ", (t) => t.running_job ? tag("running") : (t.last_job || {}).status],
    ["更新", (t) => when(t.updated_at)]], list.tasks, (t) => openTask(t.task_id), (t) => t.task_id === state.task)),
  el("div", {}, detail))];
};

function planView(plan) {
  if (!plan) return el("p", { class: "muted" }, "（計画なし）");
  return el("div", {}, kv([["目的", plan.goal], ["次", plan.next]]),
    el("ol", { class: "plan" }, (plan.steps || []).map((step) => el("li", { class: step.status }, `[${step.status}] ${step.text}`))));
}

async function taskDetail(taskId) {
  const t = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
  const s = t.summary;
  const f = state.auditFilter;
  const query = new URLSearchParams({ n: f.n || "100", names: f.names, actors: f.actors });
  let audit;
  try { audit = (await api(`/api/tasks/${encodeURIComponent(taskId)}/audit?${query}`)).events; }
  catch (error) { audit = [{ error: String(error.message) }]; }
  const input = (key, placeholder, size) => el("input", { value: f[key], placeholder, size,
    onchange: (event) => { f[key] = event.target.value.trim(); render(); } });
  return [
    card(`タスク ${t.task_id}`, kv([["プロジェクト", t.project], ["状態", tag(s.status)], ["自律", s.autonomy],
      ["ステップ", s.steps], ["段", t.tier ? `${t.tier}${t.tier_fixed ? "（固定）" : ""}` : null], ["思考を使った回数", t.think_used],
      ["止まった理由", s.pause_reason], ["halted", s.halted], ["却下した応答（連続）", t.invalid_replies],
      ["書けるパス", t.write_paths], ["作業フォルダー", t.workspace], ["記録のフォルダー", t.run_dir]]),
      el("h3", {}, "目的"), el("pre", {}, text(t.objective))),
    card(`計画（更新 ${t.plan_updates || 0} 回）`, planView(t.plan)),
    card("ゲートとレビュー",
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

function openTask(taskId) { state.task = taskId; show("tasks"); }

views.records = async () => {
  const r = await api("/api/records");
  const blocks = [];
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
let rendering = false;
async function render() {
  if (rendering) return;
  rendering = true;
  try {
    const blocks = await views[state.view]();
    $("view").replaceChildren(...blocks);
  } catch (error) {
    if (error.message === "login_required") loginNeeded();
    else $("view").replaceChildren(el("div", { class: "note bad" }, `読み込めませんでした：${error.message}`));
  } finally {
    rendering = false;
  }
}
function show(view) {
  state.view = view;
  for (const button of document.querySelectorAll("nav#tabs button")) button.classList.toggle("active", button.dataset.view === view);
  history.replaceState(null, "", "/#/" + view + (view === "tasks" && state.task ? "/" + state.task : ""));
  render();
}
async function refreshBand() {
  try {
    state.status = await api("/api/status");
    band(state.status);
  } catch (error) {
    if (error.message === "login_required") loginNeeded();
  }
}

async function start() {
  if (location.hash.startsWith("#k=")) await login();
  const route = location.hash.match(/^#\/(\w+)(?:\/([0-9a-f-]{36}))?$/);
  if (route && views[route[1]]) { state.view = route[1]; state.task = route[2] || null; }
  for (const button of document.querySelectorAll("nav#tabs button")) button.addEventListener("click", () => show(button.dataset.view));
  await refreshBand();
  show(state.view);
  setInterval(async () => {
    await refreshBand();
    if (["overview", "tasks"].includes(state.view) && !document.activeElement.matches("input")) render();
  }, 5000);
  const beat = () => post("/api/heartbeat", {}).catch(() => {});
  beat();
  setInterval(beat, 60000);
}
start();
