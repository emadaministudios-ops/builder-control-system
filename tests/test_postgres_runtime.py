"""Runtime selection tests for the PostgreSQL adapter."""
from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest

from bcs.postgres_storage import PostgresOrchestrationStore
from bcs.runtime import create_runtime


def test_runtime_uses_postgres_when_database_url_is_configured(monkeypatch):
    url = os.environ.get("BCS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("BCS_TEST_POSTGRES_URL is not configured.")
    schema = "bcs_runtime_" + uuid4().hex[:12]
    monkeypatch.setenv("BCS_DATABASE_URL", url)
    monkeypatch.setenv("BCS_POSTGRES_SCHEMA", schema)
    runtime = create_runtime()
    try:
        assert isinstance(runtime.store, PostgresOrchestrationStore)
        assert runtime.providers.provider_ids() == ()
    finally:
        runtime.close()
        with psycopg.connect(
            url,
            autocommit=True,
            sslmode=os.environ.get("BCS_DATABASE_SSLMODE", "require"),
        ) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
