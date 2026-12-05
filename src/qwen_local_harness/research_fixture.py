"""One public issue search and reviewed file and checksum workflow."""
import json
import tempfile
from pathlib import Path
from .research import run

with tempfile.TemporaryDirectory(prefix="qwen-research-") as folder:
    result = run(Path(folder), "get_by_role", 42)
print(json.dumps(result))
