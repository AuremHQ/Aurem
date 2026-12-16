"""
routers/feature_understand.py — feature-understand workflow (2026-12-13).

POST /api/aurem-dev/feature-understand/analyze
  Body: {name, sources: [{kind, title, url|path, content}]}
  Returns the evidence-backed brief from
  services/feature_understand.py: what it does, how it works, proof,
  unknowns, do-not-copy flags, and a clean-room own-version plan
  (plus brief_markdown, usable directly as a build-task prompt).

Authenticated (current_dev). Deterministic, 0 LLM tokens — claims
come only from the supplied evidence, never invented.
"""
from __future__ import annotations

from fastapi import APIRouter, Header
from pydantic import BaseModel, Field

from cto_services.auth import current_dev
from services.feature_understand import analyze_feature

router = APIRouter(prefix="/feature-understand", tags=["Feature Understand"])


class FeatureSource(BaseModel):
    kind: str = "text"
    title: str = ""
    url: str = ""
    path: str = ""
    content: str = Field(default="", max_length=20000)


class FeatureUnderstandBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    sources: list[FeatureSource] = Field(default_factory=list, max_length=20)


@router.post("/analyze")
async def analyze(body: FeatureUnderstandBody,
                  authorization: str = Header(None)) -> dict:
    await current_dev(authorization)
    result = analyze_feature(
        body.name, [s.model_dump() for s in body.sources])
    return {"ok": True, **result}
