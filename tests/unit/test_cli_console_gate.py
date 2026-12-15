"""Every console in the package comes from ``cli._helpers.cli_console``.

A ``Console`` built elsewhere wraps its lines at 80 columns when output is
not a terminal, splitting a path or task id over two lines (see
:func:`claude_task_runner.cli._helpers.cli_console`). This gate reads the
source for a call of ``rich.console.Console`` under any imported name,
or through the module (``rich.console.Console(...)``,
``console_module.Console(...)``), and allows it only inside
``cli_console``. The tests at the bottom show it fails on each way a site
can be reintroduced.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "claude_task_runner"
HELPERS = PACKAGE / "cli" / "_helpers.py"
FACTORY = "cli_console"


def _console_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Names bound to ``Console`` itself, and names bound to ``rich.console``."""
    classes: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "rich.console":
            classes |= {a.asname or a.name for a in node.names if a.name == "Console"}
        elif isinstance(node, ast.ImportFrom) and node.module == "rich":
            modules |= {a.asname or a.name for a in node.names if a.name == "console"}
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "rich.console" and a.asname:
                    modules.add(a.asname)
                elif a.name in {"rich", "rich.console"}:
                    modules.add("rich.console")
    return classes, modules


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


def console_calls(source: str, *, allow_factory: bool) -> list[int]:
    """Line numbers of ``Console(...)`` calls in ``source``, outside ``cli_console``."""
    tree = ast.parse(source)
    classes, modules = _console_names(tree)
    allowed: set[int] = set()
    if allow_factory:
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == FACTORY:
                allowed |= {id(n) for n in ast.walk(node)}
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in allowed:
            continue
        name = _dotted(node.func)
        if name is None:
            continue
        head, _, last = name.rpartition(".")
        if (not head and name in classes) or (last == "Console" and head in modules):
            found.append(node.lineno)
    return sorted(found)


def test_no_console_is_built_outside_cli_console() -> None:
    offenders = [
        f"{path.relative_to(PACKAGE)}:{line}"
        for path in sorted(PACKAGE.rglob("*.py"))
        for line in console_calls(path.read_text(encoding="utf-8"), allow_factory=path == HELPERS)
    ]
    assert offenders == [], (
        "Console(...) built outside cli._helpers.cli_console; use cli_console() so "
        "lines are not wrapped at 80 columns:\n" + "\n".join(offenders)
    )


def test_cli_console_itself_builds_one() -> None:
    source = HELPERS.read_text(encoding="utf-8")
    assert console_calls(source, allow_factory=False) != []
    assert console_calls(source, allow_factory=True) == []


@pytest.mark.parametrize(
    "source",
    [
        "from rich.console import Console\nc = Console()\n",
        "from rich.console import Console as C\nc = C(stderr=True)\n",
        "import rich.console\nc = rich.console.Console()\n",
        "import rich.console as rc\nc = rc.Console()\n",
        "from rich import console\nc = console.Console()\n",
        "from rich import console as m\nc = m.Console()\n",
        "from rich.console import Console\ndef cli_console():\n    pass\nc = Console()\n",
    ],
)
def test_the_gate_finds_each_way_of_building_a_console(source: str) -> None:
    assert console_calls(source, allow_factory=True) != []


def test_the_gate_ignores_a_console_used_only_as_a_type() -> None:
    source = "from rich.console import Console\ndef f(c: Console) -> Console:\n    return c\n"
    assert console_calls(source, allow_factory=False) == []
