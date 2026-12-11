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
import dispatch_next
import state_sync
import supervisor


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

    def test_dispatch_prefers_github_token_and_retries_transient_errors(self) -> None:
        calls = []

        def fake_req(repo: str, wf: str, ref: str, tok: str):
            calls.append((repo, wf, ref, tok))
            if len(calls) == 1:
                return 503, "http_503"
            return 204, "ok"

        ok, label, status = dispatch_next.dispatch_next_shift(
            "owner/runner",
            "worker.yml",
            "main",
            [("GITHUB_TOKEN", "ghs_tok"), ("FALLBACK_PAT", "ghp_pat")],
            retries=3,
            sleep_fn=lambda _: None,
            request_fn=fake_req,
        )
        self.assertTrue(ok)
        self.assertEqual(label, "GITHUB_TOKEN")
        self.assertEqual(status, 204)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][3], "ghs_tok")

    def test_dispatch_falls_back_immediately_on_403_and_rejects_bad_inputs(self) -> None:
        calls = []

        def fake_req(repo: str, wf: str, ref: str, tok: str):
            calls.append(tok)
            if tok == "primary_tok":
                return 403, "http_403"
            return 204, "ok"

        ok, label, status = dispatch_next.dispatch_next_shift(
            "owner/runner",
            "worker.yml",
            "main",
            [("GITHUB_TOKEN", "primary_tok"), ("FALLBACK_PAT", "backup_tok")],
            retries=3,
            sleep_fn=lambda _: None,
            request_fn=fake_req,
        )
        self.assertTrue(ok)
        self.assertEqual(label, "FALLBACK_PAT")
        self.assertEqual(status, 204)
        # Must NOT waste retries on 403 before trying fallback
        self.assertEqual(calls, ["primary_tok", "backup_tok"])

        with self.assertRaises(ValueError):
            dispatch_next.dispatch_next_shift("owner/runner", "../bad.yml", "main", [("GITHUB_TOKEN", "t")])

    def test_worker_workflow_handover_config(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "worker.yml").read_text(encoding="utf-8")
        self.assertIn("actions: write", wf)
        self.assertIn("cancel-in-progress: false", wf)
        self.assertIn("secrets.GITHUB_TOKEN", wf)
        self.assertIn("dispatch_next.py", wf)
        self.assertIn("supervisor.py", wf)
        self.assertNotIn('kill -0 "$APP_PID"', wf)
        self.assertNotIn("cron: '0 * * * *'", wf)
        # Final state persist must not swallow failures and must block handover if it fails
        self.assertNotIn('state_sync.py" "$RUNNER_TEMP/app_work" "$RUNNER_TEMP/app_state" || true', wf)
        self.assertIn("persist_ok", wf)
        self.assertIn("if: ${{ success() }}", wf)

    def test_supervisor_blocks_handover_on_crash_loop_and_arms_when_healthy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "worker.log"
            stop_flag = root / "stop_worker"
            handover_flag = root / "handover_armed"

            # 1. App that immediately crashes on every launch -> MUST abort, exit 1, and NEVER arm handover
            crash_script = root / "always_crash.py"
            crash_script.write_text("import sys\nprint('boot fail', flush=True)\nsys.exit(1)\n", encoding="utf-8")
            rc_crash = supervisor.supervise_loop(
                [sys.executable, str(crash_script)],
                shift_seconds=10.0,
                log_file=log_file,
                stop_flag=stop_flag,
                handover_flag=handover_flag,
                healthy_uptime=0.35,
                stable_reset_uptime=0.6,
                max_rapid_crashes=3,
                backoff_base=0.05,
                backoff_max=0.1,
                poll_interval=0.05,
            )
            self.assertEqual(rc_crash, 1)
            self.assertFalse(handover_flag.exists())

            # 2. App that crashes once fast, then stays up past healthy_uptime -> MUST arm handover & exit 0
            count_file = root / "run_count.txt"
            flaky_ok = root / "flaky_then_ok.py"
            flaky_ok.write_text(
                "import pathlib, sys, time\n"
                f"p = pathlib.Path({str(count_file)!r})\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                "if n == 1:\n"
                "    sys.exit(1)\n"
                "time.sleep(5)\n",
                encoding="utf-8",
            )
            rc_ok = supervisor.supervise_loop(
                [sys.executable, str(flaky_ok)],
                shift_seconds=1.1,
                log_file=log_file,
                stop_flag=stop_flag,
                handover_flag=handover_flag,
                healthy_uptime=0.35,
                stable_reset_uptime=0.6,
                max_rapid_crashes=3,
                backoff_base=0.05,
                backoff_max=0.1,
                poll_interval=0.05,
                shutdown_grace=2.0,
            )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(handover_flag.exists())

            # 3. App that runs healthy first (arming handover) then enters a fatal rapid crash loop -> MUST disarm handover & exit 1
            count_file2 = root / "run_count2.txt"
            ok_then_crash = root / "ok_then_crash.py"
            ok_then_crash.write_text(
                "import pathlib, sys, time\n"
                f"p = pathlib.Path({str(count_file2)!r})\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n"
                "if n == 1:\n"
                "    time.sleep(0.55)\n"
                "    sys.exit(1)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            rc_late_crash = supervisor.supervise_loop(
                [sys.executable, str(ok_then_crash)],
                shift_seconds=10.0,
                log_file=log_file,
                stop_flag=stop_flag,
                handover_flag=handover_flag,
                healthy_uptime=0.3,
                stable_reset_uptime=0.5,
                max_rapid_crashes=3,
                backoff_base=0.05,
                backoff_max=0.1,
                poll_interval=0.05,
            )
            self.assertEqual(rc_late_crash, 1)
            self.assertFalse(handover_flag.exists())

    def test_restore_state_branch_distinguishes_absent_branch_from_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            app_dir.mkdir()
            state_dir = root / "state"

            # 1. ls-remote fails (network/token error) -> MUST raise RuntimeError, not boot empty
            err_proc = subprocess.CompletedProcess(["git"], 128, "", "fatal: could not read Username")
            with patch.object(bootstrap, "run_git_quiet", return_value=err_proc):
                with self.assertRaises(RuntimeError):
                    bootstrap.restore_state_branch("owner/repo", "tok", app_dir, state_dir, ["data/store.db"])

            # 2. ls-remote succeeds with empty stdout -> genuinely absent branch (first run) -> returns 0
            calls = []

            def fake_git_absent(args, cwd=None):
                calls.append(args)
                return subprocess.CompletedProcess(["git", *args], 0, "", "")

            with patch.object(bootstrap, "run_git_quiet", side_effect=fake_git_absent):
                restored = bootstrap.restore_state_branch("owner/repo", "tok", app_dir, state_dir, ["data/store.db"])
            self.assertEqual(restored, 0)
            self.assertEqual(calls[0][:3], ["ls-remote", "--heads", "https://x-access-token:tok@github.com/owner/repo.git"])

            # 3. ls-remote finds existing `state` branch, but clone fails -> MUST raise RuntimeError
            def fake_git_clone_fail(args, cwd=None):
                if args[0] == "ls-remote":
                    return subprocess.CompletedProcess(["git", *args], 0, "abc123\trefs/heads/state\n", "")
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: early EOF")

            with patch.object(bootstrap, "run_git_quiet", side_effect=fake_git_clone_fail):
                with self.assertRaises(RuntimeError):
                    bootstrap.restore_state_branch("owner/repo", "tok", app_dir, state_dir, ["data/store.db"])

    def test_state_sync_main_returns_nonzero_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            state_dir = root / "state"
            app_dir.mkdir()
            state_dir.mkdir()
            with patch.object(state_sync, "publish_squashed_state", return_value=False):
                with patch.object(sys, "argv", ["state_sync.py", str(app_dir), str(state_dir), "data/store.db"]):
                    self.assertEqual(state_sync.main(), 1)
            with patch.object(state_sync, "publish_squashed_state", return_value=True):
                with patch.object(sys, "argv", ["state_sync.py", str(app_dir), str(state_dir), "data/store.db"]):
                    self.assertEqual(state_sync.main(), 0)

    def test_resolve_state_files_includes_custom_db_env_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            app_dir.mkdir()
            manifest = {
                "state_files": ["data/store.db", "data/store_bot2.db", "data/store_bot3.db"],
                "state_env_keys": ["DB_PATH", "BOT2_DB_PATH", "BOT3_DB_PATH"],
            }
            eff_env = bootstrap.load_merged_env({
                "APP_CONFIG_ENV": "DB_PATH=custom_dir/main_alt.db\n",
                "SECONDARY_CONFIG_ENV": f"BOT2_DB_PATH={(app_dir / 'data' / 'sec_alt.db')}\n",
                "TERTIARY_CONFIG_ENV": "BOT3_DB_PATH=data/ter_alt.db\n",
            })
            files = bootstrap.resolve_state_files(app_dir, manifest, env=eff_env)
            self.assertIn("data/store.db", files)
            self.assertIn("data/store_bot3.db", files)
            self.assertIn("custom_dir/main_alt.db", files)
            self.assertIn("data/sec_alt.db", files)
            self.assertIn("data/ter_alt.db", files)

            # Path outside app_dir must be skipped safely without crashing
            outside_env = bootstrap.load_merged_env({"APP_CONFIG_ENV": "DB_PATH=/tmp/outside_only.db\n"})
            files_out = bootstrap.resolve_state_files(app_dir, manifest, env=outside_env)
            self.assertNotIn("outside_only.db", " ".join(files_out))

            # Both Run background worker and Persist state on exit receive config env secrets
            wf = (ROOT / ".github" / "workflows" / "worker.yml").read_text(encoding="utf-8")
            run_sec = wf.split("Run background worker", 1)[1].split("Persist state on exit", 1)[0]
            persist_sec = wf.split("Persist state on exit", 1)[1].split("Dispatch next shift", 1)[0]
            self.assertIn("TERTIARY_CONFIG_ENV", run_sec)
            self.assertIn("APP_CONFIG_ENV", persist_sec)
            self.assertIn("SECONDARY_CONFIG_ENV", persist_sec)
            self.assertIn("TERTIARY_CONFIG_ENV", persist_sec)

    def test_no_hardcoded_credentials_in_runner(self) -> None:
        import re
        pat = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_-]{12,}\b|\bgithub_pat_[A-Za-z0-9_]{16,}\b")
        for f in [
            ROOT / "bootstrap.py",
            ROOT / "state_sync.py",
            ROOT / "run_app.py",
            ROOT / "supervisor.py",
            ROOT / "dispatch_next.py",
            ROOT / ".github" / "workflows" / "worker.yml",
            ROOT / ".github" / "workflows" / "ci.yml",
        ]:
            txt = f.read_text(encoding="utf-8")
            self.assertIsNone(pat.search(txt), f"Unexpected token pattern in {f.name}")


if __name__ == "__main__":
    unittest.main()
