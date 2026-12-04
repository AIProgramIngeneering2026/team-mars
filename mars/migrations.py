"""SQLite migration system for the team-mars project.

This module provides a lightweight migration system that:
- Scans for .sql migration files in the migrations/ directory
- Tracks applied migrations in a schema_migrations table
- Executes migrations within transactions (BEGIN IMMEDIATE)
- Works for both fresh and existing databases
"""

import os
import re
import sqlite3
import time
from pathlib import Path
from typing import List, Tuple


MIGRATIONS_DIR = Path(__file__).parent / "migrations"
MIGRATION_PATTERN = re.compile(r"^(\d{4})_(.+)\.sql$")


class MigrationError(Exception):
    """Raised when a migration fails."""
    pass


def discover_migrations() -> List[Tuple[int, Path]]:
    """Discover all migration files in the migrations directory.
    
    Returns:
        List of (version, path) tuples sorted by version.
    """
    if not MIGRATIONS_DIR.exists():
        return []
    
    migrations = []
    for path in MIGRATIONS_DIR.glob("*.sql"):
        match = MIGRATION_PATTERN.match(path.name)
        if match:
            version = int(match.group(1))
            migrations.append((version, path))
    
    migrations.sort(key=lambda x: x[0])
    return migrations


def get_applied_versions(connection: sqlite3.Connection) -> set[int]:
    """Get the set of already applied migration versions.
    
    Args:
        connection: SQLite database connection.
        
    Returns:
        Set of applied migration versions.
    """
    try:
        cursor = connection.execute("SELECT version FROM schema_migrations")
        return {row[0] for row in cursor.fetchall()}
    except sqlite3.OperationalError:
        # Table doesn't exist yet
        return set()


def ensure_migrations_table(connection: sqlite3.Connection) -> None:
    """Ensure the schema_migrations table exists.
    
    Args:
        connection: SQLite database connection.
    """
    connection.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at REAL NOT NULL
        )
    """)


def run_migrations(db_path: str) -> None:
    """Run all pending migrations for the given database.
    
    This function:
    1. Discovers all migration files
    2. Checks which ones have already been applied
    3. Executes pending migrations in order within transactions
    4. Records each successful migration in schema_migrations
    
    Args:
        db_path: Path to the SQLite database file.
        
    Raises:
        MigrationError: If a migration fails to apply.
    """
    migrations = discover_migrations()
    if not migrations:
        return
    
    # Ensure parent directory exists
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    
    connection = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    connection.row_factory = sqlite3.Row
    
    try:
        # Ensure migrations table exists
        ensure_migrations_table(connection)
        
        applied = get_applied_versions(connection)
        
        for version, path in migrations:
            if version in applied:
                continue
            
            # Read migration SQL
            sql = path.read_text(encoding="utf-8")
            
            # Execute migration in a transaction
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.executescript(sql)
                connection.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, time.time())
                )
                connection.commit()
            except Exception as e:
                connection.rollback()
                raise MigrationError(f"Migration {version} ({path.name}) failed: {e}") from e
    finally:
        connection.close()


def get_current_version(db_path: str) -> int:
    """Get the current migration version of the database.
    
    Args:
        db_path: Path to the SQLite database file.
        
    Returns:
        The highest applied migration version, or 0 if none.
    """
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    
    connection = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    try:
        ensure_migrations_table(connection)
        try:
            cursor = connection.execute("SELECT MAX(version) FROM schema_migrations")
            result = cursor.fetchone()
            return result[0] if result and result[0] is not None else 0
        except sqlite3.OperationalError:
            return 0
    finally:
        connection.close()