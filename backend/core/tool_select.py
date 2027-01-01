"""core/tool_select.py - capability-tag tool chooser (Teji 2026-12-31).

Replaces "one of 5 fat groups (up to 16 tools)" with "the 3-7 tools
this task actually needs". Every tool carries capability tags; the
task message is mapped to needed capabilities; tools are ranked by
tag match. Deterministic, no LLM, microseconds. Wired behind
TOOL_SELECT_V2 (default OFF) from core.tool_router.get_tools_for_task,
which orchestrator.chat_with_tools already calls.
"""
from __future__ import annotations

import re

MAX_TOOLS = 7
_MAX_PROMPT = 4000

# tool -> capabilities. `lint_tags` fails CI-side when a catalog tool
# has no entry (new tool = must be tagged).
CAPABILITY_TAGS: dict[str, frozenset] = {k: frozenset(v.split()) for k, v in {
    "read_repo_file": "read_code",
    "read_repo_files": "read_code multi",
    "patch_repo_file": "edit_code",
    "write_repo_file": "edit_code create",
    "get_repo_structure": "map",
    "list_repo_files": "map",
    "search_repo": "search_code",
    "semantic_search_repo": "search_code",
    "get_commit_diff": "history",
    "get_commit_history": "history",
    "get_repo_info": "repo_meta",
    "save_finding": "findings",
    "list_findings": "findings",
    "execute_bash": "run",
    "browser": "browse",
    "web_search": "web",
    "fetch_url": "fetch",
    "web_search_and_summarize": "web",
    "firecrawl_scrape": "fetch",
    "firecrawl_crawl_site": "fetch crawl",
    "find_usages": "usages",
    "get_dependencies": "deps",
    "get_env_vars": "env",
    "detect_framework": "framework",
    "list_issues": "issues",
    "get_pr_comments": "issues",
    "find_package_docs": "docs",
    "validate_syntax": "syntax",
    "e2b_run_code": "run",
    "vercel_account_info": "deploy_read",
    "vercel_list_projects": "deploy_read vercel_projects",
    "vercel_get_project_details": "deploy_read",
    "vercel_list_deployments": "deploy_read deploy_status",
    "vercel_get_deployment_logs": "deploy_read deploy_logs",
    "vercel_list_env_vars": "deploy_read env",
    "vercel_list_domains": "deploy_read vercel_domains",
    "vercel_trigger_deploy_hook": "deploy_write deploy_trigger",
    "vercel_create_project": "deploy_write project_create",
    "vercel_pause_project": "deploy_destructive",
    "vercel_resume_project": "deploy_write resume",
    "vercel_add_domain": "deploy_write domain_add",
    "vercel_delete_project": "deploy_destructive",
    "get_library_docs": "docs library",
    "sequential_thinking": "think",
}.items()}

_WRITE_CAPS = {"edit_code", "deploy_write", "deploy_destructive", "run"}

# capability -> (regexes on the lower-cased message, weight)
_NEEDS: dict[str, tuple[tuple[str, ...], int]] = {
    "edit_code": ((r"\b(fix|change|update|add|implement|refactor|rename|remove|replace|edit|patch|write|create|make|build|rewrite)\b",), 3),
    "read_code": ((r"\b(fix|change|update|what does|explain|how does|read|review|refactor|rename|debug|check|why|show|syntax)\b", r"\.\w{1,4}\b"), 3),
    "search_code": ((r"\b(search|find|where|which files|grep|across|everywhere|trace|debug|refactor)\b",), 2),
    "usages": ((r"\b(import|imports|usages?|used|callers?|references?|everywhere|rename)\b",), 4),
    "run": ((r"\b(run|execute|test|tests|pytest|npm|yarn|build|lint)\b",), 4),
    "syntax": ((r"\bsyntax\b", r"\b(lint|parse)\b"), 4),
    "web": ((r"\b(search the web|google|news|look up online|find online)\b", r"\bweb\b", r"\blatest (version|release|news|docs?|guide)\b"), 4),
    "fetch": ((r"https?://", r"\b(fetch|scrape|crawl)\b"), 5),
    "docs": ((r"\b(docs?|documentation|library|package|sdk|api reference|guide)\b",), 3),
    "library": ((r"\b(library|package|sdk|node library)\b",), 2),
    "history": ((r"\b(commits?|history|changed|diff|last \d+)\b",), 4),
    "issues": ((r"\b(issues?|pull request|pr comments?|tickets?)\b",), 4),
    "framework": ((r"\b(framework|stack)\b",), 5),
    "deps": ((r"\b(dependenc\w+|requirements|package\.json|packages)\b",), 5),
    "env": ((r"\b(env vars?|environment variables?|\.env|config values?)\b",), 5),
    "repo_meta": ((r"\b(repo info|repository info|about the repo|default branch)\b",), 3),
    "map": ((r"\b(structure|tree|layout|overview|files in)\b",), 3),
    "deploy_read": ((r"\b(vercel|deploy\w*|deployment|domains?|logs?)\b",), 3),
    "deploy_status": ((r"\b(deployments?|failing|failed|status)\b", r"\bdeploy\b"), 4),
    "deploy_logs": ((r"\b(logs?|build fail\w*|failing|why)\b",), 4),
    "vercel_projects": ((r"\b(projects?)\b",), 3),
    "vercel_domains": ((r"\b(domains?)\b",), 4),
    "deploy_write": ((r"\b(deploy|ship|release|publish|redeploy|trigger)\b",), 2),
    "deploy_trigger": ((r"\b(deploy|ship|release|publish|redeploy|trigger)\b",), 4),
    "project_create": ((r"\bcreate (a |new )?(vercel )?project\b",), 6),
    "domain_add": ((r"\badd (a |the )?domain\b",), 6),
    "resume": ((r"\b(resume|unpause)\b",), 6),
    "deploy_destructive": ((r"\b(delete|pause|remove)\b.*\b(vercel|project)\b", r"\b(vercel|project)\b.*\b(delete|pause)\b"), 6),
    "multi": ((r"\b(multiple|several|many|across|all the|everywhere|whole|entire)\b",), 3),
    "think": ((r"\b(whole flow|trace through|intermittent\w*|root cause|step[- ]by[- ]step|architecture|systematically|end[- ]to[- ]end)\b",), 6),
    "findings": ((r"\b(findings?|audit)\b",), 4),
    "browse": ((r"\b(open the site|browser|click|login page)\b",), 4),
}

# tie-break order when scores are equal (most generally useful first)
_PRIORITY = ["read_repo_file", "patch_repo_file", "search_repo", "write_repo_file",
             "read_repo_files", "find_usages", "execute_bash", "get_repo_structure"]

_RX = {cap: (tuple(re.compile(p) for p in pats), w) for cap, (pats, w) in _NEEDS.items()}


def lint_tags(catalog_names) -> list:
    """Names in the live catalog that have no capability tag."""
    return [n for n in catalog_names if not CAPABILITY_TAGS.get(n)]


def _needs(message: str) -> dict:
    out: dict = {}
    for cap, (pats, w) in _RX.items():
        hits = sum(1 for p in pats if p.search(message))
        if hits:
            out[cap] = w * hits
    return out


def _score_tools(needs: dict, destructive_ok: bool, read_only: bool) -> list:
    """(-score, name) for every catalog tool that matches a need."""
    scored = []
    for name, caps in CAPABILITY_TAGS.items():
        if "deploy_destructive" in caps and not destructive_ok:
            continue
        if read_only and caps & _WRITE_CAPS and not caps & {"deploy_read"}:
            # query tier reads; it may not write, run or deploy
            continue
        s = sum(needs.get(c, 0) for c in caps)
        if s <= 0:
            continue
        # specific caps weigh more than generic verbs; small priority tie-break
        s += 0.01 * (len(_PRIORITY) - _PRIORITY.index(name)) if name in _PRIORITY else 0
        scored.append((-s, name))
    return scored


def _keep_locate_and_read(picked: list, limit: int) -> list:
    """A model cannot change or explain what it cannot find and open:
    keep read_repo_file + search_repo in the picked list."""
    keep = ("read_repo_file", "search_repo")
    for must in keep:
        if must in picked:
            continue
        if len(picked) < limit:
            picked.append(must)
            continue
        drop = next((i for i in range(len(picked) - 1, -1, -1) if picked[i] not in keep), None)
        if drop is None:
            break
        picked[drop] = must
    return picked


def select_tools(message, tier: str, limit: int = MAX_TOOLS) -> list:
    """The 1..limit tool names this task needs. casual -> []."""
    if tier == "casual":
        return []
    msg = message.lower()[:_MAX_PROMPT] if isinstance(message, str) else ""
    limit = max(1, min(int(limit), MAX_TOOLS))
    needs = _needs(msg)
    read_only = tier != "agentic"
    scored = _score_tools(needs, "deploy_destructive" in needs, read_only)
    if not scored:
        base = ["read_repo_file", "search_repo", "get_repo_structure"]
        if not read_only:
            base += ["patch_repo_file", "write_repo_file"]
        return base[:limit]
    scored.sort()
    picked = [n for _s, n in scored[:limit]]
    if {"edit_code", "read_code"} & needs.keys():
        picked = _keep_locate_and_read(picked, limit)
    return picked[:limit]
