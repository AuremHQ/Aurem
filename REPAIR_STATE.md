# Aurem PR #549 Repair State

Branch: fix/critical-reliability-2027-01
PR: #549 (must remain draft; no merge/deploy)
Main: untouched
Last application commit observed: 315bc0f7fed4f0917c1877b37a57cb4c57cf97b4
Last CI merge ref: 899c786f9d4674c6852f92571df57ec7473605cb (CI merge ref before latest allowlist cleanup; new run pending)
Last CI run IDs: push 53330974840; PR 53330980635; scaffold 53330980673; regression 53330974866.

## Checklist
- W1 Backend failure delta triage: IN-PROGRESS — baseline artifact run 53294108942 / artifact pytest-results-baseline.zip / pytest_output.txt: 628 failed, 15 errors vs 516/16 baseline. One verified cluster of 39 failures in test_aurem_deploy_admin_2026_12_06.py is category (b): functional tests used legacy adm@x.test + is_admin/tier claims, but policy commit 8aa59e3d0adc15eb7e76df5f69fd7c998305279f intentionally normalizes these claims and requires FOUNDER_EMAILS. Updated its non-real_admin_gate fixture to configure adm@x.test as founder; strict gate tests remain unmodified (commit e3bbd5820e03632ac1d9ed86e2ec7f1b34a339b7). Second category-(b) failure: test_loop_gate_chat_stream_2026_01.py::TestIsUserAllowedUnit::test_admin_flag_bypasses expected insecure is_admin bypass; changed it to assert denial with per-test policy citation (commit 707daa268627aee6f37d1f50112ebe5fb04d89d8). Third category-(b) failure: test_iter212m130_loop_founder_gate.py::test_chat_loop_execution_mode_downgrade_logic duplicated an obsolete is_admin/tier-founder predicate; changed it to call production loop_beta.is_user_allowed and lock legacy admin/tier claims to prompt while allowing configured founder, Pro and Team (commit c08e05e847ddcae1d95bc9568ce0f40ea1fa007d). Evidence: run 53294108942 / pytest_output.txt lines 76074-76075 and the test failure context around line 46352. Fourth category-(b) cluster: four ToolsPage/notify-interest tests in test_iter212m158_admin_gate_and_tools_page.py were stale after UI-fix C1 commit 81a908f3f8359ed4dc6e8c57bce1a60b418600f2 changed preview cards to real links for live tools, removed the duplicate repo picker and removed the notify form. Updated those tests to assert the new contract, without changing production behavior (commit 315bc0f7fed4f0917c1877b37a57cb4c57cf97b4). Evidence: run 53294108942 / pytest_output.txt lines 24824-24822, 25063-25160, 25161-25258, 25259-25356.
- W2 Coverage ratchet: PENDING — NOT MEASURED on current commit.
- W3 Regression baseline lock: IN-PROGRESS — baseline must not increase; regression library run 53330974866 passed, but full baseline evidence pending.
- W4 Founder identity source of truth + cross-account denial test: IN-PROGRESS — `services.usage.is_founder_email` is now the shared identity policy for auth/loop/quota plus feature-window access, user deletion protection, and admin deletion protection. Removed 3 duplicate env-only checks; added 3 consistency tests in `test_regression_founder_identity_source_of_truth.py` (commit 6d92762a). Cross-account legacy-admin denial regression exists in `test_regression_iter2026_45_part2b_r5_fail_closed_ownership.py::TestFixPipelineJobOwnershipFailClosed::test_summary_endpoint_legacy_admin_flag_does_not_bypass_ownership`. Await CI proof.
- W5 RBAC route audit: IN-PROGRESS — 39 missing routes registered owner-only in 5b72e6f; complete 399-entry route-by-route verification NOT MEASURED.
- W6 Feature flags + fixed-findings cache review: PENDING — NOT MEASURED.
- W7 rerunfailures subset twice + plugin crash root cause: IN-PROGRESS — pinned pytest-rerunfailures upgraded 16.6 -> 16.7 (PyPI release 2026-09-17); 16.7 uses pytest_runtest_makereport wrapper hook instead of the old 16.6 hookwrapper path. Re-enabled plugin in main backend pytest job. Added two plugin-disabled runs of the exact previously retried quality-gate subset and a JUnit comparison/artifact; any status flip or deterministic failure makes the gate red. Fix commit 6757407082cb170c9cffa80859255d6a80db0bbf. CI evidence pending.
- W8 3 advisory allowlist expiry/tracking/upstream check: IN-PROGRESS — exactly 3 entries remain (2 extract-zip + 1 zod), each expires 2027-01-31 and now references tracking issue #552. G15 artifact 18479746113 / run 53332127641 reports exactly 3 allowlisted findings and 0 unhandled. Upstream re-check 2027-01-02: extract-zip still has no published patched npm version; zod is locked at 3.25.76 via chromium-bidi@14.0.0 -> zod ^3.24.1, with no compatible 3.x fix. Re-check due 2027-01-31. Withdrawn braces CVE-2026-93687 entry removed in cc60165559fbdcb9d1243b34f4f69421012e510b (GitHub Advisory Database withdrawal 2026-10-23).
- W9 final same-SHA gate sweep: PENDING.

## Current evidence / failure inventory
1. Scaffold mypy ratchet failure — run 53330980673/job 165161238423? (prior attempt 165161238619): 503 diagnostics vs frozen baseline 464. Exactly 39 diagnostics were in backend/services/admin_access_registry.py and mapped to the 39 newly added owner-only rows: list annotation incorrectly required screen_key str although those rows use None. Fixed in c5f8a1f843d5b35e9c9a4a406b462d2edd68e70e. Follow-up run 53331875910/job 165164096974 reports 434 diagnostics (registry diagnostics 0), down 69 from 503 and 30 below the frozen baseline 464. Ratchet remains red because it requires the baseline to be lowered to the measured count; no baseline change has been made yet. Remaining 434 diagnostics are pre-existing/other typing issues, not yet classified.
2. Backend pytest — status IN-PROGRESS, run 53330980635, job 165161860694. Downloaded artifact listing currently only trufflehog-jsonl and g15-cve-report; pytest report artifact NOT YET PRESENT.
3. Scaffold standards — PASS in run 53330980673.
4. Interaction reliability — PASS in run 53330980701.
5. Regression locks — PASS in run 53330974866.
6. Frontend build, G15 audit, secret scan, simulated-user QA — PASS in run 53330980635 (merge ref 1c505c6...); these do not establish W9 because backend/scaffold are not green.
7. Auto-deploy run 53330980590 cancelled; no deployment.

5. G15 allowlist — previous artifact run 53330980635, artifact g15-cve-report (18477968960), reports exactly 3 actual HIGH advisories allowlisted (2 extract-zip + 1 zod) while file contained 4 entries. Removed unused braces CVE-2026-93687 because GitHub Advisory Database marks it withdrawn on 2026-10-23; source: https://github.com/advisories/ghsa-vfj7-8cjw-p6xm. New G15 verification pending.

## Blocked
- None confirmed yet. No item may be marked BLOCKED without three attempts or an external/upstream blocker diagnosis.

## Last commit / next action
- Last branch commit SHA: 6d92762afad90d1d1f06fbaac91bac762483aeda
- Last observed CI: 53332576377 scaffold gates PASS on SHA a55a7b8; G15 artifact 18479746113 / run 53332127641 confirms exactly 3 entries. Backend pytest run 53332576317 was still in progress at last observation.
- Next concrete action: fetch latest runs for 315bc0f7fed4f0917c1877b37a57cb4c57cf97b4; verify the ToolsPage test updates, then update the backend-route assertions for the added telemetry admin gate and the CI-token ingestion route.