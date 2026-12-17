"""Windows shortcut target for a source checkout. Pass the console arguments after this file."""
import ctypes
import os
from pathlib import Path
import sys


def launch():
    source = str(Path(__file__).resolve().parents[1] / "src")
    sys.path.insert(0, source)
    os.environ["PYTHONPATH"] = source
    from qwen_local_harness.console.__main__ import main

    return main()


if __name__ == "__main__":
    try:
        code = launch()
    except (Exception, SystemExit) as exc:
        if sys.executable.lower().endswith("pythonw.exe"):
            ctypes.windll.user32.MessageBoxW(None, str(exc), "Qwen Local", 16)
        raise
    sys.exit(code)
