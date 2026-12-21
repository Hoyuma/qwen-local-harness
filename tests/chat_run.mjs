import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
const src = readFileSync(new URL("../src/qwen_local_harness/console/static/chat-run.js", import.meta.url));
const {investigate, budget, compact} = await import("data:text/javascript;base64," + src.toString("base64"));

const config = {mode:"read", folder:"folder", web:false, limits:{daily:1}};
const base = () => [{role:"system",content:"system"},{role:"user",content:"goal"}];
const call = (name="read_file", start=1) => ({role:"assistant",tool_calls:[
  {id:"r"+start,function:{name,arguments:JSON.stringify({path:"a.md",start})}}]});
const ok = {role:"assistant",content:"ok"};
const bad = {role:"assistant",content:"<tool_call>bogus</tool_call>"};
function fixture(replies, choices=[]) {
  const answer = {steps:[]}, requests=[], executed=[], pauses=[];
  const io = {
    check(){}, refresh(){},
    async ask(){ pauses.push(structuredClone(answer)); assert.ok(choices.length); return choices.shift(); },
    async request(messages,final){
      requests.push(structuredClone({messages,final}));
      assert.ok(replies.length);
      const m = replies.shift();
      return {message:m, problems:m===bad?["text"]:[], finish_reason:"stop",
        status:m?"completed":"context_length_exceeded", prompt_tokens:123, context_limit:456};
    },
    async execute(c){
      executed.push(c);
      answer.steps.push({name:c.function.name,status:"ok",category:c.function.name==="run_command"?"command":"read"});
      return "sample";
    },
  };
  return {answer,requests,executed,pauses,io};
}

test("independent limits, including old chats and invalid input",()=>{
  assert.deepEqual(Object.values(budget({}).limits),[12,32,64,128]);
  assert.equal(budget({purpose:"quick",limits:{quick:41,daily:3}}).limit,41);
  for (const n of [0,-1,3.2,257,"64",null]) assert.equal(budget({limits:{daily:n}}).limit,12);
});
test("wait after each quota, only summarize on request, retry without tools",async()=>{
  const f=fixture([call(),call("read_file",21),bad,ok],["continue","summary"]);
  await investigate(f.answer,base(),config,f.io);
  assert.deepEqual(f.pauses.map(a=>[a.status,a.steps.length]),[["limit",1],["limit",2]]);
  assert.deepEqual(f.requests.map(r=>r.final),[false,false,true,true]);
  assert.match(f.requests[2].messages.at(-1).content,/未完了/);
  assert.equal(f.answer.text,"ok");
  assert.equal(f.answer.retries,1);
  assert.equal(f.executed.length,2);
  const saved=JSON.parse(JSON.stringify(f.pauses[1]));
  const g=fixture([ok]);
  await investigate(saved,base(),config,g.io,"continue");
  assert.equal(g.requests[0].messages.filter(m=>m.role==="tool").length,2);
  assert.equal(g.executed.length,0);
  assert.equal(saved.total,3);
  assert.ok(!saved.resume);
});
test("invalid or batched calls cannot execute or spend tool budget",async()=>{
  const f=fixture([bad,{tool_calls:[...call().tool_calls,...call("run_command").tool_calls]},ok]);
  await investigate(f.answer,base(),config,f.io);
  assert.equal(f.executed.length,0);
  assert.equal(f.answer.retries,2);
  const g=fixture([call(),bad,bad,bad],["summary"]);
  await investigate(g.answer,base(),config,g.io);
  assert.equal(g.answer.stop,"invalid");
  assert.doesNotMatch(g.answer.text,/tool_call/);
  assert.match(g.answer.text,/未完了/);
});
test("skip repeated reads, permit other line ranges and re-read after command",async()=>{
  const f=fixture([call(),call(),call(),call("read_file",42),call("run_command"),call(),ok]);
  await investigate(f.answer,base(),{},f.io);
  assert.equal(f.answer.steps[2].status,"repeat");
  assert.equal(f.executed.length,5);
});
test("overflow shrinks pairs, preserves roles and never replays tools",async()=>{
  const f=fixture([call(),call("read_file",2),null,ok]);
  await investigate(f.answer,base(),{},f.io);
  assert.equal(f.executed.length,2);
  assert.equal(f.answer.compactions,1);
  const messages=f.requests.at(-1).messages;
  assert.deepEqual(messages.slice(0,2),base());
  assert.equal(messages[2].tool_calls[0].id,messages[3].tool_call_id);
  assert.match(messages[3].content,/earlier_results/);
  assert.equal(compact(base(),[]),false);
  const g=fixture([null]);
  await assert.rejects(investigate(g.answer,base(),{},g.io),/収まりません/);
});
test("long runs stay within server message count and cancellation stops before execution",async()=>{
  const f=fixture([...Array.from({length:240},(_,i)=>call("read_file",i+1)),ok]);
  await investigate(f.answer,base(),{limits:{daily:256}},f.io);
  assert.ok(f.requests.every(r=>r.messages.length<=400));
  assert.equal(f.executed.length,240);
  const g=fixture([call()]);
  g.io.check=()=>{ if(g.requests.length) throw Error("cancelled"); };
  await assert.rejects(investigate(g.answer,base(),config,g.io),/cancelled/);
  assert.equal(g.executed.length,0);
});
