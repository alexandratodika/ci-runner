"""Unit tests for task runner bootstrap, manifest, env parsing, and state snapshot sync."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap
import state_sync


class RunnerTests(unittest.TestCase):
    def test_repo_validation_and_env_parsing(self) -> None:
        self.assertEqual(bootstrap.sanitize_repo("owner/repo-1"), "owner/repo-1")
        with self.assertRaises(ValueError):
            bootstrap.sanitize_repo("bad repo/with space")

        parsed = bootstrap.parse_env_blob('# comment\nKEY_A="val1"\nKEY_B=val2\n')
        self.assertEqual(parsed, {"KEY_A": "val1", "KEY_B": "val2"})

    def test_clone_failure_does_not_leak_token(self) -> None:
        secret_tok = "ghp_superSecretTokenValue12345"
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "out"
            fake_proc = subprocess.CompletedProcess(["git"], 128, "", f"fatal: {secret_tok}")
            with patch.object(bootstrap, "run_git_quiet", return_value=fake_proc):
                with self.assertRaises(RuntimeError) as ctx:
                    bootstrap.clone_private_repo("owner/private-repo", secret_tok, dest)
            self.assertNotIn(secret_tok, str(ctx.exception))

    def test_online_sqlite_backup_and_squashed_state_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "bare.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, stdout=subprocess.PIPE)

            app_dir = root / "app"
            (app_dir / "data").mkdir(parents=True)
            db_path = app_dir / "data" / "store.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO items VALUES (1, 'ok')")
            conn.commit()
            conn.close()

            cache_path = app_dir / "data" / "cache.json"
            cache_path.write_text(json.dumps({"ok": True}), encoding="utf-8")

            state_dir = root / "state"
            state_dir.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=str(state_dir), check=True)
            subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=str(state_dir), check=True)

            pushed = state_sync.publish_squashed_state(app_dir, state_dir, ["data/store.db", "data/cache.json"])
            self.assertTrue(pushed)

            log = subprocess.check_output(["git", "rev-list", "--count", "state"], cwd=str(bare), text=True).strip()
            self.assertEqual(log, "1")

            # Second snapshot must stay squashed to 1 commit
            pushed2 = state_sync.publish_squashed_state(app_dir, state_dir, ["data/store.db", "data/cache.json"])
            self.assertTrue(pushed2)
            log2 = subprocess.check_output(["git", "rev-list", "--count", "state"], cwd=str(bare), text=True).strip()
            self.assertEqual(log2, "1")

            # Missing optional file in rel_paths must NOT block syncing existing files
            pushed3 = state_sync.publish_squashed_state(
                app_dir, state_dir, ["data/store.db", "data/cache.json", "data/missing_optional.json"]
            )
            self.assertTrue(pushed3)

            # Corrupted optional JSON file must NOT block syncing valid SQLite DB
            bad_json = app_dir / "data" / "broken.json"
            bad_json.write_text("{broken", encoding="utf-8")
            pushed4 = state_sync.publish_squashed_state(
                app_dir, state_dir, ["data/store.db", "data/broken.json"]
            )
            self.assertTrue(pushed4)

    def test_force_with_lease_blocks_stale_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "bare.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, stdout=subprocess.PIPE)

            # Worker A pushes initial snapshot
            app_a = root / "app_a"
            (app_a / "data").mkdir(parents=True)
            db_a = app_a / "data" / "store.db"
            conn_a = sqlite3.connect(str(db_a))
            conn_a.execute("CREATE TABLE t (v TEXT)")
            conn_a.execute("INSERT INTO t VALUES ('v1')")
            conn_a.commit()
            conn_a.close()
            state_a = root / "state_a"
            state_a.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=str(state_a), check=True)
            subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=str(state_a), check=True)
            self.assertTrue(state_sync.publish_squashed_state(app_a, state_a, ["data/store.db"]))

            # Worker B clones state, updates DB to v2, and pushes
            state_b = root / "state_b"
            subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", "state", str(bare), str(state_b)], check=True)
            app_b = root / "app_b"
            (app_b / "data").mkdir(parents=True)
            db_b = app_b / "data" / "store.db"
            conn_b = sqlite3.connect(str(db_b))
            conn_b.execute("CREATE TABLE t (v TEXT)")
            conn_b.execute("INSERT INTO t VALUES ('v2_newer')")
            conn_b.commit()
            conn_b.close()
            self.assertTrue(state_sync.publish_squashed_state(app_b, state_b, ["data/store.db"]))

            # Stale Worker A modifies its old DB and attempts to push -> MUST BE REJECTED by --force-with-lease
            conn_a = sqlite3.connect(str(db_a))
            conn_a.execute("INSERT INTO t VALUES ('v1_stale')")
            conn_a.commit()
            conn_a.close()
            self.assertFalse(state_sync.publish_squashed_state(app_a, state_a, ["data/store.db"]))

            # Verify remote state still holds Worker B's v2_newer data
            verify_dir = root / "verify"
            subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", "state", str(bare), str(verify_dir)], check=True)
            vc = sqlite3.connect(str(verify_dir / "data" / "store.db"))
            vals = [r[0] for r in vc.execute("SELECT v FROM t").fetchall()]
            vc.close()
            self.assertEqual(vals, ["v2_newer"])

    def test_no_hardcoded_credentials_in_runner(self) -> None:
        import re
        pat = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_-]{12,}\b|\bgithub_pat_[A-Za-z0-9_]{16,}\b")
        for f in [ROOT / "bootstrap.py", ROOT / "state_sync.py", ROOT / "run_app.py", ROOT / ".github" / "workflows" / "worker.yml"]:
            txt = f.read_text(encoding="utf-8")
            self.assertIsNone(pat.search(txt), f"Unexpected token pattern in {f.name}")


if __name__ == "__main__":
    unittest.main()
