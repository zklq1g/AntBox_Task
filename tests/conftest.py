"""Shared pytest fixtures for SwiftShip unit and integration tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.db import init_db
from src.generate_seed import write_seed_files


@pytest.fixture()
def temp_db(tmp_path: Path) -> Path:
    """Create a fresh isolated SQLite DB in a temporary directory."""
    db_file = tmp_path / "test_swiftship.db"
    init_db(db_file)
    return db_file


@pytest.fixture()
def temp_seed_dir(tmp_path: Path) -> Path:
    """Write deterministic messy seed files into an isolated temp directory."""
    seed_dir = tmp_path / "seed"
    write_seed_files(out_dir=seed_dir, seed=20261231)
    return seed_dir
