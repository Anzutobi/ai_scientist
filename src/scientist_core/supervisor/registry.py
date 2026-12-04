"""Resolve the bundled evaluator registry or an operator-configured registry."""
from pathlib import Path

BUNDLED_SUPERVISOR = Path(__file__).resolve().parent


def registry_paths(root: Path) -> tuple[Path, Path]:
    if root.resolve() == BUNDLED_SUPERVISOR:
        return root / 'evaluators.yaml', root / 'evaluators'
    return root / 'registry/evaluators.yaml', root / 'src/evaluators'
