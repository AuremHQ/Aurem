"""Backend-served /.well-known/api-catalog (RFC 9264 linkset).

2026-11-19 - the static file that used to live at
frontend/public/.well-known/api-catalog was served by nginx as
application/octet-stream (extensionless file, and the host ignores the
frontend/public/_headers content types), which shadowed any backend
route. The catalog is now served here with Content-Type:
application/linkset+json, and the static file is removed.
"""

from fastapi.responses import JSONResponse

API_CATALOG_LINKSET = {
    "linkset": [
        {
            "anchor": "https://auremcto.com/",
            # 2026-12-23 — OpenAPI schema + interactive docs are no
            # longer public; the catalog points at the developer
            # portal page instead of the raw spec.
            "service-doc": [
                {"href": "https://auremcto.com/developers", "type": "text/html"},
            ],
        }
    ]
}


async def api_catalog_root(_request):
    return JSONResponse(API_CATALOG_LINKSET, media_type="application/linkset+json")
