"""Structural guard for `docs/agents/architecture.md` → Hardware Control (#952).

Every write of a period's controls goes through one locked reconcile. A second
`apply_period` call site is how the old retry closure and inhibit job came to
replay stale commands and write concurrently, so this pins the count.
"""

import ast
from pathlib import Path

import core.bess.battery_system_manager as bsm_module


def _apply_period_call_sites() -> list[str]:
    """Names of the functions in battery_system_manager.py that call
    `.apply_period(` -- found by walking the AST, so comments and strings do
    not count."""
    tree = ast.parse(Path(bsm_module.__file__).read_text())
    sites: list[str] = []

    def visit(node: ast.AST, enclosing: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = enclosing
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = child.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "apply_period"
            ):
                sites.append(enclosing)
            visit(child, name)

    visit(tree, "<module>")
    return sites


def test_apply_period_has_one_call_site() -> None:
    assert _apply_period_call_sites() == ["_reconcile_locked"]
