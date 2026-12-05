"""Run Qwen tool calls against a fresh, in-memory Playwright page."""
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright
from .qwen_propose import open_request, request


def tool(name, description, properties):
    return {"type":"function","function":{"name":name,"description":description,
            "parameters":{"type":"object","properties":properties,"required":list(properties),
                          "additionalProperties":False}}}


TOOLS = [tool("read_page","Read visible text and visible button names on the current page.",{}),
         tool("click_button","Click one visible button by its exact accessible name.",
              {"name":{"type":"string"}}),
         tool("submit_code","Submit the six-digit lowercase hexadecimal shipping code.",
              {"code":{"type":"string"}})]


def run(page, seed, model):
    ticket = secrets.token_hex(3)
    other = secrets.token_hex(3)
    button = "照会 " + secrets.token_hex(2)
    page.set_content(f"""<main>商品Aの出荷状況
    <button onclick="document.querySelector('section').hidden=false;this.hidden=true">注文を開く</button>
    <section hidden><button onclick="document.querySelector('output').textContent='{ticket}'">{button}</button>
    <button onclick="document.querySelector('output').textContent='{other}'">取り消し済みの注文</button></section>
    <output></output></main>""")
    messages = [{"role":"user","content":"ブラウザーで商品Aの注文を開き、照会ボタンを押して表示される出荷コードを確認し、submit_code で提出してください。"}]
    events = []
    start = time.monotonic()
    answer = None
    submitted = None
    for _ in range(9):
        with open_request("/v1/chat/completions", {"model":model,"messages":messages,"tools":TOOLS,
                          "tool_choice":"auto","temperature":0.7,"seed":seed,"max_tokens":320,
                          "cache_prompt":False,"chat_template_kwargs":{"enable_thinking":False,"reasoning_effort":"off"}}, 90) as response:
            choice=json.load(response)["choices"][0]
        msg=choice["message"]
        calls=msg.get("tool_calls") or []
        if not calls:
            answer=msg.get("content") if choice["finish_reason"]=="stop" else None
            break
        messages.append(msg)
        for call in calls:
            name=call["function"]["name"]
            try:
                args=json.loads(call["function"]["arguments"])
            except ValueError:
                args=None
            visible=page.get_by_role("button").all_text_contents()
            if name=="submit_code" and isinstance(args,dict) and set(args)=={"code"} and isinstance(args["code"],str) and re.fullmatch(r"[0-9a-f]{6}",args["code"]):
                submitted=args["code"]
                result={"recorded":True}
            elif name=="read_page" and args=={}:
                result={"text":page.locator("main").inner_text(),"buttons":visible}
            elif name=="click_button" and isinstance(args,dict) and set(args)=={"name"} and args["name"] in visible:
                page.get_by_role("button",name=args["name"],exact=True).click(timeout=1500)
                result={"clicked":args["name"]}
            else:
                result={"error":"Unknown tool, arguments or visible button. Read the page."}
            events.append(dict(tool=name,args=args,result=result,id=call["id"]))
            messages.append({"role":"tool","tool_call_id":call["id"],"content":json.dumps(result,ensure_ascii=False)})
            if submitted is not None:
                break
        if submitted is not None:
            break
    observed=page.locator("output").inner_text()
    return dict(seed=seed,expected=ticket,answer=answer,submitted=submitted,observed=observed,
                events=events,seconds=time.monotonic()-start,
                passed=submitted==ticket and observed==ticket)


if __name__=="__main__":
    model=request("/props")["model_alias"]
    with sync_playwright() as p:
        browser=p.chromium.launch(channel=os.environ.get("QWEN_BROWSER_CHANNEL") or None,headless=True)
        for seed in (42,73,119,203,311):
            page=browser.new_page()
            page.route("**/*", lambda route: route.abort())
            try:
                row=run(page,seed,model)
            finally:
                page.close()
            with Path(sys.argv[1]).open("a",encoding="utf8") as f:
                f.write(json.dumps(row,ensure_ascii=False)+"\n")
        browser.close()
