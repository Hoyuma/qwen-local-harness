"""Start child processes without console windows.

On Windows a process started without a console (or with DETACHED_PROCESS) makes each console child
open a new visible window. Every process the harness starts goes through these helpers, which add
CREATE_NO_WINDOW on Windows: the child gets a hidden console that its own children share."""
import os
import subprocess

CREATE_NO_WINDOW = 0x08000000


def creationflags(flags=0):
    return flags | CREATE_NO_WINDOW if os.name == "nt" else flags


def _hidden(options):
    if os.name == "nt":
        options["creationflags"] = creationflags(options.get("creationflags", 0))
    return options


def run(argv, **options):
    return subprocess.run(argv, **_hidden(options))


def popen(argv, **options):
    return subprocess.Popen(argv, **_hidden(options))


def check_output(argv, **options):
    return subprocess.check_output(argv, **_hidden(options))
