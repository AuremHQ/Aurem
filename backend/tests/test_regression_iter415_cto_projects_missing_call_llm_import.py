"""Regression test for iter 415: ``routers.cto_projects`` missing ``call_llm``.

``backend/routers/cto_projects/worker_api.py`` calls ``_pkg.call_llm(...)``
in four places (lines 435, 724, 869 and 1028), where ``_pkg`` is
``import routers.cto_projects as _pkg``. The package's ``__init__.py``
never re-exported ``call_llm``, even though
``backend/services/llm/__init__.py`` defines ``async def call_llm(...)``
(line 288), so every AI code-generation attempt raised
``AttributeError``. The fix is a single re-export in
``backend/routers/cto_projects/__init__.py``::

    from services.llm import call_llm

The first test pins that re-export down. The second test is a
completeness audit: it imports every submodule of ``routers.cto_projects``
and asserts that every ``_pkg.<name>`` reference used in those files
resolves on the package (an AST audit of the package at the time of the
fix found 21 unique references, of which ``call_llm`` was the only one
missing).
"""

import ast
import importlib
import inspect
import pathlib

from routers import cto_projects


def test_call_llm_is_reexported_by_cto_projects_package():
    """``routers.cto_projects.call_llm`` must exist and be callable."""
    assert hasattr(cto_projects, "call_llm"), (
        "routers.cto_projects must re-export call_llm "
        "(from services.llm import call_llm); "
        "worker_api.py calls _pkg.call_llm(...) and raises "
        "AttributeError without it"
    )
    assert callable(cto_projects.call_llm)
    assert inspect.iscoroutinefunction(cto_projects.call_llm)

    from services import llm

    assert cto_projects.call_llm is llm.call_llm


def _pkg_references():
    """Return {module_name: set of ``_pkg.<name>`` attributes used}."""
    package_dir = pathlib.Path(cto_projects.__file__).resolve().parent
    references = {}
    for path in sorted(package_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_pkg"
        }
        references[path.stem] = names
    return references


def test_every_pkg_reference_used_by_submodules_resolves():
    """Every ``_pkg.<name>`` used by a submodule must exist on the package."""
    references = _pkg_references()
    assert references, "expected at least one cto_projects submodule"
    assert "call_llm" in references.get("worker_api", set())

    # Import every submodule, so a missing re-export (or a broken
    # submodule import) is caught here, not only in production.
    for module_name in sorted(references):
        importlib.import_module(f"routers.cto_projects.{module_name}")

    missing = sorted(
        (module_name, name)
        for module_name, names in references.items()
        for name in sorted(names)
        if not hasattr(cto_projects, name)
    )
    assert not missing, (
        "these _pkg.<name> references used by cto_projects submodules "
        f"do not resolve on routers.cto_projects: {missing}"
    )
