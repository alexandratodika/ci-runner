"""Unit tests for anonymous runner bootstrap, manifest, env parsing, and squashed state sync."""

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

            pushed2 = state_sync.publish_squashed_state(app_dir, state_dir, ["data/store.db", "data/cache.json"])
            self.assertTrue(pushed2)
            log2 = subprocess.check_output(["git", "rev-list", "--count", "state"], cwd=str(bare), text=True).strip()
            self.assertEqual(log2, "1")

    def test_no_application_identifiers_in_public_runner(self) -> None:
        forbidden = ("telegram", "canboso", "roboticvn", "thomap", "cake", "shop_data", "airenhat")
        for f in [ROOT / "bootstrap.py", ROOT / "state_sync.py", ROOT / "run_app.py", ROOT / ".github" / "workflows" / "worker.yml"]:
            txt = f.read_text(encoding="utf-8").lower()
            for word in forbidden:
                self.assertNotIn(word, txt, f"Found {word!r} in public runner file {f.name}")


if __name__ == "__main__":
    unittest.main()
