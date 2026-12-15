"""Every console in the package comes from ``cli._helpers.cli_console``.

A ``Console`` built elsewhere wraps its lines at 80 columns when output is
not a terminal, splitting a path or task id over two lines (see
:func:`claude_task_runner.cli._helpers.cli_console`). This gate reads the
source for a call of ``rich.console.Console`` under any imported name,
or through the module (``rich.console.Console(...)``,
``console_module.Console(...)``), and allows it only inside
``cli_console``. It also fails on a subclass of ``Console``, a name
assigned ``Console``, ``from rich.console import *``, and a call of
Rich's ``get_console``, each of which builds or hands out a console that
wraps. The tests at the bottom show it fails on each way a site can be
reintroduced. It reads one module at a time and does not follow values
across modules or through containers.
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
                elif a.name == "rich" and a.asname:
                    modules.add(f"{a.asname}.console")
                elif a.name in {"rich", "rich.console"}:
                    modules.add("rich.console")
    return classes, modules


def _is_console_ref(node: ast.expr, classes: set[str], modules: set[str]) -> bool:
    name = _dotted(node)
    if name is None:
        return False
    head, _, last = name.rpartition(".")
    return (not head and name in classes) or (last == "Console" and head in modules)


def _is_get_console(node: ast.expr) -> bool:
    name = _dotted(node)
    return name is not None and name.rpartition(".")[2] == "get_console"


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


def console_calls(source: str, *, allow_factory: bool) -> list[int]:
    """Lines in ``source`` that build or hand out a ``Console``, outside ``cli_console``."""
    tree = ast.parse(source)
    classes, modules = _console_names(tree)
    allowed: set[int] = set()
    if allow_factory:
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == FACTORY:
                allowed |= {id(n) for n in ast.walk(node)}
    found = []
    for node in ast.walk(tree):
        if id(node) in allowed:
            continue
        if (
            (
                isinstance(node, ast.Call)
                and (_is_console_ref(node.func, classes, modules) or _is_get_console(node.func))
            )
            or (
                isinstance(node, ast.ClassDef)
                and any(_is_console_ref(b, classes, modules) for b in node.bases)
            )
            or (isinstance(node, ast.Assign) and _is_console_ref(node.value, classes, modules))
        ) or (
            isinstance(node, ast.ImportFrom)
            and node.module == "rich.console"
            and any(a.name == "*" for a in node.names)
        ):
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
        "import rich as r\nc = r.console.Console()\n",
        "from rich.console import Console\nclass Loud(Console):\n    pass\n",
        "from rich.console import Console\nC = Console\n",
        "from rich.console import *\n",
        "import rich\nc = rich.get_console()\n",
        "from rich import get_console\nc = get_console()\n",
    ],
)
def test_the_gate_finds_each_way_of_building_a_console(source: str) -> None:
    assert console_calls(source, allow_factory=True) != []


def test_the_gate_ignores_a_console_used_only_as_a_type() -> None:
    source = "from rich.console import Console\ndef f(c: Console) -> Console:\n    return c\n"
    assert console_calls(source, allow_factory=False) == []


def test_cli_console_prints_lines_whole_on_either_stream() -> None:
    from claude_task_runner.cli._helpers import cli_console

    out, err = cli_console(), cli_console(stderr=True)
    assert (out.soft_wrap, out.stderr) == (True, False)
    assert (err.soft_wrap, err.stderr) == (True, True)
