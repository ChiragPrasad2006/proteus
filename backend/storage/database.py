"""SQLite transactions with deterministic handle release on Windows."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from typing import Iterator


@contextmanager
def transaction(path: Path, *, rows: bool = False) -> Iterator[sqlite3.Connection]:
    # Connection.__exit__ commits or rolls back, but leaves the database open.
    with closing(sqlite3.connect(path)) as connection, connection:
        if rows:
            connection.row_factory = sqlite3.Row
        yield connection
