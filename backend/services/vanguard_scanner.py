"""
services/vanguard_scanner.py
============================

Iter 44 — pulls in 007's battle-tested secret + dangerous-code regex
catalog from the Vanguard skill collection. Pure stdlib regex — no
external dependencies, no LLM cost.

Used by:
  - services/design_linter.py    → blocks commits with critical secrets
  - services/mode_e_auditor.py   → static-scan pass during repo audit

We embed the regex defs inline (rather than importing the original 007
config.py from a non-package path) so the scanner stays self-contained
and ships with the AUREM repo. Source: 007 v1.0 — Antigravity Awesome
Skills, May 2026.
"""
from __future__ import annotations
import re
from typing import Iterable

# 2026-10 — C3 fix: `snippet` below is the raw matched SOURCE LINE —
# for a secret-pattern match that line, by definition, contains the
# actual secret value. Mask it the same way every other
# ORA-shows-a-secret surface now does (first 2 + last 2 chars).
from services.secret_masking import redact_secrets_in_text


# ─── Secret patterns (Vanguard 007 catalog) ─────────────────────────────
_SECRET_PATTERN_DEFS = [
    ("generic_api_key",
     r"""(?i)(?:api[_-]?key|apikey|api[_-]?secret|api[_-]?token)\s*[:=]\s*['\"]\S{8,}['\"]""",
     "CRITICAL"),
    ("aws_access_key",
     r"""(?:A3T[A-Z0-9]|AKIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA|ASIA)[A-Z0-9]{16}""",
     "CRITICAL"),
    ("aws_secret_key",
     r"""(?i)aws[_-]?secret[_-]?access[_-]?key\s*[:=]\s*['\"]\S{40}['\"]""",
     "CRITICAL"),
    ("password_assignment",
     r"""(?i)(?:password|passwd|pwd|senha)\s*[:=]\s*['\"][^'\"]{4,}['\"]""",
     "CRITICAL"),
    ("token_assignment",
     r"""(?i)(?:bearer|auth[_-]?token|access[_-]?token|refresh[_-]?token)\s*[:=]\s*['\"][^'\"]{16,}['\"]""",
     "CRITICAL"),
    ("private_key",
     # Iter 212m-224 — require a keychar (base64/PGP body) on the
     # NEXT line so we don't false-positive on placeholder JSX/form
     # strings like `"-----BEGIN OPENSSH PRIVATE KEY-----\n…\n-----END…"`.
     # `\n[A-Za-z0-9+/=]{20,}` catches only actual key material, not
     # ellipsis / template placeholders / documentation examples.
     r"""-----BEGIN\s+(?:RSA|DSA|EC|OPENSSH|PGP)?\s*PRIVATE\s+KEY-----\s*\n[A-Za-z0-9+/=]{20,}""",
     "CRITICAL"),
    ("github_token",
    r"""(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_.\-]{20,}""",
     "CRITICAL"),
    ("slack_token",
     r"""xox[bpors]-[0-9]{10,}-[A-Za-z0-9-]+""",
     "CRITICAL"),
    ("generic_secret",
     r"""(?i)(?<![_a-z])(?:secret|signing[_-]?key|encryption[_-]?key)\s*[:=]\s*['\"][^'\"]{16,}['\"]""",
     "HIGH"),
    ("db_connection_string",
     r"""(?i)(?:mysql|postgres|postgresql|mongodb(?:\+srv)?|redis|amqp):\/\/[^:]+:[^@]+@""",
     "CRITICAL"),
    ("stripe_live_key",
     r"""(?:sk|pk|rk)_live_[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    ("stripe_test_key",
     r"""(?:sk|pk|rk)_test_[A-Za-z0-9]{20,}""",
     "MEDIUM"),
    ("google_api_key",
     r"""AIza[0-9A-Za-z_-]{35}""",
     "CRITICAL"),
    ("sendgrid_key",
     r"""SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}""",
     "CRITICAL"),
    ("openai_key",
     # 2026-11-27 Vanguard 28 — exclude the vendor-prefixed siblings
     # (sk-ant- / sk-proj- / sk-or-) so their own rules own those
     # lines; without the lookaheads a dash-less future format would
     # double-fire both rules on the same line.
     r"""sk-(?!aurem[-_])(?!test[-_])(?!ant[-_])(?!proj[-_])(?!or[-_])[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    # ── 2026-11-27 Vanguard 28 — modern provider keys (Gitleaks/OWASP
    # set from the audit). Each has a vendor-distinct prefix so the
    # generic rules never double-fire. Deliberately NOT added:
    # google_aiza (⊂ google_api_key), openssh_pem (⊂ private_key —
    # header-only would reintroduce the iter 212m-224 FP),
    # db_url_password (⊂ db_connection_string), stripe_rk
    # (stripe_live_key already matches rk_live_).
    ("anthropic_key",
     r"""sk-ant-api03-[A-Za-z0-9_-]{20,}""",
     "CRITICAL"),
    ("openai_project",
     r"""sk-proj-[A-Za-z0-9_-]{20,}""",
     "CRITICAL"),
    ("openrouter_key",
     r"""sk-or-v1-[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    ("groq_key",
     r"""gsk_[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    ("xai_key",
     r"""xai-[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    ("huggingface",
     r"""hf_[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    ("telegram_bot",
     r"""\b\d{8,10}:[A-Za-z0-9_-]{35}\b""",
     "CRITICAL"),
    ("discord_bot",
     r"""[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}""",
     "CRITICAL"),
    ("npm_token",
     r"""npm_[A-Za-z0-9]{36}""",
     "CRITICAL"),
    ("pypi_token",
     r"""pypi-[A-Za-z0-9_-]{20,}""",
     "CRITICAL"),
    ("stripe_whsec",
     r"""whsec_[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    ("twilio_sid_key",
     r"""\bSK[0-9a-fA-F]{32}\b""",
     "CRITICAL"),
    ("resend_key",
     r"""re_[A-Za-z0-9]{20,}""",
     "CRITICAL"),
    ("jwt_compact",
     r"""\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b""",
     "HIGH"),
]

SECRET_PATTERNS = [
    (name, re.compile(p), sev) for name, p, sev in _SECRET_PATTERN_DEFS
]


# ─── Dangerous code patterns ────────────────────────────────────────────
_DANGEROUS_PATTERN_DEFS = [
    ("eval_usage",            r"""\beval\s*\(""",                                       "CRITICAL"),
    # Iter 212m-224 — `\bexec\s*\(` also matched JavaScript's RegExp
    # `.exec()`, JSON.exec, and any `foo.exec(bar)` method call.
    # Real Python `exec()` is called at module/global scope — never
    # as an attribute (`.exec(`). Require the previous char NOT be
    # `.` to eliminate the JS RegExp false-positive class.
    ("exec_usage",            r"""(?<![.\w])exec\s*\(""",                               "CRITICAL"),
    ("subprocess_shell_true", r"""subprocess\.\w+\(.*shell\s*=\s*True""",               "CRITICAL"),
    ("os_system",             r"""\bos\.system\s*\(""",                                 "HIGH"),
    # 2026-11-09 — devil's-advocate audit: os_system (above) was
    # already HIGH, but the same "destructive, shell-adjacent
    # capability written into shippable code" risk class had no rule
    # for actual file-deletion calls. A written patch containing one
    # of these sailed through Vanguard with zero findings before this.
    ("shutil_rmtree",         r"""\bshutil\.rmtree\s*\(""",                             "HIGH"),
    ("os_remove",             r"""\bos\.remove\s*\(""",                                 "HIGH"),
    ("os_unlink",             r"""\bos\.unlink\s*\(""",                                 "HIGH"),
    ("pickle_loads",          r"""\bpickle\.loads?\s*\(""",                             "HIGH"),
    ("yaml_unsafe_load",      r"""\byaml\.load\s*\((?!.*Loader\s*=)""",                 "HIGH"),
    ("requests_no_verify",    r"""(?:requests|httpx|urllib)\b.*\bverify\s*=\s*False""",          "HIGH"),
    ("sql_string_format",     r"""(?i)(?:execute|cursor\.execute)\s*\(\s*[f'\"]+.*\{""", "CRITICAL"),
    ("innerHTML_assignment",  r"""\.innerHTML\s*=""",                                   "HIGH"),
    ("dangerously_set_html",  r"""dangerouslySetInnerHTML""",                           "HIGH"),
    # ── 2026-11-27 Vanguard 28 — OWASP dangerous-code set. Deliberately
    # NOT added: next_ds_html (⊂ dangerously_set_html — Next.js uses
    # the same prop). All of these are code-only rules (see
    # _CODE_ONLY_RULES in scan_text) so docs/prose never fires them.
    # graphql_no_depth / express_no_limit use a negative lookahead:
    # they fire only when the setup line does NOT mention the guard —
    # single-line setups only; multi-line config is out of regex scope.
    ("ssrf_user_url",
     r"""(?:requests|httpx)\.(?:get|post|put|delete|patch|request)\s*\(\s*(?:f["']|\w*url|url|user_input|user_url)|urllib\.request\.urlopen\s*\(\s*(?:f["']|\w*url|url|user_input)|(?:fetch|axios\.(?:get|post))\s*\(\s*(?:f["'`]|\w*url|url|user_input)""",
     "HIGH"),
    ("xxe_xml_parse",
     r"""(?:xml\.etree\.ElementTree|lxml\.etree|ElementTree|\bET)\.(?:parse|fromstring)\s*\(""",
     "HIGH"),
    ("unsafe_redirect",
     r"""(?i)(?:redirect|HttpResponseRedirect)\s*\(\s*(?:request\.|user_|next\b|url\b)""",
     "MEDIUM"),
    ("cors_star",
     r"""(?i)(?:allow_origins\s*=\s*\[\s*["']\*["']|Access-Control-Allow-Origin["']?\s*[:=]\s*["']\*["']|CORS_ALLOW_ALL_ORIGINS\s*=\s*True)""",
     "HIGH"),
    ("debug_true",
     r"""(?i)(?:DEBUG\s*=\s*True|debug\s*=\s*True)""",
     "MEDIUM"),
    ("jwt_alg_none",
     r"""(?i)algorithms?\s*=\s*\[\s*["']none["']""",
     "CRITICAL"),
    ("crypto_md5_pass",
     r"""(?i)hashlib\.md5\s*\([^)]*\b(?:password|passwd|pwd)\b""",
     "HIGH"),
    ("django_raw",
     r"""(?i)(?:\.raw\s*\(|\.extra\s*\(|RawSQL\s*\()""",
     "HIGH"),
    ("command_popen",
     r"""\bos\.popen\s*\(""",
     "HIGH"),
    ("child_exec",
     r"""\bchild_process\.(?:exec|execSync|spawn|spawnSync|execFile)\s*\(""",
     "HIGH"),
    ("graphql_no_depth",
     r"""(?i)(?!.*\bdepth\b)(?:graphqlHTTP|ApolloServer)\s*\(""",
     "MEDIUM"),
    ("express_no_limit",
     r"""(?i)(?!.*\blimit\b)express\s*\.\s*(?:json|urlencoded)\s*\(\s*\)""",
     "MEDIUM"),
    ("path_traversal",
     r"""(?i)(?:open|send_file|send_from_directory)\s*\([^)]*(?:request\.|params|query|user_input|filename|\.\./)""",
     "HIGH"),
    ("cloud_metadata_ip",
     r"""169\.254\.169\.254""",
     "CRITICAL"),
]

DANGEROUS_PATTERNS = [
    (name, re.compile(p), sev) for name, p, sev in _DANGEROUS_PATTERN_DEFS
]


# ─── 2026-11-27 Vanguard 28 — catalog introspection + FP helpers ─────
# Generic/shape-based secret rules (match on the KEY NAME + a quoted
# value). These are the rules the os.environ/process.env skip and the
# placeholder-value downgrade apply to. Vendor-shaped rules match on
# the VALUE's shape (AKIA…, sk-ant-…, …) and are never downgraded.
_GENERIC_SECRET_RULES: frozenset[str] = frozenset({
    "generic_api_key", "aws_secret_key", "password_assignment",
    "token_assignment", "generic_secret", "db_connection_string",
})
_PLACEHOLDER_DOWNGRADE_RULES: frozenset[str] = frozenset({
    "generic_api_key", "password_assignment", "token_assignment",
    "generic_secret",
})
_PLACEHOLDER_VALUES: frozenset[str] = frozenset({
    "test", "test123", "test1234", "testing", "demo", "example",
    "changeme", "change-me", "password", "password123", "123456",
    "12345678", "placeholder", "sample", "dummy", "xxx", "xxxx",
    "your-secret-here", "your_api_key_here", "todo", "none", "null",
})
_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "test", "demo", "example", "changeme", "placeholder", "xxx",
    "sample", "dummy",
)


def _quoted_value(matched: str) -> str | None:
    """Pull the quoted literal out of a secret-rule match, if any."""
    m = re.search(r"""['"]([^'"]+)['"]""", matched or "")
    return m.group(1) if m else None


# A token STORAGE KEY NAME ('spg_access_token_storage_key_v1',
# 'app.refresh.token.key') names where a secret lives; it is not the secret.
# Only these generic key-name+quoted-value rules apply it (never password,
# never vendor-shaped rules). Needs a separator, a key-ish word, short
# word-like segments and no random-looking digit/letter mix.
_KEY_NAME_RULES: frozenset[str] = frozenset({
    "generic_api_key", "token_assignment", "generic_secret",
})
_KEY_NAME_SHAPE = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:[._:-][A-Za-z0-9]+)+$")
_KEY_NAME_HINT = re.compile(
    r"(?i)(token|key|secret|jwt|auth|session|credential|storage|pref|bearer|refresh|access)")


def _is_key_name_value(value: str) -> bool:
    v = (value or "").strip()
    if len(v) > 64 or not _KEY_NAME_SHAPE.match(v) or not _KEY_NAME_HINT.search(v):
        return False
    for seg in re.split(r"[._:-]", v):
        if len(seg) > 16:
            return False
        if len(seg) > 8 and re.search(r"[A-Za-z]", seg) and re.search(r"\d", seg):
            return False  # long letter+digit mix looks random, not a word
    return True

_STORAGE_KEY_SEGMENTS: frozenset[str] = frozenset({
    "token", "key", "secret", "password", "auth", "session",
    "access", "refresh", "user", "id", "name", "storage",
})


def _is_storage_key_name(value: str) -> bool:
    """True for a storage/preference KEY NAME like 'spg_refresh_token'.

    2026-12-31 SPG live: _keyRefreshToken = 'spg_refresh_token' was
    blocked as a hardcoded secret — the value is the name of the slot
    the token is stored in, not a token. A snake/kebab identifier made
    of plain words, one of them a key-ish word, is a name; a real
    secret value is high-entropy and does not read as words."""
    v = (value or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9]*(?:[_-][a-z0-9]+)+", v):
        return False
    segments = re.split(r"[_-]", v)
    return any(seg in _STORAGE_KEY_SEGMENTS for seg in segments) and all(
        seg.isalpha() or seg.isdigit() for seg in segments)


def _is_placeholder_value(value: str) -> bool:
    v = (value or "").strip().lower()
    if v in _PLACEHOLDER_VALUES:
        return True
    return any(v.startswith(p) for p in _PLACEHOLDER_PREFIXES)


# LOW level = vendor-shaped secret rules only (a secret whose VALUE
# shape proves it is a real credential — AKIA…, sk-ant-…, …). Generic
# rules are excluded: their key-name+quoted-value shape is exactly
# the class that false-positives on config/demo code.
LOW_SECRET_IDS: frozenset[str] = frozenset({
    "aws_access_key", "private_key", "github_token", "slack_token",
    "stripe_live_key", "google_api_key", "sendgrid_key", "openai_key",
    "anthropic_key", "openai_project", "openrouter_key", "groq_key",
    "xai_key", "huggingface", "telegram_bot", "discord_bot", "npm_token",
    "pypi_token", "stripe_whsec", "twilio_sid_key", "resend_key",
})
# Deep-round vendor secrets — same shapes, matched on full-file text.
DEEP_VENDOR_SECRET_IDS: frozenset[str] = frozenset({
    "secret_aws_access_key_deep", "secret_openai_key_deep",
    "secret_github_pat_deep", "secret_stripe_live_deep",
})
# Vendor-shaped secrets — real credential shapes that are a leak
# wherever they appear, including test/fixture/demo files. Exempt
# from the demo-path downgrade (a real AKIA key in a test file is
# still a real key in the repo).
VENDOR_SECRET_IDS: frozenset[str] = LOW_SECRET_IDS | DEEP_VENDOR_SECRET_IDS

# Markers proving a file mounts a body-size limit (LPDoS defence).
# When any is present, the lpdos rule does not fire for that file.
_BODY_LIMIT_MARKERS: tuple[str, ...] = (
    "ContentSizeLimit", "max_content_length", "MAX_CONTENT_LENGTH",
    "request_body_size", "body_size_limit", "limit_request_body",
)


def _file_has_body_limit(text: str) -> bool:
    if not text:
        return False
    if any(mk in text for mk in _BODY_LIMIT_MARKERS):
        return True
    # FastAPI per-field cap: Body(..., max_length=N) is not a body
    # limit, but a file that caps every body field is not the LPDoS
    # shape this rule hunts — treat it as a limit signal too.
    return "Body(" in text and "max_length" in text


def pattern_counts() -> dict:
    """Live catalog counts — the single source of truth for every
    "N-pattern" string in the codebase (README, UI badges, API
    responses, tests). Never hard-code a count elsewhere; call this.

    R1 = secrets + dangerous (the surface sweep). Deep (13) and
    chains are reported separately — deep rules are not R1 rules.
    """
    secrets = len(_SECRET_PATTERN_DEFS)
    dangerous = len(_DANGEROUS_PATTERN_DEFS)
    return {
        "secrets":   secrets,
        "dangerous": dangerous,
        "deep":      len(_DEEP_PATTERN_DEFS),
        "chains":    len(_CHAIN_DEFS),
        "total_r1":  secrets + dangerous,
    }


# ─── Public API ─────────────────────────────────────────────────────────
def scan_text(
    text: str,
    filepath: str = "",
    *,
    include_dangerous: bool = True,
) -> list[dict]:
    """Returns list of findings: {name, severity, line, snippet, source}."""
    if not text:
        return []
    findings: list[dict] = []

    # Python AST check — catches the syntax errors grep cannot find.
    # Treated as a CRITICAL finding so the pre-push gate blocks the commit.
    if filepath.endswith(".py"):
        try:
            import ast as _ast
            _ast.parse(text)
        except SyntaxError as _se:
            line_no = _se.lineno or 1
            lines = text.split("\n")
            snippet = (lines[line_no - 1] if 0 < line_no <= len(lines) else "").strip()[:120]
            findings.append({
                "name": "python_syntax_error",
                "rule": "python_syntax_error",
                "severity": "CRITICAL",
                "filepath": filepath,
                "line": line_no,
                "snippet": snippet,
                "message": f"SyntaxError: {_se.msg}",
                "source": "ast",
            })

    lines = text.split("\n")
    # Iter 212m-11 — per-line suppression. Any line carrying a
    # `# vanguard: ignore` / `// vanguard: ignore` marker is skipped
    # entirely by both the secret and dangerous-pattern sweeps so
    # developers can opt-out individual false-positives (e.g. a
    # placeholder demo creds line in production code) without having
    # to whitelist the whole file path.
    _SUPPRESS_MARKER = "vanguard: ignore"
    # Iter 212m-226 — Rules that only make sense against source code
    # (eval/exec in Python, innerHTML in JS) must NOT fire on shell
    # scripts / markdown / plain text where the same token appears
    # as documentation prose.  `qa/simulated-user/run.sh:59` used to
    # trigger `eval_usage` on the string "Running promptfoo eval …".
    _CODE_ONLY_RULES = {
        "eval_usage", "exec_usage", "subprocess_shell_true",
        "os_system", "pickle_loads", "yaml_unsafe_load",
        "sql_string_format",
        "innerHTML_assignment", "dangerously_set_html",
        # 2026-11-27 Vanguard 28 — every new dangerous rule is code-only
        # too (SSRF/XSS/config shapes in prose/docs are not findings).
        "ssrf_user_url", "xxe_xml_parse", "unsafe_redirect",
        "cors_star", "debug_true", "jwt_alg_none", "crypto_md5_pass",
        "django_raw", "command_popen", "child_exec",
        "graphql_no_depth", "express_no_limit", "path_traversal",
        "cloud_metadata_ip",
    }
    _is_code_ext = filepath.endswith(
        (".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rb",
         ".php", ".kt", ".cs", ".c", ".cpp", ".h", ".hpp")
    )
    for name, pattern, severity in SECRET_PATTERNS:
        # Iter 309 · Phase 0.2 — some SECRET rules use multi-line
        # regexes (e.g. `private_key` requires `\n[A-Za-z0-9+/=]{20,}`
        # after the header, iter 212m-224). Line-by-line iteration
        # cannot match those. Detect multi-line patterns by the
        # presence of `\n` in the compiled pattern string and run
        # them against the FULL text with pattern.search() instead.
        # Per-line iteration is preserved for the single-line rules
        # so line-number attribution and `# vanguard: ignore`
        # suppression still work as before.
        if "\\n" in pattern.pattern or "\n" in pattern.pattern:
            m = pattern.search(text)
            if m:
                # Attribute the finding to the line where the match
                # started.  `text[:m.start()]` counts newlines up to
                # the match; +1 because line numbers are 1-indexed.
                line_no = text[: m.start()].count("\n") + 1
                line_snippet = lines[line_no - 1].strip() if 0 < line_no <= len(lines) else ""
                # Respect the per-line suppression marker on the
                # header line — a developer opting-out with
                # `# vanguard: ignore` on the header line should
                # skip the finding even for multi-line rules.
                if _SUPPRESS_MARKER not in (lines[line_no - 1] if line_no <= len(lines) else ""):
                    findings.append({
                        "name": name,
                        "severity": severity,
                        "filepath": filepath,
                        "line": line_no,
                        "snippet": redact_secrets_in_text(line_snippet[:120]),
                        "source": "vanguard_007_secrets",
                    })
            continue
        for i, line in enumerate(lines, 1):
            if _SUPPRESS_MARKER in line:
                continue
            # 2026-11-27 Vanguard 28 — env lookups are not hardcoded
            # secrets. (The regexes already resist this FP class — they
            # need a quoted literal right after `=` — but the skip is
            # belt-and-braces for future regex loosening.) Applies to
            # the generic/shape rules only; vendor-shaped rules match
            # on the VALUE's shape, so a literal on the line is a real
            # secret even next to an env call.
            if name in _GENERIC_SECRET_RULES and (
                "os.environ" in line or "process.env" in line
            ):
                continue
            m = pattern.search(line)
            if m and name in _GENERIC_SECRET_RULES:
                _val = _quoted_value(m.group(0))
                if _val is not None and _is_storage_key_name(_val):
                    continue
            if m:
                sev = severity
                extra: dict = {}
                # 2026-11-27 — placeholder values (test123, changeme,
                # ...) on the generic/shape rules are INFO, not a
                # block. Vendor-shaped rules stay CRITICAL even in
                # tests/fixtures — a real AKIA/sk-ant- is a real leak.
                if name in _PLACEHOLDER_DOWNGRADE_RULES:
                    val = _quoted_value(m.group(0))
                    if val is not None and _is_placeholder_value(val):
                        sev = "INFO"
                        extra = {"downgraded": True,
                                 "downgrade_reason": "placeholder value"}
                    elif (name in _KEY_NAME_RULES and val is not None
                          and _is_key_name_value(val)):
                        sev = "INFO"
                        extra = {"downgraded": True,
                                 "downgrade_reason": "storage key name, not a secret value"}
                findings.append({
                    "name": name,
                    "severity": sev,
                    "filepath": filepath,
                    "line": i,
                    "snippet": redact_secrets_in_text(line.strip()[:120]),
                    "source": "vanguard_007_secrets",
                    **extra,
                })
                # A downgraded (placeholder / key-name) hit must not hide a
                # later REAL secret for the same rule: keep scanning.
                if not extra.get("downgraded"):
                    break
    if include_dangerous:
        # Iter 212m-229 — File-level DOMPurify detection. When the
        # file uses `DOMPurify.sanitize(` anywhere (import + at least
        # one call), any dangerouslySetInnerHTML / .innerHTML in
        # the file is assumed safe. Real sanitize calls often live
        # 5-20 lines away via useMemo / .then callbacks.
        file_uses_dompurify = "DOMPurify.sanitize" in text
        # Iter 212m-226 — Skip comment-only lines for dangerous-code
        # rules. JSDoc `* dangerouslySetInnerHTML` mentions and
        # `# eval() is dangerous` explainer comments were surfacing
        # as HIGH/CRITICAL findings on our own docs and code.
        # Only strips full-comment lines — inline `code // comment`
        # still gets scanned.
        _is_code_file = filepath.endswith(
            (".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rb",
             ".php", ".kt", ".cs", ".c", ".cpp", ".h", ".hpp")
        )

        def _is_comment_only(ln: str) -> bool:
            s = ln.strip()
            if not s:
                return False
            # Python / shell / YAML style
            if s.startswith("#"):
                return True
            # JS / TS / Java / C style
            if s.startswith("//") or s.startswith("/*") or s.startswith("*"):
                return True
            return False

        for name, pattern, severity in DANGEROUS_PATTERNS:
            # Iter 212m-226 — Code-only rules must skip non-code files.
            if not _is_code_ext and name in _CODE_ONLY_RULES:
                continue
            # 2026-11-27 — defusedxml IS the XXE fix; a file that
            # imports it has already mitigated the rule.
            if name == "xxe_xml_parse" and "defusedxml" in text:
                continue
            for i, line in enumerate(lines, 1):
                if _SUPPRESS_MARKER in line:
                    continue
                if _is_code_file and _is_comment_only(line):
                    continue
                if pattern.search(line):
                    # Iter 212m-229 — Context-aware downgrade. XSS
                    # sinks wrapped in `DOMPurify.sanitize(...)` are
                    # safe by construction. Check current line + next
                    # (multi-line JSX props often wrap the sanitize
                    # call one line below the prop keyword).
                    ctx_line = line
                    if i < len(lines):
                        ctx_line = ctx_line + " " + lines[i]  # lines is 0-indexed
                    sanitized = (
                        name in ("dangerously_set_html", "innerHTML_assignment")
                        and ("DOMPurify.sanitize" in ctx_line or file_uses_dompurify)
                    )
                    findings.append({
                        "name": name,
                        "severity": "INFO" if sanitized else severity,
                        "filepath": filepath,
                        "line": i,
                        "snippet": line.strip()[:120],
                        "source": "vanguard_007_dangerous",
                        **({"sanitized": True, "downgraded": True}
                           if sanitized else {}),
                    })
                    break
    return findings


def scan_file_blocks(blocks: dict[str, str]) -> list[dict]:
    # Iter 212m-229 — Skip scanner rule-definition files (self-ref
    # false positives — `generation_rules.py` literally spells out
    # every rule id including db_connection_string, eval_usage, etc.
    # and used to flood the report with 15+ critical false positives).
    from services.scanner_utils import is_scanner_rule_file
    out: list[dict] = []
    for path, content in (blocks or {}).items():
        if is_scanner_rule_file(path):
            continue
        # Iter 212m-229 — Skip `.env` / `.env.*` files entirely.
        # These are gitignored by construction — keys living there
        # are INTENTIONAL, not leaks.  Downgrading them to INFO
        # (as we do for demo paths) still floods the report with
        # 3+ critical entries every scan; skipping is cleaner.
        # A separate `env_committed_check` rule (below) still fires
        # if `.env` is missing from `.gitignore`, catching the real
        # threat model.
        low = path.replace("\\", "/").lower()
        if (low == ".env" or low.endswith("/.env")
                or "/.env." in low or low.split("/")[-1].startswith(".env.")):
            continue
        findings = scan_text(content, filepath=path)
        # Iter 212m-6 — file-pattern whitelist for false-positive scope.
        # Doc / template / example files legitimately contain placeholder
        # "secrets" (e.g. `password: "changeme"` in .env.example, demo
        # tokens in tests). Downgrade CRITICAL → INFO on these paths so
        # the commit isn't blocked, but the finding still surfaces in
        # the report for review.
        # 2026-11-27 — vendor-shaped secrets are exempt from the demo
        # downgrade: a real credential shape in a test file is still a
        # real leak in the repo. Generic/dangerous findings still
        # downgrade (placeholder secrets, eval() in test harnesses).
        if _is_safe_demo_path(path):
            for f in findings:
                if (f.get("severity") in ("CRITICAL", "HIGH")
                        and f.get("name") not in VENDOR_SECRET_IDS):
                    f["severity"]     = "INFO"
                    f["downgraded"]   = True
                    f["downgrade_reason"] = "demo/test/example file"
        out.extend(findings)
    return out


# Iter 212m-6 — path-pattern whitelist for vanguard severity downgrade.
# Strings (not regex) for fast `in`-based matching — these are paths
# where placeholder credentials are EXPECTED and a commit blocker
# would create user frustration.
_SAFE_DEMO_PATH_TOKENS: tuple[str, ...] = (
    ".env.example",
    ".env.template",
    ".env.sample",
    ".env.dist",
    "/tests/",
    "/test/",
    "/__tests__/",
    "/spec/",
    "/fixtures/",
    "/mocks/",
    "/.github/",
    "/docs/",
    "/documentation/",
    "readme.md",
    "changelog.md",
    "contributing.md",
    "/examples/",
    "/sample/",
    "/samples/",
    ".storybook",
)
_SAFE_DEMO_NAME_SUFFIXES: tuple[str, ...] = (
    "_test.py", "_test.js", "_test.ts",
    ".test.js", ".test.ts", ".test.jsx", ".test.tsx",
    ".spec.js", ".spec.ts", ".spec.jsx", ".spec.tsx",
    ".stories.js", ".stories.ts", ".stories.jsx", ".stories.tsx",
)


def _is_safe_demo_path(path: str) -> bool:
    """Return True if `path` is a docs / test / example file where
    placeholder credentials are acceptable."""
    if not path:
        return False
    p = path.lower()
    if p.endswith(_SAFE_DEMO_NAME_SUFFIXES):
        return True
    if any(tok in p for tok in _SAFE_DEMO_PATH_TOKENS):
        return True
    # Top-level matches: `tests/foo.py`, `docs/foo.md`, etc. need a
    # second prefix sweep since the `/<dir>/` tokens above only catch
    # nested cases.
    for prefix in (
        "tests/", "test/", "__tests__/", "spec/", "fixtures/",
        "mocks/", "docs/", "documentation/", "examples/",
        "sample/", "samples/",
    ):
        if p.startswith(prefix):
            return True
    return False


def has_critical(findings: Iterable[dict]) -> bool:
    return any(f.get("severity") == "CRITICAL" for f in findings)


def has_critical_or_high(findings: Iterable[dict]) -> bool:
    """SEC-007 (2026-08-20) — the chat/MCP write_repo_file hot path
    used CRITICAL-only (has_critical) so it wouldn't get Loop mode's
    fuller held-out-verifier review. Widening it to also block HIGH
    keeps the same sync/fast regex-only scan (no added latency, no
    extra model call) while closing the severity gap. Loop mode's own
    gate is untouched — this is a separate function, not a change to
    has_critical's existing callers."""
    return any((f.get("severity") or "").upper() in ("CRITICAL", "HIGH")
               for f in findings)


# ─── Iter 212m-66 — Multi-round deep-scan engine ────────────────────────
# Two-round scanner used by the /security-scan/run endpoint when the
# caller opts in with `two_round: true`.  Round 1 runs the full R1
# catalog (see pattern_counts() — 28 at audit time, 56 after the
# 2026-11-27 provider/OWASP additions) over every file (fast surface
# sweep).  Round 2 re-scans the files that surfaced MEDIUM+ findings
# in Round 1 using a deeper rule set (13 extra rules + ±10-line
# context capture + chained-vulnerability detection that escalates
# compound risks like `sql_string_format + requests_no_verify` in the
# same file to CRITICAL).
#
# Pure stdlib — no external deps, no LLM cost.  The two budgets are
# enforced via `time.monotonic()` so a pathological repo can never
# wedge the request loop:
#     ROUND 1 ≤ 15 s   ROUND 2 ≤ 25 s   (combined cap policed at the
#     caller in security_scan.py — 40 s total).
import time as _time

# 2026-11-29 — per-rule cap dropped (was _R2_MAX_HITS_PER_RULE = 3,
# lpdos 1): every hit of a rule in a file is reported.

# Deep-scan rule set — mirrors the 13 rules defined in
# routers/security_scan.py but re-anchored for line-by-line text
# scanning (no GitHub-API specific filters).  Kept inline so this
# module stays import-free of the router layer.
_DEEP_PATTERN_DEFS: list[tuple[str, str, str, str]] = [
    # (rule_id, regex, severity, description)
    ("secret_aws_access_key_deep",
     r"\bAKIA[0-9A-Z]{16}\b", "CRITICAL",
     "Hardcoded AWS access key id"),
    ("secret_openai_key_deep",
     r"\bsk-[a-zA-Z0-9]{32,}\b", "CRITICAL",
     "Hardcoded OpenAI / DeepSeek style API key"),
    ("secret_github_pat_deep",
     # 2026-09-27 P0-4 — widened charset too: GitHub's new ghs_
     # format embeds a JWT (dot-separated, base64url `-`/`_`), which
     # a plain [A-Za-z0-9] class would truncate-match on the first
     # dot/hyphen — verified this against a real-shaped synthetic
     # token before landing this.
     r"\bgh[psuo]_[A-Za-z0-9_.\-]{20,}\b", "CRITICAL",
     "Hardcoded GitHub token (PAT / OAuth / App)"),
    ("secret_stripe_live_deep",
     r"\bsk_live_[A-Za-z0-9]{20,}\b", "CRITICAL",
     "Hardcoded Stripe LIVE secret key"),
    ("ssti_jinja_user_render",
     r"Template\(\s*request\.|Template\(\s*body\.|render_template_string\(",
     "HIGH",
     "Server-side template render of user-controlled input"),
    ("sql_string_format_deep",
     r"""(execute|executemany)\s*\(\s*[fF]?["'][^"']*\{[^}]+\}""",
     "CRITICAL",
     "f-string SQL query — use parameterised cursors"),
    ("sql_percent_format_deep",
     r"""(execute|executemany)\s*\(\s*["'][^"']*%s[^"']*["']\s*%\s*""",
     "HIGH",
     "%-format SQL query — use cursor.execute(query, params)"),
    ("nosql_where_operator_deep",
     r"""["']\$where["']\s*:""", "HIGH",
     "MongoDB $where allows arbitrary JS execution"),
    ("nosql_raw_body_query_deep",
     r"""\.find\(\s*(request\.json|body\.dict|body\.\*\*|\*\*body|\*\*payload)""",
     "MEDIUM",
     "Mongo query built from raw request body"),
    ("redos_nested_quantifier_deep",
     r"""re\.(compile|match|search|sub)\s*\(\s*r?["'][^"']*\([^)]*[+*][^)]*\)[+*]""",
     "HIGH",
     "Nested quantifier — vulnerable to catastrophic backtracking"),
    ("lpdos_no_body_limit_deep",
     r"@(app|router)\.(post|put|patch)\(", "MEDIUM",
     "FastAPI write endpoint — confirm body size middleware is mounted"),
    ("clipboard_external_paste_deep",
     r"navigator\.clipboard\.readText\s*\(", "LOW",
     "Reads clipboard — sanitise before rendering as code"),
    ("replay_jwt_no_jti_deep",
     r"""jwt\.encode\(\s*\{[^}]*\}""", "MEDIUM",
     "JWT signed without jti — add unique id + iat for replay defence"),
]

_DEEP_PATTERNS = [
    (rid, re.compile(rx), sev, desc)
    for rid, rx, sev, desc in _DEEP_PATTERN_DEFS
]

# Chain-vulnerability map — when ALL of `requires` fire in the same
# file, we synthesise a single CRITICAL `chain` finding pointing at
# the first contributing line.  The pairs encode real-world exploit
# chains documented in the OWASP cheat sheets.
_CHAIN_DEFS: list[dict] = [
    {
        "id":       "chain_sql_plus_insecure_http",
        "requires": {"sql_string_format", "sql_string_format_deep",
                     "requests_no_verify"},
        "min_match": 2,        # at least 2 distinct rule_ids hit
        "severity": "CRITICAL",
        "desc":     "SQL injection sink + unverified outbound TLS — "
                    "compound exfiltration risk",
    },
    {
        "id":       "chain_eval_plus_secret",
        "requires": {"eval_usage", "exec_usage",
                     "generic_api_key", "secret_openai_key_deep",
                     "secret_github_pat_deep"},
        "min_match": 2,
        "severity": "CRITICAL",
        "desc":     "Dynamic code execution sink + nearby hardcoded "
                    "secret — full credential exfiltration path",
    },
    {
        "id":       "chain_dangerous_html_plus_eval",
        "requires": {"dangerously_set_html", "innerHTML_assignment",
                     "eval_usage"},
        "min_match": 2,
        "severity": "CRITICAL",
        "desc":     "Unsafe HTML sink + eval — DOM XSS to RCE pivot "
                    "if user input ever lands in either",
    },
    # 2026-11-27 Vanguard 28 — new chains over the new dangerous rules.
    {
        "id":       "chain_ssrf_plus_metadata",
        "requires": {"ssrf_user_url", "cloud_metadata_ip"},
        "min_match": 2,
        "severity": "CRITICAL",
        "desc":     "User-controlled outbound URL + cloud metadata IP "
                    "in the same file — SSRF to credential theft",
    },
    {
        "id":       "chain_path_traversal_plus_delete",
        "requires": {"path_traversal", "shutil_rmtree", "os_remove",
                     "os_unlink"},
        "min_match": 2,
        "severity": "CRITICAL",
        "desc":     "User-controlled file path + file-deletion call — "
                    "arbitrary file deletion via traversal",
    },
]


# Every rule id the scanner can emit (R1 + deep + chains + the AST
# syntax-error pseudo-rule). The LOW level filter uses it fail-closed:
# a finding whose rule is NOT in this set (e.g. a test stub's fake
# rule) is kept, never silently dropped.
ALL_RULE_IDS: frozenset[str] = frozenset(
    [n for n, _p, _s in _SECRET_PATTERN_DEFS]
    + [n for n, _p, _s in _DANGEROUS_PATTERN_DEFS]
    + [r for r, _x, _s, _d in _DEEP_PATTERN_DEFS]
    + [c["id"] for c in _CHAIN_DEFS]
    + ["python_syntax_error"]
)


def _scan_round1(
    file_blocks: dict[str, str],
    *,
    deadline: float,
) -> tuple[list[dict], dict[str, str]]:
    """Round 1 — fast surface sweep using the full R1 catalog
    (`scan_text`; see pattern_counts() for the live total).
    Returns `(findings, file_text_index)`.

    The file_text_index is reused by Round 2 so we don't re-fetch /
    re-decode the same content.  Bails out and returns whatever it
    has if the deadline is exceeded so a single huge file can't
    starve Round 2."""
    findings: list[dict] = []
    file_index: dict[str, str] = {}
    for path, content in (file_blocks or {}).items():
        if _time.monotonic() >= deadline:
            break
        file_index[path] = content or ""
        hits = scan_text(content or "", filepath=path)
        if _is_safe_demo_path(path):
            for f in hits:
                if (f.get("severity") in ("CRITICAL", "HIGH")
                        and f.get("name") not in VENDOR_SECRET_IDS):
                    f["severity"]         = "INFO"
                    f["downgraded"]       = True
                    f["downgrade_reason"] = "demo/test/example file"
        findings.extend(hits)
    return findings, file_index


def _scan_round2_file(
    path: str,
    text: str,
    *,
    deadline: float,
) -> list[dict]:
    """Run the deep-pattern catalog against one file and attach
    ±10-line context to every hit.

    2026-11-27 Vanguard 28 — the old `break` (one hit per rule per
    file) hid repeat offences. 2026-11-29 the per-rule cap (was 3,
    lpdos 1) was dropped: every hit of a rule in a file is reported.
    FP filters: sql_percent_format skips LIKE/ILIKE lines; replay_jwt
    skips lines whose payload already carries a jti; lpdos skips the
    whole file when a body-size limit is mounted. Snippets and context
    lines are masked (a deep secret hit's raw line is a secret)."""
    if _time.monotonic() >= deadline:
        return []
    lines = (text or "").split("\n")
    out: list[dict] = []
    _body_limited = _file_has_body_limit(text)
    for rid, pattern, severity, desc in _DEEP_PATTERNS:
        # LPDoS: reported per endpoint line; skipped for the whole
        # file when it mounts a body-size limit.
        if rid == "lpdos_no_body_limit_deep" and _body_limited:
            continue
        for i, line in enumerate(lines, start=1):
            if _time.monotonic() >= deadline:
                return out
            if "vanguard: ignore" in line or "security-scan: ignore" in line:
                continue
            if not pattern.search(line):
                continue
            # FP: %-format SQL with LIKE/ILIKE is a pattern, not an
            # injection sink — the %s is the LIKE operand.
            if rid == "sql_percent_format_deep" and re.search(
                r"(?i)\b(like|ilike)\b", line
            ):
                continue
            # FP: a JWT payload that already carries a jti is not a
            # replay risk (the text-scanner twin always had this
            # post-filter; the deep rule did not).
            if rid == "replay_jwt_no_jti_deep" and (
                '"jti"' in line or "'jti'" in line
            ):
                continue
            ctx_start = max(0, i - 11)            # 1-indexed → 0-indexed slice
            ctx_end   = min(len(lines), i + 10)
            out.append({
                "name":         rid,
                "rule":         rid,
                "severity":     severity,
                "filepath":     path,
                "file":         path,
                "line":         i,
                "snippet":      redact_secrets_in_text(line.strip()[:200]),
                "desc":         desc,
                "source":       "vanguard_deep",
                "context_lines": [redact_secrets_in_text(ln)
                                  for ln in lines[ctx_start:ctx_end]],
                "context_range": [ctx_start + 1, ctx_end],
            })
    return out


def _detect_chains(findings_by_file: dict[str, list[dict]]) -> list[dict]:
    """Build synthetic CRITICAL `chain` findings when a single file
    triggers ≥ `min_match` distinct contributing rules."""
    chain_findings: list[dict] = []
    for path, hits in findings_by_file.items():
        rule_ids = {f.get("name") or f.get("rule") or "" for f in hits}
        for chain in _CHAIN_DEFS:
            overlap = rule_ids & chain["requires"]
            if len(overlap) >= chain["min_match"]:
                first_line = min(
                    (f.get("line", 1) for f in hits
                     if (f.get("name") or f.get("rule")) in overlap),
                    default=1,
                )
                chain_findings.append({
                    "name":            chain["id"],
                    "rule":            chain["id"],
                    "severity":        chain["severity"],
                    "filepath":        path,
                    "file":            path,
                    "line":            first_line,
                    "snippet":         f"compound: {sorted(overlap)}",
                    "desc":            chain["desc"],
                    "source":          "vanguard_chain",
                    "contributing":    sorted(overlap),
                    "escalated":       True,
                })
    return chain_findings


def _dedup_findings(findings: list[dict]) -> list[dict]:
    """Deduplicate by `(file_path, line, pattern_name)` — preserves
    insertion order so Round 1 hits win the slot when equivalent."""
    seen: set[tuple[str, int, str]] = set()
    out: list[dict] = []
    for f in findings or []:
        key = (
            f.get("filepath") or f.get("file") or "",
            int(f.get("line") or 0),
            f.get("name") or f.get("rule") or "",
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def run_two_round_scan(
    file_blocks: dict[str, str],
    *,
    round1_budget: float = 15.0,
    round2_budget: float = 25.0,
    block_level: str = "HIGH",
) -> dict:
    """Run the two-round Vanguard pipeline over a dict of
    `{path: file_text}` blobs.

    2026-11-27 Vanguard 28 — `block_level` gates which passes run:
      • OFF / LOW → R1 only (LOW = vendor-shaped secrets, applied by
        the caller via the level filter in verify_patch; R2 and chains
        do not run at this level).
      • MEDIUM    → R1 + R2 over MEDIUM+ files, R2 findings kept only
        at CRITICAL/HIGH; no chains.
      • HIGH      → full R1 + R2 over MEDIUM+ files (all R2 severities)
        + chain detection. This is the default (previous behaviour,
        except R2 file selection widened CRITICAL/HIGH → MEDIUM+ and
        budgets raised 10/20 → 15/25).

    Returns a dict with:
      • round1_findings: list (every Round-1 hit, severity unchanged)
      • round2_findings: list (deep hits with context_lines attached)
      • chain_findings:  list (synthesised CRITICAL chain alerts)
      • combined:        list (R1 ∪ R2 ∪ chains, deduplicated and
                         severity-sorted)
      • round2_skipped:  True if Round 1 alone exceeded the combined
                         budget — caller should fall back to R1.
      • files_round1:    int   total files scanned in R1
      • files_round2:    int   subset reprocessed in R2
      • elapsed_seconds: float wall-clock duration
    """
    started = _time.monotonic()
    # Allow `0.0` (or negative) to fully disable a round — callers
    # use this to opt out of R2 entirely or to force the bail-out
    # path during regression testing.
    r1_deadline = started + max(0.0, float(round1_budget))
    combined_deadline = started + max(0.0, float(round1_budget) + float(round2_budget))

    r1_findings, file_index = _scan_round1(file_blocks, deadline=r1_deadline)

    # 2026-11-27 — OFF/LOW run R1 only: no deep pass, no chains.
    _level = (block_level or "HIGH").upper()
    if _level in ("OFF", "LOW"):
        elapsed = _time.monotonic() - started
        return {
            "round1_findings": r1_findings,
            "round2_findings": [],
            "chain_findings":  [],
            "combined":        _dedup_findings(r1_findings),
            "round2_skipped":  True,
            "files_round1":    len(file_index),
            "files_round2":    0,
            "elapsed_seconds": round(elapsed, 3),
        }

    # Bail-out: if Round 1 alone burned > combined budget, skip R2
    # entirely.  This guards against pathological repos.
    if _time.monotonic() >= combined_deadline:
        elapsed = _time.monotonic() - started
        return {
            "round1_findings": r1_findings,
            "round2_findings": [],
            "chain_findings":  [],
            "combined":        _dedup_findings(r1_findings),
            "round2_skipped":  True,
            "files_round1":    len(file_index),
            "files_round2":    0,
            "elapsed_seconds": round(elapsed, 3),
        }

    # Round 2 — 2026-11-27: every file with at least one MEDIUM+
    # finding (was CRITICAL/HIGH only — MEDIUM R2 hits like lpdos and
    # replay_jwt never got their deep pass on files whose R1 worst
    # finding was MEDIUM).
    flagged_paths: list[str] = sorted({
        f.get("filepath") or f.get("file") or ""
        for f in r1_findings
        if (f.get("severity") or "").upper() in ("CRITICAL", "HIGH", "MEDIUM")
    } - {""})

    r2_findings: list[dict] = []
    for path in flagged_paths:
        if _time.monotonic() >= combined_deadline:
            break
        text = file_index.get(path) or (file_blocks.get(path) or "")
        r2_findings.extend(_scan_round2_file(
            path, text, deadline=combined_deadline,
        ))

    # MEDIUM keeps R2 CRITICAL/HIGH only; HIGH keeps all R2 severities.
    if _level == "MEDIUM":
        r2_findings = [
            f for f in r2_findings
            if (f.get("severity") or "").upper() in ("CRITICAL", "HIGH")
        ]

    # Chain detection runs over R1+R2 hits, indexed by file.
    # MEDIUM does not run chains (HIGH-only per the level contract).
    findings_by_file: dict[str, list[dict]] = {}
    for f in (r1_findings + r2_findings):
        p = f.get("filepath") or f.get("file") or ""
        if not p:
            continue
        findings_by_file.setdefault(p, []).append(f)
    chain_findings = (
        _detect_chains(findings_by_file) if _level == "HIGH" else []
    )

    combined = _dedup_findings(r1_findings + r2_findings + chain_findings)
    # Severity sort — CRITICAL → HIGH → MEDIUM → LOW → INFO.
    _sev_rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3,
                 "INFO": 4, "WARNING": 2}
    combined.sort(key=lambda x: (
        _sev_rank.get((x.get("severity") or "").upper(), 9),
        x.get("filepath") or x.get("file") or "",
        int(x.get("line") or 0),
    ))

    elapsed = _time.monotonic() - started
    return {
        "round1_findings": r1_findings,
        "round2_findings": r2_findings,
        "chain_findings":  chain_findings,
        "combined":        combined,
        "round2_skipped":  False,
        "files_round1":    len(file_index),
        "files_round2":    len(flagged_paths),
        "elapsed_seconds": round(elapsed, 3),
    }

