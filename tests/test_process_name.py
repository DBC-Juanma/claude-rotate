import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "claude_rotate.py"


def test_watch_names_itself_claude_rotate_for_earlyoom():
    code = (
        "import importlib.util, sys;"
        f"s = importlib.util.spec_from_file_location('cr', {str(SCRIPT)!r});"
        "cr = importlib.util.module_from_spec(s); s.loader.exec_module(cr);"
        "cr.name_process('claude-rotate');"
        "print(open('/proc/self/comm').read())"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "claude-rotate"
