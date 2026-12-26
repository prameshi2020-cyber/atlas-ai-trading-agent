from __future__ import annotations

import ast
from pathlib import Path


def test_knowledge_package_has_no_strategy_risk_or_execution_imports():
    root = Path(__file__).resolve().parents[1] / "app" / "knowledge"
    forbidden = (
        "app.trading",
        "app.risk",
        "app.strategy",
        "app.market.feed_service",
        "app.market.collector",
    )
    violations = []
    for path in sorted(root.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported = [node.module]
            else:
                continue
            for name in imported:
                if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden):
                    violations.append((path.name, name))
    assert violations == []
