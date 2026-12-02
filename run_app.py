"""Entrypoint launcher that injects APP_CONFIG_ENV into child process memory and runs manifest entrypoint."""

import json
import os
import subprocess
import sys
from pathlib import Path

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

    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", entry],
        cwd=str(app_dir),
        env=child_env,
    )
    return proc.wait()


if __name__ == "__main__":
    raise SystemExit(main())
