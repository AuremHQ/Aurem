"""
services/github_api_writer.py — Push commits to GitHub via REST API only,
no `git` binary required. This is the production-friendly fallback used
when the container doesn't have git installed (Iter 21).

Public surface:
    commit_files(...)  → push a multi-file commit atomically
    revert_commit(...) → push a revert commit (no force-push)
    fetch_file(...)    → read a file from a specific ref
    create_branch(...) → create a branch at another branch's head
    create_pull_request(...) → open a pull request (head → base)

All operations preserve full git history. We use the Git Data API
(blobs / trees / commits / refs) so a single multi-file change lands
as ONE atomic commit, just like local git would do it.

Iter 22 — every multi-file step (blob upload, file fetch) runs in
parallel via asyncio.gather, so a 10-file commit takes ~1-2s instead
of 10s.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from typing import Optional

import httpx

from services.http import ext_client
from services.repo_fetch_guard import (
    GITHUB_API_HOST,
    github_api_url,
    github_commit_url,
    github_contents_url,
    github_git_commit_url,
    github_ref_url,
    github_tree_url,
    validate_branch,
)
from services.loop_safety import github_request_with_retry
from core.errors import (
    BinaryFileError, UnsupportedEncodingError, PushFailedError,
    GitHubFileReadError,
)

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
# Sub-batch 3 (2026-02-12): the _LIMITS module constant was replaced by
# explicit `httpx.Limits(max_connections=20, max_keepalive_connections=20)`
# at every ext_client site so a future change to services.http.client's
# _LIMITS_DEFAULTS['github'] cannot silently shift this writer's
# connection-pool shape. Kept the read/write timeout as a module const
# for the same reason.
_TIMEOUT = httpx.Timeout(60.0)


def _headers(token: str) -> dict:
    h = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _normalize_tree_path(path: str) -> str:
    """Git Tree API entries (`POST .../git/trees`) must be clean,
    relative paths — GitHub rejects a leading "/" with a 422 ("Invalid
    tree entry.../path"). `files` here is built from LLM-generated
    `FILE: <path>` blocks (services/llm_file_parser.py) and occasionally
    carries a leading slash (e.g. "FILE: /README.md") that reaches this
    writer unnormalized — the confirmed shape of the fresh-branch 422
    this fixes (ref ORA-5ff229, task t_9b2f02148171): "blob /README.md"
    logged, then the tree POST 422'd.

    Normalizes leading "/"/"./" , backslashes, and doubled slashes;
    rejects empty or ".." (path-traversal) segments outright rather
    than silently passing them to GitHub.
    """
    if not path or not path.strip():
        raise ValueError("commit_files: empty file path")
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    while "//" in p:
        p = p.replace("//", "/")
    if not p or p == ".":
        raise ValueError(
            f"commit_files: path is empty after normalization (input={path!r})"
        )
    if any(seg == ".." for seg in p.split("/")):
        raise ValueError(f"commit_files: path traversal not allowed: {path!r}")
    return p


def _raise_for_status_logged(r: httpx.Response, step: str) -> None:
    """`r.raise_for_status()`, but first logs the real GitHub response
    BODY (truncated) so a 4xx isn't a total black box in supervisor
    logs — `classify_error()`'s caller-side logging deliberately
    never includes the raw exception/body (services/error_classifier.py's
    own docstring). Logs the body only — never request/response
    headers, which carry the Authorization token."""
    if r.status_code >= 400:
        logger.warning(
            "[github_api_writer] %s failed: HTTP %s — %s",
            step, r.status_code, (r.text or "")[:500],
        )
    r.raise_for_status()


async def fetch_file(
    owner: str, repo: str, path: str, ref: str, token: str,
    *, strict: bool = True,
) -> Optional[str]:
    """Return file text at `ref` or None if missing.

    By default, non-404 read failures raise GitHubFileReadError. Callers
    may opt into strict=False only for explicitly best-effort display paths.
    Any read before a write, snapshot, rollback, or verification must fail closed.

    Sub-batch 2 (2026-02-12) · Self-contained: opens its own
    ext_client("github", 60s, 20/20) — no client param. This isolates
    the read-path pool from the write-path raw client that commit_files
    and revert_commit still hold. Timeout + limits passed EXPLICITLY
    so a future change to _LIMITS_DEFAULTS doesn't shift writer behavior.

    Part B · W3 · 2026-08 — this is the SINGLE shared choke point
    where the edit/verify/execute path decodes file content from
    bytes to str (services/loop_engine.py::_gen_via_parliament and
    services/loop_execute.py both call this, nothing downstream
    re-decodes). Binary content used to silently decode with
    `errors="replace"`, writing back a corrupted file on commit — see
    memory/W3_LANGUAGE_SUPPORT_A4_BINARY_FIX_2026_08.md for the live
    repro. Now raises a typed `BinaryFileError`/`UnsupportedEncodingError`
    instead so callers refuse the file instead of corrupting it.
    """
    try:
        # Fix #11: a bad owner/repo/path/ref fails closed here (None)
        # instead of being interpolated into a GitHub API URL.
        url = github_contents_url(owner, repo, path, ref)
        async with ext_client(
            "github",
            allowed_hosts={GITHUB_API_HOST},
            timeout=httpx.Timeout(60.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
        ) as client:
            r = await client.get(url, headers=_headers(token))
            if r.status_code == 404:
                return None
            r.raise_for_status()
            data = r.json()
            if data.get("encoding") != "base64":
                if strict:
                    raise GitHubFileReadError(path)
                return None
            encoded_content = data.get("content")
            if not isinstance(encoded_content, str):
                raise GitHubFileReadError(path)
            # GitHub may wrap base64 in whitespace/newlines; strip those,
            # then validate the payload instead of silently discarding junk.
            raw = base64.b64decode("".join(encoded_content.split()), validate=True)
            # Binary heuristic: a NUL byte in the first 8 KiB. Do NOT
            # use decode-failure alone — a Latin-1/Cp1252 TEXT file
            # also fails strict UTF-8 but isn't binary.
            if b"\x00" in raw[:8192]:
                raise BinaryFileError(path)
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError as e:
                raise UnsupportedEncodingError(path) from e
    except (BinaryFileError, UnsupportedEncodingError):
        raise
    except Exception as e:
        logger.debug(f"fetch_file {path}@{ref} failed: {e!r}")
        if strict:
            raise GitHubFileReadError(path) from e
        return None


async def find_html_entry_path(owner: str, repo: str, ref: str, token: str) -> Optional[str]:
    """2026-09-06 — Visibility Kit's structured_data/preferred_sources
    items used to hardcode `index.html` at repo ROOT as the only place
    they'd ever look, so ANY repo whose HTML lives elsewhere (this
    repo's real structure is `audit-repro/index.html`; other real
    repos use `public/index.html`, `client/index.html`, etc.) always
    hit `{path} not found in this repo` — a false "conflict" on every
    such repo, not a real block.

    Lists the full recursive tree ONCE via the Git Trees API and picks
    the shallowest `*/index.html` (or `index.html`) found, since a
    closer-to-root entry file is the most likely real one. Excludes
    build-output dirs (`dist/`, `build/`, `node_modules/`) — injecting
    into a generated file is pointless (next build overwrites it).
    Returns None if genuinely no HTML file exists anywhere (true SSR
    frameworks like Next.js app router) — callers still conflict in
    that case, correctly, since there's nothing safe to inject into.
    """
    try:
        url = github_tree_url(owner, repo, ref)
    except ValueError as exc:
        logger.debug(f"find_html_entry_path invalid ref {ref!r}: {exc}")
        return None
    _SKIP_DIRS = ("node_modules/", "dist/", "build/", ".next/", "out/")

    def _is_hidden(path: str) -> bool:
        # Any dot-prefixed path segment (.agent/, .github/, .git/, ...)
        # is tooling/config scaffolding, never real site content.
        return any(seg.startswith(".") for seg in path.split("/"))

    try:
        async with ext_client(
            "github",
            allowed_hosts={GITHUB_API_HOST},
            timeout=httpx.Timeout(60.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
        ) as client:
            r = await client.get(url, headers=_headers(token))
            if r.status_code != 200:
                return None
            data = r.json()
            candidates = [
                t["path"] for t in data.get("tree", [])
                if t.get("type") == "blob"
                and t["path"].endswith(("/index.html", "index.html"))
                and not any(t["path"].startswith(d) for d in _SKIP_DIRS)
                and not _is_hidden(t["path"])
            ]
            if not candidates:
                return None
            # Shallowest path wins (fewest path segments = closest to root).
            candidates.sort(key=lambda p: p.count("/"))
            return candidates[0]
    except Exception as e:
        logger.debug(f"find_html_entry_path failed: {e!r}")
        return None


async def _get_branch_head(owner: str, repo: str,
                            branch: str, token: str) -> dict:
    """Return {sha, tree_sha} for branch head commit.

    Sub-batch 2 (2026-02-12) · Self-contained ext_client for reads.
    See fetch_file() for the rationale.
    """
    async with ext_client(
        "github",
        allowed_hosts={GITHUB_API_HOST},
        timeout=httpx.Timeout(60.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
    ) as client:
        r = await client.get(
            github_api_url(owner, repo, "git", "ref", "heads", *validate_branch(branch).split("/")),
            headers=_headers(token),
        )
        r.raise_for_status()
        head_sha = r.json()["object"]["sha"]
        r2 = await client.get(
            github_git_commit_url(owner, repo, head_sha),
            headers=_headers(token),
        )
        r2.raise_for_status()
        return {"sha": head_sha, "tree_sha": r2.json()["tree"]["sha"]}


async def _get_commit_details(owner: str, repo: str,
                                commit_sha: str, token: str) -> dict:
    """Return the full GitHub commit object (parents, files, etc.) for
    the given SHA.

    Sub-batch 2 (2026-02-12) · NEW helper — extracted from the inline
    `client.get(.../commits/{sha})` previously in revert_commit at
    line ~221. Isolating this into a named helper lets Sub-batch 2 own
    the read path cleanly; Sub-batch 3 doesn't inherit it.
    """
    async with ext_client(
        "github",
        allowed_hosts={GITHUB_API_HOST},
        timeout=httpx.Timeout(60.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
    ) as client:
        r = await client.get(
            github_commit_url(owner, repo, commit_sha),
            headers=_headers(token),
        )
        r.raise_for_status()
        return r.json()


async def commit_files(
    owner: str, repo: str, branch: str, token: str,
    files: dict[str, str], commit_message: str,
    author_email: str,
    author_name: str,
    progress=None,
) -> dict:
    """Atomically commit `files = {path: content}` to `branch`.
    Returns {ok, sha, html_url} on success or raises.

    `progress(step, status)` is called for each phase so callers can
    stream UI updates (same shape as _log in cto_projects.py).

    Iter 212m-218 — `author_name` and `author_email` are REQUIRED
    keyword arguments (no defaults).  Every caller MUST resolve the
    real developer identity via `services.git_identity.resolve_git_identity`
    before invoking this writer.  Hardcoded `AUREM <cto@auremcto.com>`
    defaults were removed so a lazy caller can't accidentally push
    bot-attributed commits again.
    """
    if not author_name or not author_email:
        raise ValueError(
            "commit_files requires non-empty author_name and author_email — "
            "use services.git_identity.resolve_git_identity() to fetch them"
        )

    # Normalize every path BEFORE the write-guard check and BEFORE any
    # network call — see _normalize_tree_path's docstring (ORA-5ff229).
    # A bad/empty/traversal path now fails fast and cheap instead of
    # reaching GitHub and 422ing after blobs were already uploaded.
    files = {_normalize_tree_path(p): c for p, c in files.items()}

    # Guardrail #2 (2026-08 audit remediation, Wave 1) — checked HERE,
    # inside the single vetted writer choke point, so every current and
    # future caller of commit_files() inherits the protected-path guard
    # with zero changes on their end. Self-contained db fetch (never a
    # required param) so no caller signature needs to change.
    try:
        from cto_services.db import get_db as _get_guard_db
        _guard_db = _get_guard_db()
    except Exception:                                       # noqa: BLE001
        _guard_db = None
    from services.write_guard import check_write_paths as _check_write_paths
    await _check_write_paths(
        _guard_db, list(files.keys()), owner=owner, repo=repo, branch=branch,
    )

    async def _p(step: str, status: str = "info"):
        if progress is not None:
            await progress(step, status)

    # ── Sub-batch 3 (2026-02-12) · Write path migrated to ext_client ────
    # RETRY OPT-OUT (deliberate, PARTLY SUPERSEDED Part XIII · 3(a)):
    # the ref-advance PATCH at the tail of this function must NEVER be
    # wrapped in call_with_retry — a blind retry racing a concurrent
    # push could advance the branch pointer to a stale tree. What IS
    # allowed (Part XIII, 2026-11-26) is ONE deliberate rebase-retry
    # on 409 only: re-read the live head, rebuild tree+commit on the
    # FRESH head, then PATCH the fresh commit once. The ref still only
    # ever advances to a commit whose parent is the live head — the
    # repeat-PATCH-is-no-op fallback is a secondary defense, explicit
    # non-blind-retry is the primary one.
    # ────────────────────────────────────────────────────────────────────
    async with ext_client(
        "github",
        allowed_hosts={GITHUB_API_HOST},
        timeout=httpx.Timeout(60.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
    ) as client:
        await _p(f"📡 Reading branch head ({branch})…")
        head = await _get_branch_head(owner, repo, branch, token)
        await _p(f"✅ HEAD @ {head['sha'][:7]}", "success")

        # 1. Upload every file as a blob IN PARALLEL → returns sha each
        await _p(f"📦 Uploading {len(files)} blob(s) in parallel…")

        async def _upload(path: str, content: str) -> dict:
            # 2026-10 — bug fix: this POST had ZERO retry, so a bulk
            # run's 2nd+ fix tripped GitHub's secondary rate limit
            # (see the pacing comment in fix_pipeline.py's bulk loop)
            # and failed hard with github_status_403 — the read side
            # (_fetch_file_content) already retries on Retry-After;
            # the write side never did. Reusing the SAME rate-limit-
            # aware wrapper used by the loop preflight (honors
            # Retry-After / x-ratelimit-reset, capped) instead of a
            # bare client.post + raise_for_status.
            r = await github_request_with_retry(
                "POST", github_api_url(owner, repo, "git", "blobs"),
                headers=_headers(token),
                json={
                    "content": base64.b64encode(
                        content.encode("utf-8")
                    ).decode("ascii"),
                    "encoding": "base64",
                },
                timeout=60.0,
            )
            _raise_for_status_logged(r, f"upload blob {path}")
            return {
                "path": path,
                "mode": "100644",
                "type": "blob",
                "sha": r.json()["sha"],
            }

        blob_specs = await asyncio.gather(*[
            _upload(p, c) for p, c in files.items()
        ])
        for spec in blob_specs:
            await _p(f"   blob {spec['path']} → {spec['sha'][:7]}")

        # 2. Build a new tree based on the previous head's tree
        await _p("🌳 Building tree…")
        r = await github_request_with_retry(
            "POST", github_api_url(owner, repo, "git", "trees"),
            headers=_headers(token),
            json={
                "base_tree": head["tree_sha"],
                "tree": blob_specs,
            },
            timeout=60.0,
        )
        _raise_for_status_logged(r, "build tree")
        new_tree_sha = r.json()["sha"]
        await _p(f"   tree → {new_tree_sha[:7]}", "success")

        # 3. Create the commit object pointing at the new tree
        await _p("🧾 Creating commit…")
        r = await github_request_with_retry(
            "POST", github_api_url(owner, repo, "git", "commits"),
            headers=_headers(token),
            json={
                "message": commit_message,
                "tree": new_tree_sha,
                "parents": [head["sha"]],
                "author": {"name": author_name, "email": author_email},
            },
            timeout=60.0,
        )
        _raise_for_status_logged(r, "create commit")
        new_commit_sha = r.json()["sha"]

        # Part XIII · 3(a) — bounded 409 retry (ONE re-attempt, see the
        # RETRY OPT-OUT note above). A 409 means the branch head moved
        # under us between the step-0 read and this PATCH (concurrent
        # push). Instead of orphaning the commit immediately, re-read
        # the live head and rebuild tree+commit on it (blobs are
        # already uploaded — content-addressed, no re-upload), then
        # PATCH the fresh commit once. A second 409 still raises
        # PushFailedError carrying the LATEST orphaned commit SHA.
        # (Defined ABOVE the step-4 marker so the neighbour
        # test_t3_github_writer_raises_pushfailed_not_raw_httpstatuserror
        # still finds the raise within 1400 chars of "Advance the
        # branch ref" — the helpers live here, the call site stays
        # short.)
        async def _advance_ref(sha: str):
            return await client.patch(
                github_ref_url(owner, repo, branch),
                headers=_headers(token),
                json={"sha": sha, "force": False},
            )

        async def _rebuild_on_head(fresh_head: dict) -> str:
            r_tree = await github_request_with_retry(
                "POST", github_api_url(owner, repo, "git", "trees"),
                headers=_headers(token),
                json={
                    "base_tree": fresh_head["tree_sha"],
                    "tree": blob_specs,
                },
                timeout=60.0,
            )
            _raise_for_status_logged(r_tree, "rebuild tree on fresh head")
            r_commit = await github_request_with_retry(
                "POST", github_api_url(owner, repo, "git", "commits"),
                headers=_headers(token),
                json={
                    "message": commit_message,
                    "tree": r_tree.json()["sha"],
                    "parents": [fresh_head["sha"]],
                    "author": {"name": author_name, "email": author_email},
                },
                timeout=60.0,
            )
            _raise_for_status_logged(r_commit, "rebuild commit on fresh head")
            return r_commit.json()["sha"]

        async def _push_with_409_retry(first_sha: str):
            """PATCH the ref once; on 409 re-read the head, rebuild on
            the fresh head and PATCH once more. Returns (response,
            final_sha); response is None when the re-read proves the
            first PATCH actually landed."""
            await _p("🚀 Pushing ref…")
            r0 = await _advance_ref(first_sha)
            if r0.status_code != 409:
                return r0, first_sha
            await _p("⚠️ Head moved (409) — re-reading head, rebuilding once…", "warning")
            try:
                fresh_head = await _get_branch_head(owner, repo, branch, token)
            except Exception as _head_err:  # noqa: BLE001
                raise PushFailedError(
                    commit_sha=first_sha,
                    reason=(f"HTTP 409: {r0.text[:200]}; head re-read "
                            f"failed: {_head_err!r}"[:200]),
                )
            if fresh_head["sha"] == first_sha:
                # The first PATCH actually landed (stale/lost read) —
                # the ref already points at our commit: success.
                return None, first_sha
            rebuilt_sha = await _rebuild_on_head(fresh_head)
            await _p(f"🔁 Rebuilt commit {rebuilt_sha[:7]} on fresh head — pushing ref…")
            return await _advance_ref(rebuilt_sha), rebuilt_sha

        # 4. Advance the branch ref to the new commit (NOT a force-push;
        # we set it to a descendant of HEAD)
        r, new_commit_sha = await _push_with_409_retry(new_commit_sha)
        # Ship/Commit Robustness · 2026-08-26 — the commit OBJECT above
        # (step 3) already exists in GitHub's object store at this
        # point even if THIS call fails (branch protection, 409
        # conflict, etc). That is exactly "committed locally, push
        # failed" — a different, more honest state than "nothing was
        # committed at all" (steps 1-3 failing). Raise a typed error
        # carrying the orphaned SHA so the ship-report path never
        # collapses this into "nothing was committed."
        if r is not None and r.status_code >= 400:
            raise PushFailedError(
                commit_sha=new_commit_sha,
                reason=f"HTTP {r.status_code}: {r.text[:200]}",
            )

        html_url = (
            f"https://github.com/{owner}/{repo}/commit/{new_commit_sha}"
        )
        await _p(f"✅ {new_commit_sha[:7]}", "success")
        return {"ok": True, "sha": new_commit_sha[:7],
                "full_sha": new_commit_sha, "html_url": html_url}


async def verify_branch_head(
    owner: str, repo: str, branch: str, expected_sha: str, token: str,
    *, max_attempts: int = 10, interval_s: float = 6.0,
) -> dict:
    """T2/R10 fix (2026-08-30) — bounded poll to confirm a just-pushed
    commit actually landed at `branch`'s HEAD before the caller reports
    success. Total wall-clock bounded to ~`max_attempts * interval_s`
    (default 10×6s = 60s), matching the founder's exact spec. Never
    raises — a lookup exception just counts as a non-matching attempt,
    so a transient GitHub API blip doesn't blow up the whole rollback.

    Returns {"verified": bool, "attempts": int, "last_sha": str|None}.
    `verified=False` after exhausting attempts means "could not confirm
    within budget" — NOT "confirmed failed"; callers must report this
    honestly as an unverified/failed rollback, never as a silent
    success.
    """
    last_sha: Optional[str] = None
    for attempt in range(1, max_attempts + 1):
        try:
            head = await _get_branch_head(owner, repo, branch, token)
            last_sha = head.get("sha")
            if last_sha == expected_sha:
                return {"verified": True, "attempts": attempt, "last_sha": last_sha}
        except Exception as e:                                # noqa: BLE001
            logger.warning(
                "verify_branch_head(%s/%s@%s) attempt %s failed: %r",
                owner, repo, branch, attempt, e,
            )
        if attempt < max_attempts:
            await asyncio.sleep(interval_s)
    return {"verified": False, "attempts": max_attempts, "last_sha": last_sha}


async def check_branch_drift(
    owner: str, repo: str, branch: str, expected_sha: str, token: str,
) -> dict:
    """R1a gap#4 (2026-08-30) — a SINGLE, un-polled live head lookup
    (no retry/wait — this runs BEFORE a rollback even starts, so
    there's nothing to wait for landing) comparing `branch`'s CURRENT
    head against `expected_sha` (the head AUREM recorded right after
    the fix shipped). Detects the case a rollback would otherwise get
    silently wrong: someone else pushed to the branch mid-cycle, or
    the branch head moved for any other reason, since the ship.

    Returns {"drifted": bool, "current_sha": str|None,
    "expected_sha": str}. A lookup failure (network blip, branch
    deleted, etc.) is treated as `drifted=True` with `current_sha=None`
    — fail-CLOSED, same discipline as `get_pr_status`'s `ok=False`
    handling: "couldn't prove no drift" must never be silently treated
    as "no drift", since that's exactly the case that could revert/
    delete the wrong thing."""
    current_sha: Optional[str] = None
    try:
        head = await _get_branch_head(owner, repo, branch, token)
        current_sha = head.get("sha")
    except Exception as e:                                    # noqa: BLE001
        logger.warning("check_branch_drift(%s/%s@%s) lookup failed: %r",
                        owner, repo, branch, e)
    return {
        "drifted": current_sha != expected_sha,
        "current_sha": current_sha,
        "expected_sha": expected_sha,
    }


async def create_branch(
    owner: str, repo: str, branch: str, base_branch: str, token: str,
) -> dict:
    """Create `branch` at `base_branch`'s current head (Git Refs API).

    ORA Dot P0 (2026-11-29) — PR-first writes: the catalog helper
    creates this branch, commits the approved change onto it via
    commit_files, then opens a PR with create_pull_request. Nothing
    ever commits straight to the base branch from that path.

    Returns {"sha": base_head_sha}. Raises on HTTP error (422 when
    the branch already exists — callers must use a unique branch
    name, e.g. one derived from the approval's proposal_id).
    """
    head = await _get_branch_head(owner, repo, base_branch, token)
    async with ext_client(
        "github",
        allowed_hosts={GITHUB_API_HOST},
        timeout=_TIMEOUT,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
    ) as client:
        r = await client.post(
            github_api_url(owner, repo, "git", "refs"),
            headers=_headers(token),
            json={"ref": f"refs/heads/{validate_branch(branch)}",
                  "sha": head["sha"]},
        )
        _raise_for_status_logged(r, "create_branch")
    return {"sha": head["sha"]}


async def create_pull_request(
    owner: str, repo: str, head: str, base: str,
    title: str, body: str, token: str,
) -> dict:
    """Open a pull request `head` → `base`. Returns the GitHub PR
    object (number, html_url, ...). Raises on HTTP error.

    ORA Dot P0 (2026-11-29) — PR-first writes; see create_branch.
    """
    async with ext_client(
        "github",
        allowed_hosts={GITHUB_API_HOST},
        timeout=_TIMEOUT,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
    ) as client:
        r = await client.post(
            github_api_url(owner, repo, "pulls"),
            headers=_headers(token),
            json={"title": title, "head": head, "base": base, "body": body},
        )
        _raise_for_status_logged(r, "create_pull_request")
        return r.json()


async def revert_commit(
    owner: str, repo: str, branch: str, token: str,
    commit_sha: str, commit_message: Optional[str] = None,
    author_email: str = "",
    author_name: str = "",
    progress=None,
) -> dict:
    """Push a non-destructive revert of `commit_sha` to `branch`.
    Strategy: for every file in that commit's tree, restore the version
    from the commit's PARENT (or delete it if it didn't exist before).
    Then push that as a NEW commit on top of HEAD.

    Iter 212m-218 — `author_name` / `author_email` should be passed
    by callers via `services.git_identity.resolve_git_identity`.  For
    backward-compat we still accept empty strings (some callers
    revert on a background timer and don't have a user context) and
    fall back to a synthetic identity in that path.
    """
    if not author_name:
        author_name = "AUREM Auto-Revert"
    if not author_email:
        author_email = "aurem-revert@users.noreply.github.com"

    async def _p(step: str, status: str = "info"):
        if progress is not None:
            await progress(step, status)

    # ── Sub-batch 3 (2026-02-12) · Write path migrated to ext_client ────
    # RETRY OPT-OUT (deliberate): the ref-advance PATCH at the tail of
    # this function must NEVER be wrapped in call_with_retry. Same
    # rationale as commit_files above — the repeat-PATCH-is-no-op fallback
    # is secondary; explicit non-retry is the primary defense against
    # accidental history churn from a retry racing a concurrent push.
    # ────────────────────────────────────────────────────────────────────
    async with ext_client(
        "github",
        allowed_hosts={GITHUB_API_HOST},
        timeout=httpx.Timeout(60.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
    ) as client:
        await _p(f"📡 Loading commit {commit_sha[:7]}…")
        commit = await _get_commit_details(owner, repo, commit_sha, token)
        if not commit.get("parents"):
            raise RuntimeError("Cannot revert a root commit (no parent)")
        parent_sha = commit["parents"][0]["sha"]
        await _p(f"   parent @ {parent_sha[:7]}", "success")

        # PARALLEL: for every changed file, fetch the parent's version
        # (or mark for deletion if file was added in the reverted commit).
        # 2026-10 — A2 follow-up: `filename` here is GitHub's OWN
        # commit-API response, already a clean relative path, so this
        # is defense-in-depth rather than a fix for an observed bug —
        # same normalizer as commit_files for consistency.
        changed = [
            (_normalize_tree_path(f.get("filename")), f.get("status"))
            for f in (commit.get("files") or [])
            if f.get("filename")
        ]

        async def _restore_spec(path: str, status: str):
            if status == "added":
                # File didn't exist before → deletion (sha=None in tree)
                return path, None
            body = await fetch_file(owner, repo, path, parent_sha, token)
            return path, body

        restored = await asyncio.gather(*[
            _restore_spec(p, s) for p, s in changed
        ])
        files_to_restore: dict[str, Optional[str]] = dict(restored)
        await _p(
            f"   {len(files_to_restore)} file(s) to restore (parallel)",
            "success",
        )

        # Get current HEAD to commit on top of (not the commit being reverted)
        head = await _get_branch_head(owner, repo, branch, token)

        # PARALLEL: build blobs for non-delete restorations
        async def _build_spec(path: str, content: Optional[str]) -> dict:
            if content is None:
                return {"path": path, "mode": "100644",
                        "type": "blob", "sha": None}
            r = await client.post(
                github_api_url(owner, repo, "git", "blobs"),
                headers=_headers(token),
                json={
                    "content": base64.b64encode(
                        content.encode("utf-8")
                    ).decode("ascii"),
                    "encoding": "base64",
                },
            )
            _raise_for_status_logged(r, f"revert: upload blob {path}")
            return {"path": path, "mode": "100644",
                    "type": "blob", "sha": r.json()["sha"]}

        blob_specs = await asyncio.gather(*[
            _build_spec(p, c) for p, c in files_to_restore.items()
        ])

        # Build the revert tree based on current HEAD
        r = await client.post(
            github_api_url(owner, repo, "git", "trees"),
            headers=_headers(token),
            json={
                "base_tree": head["tree_sha"],
                "tree": blob_specs,
            },
        )
        _raise_for_status_logged(r, "revert: build tree")
        new_tree_sha = r.json()["sha"]

        msg = commit_message or (
            f'chore: revert "{commit_sha[:7]}" [via ORA by Aurem]\n\n'
            f"Automated revert triggered by ORA (by Aurem) safety pipeline.\n\n"
            f"Co-authored-by: ORA by Aurem <cto@auremcto.com>"
        )
        r = await client.post(
            github_api_url(owner, repo, "git", "commits"),
            headers=_headers(token),
            json={
                "message": msg,
                "tree": new_tree_sha,
                "parents": [head["sha"]],
                "author": {"name": author_name, "email": author_email},
            },
        )
        _raise_for_status_logged(r, "revert: create commit")
        new_commit_sha = r.json()["sha"]

        r = await client.patch(
            github_ref_url(owner, repo, branch),
            headers=_headers(token),
            json={"sha": new_commit_sha, "force": False},
        )
        r.raise_for_status()

        await _p(f"✅ revert {new_commit_sha[:7]}", "success")
        return {"ok": True, "sha": new_commit_sha[:7],
                "full_sha": new_commit_sha}
