"""Config loader for tests: backend/.env when present, else process env."""
import os
from pathlib import Path

from dotenv import dotenv_values

DEFAULT_ENV_FILE = Path(__file__).parents[1] / ".env"


def load(path=DEFAULT_ENV_FILE) -> dict:
    cfg = dict(os.environ)
    for key, value in dotenv_values(path).items():
        if value not in (None, ""):
            cfg[key] = value
    return cfg
