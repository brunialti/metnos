"""Shared bootstrap and non-empty-suite gate for public portable tests."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import pytest
from _pytest.pathlib import LOCK_TIMEOUT, cleanup_numbered_dir, rm_rf


PORTABLE_ROOT = Path(__file__).resolve().parent
RUNTIME_ROOT = PORTABLE_ROOT.parents[1] / "runtime"
# Shared portable fixtures must also resolve under pytest's importlib mode.
sys.path.insert(0, str(PORTABLE_ROOT))
sys.path.insert(0, str(RUNTIME_ROOT))


@pytest.hookimpl(trylast=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Isolate runtime imports even when the private bootstrap is absent."""
    if getattr(session, "_metnos_test_session_started", False):
        return
    factory = session.config._tmp_path_factory
    base = factory.getbasetemp()
    if factory._given_basetemp is None:
        cutoff = base.stat().st_mtime - LOCK_TIMEOUT
        session.config.add_cleanup(lambda: cleanup_numbered_dir(
            base.parent, "pytest-", 0, cutoff))

    def remove_work():
        # Windows cannot unlink a log still held by the session's runtime logger.
        logger = logging.getLogger("metnos")
        for handler in tuple(logger.handlers):
            if (isinstance(handler, logging.FileHandler)
                    and Path(handler.baseFilename).is_relative_to(base)):
                logger.removeHandler(handler)
                handler.close()
        rm_rf(base)
        if base.exists():
            raise OSError(f"Portable test work was not removed: {base}")

    session.config.add_cleanup(remove_work)
    root = base / "metnos-state"
    paths = {
        "METNOS_USER_DATA": root / "data",
        "METNOS_USER_STATE": root / "state",
        "METNOS_USER_CONFIG": root / "config",
        "METNOS_USER_CACHE": root / "cache",
        "METNOS_WORKSPACE": root / "workspace",
        "METNOS_INDEX_ROOT": root / "data" / "index",
        "METNOS_LOG_FILE": root / "state" / "metnos.log",
        "METNOS_SCHEDULER_V2_DB": root / "state" / "scheduler_v2.sqlite",
        "METNOS_HTTP_LOCKFILE": root / "state" / "http_server.lock",
    }
    isolation = pytest.MonkeyPatch()
    session.config.add_cleanup(isolation.undo)
    for name, path in paths.items():
        (path.parent if path.suffix else path).mkdir(parents=True, exist_ok=True)
        isolation.setenv(name, os.fspath(path))
    isolation.setenv("METNOS_OWNER_USER_ID", "pytest-portable-owner")
    isolation.setenv("METNOS_SITES_FRONTIER_ROUTES", "0")


def pytest_collection_finish(session: pytest.Session) -> None:
    """Do not let an empty public certification suite appear successful."""
    portable_items = (
        item
        for item in session.items
        if Path(str(item.path)).resolve().is_relative_to(PORTABLE_ROOT)
    )
    if next(portable_items, None) is None:
        raise pytest.UsageError(
            "tests/portable contains no real tests; M4 certification cannot run"
        )
