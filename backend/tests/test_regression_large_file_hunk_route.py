"""2026-12-31 SPG live: api_service.dart (1191 lines, <96KB) was whole-file
rewritten (1798 lines changed) because hunk patching only ran above 96KB,
then the security scan blocked ship on the pre-existing storage key name
_keyRefreshToken = 'spg_refresh_token' as a hardcoded secret."""
import pathlib

from services import loop_hunks as h
from services.vanguard_scanner import scan_text

ENGINE = pathlib.Path(__file__).resolve().parents[1] / "services" / "loop_engine.py"


def test_large_existing_file_routes_to_hunk_not_rewrite():
    big = "class ApiService {\n" + "  // a line of dart code here\n" * 1191 + "}\n"
    assert len(big) > 16_000
    assert h.should_hunk_patch(big) is True
    assert h.should_hunk_patch("small = 1\n") is False
    assert h.should_hunk_patch("") is False


def test_engine_checks_hunk_route_before_rewrite():
    src = ENGINE.read_text()
    gate = src.index("should_hunk_patch")
    council = src.index("_gen_via_parliament", gate)
    assert gate < council
    # A failed hunk patch on a large file must not fall through to rewrite.
    assert "large_file_hunk_failed" in src


def test_storage_key_name_is_not_a_hardcoded_secret():
    dart = (
        "static const String _keyAccessToken = 'spg_access_token';\n"
        "static const String _keyRefreshToken = 'spg_refresh_token';\n"
        "static const String _keyUserId = 'spg_user_id';\n"
    )
    findings = scan_text(dart, "app/lib/services/api_service.dart")
    assert [f for f in findings if f["severity"] in ("CRITICAL", "HIGH")] == []


def test_real_token_value_still_blocks():
    dart = "const refreshToken = 'xK9mQ2vLp8Rz4Nw7Yb3Tc6Hd';\n"
    findings = scan_text(dart, "app/lib/services/api_service.dart")
    assert any(f["name"] == "token_assignment" and f["severity"] == "CRITICAL"
               for f in findings)
