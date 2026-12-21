"""PostgreSQL persistence adapter sharing the SQLite repository contract.

The BCS application schema is isolated from Supabase-managed and user schemas.
SQLite remains the default local adapter; PostgreSQL is selected explicitly
with BCS_DATABASE_URL.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
import re
import sqlite3
import threading

import psycopg
from psycopg.rows import dict_row

from .storage import SQLiteOrchestrationStore, StorageError, _SCHEMA_VERSION


class _Cursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


def _placeholders(sql: str) -> str:
    """Translate SQLite qmark parameters without touching quoted literals."""
    out = []
    quote = None
    i = 0
    while i < len(sql):
        char = sql[i]
        if quote:
            out.append(char)
            if char == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    out.append(sql[i + 1])
                    i += 1
                else:
                    quote = None
        elif char in ("'", '"'):
            quote = char
            out.append(char)
        elif char == "?":
            out.append("%s")
        else:
            out.append(char)
        i += 1
    return "".join(out)


class _PostgresConnection:
    """Small compatibility layer for the existing SQLite repository methods."""

    def __init__(self, raw, schema: str):
        self.raw = raw
        self.schema = schema

    def __enter__(self):
        self._transaction = self.raw.transaction()
        self._transaction.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        return self._transaction.__exit__(exc_type, exc, traceback)

    def execute(self, statement: str, parameters=()):
        sql = statement.strip()
        upper = sql.upper()
        if upper.startswith("PRAGMA FOREIGN_KEYS") or upper.startswith("PRAGMA BUSY_TIMEOUT") or upper.startswith("PRAGMA JOURNAL_MODE"):
            return _Cursor((1,))
        if upper == "PRAGMA USER_VERSION":
            row = self.raw.execute(
                f'SELECT value FROM "{self.schema}".schema_metadata WHERE key = \'user_version\''
            ).fetchone()
            return _Cursor((int(row["value"]) if row else 0,))
        if upper.startswith("PRAGMA USER_VERSION ="):
            version = int(sql.split("=", 1)[1].strip())
            self.raw.execute(
                f'INSERT INTO "{self.schema}".schema_metadata(key, value) VALUES (\'user_version\', %s) '
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (str(version),),
            )
            return _Cursor((version,))
        sql = sql.replace("BEGIN IMMEDIATE", "BEGIN")
        sql = re.sub(
            r"json_valid\(\s*payload\s*\)",
            "jsonb_typeof(payload::jsonb) = 'object'",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(
            r"json_extract\(\s*payload\s*,\s*'\$\.job_type'\s*\)",
            "(payload::jsonb ->> 'job_type')",
            sql,
            flags=re.IGNORECASE,
        )
        if (
            upper.startswith("SELECT PAYLOAD FROM EXECUTION_JOBS WHERE JOB_ID")
            and "STATE='RUNNING'" in upper
            and "LEASE_OWNER" in upper
            and "FOR UPDATE" not in upper
        ):
            sql += " FOR UPDATE"
        sql = _placeholders(sql)
        try:
            return self.raw.execute(sql, parameters)
        except psycopg.IntegrityError as exc:
            raise sqlite3.IntegrityError("PostgreSQL constraint violation.") from exc
        except psycopg.Error as exc:
            raise sqlite3.OperationalError("PostgreSQL storage operation failed.") from exc

    def executemany(self, statement: str, parameter_sets):
        """Execute a parameterized statement for each row using psycopg."""
        sql = _placeholders(statement.strip())
        try:
            with self.raw.cursor() as cursor:
                return cursor.executemany(sql, parameter_sets)
        except psycopg.IntegrityError as exc:
            raise sqlite3.IntegrityError("PostgreSQL constraint violation.") from exc
        except psycopg.Error as exc:
            raise sqlite3.OperationalError("PostgreSQL storage operation failed.") from exc
    def commit(self):
        try:
            self.raw.execute("COMMIT")
        except psycopg.Error:
            pass

    def rollback(self):
        try:
            self.raw.execute("ROLLBACK")
        except psycopg.Error:
            pass

    def close(self):
        self.raw.close()


class PostgresOrchestrationStore(SQLiteOrchestrationStore):
    """PostgreSQL implementation of the BCS orchestration repository contract."""

    backend_name = "postgres"

    def __init__(self, database_url: str, *, schema: str = "bcs") -> None:
        if not isinstance(database_url, str) or not database_url.startswith(("postgres://", "postgresql://")):
            raise ValueError("BCS_DATABASE_URL must be a PostgreSQL connection URL.")
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("BCS_POSTGRES_SCHEMA must be a simple PostgreSQL identifier.")
        self.database = "[configured PostgreSQL database]"
        self._lock = threading.RLock()
        raw = None
        try:
            raw = psycopg.connect(
                database_url,
                autocommit=True,
                row_factory=dict_row,
                connect_timeout=10,
                sslmode=os.environ.get("BCS_DATABASE_SSLMODE", "require"),
                prepare_threshold=None,
                application_name="bcs-api",
            )
            raw.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            raw.execute(f'REVOKE ALL ON SCHEMA "{schema}" FROM PUBLIC')
            raw.execute(f'SET search_path TO "{schema}", public')
            raw.execute(
                "CREATE TABLE IF NOT EXISTS schema_metadata "
                "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self._connection = _PostgresConnection(raw, schema)
            self._initialize()
        except Exception:
            if raw is not None:
                try:
                    raw.close()
                except Exception:
                    pass
            raise

    def claim_next_execution_job(
        self, *, worker_id: str, now: datetime, lease_seconds: int,
        job_type: str | None = None, exclude_job_types=(),
    ) -> dict | None:
        """Claim a job atomically across API and PC workers."""
        from datetime import timedelta

        if not isinstance(worker_id, str) or not worker_id or len(worker_id) > 256:
            raise StorageError("Execution worker identity is invalid.")
        if not isinstance(lease_seconds, int) or not 15 <= lease_seconds <= 86400:
            raise StorageError("Execution lease duration is invalid.")
        allowed = {"tasks", "integration_qa", "build_request"}
        excluded = tuple(exclude_job_types)
        if job_type is not None and job_type not in allowed:
            raise StorageError("Execution job type filter is invalid.")
        if len(set(excluded)) != len(excluded) or any(item not in allowed for item in excluded):
            raise StorageError("Excluded execution job types are invalid.")
        timestamp = self._timestamp(now)
        expires = self._timestamp(now + timedelta(seconds=lease_seconds))
        clauses = ["(state='queued' OR (state='running' AND lease_expires_at < %s))"]
        params = [timestamp]
        if job_type is not None:
            clauses.append("(payload::jsonb ->> 'job_type') = %s")
            params.append(job_type)
        if excluded:
            clauses.append("COALESCE(payload::jsonb ->> 'job_type', 'tasks') <> ALL(%s)")
            params.append(list(excluded))
        query = (
            "SELECT payload, attempt FROM execution_jobs WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at, job_id LIMIT 1 FOR UPDATE SKIP LOCKED"
        )
        with self._lock:
            try:
                self._connection.execute("BEGIN")
                row = self._connection.execute(query, tuple(params)).fetchone()
                if row is None:
                    self._connection.commit()
                    return None
                data = json.loads(row["payload"])
                attempt = int(row["attempt"]) + 1
                data.update({
                    "state": "running", "attempt": attempt,
                    "lease_owner": worker_id, "lease_expires_at": expires,
                    "updated_at": timestamp, "error": None,
                })
                encoded = self._json(data)
                self._connection.execute(
                    "UPDATE execution_jobs SET state='running', updated_at=?, "
                    "lease_owner=?, lease_expires_at=?, attempt=?, payload=? WHERE job_id=?",
                    (timestamp, worker_id, expires, attempt, encoded, data["job_id"]),
                )
                self._connection.commit()
                return self._decode_execution_job(encoded)
            except Exception as exc:
                self._connection.rollback()
                if isinstance(exc, StorageError):
                    raise
                raise StorageError("Could not claim execution job.") from exc


__all__ = ["PostgresOrchestrationStore"]
