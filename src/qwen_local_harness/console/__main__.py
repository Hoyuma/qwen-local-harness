"""Start the operator console: `pythonw -m qwen_local_harness.console --home <runtime folder>`.

Listens on 127.0.0.1 only, on the first free port from 8090 to 8099, and opens an Edge app
window (the default browser when Edge is missing) at a URL whose fragment carries the one-time
login value. home/console/console.lock keeps one console per home: a second start asks the
running one to open a new window and exits. The console ends after 15 minutes without a
heartbeat from a window.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from .. import jobs, procs
from ..workspace import atomic_write
from .app import IDLE_SECONDS, Console, create_app
from .data import Sources

PORTS = range(8090, 8100)
EDGE = [Path(os.environ.get(name, "")) / "Microsoft/Edge/Application/msedge.exe"
        for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]


def free_port(ports=PORTS):
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return None


def open_window(url):
    edge = next((str(path) for path in EDGE if path.is_file()), None) or shutil.which("msedge")
    if edge:
        procs.popen([edge, f"--app={url}", "--new-window"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
    else:
        webbrowser.open(url)


def ask_reopen(port):
    """Ask the console holding the lock to open a window itself. True when it answered."""
    origin = f"http://127.0.0.1:{port}"
    request = Request(origin + "/reopen", data=b"{}", method="POST", headers={
        "Content-Type": "application/json", "Origin": origin, "X-Qwen-Console": "reopen"})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
            return response.status == 200
    except OSError as error:
        return getattr(error, "code", None) == 429  # a window was opened moments ago


def build_parser():
    parser = argparse.ArgumentParser(prog="python -m qwen_local_harness.console", description=__doc__.splitlines()[0])
    parser.add_argument("--home", default=os.environ.get("QWEN_CONSOLE_HOME"),
                        help="The runtime folder (gpu-owner.txt, qwen-runtime.toml, console/). Default: "
                             "QWEN_CONSOLE_HOME, else the folder of QWEN_RUNTIME_CONFIG, else the current folder")
    parser.add_argument("--runtime-config", help="qwen-runtime.toml (default: QWEN_RUNTIME_CONFIG or <home>/qwen-runtime.toml)")
    parser.add_argument("--projects", help="The project registry (default: <home>/console/projects.toml)")
    parser.add_argument("--base-url", help="The server to read without runtime settings (default: QWEN_BASE_URL or 8081)")
    parser.add_argument("--start-profile", help="Start this allowed profile when launching a new service")
    parser.add_argument("--service-port", type=int, help="Enable persistent console and local API on this loopback port")
    parser.add_argument("--policy", help="Trusted project TOML restricting management API profiles")
    parser.add_argument("--port", type=int, help="A fixed port from 8090 to 8099 instead of the first free one")
    parser.add_argument("--no-window", action="store_true", help="Print the window URL instead of opening a window")
    parser.add_argument("--idle-minutes", type=int, default=IDLE_SECONDS // 60, help="Exit after this long without a heartbeat")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    home = Path(args.home or (Path(os.environ["QWEN_RUNTIME_CONFIG"]).parent if os.environ.get("QWEN_RUNTIME_CONFIG")
                              else Path.cwd())).resolve()
    folder = home / "console"
    folder.mkdir(parents=True, exist_ok=True)
    if sys.stderr is None or sys.stdout is None:  # pythonw: keep uvicorn's messages in a file
        log = open(folder / "console.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log
    if args.port is not None and args.port not in PORTS:
        raise SystemExit("--port must be from 8090 to 8099")
    lock = folder / "console.lock"
    me = jobs.identity()
    holder = jobs.acquire(lock, me)
    if holder is not True:
        if holder and holder.get("port") and ask_reopen(holder["port"]):
            print(f"The console is already running on port {holder['port']}; asked it to open a window.")
            return 0
        raise SystemExit(f"Another console holds {lock}: {json.dumps(holder)}")
    try:
        port = free_port([args.port] if args.port else PORTS)
        if port is None:
            raise SystemExit("No free port from 8090 to 8099")
        atomic_write(lock, json.dumps({**me, "port": port, "at": time.time()}).encode())
        return serve(args, home, port)
    finally:
        jobs.release(lock, me)


def serve(args, home, port):
    import uvicorn

    sources = Sources(home, args.runtime_config, args.projects, args.base_url)
    console = Console(port, sources, idle_seconds=args.idle_minutes * 60)
    if args.service_port:
        from ..service import Service
        console.service = Service(sources, args.service_port, args.policy)
        console.service.start()
    console.open_window = (lambda url: print(url, flush=True)) if args.no_window else open_window
    server = uvicorn.Server(uvicorn.Config(create_app(console), host="127.0.0.1", port=port, log_level="warning",
                                           access_log=False, server_header=False, date_header=False))

    if args.service_port:
        console.service.shutdown = lambda: setattr(server, "should_exit", True)

    def watch():
        while not server.started and not server.should_exit:
            time.sleep(0.1)
        if server.started:
            console.open_window(console.window_url())
            if args.service_port and args.start_profile:
                threading.Thread(target=console.service.start_profile, args=(args.start_profile,), daemon=True).start()
        while not server.should_exit:
            if not args.service_port and console.idle():
                server.should_exit = True
            time.sleep(5)

    threading.Thread(target=watch, daemon=True).start()
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
