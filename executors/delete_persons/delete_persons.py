#!/usr/bin/env python3
"""Remove named records from the persons registry."""
import sys
from pathlib import Path

_RUNTIME = Path(__file__).resolve().parent.parent.parent / "runtime"
sys.path.insert(0, str(_RUNTIME))

from backends.person_deletion import invoke, reverse as restore_from_backup  # noqa: E402
from executor_helpers import run_stdio  # noqa: E402


def reverse(plan, results):
    return restore_from_backup(plan, results)


def main():
    run_stdio(invoke, default=str)


if __name__ == "__main__":
    main()
