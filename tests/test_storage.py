import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bcs.orchestrator import (
    Orchestrator, TaskRecord, TaskState, WorkerResult, WorkerResultStatus, WorkerTask,
)
from bcs.qa_handoff import QAEscalation
from bcs.storage import SQLiteOrchestrationStore, StorageError
from bcs.consultation import ConsultationRecord
from bcs.consultation_feedback import ConsultationOutcome


class SQLiteOrchestrationStoreTests(unittest.TestCase):
    def record(self, state=TaskState.QUEUED):
        now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
        task = WorkerTask("task-1", "parent-1", "builder", "Build feature",
                          ("Tests pass",), ("evidence:1",), 1,
                          request_context="Original user request: Build feature.")
        result = None if state == TaskState.QUEUED else WorkerResult(
            WorkerResultStatus.COMPLETED, "Finished", ("src/app.py",),
            ("evidence:2",), (),
        )
        return TaskRecord(task, state, "worker-1" if result else None, result, now, now)

    def escalation(self):
        return QAEscalation("escalate:run:check", "parent-1", "run", "check",
                            "QA could not execute", ("evidence:3",))

    def test_task_survives_close_and_reopen(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bcs.sqlite3"
            store = SQLiteOrchestrationStore(path)
            expected = self.record(TaskState.COMPLETED)
            store.save_task(expected)
            store.close()
            reopened = SQLiteOrchestrationStore(path)
            self.assertEqual(reopened.get_task("task-1"), expected)
            reopened.close()

    def test_escalations_survive_close_and_reopen(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bcs.sqlite3"
            store = SQLiteOrchestrationStore(path)
            expected = self.escalation()
            store.save_escalation(expected)
            store.close()
            reopened = SQLiteOrchestrationStore(path)
            self.assertEqual(reopened.list_escalations(), (expected,))
            reopened.close()

    def test_upsert_is_idempotent_and_updates_state(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "bcs.sqlite3")
            queued = self.record()
            completed = self.record(TaskState.COMPLETED)
            store.save_task(queued)
            store.save_task(queued)
            store.save_task(completed)
            self.assertEqual(store.list_tasks(), (completed,))
            store.close()

    def test_save_state_rolls_back_all_rows_on_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "bcs.sqlite3")
            good = self.record()
            bad = QAEscalation("bad-id", None, "run", "check", "bad", ())
            with self.assertRaises(StorageError):
                store.save_state((good,), (bad,))
            self.assertEqual(store.list_tasks(), ())
            store.close()

    def test_invalid_non_json_record_is_rejected_before_write(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "bcs.sqlite3")
            bad = WorkerResult(WorkerResultStatus.COMPLETED, "bad", (object(),))
            record = self.record()
            record = TaskRecord(record.task, TaskState.COMPLETED, "worker", bad,
                                record.created_at, record.updated_at)
            with self.assertRaises(StorageError):
                store.save_task(record)
            self.assertEqual(store.list_tasks(), ())
            store.close()

    def test_uses_json_not_pickle(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bcs.sqlite3"
            store = SQLiteOrchestrationStore(path)
            store.save_task(self.record())
            raw_connection = sqlite3.connect(path)
            try:
                raw = raw_connection.execute(
                    "SELECT payload FROM orchestration_tasks"
                ).fetchone()[0]
            finally:
                raw_connection.close()
            parsed = json.loads(raw)
            self.assertEqual(parsed["version"], 1)
            self.assertIn("task", parsed)
            store.close()


    def test_qa_evidence_survives_close_and_reopen_with_digest(self):
        import hashlib
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "evidence.sqlite3"
            store = SQLiteOrchestrationStore(path)
            stdout, stderr = "all tests passed", "warning: none"
            raw = (stdout + "\n--- STDERR ---\n" + stderr).encode("utf-8")
            artifact = {
                "evidence_ref": "ev_persistent-test",
                "kind": "execution_output",
                "content_sha256": hashlib.sha256(raw).hexdigest(),
                "size_bytes": len(raw),
                "stdout": stdout,
                "stderr": stderr,
            }
            store.save_qa_evidence_artifact(artifact)
            store.close()
            reopened = SQLiteOrchestrationStore(path)
            self.assertEqual(reopened.get_qa_evidence_artifact("ev_persistent-test"), artifact)
            reopened.close()

    def test_qa_evidence_rejects_content_digest_mismatch(self):
        import hashlib
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "evidence.sqlite3")
            raw = b"actual output"
            artifact = {
                "evidence_ref": "ev_tampered",
                "kind": "execution_output",
                "content_sha256": hashlib.sha256(b"different output").hexdigest(),
                "size_bytes": len(raw),
                "stdout": "actual output",
                "stderr": "",
            }
            with self.assertRaises(StorageError):
                store.save_qa_evidence_artifact(artifact)
            self.assertIsNone(store.get_qa_evidence_artifact("ev_tampered"))
            store.close()

    def test_schema_version_is_checked(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bcs.sqlite3"
            connection = sqlite3.connect(path)
            connection.execute("PRAGMA user_version = 99")
            connection.close()
            with self.assertRaises(StorageError):
                SQLiteOrchestrationStore(path)

    def test_consultation_history_survives_close_and_reopen(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bcs.sqlite3"
            store = SQLiteOrchestrationStore(path)
            expected = ConsultationRecord(
                consultation_id="consult-1", task_id="task-1",
                requesting_role="frontend-developer", should_consult=True,
                specialist_role="architect", question="Where should this boundary live?",
                reason="A design dependency exists.", advice="Use an adapter boundary.",
                risks=("Extra abstraction",), next_steps=("Define the interface.",),
                confidence="high", created_at=datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc),
            )
            store.save_consultation(expected)
            store.close()
            reopened = SQLiteOrchestrationStore(path)
            self.assertEqual(reopened.list_consultations(), (expected,))
            self.assertEqual(reopened.list_consultations("task-1"), (expected,))
            self.assertEqual(reopened.list_consultations("missing"), ())
            reopened.close()

    def test_consultation_outcome_is_durable_and_requires_existing_consultation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bcs.sqlite3"
            store = SQLiteOrchestrationStore(path)
            consultation = ConsultationRecord(
                consultation_id="consult-feedback-1", task_id="task-feedback",
                requesting_role="backend-developer", should_consult=True,
                specialist_role="architect", question="Which boundary?",
                reason="A design risk exists.", advice="Use an adapter.",
                risks=(), next_steps=("Define interface.",), confidence="medium",
                created_at=datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc),
            )
            store.save_consultation(consultation)
            outcome = ConsultationOutcome(
                outcome_id="outcome-1", consultation_id=consultation.consultation_id,
                task_id=consultation.task_id, disposition="partially_followed",
                worker_reason="Used the adapter boundary but changed its shape.",
                qa_status="failed", qa_run_id="qa-run-1",
                evidence_refs=("evidence:failed-check",),
                created_at=datetime(2026, 11, 19, 11, 0, tzinfo=timezone.utc),
            )
            store.save_consultation_outcome(outcome)
            store.close()
            reopened = SQLiteOrchestrationStore(path)
            self.assertEqual(reopened.list_consultation_outcomes("task-feedback"), (outcome,))
            self.assertEqual(reopened.list_consultation_outcomes("other-task"), ())
            reopened.close()

    def test_consultation_outcome_cannot_claim_qa_without_evidence(self):
        with self.assertRaises(ValueError):
            ConsultationOutcome(
                outcome_id="outcome-invalid", consultation_id="consult-unknown",
                task_id="task-1", disposition="followed", worker_reason="Used it.",
                qa_status="passed", qa_run_id=None, evidence_refs=(),
                created_at=datetime(2026, 11, 19, 11, 0, tzinfo=timezone.utc),
            )

    def test_consultation_outcome_requires_consultation_foreign_key(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "bcs.sqlite3")
            outcome = ConsultationOutcome(
                outcome_id="outcome-orphan", consultation_id="missing",
                task_id="task-1", disposition="unknown", worker_reason="",
                qa_status="not_assessed", qa_run_id=None, evidence_refs=(),
                created_at=datetime(2026, 11, 19, 11, 0, tzinfo=timezone.utc),
            )
            with self.assertRaises(StorageError):
                store.save_consultation_outcome(outcome)
            store.close()

    def test_schema_v3_database_is_migrated_for_consultation_history(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "legacy.sqlite3"
            connection = sqlite3.connect(path)
            connection.execute("PRAGMA user_version = 3")
            connection.close()
            with SQLiteOrchestrationStore(path) as store:
                version = store._connection.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(version, 11)
                self.assertEqual(store.list_consultations(), ())

    def test_integration_qa_assessment_is_durable_and_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bcs.sqlite3"
            store = SQLiteOrchestrationStore(path)
            commit_sha = "a" * 40
            store.save_integration_run({
                "integration_id": "integration-qa", "branch": "bcs/integration/test",
                "path": str(Path(folder) / "worktree"), "status": "awaiting_qa",
                "included_groups": ("group-1",), "commits": ("b" * 40,),
                "conflicts": (), "reason": "Ready for QA.", "commit_sha": commit_sha,
            })
            assessment = {
                "integration_id": "integration-qa", "commit_sha": commit_sha,
                "qa_run_id": "qa-1", "task_id": "task-1", "status": "passed",
                "executed_check_count": 1, "evidence_refs": ("ev-1",),
                "checks": ({"check_id": "unit", "status": "passed", "executed": True},),
                "started_at": "2026-11-19T10:00:00+00:00",
                "finished_at": "2026-11-19T10:01:00+00:00",
            }
            store.save_integration_qa_assessment(assessment)
            store.save_integration_qa_assessment(assessment)
            self.assertEqual(1, len(store.list_integration_qa_assessments("integration-qa")))
            store.close()
            reopened = SQLiteOrchestrationStore(path)
            self.assertEqual(assessment["commit_sha"], reopened.list_integration_qa_assessments("integration-qa")[0]["commit_sha"])
            reopened.close()

    def test_integration_qa_rejects_unknown_integration_and_wrong_commit(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "bcs.sqlite3")
            record = {
                "integration_id": "missing", "commit_sha": "a" * 40,
                "qa_run_id": "qa-orphan", "task_id": "task-1", "status": "passed",
                "executed_check_count": 1, "evidence_refs": ("ev-1",),
                "checks": (), "started_at": "2026-11-19T10:00:00+00:00",
                "finished_at": "2026-11-19T10:01:00+00:00",
            }
            with self.assertRaises(StorageError):
                store.save_integration_qa_assessment(record)
            store.save_integration_run({
                "integration_id": "known", "branch": "bcs/integration/known",
                "path": str(Path(folder) / "worktree"), "status": "awaiting_qa",
                "included_groups": ("group-1",), "commits": ("b" * 40,),
                "conflicts": (), "reason": "Ready.", "commit_sha": "c" * 40,
            })
            record["integration_id"] = "known"
            with self.assertRaises(StorageError):
                store.save_integration_qa_assessment(record)
            store.close()

    def test_integration_qa_pass_requires_executed_check(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "bcs.sqlite3")
            store.save_integration_run({
                "integration_id": "no-execution", "branch": "bcs/integration/no-execution",
                "path": str(Path(folder) / "worktree"), "status": "awaiting_qa",
                "included_groups": ("group-1",), "commits": ("b" * 40,),
                "conflicts": (), "reason": "Ready.", "commit_sha": "d" * 40,
            })
            record = {
                "integration_id": "no-execution", "commit_sha": "d" * 40,
                "qa_run_id": "qa-no-exec", "task_id": "task-1", "status": "passed",
                "executed_check_count": 0, "evidence_refs": (), "checks": (),
                "started_at": "2026-11-19T10:00:00+00:00",
                "finished_at": "2026-11-19T10:01:00+00:00",
            }
            with self.assertRaises(StorageError):
                store.save_integration_qa_assessment(record)
            store.close()

    def test_execution_job_survives_restart_and_is_scoped_to_requester(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "jobs.sqlite3"
            now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
            store = SQLiteOrchestrationStore(path)
            job = store.enqueue_execution_job(
                job_id="job-restart", task_ids=("task-a", "task-b"),
                requested_by="owner-a", now=now,
            )
            self.assertEqual(job["state"], "queued")
            store.close()
            reopened = SQLiteOrchestrationStore(path)
            self.assertEqual(reopened.get_execution_job("job-restart")["task_ids"], ("task-a", "task-b"))
            self.assertEqual(len(reopened.list_execution_jobs(requested_by="owner-a")), 1)
            self.assertEqual(reopened.list_execution_jobs(requested_by="owner-b"), ())
            reopened.close()

    def test_execution_job_claim_reclaims_expired_lease_and_rejects_stale_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "jobs.sqlite3")
            now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
            store.enqueue_execution_job(
                job_id="job-lease", task_ids=("task-a",), requested_by="owner",
                now=now,
            )
            first = store.claim_next_execution_job(
                worker_id="worker-old", now=now, lease_seconds=15,
            )
            self.assertEqual(first["attempt"], 1)
            second = store.claim_next_execution_job(
                worker_id="worker-new", now=now + timedelta(seconds=16),
                lease_seconds=15,
            )
            self.assertEqual(second["attempt"], 2)
            self.assertEqual(second["lease_owner"], "worker-new")
            stale = store.complete_execution_job(
                job_id="job-lease", worker_id="worker-old", attempt=1,
                state="completed", outcomes=[], now=now + timedelta(seconds=17),
            )
            self.assertFalse(stale)
            self.assertTrue(store.complete_execution_job(
                job_id="job-lease", worker_id="worker-new", attempt=2,
                state="completed", outcomes=[{"task_id": "task-a", "state": "completed"}],
                now=now + timedelta(seconds=18),
            ))
            self.assertEqual(store.get_execution_job("job-lease")["state"], "completed")
            store.close()

    def test_execution_job_duplicate_id_is_idempotent_but_conflicts_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "jobs.sqlite3")
            now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
            first = store.enqueue_execution_job(
                job_id="job-idempotent", task_ids=("task-a",),
                requested_by="owner", now=now,
            )
            again = store.enqueue_execution_job(
                job_id="job-idempotent", task_ids=("task-a",),
                requested_by="owner", now=now,
            )
            self.assertEqual(first, again)
            with self.assertRaises(StorageError):
                store.enqueue_execution_job(
                    job_id="job-idempotent", task_ids=("task-b",),
                    requested_by="owner", now=now,
                )
            store.close()

    def test_build_request_job_can_be_queued_before_planning(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "jobs.sqlite3")
            now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
            job = store.enqueue_execution_job(
                job_id="job-build-request",
                task_ids=(),
                requested_by="owner",
                now=now,
                job_type="build_request",
                metadata={
                    "objective": "Create a downloadable PDF artifact.",
                    "acceptance_criteria": ["PDF exists", "PDF contains source"],
                },
            )
            self.assertEqual(job["state"], "queued")
            self.assertEqual(job["task_ids"], ())
            self.assertEqual(job["metadata"]["objective"], "Create a downloadable PDF artifact.")
            store.close()

    def test_execution_job_persists_planned_tasks_only_for_current_lease_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "jobs.sqlite3")
            now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
            store.enqueue_execution_job(
                job_id="job-plan-persist", task_ids=(), requested_by="owner",
                now=now, job_type="build_request",
                metadata={"objective": "Build a test project", "acceptance_criteria": []},
            )
            claimed = store.claim_next_execution_job(
                worker_id="runner-a", now=now, lease_seconds=30,
            )
            self.assertFalse(store.persist_execution_job_tasks(
                job_id="job-plan-persist", worker_id="runner-b", attempt=1,
                task_ids=("task-a",), now=now,
            ))
            self.assertTrue(store.persist_execution_job_tasks(
                job_id="job-plan-persist", worker_id="runner-a", attempt=claimed["attempt"],
                task_ids=("task-a", "task-b"), now=now,
            ))
            self.assertEqual(store.get_execution_job("job-plan-persist")["task_ids"],
                             ("task-a", "task-b"))
            reclaimed = store.claim_next_execution_job(
                worker_id="runner-b", now=now + timedelta(seconds=31), lease_seconds=30,
            )
            self.assertEqual(reclaimed["attempt"], 2)
            self.assertEqual(reclaimed["task_ids"], ("task-a", "task-b"))
            self.assertFalse(store.persist_execution_job_tasks(
                job_id="job-plan-persist", worker_id="runner-a", attempt=claimed["attempt"],
                task_ids=("different-task",), now=now + timedelta(seconds=32),
            ))
            store.close()


    def test_execution_job_claim_filters_by_type_and_exclusions(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SQLiteOrchestrationStore(Path(folder) / "jobs.sqlite3")
            now = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
            store.enqueue_execution_job(job_id="qa-first", task_ids=("i-1",), requested_by="owner", now=now, job_type="integration_qa")
            store.enqueue_execution_job(job_id="build-second", task_ids=(), requested_by="owner", now=now, job_type="build_request")
            store.enqueue_execution_job(job_id="tasks-third", task_ids=("t-1",), requested_by="owner", now=now, job_type="tasks")
            build = store.claim_next_execution_job(worker_id="builder", now=now, lease_seconds=30, job_type="build_request")
            self.assertEqual(build["job_id"], "build-second")
            qa = store.claim_next_execution_job(worker_id="qa-agent", now=now, lease_seconds=30, exclude_job_types=("tasks", "build_request"))
            self.assertEqual(qa["job_id"], "qa-first")
            normal = store.claim_next_execution_job(worker_id="normal", now=now, lease_seconds=30, exclude_job_types=("integration_qa",))
            self.assertEqual(normal["job_id"], "tasks-third")
            with self.assertRaises(StorageError):
                store.claim_next_execution_job(worker_id="bad", now=now, lease_seconds=30, exclude_job_types=("unknown",))
            store.close()

    def test_memory_database_supported(self):
        with SQLiteOrchestrationStore(":memory:") as store:
            store.save_task(self.record())
            self.assertEqual(len(store.list_tasks()), 1)


if __name__ == "__main__":
    unittest.main()