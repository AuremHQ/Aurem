"""services/workspace_dir.py — pick a task workspace root the running user can write.

Iter 429. `/tmp/aurem-dev-projects` can exist but be owned by another user
(created by an earlier process/deploy), in which case creating a task
folder inside it fails with `[Errno 13] Permission denied` and the whole
Save-to-GitHub task dies. `Path.mkdir(exist_ok=True)` does not notice,
because the directory already exists. Check real write access instead and
fall back to a private per-user directory.
"""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def resolve_workspace(preferred) -> Path:
    path = Path(preferred)
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("workspace %s cannot be created: %r", path, exc)
    if path.is_dir() and os.access(path, os.W_OK | os.X_OK):
        return path

    uid = os.getuid() if hasattr(os, "getuid") else "user"
    fallback = Path(tempfile.gettempdir()) / f"aurem-dev-projects-{uid}"
    fallback.mkdir(parents=True, exist_ok=True, mode=0o700)
    logger.warning(
        "workspace %s is not writable by this process; using %s instead",
        path, fallback,
    )
    return fallback
