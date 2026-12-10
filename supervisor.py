"""Process supervisor that arms shift handover only after the real child app stays healthy."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


def _terminate_child(proc: subprocess.Popen, grace_seconds: float = 12.0) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            proc.send_signal(signal.SIGINT)
        else:
            proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=max(1.0, float(grace_seconds)))
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
        return
    except Exception:
        pass
    try:
        proc.kill()
        proc.wait(timeout=3.0)
    except Exception:
        pass


def supervise_loop(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    shift_seconds: float = 19500.0,
    log_file: Optional[Path] = None,
    stop_flag: Optional[Path] = None,
    handover_flag: Optional[Path] = None,
    healthy_uptime: float = 20.0,
    stable_reset_uptime: float = 30.0,
    max_rapid_crashes: int = 5,
    backoff_base: float = 3.0,
    backoff_max: float = 30.0,
    poll_interval: float = 0.5,
    shutdown_grace: float = 12.0,
    install_signals: bool = False,
) -> int:
    """Supervise `cmd` for `shift_seconds`.

    Arms `handover_flag` ONLY when a live child process actually stays running continuously for
    at least `healthy_uptime` seconds. If the child crashes rapidly `max_rapid_crashes` times
    in a row (each with uptime < `stable_reset_uptime`), removes `handover_flag` and aborts
    immediately with exit code 1 so broken apps cannot schedule endless handover shifts.
    """
    if handover_flag is not None:
        try:
            handover_flag.unlink(missing_ok=True)
        except Exception:
            pass

    stop_requested = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    if install_signals:
        signal.signal(signal.SIGINT, _on_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _on_signal)

    def _should_stop() -> bool:
        return stop_requested or (stop_flag is not None and stop_flag.exists())

    end_ts = time.monotonic() + max(0.1, float(shift_seconds))
    ever_healthy = False
    rapid_crashes = 0
    aborted = False
    poll_s = max(0.02, float(poll_interval))
    healthy_s = max(0.05, float(healthy_uptime))
    stable_s = max(healthy_s, float(stable_reset_uptime))
    max_crashes = max(1, int(max_rapid_crashes))

    while not _should_stop() and time.monotonic() < end_ts:
        log_fh = None
        proc: Optional[subprocess.Popen] = None
        start_run = time.monotonic()
        run_armed = False
        try:
            if log_file is not None:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                log_fh = open(log_file, "ab")
                out_dest: Any = log_fh
            else:
                out_dest = None
            proc = subprocess.Popen(
                list(cmd),
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                stdout=out_dest,
                stderr=subprocess.STDOUT if out_dest is not None else None,
            )
            while proc.poll() is None:
                now = time.monotonic()
                run_elapsed = now - start_run
                if not run_armed and run_elapsed >= healthy_s and not _should_stop():
                    run_armed = True
                    ever_healthy = True
                    if handover_flag is not None:
                        handover_flag.parent.mkdir(parents=True, exist_ok=True)
                        handover_flag.write_text("1\n", encoding="utf-8")
                if run_elapsed >= stable_s and rapid_crashes > 0:
                    rapid_crashes = 0
                if _should_stop() or now >= end_ts:
                    _terminate_child(proc, grace_seconds=shutdown_grace)
                    break
                rem = end_ts - now
                time.sleep(min(poll_s, max(0.02, rem)))
        finally:
            if proc is not None and proc.poll() is None:
                _terminate_child(proc, grace_seconds=shutdown_grace)
            if log_fh is not None:
                try:
                    log_fh.close()
                except Exception:
                    pass

        if _should_stop() or time.monotonic() >= end_ts:
            break

        rc = int(proc.returncode if (proc is not None and proc.returncode is not None) else -1)
        run_elapsed = time.monotonic() - start_run
        if run_elapsed >= stable_s:
            rapid_crashes = 0
        else:
            rapid_crashes += 1
        print(
            f"Worker process exited (code={rc}, uptime={int(run_elapsed)}s, rapid_restarts={rapid_crashes})",
            flush=True,
        )
        if rapid_crashes >= max_crashes:
            aborted = True
            if handover_flag is not None:
                try:
                    handover_flag.unlink(missing_ok=True)
                except Exception:
                    pass
            print(
                f"Aborting shift after {rapid_crashes} consecutive rapid crashes; handover blocked.",
                flush=True,
            )
            break

        backoff = min(float(backoff_max), max(float(backoff_base), rapid_crashes * float(backoff_base)))
        sleep_until = min(end_ts, time.monotonic() + backoff)
        while not _should_stop() and time.monotonic() < sleep_until:
            time.sleep(min(poll_s, max(0.02, sleep_until - time.monotonic())))

    if aborted:
        if handover_flag is not None:
            try:
                handover_flag.unlink(missing_ok=True)
            except Exception:
                pass
        return 1

    if _should_stop():
        return 0

    if not ever_healthy:
        if handover_flag is not None:
            try:
                handover_flag.unlink(missing_ok=True)
            except Exception:
                pass
        print(
            f"Worker never stayed healthy for {healthy_s:.0f}s; handover blocked.",
            flush=True,
        )
        return 1

    return 0


def main() -> int:
    if len(sys.argv) < 6:
        print("Usage: supervisor.py <app_dir> <shift_seconds> <log_file> <stop_flag> <handover_flag>")
        return 1
    app_dir = Path(sys.argv[1]).resolve()
    shift_seconds = max(1.0, float(sys.argv[2]))
    log_file = Path(sys.argv[3]).resolve()
    stop_flag = Path(sys.argv[4]).resolve()
    handover_flag = Path(sys.argv[5]).resolve()
    runner_script = Path(__file__).resolve().parent / "run_app.py"
    return supervise_loop(
        [sys.executable, str(runner_script), str(app_dir)],
        shift_seconds=shift_seconds,
        log_file=log_file,
        stop_flag=stop_flag,
        handover_flag=handover_flag,
        healthy_uptime=20.0,
        stable_reset_uptime=30.0,
        max_rapid_crashes=5,
        backoff_base=3.0,
        backoff_max=30.0,
        poll_interval=0.5,
        shutdown_grace=12.0,
        install_signals=True,
    )


if __name__ == "__main__":
    raise SystemExit(main())
