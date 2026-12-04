<div align="center">
<h1>✨ ORA by Aurem</h1>
<h3><span style="color:#7C3AED">The AI Engineer That Actually Commits.</span></h3>

> **No IDE. No broken loops. Just code that ships.**
> 🛠️ **ORA reads your codebase, writes the fix, and opens a draft PR — you review and merge.**

[![Founders 500](https://img.shields.io/badge/Founders-500-orange)](https://auremcto.com/) [![From $9/month](https://img.shields.io/badge/From-%249%2Fmonth-7C3AED)](https://auremcto.com/) [![OSS Core](https://img.shields.io/badge/OSS%20core-ora--grounding-brightgreen)](https://github.com/AuremHQ/ora-grounding) [![CI](https://github.com/AuremHQ/Aurem/actions/workflows/ci.yml/badge.svg)](https://github.com/AuremHQ/Aurem/actions/workflows/ci.yml)  [![License: Proprietary](https://img.shields.io/badge/License-Proprietary-lightgrey)](./LICENSE)
 

Live: **[auremcto.com](https://auremcto.com)** · Sister app: **[aurem.live](https://aurem.live)**

> **Status (24 Nov 2026):** app-mount fix live; SEO how-to merged (PR #363); deploy-share + relative `/api` merged (#353/#354); open PRs: none. Pricing is token plans $9/$19/$49 only — the token wallet is built but behind a flag that has never been on in production; the live gate is still task-based.
</div>

---

## 📑 Table of Contents

- [What ORA is](#what-ora-is)
- [✨ Features at a Glance](#features-at-a-glance)
- [🚀 Getting Started](#getting-started)
- [Architecture Map](#architecture-map)
- [Feature Log — Prod-Live vs Rolling Out](#feature-log)
- [Open Source](#open-source)
- [Pricing / Tiers](#pricing--tiers)
- [Head-to-head](#head-to-head)
- [Tech Stack](#tech-stack)
- [Runbook (dev preview)](#runbook)
- [Support & Status](#support--status)

---

## 💡 <span style="color:#7C3AED">What ORA is</span> <a id="what-ora-is"></a>

ORA is an autonomous AI software engineer. It connects to your GitHub
repo, reads your codebase, writes production-ready code, runs security
scans, and ships each change as a draft PR for your review and
merge — all from a browser tab, no IDE required.

Two products in the same house:
- **auremcto.com** — this repo. The AI CTO / codebase engineer.
- **aurem.live** — sister app. Autonomous AI workforce for lead-gen,
  outreach, and business automation (Scout → Closer → Followup agents
    running 24/7).

    ---

    ## ✨ <span style="color:#7C3AED">Features at a Glance</span> <a id="features-at-a-glance"></a>

| Feature | What it does |
| --- | --- |
| 🤖 **Autonomous coding** | ORA reads your codebase, writes production-ready code, and ships it as a draft PR. |
| 🔒 **Security-first** | Every change runs security scans before it reaches your repo. |
| 📬 **Ship-via-PR** | Nothing is pushed directly — every change ships as a draft PR for your review and merge. |
| 🩺 **Codebase Health Scanner** | Scores your codebase across 7 categories. |
| 🔁 **Loop Mode — Verified Execution** | Verified execution, not a broken loop. |
| 🧭 **ORA Council** | Multi-model council with learning (logging + RAG, no weight training). |
| 🛡️ **Guard layers** | Hallucination and citation guards verify LLM output before any fix lands. |
| 💬 **Chat-native scan commands** | Run scans from chat. |
| 🔍 **AI-Visibility Kit** | SEO + GEO + AEO for your project. |
| 🚀 **Deploy Verify** | Verifies deploys before they are declared done. |

> 📋 Full details, availability (**🟢 PROD-LIVE** vs **🟡 ROLLING OUT**), and verification notes live in the [Feature Log](#feature-log) below — nothing here is claimed as live until it is verified live.

## 🚀 <span style="color:#059669">Getting Started</span> <a id="getting-started"></a>

1. 🌐 **Go to [auremcto.com](https://auremcto.com)** — no IDE, no install; ORA runs in your browser.
2. 🔗 **Connect your GitHub repo** — ORA reads your codebase to understand it.
3. 💬 **Describe the task in plain language** — a fix, a feature, or a full review.
4. 👀 **Review the draft PR and merge** — every change ships as a draft PR for your review; nothing lands without you.
5. 💳 **Pick a plan when you need more** — token plans from **$9/month**; see [Pricing / Tiers](#pricing--tiers).

---
## 🗺️ <span style="color:#0E7490">Architecture Map</span> <a id="architecture-map"></a>

    Deeper per-layer files live in `memory/architecture/01…07_*.md`. This
    is the one-screen mental model.

    ```
    ┌─────────────────────────────────────────────────────────────┐
    │                     USER (Browser / PWA)                     │
    └──────────────────────────┬──────────────────────────────────┘
                               │ HTTPS
                               ┌──────────────────────────▼──────────────────────────────────┐
                               │              FRONTEND — React SPA (port 3000)                │
                               │  Tailwind + Shadcn UI + Context API + SSE streaming          │
                               │  88 pages · ~279 custom components  (see memory/architecture/02) │
                               └──────────────────────────┬──────────────────────────────────┘
                                                          │  /api/aurem-dev/*  (Kubernetes ingress)
                                                          ┌──────────────────────────▼──────────────────────────────────┐
                                                          │              BACKEND — FastAPI (port 8001)                   │
                                                          │  102 include_router calls in `backend/main.py`               │
                                                          │  Router → Core (Parliament) → 345 Services → External APIs   │
                                                          └──────────┬───────────────┬───────────────┬──────────────────┘
                                                                     │               │               │
                                                                          ┌─────▼─────┐   ┌─────▼──────┐  ┌─────▼──────────────┐
                                                                               │  MongoDB  │   │ GitHub App │  │ LLM Providers        │
                                                                                    │ (Motor)   │   │ (install-  │  │ OpenRouter · Groq ·  │
                                                                                         │ 150+ cols │   │  based)    │  │ Anthropic (Emergent) │
                                                                                              └───────────┘   └────────────┘  │ Council A primary =  │
                                                                                                                                   │ claude-sonnet-4.5    │
                                                                                                                                                                        └──────────────────────┘
                                                                                                                                                                        ```

                                                                                                                                                                        ### Layer responsibilities (one line each)

                                                                                                                                                                        | Layer | Job | Docs |
                                                                                                                                                                        |-------|-----|------|
                                                                                                                                                                        | Frontend | React SPA — chat UI, dashboards, wizards, admin suite. `REACT_APP_BACKEND_URL` only. 88 pages · ~279 custom components. | `memory/architecture/02_frontend_spec.md` |
                                                                                                                                                                        | Backend Core "Parliament" | Intent classification + multi-agent routing (`backend/core/`) | `memory/architecture/03_backend_core_and_routers.md` |
                                                                                                                                                                        | Backend Routers | 102 HTTP endpoint groups (`backend/routers/`) — auth, scanning, fixing, repo, business, deploy, admin, QA, suggestions, verification | `03_…` |
                                                                                                                                                                        | Backend Services | 345 modules (`backend/services/`) — AI orchestration, scanners, fix engine, repo intelligence, safety guards, learning, billing, trust & verification | `memory/architecture/04_backend_services.md` |
                                                                                                                                                                        | Data Layer | MongoDB via Motor — users, projects, tasks, fixed-findings ledger, audit logs | `memory/architecture/05_data_and_integrations.md` |
                                                                                                                                                                        | Business Logic | Token wallet (`wallet.py`, behind `TOKEN_BILLING_MODE`, default off) + live task/quota system (`subscription_tiers.py` + `scan_fix_quota.py`) | `memory/architecture/06_business_logic_and_open_items.md` |
                                                                                                                                                                        | Demo Drift Guardrails | Reality contract for the marketing `/demo` route — audit before shipping any UI change it depicts | `memory/architecture/07_demo_drift.md` |

                                                                                                                                                                        ### The 5 core patterns (must-follow)

                                                                                                                                                                        1. **Parliament Pattern** — every AI request is classified by
                                                                                                                                                                           `core/intent_gateway.py` before `core/parliament.py` picks the
                                                                                                                                                                              agent. No endpoint may call an agent directly.
                                                                                                                                                                              2. **Fixed-Findings Ledger** — an applied fix goes into
                                                                                                                                                                                 `cto_fixed_findings` and stays hidden from rescans **until its PR
                                                                                                                                                                                    merges**. Prevents the health score from falsely regressing.
                                                                                                                                                                                    3. **Billing: token wallet (built) + task gating (live)** — A token
                                                                                                                                                                                       wallet system is built (`services/wallet.py`: promo/plan/purchased
                                                                                                                                                                                          buckets, hold/settle/release, idempotent ledger) and priced by
                                                                                                                                                                                             `services/pricing_engine.py` + `config/token_pricing.py`
                                                                                                                                                                                                (1 USD = 100 tokens, so $9 = 900, $19 = 1,900, $49 = 4,900 tokens).
                                                                                                                                                                                                   It sits behind `TOKEN_BILLING_MODE`, default `off`, which has never
                                                                                                                                                                                                      been `on` in production — so the live gate is still task-based:
                                                                                                                                                                                                         1 fix = 1 task, no severity-based pricing, gating in
                                                                                                                                                                                                            `services/scan_fix_quota.py`, deduction only on success via
                                                                                                                                                                                                               `record_scan_fixes()` — a failed fix never burns a task, and a
                                                                                                                                                                                                                  failed token run is fully refunded (`release()`). Per-action token
                                                                                                                                                                                                                     prices are still placeholders (estimates, not measured medians),
                                                                                                                                                                                                                        so no fixes-per-month figure is quoted from them.
                                                                                                                                                                                                                        4. **Local Snapshot Cache** — `.aurem_cache` holds a local git-tree
                                                                                                                                                                                                                           snapshot so scans stay fast and GitHub secondary rate limits stay
                                                                                                                                                                                                                              quiet. New repo-reading features read the snapshot first.
                                                                                                                                                                                                                              5. **Guard Layers** — `services/hallucination_guard.py` +
                                                                                                                                                                                                                                 `services/citation_guard.py` both verify LLM output before any
                                                                                                                                                                                                                                    fix hits a user repo.

                                                                                                                                                                                                                                    ### Council A live status

                                                                                                                                                                                                                                    Council A primary is `anthropic/claude-sonnet-4.5` (via OpenRouter).
                                                                                                                                                                                                                                    The on-boot probe + a 15-min background re-probe write outcomes to
                                                                                                                                                                                                                                    `council_health_probes` and expose live state at
                                                                                                                                                                                                                                    `GET /api/aurem-dev/admin/council/health`. The admin overview shows
                                                                                                                                                                                                                                    a prominent orange banner within one probe cycle if the primary ever
                                                                                                                                                                                                                                    degrades — the fallback is `z-ai/glm-5.2`, whose malformed XML
                                                                                                                                                                                                                                    tool-call emissions are absorbed by a lenient extractor in
                                                                                                                                                                                                                                    `services/tools_bridge.py`.

                                                                                                                                                                                                                                    ---

                                                                                                                                                                                                                                    ## 📋 <span style="color:#0E7490">Feature Log — Prod-Live vs Rolling Out</span> <a id="feature-log"></a>

                                                                                                                                                                                                                                    Every feature below is labeled with its **actual** current availability,
                                                                                                                                                                                                                                    not "ships today" as a blanket claim:
                                                                                                                                                                                                                                    - **🟢 PROD-LIVE** — running in production for real users right now.
                                                                                                                                                                                                                                    - **🟡 ROLLING OUT** — built and tested on preview; deploying to
                                                                                                                                                                                                                                      production, or still behind a safety gate pending its own
                                                                                                                                                                                                                                        verification. See "Two environments" further down: every fix lands
                                                                                                                                                                                                                                          on preview first, production catches up on the next redeploy.

                                                                                                                                                                                                                                          ### 🧭 Interaction Reliability Contract (`INTERACTION_CONTRACT_V1`) *(2026-09-23)*
                                                                                                                                                                                                                                          **Status: 🟡 ROLLING OUT** — sandbox-reproduced against real Mongo + real LLM
                                                                                                                                                                                                                                          calls, not yet production-verified (no production access from this agent).
                                                                                                                                                                                                                                          - 4 distinct timeout clocks (`services/timeout_clocks.py`): `connect` /
                                                                                                                                                                                                                                            `first_token` / `stream_idle` / `hard_deadline` — replaces one conflated
                                                                                                                                                                                                                                              elapsed-time signal; `hard_deadline` always mirrors the legacy timeout
                                                                                                                                                                                                                                                exactly, so a turn can only stop *earlier/clearer*, never later.
                                                                                                                                                                                                                                                - Idempotent retry replay (`services/chat_reliability.py`): every chat turn
                                                                                                                                                                                                                                                  is durably recorded in `chat_request_ledger` on acceptance. A retry of an
                                                                                                                                                                                                                                                    already-`completed` turn replays verbatim — zero new LLM call, zero new
                                                                                                                                                                                                                                                      tool dispatch. A self-healing reconciler cron marks stuck rows `unknown`
                                                                                                                                                                                                                                                        after 240s (never fakes `completed`/`cancelled`).
                                                                                                                                                                                                                                                        - Live E2E proof: real retry replayed in 206 ms with `replayed_from_retry:
                                                                                                                                                                                                                                                          true`; client-disconnect-mid-request repro confirmed the ledger row
                                                                                                                                                                                                                                                            durably written before any provider work, then correctly resolved to
                                                                                                                                                                                                                                                              `unknown` by the reconciler.
                                                                                                                                                                                                                                                              - `/chat/send` (non-streaming fallback) and `/ora` (separate advisor engine)
                                                                                                                                                                                                                                                                are out of scope this round — only `/chat/stream`, the live production
                                                                                                                                                                                                                                                                  chat path, received this treatment.

                                                                                                                                                                                                                                                                  ### 🔍 Evidence-Bound Trust & Verification *(2026-09-23)*
                                                                                                                                                                                                                                                                  **Status: 🟡 ROLLING OUT** — unit + live-endpoint tested on preview, not yet
                                                                                                                                                                                                                                                                  production-verified end-to-end against a real GitHub-connected project.
                                                                                                                                                                                                                                                                  Six-part audit + build against a trust/verifiability spec:
                                                                                                                                                                                                                                                                  - **Independent verification** — `task_independent_verifier.py` extends the
                                                                                                                                                                                                                                                                    existing Loop-Mode-only pattern to single-edit chat tasks, gated before
                                                                                                                                                                                                                                                                      commit/disk-write; both paths mirror into a shared append-only
                                                                                                                                                                                                                                                                        `task_verifications` ledger enforcing `verified_by != executed_by`.
                                                                                                                                                                                                                                                                        - **User-visible verification levels** — `VerificationLevelBadge.jsx`,
                                                                                                                                                                                                                                                                          surfaced on live task popups and persistent ship cards.
                                                                                                                                                                                                                                                                          - **Retroactive downgrade** — `services/task_downgrade.py`: a guarded
                                                                                                                                                                                                                                                                            `done → needs_review` transition via explicit "report an issue" or an
                                                                                                                                                                                                                                                                              implicit correction-report trigger; re-verify only, never a manual flip
                                                                                                                                                                                                                                                                                back to done.
                                                                                                                                                                                                                                                                                - **Trust-calibration metric** — `services/trust_calibration.py` + cron:
                                                                                                                                                                                                                                                                                  30-day correction-rate snapshot at `GET /admin/trust-calibration`, honest
                                                                                                                                                                                                                                                                                    "not enough data" instead of a fabricated 0% when there's nothing to
                                                                                                                                                                                                                                                                                      measure yet.
                                                                                                                                                                                                                                                                                      - **Pre-execution scope confirmation** — `services/scope_confirmation.py`
                                                                                                                                                                                                                                                                                        gates the real execution choke point using the classifier's own
                                                                                                                                                                                                                                                                                          `needs_confirm` signal; `ScopeConfirmCard.jsx` renders Confirm/Change/
                                                                                                                                                                                                                                                                                            Cancel before an ambiguous request runs.
                                                                                                                                                                                                                                                                                            - **Absolute-claim CI lint** — `backend/scripts/lint_absolute_claims.py`,
                                                                                                                                                                                                                                                                                              a required CI job that already caught and fixed one real "always works"
                                                                                                                                                                                                                                                                                                claim in production copy before this line was written.

                                                                                                                                                                                                                                                                                                ### 🔀 Ship-via-PR — never direct push
                                                                                                                                                                                                                                                                                                **Status: 🟢 PROD-LIVE (Kit 2.0 P0, 2026-11-27)** The Kit and the SEO orchestrator now share one engine (`backend/services/seo/kit_engine.py`) that ships ONLY as a draft PR to a throwaway branch (`auremcto/ship-visibility-kit-<project_id>`, labelled `auremcto/visibility-kit-apply`) so the merge webhook can track it. Direct commits to the base branch are deleted from the apply path. Apply is enabled per-request once `verify_kit_live()` finds a Kit marker on the project's live URL (proof recorded in `kit_live_proofs`); founder and preview default ON. Merged PRs promote `visibility_state` to `pr_merged` via the webhook, with a 6h reconciliation cron as fallback; a live marker promotes to `live`. Vanguard count note: the "25-pattern" figure in this doc and in `routers/feature_window.py` is stale — the real count is 28 (see E-15).

- Ships as a **draft PR to a throwaway branch**, never a direct push to
                                                                                                                                                                                                                                                                                                  your base branch — you review and merge yourself
                                                                                                                                                                                                                                                                                                  - Rollback closes/retracts the PR if it was never merged, or reverts
                                                                                                                                                                                                                                                                                                    the merge commit if it was
                                                                                                                                                                                                                                                                                                    - The safety model itself (PR-only by default) is not something other
                                                                                                                                                                                                                                                                                                      AI coding tools ship

                                                                                                                                                                                                                                                                                                      ### 🛡️ Vanguard Security Scanner
                                                                                                                                                                                                                                                                                                    
10957-probe
