"""Integration checks for the PostgreSQL repository adapter.

Set BCS_TEST_POSTGRES_URL to a disposable PostgreSQL database to run these.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import psycopg
import pytest

from bcs.postgres_storage import PostgresOrchestrationStore
from bcs.runtime import create_runtime


@pytest.fixture
def store():
    url = os.environ.get("BCS_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("BCS_TEST_POSTGRES_URL is not configured.")
    schema = "bcs_test_" + uuid4().hex[:12]
    repository = PostgresOrchestrationStore(url, schema=schema)
    try:
        yield repository
    finally:
        repository.close()
        with psycopg.connect(
            url,
            autocommit=True,
            sslmode=os.environ.get("BCS_DATABASE_SSLMODE", "require"),
        ) as connection:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_postgres_schema_initializes_and_persists_build_job(store):
    now = datetime.now(timezone.utc)
    queued = store.enqueue_execution_job(
        job_id="job_postgres_build",
        task_ids=(),
        requested_by="test-user",
        now=now,
        job_type="build_request",
        metadata={"objective": "Create a verified sample project"},
    )
    assert queued["state"] == "queued"

    claimed = store.claim_next_execution_job(
        worker_id="pc-worker",
        now=now + timedelta(seconds=1),
        lease_seconds=60,
        job_type="build_request",
    )
    assert claimed is not None
    assert claimed["attempt"] == 1
    assert claimed["lease_owner"] == "pc-worker"

    assert store.heartbeat_execution_job(
        job_id=claimed["job_id"],
        worker_id="pc-worker",
        attempt=claimed["attempt"],
        now=now + timedelta(seconds=10),
        lease_seconds=60,
    )

    assert store.complete_execution_job(
        job_id=claimed["job_id"],
        worker_id="pc-worker",
        attempt=claimed["attempt"],
        state="completed",
        outcomes=[{"task_id": "task-1", "state": "completed", "qa": {"status": "passed"}}],
        now=now + timedelta(seconds=20),
    )
    completed = store.get_execution_job("job_postgres_build")
    assert completed["state"] == "completed"
    assert completed["outcomes"][0]["qa"]["status"] == "passed"
    assert len(store.list_execution_jobs(requested_by="test-user")) == 1


def test_postgres_claim_filters_and_reclaims_expired_leases(store):
    now = datetime.now(timezone.utc)
    store.enqueue_execution_job(
        job_id="job_qa",
        task_ids=("task-qa",),
        requested_by="test-user",
        now=now,
        job_type="integration_qa",
        metadata={"integration_id": "integration-1"},
    )
    store.enqueue_execution_job(
        job_id="job_tasks",
        task_ids=("task-build",),
        requested_by="test-user",
        now=now + timedelta(seconds=1),
        job_type="tasks",
    )

    claimed = store.claim_next_execution_job(
        worker_id="cloud-worker",
        now=now + timedelta(seconds=2),
        lease_seconds=15,
        exclude_job_types=("integration_qa",),
    )
    assert claimed["job_id"] == "job_tasks"

    reclaimed = store.claim_next_execution_job(
        worker_id="pc-worker",
        now=now + timedelta(seconds=30),
        lease_seconds=30,
        job_type="tasks",
    )
    assert reclaimed["job_id"] == "job_tasks"
    assert reclaimed["attempt"] == 2
    assert reclaimed["lease_owner"] == "pc-worker"
