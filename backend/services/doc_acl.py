"""services/doc_acl.py — document-level read permission (A17), 2026-12-31.

One fail-closed decision function, ``can_read``, used by retrieval to gate
every candidate document AFTER the bucket lookup. The bucket lookup is the
first wall; this is the second, so one index bug cannot leak a restricted
document.

A document's ACL is a plain dict (fields come from the stored row):

    owner_id          str   required — who created it
    visibility        str   "private" (default) | "restricted" | "tenant"
    allowed_user_ids  list  used by "restricted" — exact user ids
    tenant_id         str   optional — when set, the viewer must be in it

Rules, in order (anything unexpected is a deny):
  1. viewer id and owner id must be non-empty strings (blocks operator
     dicts such as ``{"$ne": None}``).
  2. a document that carries a tenant_id is readable only from that
     tenant — this beats ownership.
  3. "private": owner only. "restricted": owner or a listed user.
     "tenant": any viewer already inside the document's tenant.
  4. unknown visibility values (e.g. "public") are denied — a stored row
     cannot grant itself wider access.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

VISIBILITIES = ("private", "restricted", "tenant")


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def can_read(viewer_user_id: Any, viewer_tenant_id: Any, acl: Any) -> bool:
    """True only when the viewer is explicitly allowed to read the doc."""
    if not _is_id(viewer_user_id) or not isinstance(acl, Mapping):
        return False
    owner = acl.get("owner_id")
    if not _is_id(owner):
        return False

    doc_tenant = acl.get("tenant_id")
    if doc_tenant is not None:
        if not _is_id(doc_tenant) or not _is_id(viewer_tenant_id):
            return False
        if viewer_tenant_id != doc_tenant:
            return False
    elif viewer_tenant_id is not None and not _is_id(viewer_tenant_id):
        return False

    visibility = acl.get("visibility") or "private"
    if visibility not in VISIBILITIES:
        return False
    if viewer_user_id == owner:
        return True
    if visibility == "restricted":
        allowed = acl.get("allowed_user_ids")
        return isinstance(allowed, (list, tuple, set, frozenset)) and (
            viewer_user_id in allowed
        )
    if visibility == "tenant":
        return doc_tenant is not None
    return False
