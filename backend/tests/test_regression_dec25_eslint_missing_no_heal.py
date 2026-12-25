"""Dec 24 prod: eslint missing (no npm) killed 3 Loops at verify —
self-heal rewrote code for an infra gap. Missing linter must warn,
never fail, and never enter the heal set (failing = not ok)."""
import asyncio, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import p1e_stubs; p1e_stubs.install_p1e_stubs()
from services import loop_verify as lv

def test_regression_dec25_missing_eslint_no_heal(monkeypatch):
    async def fake(cmd, cwd, timeout=8):
        return 127, b"", b"linter binary 'eslint' not installed"
    monkeypatch.setattr(lv, "_run", fake)
    r = asyncio.run(lv.verify_files(
        [{"path": "offers.service.ts", "content": "export const x=1;\n"}]))
    assert r["ok"] is True and r["verified"] is False
    assert r["errors"] == [] and len(r["warnings"]) == 1
    assert [i for i, row in enumerate(r["results"]) if not row["ok"]] == []
