"""Generic private source checkout, manifest reader, and in-memory env loader."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CONFIG_ENV_BLOBS = (
    "AUX2_CONFIG_ENV",
    "APP_CONFIG_ENV",
    "EXTRA_CONFIG_ENV",
    "SECONDARY_CONFIG_ENV",
    "TERTIARY_CONFIG_ENV",
    "AUX_CONFIG_ENV",
)


def load_merged_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build effective runtime env map by overlaying in-memory config blobs in canonical order."""
    eff = dict(os.environ if base_env is None else base_env)
    for blob_key in _CONFIG_ENV_BLOBS:
        raw = eff.get(blob_key, "")
        if raw:
            eff.update(parse_env_blob(raw))
    return eff


def resolve_state_files(
    app_dir: Path,
    manifest: Dict[str, Any],
    env: Optional[Dict[str, str]] = None,
) -> List[str]:
    """Combine manifest state_files with any active path overrides named in manifest['state_env_keys']."""
    app_root = app_dir.resolve()
    eff_env = load_merged_env() if env is None else env
    resolved: List[str] = []
    seen: set = set()

    def _add(rel_posix: str) -> None:
        clean = rel_posix.strip().lstrip("./")
        if clean and clean not in seen:
            seen.add(clean)
            resolved.append(clean)

    for item in manifest.get("state_files", []) or []:
        _add(str(item).replace("\\", "/"))

    for key in manifest.get("state_env_keys", []) or []:
        raw_val = str(eff_env.get(str(key), "") or "").strip()
        if not raw_val:
            continue
        p = Path(raw_val)
        abs_p = (app_root / p).resolve() if not p.is_absolute() else p.resolve()
        try:
            rel = abs_p.relative_to(app_root).as_posix()
        except ValueError:
            print(
                f"Warning: configured path for {key} lies outside app_dir and will not be synced.",
                file=sys.stderr,
            )
            continue
        _add(rel)
    return resolved


def sanitize_repo(raw: str) -> str:
    val = (raw or "").strip()
    if not _REPO_RE.match(val):
        raise ValueError("Invalid repository identifier")
    return val


def parse_env_blob(blob: str) -> Dict[str, str]:
    """Parse multiline KEY=VALUE config blob in memory without writing to disk."""
    parsed: Dict[str, str] = {}
    for raw_line in (blob or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        if key:
            parsed[key] = val
    return parsed


def run_git_quiet(args: List[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def clone_private_repo(repo_slug: str, token: str, dest: Path, branch: str = "main") -> None:
    if not token:
        raise RuntimeError("Missing runtime token")
    slug = sanitize_repo(repo_slug)
    if dest.exists():
        shutil.rmtree(dest)
    url = f"https://x-access-token:{token}@github.com/{slug}.git"
    res = run_git_quiet(["clone", "--quiet", "--depth", "1", "--branch", branch, url, str(dest)])
    if res.returncode != 0:
        raise RuntimeError("Private repository checkout failed")


def restore_state_branch(repo_slug: str, token: str, app_dir: Path, state_dir: Path, state_files: List[str]) -> int:
    """Fetch squashed `state` branch into `state_dir` and copy existing state files into `app_dir`.

    Distinguishes a genuinely absent `state` branch (first run) from network/auth failures so an
    existing workload can never silently boot with an empty database.
    """
    slug = sanitize_repo(repo_slug)
    if state_dir.exists():
        shutil.rmtree(state_dir)
    url = f"https://x-access-token:{token}@github.com/{slug}.git"

    state_dir.parent.mkdir(parents=True, exist_ok=True)
    probe = run_git_quiet(["ls-remote", "--heads", url, "state"], cwd=state_dir.parent)
    if probe.returncode != 0:
        raise RuntimeError("Failed to query remote state branch")

    if not probe.stdout.strip():
        # First run: `state` branch does not exist on remote yet; initialize a clean local state repo.
        state_dir.mkdir(parents=True, exist_ok=True)
        run_git_quiet(["init", "--quiet"], cwd=state_dir)
        run_git_quiet(["remote", "add", "origin", url], cwd=state_dir)
        return 0

    res = run_git_quiet(["clone", "--quiet", "--depth", "1", "--branch", "state", url, str(state_dir)])
    if res.returncode != 0:
        raise RuntimeError("Failed to clone existing state branch")

    copied = 0
    for rel in state_files:
        src = state_dir / rel
        dst = app_dir / rel
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
    return copied


def load_manifest(app_dir: Path) -> Dict[str, Any]:
    mf = app_dir / "runtime_manifest.json"
    if not mf.is_file():
        return {"python_dependencies": "requirements.txt", "entrypoint": "main.py", "state_files": []}
    return json.loads(mf.read_text(encoding="utf-8"))


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: bootstrap.py <app_dir> <state_dir>")
        return 1

    app_dir = Path(sys.argv[1]).resolve()
    state_dir = Path(sys.argv[2]).resolve()
    repo_slug = os.getenv("RUNTIME_REPO", "").strip()
    token = os.getenv("RUNTIME_PAT", "").strip()

    clone_private_repo(repo_slug, token, app_dir, branch="main")
    manifest = load_manifest(app_dir)
    state_files = resolve_state_files(app_dir, manifest)
    restored = restore_state_branch(repo_slug, token, app_dir, state_dir, state_files)
    print(f"Bootstrap ready (restored={restored})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
