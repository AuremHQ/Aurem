"""Regression: importing test_ora_chat_env_key_dec30 must not replace the real `services` package.

Root cause of main going red after #471 (baseline lock FAIL, 1875 failed/282 errors):
that test file did `sys.modules["services"] = <stub>` at IMPORT (collection) time and never
restored it, so every test module collected after it (test_overnight..., ~630 tests) failed
with `No module named 'services.<x>'`.
"""
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
TARGET = BACKEND / "tests" / "test_ora_chat_env_key_dec30.py"


def test_importing_the_env_key_test_leaves_real_services_package_intact():
    code = (
        "import sys, importlib.util\n"
        f"sys.path.insert(0, {str(BACKEND)!r})\n"
        "import services as real\n"
        "spec = importlib.util.spec_from_file_location('probe_env_key', "
        f"{str(TARGET)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "import services\n"
        "assert services is real, 'services package was replaced at import time'\n"
        "assert getattr(services, '__file__', None), 'services lost its location'\n"
        "importlib.import_module('services.ship_meter')\n"
        "print('OK')\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True,
                         text=True, timeout=120, check=False, cwd=BACKEND)
    assert out.returncode == 0 and "OK" in out.stdout, out.stdout[-300:] + out.stderr[-600:]


def test_env_key_test_leaves_environment_and_modules_as_it_found_them():
    code = (
        "import sys, os, importlib.util\n"
        f"sys.path.insert(0, {str(BACKEND)!r})\n"
        "before = os.environ.get('OPENROUTER_API_KEY')\n"
        "spec = importlib.util.spec_from_file_location('probe_env_key2', "
        f"{str(TARGET)!r})\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "assert os.environ.get('OPENROUTER_API_KEY') == before, 'env leaked at import'\n"
        "assert 'services.llm_config' not in sys.modules or "
        "hasattr(sys.modules['services.llm_config'], '__file__'), 'stub llm_config leaked'\n"
        "print('OK')\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True,
                         text=True, timeout=120, check=False, cwd=BACKEND)
    assert out.returncode == 0 and "OK" in out.stdout, out.stdout[-300:] + out.stderr[-600:]
