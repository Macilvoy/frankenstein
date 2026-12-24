from __future__ import annotations

import ast
from pathlib import Path


def test_live_postgres_worker_integration_has_unique_top_level_definitions():
    path = Path(__file__).with_name("test_live_postgres_worker_integration.py")
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    declarations = [
        node
        for node in module.body
        if isinstance(
            node,
            (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        )
    ]
    by_name = {}
    for node in declarations:
        by_name.setdefault(node.name, []).append(node.lineno)
    duplicates = {
        name: lines
        for name, lines in by_name.items()
        if len(lines) > 1
    }
    assert not duplicates, f"Duplicate module-level definitions: {duplicates}"
