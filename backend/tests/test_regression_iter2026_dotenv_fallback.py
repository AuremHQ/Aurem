"""Regression: tests that need MONGO_URL/DB_NAME must not require backend/.env.

CI has no backend/.env; the values come from the process environment. The
old tests did ``dotenv_values(".env")["MONGO_URL"]`` and died with KeyError.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import env_cfg  # noqa: E402


def test_falls_back_to_process_env_when_dotenv_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("MONGO_URL", "mongodb://env-host:27017")
    monkeypatch.setenv("DB_NAME", "from_env")
    cfg = env_cfg.load(tmp_path / "missing.env")
    assert cfg["MONGO_URL"] == "mongodb://env-host:27017"
    assert cfg["DB_NAME"] == "from_env"


def test_dotenv_file_wins_over_process_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MONGO_URL", "mongodb://env-host:27017")
    f = tmp_path / ".env"
    f.write_text("MONGO_URL=mongodb://file-host:27017\n")
    assert env_cfg.load(f)["MONGO_URL"] == "mongodb://file-host:27017"


def test_missing_everywhere_is_a_clear_keyerror(tmp_path, monkeypatch):
    monkeypatch.delenv("MONGO_URL", raising=False)
    cfg = env_cfg.load(tmp_path / "missing.env")
    assert "MONGO_URL" not in cfg


def test_empty_dotenv_value_does_not_mask_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_NAME", "from_env")
    f = tmp_path / ".env"
    f.write_text("DB_NAME=\n")
    assert env_cfg.load(f)["DB_NAME"] == "from_env"
