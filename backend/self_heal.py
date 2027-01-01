import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def _ruff_fix(files: list[Path]) -> None:
    """Run ``ruff check --fix`` on the given Python files.

    Args:
        files: List of file paths to lint and auto‑fix.
    """
    if not files:
        logger.debug("No files provided for ruff auto‑fix.")
        return

    cmd = ["ruff", "check", "--fix"] + [str(f) for f in files]
    try:
        logger.debug("Running ruff auto‑fix: %s", " ".join(cmd))
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        logger.info("Ruff auto‑fix completed successfully.")
    except subprocess.CalledProcessError as exc:
        logger.error(
            "Ruff auto‑fix failed (exit %s): %s",
            exc.returncode,
            exc.stderr.strip(),
        )
        # Continue without raising; verification will proceed.


def _llm_self_heal(files: list[Path]) -> None:
    """Placeholder for the LLM self‑heal step.

    In a real implementation this would invoke the LLM to modify the files.
    """
    if not files:
        logger.debug("No files to self‑heal.")
        return

    logger.info("Invoking LLM self‑heal on %d file(s).", len(files))
    # TODO: integrate actual LLM self‑heal logic here.
    # For now we simply log the action.
    for file in files:
        logger.debug("Would self‑heal: %s", file)


def verify_and_heal(changed_files: list[Path]) -> None:
    """Verify changed Python files and apply auto‑fixes before LLM self‑heal.

    The function first runs ``ruff check --fix`` on the changed files to
    automatically resolve import‑related issues (e.g., F401, I001). After
    Ruff completes, it proceeds to the LLM self‑heal step.

    Args:
        changed_files: List of Python files detected as changed.
    """
    logger.debug("Starting verification for %d changed file(s).", len(changed_files))
    _ruff_fix(changed_files)
    _llm_self_heal(changed_files)


if __name__ == "__main__":
    # Simple demo: treat all .py files under the backend directory as changed.
    backend_dir = Path(__file__).resolve().parent
    py_files = list(backend_dir.rglob("*.py"))
    verify_and_heal(py_files)