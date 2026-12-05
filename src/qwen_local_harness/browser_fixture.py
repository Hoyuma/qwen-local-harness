"""One local fixture for the MCP browser tool."""
import json
import os
from playwright.sync_api import sync_playwright
from .browser_tools import run
from .qwen_propose import request

model = request("/props")["model_alias"]
with sync_playwright() as playwright:
    browser = playwright.chromium.launch(channel=os.environ.get("QWEN_BROWSER_CHANNEL") or None, headless=True)
    try:
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        result = run(page, 42, model)
    finally:
        browser.close()
print(json.dumps(result))
