"""
aurem_cto.routers.domain — Custom domain config.

Custom domains are managed in ONE place only: the hosting enterprise
platform (Aurem Deploy), on each project's Domains tab
(https://www.deploy.auremcto.com/app/projects.html). Ora no longer
accepts its own domain config — POST /config answers 410 pointing at
the platform. GET /config and the verification status stay readable so
any previously saved config can still be inspected.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel, Field

from cto_services.auth import current_dev
from cto_services.db import require_db

router = APIRouter(prefix="/domain", tags=["AUREM Domain"])

HOSTING_PLATFORM_PROJECTS_URL = "https://www.deploy.auremcto.com/app/projects.html"


class DomainConfigBody(BaseModel):
    domain:    str = Field(..., min_length=4, max_length=253)
    server_ip: str = Field(..., min_length=7, max_length=45)


def _payload(domain: str, ip: str, verification: dict | None = None) -> dict:
    apex = domain
    www = f"www.{domain}"
    dns_records = [
        {"type": "A", "name": "@",   "value": ip, "ttl": 300,
         "note": "apex record"},
        {"type": "A", "name": "www", "value": ip, "ttl": 300,
         "note": "www subdomain"},
    ]
    caddyfile = (
        f"{apex}, {www} {{\n"
        f"    encode zstd gzip\n"
        f"    reverse_proxy localhost:8001\n"
        f"    @frontend not path /api/* /ws/*\n"
        f"    handle @frontend {{\n"
        f"        reverse_proxy localhost:3000\n"
        f"    }}\n"
        f"}}\n"
    )
    return {
        "configured":  True,
        "managed_at":  "hosting_platform",
        "hosting_platform_url": HOSTING_PLATFORM_PROJECTS_URL,
        "domain":      apex,
        "server_ip":   ip,
        "dns_records": dns_records,
        "caddyfile":   caddyfile,
        "verify_cmd":  f"dig +short {apex}  &&  dig +short {www}",
        "ssl_note":    "Caddy auto-issues TLS via Let's Encrypt on first request.",
        "verification": verification or {
            "status": "pending",
            "last_check": None,
            "apex_ip":  None,
            "www_ip":   None,
        },
    }


@router.get("/config")
async def get_config(authorization: str = Header(None)) -> dict[str, Any]:
    me = await current_dev(authorization)
    from services.team_permissions import check_permission
    db = require_db()
    ctx = await check_permission(me, "domain", "read", db=db)
    row = await db.aurem_cto_domain_configs.find_one(
        {"user_id": ctx["effective_account_id"]}, {"_id": 0},
    )
    if not row:
        return {
            "configured": False,
            "managed_at": "hosting_platform",
            "hosting_platform_url": HOSTING_PLATFORM_PROJECTS_URL,
        }
    return _payload(row.get("domain"), row.get("server_ip"),
                    verification=row.get("verification"))


@router.post("/config")
async def save_config(body: DomainConfigBody,
                      authorization: str = Header(None)) -> dict[str, Any]:
    me = await current_dev(authorization)
    from services.team_permissions import check_permission
    db = require_db()
    await check_permission(me, "domain", "write", db=db)
    # One place only: new custom domains are added on the hosting
    # enterprise platform (project -> Domains tab), never here.
    raise HTTPException(410, {
        "error": "custom_domains_managed_on_hosting_platform",
        "hosting_platform_url": HOSTING_PLATFORM_PROJECTS_URL,
    })


@router.get("/verification/{domain}")
async def verification_status(domain: str,
                               authorization: str = Header(None)) -> dict[str, Any]:
    """Returns the latest 60-s probe result for the given domain."""
    me = await current_dev(authorization)
    db = require_db()
    row = await db.aurem_cto_domain_configs.find_one(
        {"user_id": me["user_id"], "domain": domain.lower()},
        {"_id": 0, "verification": 1, "server_ip": 1},
    )
    if not row:
        raise HTTPException(404, "domain_not_configured")
    return {
        "domain":       domain.lower(),
        "server_ip":    row.get("server_ip"),
        "verification": row.get("verification") or {"status": "pending"},
    }
