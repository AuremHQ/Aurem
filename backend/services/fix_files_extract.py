import re

_PATH_RE = re.compile(
    r'(?:^|[\s\'"`(\[{,;])(((?:[A-Za-z0-9._-]+/){1,6}[A-Za-z0-9._-]+\.(?:py|ts|dart|js|tsx|jsx|go|rs|java|rb|json|yaml|yml)))'
)

def extract_fix_files(*texts):
    text = "\n".join(str(t) for t in texts if t)
    seen = {}
    for m in _PATH_RE.finditer(text):
        p = m.group(1)
        if p not in seen:
            seen[p] = None
    return list(seen.keys())