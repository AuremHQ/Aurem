# Skills and MCP audit (scope: this repo folder only)

Audited 2026-12-15 by reading the tree (observed, not assumed).

## `.agents/skills/` — 26 skills, all with a `SKILL.md`
Superpowers set + agent-readiness/SEO skills (see `.agents/skills/README-superpowers.md`). Only `systematic-debugging` ships an executable script (1 file); the rest are text. Not independently scanned in this PR: **SkillSpector scan has not been run on these 26** — recorded as a gap, not claimed clean.

## `.claude/` — settings are tracked in git
- `.claude/settings.json`: 51 allow-rules, 0 deny-rules. Contains hard-coded scratchpad paths from one past session and `curl` allows for `api.github.com/repos/polarisbuiltinc-wq/Aurem/...` (a different repo owner than AuremHQ).
- `.claude/settings.local.json`: 44 allow-rules, 0 deny-rules; tracked in git although the name says "local" (`CLAUDE.md` warns not to commit it).
- No `.mcp.json` in this repo.
- Recommendation (not applied here — settings changes need Teji's GO): untrack `settings.local.json`, drop the stale session-specific allow-rules, add deny-rules for `git push` and `rm -rf`.

## Added by this PR
`.claude/agents/{design,arch,dev,qa,deploy}.md` — text prompts only; no new skills or MCP servers installed.
Rule: no skill/MCP is added to this repo without a SkillSpector scan recorded here.
