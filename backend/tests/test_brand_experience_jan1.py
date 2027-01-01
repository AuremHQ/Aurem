"""Brand experience truth guard (2027-01-01).

Static brand files must stay truthful: real pricing only, no invented
CRM/addon-store claims. Reads repo files only; no network, no DB.
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BRAND_MD = ROOT / "frontend" / "public" / "brand.md"
BRAND_JSON = ROOT / "frontend" / "public" / "brand.json"


def test_brand_files_exist():
    assert BRAND_MD.is_file(), "frontend/public/brand.md missing"
    assert BRAND_JSON.is_file(), "frontend/public/brand.json missing"


def test_brand_json_valid_and_truthful():
    data = json.loads(BRAND_JSON.read_text(encoding="utf-8"))
    assert data["name"] == "Ora by Aurem"
    assert data["url"] == "https://auremcto.com/"
    prices = [o["price_usd_month"] for o in data["pricing"]]
    assert prices == [9, 19, 49]
    # Honest status: no full CRM, no addon store yet.
    assert data["crm"]["status"] == "interest_capture_only"
    assert data["addon_store"]["status"] == "not_launched_interest_only"


def test_brand_md_no_false_claims():
    text = BRAND_MD.read_text(encoding="utf-8")
    for bad in ("$199", "$299", "$499", "thousands of paying",
                "trusted by thousands"):
        assert bad not in text, f"false claim in brand.md: {bad}"
    for need in ("$9", "$19", "$49", "https://auremcto.com/pricing",
                 "https://auremcto.com/contact"):
        assert need in text, f"brand.md missing {need}"
