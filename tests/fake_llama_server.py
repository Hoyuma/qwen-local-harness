"""Stand-in for llama-server used by the runtime tests. It never touches a GPU.

Arguments mirror llama-server (-c, -b, -ub, -hf/-m, --host, --port). Environment knobs:
FAKE_STARTUP_SECONDS  delay before /health reports ok (default 0.3)
FAKE_MAX_CTX          exit with an out-of-memory message when -c exceeds it
FAKE_CLAMP_CTX        report this n_ctx in /props when -c exceeds it (an applied-value mismatch)
"""
import json
import os
import socketserver
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def option(name, default=None):
    args = sys.argv[1:]
    return args[args.index(name) + 1] if name in args else default


CTX = int(option("-c", "4096"))
BATCH = int(option("-b", "2048"))
# Like llama.cpp b13016: -m reports the path as given (a full path), not the file name.
MODEL = option("-hf") or option("-m", "model.gguf")
READY_AT = time.monotonic() + float(os.environ.get("FAKE_STARTUP_SECONDS", "0.3"))
if CTX > int(os.environ.get("FAKE_MAX_CTX", "1000000")):
    time.sleep(0.2)
    print("ggml_backend_cuda_buffer_type_alloc_buffer: allocating KV cache: cudaMalloc failed: out of memory",
          flush=True)
    raise SystemExit(1)
APPLIED = min(CTX, int(os.environ.get("FAKE_CLAMP_CTX", "1000000")))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if time.monotonic() < READY_AT:
            return self.reply(503, {"error": {"message": "Loading model"}})
        if self.path == "/health":
            return self.reply(200, {"status": "ok"})
        if self.path == "/props":
            return self.reply(200, {"model_alias": MODEL, "build_info": "fake-b1", "total_slots": 1,
                                    "default_generation_settings": {"n_ctx": APPLIED}})
        self.reply(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/v1/chat/completions":
            return self.reply(200, {"choices":[{"message":{"content":"sample " + str(len(body["messages"]))},
                                                "finish_reason":"stop"}]})
        if self.path == "/apply-template":
            return self.reply(200, {"prompt": " ".join(m["content"] for m in body["messages"])})
        if self.path == "/tokenize":
            return self.reply(200, {"tokens": list(range(len(body.get("content", "").split())))})
        if self.path == "/completion":
            count = len(body.get("prompt", []))
            return self.reply(200, {"content": "x", "timings": {
                "prompt_n": count, "prompt_ms": count * 2048 / BATCH * 0.01, "predicted_per_second": 28.0}})
        self.reply(404, {})


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind resolves the host with socket.getfqdn(), a reverse lookup that can
        # take well over the 15 s startup limit on GitHub's macOS runners. The name is unused here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


if __name__ == "__main__":
    print(f"fake llama-server ctx={CTX} batch={BATCH} model={MODEL}", flush=True)
    Server((option("--host", "127.0.0.1"), int(option("--port", "8081"))), Handler).serve_forever()
