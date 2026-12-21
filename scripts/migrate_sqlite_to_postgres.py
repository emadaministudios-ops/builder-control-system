"""One-time, non-destructive migration of the BCS SQLite state to PostgreSQL.

The destination schema must be initialized by PostgresOrchestrationStore first.
The script refuses to run if any destination application table is non-empty.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

import psycopg
from psycopg.rows import dict_row


TABLES = (
    "orchestration_tasks",
    "qa_escalations",
    "approval_requests",
    "feedback_cycles",
    "specialist_consultations",
    "consultation_outcomes",
    "integration_runs",
    "integration_qa_assessments",
    "integration_promotion_requests",
    "execution_jobs",
    "qa_evidence_artifacts",
)


def migrate(source_path: Path, database_url: str, schema: str) -> dict:
    if not source_path.is_file():
        raise ValueError("SQLite source database does not exist.")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
        raise ValueError("Destination schema name is invalid.")

    source = sqlite3.connect(f"file:{source_path.resolve().as_posix()}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        version = source.execute("PRAGMA user_version").fetchone()[0]
        if version != 11:
            raise ValueError(f"Unsupported SQLite schema version: {version}. Expected 11.")
        source_counts = {}
        for table in TABLES:
            exists = source.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                raise ValueError(f"SQLite source is missing required table: {table}.")
            source_counts[table] = source.execute(
                f'SELECT COUNT(*) FROM "{table}"'
            ).fetchone()[0]

        connection = psycopg.connect(
            database_url,
            autocommit=True,
            row_factory=dict_row,
            connect_timeout=15,
            sslmode=os.environ.get("BCS_DATABASE_SSLMODE", "require"),
            prepare_threshold=None,
            application_name="bcs-sqlite-migration",
        )
        try:
            connection.execute(f'SET search_path TO "{schema}", public')
            target_counts = {
                table: connection.execute(
                    f'SELECT COUNT(*) AS count FROM "{schema}"."{table}"'
                ).fetchone()["count"]
                for table in TABLES
            }
            if any(target_counts.values()):
                raise RuntimeError(
                    "Migration stopped safely: destination BCS tables are not empty."
                )

            migrated = {}
            with connection.transaction():
                for table in TABLES:
                    columns = [
                        item["name"]
                        for item in source.execute(f'PRAGMA table_info("{table}")')
                    ]
                    if not columns:
                        raise RuntimeError(f"Could not inspect source table: {table}.")
                    rows = source.execute(f'SELECT * FROM "{table}"').fetchall()
                    if rows:
                        column_sql = ", ".join(f'"{name}"' for name in columns)
                        placeholders = ", ".join("%s" for _ in columns)
                        statement = (
                            f'INSERT INTO "{schema}"."{table}" ({column_sql}) '
                            f"VALUES ({placeholders})"
                        )
                        with connection.cursor() as cursor:
                            cursor.executemany(
                                statement,
                                [tuple(row[name] for name in columns) for row in rows],
                            )
                    migrated[table] = len(rows)

                verified = {
                    table: connection.execute(
                        f'SELECT COUNT(*) AS count FROM "{schema}"."{table}"'
                    ).fetchone()["count"]
                    for table in TABLES
                }
                if verified != source_counts:
                    raise RuntimeError(
                        "Post-migration row counts do not match the SQLite source."
                    )
            return {
                "source_schema_version": version,
                "migrated_rows": migrated,
                "total_rows": sum(migrated.values()),
                "verified": True,
            }
        finally:
            connection.close()
    finally:
        source.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--schema", default=os.environ.get("BCS_POSTGRES_SCHEMA", "bcs"))
    args = parser.parse_args()
    database_url = os.environ.get("BCS_DATABASE_URL", "").strip()
    if not database_url:
        parser.error("Set BCS_DATABASE_URL in the process environment; never pass it as an argument.")
    try:
        result = migrate(args.source, database_url, args.schema)
    except Exception as exc:
        print(f"Migration stopped: {type(exc).__name__}: {str(exc)[:500]}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
