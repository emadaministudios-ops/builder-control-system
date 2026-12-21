"""Application composition root for the BCS core services.

This module wires durable storage, orchestration, and human approvals into one
lifecycle. It does not start an HTTP server or connect model providers yet.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone, timedelta
from uuid import uuid4
import os
from pathlib import Path

from .approvals import ApprovalService
from .feedback import FeedbackController, FeedbackState, FeedbackSnapshot
from .qa import EvidenceStore, QAReport, QACheckStatus
from .qa_runner import QAExecutionRunner, QACheckSpec
from .sandbox_executor import DockerSandboxExecutor
from .sandbox import SandboxLimits
from .qa_supervisor import QAReview, QASupervisor, build_qa_report
from .agents import ModelWorker
from .consultation import (SpecialistConsultant, SpecialistAdvice, ConsultationRouter, ConsultationRoute, ConsultationRecord)
from .consultation_feedback import ConsultationOutcome
from .policy import OperatingMode, PolicyContext, ToolRequest, request_fingerprint
from .workspace import Workspace
from .workspace_leases import WorkspaceLeaseManager
from .workspace_gateway import WorkspaceToolGateway
from .scheduler import TaskScheduler
from .planner import TaskPlanner, PlanStep, TaskPlan
from .orchestrator import Orchestrator, WorkerTask, WorkerResult, WorkerResultStatus, DispatchOutcome, TaskState
from .git_integration import GitIntegrationCoordinator
from .providers import ProviderConfig, ProviderRegistry, provider_configs_from_environment
from .storage import SQLiteOrchestrationStore


@dataclass(frozen=True)
class AutonomousRunResult:
    task_id: str
    state: FeedbackState | None
    dispatch_outcomes: tuple[DispatchOutcome, ...]
    reviews: tuple[QAReview, ...]
    repair_task_ids: tuple[str, ...]
    feedback: FeedbackSnapshot | None
    reason: str


@dataclass
class BCSRuntime:
    """Owned application services and their shared persistence connection."""

    store: SQLiteOrchestrationStore
    orchestrator: Orchestrator
    approvals: ApprovalService
    feedback: FeedbackController
    providers: ProviderRegistry
    scheduler: TaskScheduler
    evidence_store: EvidenceStore
    planner: TaskPlanner
    workspace_leases: WorkspaceLeaseManager = field(default_factory=WorkspaceLeaseManager)

    @staticmethod
    def should_delegate(objective: str, acceptance_criteria=()) -> bool:
        """Delegate only when a request has meaningful coordination or risk."""
        text = str(objective or "").casefold()
        criteria = tuple(acceptance_criteria or ())
        signals = (
            "full-stack", "full stack", "end-to-end", "across the repo",
            "build an api", "implement an api", "design an api",
            "multiple services", "multiple applications", "multiple modules",
            "frontend and backend", "backend and frontend", "api and ui",
            "database migration", "migrate the database", "authentication",
            "payment integration", "integrate with", "integration with",
            "refactor the", "system architecture", "design the architecture",
            "production deployment", "deploy to production", "security audit",
            "multi-agent", "parallel agents", "several projects",
        )
        if len(criteria) > 4 or len(text) > 1200:
            return True
        if any(signal in text for signal in signals):
            return True
        action_verbs = ("build", "create", "implement", "migrate", "integrate", "deploy", "refactor", "design", "audit")
        return sum(1 for verb in action_verbs if verb in text) >= 3

    def plan_and_create_tasks(
        self,
        objective: str,
        acceptance_criteria: tuple[str, ...] | list[str] = (),
        *,
        provider_id: str | None = None,
    ):
        """Plan only when coordination adds value; otherwise send one focused builder task."""
        planner = self.planner if provider_id is None else TaskPlanner(
            providers=self.providers,
            provider_id=provider_id,
            max_steps=self.planner.max_steps,
            max_tokens=self.planner.max_tokens,
        )
        direct = not self.should_delegate(objective, acceptance_criteria)
        if direct:
            criteria = tuple(acceptance_criteria) or (
                "Produce the requested deliverable in the format explicitly requested.",
                "Keep the work limited to the user's stated scope.",
                "Report validation performed and any remaining limitations honestly.",
            )
            step = PlanStep(step_id="implement-request", role="builder", objective=objective.strip(),
                            acceptance_criteria=criteria, depends_on=())
            plan = TaskPlan(objective=objective.strip(), acceptance_criteria=tuple(acceptance_criteria),
                            steps=(step,), execution_order=(step.step_id,))
        else:
            plan = planner.plan(objective, acceptance_criteria)
        plan_id = "plan_" + uuid4().hex
        task_ids = {step.step_id: f"{plan_id}_{step.step_id}" for step in plan.steps}
        records = {}
        by_step = {step.step_id: step for step in plan.steps}
        for step_id in plan.execution_order:
            step = by_step[step_id]
            records[step_id] = self.orchestrator.create_task(
                task_id=task_ids[step_id],
                objective=step.objective,
                acceptance_criteria=step.acceptance_criteria,
                role=step.role,
                dependency_ids=tuple(task_ids[item] for item in step.depends_on),
                request_context=(
                    ("BCS_EXECUTION_MODE=DIRECT\n" if direct else "")
                    + "Original user request:\n" + objective.strip()
                    + ("\nOriginal user acceptance criteria:\n- " + "\n- ".join(
                        str(item) for item in acceptance_criteria
                    ) if acceptance_criteria else "")
                )[:30000],
            )
        return plan, tuple(records[item] for item in plan.execution_order)

    def register_model_worker(
        self,
        *,
        worker_id: str,
        role: str,
        workspace_factory,
        mode: OperatingMode = OperatingMode.AUTONOMOUS,
        capabilities: frozenset[str] = frozenset({"workspace.read", "workspace.edit"}),
        provider_id: str | None = None,
    ) -> ModelWorker:
        """Register a model-backed specialist with a trusted workspace factory.

        The factory is application-owned and must return the isolated workspace
        assigned to the task. The worker never chooses its own workspace or grants.
        """
        if not callable(workspace_factory):
            raise TypeError("A trusted workspace factory is required.")
        if not isinstance(mode, OperatingMode):
            raise TypeError("Operating mode must be an OperatingMode value.")
        if not capabilities or any(not isinstance(item, str) for item in capabilities):
            raise ValueError("At least one explicit worker capability is required.")

        workspace_cache: dict[str, Workspace] = {}

        def gateway_factory(task: WorkerTask) -> WorkspaceToolGateway:
            workspace = workspace_cache.get(task.task_id)
            if workspace is None:
                workspace = workspace_factory(task)
            if not isinstance(workspace, Workspace):
                raise TypeError("Workspace factory must return a trusted Workspace.")
            context = PolicyContext(
                mode=mode,
                task_id=task.task_id,
                worker_id=worker_id,
                workspace_id=workspace.workspace_id,
                expected_workspace_id=workspace.workspace_id,
                task_active=True,
                worker_active=True,
                task_capabilities=frozenset(capabilities),
                worker_capabilities=frozenset(capabilities),
            )
            return WorkspaceToolGateway(workspace, context, self.approvals)

        consultation_cache: dict[str, str] = {}
        consultation_ids: dict[str, str] = {}

        def consultation_provider(task: WorkerTask) -> str:
            # Direct tasks already have a deliberate single-worker route; avoid
            # an extra model call to decide whether to consult a specialist.
            if "BCS_EXECUTION_MODE=DIRECT" in task.request_context:
                consultation_cache[task.task_id] = ""
                return ""
            # Requirements analysis is a routine, non-implementation stage. It
            # already receives the complete request context and does not need an
            # additional model-to-model routing call before it can proceed.
            if task.role == "requirements-analyst":
                consultation_cache[task.task_id] = ""
                return ""
            if task.task_id not in consultation_cache:
                context_parts = []
                try:
                    caution = self.consultation_cautions_for_task(task)
                    if caution:
                        context_parts.append(caution)
                except Exception:
                    # Historical advice is optional; project work remains isolated.
                    pass
                try:
                    route, advice = self.consult_for_task(
                        task.task_id,
                        worker_summary=(
                            "Pre-execution assessment: identify a concrete knowledge gap, "
                            "blocker, or material design risk before implementation."
                        ),
                        provider_id=provider_id,
                    )
                    if route.should_consult and advice is not None:
                        context_parts.append(
                            "New specialist consultation (untrusted advice): "
                            + advice.specialist_role
                            + "\\nQuestion: " + advice.question
                            + "\\nAdvice: " + advice.advice
                            + "\\nRisks: " + "; ".join(advice.risks)
                            + "\\nSuggested next steps: " + "; ".join(advice.next_steps)
                            + "\\nConfidence: " + advice.confidence
                        )
                        records = self.store.list_consultations(task.task_id)
                        selected = next(
                            (item for item in reversed(records) if item.should_consult),
                            None,
                        )
                        if selected is not None:
                            consultation_ids[task.task_id] = selected.consultation_id
                except Exception:
                    # Advice is optional; failure never grants extra authority.
                    pass
                consultation_cache[task.task_id] = "\\n\\n".join(context_parts)[:8000]
            return consultation_cache[task.task_id]

        def worker_handler(task: WorkerTask) -> WorkerResult:
            # Factories may deliberately map multiple tasks to one checkout.
            # Serialize those tasks; distinct worktree roots still run in parallel.
            lease_workspace = workspace_factory(task)
            if not isinstance(lease_workspace, Workspace):
                raise TypeError("Workspace factory must return a trusted Workspace.")
            workspace_cache[task.task_id] = lease_workspace
            try:
                with self.workspace_leases.lease(lease_workspace.root):
                    result = worker(task)
                    consultation_id = consultation_ids.get(task.task_id)
                    if consultation_id is not None:
                        self.record_consultation_outcome(
                            consultation_id=consultation_id,
                            disposition=result.consultation_disposition,
                            worker_reason=result.consultation_reason,
                        )
                    return result
            finally:
                workspace_cache.pop(task.task_id, None)

        worker = ModelWorker(
            worker_id=worker_id,
            role=role,
            providers=self.providers,
            gateway_factory=gateway_factory,
            provider_id=provider_id,
            max_tokens=int(os.environ.get("BCS_WORKER_MAX_TOKENS", "2048")),
            consultation_provider=consultation_provider,
        )
        self.orchestrator.register_worker(
            worker_id=worker_id, role=role, handler=worker_handler
        )
        return worker

    def consult_specialist(
        self, *, requesting_role: str, specialist_role: str,
        objective: str, question: str, context: str = "",
        provider_id: str | None = None,
    ) -> SpecialistAdvice:
        """Obtain bounded advisory input without granting the consultant tools."""
        consultant = SpecialistConsultant(
            providers=self.providers, provider_id=provider_id,
        )
        return consultant.consult(
            requesting_role=requesting_role,
            specialist_role=specialist_role,
            objective=objective,
            question=question,
            context=context,
        )

    def consultation_learning_context(self, task: WorkerTask, *, limit: int = 5) -> str:
        """Build bounded, project-scoped prior consultation evidence for BRAIN."""
        if not isinstance(task, WorkerTask):
            raise TypeError("A validated WorkerTask is required.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 8:
            raise ValueError("Consultation history limit must be between 1 and 8.")
        task_ids = [task.task_id]
        group_id = task.workspace_group_id
        parent_id = task.parent_task_id if group_id else None
        visited = {task.task_id}
        while parent_id and parent_id not in visited and len(task_ids) < 12:
            visited.add(parent_id)
            parent = self.orchestrator.get_task(parent_id)
            if parent is None or parent.task.workspace_group_id != group_id:
                break
            task_ids.append(parent_id)
            parent_id = parent.task.parent_task_id
        consultations = []
        outcomes = []
        for item_id in task_ids:
            consultations.extend(self.store.list_consultations(item_id))
            outcomes.extend(self.store.list_consultation_outcomes(item_id))
        by_id = {item.consultation_id: item for item in consultations}
        latest = {}
        for outcome in outcomes:
            previous = latest.get(outcome.consultation_id)
            if previous is None or outcome.created_at > previous.created_at:
                latest[outcome.consultation_id] = outcome
        rows = []
        for consultation in consultations:
            if not consultation.should_consult:
                rows.append((
                    consultation.created_at,
                    "Consultation=skipped; requesting_role=" + consultation.requesting_role
                    + "; reason=" + consultation.reason[:500]
                ))
                continue
            outcome = latest.get(consultation.consultation_id)
            if outcome is None:
                continue
            rows.append(
                (outcome.created_at,
                 "Specialist=" + str(consultation.specialist_role)
                 + "; adoption=" + outcome.disposition
                 + "; QA=" + outcome.qa_status
                 + "; reason=" + outcome.worker_reason[:500]
                 + "; advice=" + (consultation.advice or "")[:700]
                 + "; evidence=" + ";".join(outcome.evidence_refs[:5]))
            )
        rows.sort(key=lambda item: item[0], reverse=True)
        return "\\n".join(item[1] for item in rows[:limit])[:4000]

    def consult_for_task(
        self, task_id: str, *, worker_summary: str,
        blockers: tuple[str, ...] = (), provider_id: str | None = None,
    ) -> tuple[ConsultationRoute, SpecialistAdvice | None]:
        """Have BRAIN decide whether a task warrants one bounded specialist consult."""
        record = self.orchestrator.get_task(task_id)
        if record is None:
            raise KeyError("Task does not exist.")
        task = record.task
        router = ConsultationRouter(providers=self.providers, provider_id=provider_id)
        history_context = self.consultation_learning_context(task)
        route = router.route(
            task_role=task.role, objective=task.objective,
            acceptance_criteria=task.acceptance_criteria,
            worker_summary=worker_summary, blockers=blockers,
            collaboration_history=history_context,
        )
        if not route.should_consult:
            self.store.save_consultation(ConsultationRecord(
                consultation_id="consult_" + uuid4().hex, task_id=task_id,
                requesting_role=task.role, should_consult=False,
                specialist_role=None, question="", reason=route.reason,
                advice=None, risks=(), next_steps=(), confidence=None,
                created_at=datetime.now(timezone.utc),
            ))
            return route, None
        advice = self.consult_specialist(
            requesting_role=task.role, specialist_role=route.specialist_role,
            objective=task.objective, question=route.question,
            context=(
                "Acceptance criteria: " + "; ".join(task.acceptance_criteria)
                + "\\nWorker summary: " + worker_summary
                + ("\\nBlockers: " + "; ".join(blockers) if blockers else "")
                + "\\nBRAIN routing rationale: " + route.reason
            ),
            provider_id=provider_id,
        )
        self.store.save_consultation(ConsultationRecord(
            consultation_id="consult_" + uuid4().hex, task_id=task_id,
            requesting_role=task.role, should_consult=True,
            specialist_role=advice.specialist_role, question=advice.question,
            reason=route.reason, advice=advice.advice, risks=advice.risks,
            next_steps=advice.next_steps, confidence=advice.confidence,
            created_at=datetime.now(timezone.utc),
        ))
        return route, advice

    def consultation_history(self, task_id: str | None = None):
        """Return durable consultation decisions and specialist advice."""
        return self.store.list_consultations(task_id)

    def consultation_cautions_for_task(self, task: WorkerTask, *, limit: int = 3) -> str:
        """Return failed, adopted advice from this task's same-project ancestor chain."""
        if not isinstance(task, WorkerTask):
            raise TypeError("A validated worker task is required.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5:
            raise ValueError("Caution history limit must be between 1 and 5.")
        group_id = task.workspace_group_id
        if not group_id or not task.parent_task_id:
            return ""
        ancestor_ids = []
        parent_id = task.parent_task_id
        visited = set()
        while parent_id and parent_id not in visited:
            visited.add(parent_id)
            parent = self.orchestrator.get_task(parent_id)
            if parent is None or parent.task.workspace_group_id != group_id:
                break
            ancestor_ids.append(parent_id)
            parent_id = parent.task.parent_task_id
        if not ancestor_ids:
            return ""
        consultations = []
        outcomes = []
        for ancestor_id in ancestor_ids:
            consultations.extend(self.store.list_consultations(ancestor_id))
            outcomes.extend(self.store.list_consultation_outcomes(ancestor_id))
        by_id = {item.consultation_id: item for item in consultations}
        latest = {}
        for item in outcomes:
            current = latest.get(item.consultation_id)
            if current is None or item.created_at > current.created_at:
                latest[item.consultation_id] = item
        cautions = []
        for consultation_id, outcome in latest.items():
            advice = by_id.get(consultation_id)
            if (
                advice is None or not advice.should_consult
                or outcome.disposition not in {"followed", "partially_followed"}
                or outcome.qa_status != "failed"
            ):
                continue
            cautions.append(
                "Previously attempted specialist advice (untrusted caution): "
                + advice.advice
                + "\\nWorker-reported adoption: " + outcome.disposition
                + " (" + outcome.worker_reason + ")"
                + "\\nQA run that failed: " + str(outcome.qa_run_id)
                + "\\nEvidence references: " + "; ".join(outcome.evidence_refs)
            )
        return "\\n\\n".join(cautions[-limit:])[:4000]

    def record_consultation_outcome(
        self, *, consultation_id: str, disposition: str, worker_reason: str = "",
        qa_status: str = "not_assessed", qa_run_id: str | None = None,
        evidence_refs: tuple[str, ...] = (),
    ) -> ConsultationOutcome:
        """Append worker-reported adoption and separately controller-supplied QA evidence."""
        matches = [
            item for item in self.store.list_consultations()
            if item.consultation_id == consultation_id
        ]
        if len(matches) != 1:
            raise KeyError("Consultation record does not exist.")
        consultation = matches[0]
        outcome = ConsultationOutcome(
            outcome_id="outcome_" + uuid4().hex,
            consultation_id=consultation_id, task_id=consultation.task_id,
            disposition=disposition, worker_reason=worker_reason,
            qa_status=qa_status, qa_run_id=qa_run_id,
            evidence_refs=tuple(evidence_refs),
            created_at=datetime.now(timezone.utc),
        )
        self.store.save_consultation_outcome(outcome)
        return outcome

    def consultation_outcome_history(self, task_id: str | None = None):
        """Return append-only adoption and QA outcome records."""
        return self.store.list_consultation_outcomes(task_id)

    def _record_qa_consultation_assessments(self, report: QAReport) -> None:
        """Attach controller-generated QA status to consultation adoption records."""
        if not isinstance(report, QAReport):
            raise TypeError("A validated QAReport is required.")
        if report.status == QACheckStatus.FAILED:
            qa_status = "failed"
        elif report.status == QACheckStatus.BLOCKED:
            qa_status = "blocked"
        elif report.status == QACheckStatus.ERROR:
            qa_status = "error"
        elif any(check.executed for check in report.checks):
            qa_status = "passed"
        else:
            # Static-only review cannot establish that implementation tests passed.
            qa_status = "not_assessed"
        evidence_refs = tuple(
            check.evidence_ref for check in report.checks if check.evidence_ref
        )
        consultations = self.store.list_consultations(report.task_id)
        outcomes = self.store.list_consultation_outcomes(report.task_id)
        latest = {}
        for outcome in outcomes:
            current = latest.get(outcome.consultation_id)
            if current is None or outcome.created_at > current.created_at:
                latest[outcome.consultation_id] = outcome
        for consultation in consultations:
            if not consultation.should_consult:
                continue
            previous = latest.get(consultation.consultation_id)
            if previous is None:
                continue
            if previous.qa_run_id == report.qa_run_id and previous.qa_status == qa_status:
                continue
            self.record_consultation_outcome(
                consultation_id=consultation.consultation_id,
                disposition=previous.disposition,
                worker_reason=previous.worker_reason,
                qa_status=qa_status,
                qa_run_id=report.qa_run_id if qa_status != "not_assessed" else None,
                evidence_refs=evidence_refs if qa_status != "not_assessed" else (),
            )

    def apply_qa_review(self, review: QAReview):
        """Persist QA feedback and enqueue deterministic repair handoffs."""
        report = build_qa_report(review, self.evidence_store)
        self._record_qa_consultation_assessments(report)
        feedback_snapshot = self.feedback.record_qa_report(report)
        repair_task_ids = self.orchestrator.ingest_qa_report(report)
        return report, feedback_snapshot, repair_task_ids

    def create_qa_supervisor(
        self,
        *,
        workspace_factory,
        worker_id: str = "qa-supervisor",
        mode: OperatingMode = OperatingMode.AUTONOMOUS,
        provider_id: str | None = None,
        max_tokens: int | None = None,
    ) -> QASupervisor:
        """Create an independent read-only QA reviewer for trusted task workspaces."""
        if not callable(workspace_factory):
            raise TypeError("A trusted QA workspace factory is required.")
        if max_tokens is None:
            try:
                max_tokens = int(os.environ.get("BCS_QA_REVIEW_MAX_TOKENS", "768"))
            except ValueError as exc:
                raise RuntimeError("BCS_QA_REVIEW_MAX_TOKENS must be an integer.") from exc
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 256 <= max_tokens <= 4096:
            raise ValueError("QA review token limit must be between 256 and 4096.")

        def gateway_factory(task: WorkerTask) -> WorkspaceToolGateway:
            workspace = workspace_factory(task)
            if not isinstance(workspace, Workspace):
                raise TypeError("Workspace factory must return a trusted Workspace.")
            grants = frozenset({"workspace.read"})
            context = PolicyContext(
                mode=mode,
                task_id=task.task_id,
                worker_id=worker_id,
                workspace_id=workspace.workspace_id,
                expected_workspace_id=workspace.workspace_id,
                task_active=True,
                worker_active=True,
                task_capabilities=grants,
                worker_capabilities=grants,
            )
            return WorkspaceToolGateway(workspace, context, self.approvals)

        return QASupervisor(
            providers=self.providers,
            gateway_factory=gateway_factory,
            provider_id=provider_id,
            max_tokens=max_tokens,
        )

    def create_qa_execution_runner(
        self,
        task: WorkerTask,
        *,
        workspace_factory,
        docker_executable: str,
        image: str,
        allowed_images: frozenset[str],
        mode: OperatingMode = OperatingMode.AUTONOMOUS,
        worker_id: str = "qa-runner",
        limits: SandboxLimits = SandboxLimits(),
        read_only_workspace: bool = True,
    ) -> QAExecutionRunner:
        """Create a sandboxed executable QA runner for a trusted task workspace."""
        if not isinstance(task, WorkerTask):
            raise TypeError("A trusted WorkerTask is required.")
        if not callable(workspace_factory):
            raise TypeError("A trusted QA workspace factory is required.")
        if not isinstance(mode, OperatingMode):
            raise TypeError("Operating mode must be an OperatingMode value.")
        workspace = workspace_factory(task)
        if not isinstance(workspace, Workspace):
            raise TypeError("Workspace factory must return a trusted Workspace.")
        grants = frozenset({"tests.run"})
        context = PolicyContext(
            mode=mode,
            task_id=task.task_id,
            worker_id=worker_id,
            workspace_id=workspace.workspace_id,
            expected_workspace_id=workspace.workspace_id,
            task_active=True,
            worker_active=True,
            task_capabilities=grants,
            worker_capabilities=grants,
        )
        executor = DockerSandboxExecutor(
            workspace=workspace,
            context=context,
            approvals=self.approvals,
            docker_executable=docker_executable,
            image=image,
            allowed_images=allowed_images,
            limits=limits,
            read_only_workspace=read_only_workspace,
        )
        return QAExecutionRunner(executor, self.evidence_store)

    def run_executable_qa(
        self,
        task: WorkerTask,
        checks,
        *,
        workspace_factory,
        docker_executable: str,
        image: str,
        allowed_images: frozenset[str],
        mode: OperatingMode = OperatingMode.AUTONOMOUS,
        worker_id: str = "qa-runner",
        limits: SandboxLimits = SandboxLimits(),
        read_only_workspace: bool = True,
    ) -> QAReport:
        """Execute controller-defined QA commands and retain their evidence."""
        runner = self.create_qa_execution_runner(
            task,
            workspace_factory=workspace_factory,
            docker_executable=docker_executable,
            image=image,
            allowed_images=allowed_images,
            mode=mode,
            worker_id=worker_id,
            limits=limits,
            read_only_workspace=read_only_workspace,
        )
        report = runner.run(task_id=task.task_id, checks=checks)
        self._record_qa_consultation_assessments(report)
        return report

    def review_and_handoff(
        self, task: WorkerTask, result, supervisor: QASupervisor,
        *, execution_report: QAReport | None = None,
    ):
        """Combine independent source review and executed checks into one feedback cycle."""
        review = supervisor.review(task, result)
        if review.status.value == "blocked":
            return review, None, None, ()
        report = build_qa_report(review, self.evidence_store)
        if execution_report is not None:
            if execution_report.task_id != task.task_id:
                raise ValueError("Executable QA report belongs to a different task.")
            checks = report.checks + tuple(
                replace(check, check_id="execution:" + check.check_id)
                for check in execution_report.checks
            )
            statuses = {check.status for check in checks}
            status = (
                QACheckStatus.ERROR if QACheckStatus.ERROR in statuses else
                QACheckStatus.FAILED if QACheckStatus.FAILED in statuses else
                QACheckStatus.BLOCKED if QACheckStatus.BLOCKED in statuses else
                QACheckStatus.PASSED
            )
            report = QAReport(
                contract_version=report.contract_version,
                task_id=task.task_id,
                qa_run_id=execution_report.qa_run_id,
                status=status,
                checks=checks,
                started_at=min(report.started_at, execution_report.started_at),
                finished_at=max(report.finished_at, execution_report.finished_at),
            )
        self._record_qa_consultation_assessments(report)
        feedback_snapshot = self.feedback.record_qa_report(report)
        repair_task_ids = self.orchestrator.ingest_qa_report(report)
        return review, report, feedback_snapshot, repair_task_ids

    def execute_with_qa(
        self,
        task_id: str,
        supervisor: QASupervisor,
        *,
        max_repair_rounds: int = 3,
        executable_checks: tuple[QACheckSpec, ...] | list[QACheckSpec] | None = None,
        qa_workspace_factory=None,
        docker_executable: str | None = None,
        qa_image: str | None = None,
        allowed_qa_images: frozenset[str] | None = None,
        qa_mode: OperatingMode = OperatingMode.AUTONOMOUS,
        qa_limits: SandboxLimits = SandboxLimits(),
    ) -> AutonomousRunResult:
        """Run a task, repair QA findings, and independently review each repair.

        This method never converts model review into executed test evidence. It
        stops on blocked/failed workers, QA escalation, unavailable specialists,
        or a bounded repair-round limit.
        """
        if not isinstance(supervisor, QASupervisor) and not callable(
            getattr(supervisor, "review", None)
        ):
            raise TypeError("A trusted QA supervisor is required.")
        if (
            isinstance(max_repair_rounds, bool)
            or not isinstance(max_repair_rounds, int)
            or not 1 <= max_repair_rounds <= 5
        ):
            raise ValueError("max_repair_rounds must be between 1 and 5.")
        executable_config = (
            executable_checks is not None, qa_workspace_factory is not None,
            docker_executable is not None, qa_image is not None,
            allowed_qa_images is not None,
        )
        if any(executable_config) and not all(executable_config):
            raise ValueError(
                "Executable QA requires checks, a trusted workspace factory, "
                "Docker executable, image, and image allowlist together."
            )
        if executable_checks is not None:
            if not executable_checks or any(not isinstance(item, QACheckSpec) for item in executable_checks):
                raise ValueError("Executable QA requires controller-defined QACheckSpec entries.")
            if not isinstance(qa_mode, OperatingMode):
                raise TypeError("qa_mode must be an OperatingMode value.")
        record = self.orchestrator.get_task(task_id)
        if record is None:
            raise KeyError("Task does not exist.")
        if record.state.value != "queued":
            raise ValueError("Autonomous QA execution requires a queued task.")

        dispatches = []
        reviews = []
        repairs = []
        initial = self.orchestrator.dispatch(task_id)
        dispatches.append(initial)
        if initial.state.value != "completed" or initial.result is None:
            return AutonomousRunResult(
                task_id, None, tuple(dispatches), (), (),
                self.feedback.get_snapshot(task_id),
                initial.reason or "Initial worker did not complete successfully.",
            )

        current_result = initial.result
        for repair_round in range(max_repair_rounds + 1):
            execution_report = None
            if executable_checks is not None:
                execution_report = self.run_executable_qa(
                    record.task, executable_checks,
                    workspace_factory=qa_workspace_factory,
                    docker_executable=docker_executable,
                    image=qa_image,
                    allowed_images=allowed_qa_images,
                    mode=qa_mode,
                    limits=qa_limits,
                )
            review, report, snapshot, repair_ids = self.review_and_handoff(
                record.task, current_result, supervisor,
                execution_report=execution_report,
            )
            reviews.append(review)
            if review.status.value == "blocked" or report is None:
                return AutonomousRunResult(
                    task_id, FeedbackState.HUMAN_ATTENTION, tuple(dispatches),
                    tuple(reviews), tuple(repairs), self.feedback.get_snapshot(task_id),
                    "QA was blocked; no completion decision was made.",
                )
            repairs.extend(repair_ids)
            if snapshot.state == FeedbackState.VERIFIED:
                return AutonomousRunResult(
                    task_id, snapshot.state, tuple(dispatches), tuple(reviews),
                    tuple(repairs), snapshot,
                    "QA feedback policy completed its required independent review cycles. "
                    + ("Controller-defined sandbox tests were executed on each pass. " if executable_checks is not None else "No executable tests were configured. ")
                    + "This is not release approval.",
                )
            if snapshot.state in {
                FeedbackState.HUMAN_ATTENTION,
                FeedbackState.CYCLE_BUDGET_EXHAUSTED,
            }:
                return AutonomousRunResult(
                    task_id, snapshot.state, tuple(dispatches), tuple(reviews),
                    tuple(repairs), snapshot, snapshot.cycles[-1].instruction,
                )
            if snapshot.state == FeedbackState.VERIFY_AGAIN:
                continue
            if snapshot.state != FeedbackState.REPAIR_REQUIRED:
                return AutonomousRunResult(
                    task_id, snapshot.state, tuple(dispatches), tuple(reviews),
                    tuple(repairs), snapshot, "Feedback controller returned an unsupported state.",
                )
            if repair_round >= max_repair_rounds:
                return AutonomousRunResult(
                    task_id, snapshot.state, tuple(dispatches), tuple(reviews),
                    tuple(repairs), snapshot,
                    "Repair-round limit reached. Findings remain open and require another bounded run or human direction.",
                )
            if not repair_ids:
                return AutonomousRunResult(
                    task_id, snapshot.state, tuple(dispatches), tuple(reviews),
                    tuple(repairs), snapshot,
                    "QA requested repair but produced no dispatchable repair tasks.",
                )

            repair_results = self.scheduler.dispatch_independent(repair_ids)
            dispatches.extend(repair_results.outcomes)
            incomplete = [
                outcome for outcome in repair_results.outcomes
                if outcome.state.value != "completed" or outcome.result is None
            ]
            if incomplete:
                return AutonomousRunResult(
                    task_id, FeedbackState.HUMAN_ATTENTION, tuple(dispatches),
                    tuple(reviews), tuple(repairs), snapshot,
                    "A repair worker failed, was blocked, or had no available specialist. "
                    "The original task remains unverified.",
                )
            changed_files = list(current_result.changed_files)
            evidence_refs = list(current_result.evidence_refs)
            summaries = [current_result.summary]
            for outcome in repair_results.outcomes:
                repair_result = outcome.result
                summaries.append(repair_result.summary)
                changed_files.extend(repair_result.changed_files)
                evidence_refs.extend(repair_result.evidence_refs)
            current_result = WorkerResult(
                status=WorkerResultStatus.COMPLETED,
                summary="\n".join(summaries)[-12000:],
                changed_files=tuple(dict.fromkeys(changed_files)),
                evidence_refs=tuple(dict.fromkeys(evidence_refs)),
            )

        snapshot = self.feedback.get_snapshot(task_id)
        return AutonomousRunResult(
            task_id, None if snapshot is None else snapshot.state,
            tuple(dispatches), tuple(reviews), tuple(repairs), snapshot,
            "Autonomous QA loop stopped without a verified result.",
        )


    def execute_plan_with_qa(
        self,
        task_ids: tuple[str, ...] | list[str],
        supervisor: QASupervisor,
        *,
        max_repair_rounds: int = 3,
    ) -> list[dict]:
        """Dispatch a dependency plan, then independently review and repair each task.

        Source review is not executable test evidence. This bounded workflow
        reports that distinction explicitly and never performs release promotion.
        """
        if not isinstance(supervisor, QASupervisor) and not callable(
            getattr(supervisor, "review", None)
        ):
            raise TypeError("A trusted QA supervisor is required.")
        if not isinstance(task_ids, (tuple, list)) or not 1 <= len(task_ids) <= 100:
            raise ValueError("Provide between 1 and 100 task IDs.")
        if len(set(task_ids)) != len(task_ids):
            raise ValueError("Task IDs must be unique.")
        if isinstance(max_repair_rounds, bool) or not isinstance(max_repair_rounds, int) or not 1 <= max_repair_rounds <= 5:
            raise ValueError("max_repair_rounds must be between 1 and 5.")

        dispatch = self.scheduler.dispatch_plan(task_ids)
        outcomes = []
        for outcome in dispatch.outcomes:
            entry = {
                "task_id": outcome.task_id,
                "state": outcome.state.value,
                "worker_id": outcome.worker_id,
                "reason": outcome.reason[:2000],
                "result": None if outcome.result is None else {
                    "status": outcome.result.status.value,
                    "summary": outcome.result.summary[:12000],
                    "changed_files": list(outcome.result.changed_files)[:200],
                    "evidence_refs": list(outcome.result.evidence_refs)[:200],
                    "blockers": list(outcome.result.blockers)[:100],
                },
                "qa": {"status": "not_run", "reviews": 0, "repair_task_ids": [], "reason": ""},
            }
            if outcome.state is not TaskState.COMPLETED or outcome.result is None:
                entry["qa"] = {
                    "status": "blocked", "reviews": 0, "repair_task_ids": [],
                    "reason": "Specialist execution did not complete; QA was not run.",
                }
                outcomes.append(entry)
                continue

            record = self.orchestrator.get_task(outcome.task_id)
            if record is None:
                entry["qa"] = {
                    "status": "blocked", "reviews": 0, "repair_task_ids": [],
                    "reason": "Task record disappeared before QA review.",
                }
                outcomes.append(entry)
                continue
            artifact_extensions = {
                ".docx", ".pdf", ".xlsx", ".pptx", ".zip",
                ".png", ".jpg", ".jpeg", ".gif", ".webp",
            }
            changed_files = outcome.result.changed_files
            artifact_only = bool(changed_files) and all(
                Path(path).suffix.lower() in artifact_extensions
                for path in changed_files
            )
            if (
                (record.task.role in {"requirements-analyst", "qa-engineer"} and not changed_files)
                or artifact_only
            ):
                entry["qa"] = {
                    "status": "not_applicable", "reviews": 0, "repair_task_ids": [],
                    "reason": (
                        "No source-code review is applicable to this analysis-only or binary-artifact "
                        "task. The controller-owned executable QA profile will verify generated artifacts "
                        "after integration; no test pass is claimed here."
                    ),
                }
                outcomes.append(entry)
                continue

            current_result = outcome.result
            review_count = 0
            repair_ids_all = []
            qa_status = "repair_required"
            qa_reason = ""
            for repair_round in range(max_repair_rounds + 1):
                review, report, snapshot, repair_ids = self.review_and_handoff(
                    record.task, current_result, supervisor
                )
                review_count += 1
                if report is None or snapshot is None or review.status.value == "blocked":
                    qa_status = "blocked"
                    qa_reason = review.summary
                    break
                repair_ids_all.extend(item for item in repair_ids if item not in repair_ids_all)
                if snapshot.state is FeedbackState.VERIFIED:
                    qa_status = "source_review_complete"
                    qa_reason = (
                        "Required independent source-review cycles completed. "
                        "No executable tests were configured; this is not a test pass or release approval."
                    )
                    break
                if snapshot.state is FeedbackState.VERIFY_AGAIN:
                    qa_status = "review_again"
                    continue
                if snapshot.state in {FeedbackState.HUMAN_ATTENTION, FeedbackState.CYCLE_BUDGET_EXHAUSTED}:
                    qa_status = "blocked"
                    qa_reason = snapshot.cycles[-1].instruction if snapshot.cycles else "QA requires human attention."
                    break
                if snapshot.state is not FeedbackState.REPAIR_REQUIRED:
                    qa_status = "blocked"
                    qa_reason = "Feedback controller returned an unsupported state."
                    break
                if repair_round >= max_repair_rounds or not repair_ids:
                    qa_status = "repair_required"
                    qa_reason = "QA findings remain open or the repair-round limit was reached."
                    break

                repair_result = self.scheduler.dispatch_independent(repair_ids)
                incomplete = [
                    item for item in repair_result.outcomes
                    if item.state is not TaskState.COMPLETED or item.result is None
                ]
                if incomplete:
                    qa_status = "blocked"
                    qa_reason = "A repair worker failed, was blocked, or was unavailable."
                    break
                summaries = [current_result.summary]
                changed = list(current_result.changed_files)
                evidence = list(current_result.evidence_refs)
                for item in repair_result.outcomes:
                    summaries.append(item.result.summary)
                    changed.extend(item.result.changed_files)
                    evidence.extend(item.result.evidence_refs)
                current_result = WorkerResult(
                    WorkerResultStatus.COMPLETED,
                    "\n".join(summaries)[-12000:],
                    tuple(dict.fromkeys(changed)),
                    tuple(dict.fromkeys(evidence)),
                )

            entry["qa"] = {
                "status": qa_status,
                "reviews": review_count,
                "repair_task_ids": repair_ids_all[:100],
                "reason": qa_reason[:2000],
            }
            outcomes.append(entry)
        return outcomes

    def create_git_integration_coordinator(self, manager, *, max_groups: int = 32) -> GitIntegrationCoordinator:
        """Create the guarded integration service for this runtime."""
        return GitIntegrationCoordinator(manager, max_groups=max_groups)

    def integrate_completed_work(
        self,
        *,
        manager,
        integration_id: str,
        workspace_group_ids: tuple[str, ...] | list[str],
    ):
        """Integrate only workspace groups whose persisted tasks are all completed.

        This creates an isolated integration branch and returns an awaiting-QA
        result. It never approves release or promotes changes to development/main.
        """
        if (
            isinstance(workspace_group_ids, (str, bytes))
            or not isinstance(workspace_group_ids, (tuple, list))
            or not workspace_group_ids
        ):
            raise ValueError("Provide one or more completed workspace group IDs.")
        if len(set(workspace_group_ids)) != len(workspace_group_ids):
            raise ValueError("Workspace group IDs must be unique.")

        records = self.orchestrator.snapshot().tasks
        for group_id in workspace_group_ids:
            group_tasks = [
                item for item in records
                if item.task.workspace_group_id == group_id
            ]
            if not group_tasks:
                raise ValueError("Workspace group has no registered orchestration tasks.")
            unfinished = [
                item.task.task_id for item in group_tasks
                if item.state is not TaskState.COMPLETED
            ]
            if unfinished:
                raise ValueError(
                    "Integration is blocked until every task in the workspace group "
                    "is completed: " + ", ".join(unfinished[:10])
                )

        if any(
            item["integration_id"] == integration_id
            for item in self.store.list_integration_runs()
        ):
            raise ValueError("Integration ID already exists in durable history.")
        coordinator = self.create_git_integration_coordinator(manager)
        result = coordinator.integrate(
            integration_id=integration_id,
            workspace_group_ids=workspace_group_ids,
        )
        self.store.save_integration_run({
            "integration_id": result.integration_id,
            "branch": result.branch,
            "path": str(result.path),
            "status": result.status,
            "included_groups": result.included_groups,
            "commits": result.commits,
            "conflicts": result.conflicts,
            "reason": result.reason,
            "commit_sha": result.commit_sha,
        })
        return result


    def run_integration_qa(
        self,
        *,
        manager,
        integration_id: str,
        checks: tuple[QACheckSpec, ...] | list[QACheckSpec],
        docker_executable: str,
        image: str,
        allowed_images: frozenset[str],
        mode: OperatingMode = OperatingMode.AUTONOMOUS,
        worker_id: str = "integration-qa",
        limits: SandboxLimits = SandboxLimits(),
    ) -> QAReport:
        """Execute checks in the immutable integration checkout and attach evidence."""
        if not isinstance(integration_id, str) or not integration_id.strip():
            raise ValueError("Integration ID is required.")
        integration = next(
            (item for item in self.store.list_integration_runs()
             if item["integration_id"] == integration_id),
            None,
        )
        if integration is None:
            raise KeyError("Integration does not exist.")
        if integration["status"] != "awaiting_qa":
            raise ValueError("Only a successfully integrated checkout can enter QA.")
        from .git_worktrees import GitWorktreeError, GitWorktreeManager
        if not isinstance(manager, GitWorktreeManager):
            raise TypeError("A trusted GitWorktreeManager is required.")
        checkout = Path(integration["path"]).resolve(strict=True)
        trusted_root = manager.worktree_root.resolve(strict=True)
        try:
            checkout.relative_to(trusted_root)
        except ValueError as exc:
            raise ValueError("Integration checkout is outside the trusted worktree root.") from exc
        head_before = manager._run(["rev-parse", "HEAD"], cwd=checkout).stdout.strip()
        if head_before != integration["commit_sha"]:
            raise ValueError("Integration checkout HEAD no longer matches its recorded commit.")
        groups = set(integration["included_groups"])
        task_record = next(
            (item for item in self.orchestrator.snapshot().tasks
             if item.task.workspace_group_id in groups),
            None,
        )
        if task_record is None:
            raise ValueError("No persisted task is available to anchor integration QA.")
        task = task_record.task
        workspace_id = "integration-" + integration_id[:160]
        def workspace_factory(_task):
            return Workspace(workspace_id=workspace_id, root=checkout)
        report = self.run_executable_qa(
            task, checks,
            workspace_factory=workspace_factory,
            docker_executable=docker_executable,
            image=image,
            allowed_images=allowed_images,
            mode=mode,
            worker_id=worker_id,
            limits=limits,
        )
        head_after = manager._run(["rev-parse", "HEAD"], cwd=checkout).stdout.strip()
        if head_after != head_before:
            raise GitWorktreeError("Integration HEAD changed during QA; report was not attached.")
        tracked_changes = manager._run(
            ["status", "--porcelain", "--untracked-files=no"], cwd=checkout
        ).stdout.strip()
        if tracked_changes:
            raise GitWorktreeError(
                "QA modified tracked integration files; report was not attached."
            )
        self._attach_qa_report_to_integration(integration_id, report)
        return report

    def _attach_qa_report_to_integration(self, integration_id: str, report: QAReport):
        """Attach a validated report to an integration's exact recorded commit."""
        if not isinstance(report, QAReport):
            raise TypeError("A validated QAReport is required.")
        integration = next(
            (item for item in self.store.list_integration_runs()
             if item["integration_id"] == integration_id),
            None,
        )
        if integration is None:
            raise KeyError("Integration does not exist.")
        if integration["status"] != "awaiting_qa":
            raise ValueError("Integration is not eligible for QA assessment.")
        groups = set(integration["included_groups"])
        matching_tasks = [
            item for item in self.orchestrator.snapshot().tasks
            if item.task.workspace_group_id in groups
        ]
        if not matching_tasks or report.task_id not in {
            item.task.task_id for item in matching_tasks
        }:
            raise ValueError("QA report task does not belong to this integration.")
        executed_count = sum(1 for check in report.checks if check.executed)
        for check in report.checks:
            if check.executed and (
                not check.evidence_ref
                or self.evidence_store.get(check.evidence_ref) is None
            ):
                raise ValueError("Executed QA checks must reference retained execution evidence.")
        status = report.status.value
        if status == "passed" and executed_count == 0:
            status = "not_assessed"
        if status == "passed" and any(
            check.status is not QACheckStatus.PASSED for check in report.checks
        ):
            raise ValueError("A passed integration QA report cannot contain a non-passing check.")
        checks = tuple({
            "check_id": check.check_id,
            "status": check.status.value,
            "executed": check.executed,
            "command": None if check.command is None else list(check.command),
            "exit_code": check.exit_code,
            "evidence_ref": check.evidence_ref,
            "details": check.details[:2000],
            "non_execution_basis": check.non_execution_basis,
        } for check in report.checks)
        evidence_refs = tuple(dict.fromkeys(
            check.evidence_ref for check in report.checks if check.evidence_ref
        ))
        record = {
            "integration_id": integration_id,
            "commit_sha": integration["commit_sha"],
            "qa_run_id": report.qa_run_id,
            "task_id": report.task_id,
            "status": status,
            "executed_check_count": executed_count,
            "evidence_refs": evidence_refs,
            "checks": checks,
            "started_at": report.started_at.isoformat(),
            "finished_at": report.finished_at.isoformat(),
        }
        self.store.save_integration_qa_assessment(record)
        return record

    def integration_qa_history(self, integration_id: str):
        """Return append-only QA assessments for one integration."""
        return self.store.list_integration_qa_assessments(integration_id)


    @staticmethod
    def _promotion_tool_request(record: dict) -> ToolRequest:
        return ToolRequest(
            request_id=record["request_id"],
            task_id=record["task_id"],
            worker_id="bcs-release-controller",
            workspace_id="integration-" + record["integration_id"][:160],
            capability="release.deploy",
            arguments={
                "integration_id": record["integration_id"],
                "commit_sha": record["commit_sha"],
                "target_branch": record["target_branch"],
                "target_base_sha": record["target_base_sha"],
                "qa_run_id": record["qa_run_id"],
            },
        )

    def request_integration_promotion(
        self, *, manager, integration_id: str, target_branch: str = "development"
    ):
        """Create a human approval request for a QA-passed exact integration commit."""
        from .git_worktrees import GitWorktreeManager
        if not isinstance(manager, GitWorktreeManager):
            raise TypeError("A trusted GitWorktreeManager is required.")
        if target_branch != "development" or target_branch != manager.base_ref:
            raise ValueError("BCS promotion is restricted to the development branch; main is never a target.")
        integration = next(
            (item for item in self.store.list_integration_runs()
             if item["integration_id"] == integration_id),
            None,
        )
        if integration is None:
            raise KeyError("Integration does not exist.")
        if integration["status"] != "awaiting_qa":
            raise ValueError("Integration is not awaiting promotion review.")
        assessments = self.store.list_integration_qa_assessments(integration_id)
        if not assessments:
            raise ValueError("Promotion requires an executed QA assessment.")
        latest = assessments[-1]
        if (
            latest["status"] != "passed"
            or latest["executed_check_count"] < 1
            or latest["commit_sha"] != integration["commit_sha"]
        ):
            raise ValueError("The latest QA assessment must pass on this exact integration commit.")
        checkout = Path(integration["path"]).resolve(strict=True)
        try:
            checkout.relative_to(manager.worktree_root.resolve(strict=True))
        except ValueError as exc:
            raise ValueError("Integration checkout is outside the trusted worktree root.") from exc
        if manager._run(["rev-parse", "HEAD"], cwd=checkout).stdout.strip() != integration["commit_sha"]:
            raise ValueError("Integration checkout no longer matches its recorded commit.")
        target_base_sha = manager._run(
            ["rev-parse", "refs/heads/development"]
        ).stdout.strip()
        manager._run(
            ["merge-base", "--is-ancestor", target_base_sha, integration["commit_sha"]],
            cwd=checkout,
        )
        request_id = "promotion_" + uuid4().hex
        task_id = latest["task_id"]
        record = {
            "request_id": request_id,
            "integration_id": integration_id,
            "commit_sha": integration["commit_sha"],
            "target_branch": "development",
            "target_base_sha": target_base_sha,
            "qa_run_id": latest["qa_run_id"],
            "task_id": task_id,
        }
        self.store.save_integration_promotion_request(record)
        approval = self.approvals.submit(self._promotion_tool_request(record))
        return approval

    def integration_promotion_history(self):
        return self.store.list_integration_promotion_requests()

    def promote_integration(self, *, manager, request_id: str) -> dict:
        """Fast-forward development only after the exact release.deploy approval."""
        from .git_worktrees import GitWorktreeError, GitWorktreeManager
        if not isinstance(manager, GitWorktreeManager):
            raise TypeError("A trusted GitWorktreeManager is required.")
        record = self.store.get_integration_promotion_request(request_id)
        if record is None:
            raise KeyError("Promotion request does not exist.")
        if record["status"] == "promoted":
            return record
        approval = self.approvals.get(request_id)
        if approval is None or approval.status.value != "approved":
            raise ValueError("A human-approved release.deploy request is required.")
        if approval.capability != "release.deploy":
            raise ValueError("Approval is not bound to release.deploy.")
        expected = request_fingerprint(self._promotion_tool_request(record))
        if approval.request_fingerprint != expected:
            raise ValueError("Approval fingerprint does not match this exact promotion request.")
        if approval.decided_by is None:
            raise ValueError("Approved promotion is missing its human approver identity.")
        if record["target_branch"] != "development" or manager.base_ref != "development":
            raise ValueError("Promotion to main or any branch other than development is forbidden.")
        integration = next(
            (item for item in self.store.list_integration_runs()
             if item["integration_id"] == record["integration_id"]),
            None,
        )
        if integration is None or integration["commit_sha"] != record["commit_sha"]:
            raise ValueError("Promotion request no longer matches its integration record.")
        assessments = self.store.list_integration_qa_assessments(record["integration_id"])
        if not assessments:
            raise ValueError("Promotion requires a QA assessment.")
        latest = assessments[-1]
        if (
            latest["status"] != "passed"
            or latest["executed_check_count"] < 1
            or latest["qa_run_id"] != record["qa_run_id"]
            or latest["commit_sha"] != record["commit_sha"]
        ):
            raise ValueError("The latest QA result no longer authorizes this promotion.")
        checkout = Path(integration["path"]).resolve(strict=True)
        try:
            checkout.relative_to(manager.worktree_root.resolve(strict=True))
        except ValueError as exc:
            raise ValueError("Integration checkout is outside the trusted worktree root.") from exc
        if manager._run(["rev-parse", "HEAD"], cwd=checkout).stdout.strip() != record["commit_sha"]:
            raise ValueError("Integration checkout changed after approval.")
        current_branch = manager._run(["symbolic-ref", "--short", "HEAD"]).stdout.strip()
        if current_branch != "development":
            raise GitWorktreeError("Promotion requires the repository checkout to be on development.")
        current_head = manager._run(["rev-parse", "HEAD"]).stdout.strip()
        if current_head != record["target_base_sha"]:
            already_in_history = False
            try:
                manager._run(
                    ["merge-base", "--is-ancestor", record["commit_sha"], current_head]
                )
                already_in_history = True
            except GitWorktreeError:
                pass
            if not already_in_history:
                raise GitWorktreeError("Development moved since approval; a fresh integration and approval are required.")
        else:
            dirty = manager._run(
                ["status", "--porcelain", "--untracked-files=all"]
            ).stdout.strip()
            if dirty:
                raise GitWorktreeError("Refusing promotion while the development checkout has uncommitted files.")
            manager._run(["merge", "--ff-only", "--no-edit", record["commit_sha"]])
        promoted_head = manager._run(["rev-parse", "HEAD"]).stdout.strip()
        if promoted_head != record["commit_sha"]:
            manager._run(["merge-base", "--is-ancestor", record["commit_sha"], promoted_head])
        return self.store.mark_integration_promotion_completed(
            request_id, promoted_by=approval.decided_by
        )


    def integration_history(self):
        """Return durable integration records, including after runtime restart."""
        return self.store.list_integration_runs()

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "BCSRuntime":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


def create_runtime(
    database_path: str | Path | None = None,
    *,
    approval_ttl_seconds: int = 900,
    max_attempts: int = 2,
    max_concurrency: int | None = None,
    provider_configs: tuple[ProviderConfig, ...] | None = None,
    default_provider_id: str | None = None,
) -> BCSRuntime:
    """Create a configured runtime, sharing one durable store across services.

    BCS_DATABASE_URL selects the PostgreSQL adapter; otherwise BCS_DATABASE_PATH
    may override the default ./data/bcs.sqlite3 SQLite location.
    """
    if (
        isinstance(approval_ttl_seconds, bool)
        or not isinstance(approval_ttl_seconds, int)
        or approval_ttl_seconds <= 0
    ):
        raise ValueError("approval_ttl_seconds must be a positive integer.")

    database_url = os.environ.get("BCS_DATABASE_URL", "").strip()
    if database_url:
        from .postgres_storage import PostgresOrchestrationStore
        store = PostgresOrchestrationStore(
            database_url,
            schema=os.environ.get("BCS_POSTGRES_SCHEMA", "bcs"),
        )
    else:
        configured_path = database_path or os.environ.get("BCS_DATABASE_PATH")
        resolved_path = Path(configured_path or "./data/bcs.sqlite3")
        store = SQLiteOrchestrationStore(resolved_path)
    try:
        configs = (
            provider_configs_from_environment()
            if provider_configs is None else tuple(provider_configs)
        )
        configured_default = (
            default_provider_id or os.environ.get("BCS_DEFAULT_PROVIDER")
        )
        local_primary_allowed = (
            os.environ.get("BCS_ALLOW_OLLAMA_PRIMARY", "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        online_provider_ids = [
            config.provider_id for config in configs
            if config.provider_id != "ollama"
            and not config.provider_id.startswith("ollama-")
        ]
        # A stale local setting must not silently put Ollama ahead of available
        # online models. Local-first operation remains an explicit opt-in.
        if (
            not local_primary_allowed
            and online_provider_ids
            and (
                configured_default is None
                or configured_default == "ollama"
                or configured_default.startswith("ollama-")
            )
        ):
            configured_default = online_provider_ids[0]

        providers = ProviderRegistry(default_provider_id=configured_default)
        for config in configs:
            providers.register(
                config,
                make_default=(config.provider_id == configured_default),
            )
        if providers.default_provider_id is not None and (
            providers.default_provider_id not in providers.provider_ids()
        ):
            raise ValueError("Configured default model provider is not registered.")
        orchestrator = Orchestrator(max_attempts=max_attempts, store=store)
        approvals = ApprovalService(
            ttl=timedelta(seconds=approval_ttl_seconds), store=store
        )
        feedback = FeedbackController(store=store)
        scheduler = TaskScheduler(
            orchestrator,
            max_concurrency=(
                int(os.environ.get("BCS_MAX_CONCURRENCY", "2"))
                if max_concurrency is None else max_concurrency
            ),
        )
        evidence_store = EvidenceStore(repository=store)
        planner = TaskPlanner(
            providers=providers,
            provider_id=(
                (
                    os.environ.get("BCS_PLANNER_PROVIDER_ID")
                    if local_primary_allowed or not online_provider_ids
                    or not (
                        (os.environ.get("BCS_PLANNER_PROVIDER_ID") or "").startswith("ollama")
                    )
                    else None
                )
                or configured_default
                or (online_provider_ids[0] if online_provider_ids else None)
            ),
            max_steps=int(os.environ.get("BCS_PLANNER_MAX_STEPS", "12")),
            max_tokens=int(os.environ.get("BCS_PLANNER_MAX_TOKENS", "2048")),
        )
        return BCSRuntime(
            store=store,
            orchestrator=orchestrator,
            approvals=approvals,
            feedback=feedback,
            providers=providers,
            scheduler=scheduler,
            evidence_store=evidence_store,
            planner=planner,
        )
    except Exception:
        store.close()
        raise


__all__ = ["BCSRuntime", "AutonomousRunResult", "create_runtime"]