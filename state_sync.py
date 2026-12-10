"""Validated online state snapshots pushed as a single squashed commit on an isolated state branch."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


@contextmanager
def sync_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def snapshot_file(src: Path, dst: Path) -> bool:
    """Safely copy and validate a single runtime artifact (SQLite WAL online backup or JSON parse)."""
    if not src.is_file():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp")
    if tmp.exists():
        tmp.unlink()

    suffix = src.suffix.lower()
    if suffix in (".db", ".sqlite", ".sqlite3"):
        src_conn = sqlite3.connect(str(src), timeout=15.0)
        dst_conn = sqlite3.connect(str(tmp), timeout=15.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            row = dst_conn.execute("PRAGMA quick_check").fetchone()
            if not row or str(row[0]).lower() != "ok":
                raise RuntimeError(f"SQLite quick_check failed for {src.name}")
        finally:
            dst_conn.close()
            src_conn.close()
        os.replace(tmp, dst)
        return True

    if suffix == ".json":
        raw = src.read_bytes()
        json.loads(raw.decode("utf-8"))
        tmp.write_bytes(raw)
        os.replace(tmp, dst)
        return True

    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    return True


def _git_identity_env() -> dict:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "ci-sync"
    env["GIT_AUTHOR_EMAIL"] = "ci-sync@users.noreply.github.com"
    env["GIT_COMMITTER_NAME"] = "ci-sync"
    env["GIT_COMMITTER_EMAIL"] = "ci-sync@users.noreply.github.com"
    return env


def _run_git(args: List[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_git_identity_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )


def publish_squashed_state(app_dir: Path, state_dir: Path, rel_paths: List[str]) -> bool:
    """Validate state files and push a single squashed orphan snapshot to origin/state."""
    lock_file = state_dir / ".state_sync.lock"
    with sync_lock(lock_file):
        staged = 0
        existing_paths: List[str] = []
        for rel in rel_paths:
            src = app_dir / rel
            dst = state_dir / rel
            is_db = src.suffix.lower() in (".db", ".sqlite", ".sqlite3")
            try:
                if snapshot_file(src, dst):
                    staged += 1
            except Exception as exc:
                if is_db:
                    raise
                print(f"Skipping invalid optional artifact {rel}: {exc}", file=sys.stderr)
            if dst.is_file():
                existing_paths.append(rel)
        if staged == 0 or not existing_paths:
            return False

        _run_git(["config", "user.name", "ci-sync"], state_dir)
        _run_git(["config", "user.email", "ci-sync@users.noreply.github.com"], state_dir)
        add_res = _run_git(["add", "--force", "--", *existing_paths], state_dir)
        if add_res.returncode != 0:
            return False
        tree_res = _run_git(["write-tree"], state_dir)
        tree_sha = tree_res.stdout.strip()
        if tree_res.returncode != 0 or not tree_sha:
            return False

        prev_tree = _run_git(["rev-parse", "--verify", "refs/heads/state^{tree}"], state_dir)
        if prev_tree.returncode == 0 and prev_tree.stdout.strip() == tree_sha:
            return True

        prev_commit = _run_git(["rev-parse", "--verify", "refs/heads/state"], state_dir)
        expected_sha = prev_commit.stdout.strip() if prev_commit.returncode == 0 else ""

        c_res = _run_git(["commit-tree", tree_sha, "-m", "chore: snapshot state [skip ci]"], state_dir)
        commit_sha = c_res.stdout.strip()
        if c_res.returncode != 0 or not commit_sha:
            return False

        # Compare-and-swap push prevents a stale/dying worker from clobbering newer state pushed by another worker.
        lease_arg = f"--force-with-lease=refs/heads/state:{expected_sha}"
        pushed = False
        for attempt in range(3):
            p_res = _run_git(["push", "--quiet", lease_arg, "origin", f"{commit_sha}:refs/heads/state"], state_dir)
            if p_res.returncode == 0:
                pushed = True
                break
            err_low = (p_res.stderr or "").lower()
            if "stale info" in err_low or "rejected" in err_low or "non-fast-forward" in err_low:
                break
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
        if not pushed:
            print("State sync rejected (remote state moved ahead or push failed)", file=sys.stderr)
            return False
        _run_git(["update-ref", "refs/heads/state", commit_sha], state_dir)
        return True


def main() -> int:
    if len(sys.argv) < 3:
        print("Usage: state_sync.py <app_dir> <state_dir> [rel_path...]")
        return 1
    app_dir = Path(sys.argv[1]).resolve()
    state_dir = Path(sys.argv[2]).resolve()
    rel_paths = sys.argv[3:]
    if not rel_paths:
        mf = app_dir / "runtime_manifest.json"
        if mf.is_file():
            rel_paths = [str(x) for x in json.loads(mf.read_text(encoding="utf-8")).get("state_files", [])]
    ok = publish_squashed_state(app_dir, state_dir, rel_paths)
    print(f"State sync completed (pushed={ok})")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
