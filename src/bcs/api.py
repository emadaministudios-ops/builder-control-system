"""Authenticated FastAPI control plane for BCS.

Run with: uvicorn bcs.api:create_app --factory
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from enum import Enum
from io import BytesIO
import os
import zipfile
import json
import re
import subprocess
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .approvals import ApprovalError, ApprovalStatus
from .auth import (
    AuthenticationError, Principal, TokenAuthenticator,
)
from .runtime import BCSRuntime, create_runtime
from .execution_jobs import ExecutionJobService
from .providers import ProviderError
from .policy import OperatingMode
from .orchestrator import WorkerResult, WorkerResultStatus


_SENSITIVE_ARCHIVE_NAMES = frozenset({
    ".env", ".env.local", ".env.production", ".npmrc", ".pypirc",
    "id_rsa", "id_ed25519", "credentials", "secrets.json",
    "service-account.json",
})
_IGNORED_ARCHIVE_PARTS = frozenset({
    ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".cache", ".venv", "venv", "node_modules", ".next", "dist", "build",
    "coverage", "target", "vendor",
})


def _json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_json_value(item) for item in value]
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return value


def _task_view(record) -> dict[str, Any]:
    return {
        "task": _json_value(asdict(record.task)),
        "state": record.state.value,
        "assigned_worker_id": record.assigned_worker_id,
        "result": None if record.result is None else {
            "status": record.result.status.value,
            "summary": record.result.summary,
            "changed_files": list(record.result.changed_files),
            "evidence_refs": list(record.result.evidence_refs),
            "blockers": list(record.result.blockers),
        },
        "created_at": record.created_at.isoformat(),
        "updated_at": record.updated_at.isoformat(),
    }


def _approval_view(record) -> dict[str, Any]:
    return {
        "request_id": record.request_id,
        "task_id": record.task_id,
        "worker_id": record.worker_id,
        "capability": record.capability,
        "status": record.status.value,
        "created_at": record.created_at.isoformat(),
        "expires_at": record.expires_at.isoformat(),
        "decided_at": None if record.decided_at is None else record.decided_at.isoformat(),
        "decided_by": record.decided_by,
        "reason": record.reason,
    }


class ApprovalDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool
    reason: str = Field(default="", max_length=1000)


class TaskCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    objective: str = Field(min_length=1, max_length=20_000)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)


class TaskDispatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_ids: list[str] = Field(min_length=1, max_length=100)


class PlanCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    objective: str = Field(min_length=1, max_length=20_000)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=50)


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=12_000)



class IntegrationQAInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(min_length=1, max_length=80)


class IntegrationCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    integration_id: str = Field(min_length=1, max_length=200)
    workspace_group_ids: list[str] = Field(min_length=1, max_length=32)


def _qa_profiles_from_environment() -> dict[str, tuple[dict[str, Any], ...]]:
    """Load immutable, operator-owned QA profiles; API clients choose names only."""
    raw = os.environ.get("BCS_QA_PROFILES_JSON", "")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("BCS_QA_PROFILES_JSON must contain valid JSON.") from exc
    if not isinstance(data, dict) or not 1 <= len(data) <= 50:
        raise RuntimeError("BCS_QA_PROFILES_JSON must define 1 to 50 named profiles.")
    allowed = {
        item.strip() for item in os.environ.get("BCS_QA_ALLOWED_EXECUTABLES", "").split(",")
        if item.strip()
    }
    if not allowed:
        raise RuntimeError("BCS_QA_ALLOWED_EXECUTABLES must explicitly allow test executables.")
    profiles = {}
    for profile_id, checks in data.items():
        if not isinstance(profile_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", profile_id):
            raise RuntimeError("QA profile IDs must be lowercase slugs.")
        if not isinstance(checks, list) or not 1 <= len(checks) <= 20:
            raise RuntimeError(f"QA profile {profile_id} must contain 1 to 20 checks.")
        seen = set()
        validated = []
        for item in checks:
            if not isinstance(item, dict) or set(item) != {"check_id", "name", "argv"}:
                raise RuntimeError(f"QA profile {profile_id} contains an invalid check shape.")
            check_id, name, argv = item["check_id"], item["name"], item["argv"]
            if (not isinstance(check_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", check_id)
                or check_id in seen or not isinstance(name, str) or not name.strip() or len(name) > 160
                or not isinstance(argv, list) or not 1 <= len(argv) <= 32
                or any(not isinstance(part, str) or not part or len(part) > 512 or "\x00" in part for part in argv)
                or argv[0] not in allowed):
                raise RuntimeError(f"QA profile {profile_id} contains an invalid or non-allowlisted command.")
            seen.add(check_id)
            validated.append({"check_id": check_id, "name": name, "argv": tuple(argv)})
        profiles[profile_id] = tuple(validated)
    return profiles


def _bootstrap_persistent_project_repository(repository_root: Path) -> None:
    """Create an independent, persistent project repository on Railway's volume."""
    repository_root.mkdir(parents=True, exist_ok=True)
    git_dir = repository_root / ".git"
    if git_dir.is_dir():
        return
    if any(repository_root.iterdir()):
        raise RuntimeError(
            "The configured project repository directory is not empty and is not a Git repository."
        )
    try:
        subprocess.run(
            ["git", "init", "--initial-branch=development", str(repository_root)],
            check=True, capture_output=True, text=True, timeout=30, shell=False,
        )
        subprocess.run(
            ["git", "-C", str(repository_root), "config", "user.name", "BCS Project Builder"],
            check=True, capture_output=True, text=True, timeout=15, shell=False,
        )
        subprocess.run(
            ["git", "-C", str(repository_root), "config", "user.email", "bcs-project-builder@localhost"],
            check=True, capture_output=True, text=True, timeout=15, shell=False,
        )
        (repository_root / "README.md").write_text(
            "# BCS Generated Projects\\n\\n"
            "This is the isolated project workspace repository. Each generated project "
            "is created in its own BCS-managed worktree and branch.\\n",
            encoding="utf-8",
        )
        (repository_root / ".gitignore").write_text(
            "__pycache__/\\n*.py[cod]\\n.pytest_cache/\\n.mypy_cache/\\n.ruff_cache/\\n"
            ".cache/\\n.venv/\\nvenv/\\nnode_modules/\\n.next/\\ndist/\\nbuild/\\n"
            "coverage/\\ntarget/\\n.env*\\n!.env.example\\n*.pem\\n*.key\\n*.p12\\n*.pfx\\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["git", "-C", str(repository_root), "add", "README.md", ".gitignore"],
            check=True, capture_output=True, text=True, timeout=15, shell=False,
        )
        subprocess.run(
            ["git", "-C", str(repository_root), "commit", "-m", "Initialize BCS project workspace"],
            check=True, capture_output=True, text=True, timeout=30, shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None)
        detail = detail.strip()[:300] if isinstance(detail, str) else type(exc).__name__
        raise RuntimeError(f"Persistent project Git repository could not be initialized: {detail}") from exc


def _git_manager_from_environment():
    """Build isolated project worktrees from explicit paths or Railway's persistent volume."""
    configured_repository = os.environ.get("BCS_GIT_REPOSITORY_ROOT")
    configured_worktrees = os.environ.get("BCS_GIT_WORKTREE_ROOT")
    if bool(configured_repository) != bool(configured_worktrees):
        raise RuntimeError(
            "Both BCS_GIT_REPOSITORY_ROOT and BCS_GIT_WORKTREE_ROOT must be configured."
        )
    if configured_repository:
        repository_root = Path(configured_repository)
        worktree_root = Path(configured_worktrees)
        _bootstrap_persistent_project_repository(repository_root)
    else:
        volume_root = Path(os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "/data"))
        if not volume_root.is_dir():
            return None
        project_root = volume_root / "projects"
        repository_root = project_root / "repository"
        worktree_root = project_root / "worktrees"
        _bootstrap_persistent_project_repository(repository_root)
        os.environ["BCS_GIT_REPOSITORY_ROOT"] = str(repository_root)
        os.environ["BCS_GIT_WORKTREE_ROOT"] = str(worktree_root)
    from .git_worktrees import GitWorktreeError, GitWorktreeManager
    try:
        return GitWorktreeManager(
            repository_root=repository_root,
            worktree_root=worktree_root,
            base_ref="development",
            max_active=int(os.environ.get("BCS_MAX_ACTIVE_WORKTREES", "64")),
        )
    except (GitWorktreeError, OSError, ValueError) as exc:
        raise RuntimeError("Trusted BCS Git integration could not be initialized.") from exc


def _register_default_workers(runtime: BCSRuntime, git_manager) -> tuple[str, ...]:
    """Register standard specialists against controller-owned isolated worktrees."""
    if git_manager is None or not runtime.providers.provider_ids():
        return ()
    mode_name = os.environ.get("BCS_WORKER_MODE", "autonomous").strip().lower()
    try:
        mode = OperatingMode(mode_name)
    except ValueError as exc:
        raise RuntimeError("BCS_WORKER_MODE must be supervised or autonomous.") from exc
    roles = (
        "requirements-analyst", "architect", "frontend-developer",
        "backend-developer", "integration-engineer", "qa-engineer",
        "documentation-agent", "builder", "research-helper",
    )
    registered = []
    for role in roles:
        worker_id = "worker-" + role
        if role == "qa-engineer":
            # The QA specialist hands execution to the controller-owned Docker
            # runner after worktree integration. It must never invent test results.
            runtime.orchestrator.register_worker(
                worker_id=worker_id,
                role=role,
                handler=lambda task: WorkerResult(
                    WorkerResultStatus.COMPLETED,
                    "Executable QA is delegated to the controller-owned Docker runner "
                    "after project integration. No tests are claimed as passed here.",
                ),
            )
        else:
            runtime.register_model_worker(
                worker_id=worker_id,
                role=role,
                workspace_factory=git_manager.workspace_for_task,
                mode=mode,
                capabilities=frozenset({"workspace.read", "workspace.edit"}),
            )
        registered.append(worker_id)
    return tuple(registered)


def _dispatch_view(outcome) -> dict[str, Any]:
    result = outcome.result
    return {
        "task_id": outcome.task_id,
        "state": outcome.state.value,
        "worker_id": outcome.worker_id,
        "reason": outcome.reason,
        "result": None if result is None else {
            "status": result.status.value,
            "summary": result.summary,
            "changed_files": list(result.changed_files),
            "evidence_refs": list(result.evidence_refs),
            "blockers": list(result.blockers),
        },
    }


def create_app(
    *,
    runtime: BCSRuntime | None = None,
    authenticator: TokenAuthenticator | None = None,
    git_manager=None,
    execution_job_service: ExecutionJobService | None = None,
) -> FastAPI:
    """Create the BCS API with injected or environment-configured services."""
    owns_runtime = runtime is None
    active_runtime = runtime or create_runtime()
    active_authenticator = authenticator or TokenAuthenticator.from_environment()
    active_git_manager = git_manager if git_manager is not None else _git_manager_from_environment()
    registered_workers = _register_default_workers(active_runtime, active_git_manager)
    if active_git_manager is not None:
        active_runtime.orchestrator.recover_interrupted_tasks(
            lambda task: active_git_manager.inspect_recovery_state(
                task.workspace_group_id or task.task_id
            )
        )
    execution_handler = None
    if active_git_manager is not None:
        provider_available = bool(active_runtime.providers.provider_ids())
        mode_name = os.environ.get("BCS_WORKER_MODE", "autonomous").strip().lower()
        try:
            worker_mode = OperatingMode(mode_name)
        except ValueError as exc:
            raise RuntimeError("BCS_WORKER_MODE must be supervised or autonomous.") from exc
        qa_supervisor = (
            active_runtime.create_qa_supervisor(
                workspace_factory=active_git_manager.workspace_for_task,
                mode=worker_mode,
            ) if provider_available else None
        )
        def execute_background_workflow(job):
            if job.get("job_type", "tasks") in {"tasks", "build_request"}:
                task_ids = list(job.get("task_ids", []))
                if job.get("job_type") == "build_request":
                    metadata = job.get("metadata", {})
                    objective = metadata.get("objective")
                    criteria = metadata.get("acceptance_criteria", [])
                    if not isinstance(objective, str) or not objective.strip():
                        raise ValueError("Queued build is missing its objective.")
                    if not isinstance(criteria, list) or any(not isinstance(item, str) for item in criteria):
                        raise ValueError("Queued build acceptance criteria are invalid.")
                    if not task_ids:
                        plan, records = active_runtime.plan_and_create_tasks(objective, criteria)
                        task_ids = [record.task.task_id for record in records]
                        persisted = active_job_service.store.persist_execution_job_tasks(
                            job_id=job["job_id"], worker_id=active_job_service.worker_id,
                            attempt=job["attempt"], task_ids=task_ids,
                            now=datetime.now(timezone.utc),
                        )
                        if not persisted:
                            raise RuntimeError("Build plan could not be persisted because its execution lease was lost.")
                if not task_ids:
                    raise RuntimeError("Build planning produced no executable specialist tasks.")
                if qa_supervisor is None:
                    raise RuntimeError("No model provider is configured for task execution.")
                outcomes = active_runtime.execute_plan_with_qa(task_ids, qa_supervisor)
                if active_git_manager is not None and outcomes:
                    # Model workers can author text-based WordprocessingML, but a
                    # .docx deliverable must be packaged as a real OOXML ZIP file.
                    # Run this fixed, controller-owned normalizer in the isolated
                    # Docker image before integration; never trust a model claim.
                    for item in outcomes:
                        changed = (item.get("result") or {}).get("changed_files", [])
                        if (
                            item.get("state") != "completed"
                            or not any(str(path).lower().endswith(".docx") for path in changed)
                        ):
                            continue
                        record = active_runtime.orchestrator.get_task(item["task_id"])
                        if record is None:
                            item["state"] = "partial"
                            item["artifact_packaging"] = {
                                "status": "blocked",
                                "reason": "The document-producing task record is unavailable.",
                            }
                            return outcomes
                        image = os.environ.get("BCS_QA_DOCKER_IMAGE", "").strip()
                        allowed_images = frozenset(
                            part.strip() for part in os.environ.get("BCS_QA_ALLOWED_IMAGES", "").split(",")
                            if part.strip()
                        )
                        if not image or image not in allowed_images:
                            item["state"] = "partial"
                            item["artifact_packaging"] = {
                                "status": "blocked",
                                "reason": "A trusted Docker image is required to package DOCX artifacts.",
                            }
                            return outcomes
                        try:
                            mode = OperatingMode(os.environ.get(
                                "BCS_QA_MODE", os.environ.get("BCS_WORKER_MODE", "autonomous")
                            ).strip().lower())
                            from .qa_runner import QACheckSpec
                            packaging = active_runtime.run_executable_qa(
                                record.task,
                                (QACheckSpec(
                                    check_id="docx-package",
                                    name="Package WordprocessingML as a valid DOCX",
                                    request_id="docx-package-" + uuid4().hex,
                                    argv=("python", "/opt/bcs/qa_scripts/docx_packager.py", "/workspace"),
                                ),),
                                workspace_factory=active_git_manager.workspace_for_task,
                                docker_executable=os.environ.get("BCS_DOCKER_EXECUTABLE", "docker"),
                                image=image,
                                allowed_images=allowed_images,
                                mode=mode,
                                read_only_workspace=False,
                            )
                            item["artifact_packaging"] = {
                                "status": packaging.status.value,
                                "evidence_refs": [
                                    check.evidence_ref for check in packaging.checks if check.evidence_ref
                                ],
                                "checks": [
                                    {"check_id": check.check_id, "status": check.status.value,
                                     "exit_code": check.exit_code, "details": check.details[:1000]}
                                    for check in packaging.checks
                                ],
                            }
                            if packaging.status.value != "passed":
                                item["state"] = "partial"
                                item["artifact_packaging"]["reason"] = (
                                    "DOCX packaging did not pass; integration was stopped."
                                )
                                return outcomes
                        except (ValueError, RuntimeError, OSError) as exc:
                            item["state"] = "partial"
                            item["artifact_packaging"] = {
                                "status": "blocked", "reason": str(exc)[:1000],
                            }
                            return outcomes
                if active_git_manager is None or not outcomes:
                    return outcomes
                if any(
                    item.get("state") != "completed"
                    or item.get("qa", {}).get("status") not in {"source_review_complete", "not_applicable"}
                    for item in outcomes
                ):
                    return outcomes
                # Integrate only workspaces that actually produced files. Analysis-only
                # and controller-owned QA tasks intentionally do not provision worktrees.
                changed_task_ids = {
                    item.get("task_id")
                    for item in outcomes
                    if item.get("state") == "completed"
                    and (item.get("result") or {}).get("changed_files")
                }
                selected_records = [
                    item for item in active_runtime.orchestrator.snapshot().tasks
                    if item.task.task_id in changed_task_ids
                ]
                group_ids = list(dict.fromkeys(
                    item.task.workspace_group_id for item in selected_records
                    if item.task.workspace_group_id
                ))
                if not group_ids:
                    outcomes.append({
                        "task_id": "integration-" + job["job_id"],
                        "state": "failed",
                        "worker_id": "git-integration",
                        "reason": "Completed tasks did not retain persistent workspace group IDs.",
                        "result": None,
                        "qa": {"status": "blocked", "reason": "No project worktrees were available to integrate."},
                    })
                    return outcomes
                integration_id = "build-" + job["job_id"]
                try:
                    integration = active_runtime.integrate_completed_work(
                        manager=active_git_manager,
                        integration_id=integration_id,
                        workspace_group_ids=group_ids,
                    )
                except (KeyError, ValueError, RuntimeError) as exc:
                    outcomes.append({
                        "task_id": integration_id,
                        "state": "failed",
                        "worker_id": "git-integration",
                        "reason": str(exc)[:1000],
                        "result": None,
                        "qa": {"status": "blocked", "reason": "Project changes could not be safely integrated."},
                    })
                    return outcomes
                integrated = integration.status == "awaiting_qa"
                qa_status = "blocked"
                qa_reason = integration.reason[:1000]
                qa_details = {}
                if integrated:
                    changed_files = [
                        path
                        for item in outcomes
                        for path in (item.get("result") or {}).get("changed_files", [])
                    ]
                    profiles = _qa_profiles_from_environment()
                    profile_ids = []
                    if any(str(path).lower().endswith(".docx") for path in changed_files):
                        profile_ids.append("docx-integrity")
                    if any(str(path).lower().endswith(".py") for path in changed_files):
                        profile_ids.append("python-unit-tests")
                    profile_checks = [
                        check
                        for profile_id in profile_ids
                        for check in profiles.get(profile_id, ())
                    ]
                    image = os.environ.get("BCS_QA_DOCKER_IMAGE", "").strip()
                    allowed_images = frozenset(
                        item.strip() for item in os.environ.get("BCS_QA_ALLOWED_IMAGES", "").split(",")
                        if item.strip()
                    )
                    if not profile_checks:
                        qa_status = "awaiting_executable_qa"
                        qa_reason = (
                            "Integration was created, but no controller-owned QA profile matched "
                            "the generated file types. The build is not verified."
                        )
                    elif not image or image not in allowed_images:
                        qa_status = "blocked"
                        qa_reason = "The configured Docker QA image is missing or not allowlisted."
                    else:
                        from .qa_runner import QACheckSpec
                        checks = tuple(
                            QACheckSpec(
                                check_id=item["check_id"],
                                name=item["name"],
                                request_id="qa-request-" + uuid4().hex,
                                argv=item["argv"],
                            )
                            for item in profile_checks
                        )
                        try:
                            mode = OperatingMode(os.environ.get(
                                "BCS_QA_MODE", os.environ.get("BCS_WORKER_MODE", "autonomous")
                            ).strip().lower())
                            active_runtime.run_integration_qa(
                                manager=active_git_manager,
                                integration_id=integration.integration_id,
                                checks=checks,
                                docker_executable=os.environ.get("BCS_DOCKER_EXECUTABLE", "docker"),
                                image=image,
                                allowed_images=allowed_images,
                                mode=mode,
                            )
                            history = active_runtime.integration_qa_history(integration.integration_id)
                            if not history:
                                raise RuntimeError("Docker QA returned without a durable assessment.")
                            assessment = history[-1]
                            qa_status = assessment["status"]
                            qa_reason = (
                                "Controller-owned Docker QA executed against the exact integrated commit."
                                if qa_status == "passed"
                                else "Controller-owned Docker QA did not pass; the artifact is not verified."
                            )
                            qa_details = {
                                "commit_sha": assessment["commit_sha"],
                                "qa_run_id": assessment["qa_run_id"],
                                "executed_checks": assessment["executed_check_count"],
                                "evidence_refs": list(assessment["evidence_refs"]),
                                "checks": list(assessment["checks"]),
                            }
                        except (ValueError, RuntimeError, OSError) as exc:
                            qa_status = "blocked"
                            qa_reason = str(exc)[:1000]
                outcomes.append({
                    "task_id": integration.integration_id,
                    "state": (
                        "completed" if integrated and qa_status == "passed"
                        else "partial" if integrated else "blocked"
                    ),
                    "worker_id": "git-integration",
                    "reason": integration.reason[:2000],
                    "result": {
                        "status": integration.status,
                        "branch": integration.branch,
                        "commit_sha": integration.commit_sha,
                        "included_groups": list(integration.included_groups),
                        "conflicts": list(integration.conflicts),
                        "download_url": (
                            f"/v1/integrations/{integration.integration_id}/download"
                            if integrated else None
                        ),
                    },
                    "qa": {"status": qa_status, "reason": qa_reason, **qa_details},
                })
                return outcomes
            if job.get("job_type") != "integration_qa":
                raise ValueError("Unsupported background workflow type.")
            integration_id = job["metadata"].get("integration_id")
            profile_id = job["metadata"].get("profile_id")
            profiles = _qa_profiles_from_environment()
            profile = profiles.get(profile_id)
            image = os.environ.get("BCS_QA_DOCKER_IMAGE", "").strip()
            allowed_images = frozenset(
                item.strip() for item in os.environ.get("BCS_QA_ALLOWED_IMAGES", "").split(",")
                if item.strip()
            )
            if not integration_id or not profile or not image or image not in allowed_images:
                raise RuntimeError("The queued QA job no longer has a valid trusted configuration.")
            integration = next(
                (item for item in active_runtime.integration_history()
                 if item["integration_id"] == integration_id), None
            )
            if integration is None or integration["commit_sha"] != job["metadata"].get("commit_sha"):
                raise RuntimeError("The queued QA job's integration commit identity is stale.")
            from .qa_runner import QACheckSpec
            checks = tuple(
                QACheckSpec(
                    check_id=item["check_id"], name=item["name"],
                    request_id="qa-request-" + uuid4().hex, argv=item["argv"],
                ) for item in profile
            )
            try:
                mode = OperatingMode(os.environ.get(
                    "BCS_QA_MODE", os.environ.get("BCS_WORKER_MODE", "autonomous")
                ).strip().lower())
            except ValueError as exc:
                raise RuntimeError("BCS_QA_MODE must be supervised or autonomous.") from exc
            report = active_runtime.run_integration_qa(
                manager=active_git_manager, integration_id=integration_id,
                checks=checks,
                docker_executable=os.environ.get("BCS_DOCKER_EXECUTABLE", "docker"),
                image=image, allowed_images=allowed_images, mode=mode,
            )
            history = active_runtime.integration_qa_history(integration_id)
            if not history:
                raise RuntimeError("QA finished without a durable integration assessment.")
            assessment = history[-1]
            return [{
                "task_id": integration_id, "state": "completed",
                "worker_id": "integration-qa", "reason": "",
                "result": None,
                "qa": {
                    "status": assessment["status"],
                    "commit_sha": assessment["commit_sha"],
                    "qa_run_id": assessment["qa_run_id"],
                    "executed_checks": assessment["executed_check_count"],
                    "evidence_refs": assessment["evidence_refs"],
                    "checks": assessment["checks"],
                },
            }]
        execution_handler = execute_background_workflow
    else:
        def execute_unintegrated_build(job):
            task_ids = list(job.get("task_ids", []))
            if job.get("job_type") == "build_request":
                metadata = job.get("metadata", {})
                objective = metadata.get("objective")
                criteria = metadata.get("acceptance_criteria", [])
                if not isinstance(objective, str) or not objective.strip():
                    raise ValueError("Queued build is missing its objective.")
                if not task_ids:
                    plan, records = active_runtime.plan_and_create_tasks(objective, criteria)
                    task_ids = [record.task.task_id for record in records]
                    persisted = active_job_service.store.persist_execution_job_tasks(
                        job_id=job["job_id"], worker_id=active_job_service.worker_id,
                        attempt=job["attempt"], task_ids=task_ids,
                        now=datetime.now(timezone.utc),
                    )
                    if not persisted:
                        raise RuntimeError("Build plan could not be persisted because its execution lease was lost.")
            elif job.get("job_type") != "tasks":
                raise RuntimeError("This workflow requires a configured persistent Git workspace.")
            if not task_ids:
                raise RuntimeError("Build planning produced no executable specialist tasks.")
            result = active_runtime.scheduler.dispatch_plan(task_ids)
            return [{
                "task_id": item.task_id,
                "state": item.state.value,
                "worker_id": item.worker_id,
                "reason": item.reason[:2000],
                "result": None if item.result is None else {
                    "status": item.result.status.value,
                    "summary": item.result.summary[:12000],
                    "changed_files": list(item.result.changed_files)[:200],
                    "evidence_refs": list(item.result.evidence_refs)[:200],
                    "blockers": list(item.result.blockers)[:100],
                },
                "qa": {"status": "not_configured", "reason": "Persistent integration and QA are not configured."},
            } for item in result.outcomes]
        execution_handler = execute_unintegrated_build
    active_job_service = execution_job_service or ExecutionJobService(
        active_runtime.store, active_runtime.scheduler,
        execution_handler=execution_handler,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_job_service.start()
        try:
            yield
        finally:
            runner_stopped = active_job_service.stop(timeout=10)
            if owns_runtime and runner_stopped:
                active_runtime.close()

    app = FastAPI(
        title="Builder Control System API",
        version="0.1.0",
        description="Authenticated control plane for BCS orchestration and approvals.",
        lifespan=lifespan,
    )
    app.state.bcs_runtime = active_runtime
    app.state.bcs_authenticator = active_authenticator
    # The Git manager is trusted server configuration; clients cannot supply paths or repositories.
    app.state.bcs_git_manager = active_git_manager
    app.state.bcs_registered_workers = registered_workers
    app.state.bcs_execution_jobs = active_job_service
    try:
        app.state.bcs_qa_profiles = _qa_profiles_from_environment()
    except RuntimeError as exc:
        raise RuntimeError("BCS QA profile configuration is invalid.") from exc
    app.state.bcs_qa_docker_image = os.environ.get("BCS_QA_DOCKER_IMAGE", "").strip()
    app.state.bcs_qa_allowed_images = frozenset(
        item.strip() for item in os.environ.get("BCS_QA_ALLOWED_IMAGES", "").split(",")
        if item.strip()
    )
    app.state.bcs_qa_mode = os.environ.get(
        "BCS_QA_MODE", os.environ.get("BCS_WORKER_MODE", "autonomous")
    ).strip().lower()
    app.state.bcs_docker_executable = os.environ.get("BCS_DOCKER_EXECUTABLE", "docker")

    def require_principal(request: Request) -> Principal:
        try:
            return request.app.state.bcs_authenticator.authenticate(
                request.headers.get("authorization")
            )
        except AuthenticationError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Valid bearer authentication is required.",
                headers={"WWW-Authenticate": "Bearer"},
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="API authentication is not configured.",
            ) from exc

    def require_scope(principal: Principal, scope: str) -> None:
        if scope not in principal.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permission.",
            )

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "service": "bcs-api",
            "project_workspaces": "ready" if active_git_manager is not None else "disabled",
            "registered_workers": len(registered_workers),
            "model_provider_count": len(active_runtime.providers.provider_ids()),
            "model_provider_ids": list(active_runtime.providers.provider_ids()),
            "build_execution": (
                "ready" if execution_handler is not None and registered_workers else "disabled"
            ),
            "executable_qa": (
                "configuration_present_runner_unverified"
                if os.environ.get("BCS_QA_DOCKER_IMAGE", "").strip()
                else "not_configured"
            ),
        }

    @app.get("/v1/projects")
    def list_projects(principal: Principal = Depends(require_principal)):
        """List persistent generated projects without exposing server filesystem paths."""
        require_scope(principal, "tasks:read")
        manager = app.state.bcs_git_manager
        if manager is None:
            raise HTTPException(status_code=503, detail="Persistent project workspaces are not configured.")
        projects = []
        for record in manager.list_workspaces():
            changed = manager.changed_files(record.workspace_group_id)
            projects.append({
                "project_id": record.workspace_group_id,
                "branch": record.branch,
                "base_ref": record.base_ref,
                "status": "modified" if changed else "clean",
                "changed_files": list(changed),
            })
        return {"projects": projects}

    @app.get("/v1/projects/{project_id}/download")
    def download_project(project_id: str, principal: Principal = Depends(require_principal)):
        """Download a manager-owned project checkout as a bounded ZIP archive."""
        require_scope(principal, "tasks:read")
        manager = app.state.bcs_git_manager
        if manager is None:
            raise HTTPException(status_code=503, detail="Persistent project workspaces are not configured.")
        try:
            record = manager.record_for_group(project_id)
        except (KeyError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=404, detail="Project workspace not found.") from exc
        archive = BytesIO()
        total_bytes = 0
        file_count = 0
        try:
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                for path in record.path.rglob("*"):
                    if ".git" in path.relative_to(record.path).parts or path.is_symlink() or not path.is_file():
                        continue
                    size = path.stat().st_size
                    total_bytes += size
                    file_count += 1
                    if total_bytes > 50 * 1024 * 1024 or file_count > 5000:
                        raise HTTPException(
                            status_code=413,
                            detail="Project archive exceeds the 50 MB or 5,000-file download limit.",
                        )
                    bundle.write(path, arcname=path.relative_to(record.path).as_posix())
        except HTTPException:
            raise
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Project archive could not be created.") from exc
        archive.seek(0)
        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", project_id)[:80] or "project"
        return StreamingResponse(
            iter([archive.getvalue()]),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}.zip"'},
        )

    @app.get("/v1/tasks")
    def list_tasks(principal: Principal = Depends(require_principal)):
        require_scope(principal, "tasks:read")
        snapshot = active_runtime.orchestrator.snapshot()
        return {
            "tasks": [_task_view(record) for record in snapshot.tasks],
            "escalations": [_json_value(asdict(item)) for item in snapshot.escalations],
        }

    @app.post("/v1/tasks", status_code=status.HTTP_201_CREATED)
    def create_task(
        payload: TaskCreateInput,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "tasks:create")
        if principal.actor_type.value != "human":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an authenticated human principal may create top-level tasks.",
            )
        criteria = payload.acceptance_criteria or [
            "Satisfy the original user objective without weakening its explicit constraints.",
            "Provide QA evidence and report unresolved limitations honestly.",
        ]
        try:
            record = active_runtime.orchestrator.create_task(
                task_id="task_" + uuid4().hex,
                objective=payload.objective,
                acceptance_criteria=criteria,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc
        return {"task": _task_view(record)}

    @app.post("/v1/plans", status_code=status.HTTP_201_CREATED)
    def create_plan(
        payload: PlanCreateInput,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "tasks:create")
        if principal.actor_type.value != "human":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an authenticated human principal may create top-level plans.",
            )
        criteria = payload.acceptance_criteria or [
            "Satisfy the original user objective without weakening its explicit constraints.",
            "Provide QA evidence and report unresolved limitations honestly.",
        ]
        try:
            plan, records = active_runtime.plan_and_create_tasks(
                payload.objective, criteria
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="BCS could not create a valid task plan.",
            ) from exc
        return {
            "plan": {
                "objective": plan.objective,
                "acceptance_criteria": list(plan.acceptance_criteria),
                "execution_order": list(plan.execution_order),
                "steps": [
                    {
                        "step_id": step.step_id,
                        "role": step.role,
                        "objective": step.objective,
                        "acceptance_criteria": list(step.acceptance_criteria),
                        "depends_on": list(step.depends_on),
                    }
                    for step in plan.steps
                ],
            },
            "tasks": [_task_view(record) for record in records],
        }

    @app.post("/v1/chat")
    def chat_with_bcs(
        payload: ChatInput,
        principal: Principal = Depends(require_principal),
    ):
        """Answer ordinary questions without sending them through the software build planner."""
        require_scope(principal, "tasks:create")
        if principal.actor_type.value != "human":
            raise HTTPException(status_code=403, detail="Only an authenticated human may use BCS chat.")
        local_now = datetime.now(ZoneInfo("Africa/Johannesburg"))
        messages = [
            {
                "role": "system",
                "content": (
                    "You are BCS, a concise general-purpose assistant and software-building partner. "
                    "Answer ordinary questions directly. Do not create a software build plan unless "
                    "the user explicitly asks to build, change, or execute software. "
                    f"The current date and time in South Africa is {local_now.isoformat()}. "
                    "Use that timestamp for questions about the current time or date."
                ),
            },
            {"role": "user", "content": payload.message.strip()},
        ]
        try:
            answer = active_runtime.providers.complete(
                messages, temperature=0.2, max_tokens=700,
            )
        except ProviderError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"BCS chat model request failed: {str(exc)[:500]}",
            ) from exc
        return {
            "reply": answer.content.strip(),
            "provider": answer.provider_id,
            "model": answer.model,
            "answered_at": local_now.isoformat(),
        }

    @app.post("/v1/builds", status_code=status.HTTP_202_ACCEPTED)
    def create_and_run_build(
        payload: PlanCreateInput,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "tasks:create")
        require_scope(principal, "tasks:execute")
        if principal.actor_type.value != "human":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an authenticated human may start a complete BCS build.",
            )
        criteria = payload.acceptance_criteria or [
            "Satisfy the original user objective without weakening explicit constraints.",
            "Complete specialist work, QA review and bounded repairs where needed.",
            "Report unexecuted tests, blockers and unresolved limitations honestly.",
        ]
        try:
            job = active_job_service.enqueue_workflow(
                "build_request",
                (),
                principal.actor_id,
                metadata={
                    "objective": payload.objective,
                    "acceptance_criteria": criteria,
                },
            )
        except (ValueError, RuntimeError) as exc:
            reason = str(exc).strip()[:300] or "No additional diagnostic was provided."
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"BCS could not queue this build ({type(exc).__name__}): {reason}",
            ) from exc
        return {
            "accepted": True,
            "planning": "queued",
            "job": _json_value(job),
            "status_url": f"/v1/execution-jobs/{job['job_id']}",
        }

    @app.post("/v1/tasks/dispatch", status_code=status.HTTP_202_ACCEPTED)