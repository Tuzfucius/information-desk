from __future__ import annotations

import json
import sqlite3
from importlib.resources import files

SCHEMA_VERSION = 4


class SchemaMismatchError(RuntimeError):
    pass


def migrate(connection: sqlite3.Connection) -> None:
    """Apply the schema while holding SQLite's write lock."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute("PRAGMA defer_foreign_keys = ON")
        current = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if current > SCHEMA_VERSION:
            raise SchemaMismatchError(
                f"Database schema {current} is newer than supported schema {SCHEMA_VERSION}"
            )
        if current == 0:
            sql = files("info_desk.storage").joinpath("sql/001_initial.sql").read_text(
                encoding="utf-8"
            )
            _execute_script(connection, sql)
            current = 1
        if current == 1:
            sql = files("info_desk.storage").joinpath("sql/002_reliability.sql").read_text(
                encoding="utf-8"
            )
            _execute_script(connection, sql)
            _snapshot_existing_events(connection)
            current = 2
        if current == 2:
            sql = files("info_desk.storage").joinpath("sql/003_m5_runtime.sql").read_text(
                encoding="utf-8"
            )
            _execute_script(connection, sql)
            current = 3
        if current == 3:
            sql = files("info_desk.storage").joinpath("sql/004_workbench.sql").read_text(
                encoding="utf-8"
            )
            _execute_script(connection, sql)
            current = 4
        if current != SCHEMA_VERSION:
            raise SchemaMismatchError(f"No migration path from schema {current}")
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        _ensure_fts(connection)
        _ensure_workbench_fts(connection)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _execute_script(connection: sqlite3.Connection, sql: str) -> None:
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            if statement.strip():
                connection.execute(statement)
            statement = ""
    if statement.strip():
        raise sqlite3.OperationalError("Incomplete SQL migration statement")


def _ensure_fts(connection: sqlite3.Connection) -> None:
    _ensure_fts_table(
        connection,
        table_name="items_fts",
        savepoint_name="fts_setup",
        create_sql=(
            "CREATE VIRTUAL TABLE items_fts USING fts5(title, summary, notes, "
            "content='items', content_rowid='id')"
        ),
        error_tokens=("fts5", "no such module"),
    )
    _ensure_fts_table(
        connection,
        table_name="items_fts_trigram",
        savepoint_name="fts_trigram_setup",
        create_sql=(
            "CREATE VIRTUAL TABLE items_fts_trigram USING fts5(title, summary, notes, "
            "content='items', content_rowid='id', tokenize='trigram')"
        ),
        error_tokens=("fts5", "no such module", "trigram", "no such tokenizer"),
    )


def _ensure_fts_table(
    connection: sqlite3.Connection,
    *,
    table_name: str,
    savepoint_name: str,
    create_sql: str,
    error_tokens: tuple[str, ...],
) -> None:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    if exists:
        return
    connection.execute(f"SAVEPOINT {savepoint_name}")
    try:
        statements = (
            create_sql,
            f"""
            CREATE TRIGGER {table_name}_insert AFTER INSERT ON items BEGIN
                INSERT INTO {table_name}(rowid, title, summary, notes)
                VALUES (new.id, new.title, new.summary, new.notes);
            END
            """,
            f"""
            CREATE TRIGGER {table_name}_delete AFTER DELETE ON items BEGIN
                INSERT INTO {table_name}({table_name}, rowid, title, summary, notes)
                VALUES ('delete', old.id, old.title, old.summary, old.notes);
            END
            """,
            f"""
            CREATE TRIGGER {table_name}_update AFTER UPDATE OF title, summary, notes ON items BEGIN
                INSERT INTO {table_name}({table_name}, rowid, title, summary, notes)
                VALUES ('delete', old.id, old.title, old.summary, old.notes);
                INSERT INTO {table_name}(rowid, title, summary, notes)
                VALUES (new.id, new.title, new.summary, new.notes);
            END
            """,
            f"INSERT INTO {table_name}({table_name}) VALUES ('rebuild')",
        )
        for statement in statements:
            connection.execute(statement)
        connection.execute(f"RELEASE SAVEPOINT {savepoint_name}")
    except sqlite3.OperationalError as error:
        connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
        connection.execute(f"RELEASE SAVEPOINT {savepoint_name}")
        message = str(error).lower()
        if not any(token in message for token in error_tokens):
            raise


def _ensure_workbench_fts(connection: sqlite3.Connection) -> None:
    from info_desk.workbench.schema import (
        _ensure_artifacts_fts,
        _ensure_artifacts_fts_trigram,
    )

    if _ensure_artifacts_fts(connection):
        _ensure_artifacts_fts_trigram(connection)


def _snapshot_existing_events(connection: sqlite3.Connection) -> None:
    rows = connection.execute(
        """
        SELECT e.id, s.source_type, s.source_uid, s.external_id, s.url,
               s.published_at, s.source_updated_at
        FROM change_events e JOIN sources s ON s.id = e.source_id
        WHERE e.source_snapshot_json IS NULL
        """
    ).fetchall()
    for row in rows:
        snapshot = {
            key: row[key]
            for key in (
                "source_type", "source_uid", "external_id", "url",
                "published_at", "source_updated_at",
            )
        }
        connection.execute(
            "UPDATE change_events SET source_snapshot_json = ? WHERE id = ?",
            (json.dumps(snapshot, ensure_ascii=False, sort_keys=True), row["id"]),
        )


def schema_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])
