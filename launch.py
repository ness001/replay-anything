"""Start the Replay-Anything MCP server or CLI from a source checkout, creating its venv on first use.

Used by the plugin for Claude Code, Codex and Copilot (MCP server and hooks) and by install.py, so no
manual setup is needed:
    python launch.py mcp          # MCP server on stdio
    python launch.py cli ARGS...  # CLI
The venv lives in <checkout>/.venv. Set PIP_INDEX_URL if your network needs a package mirror.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
STAMP = VENV / ".installed-stamp"
LOCK = ROOT / ".venv.lock"
_LOCK_TIMEOUT_S = 120.0
_LOCK_STALE_S = 300.0


def _stamp_value() -> str:
    st = (ROOT / "pyproject.toml").stat()
    return f"{st.st_mtime_ns}:{st.st_size}:{sys.version_info[:2]}"


def _venv_ready() -> bool:
    if not PY.exists() or not STAMP.is_file():
        return False
    try:
        return STAMP.read_text(encoding="utf-8").strip() == _stamp_value()
    except OSError:
        return False


def _write_stamp() -> None:
    try:
        STAMP.write_text(_stamp_value(), encoding="utf-8")
    except OSError:
        pass


@contextlib.contextmanager
def _venv_lock():
    """Cross-platform exclusive lock around venv creation/install using atomic O_CREAT | O_EXCL."""
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    fd = None
    while True:
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > _LOCK_STALE_S:
                    LOCK.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for venv lock {LOCK}") from None
            time.sleep(0.1)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            LOCK.unlink(missing_ok=True)
        except OSError:
            pass


def _venv_imports_ok() -> bool:
    return (
        PY.exists()
        and subprocess.run(
            [str(PY), "-c", "import replay_anything, mcp"], cwd=str(VENV), capture_output=True
        ).returncode
        == 0
    )


def ensure_venv() -> None:
    if _venv_ready():
        return
    with _venv_lock():
        if _venv_ready():
            return
        if not STAMP.is_file() and _venv_imports_ok():
            _write_stamp()
            return
        print("replay-anything: first run, installing dependencies...", file=sys.stderr, flush=True)
        if not PY.exists():
            subprocess.check_call([sys.executable, "-m", "venv", str(VENV)], stdout=sys.stderr)
        subprocess.check_call([str(PY), "-m", "pip", "install", "-q", "-e", str(ROOT)], stdout=sys.stderr)
        _write_stamp()


def _data_home() -> str:
    env = os.environ.get("REPLAY_ANYTHING_HOME")
    if env:
        return env
    if os.name == "nt":
        return os.path.join(os.environ.get("LOCALAPPDATA", ""), "replay-anything")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "replay-anything")
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "replay-anything")


def _auto_pending(stdin: str) -> bool:
    """Stop runs every turn: only start the venv if this session drove a site (see replay_anything/auto.py)."""
    import json
    import re

    try:
        sid = str(json.loads(stdin).get("session_id") or "default")
    except ValueError:
        return False
    base = _data_home()
    d = Path(base) / "auto" / re.sub(r"[^A-Za-z0-9_-]", "_", sid)[:80]
    return any(d.glob("*.seen")) if d.is_dir() else False


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in ("mcp", "cli"):
        print(__doc__, file=sys.stderr)
        return 2
    if sys.argv[2:3] == ["hook"]:  # every Bash call (Claude Code, Codex, Copilot): skip unrelated ones without the venv
        stdin = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        if not any(t in stdin for t in ("playwright-cli", "agent-browser", "@playwright/cli")):
            if '"Stop"' not in stdin or not _auto_pending(stdin):
                return 0
        if not PY.exists():  # never install from a hook (short timeout); the MCP server sets the venv up
            return 0
        try:
            subprocess.run(
                [str(PY), "-m", "replay_anything.cli", *sys.argv[2:]], input=stdin, encoding="utf-8", timeout=15
            )
            return 0  # a failing hook must never get in the way
        except Exception:
            return 0
    ensure_venv()
    module = "replay_anything.mcp_server" if sys.argv[1] == "mcp" else "replay_anything.cli"
    return subprocess.call([str(PY), "-m", module, *sys.argv[2:]])


if __name__ == "__main__":
    sys.exit(main())
