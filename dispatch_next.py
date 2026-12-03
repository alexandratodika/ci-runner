"""Trigger the next scheduled worker shift via GitHub workflow_dispatch API."""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Callable, List, Tuple

from bootstrap import sanitize_repo

_DEFAULT_API_BASE = "https://api.github.com"


def _dispatch_once(
    repo: str,
    workflow_file: str,
    ref: str,
    token: str,
    api_base: str = _DEFAULT_API_BASE,
    timeout: float = 20.0,
) -> Tuple[int, str]:
    url = f"{api_base.rstrip('/')}/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    payload = json.dumps({"ref": ref}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "ci-runner-handover",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), "ok"
    except urllib.error.HTTPError as exc:
        return int(exc.code), f"http_{exc.code}"
    except Exception as exc:
        return 0, f"net_{type(exc).__name__}"


def dispatch_next_shift(
    repo: str,
    workflow_file: str,
    ref: str,
    tokens: List[Tuple[str, str]],
    *,
    retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
    request_fn: Callable[..., Tuple[int, str]] = _dispatch_once,
) -> Tuple[bool, str, int]:
    """Attempt workflow_dispatch across candidate tokens with retry on transient errors.

    Returns (succeeded, source_label, last_http_status). Never exposes raw token values.
    """
    clean_repo = sanitize_repo(repo)
    clean_wf = (workflow_file or "worker.yml").strip()
    clean_ref = (ref or "main").strip()
    if not clean_wf or "/" in clean_wf or ".." in clean_wf:
        raise ValueError("Invalid workflow filename")

    last_label = "none"
    last_status = 0
    for label, tok in tokens:
        token_val = (tok or "").strip()
        if not token_val:
            continue
        last_label = label
        for attempt in range(1, max(1, retries) + 1):
            status, _reason = request_fn(clean_repo, clean_wf, clean_ref, token_val)
            last_status = status
            if status in (200, 201, 202, 204):
                return True, label, status
            # 401/403/404/422 are non-retryable for this token; move immediately to fallback token
            if status in (401, 403, 404, 422):
                break
            if attempt < retries:
                sleep_fn(float(attempt * 2))
    return False, last_label, last_status


def main() -> int:
    repo = os.getenv("TARGET_REPO") or os.getenv("GITHUB_REPOSITORY") or ""
    workflow_file = os.getenv("WORKFLOW_FILE") or "worker.yml"
    ref = os.getenv("TARGET_REF") or "main"

    candidates: List[Tuple[str, str]] = [
        ("GITHUB_TOKEN", os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN") or ""),
        ("FALLBACK_PAT", os.getenv("FALLBACK_PAT") or os.getenv("RUNTIME_PAT") or ""),
    ]

    ok, label, status = dispatch_next_shift(repo, workflow_file, ref, candidates)
    if ok:
        print(f"Handover dispatch accepted via {label} (HTTP {status})")
        return 0
    print(f"::error::Handover dispatch failed (last={label}, HTTP {status})", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
