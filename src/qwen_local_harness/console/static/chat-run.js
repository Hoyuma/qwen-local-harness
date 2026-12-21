// One budget unit is one requested operation, never a whole batch of calls.
export const purposes = {
  daily: ["日常チャット", 12], quick: ["簡単な調査", 32],
  project: ["プロジェクト調査", 64], development: ["本格的な開発・分析", 128],
};
export function budget(settings) {
  const key = Object.hasOwn(purposes, settings.purpose) ? settings.purpose : "daily";
  const limits = {};
  for (const [id, [, fallback]] of Object.entries(purposes)) {
    const n = settings.limits?.[id];
    limits[id] = Number.isInteger(n) && n >= 1 && n <= 256 ? n : fallback;
  }
  return {key, limits, limit: limits[key]};
}

function readKey(call) {
  const {name, arguments: args} = call.function;
  if (!["list_files", "read_file"].includes(name)) return null;
  try {
    const a = JSON.parse(args);
    return JSON.stringify([name, (a.path ?? ".").replace(/^(?:\.\/)+/, "") || ".",
      a.start ?? 1, a.count ?? 120]);
  } catch { return null; }
}

const notice = content => ({role:"user", content});
const summary = "ここでツール利用を終了します。ツールを呼ばず、タグも書かずに、確認できた結果を根拠とともにまとめ、未確認・未完了の作業と次の手順を明示してください。";
const retry = "前の出力は不正なツール呼び出しで、何も実行されていません。タグを書かず、必要なら利用可能なツールを正しい引数で1件だけ呼び出すか、文章で回答してください。";

// Preserve the current request, the system message and complete call/result pairs.
// Old results stay in the tool role even when compacted. Never promote file text to instructions.
export function compact(base, pairs) {
  const first = base[0]?.role === "system" ? 1 : 0;
  if (base.length > first + 1) {
    base.splice(first, 2 * Math.ceil((base.length - first - 1) / 4));
    return true;
  }
  if (!pairs.length) return false;
  if (pairs.length > 1) {
    const old = pairs.splice(0, Math.ceil((pairs.length - 1) / 2));
    const result = pairs[0][1];
    const notes = old.map(([m,t]) => [m.tool_calls[0].function.name, t.content.slice(0, 180)]);
    result.content = JSON.stringify({earlier_results:notes.slice(-12), latest:result.content.slice(0, 4000)});
    return true;
  }
  const last = pairs[0][1];
  if (last.content.length <= 256) return false;
  last.content = last.content.slice(0, Math.floor(last.content.length / 2)) + "\n…（一部省略）";
  return true;
}

function fallback(steps) {
  const ok = steps.filter(s => s.status === "ok");
  return "確認結果\n\nツール実行成功 " + ok.length + " 件。詳細は実行履歴を確認してください。\n\n" +
    ok.slice(-8).map(s => "・" + s.name + "　" + String(s.summary).slice(0,120)).join("\n") +
    "\n\n未完了\n\n回答を正しく生成できませんでした。依頼全体の完了は未確認です。";
}

// The UI owns approvals, cancellation and persistence. No tool request survives a pause unexecuted.
export async function investigate(answer, base, settings, io, decision) {
  const pairs = answer.resume?.pairs || [];
  const reads = new Map();
  const {limit} = budget(settings);
  let final = decision === "summary", invalid = 0, correction = "";
  let left = final ? 0 : limit;
  async function continued() {
    const paused = answer.resume;
    delete answer.resume;
    answer.status = "running";
    try { await io.continued?.(); }
    catch (error) { answer.resume = paused; throw error; }
  }
  answer.total = answer.steps.length + left;
  answer.text = "";
  answer.stop = null;
  answer.error = "";
  if (decision === "continue") await continued();
  for (;;) {
    io.check();
    if (!left && !final) {
      answer.resume = {pairs, folder:settings.folder, mode:settings.mode, web:settings.web};
      answer.status = "limit";
      const choice = await io.ask();
      io.check();
      if (choice === "continue") {
        left = limit;
        answer.total += limit;
        await continued();
        io.check();
      } else if (choice === "summary") final = true;
      else throw new Error("続行を中止しました。");
    }
    answer.status = "running";
    answer.summarizing = final;
    io.refresh();
    const extra = final ? [notice(summary + correction)] : correction ? [notice(correction)] : [];
    const messages = [...base, ...pairs.flat(), ...extra];
    if (messages.length > 400) {
      if (!compact(base, pairs)) throw new Error("メッセージ数が上限を超えました。");
      answer.compactions = (answer.compactions || 0) + 1;
      reads.clear();
      continue;
    }
    const r = await io.request(messages, final);
    io.check();
    answer.usage = {used:r.prompt_tokens, limit:r.context_limit};
    io.refresh();
    if (r.status === "context_length_exceeded") {
      if (!compact(base, pairs)) throw new Error("履歴を圧縮しても入力と出力枠が収まりません。依頼を短くするか、出力枠を減らしてください。");
      answer.compactions = (answer.compactions || 0) + 1;
      reads.clear();
      continue;
    }
    const m = r.message, calls = m.tool_calls || [];
    if (r.problems?.length || calls.length > 1 || (final && calls.length) ||
        (!calls.length && !m.content?.trim())) {
      if (++invalid > 2) {
        if (!answer.steps.length) throw new Error("ツール呼び出し形式を修正できませんでした。もう一度送信してください。");
        answer.text = fallback(answer.steps);
        answer.stop = "invalid";
        answer.resume = {pairs, folder:settings.folder, mode:settings.mode, web:settings.web};
        break;
      }
      answer.retries = (answer.retries || 0) + 1;
      correction = final ? " 前の出力は無効でした。必ず文章だけで回答してください。".repeat(invalid) :
        retry + (invalid > 1 ? " 形式を再確認してください。" : "");
      continue;
    }
    if (!calls.length) {
      answer.text = m.content;
      answer.stop = r.finish_reason;
      break;
    }
    invalid = 0;
    correction = "";
    const call = calls[0], key = readKey(call);
    let content;
    if (key && reads.get(key) >= 2) {
      answer.steps.push({name:call.function.name, summary:JSON.parse(call.function.arguments).path ?? ".",
        status:"repeat", result:"同じ範囲を2回読み取り済みです。"});
      content = JSON.stringify({error:"Already read twice. Use previous results, inspect another range or answer now."});
    } else {
      content = await io.execute(call);
      if (key && answer.steps.at(-1).status === "ok") reads.set(key, (reads.get(key) || 0) + 1);
      if (["write","command"].includes(answer.steps.at(-1).category)) reads.clear();
    }
    pairs.push([m, {role:"tool", tool_call_id:call.id, content}]);
    left--;
  }
  answer.status = "done";
  answer.summarizing = false;
}
