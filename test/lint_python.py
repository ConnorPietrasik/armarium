"""A second, dependency-light lint over the whole tree."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIRS = ("app", "adapters", "test", "deploy")
NO_PRINT_IN = ("app/api", "app/pipeline", "app/text")
SELF = "test/lint_python.py"  # this file spells out the markers it looks for


def python_files() -> list[Path]:
    return sorted(p for d in DIRS for p in (ROOT / d).rglob("*.py") if "__pycache__" not in str(p))


def pyflakes_problems(files: list[Path]) -> list[str]:
    try:
        from pyflakes.api import check
        from pyflakes.reporter import Reporter
    except ImportError:
        return ["pyflakes not installed (pip install -e '.[dev]')"]

    import io

    out, err = io.StringIO(), io.StringIO()
    reporter = Reporter(out, err)
    for path in files:
        src = path.read_text(encoding="utf-8")
        rel = str(path.relative_to(ROOT))
        check(compile(src, str(path), "exec", ast.PyCF_ONLY_AST), rel, reporter)  # type: ignore[arg-type]
    return [f"{line}" for line in (out.getvalue() + err.getvalue()).splitlines() if line.strip()]


def project_rules(files: list[Path]) -> list[str]:
    problems: list[str] = []
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is not None:
                body_is_pass = all(isinstance(s, ast.Pass) for s in node.body)
                names = getattr(node.type, "id", None) or getattr(node.type, "attr", "") or ""
                if body_is_pass and names in ("Exception", "BaseException", "OSError"):
                    problems.append(f"{rel}:{node.lineno} swallows {names or 'any'} error")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
                and any(rel.startswith(p) for p in NO_PRINT_IN)
            ):
                problems.append(f"{rel}:{node.lineno} print() in request-path code (use db.event)")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and rel != SELF:
                text = node.value
                markers = ("TODO", "FIXME", "NotImplemented")
                if text.startswith(markers[0]) or markers[1] in text or text == markers[2]:
                    problems.append(f"{rel}:{node.lineno} unresolved marker: {text[:60]!r}")
    return problems


def main() -> int:
    files = python_files()
    problems = pyflakes_problems(files) + project_rules(files)
    for p in problems:
        print(p)
    if problems:
        print(f"\n{len(problems)} problem(s) in {len(files)} files")
        return 1
    print(f"clean: {len(files)} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
