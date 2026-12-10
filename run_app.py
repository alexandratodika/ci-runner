"""Entrypoint launcher that injects APP_CONFIG_ENV into child process memory and forwards shutdown signals."""

import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from bootstrap import load_manifest, parse_env_blob


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: run_app.py <app_dir>")
        return 1
    app_dir = Path(sys.argv[1]).resolve()
    manifest = load_manifest(app_dir)
    entry = str(manifest.get("entrypoint") or "main.py")

    child_env = dict(os.environ)
    child_env["PYTHONUTF8"] = "1"
    child_env["PYTHONUNBUFFERED"] = "1"
    # Inject multiline secrets strictly in-memory without writing .env to disk
    child_env.update(parse_env_blob(os.getenv("APP_CONFIG_ENV", "")))
    child_env.update(parse_env_blob(os.getenv("EXTRA_CONFIG_ENV", "")))
    child_env.update(parse_env_blob(os.getenv("SECONDARY_CONFIG_ENV", "")))
    child_env.update(parse_env_blob(os.getenv("AUX_CONFIG_ENV", "")))
    child_env.update(parse_env_blob(os.getenv("ORDER_CONFIG_ENV", "")))

    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", entry],
        cwd=str(app_dir),
        env=child_env,
    )

    shutting_down = False

    def _forward_shutdown(signum: int, _frame: Any) -> None:
        nonlocal shutting_down
        shutting_down = True
        if proc.poll() is not None:
            return
        try:
            proc.send_signal(signal.SIGINT)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    signal.signal(signal.SIGINT, _forward_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _forward_shutdown)

    try:
        while True:
            try:
                return proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                if shutting_down:
                    break
        try:
            return proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                return proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                return proc.wait()
    except KeyboardInterrupt:
        _forward_shutdown(signal.SIGINT, None)
        try:
            return proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
